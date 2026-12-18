# Copyright 2021 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You may not use this file except in compliance with
# the License. A copy of the License is located at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "LICENSE.txt" file accompanying this file. This file is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES
# OR CONDITIONS OF ANY KIND, express or implied. See the License for the specific language governing permissions and
# limitations under the License.
import os
from enum import Enum

OSU_BENCHMARK_VERSION = "5.7.1"

REPOSITORY_ROOT = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..")

UNSUPPORTED_OSES_FOR_DCV = []

# Values of the "flags" dimension in the tests config files.
# Capacity fallback may substitute the instance type with any EFA-capable instance type.
FLAG_ANY_EFA_INSTANCES = "any-efa-instances"
# Compute nodes and capacity reservations do not use a placement group.
FLAG_NO_PLACEMENT_GROUP = "no-placement-group"


class NodeType(Enum):
    """Categories of nodes."""

    HEAD_NODE = "HeadNode"
    LOGIN_NODES = "LoginNodes"
    COMPUTE_NODES = "ComputeNodes"
