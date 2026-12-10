# Copyright 2026 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import json
import logging

import boto3
import pytest
import yaml
from assertpy import assert_that, soft_assertions
from jinja2 import DebugUndefined
from jinja2.sandbox import SandboxedEnvironment
from remote_command_executor import RemoteCommandExecutor
from retrying import retry
from time_utils import minutes, seconds
from utils import generate_stack_name

from tests.common.assertions import assert_head_node_is_running
from tests.common.utils import (
    generate_random_string,
    retrieve_latest_ami,
    run_gpu_workload,
    wait_for_build_image_complete,
)

HEAD_NODE_INSTANCE_TYPE = "c5.xlarge"

QUEUE_NAME = "q1"
COMPUTE_RESOURCE_NAME = "cr1"

# Software versions installed by the component. The test injects these values into the AWSTOE
# constants of the component document (placeholder markers in update-nvidia.yaml) and
# asserts the same versions on the cluster nodes.
NVIDIA_DRIVER_VERSION = "595.91.07"
# The CUDA release must be compatible with the installed driver. See NVIDIA's forward compatibility
# guidance to pick the right CUDA version for a given driver:
# https://docs.nvidia.com/deploy/cuda-compatibility/latest/forward-compatibility.html#use-the-right-cuda-forward-compatibility-package
CUDA_VERSION = "13.2.2"
# Driver version NVIDIA embeds in the CUDA local-repo installer filename for this CUDA release.
CUDA_RELEASE_NVIDIA_VERSION = "595.71.05"
CUDA_RELEASE = ".".join(CUDA_VERSION.split(".")[:2])
# NVLSM (NVLink Subnet Manager) is versioned independently of the driver and installed at the version
# bundled in the NVIDIA driver local repo for NVIDIA_DRIVER_VERSION. To determine it, register that
# local repo (nvidia-driver-local-repo-amzn2023-<NVIDIA_DRIVER_VERSION>) and run
# `dnf --showduplicates list nvlsm`, then pin the reported version here.
NVLSM_BUNDLED_VERSION = "2025.10.14"
GDRCOPY_VERSION = "2.6"
# SHA256 of the GDRCopy release tarball (https://github.com/NVIDIA/gdrcopy/archive/refs/tags/v<GDRCOPY_VERSION>.tar.gz).
GDRCOPY_SHA256 = "c9eaf0593567ac5765d04c48cf7923dacb2644240b35bb5f025edb3bde1d5b4f"
DCGM_VERSION = "4.6.1-1"

# Packages whose version must match the NVIDIA driver version exactly.
DRIVER_ALIGNED_PACKAGES = ["nvidia-fabricmanager", "nvidia-imex"]

# Upgrade methods, selected via the test's "flags" dimension. The "devsettings" flag installs the
# stack via the pcluster cookbook driven by custom chef attributes; otherwise a custom EC2 Image
# Builder component is used.
# The "devsettings" method uses the dependencies.yaml override format (cluster.<name> with its version and files),
# introduced with ParallelCluster 3.17.0; earlier versions used per-dependency version and URL attributes.
UPGRADE_METHOD_COMPONENT = "component"
UPGRADE_METHOD_DEVSETTINGS = "devsettings"


@pytest.fixture()
def nvidia_stack_component(region, request):
    """Manage the creation/deletion of the EC2 Image Builder component with the NVIDIA upgrade procedure."""
    imagebuilder_client = boto3.client("imagebuilder", region_name=region)
    component_arn = None

    def _create_component(component_document):
        nonlocal component_arn
        # Random suffix to avoid name+version clashes across concurrent test runs in the same account/region.
        component_name = f"update-nvidia-{generate_random_string()}"
        logging.info("Creating Image Builder component %s", component_name)
        response = imagebuilder_client.create_component(
            name=component_name,
            semanticVersion="1.0.0",
            platform="Linux",
            data=component_document,
        )
        component_arn = response["componentBuildVersionArn"]
        logging.info("Created Image Builder component %s", component_arn)
        return component_arn

    yield _create_component

    if component_arn and not request.config.getoption("no_delete"):
        logging.info("Deleting Image Builder component %s", component_arn)
        imagebuilder_client.delete_component(componentBuildVersionArn=component_arn)
        logging.info("Deleted Image Builder component %s", component_arn)
    elif component_arn:
        logging.warning("Skipping deletion of Image Builder component %s because --no-delete is set", component_arn)


@pytest.mark.usefixtures("scheduler")
def test_upgrade_nvidia_software(
    region,
    os,
    instance,
    architecture,
    test_datadir,
    pcluster_config_reader,
    images_factory,
    clusters_factory,
    scheduler_commands_factory,
    nvidia_stack_component,
    flags,
    request,
):
    """
    Validate the tutorial procedure to upgrade the NVIDIA software stack via a custom AMI.

    The upgrade is exercised in one of two fashions, selected via the "flags" dimension (defaulting
    to the component method when the "devsettings" flag is absent):
      - default: a custom EC2 Image Builder component installs driver, NVLink stack and CUDA from the
        NVIDIA local repositories, with the versions injected into its AWSTOE constants.
      - "devsettings": the image is built with DevSettings.Cookbook.ExtraChefAttributes overriding
        the NVIDIA dependencies of the cookbook dependencies.yaml (version and files), so the
        ParallelCluster cookbook installs the requested versions.

    Steps:
    1. Build the image config for the selected upgrade method (creating the Image Builder component
       for the "component" method), using the official vanilla OS AMI as parent.
    2. Build a custom AMI with `pcluster build-image`.
    3. Wait for the AMI produced by the build to be available in EC2.
    4. Create a cluster using the custom AMI, with a static GPU compute node.
    5. Assert the NVIDIA software versions (driver, CUDA, Fabric Manager, IMEX, NVLSM)
       on the GPU compute node are the ones installed by the component.
    6. Run a GPU workload through the scheduler, reusing the shared CUDA samples job script
       (tests/common/data/gpu_job.sh), and assert it succeeds.
    7. Teardown is managed by the fixtures (cluster, image and Image Builder component).
    """
    # Step 1: build the image config for the selected upgrade method, using the official vanilla OS
    # AMI as parent image. "component" installs the stack via a custom EC2 Image Builder component;
    # "devsettings" injects custom chef attributes that drive the pcluster cookbook's NVIDIA install.
    upgrade_method = UPGRADE_METHOD_DEVSETTINGS if UPGRADE_METHOD_DEVSETTINGS in flags else UPGRADE_METHOD_COMPONENT
    logging.info(
        "Installing NVIDIA driver %s and CUDA %s via the '%s' method",
        NVIDIA_DRIVER_VERSION,
        CUDA_VERSION,
        upgrade_method,
    )
    parent_image = retrieve_latest_ami(region, os, ami_type="official", architecture=architecture)
    image_id = generate_stack_name("integ-tests-upgrade-nvidia", request.config.getoption("stackname_suffix"))
    if upgrade_method == UPGRADE_METHOD_COMPONENT:
        component_document = _render_component_document(test_datadir, architecture)
        component_arn = nvidia_stack_component(component_document)
        image_config = pcluster_config_reader(
            config_file="image.config.yaml",
            parent_image=parent_image,
            build_instance_type=instance,
            component_arn=component_arn,
        )
    else:
        image_config = pcluster_config_reader(
            config_file="devsettings.image.config.yaml",
            parent_image=parent_image,
            build_instance_type=instance,
            extra_chef_attributes=json.dumps(_devsettings_extra_chef_attributes(os, architecture)),
        )

    # Step 2: build the custom AMI with pcluster build-image.
    image = images_factory(image_id, image_config, region)
    wait_for_build_image_complete(image, request.config.getoption("output_dir"))

    # Step 3: the build produced an AMI; wait for it to be available in EC2.
    assert_that(image.ec2_image_id).described_as("EC2 AMI id from the image build").is_not_none()
    _wait_for_ami_available(region, image.ec2_image_id)

    # Step 4: create a cluster using the custom AMI.
    cluster_config = pcluster_config_reader(
        custom_ami=image.ec2_image_id,
        head_node_instance_type=HEAD_NODE_INSTANCE_TYPE,
        queue_name=QUEUE_NAME,
        compute_resource_name=COMPUTE_RESOURCE_NAME,
    )
    cluster = clusters_factory(cluster_config)
    assert_head_node_is_running(region, cluster)

    # Step 5: assert the NVIDIA software versions on the GPU compute node.
    compute_node_ip = cluster.get_compute_nodes_private_ip(QUEUE_NAME, COMPUTE_RESOURCE_NAME)[0]
    compute_remote_command_executor = RemoteCommandExecutor(cluster, compute_node_ip=compute_node_ip)
    _assert_nvidia_stack_versions(compute_remote_command_executor, NVIDIA_DRIVER_VERSION, CUDA_RELEASE)

    # Step 6: run a GPU workload through the scheduler and assert it succeeds.
    remote_command_executor = RemoteCommandExecutor(cluster)
    scheduler_commands = scheduler_commands_factory(remote_command_executor)
    run_gpu_workload(scheduler_commands, partition=QUEUE_NAME)

    # Step 7: teardown is managed by clusters_factory, images_factory and nvidia_stack_component.


# NVIDIA platform of the local repos and CUDA repositories for the RPM-based OSes this test runs on.
NVIDIA_RPM_PLATFORMS = {
    "alinux2023": "amzn2023",
    "rhel8": "rhel8",
    "rocky8": "rhel8",
    "rhel9": "rhel9",
    "rocky9": "rhel9",
}


def _devsettings_extra_chef_attributes(os, architecture):
    """Return the ExtraChefAttributes that make the cookbook install the NVIDIA stack versions of this test.

    Each dependency is overridden with its version and the files this node installs (the build runs on a single
    OS and architecture, so the records need no os/arch selector). Files downloaded from their own URL may come
    without a sha256; the build log warns that they are not checked.
    """
    if os not in NVIDIA_RPM_PLATFORMS:
        raise ValueError(f"The devsettings method supports {sorted(NVIDIA_RPM_PLATFORMS)}, not {os}")
    platform = NVIDIA_RPM_PLATFORMS[os]
    rpm_arch = {"x86_64": "x86_64", "arm64": "aarch64"}[architecture]
    repo_arch = {"x86_64": "x86_64", "arm64": "sbsa"}[architecture]
    cuda_dash = CUDA_RELEASE.replace(".", "-")
    nvidia = "https://developer.download.nvidia.com/compute"
    driver_rpm = f"nvidia-driver-local-repo-{platform}-{NVIDIA_DRIVER_VERSION}-1.0-1.{rpm_arch}.rpm"
    cuda_rpm = f"cuda-repo-{platform}-{cuda_dash}-local-{CUDA_VERSION}_{CUDA_RELEASE_NVIDIA_VERSION}-1.{rpm_arch}.rpm"
    cuda_major = CUDA_VERSION.split(".")[0]
    # DCGM 4.6 is two packages: core and the build for the CUDA major (later versions split into more packages,
    # each of which must be listed).
    dcgm_packages = ["datacenter-gpu-manager-4-core", f"datacenter-gpu-manager-4-cuda{cuda_major}"]

    def files(*urls, sha256=None):
        return [{"download_url": url, **({"sha256": sha256} if sha256 else {})} for url in urls]

    return {
        "cluster": {
            "nvidia": {"enabled": "yes"},
            "nvidia_driver": {
                "version": NVIDIA_DRIVER_VERSION,
                "files": files(f"{nvidia}/nvidia-driver/{NVIDIA_DRIVER_VERSION}/local_installers/{driver_rpm}"),
            },
            "cuda": {
                "version": CUDA_VERSION,
                "files": files(f"{nvidia}/cuda/{CUDA_VERSION}/local_installers/{cuda_rpm}"),
            },
            "cuda_samples": {
                "version": CUDA_RELEASE,
                "files": files(f"https://github.com/NVIDIA/cuda-samples/archive/refs/tags/v{CUDA_RELEASE}.tar.gz"),
            },
            "gdrcopy": {
                "version": GDRCOPY_VERSION,
                "files": files(
                    f"https://github.com/NVIDIA/gdrcopy/archive/refs/tags/v{GDRCOPY_VERSION}.tar.gz",
                    sha256=GDRCOPY_SHA256,
                ),
            },
            "dcgm": {
                "version": DCGM_VERSION,
                "files": files(
                    *(
                        f"{nvidia}/cuda/repos/{platform}/{repo_arch}/{package}-{DCGM_VERSION}.{rpm_arch}.rpm"
                        for package in dcgm_packages
                    )
                ),
            },
        }
    }


def _render_component_document(test_datadir, architecture):
    """
    Render the component document template, injecting the software versions into its constants.

    The template is the tutorial component document with lowercase jinja variables as the values
    of its AWSTOE constants section; every other line is identical to the tutorial document.
    Injecting the values here keeps the test as the single source of truth for the expected
    versions, instead of parsing them back out of the component.

    The jinja environment uses DebugUndefined so that the uppercase AWSTOE constant references
    used by the document steps ("{{ NVIDIA_DRIVER_VERSION }}"), being undefined jinja variables,
    are re-emitted verbatim instead of blanked: they must reach Image Builder untouched, since
    AWSTOE resolves them at build time.
    """
    expected_constants = {
        "NVIDIA_DRIVER_VERSION": NVIDIA_DRIVER_VERSION,
        # The NVIDIA installers use "aarch64" for arm64.
        "ARCH": {"x86_64": "x86_64", "arm64": "aarch64"}[architecture],
        "CUDA_VERSION": CUDA_VERSION,
        "CUDA_RELEASE_NVIDIA_VERSION": CUDA_RELEASE_NVIDIA_VERSION,
        "GDRCOPY_VERSION": GDRCOPY_VERSION,
        "DCGM_VERSION": DCGM_VERSION,
    }
    template = SandboxedEnvironment(undefined=DebugUndefined).from_string(
        (test_datadir / "update-nvidia.yaml").read_text()
    )
    document = template.render(**{name.lower(): value for name, value in expected_constants.items()})

    # Guard: the constants of the rendered document must carry exactly the injected values
    # (catches blanked or misnamed jinja variables).
    rendered_constants = {
        name: attrs["value"] for item in yaml.safe_load(document).get("constants", []) for name, attrs in item.items()
    }
    assert_that(rendered_constants).described_as("rendered component constants").is_equal_to(expected_constants)
    return document


@retry(
    retry_on_result=lambda state: state != "available",
    wait_fixed=seconds(30),
    stop_max_delay=minutes(15),
)
def _wait_for_ami_available(region, ec2_image_id):
    """Wait for the AMI produced by the build to reach the "available" state in EC2."""
    images = boto3.client("ec2", region_name=region).describe_images(ImageIds=[ec2_image_id]).get("Images")
    state = images[0]["State"] if images else None
    logging.info("AMI %s state: %s", ec2_image_id, state)
    return state


def _assert_nvidia_stack_versions(remote_command_executor, driver_version, cuda_release):
    """Assert driver, CUDA, NVLink stack, GDRCopy and DCGM versions on the node (must run on a GPU node)."""

    def _run(command):
        return remote_command_executor.run_remote_command(command).stdout.strip()

    with soft_assertions():
        # NVIDIA driver: both the installed kernel module and the one loaded by the running GPU.
        assert_that(_run("modinfo -F version nvidia")).described_as("installed nvidia kernel module").is_equal_to(
            driver_version
        )
        assert_that(_run("nvidia-smi --query-gpu=driver_version --format=csv,noheader")).described_as(
            "driver loaded by nvidia-smi"
        ).is_equal_to(driver_version)

        # CUDA toolkit.
        assert_that(_run("/usr/local/cuda/bin/nvcc --version")).described_as("nvcc release").contains(
            f"release {cuda_release}"
        )

        # NVLink software stack: Fabric Manager and IMEX must match the driver version exactly;
        # NVLSM is installed at the version bundled in the driver local repository.
        for package in DRIVER_ALIGNED_PACKAGES:
            assert_that(_run(f"rpm -q --qf '%{{VERSION}}' {package}")).described_as(package).is_equal_to(driver_version)
        assert_that(_run("rpm -q --qf '%{VERSION}' nvlsm")).described_as("nvlsm").is_equal_to(NVLSM_BUNDLED_VERSION)

        # GDRCopy: the built-from-source RPM and its kernel module package.
        assert_that(_run("rpm -q --qf '%{VERSION}' gdrcopy")).described_as("gdrcopy").is_equal_to(GDRCOPY_VERSION)
        assert_that(_run("rpm -q --qf '%{VERSION}' gdrcopy-kmod")).described_as("gdrcopy-kmod").is_equal_to(
            GDRCOPY_VERSION
        )

        # DCGM: the dcgmi core package must match the installed version and its CLI must run
        assert_that(_run("rpm -q --qf '%{VERSION}-%{RELEASE}' datacenter-gpu-manager-4-core")).described_as(
            "datacenter-gpu-manager-4-core"
        ).is_equal_to(DCGM_VERSION)
        assert_that(_run("dcgmi --version")).described_as("dcgmi --version").is_not_empty()
