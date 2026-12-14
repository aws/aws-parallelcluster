#!/bin/bash
set -e
module load openmpi

NODE_A=$1
NODE_B=$2
OUTPUT_FILE=$3
OSU_BENCHMARK_VERSION={{ osu_benchmark_version }}
SLOTS_PER_NODE={{ slots_per_instance }}
BENCHMARK=/shared/openmpi/osu-micro-benchmarks-${OSU_BENCHMARK_VERSION}/mpi/pt2pt/osu_mbw_mr

# osu_mbw_mr pairs rank i with rank i + N/2 and only the first half of the ranks sends, so one run measures
# a single direction. A rankfile pins the first half to the sender node, and the pair is measured both ways
# so that a node that is slow only when sending or only when receiving is caught.
run_direction() {
  local sender=$1
  local receiver=$2
  local rankfile
  rankfile=$(mktemp)
  for i in $(seq 0 $((SLOTS_PER_NODE - 1))); do
    echo "rank ${i}=${sender} slot=${i}"
  done > "${rankfile}"
  for i in $(seq 0 $((SLOTS_PER_NODE - 1))); do
    echo "rank $((SLOTS_PER_NODE + i))=${receiver} slot=${i}"
  done >> "${rankfile}"
  echo "# Direction: ${sender} -> ${receiver}"
  mpirun --mca btl_tcp_if_exclude lo -np $((2 * SLOTS_PER_NODE)) --rankfile "${rankfile}" "${BENCHMARK}"
  rm -f "${rankfile}"
}

env
{
  run_direction "${NODE_A}" "${NODE_B}"
  run_direction "${NODE_B}" "${NODE_A}"
} > "${OUTPUT_FILE}"
