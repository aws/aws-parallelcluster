# Copyright 2023 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License").
# You may not use this file except in compliance with the License.
# A copy of the License is located at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "LICENSE.txt" file accompanying this file.
# This file is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, express or implied.
# See the License for the specific language governing permissions and limitations under the License.
import logging
import re
import statistics
from operator import itemgetter
from shutil import copyfile

import pytest
from assertpy import assert_that
from constants import OSU_BENCHMARK_VERSION
from remote_command_executor import RemoteCommandExecutor
from utils import get_instance_info, render_jinja_template

from tests.common.assertions import assert_no_errors_in_logs
from tests.common.osu_common import compile_osu, run_individual_osu_benchmark
from tests.common.utils import (
    fetch_instance_slots,
    get_capacity_reservation_id,
    push_result_to_dynamodb,
    run_system_analyzer,
    write_file,
)

# We collected OSU benchmarks results for these instance types
OSU_BENCHMARKS_INSTANCES = ["c5n.18xlarge", "p5en.48xlarge", "p6-b200.48xlarge"]

# Collectives have a sparse transient tail: on nodes that are otherwise healthy a single measurement
# occasionally spikes by an order of magnitude at the small packet sizes and is clean again straight
# after, so a persistent regression still fails while a one-off spike does not.
CONFIRMATION_REPETITIONS = 2

# A collective is only as fast as its slowest rank, so a single degraded node slows the whole sweep and
# re-measuring on the same nodes cannot clear it. Small clusters launch one spare node: when a collective
# still fails after the confirmation, the node pairs of the failing job are measured against each other,
# and a single slow node found that way is excluded so that the spare takes its place.
SPARE_NODES = 1

# A node pair is a suspect when its bandwidth is this fraction (10%) below the median of all the pairs.
SLOW_PAIR_THRESHOLD = 0.1

# Minutes to wait for a single node pair measurement. It took about 6 minutes on c5n.18xlarge: a pair
# that times out scores 0, so a timeout too tight would turn a healthy pair into a suspect.
NODE_PAIR_TIMEOUT = 20


@pytest.mark.flaky(reruns=0)
def test_osu(
    os,
    region,
    scheduler,
    instance,
    pcluster_config_reader,
    clusters_factory,
    test_datadir,
    architecture,
    network_interfaces_count,
    mpi_variants,
    scheduler_commands_factory,
    request,
):
    instance_info = get_instance_info(instance)
    instance_memory = instance_info["MemoryInfo"]["SizeInMiB"]
    instance_efa_supported = instance_info["NetworkInfo"]["EfaSupported"]
    if instance_memory <= 16384:
        # For smaller instance types, run a large cluster. The head node needs to be large to handle the cluster.
        max_queue_size = 500
        head_node_instance_type = "c5n.18xlarge"
    else:
        # For larger instance types, run a small cluster. The head node uses the same instance type as compute nodes.
        max_queue_size = 32
        head_node_instance_type = instance
    capacity_type = "ONDEMAND"
    capacity_reservation_id = None
    placement_group_enabled = True

    if instance in ["p6-b200.48xlarge", "p5en.48xlarge"]:
        max_queue_size = 2
        capacity_type = "CAPACITY_BLOCK"
        placement_group_enabled = False

        capacity_reservations_ids = get_capacity_reservation_id(request, instance, region, max_queue_size, os)
        if capacity_reservations_ids:
            capacity_reservation_id = capacity_reservations_ids[0].get("CapacityReservationId")
        else:
            message = f"Skipping the test as no Capacity Block for {instance} and os {os} was found in {region}"
            logging.warn(message)
            pytest.skip(message)

    # Only small placement-group clusters get a spare: they run the all-to-all, which a single slow node
    # hurts the most, and a single spare is cheap next to their size.
    spare_nodes = SPARE_NODES if placement_group_enabled and max_queue_size < 40 else 0

    slots_per_instance = fetch_instance_slots(region, instance, multithreading_disabled=True)
    cluster_config = pcluster_config_reader(
        head_node_instance_type=head_node_instance_type,
        instance_efa_supported=instance_efa_supported,
        max_queue_size=max_queue_size + spare_nodes,
        capacity_type=capacity_type,
        capacity_reservation_id=capacity_reservation_id,
        placement_group_enabled=placement_group_enabled,
    )
    cluster = clusters_factory(cluster_config)
    remote_command_executor = RemoteCommandExecutor(cluster)
    scheduler_commands = scheduler_commands_factory(remote_command_executor)

    run_system_analyzer(cluster, scheduler_commands_factory, request, partition="efa-enabled")

    benchmark_failures = []

    output_dir = request.config.getoption("output_dir")
    node_exclusion = _NodeExclusion(
        spare_nodes,
        remote_command_executor,
        scheduler_commands,
        test_datadir,
        output_dir,
        os,
        instance,
        slots_per_instance,
        partition="efa-enabled",
    )

    # Run OSU benchmarks in efa-enabled queue.
    for mpi_version in mpi_variants:
        if max_queue_size < 40:
            # pt2pt benchmarks only make sense when the number of nodes are small
            benchmark_failures.extend(
                _test_osu_benchmarks_pt2pt(
                    mpi_version,
                    remote_command_executor,
                    scheduler_commands,
                    test_datadir,
                    output_dir,
                    os,
                    instance,
                    network_interfaces_count,
                    slots_per_instance,
                    node_exclusion,
                    partition="efa-enabled",
                )
            )
        benchmark_failures.extend(
            _test_osu_benchmarks_collective(
                mpi_version,
                remote_command_executor,
                scheduler_commands,
                test_datadir,
                output_dir,
                os,
                instance,
                network_interfaces_count,
                num_instances=max_queue_size,
                slots_per_instance=slots_per_instance,
                node_exclusion=node_exclusion,
                partition="efa-enabled",
            )
        )
    assert_that(benchmark_failures, description="Some OSU benchmarks are failing").is_empty()

    if network_interfaces_count > 1:
        _test_osu_benchmarks_multiple_bandwidth(
            instance,
            remote_command_executor,
            scheduler_commands,
            test_datadir,
            output_dir,
            os,
            slots_per_instance,
            network_interfaces_count,
            node_exclusion,
            partition="efa-enabled",
        )

    assert_no_errors_in_logs(remote_command_executor, scheduler, skip_ice=True)


def _test_osu_benchmarks_pt2pt(
    mpi_version,
    remote_command_executor,
    scheduler_commands,
    test_datadir,
    output_dir,
    os,
    instance,
    network_interfaces_count,
    slots_per_instance,
    node_exclusion,
    partition=None,
):
    # OSU pt2pt benchmarks cannot be executed with more than 2 MPI ranks.
    # Run them in 2 instances with 1 proc per instance, defined by map-by parameter.
    num_instances = 2

    failed_benchmarks = []
    benchmark_group = "pt2pt"
    for benchmark_name in ["osu_latency", "osu_bibw"]:
        _, output = run_individual_osu_benchmark(
            mpi_version,
            benchmark_group,
            benchmark_name,
            partition,
            remote_command_executor,
            scheduler_commands,
            num_instances,
            slots_per_instance,
            network_interfaces_count,
            test_datadir,
            other_options=node_exclusion.sbatch_options(),
        )
        failure_mask = _check_osu_benchmarks_results(
            test_datadir, output_dir, os, instance, mpi_version, benchmark_name, num_instances, output
        )
        if _has_failure_cluster(failure_mask):
            failed_benchmarks.append(f"{mpi_version}-{benchmark_name}")

    return failed_benchmarks


def _test_osu_benchmarks_collective(
    mpi_version,
    remote_command_executor,
    scheduler_commands,
    test_datadir,
    output_dir,
    os,
    instance,
    network_interfaces_count,
    num_instances,
    slots_per_instance,
    node_exclusion,
    partition=None,
):
    failed_benchmarks = []
    benchmark_group = "collective"
    benchmark_names = ["osu_allgather", "osu_bcast", "osu_allreduce", "osu_barrier"]
    if num_instances < 40:
        # All to all benchmark has time complexity of O(n^2) where n is the number of instances.
        # We run it for small clusters.
        benchmark_names.append("osu_alltoall")

    def measure(benchmark_name, repetitions=1):
        return run_individual_osu_benchmark(
            mpi_version,
            benchmark_group,
            benchmark_name,
            partition,
            remote_command_executor,
            scheduler_commands,
            num_instances,
            slots_per_instance,
            network_interfaces_count,
            test_datadir,
            repetitions=repetitions,
            timeout=24 + repetitions * num_instances * 0.1,
            other_options=node_exclusion.sbatch_options(),
        )

    def check(benchmark_name, output, report=True):
        return _check_osu_benchmarks_results(
            test_datadir, output_dir, os, instance, mpi_version, benchmark_name, num_instances, output, report
        )

    def failing(benchmark_name, output):
        return _has_failure_cluster(check(benchmark_name, output, report=False))

    def measure_and_confirm(benchmark_name):
        """Measure once and, when the baseline is exceeded, twice more on the same nodes to confirm it."""
        job_id, output = measure(benchmark_name)
        if failing(benchmark_name, output):
            logging.info(f"{mpi_version} - {benchmark_name} exceeded the baseline, measuring again to confirm")
            job_id, confirmation = measure(benchmark_name, repetitions=CONFIRMATION_REPETITIONS)
            output += confirmation
            _warn_on_missing_repetitions(benchmark_name, output, 1 + CONFIRMATION_REPETITIONS)
        return job_id, output

    for benchmark_name in benchmark_names:
        job_id, output = measure_and_confirm(benchmark_name)
        if failing(benchmark_name, output) and node_exclusion.exclude_degraded_node(
            job_id, f"{mpi_version}-{benchmark_name}", output
        ):
            job_id, output = measure_and_confirm(benchmark_name)
        if _has_failure_cluster(check(benchmark_name, output)):
            failed_benchmarks.append(f"{mpi_version}-{benchmark_name}")

    return failed_benchmarks


class _NodeExclusion:
    """Track the nodes found degraded, so that every later benchmark of the run keeps them out of its jobs.

    Each excluded node uses up one spare: without a spare the remaining nodes are too few to run the
    benchmarks at the size the baseline was taken at. The search for degraded nodes runs at most once per
    run: every job runs on nearly the same nodes, so a search that excluded nothing would most likely find
    the same again, and measuring the pairs on every failing benchmark would only make the run longer.
    """

    def __init__(
        self,
        spare_nodes,
        remote_command_executor,
        scheduler_commands,
        test_datadir,
        output_dir,
        os,
        instance,
        slots_per_instance,
        partition,
    ):
        self._spare_nodes = spare_nodes
        self._remote_command_executor = remote_command_executor
        self._scheduler_commands = scheduler_commands
        self._test_datadir = test_datadir
        self._output_dir = output_dir
        self._file_prefix = f"{os}-{instance}"
        self._slots_per_instance = slots_per_instance
        self._partition = partition
        self._excluded = []
        self._searched = False
        self._report = ""

    def sbatch_options(self):
        return f"--exclude={','.join(self._excluded)}" if self._excluded else None

    def exclude_degraded_node(self, job_id, benchmark, output):
        """Look for degraded nodes among the nodes of the job and exclude the node if it is the only one.

        Every degraded node found is recorded with its instance id, so that it can be reported to EC2.
        Several degraded nodes, or slow pairs no degraded node explains, more likely point to something
        shared such as a switch: then nothing is excluded and the benchmark fails as it would without a spare.
        Return whether a node was excluded, in which case the benchmark has to be measured again.
        """
        if self._searched or len(self._excluded) >= self._spare_nodes:
            return False
        self._searched = True
        logging.info(f"{benchmark} still exceeds the baseline, looking for a degraded node")
        degraded_nodes, unexplained_pairs = _find_degraded_nodes(
            self._scheduler_commands.get_job_nodes(job_id),
            self._remote_command_executor,
            self._scheduler_commands,
            self._test_datadir,
            self._output_dir,
            self._slots_per_instance,
            self._partition,
        )
        if unexplained_pairs:
            self._record(
                f"INFRASTRUCTURE WARNING: node pairs {unexplained_pairs} are slow after {benchmark} exceeded "
                "the baseline, but neither node of the pair is slow with a healthy node"
            )
        if len(degraded_nodes) == 1 and not unexplained_pairs:
            self._exclude(degraded_nodes[0], benchmark, output)
            return True
        if degraded_nodes:
            nodes = ", ".join(self._describe(node) for node in degraded_nodes)
            self._record(
                f"INFRASTRUCTURE WARNING: degraded nodes after {benchmark} exceeded the baseline: {nodes}. "
                "Not excluding any: the spare only replaces a single degraded node that explains every slow pair"
            )
        return False

    def _describe(self, node):
        return f"{node} (instance {self._scheduler_commands.get_node_instance_id(node)})"

    def _record(self, message):
        """Log the warning and keep every warning of the run in one file, so that it can be reported to EC2."""
        logging.warning(message)
        self._report += f"{message}\n"
        write_file(
            dirname=f"{self._output_dir}/osu-results",
            filename=f"{self._file_prefix}-degraded-nodes.out",
            content=self._report,
        )

    def _exclude(self, node, benchmark, output):
        """Keep the node out of later jobs and record its instance id."""
        self._excluded.append(node)
        self._record(
            f"INFRASTRUCTURE WARNING: node {self._describe(node)} is degraded and was excluded "
            f"after {benchmark} exceeded the baseline, the spare node takes its place"
        )
        # The verdict is taken on the measurement without the node, so keep the one it was excluded for.
        write_file(
            dirname=f"{self._output_dir}/osu-results",
            filename=f"{self._file_prefix}-{benchmark}-before-excluding-{node}.out",
            content=output,
        )


def _find_degraded_nodes(
    nodes, remote_command_executor, scheduler_commands, test_datadir, output_dir, slots_per_instance, partition
):
    """Return the degraded nodes, and the slow pairs that no degraded node explains.

    Round 1 measures the bandwidth of every node with a partner at the same time, so that every link is
    loaded as in the collective, and compares each pair to the median pair. Round 2 tells apart the two
    nodes of every slow pair by pairing each of them with a node from the fastest pairs: a node that is
    still slow there is degraded. A regression slows every pair alike, so no pair is slow and no node is
    returned.
    """
    if len(nodes) < 4 or len(nodes) % 2:
        logging.warning(f"Cannot look for a degraded node among {len(nodes)} nodes")
        return [], []

    def measure(pairs):
        return _measure_node_pairs(
            pairs, remote_command_executor, scheduler_commands, test_datadir, output_dir, slots_per_instance, partition
        )

    half = len(nodes) // 2
    scores = measure([(nodes[i], nodes[i + half]) for i in range(half)])
    threshold = statistics.median(scores.values()) * (1 - SLOW_PAIR_THRESHOLD)
    slow_pairs = [pair for pair, score in scores.items() if score < threshold]
    logging.info(f"Node pair bandwidth (MB/s), slow below {threshold:.0f}: {scores}")
    if not slow_pairs:
        logging.warning("Found no slow node pair")
        return [], []

    # Fewer than half of the pairs can be below the median, so the healthy pairs always have
    # enough nodes to give every suspect its own partner and measure all the suspects at once.
    reference_nodes = [
        node for pair in sorted(scores, key=scores.get, reverse=True) if pair not in slow_pairs for node in pair
    ]
    suspects = [node for pair in slow_pairs for node in pair]
    suspect_scores = measure(list(zip(suspects, reference_nodes)))
    logging.info(f"Suspect node bandwidth (MB/s) against healthy nodes, slow below {threshold:.0f}: {suspect_scores}")
    degraded_nodes = [suspect for (suspect, _), score in suspect_scores.items() if score < threshold]
    # A pair that is slow only together has no degraded node of its own, which leaves its slowdown unexplained.
    unexplained_pairs = [pair for pair in slow_pairs if not set(pair) & set(degraded_nodes)]
    return degraded_nodes, unexplained_pairs


def _measure_node_pairs(
    pairs, remote_command_executor, scheduler_commands, test_datadir, output_dir, slots_per_instance, partition
):
    """Run osu_mbw_mr on every pair of nodes at the same time and return the bandwidth of each pair.

    The bandwidth of a pair is the lower of its two directions. A pair whose job fails scores 0,
    because a node that cannot run the benchmark is as much a suspect as a slow one.
    """
    compile_osu("openmpi", remote_command_executor)
    # One script for every pair: the nodes are passed as arguments, so it is rendered and logged only once.
    submission_script = test_datadir / "osu_node_pair_submit_openmpi_rendered.sh"
    copyfile(test_datadir / "osu_node_pair_submit_openmpi.sh", submission_script)
    render_jinja_template(
        template_file_path=submission_script,
        osu_benchmark_version=OSU_BENCHMARK_VERSION,
        slots_per_instance=slots_per_instance,
    )
    jobs = {}
    for node_a, node_b in pairs:
        output_file = f"/shared/osu_node_pair_{node_a}_{node_b}.out"
        result = scheduler_commands.submit_script(
            str(submission_script),
            script_args=[node_a, node_b, output_file],
            nodes=2,
            slots=2 * slots_per_instance,
            host=f"{node_a},{node_b}",
            partition=partition,
        )
        jobs[(node_a, node_b)] = (scheduler_commands.assert_job_submitted(result.stdout), output_file)

    scores = {}
    for pair, (job_id, output_file) in jobs.items():
        try:
            scheduler_commands.wait_job_completed(job_id, timeout=NODE_PAIR_TIMEOUT)
            scheduler_commands.assert_job_succeeded(job_id)
        except Exception as e:
            logging.warning(f"Node pair {pair} measurement failed: {e}")
            scheduler_commands.cancel_job(job_id)
            scores[pair] = 0.0
            continue
        output = remote_command_executor.run_remote_command(f"cat {output_file}").stdout
        write_file(dirname=f"{output_dir}/osu-results/node-pairs", filename=f"{pair[0]}-{pair[1]}.out", content=output)
        scores[pair] = _node_pair_bandwidth(output)
    return scores


def _node_pair_bandwidth(output):
    """Return the lower of the peak bandwidths of the two directions, 0 if a direction reported nothing."""
    peaks = []
    for direction in output.split("# Direction:")[1:]:
        bandwidths = [float(bandwidth) for bandwidth in re.findall(r"^\s*\d+\s+(\d+\.\d+)", direction, re.MULTILINE)]
        peaks.append(max(bandwidths, default=0.0))
    return min(peaks) if len(peaks) == 2 else 0.0


def _test_osu_benchmarks_multiple_bandwidth(
    instance,
    remote_command_executor,
    scheduler_commands,
    test_datadir,
    output_dir,
    os,
    slots_per_instance,
    network_interfaces_count,
    node_exclusion,
    partition=None,
):
    instance_bandwidth_dict = {
        # Bandwidth is expressed here in MBps.
        # Baseline does not reflect the theoretical max bandwidth declared by EC2 because
        # the way we run OSU with OpenMPI does not leverage the full bandwidth.
        # As long as we do not fix the way we run OSU, this baseline reflects values
        # that we considered ok with such limitation.
        #
        # Expected bandwidth for p4d and p4de (4 * 100 Gbps NICS -> declared NetworkPerformance 400 Gbps):
        # OMPI 4.1.0: ~330Gbps = 41250MB/s with Placement Group
        # OMPI 4.1.0: ~252Gbps = 31550MB/s without Placement Group
        # OMPI 4.0.5: ~95Gbps = 11875MB/s with Placement Group
        "p4d.24xlarge": 30000,  # Equivalent to a theoretical maximum of a single 240Gbps card
        # 4 100 Gbps NICS -> declared NetworkPerformance 400 Gbps
        "p4de.24xlarge": 30000,  # Equivalent to a theoretical maximum of a single 240Gbps card
        # 2 up to 170 Gbps NICS -> declared NetworkPerformance 200 Gbps
        "hpc6id.32xlarge": 23000,  # Equivalent to a theoretical maximum of a single 184Gbps card
        # 8 100 Gbps NICS -> declared NetworkPerformance 800 Gbps
        "trn1.32xlarge": 80000,  # Equivalent to a theoretical maximum of a single 640Gbps card
        # 32 100 Gbps NICS -> declared NetworkPerformance 3200 Gbps = 400000MBps (80% is 320000MBps)
        "p5en.48xlarge": 320000,
        # 8 200 Gbps NICS -> declared NetworkPerformance 3200 Gbps = 400000MBps (acceptable is 58% ~= 232000 MBps)
        "p6-b200.48xlarge": 232000,
    }
    num_instances = 2
    mpi_version = "openmpi"
    benchmark_name = "osu_mbw_mr"
    run_individual_osu_benchmark(
        mpi_version,
        "mbw_mr",
        benchmark_name,
        partition,
        remote_command_executor,
        scheduler_commands,
        num_instances,
        slots_per_instance,
        network_interfaces_count,
        test_datadir,
        other_options=node_exclusion.sbatch_options(),
    )

    output_file = f"/shared/{benchmark_name}.out"
    output = remote_command_executor.run_remote_command(f"cat {output_file}").stdout

    logging.info(output)
    write_file(
        dirname=f"{output_dir}/osu-results",
        filename=f"{os}-{instance}-{mpi_version}-{benchmark_name}.out",
        content=output,
    )

    max_bandwidth = remote_command_executor.run_remote_command(
        f"cat {output_file} | tail -n +4 | awk '{{print $2}}' | sort -n | tail -n 1"
    ).stdout

    expected_bandwidth = instance_bandwidth_dict.get(instance)
    if expected_bandwidth is None:
        pytest.fail(f"Instance {instance} is not valid for multiple bandwidth tests")

    assert_that(float(max_bandwidth)).is_greater_than(expected_bandwidth)


def _measurements_per_packet_size(benchmark_name, output):
    """Group the measurements found in the output by packet size, keeping every repetition."""
    if benchmark_name == "osu_barrier":
        # osu_barrier outputs only a single latency value without packet size
        return {None: [float(match) for match in re.findall(r"^\s+(\d+\.\d+)\s*$", output, re.MULTILINE)]}
    by_size = {}
    for packet_size, value in re.findall(r"(\d+)\s+(\d+)\.", output):
        by_size.setdefault(packet_size, []).append(int(value))
    return by_size


def _osu_result(benchmark_name, by_size, select):
    """Shape the selected measurement of each packet size the way a single run reports it."""
    if benchmark_name == "osu_barrier":
        return str(select(by_size[None])) if by_size[None] else None
    return [(packet_size, str(int(select(values)))) for packet_size, values in by_size.items()]


def _reduce_osu_output(benchmark_name, output):
    """Parse the benchmark output, reducing repeated measurements of the same packet size to their median."""
    by_size = _measurements_per_packet_size(benchmark_name, output)
    return _osu_result(benchmark_name, by_size, statistics.median)


def _push_osu_measurements(benchmark_name, output, instance, os, mpi_version, num_instances):
    """Record every repetition, not only the median the verdict is taken on.

    The spike that caused the re-measurement only exists in the repetition it happened in, so
    recording just the median would drop the one signal a later investigation needs.
    """
    by_size = _measurements_per_packet_size(benchmark_name, output)
    repetitions = {len(values) for values in by_size.values()}
    count = next(iter(repetitions)) if len(repetitions) == 1 else 0
    if count:
        results = [_osu_result(benchmark_name, by_size, itemgetter(repetition)) for repetition in range(count)]
    else:
        # Nothing was measured, or the repetitions are ragged and cannot be told apart.
        results = [_osu_result(benchmark_name, by_size, statistics.median)]
    for result in results:
        push_result_to_dynamodb(f"OSU_{benchmark_name}", result, instance, os, mpi_version, num_instances)


def _warn_on_missing_repetitions(benchmark_name, output, expected):
    """A missing repetition would silently weaken the median the verdict is taken on."""
    counts = {len(values) for values in _measurements_per_packet_size(benchmark_name, output).values()}
    if counts != {expected}:
        logging.warning(
            f"{benchmark_name} was expected to report {expected} measurements per packet size, got {sorted(counts)}"
        )


def _check_osu_benchmarks_results(
    test_datadir, output_dir, os, instance, mpi_version, benchmark_name, num_instances, output, report=True
):
    """Evaluate the measurement against the baseline.

    A benchmark that is measured again is evaluated twice, so report=False suppresses everything
    but the verdict and only the output the verdict is finally taken from gets reported.
    """
    if report:
        logging.info(output)
        write_file(
            dirname=f"{output_dir}/osu-results",
            filename=f"{os}-{instance}-{mpi_version}-{benchmark_name}.out",
            content=output,
        )
    # Check avg latency for all packet sizes
    failure_mask = []
    evaluation_output = ""
    result = _reduce_osu_output(benchmark_name, output)
    if report:
        _push_osu_measurements(benchmark_name, output, instance, os, mpi_version, num_instances)
    baseline_file_path = test_datadir / "osu_benchmarks" / "results" / os / instance / mpi_version / benchmark_name
    if baseline_file_path.exists():
        with open(str(baseline_file_path), encoding="utf-8") as baseline_file:
            baseline = baseline_file.read()
        for packet_size, value in result:
            previous_result_match = re.search(rf"{packet_size}\s+(\d+)\.", baseline)
            previous_result = previous_result_match.group(1) if previous_result_match else None

            if previous_result is None:
                logging.warning(f"Previous result for {benchmark_name} with packet size {packet_size} not found")
                continue

            if benchmark_name == "osu_bibw":
                # Invert logic because osu_bibw is in MB/s
                tolerated_value = float(previous_result) - (float(previous_result) * 0.2)
                is_failure = int(value) < tolerated_value
            else:
                multiplier = 0.3 if benchmark_name == "osu_latency" else 0.2
                tolerated_value = float(previous_result) + max(float(previous_result) * multiplier, 10)

                is_failure = int(value) > tolerated_value

            percentage_diff = (float(value) - float(tolerated_value)) / float(tolerated_value) * 100

            outcome = "DEGRADATION" if is_failure else "IMPROVEMENT"

            message = (
                f"{outcome} : {mpi_version} - {benchmark_name} - packet size {packet_size}: "
                f"tolerated: {tolerated_value}, current: {value}, percentage_diff: {percentage_diff}%"
            )

            evaluation_output += f"\n{message}"

            failure_mask.append(is_failure)

            if report:
                if is_failure:
                    logging.error(message)
                else:
                    logging.info(message)
        if report:
            write_file(
                dirname=f"{output_dir}/osu-results",
                filename=f"{os}-{instance}-{mpi_version}-{benchmark_name}-evaluation.out",
                content=evaluation_output,
            )

    return failure_mask


def _has_failure_cluster(failure_mask, window_size=4, min_failures=3):
    """
    Detect clustered failures using a rolling window.

    Instead of counting total failures across all packet sizes, look for clusters
    of failures in consecutive packet sizes. This catches real regressions in a
    specific packet-size range while ignoring scattered noise.

    A benchmark is considered failed if any window of `window_size` consecutive
    packet sizes contains at least `min_failures` failures.
    """
    if not failure_mask:
        return False
    if len(failure_mask) < window_size:
        return sum(failure_mask) >= min(min_failures, len(failure_mask))
    for i in range(len(failure_mask) - window_size + 1):
        if sum(failure_mask[i : i + window_size]) >= min_failures:  # noqa: E203
            return True
    return False
