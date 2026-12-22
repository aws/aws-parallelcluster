# Copyright 2021 Amazon.com, Inc. or its affiliates. All Rights Reserved.
#
# Licensed under the Apache License, Version 2.0 (the "License"). You may not use this file except in compliance
# with the License. A copy of the License is located at
#
# http://aws.amazon.com/apache2.0/
#
# or in the "LICENSE.txt" file accompanying this file. This file is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES
# OR CONDITIONS OF ANY KIND, express or implied. See the License for the specific language governing permissions and
# limitations under the License.
from collections import namedtuple

import pytest
from assertpy import assert_that

from pcluster.aws.aws_resources import (
    CAPACITY_BLOCK_REQUESTED_QUANTITY_TAG_KEY,
    CapacityReservationInfo,
    ImageInfo,
    InstanceTypeInfo,
)
from pcluster.aws.common import AWSClientError
from pcluster.config.cluster_config import CapacityReservationTarget, PlacementGroup
from pcluster.config.common import CapacityType, Resource
from pcluster.validators.common import FailureLevel
from pcluster.validators.ec2_validators import (
    AmiOsCompatibleValidator,
    CapacityBlockHealthStatusValidator,
    CapacityReservationResourceGroupValidator,
    CapacityReservationSizeValidator,
    CapacityReservationValidator,
    CapacityTypeValidator,
    InstanceTypeAcceleratorManufacturerValidator,
    InstanceTypeBaseAMICompatibleValidator,
    InstanceTypeMemoryInfoValidator,
    InstanceTypeOSCompatibleValidator,
    InstanceTypePlacementGroupValidator,
    InstanceTypeValidator,
    KeyPairValidator,
    PlacementGroupCapacityReservationValidator,
    PlacementGroupCapacityTypeValidator,
    PlacementGroupNamingValidator,
    UltraserverCapacityBlockSizeValidator,
)
from tests.pcluster.aws.dummy_aws_api import mock_aws_api
from tests.pcluster.validators.utils import assert_failure_level, assert_failure_messages


@pytest.mark.parametrize(
    "instance_type, expected_message", [("t3.micro", None), ("c4.xlarge", None), ("c5.xlarge", "is not supported")]
)
def test_instance_type_validator(mocker, instance_type, expected_message):
    mock_aws_api(mocker)
    mocker.patch("pcluster.aws.ec2.Ec2Client.list_instance_types", return_value=["t3.micro", "c4.xlarge"])

    actual_failures = InstanceTypeValidator().execute(instance_type)
    assert_failure_messages(actual_failures, expected_message)


@pytest.mark.parametrize(
    "instance_type, instance_type_data, expected_message",
    [
        (
            "t3.medium",
            {
                "InstanceType": "t3.medium",
                "CurrentGeneration": True,
                "FreeTierEligible": False,
                "SupportedUsageClasses": ["on-demand", "spot"],
                "SupportedRootDeviceTypes": ["ebs"],
                "SupportedVirtualizationTypes": ["hvm"],
                "BareMetal": False,
                "Hypervisor": "xen",
                "ProcessorInfo": {
                    "SupportedArchitectures": ["i386", "x86_64"],
                    "SustainedClockSpeedInGhz": 2.3,
                },
                "VCpuInfo": {
                    "DefaultVCpus": 2,
                    "DefaultCores": 2,
                    "DefaultThreadsPerCore": 1,
                },
                "MemoryInfo": {"SizeInMiB": 4096},
                "InstanceStorageSupported": False,
                "EbsInfo": {
                    "EbsOptimizedSupport": "unsupported",
                    "EncryptionSupport": "supported",
                    "NvmeSupport": "unsupported",
                },
                "NetworkInfo": {
                    "NetworkPerformance": "Low to Moderate",
                    "MaximumNetworkInterfaces": 3,
                    "MaximumNetworkCards": 1,
                    "DefaultNetworkCardIndex": 0,
                    "NetworkCards": [
                        {
                            "NetworkCardIndex": 0,
                            "NetworkPerformance": "Low to Moderate",
                            "MaximumNetworkInterfaces": 3,
                        },
                    ],
                    "Ipv4AddressesPerInterface": 6,
                    "Ipv6AddressesPerInterface": 6,
                    "Ipv6Supported": True,
                    "EnaSupport": "unsupported",
                    "EfaSupported": False,
                    "EncryptionInTransitSupported": False,
                },
                "PlacementGroupInfo": {"SupportedStrategies": ["partition", "spread"]},
                "HibernationSupported": True,
                "BurstablePerformanceSupported": True,
                "DedicatedHostsSupported": False,
                "AutoRecoverySupported": True,
                "SupportedBootModes": ["legacy-bios"],
            },
            None,
        ),
        (
            "t3.medium",
            {
                "InstanceType": "t3.medium",
                "CurrentGeneration": True,
                "FreeTierEligible": False,
                "SupportedUsageClasses": ["on-demand", "spot"],
                "SupportedRootDeviceTypes": ["ebs"],
                "SupportedVirtualizationTypes": ["hvm"],
                "BareMetal": False,
                "Hypervisor": "xen",
                "ProcessorInfo": {
                    "SupportedArchitectures": ["i386", "x86_64"],
                    "SustainedClockSpeedInGhz": 2.3,
                },
                "VCpuInfo": {
                    "DefaultVCpus": 2,
                    "DefaultCores": 2,
                    "DefaultThreadsPerCore": 1,
                },
                "InstanceStorageSupported": False,
                "EbsInfo": {
                    "EbsOptimizedSupport": "unsupported",
                    "EncryptionSupport": "supported",
                    "NvmeSupport": "unsupported",
                },
                "NetworkInfo": {
                    "NetworkPerformance": "Low to Moderate",
                    "MaximumNetworkInterfaces": 3,
                    "MaximumNetworkCards": 1,
                    "DefaultNetworkCardIndex": 0,
                    "NetworkCards": [
                        {
                            "NetworkCardIndex": 0,
                            "NetworkPerformance": "Low to Moderate",
                            "MaximumNetworkInterfaces": 3,
                        },
                    ],
                    "Ipv4AddressesPerInterface": 6,
                    "Ipv6AddressesPerInterface": 6,
                    "Ipv6Supported": True,
                    "EnaSupport": "unsupported",
                    "EfaSupported": False,
                    "EncryptionInTransitSupported": False,
                },
                "PlacementGroupInfo": {"SupportedStrategies": ["partition", "spread"]},
                "HibernationSupported": True,
                "BurstablePerformanceSupported": True,
                "DedicatedHostsSupported": False,
                "AutoRecoverySupported": True,
                "SupportedBootModes": ["legacy-bios"],
            },
            "EC2 does not provide memory information for instance type 't3.medium'.",
        ),
        (
            "t3.medium",
            {
                "InstanceType": "t3.medium",
                "CurrentGeneration": True,
                "FreeTierEligible": False,
                "SupportedUsageClasses": ["on-demand", "spot"],
                "SupportedRootDeviceTypes": ["ebs"],
                "SupportedVirtualizationTypes": ["hvm"],
                "BareMetal": False,
                "Hypervisor": "xen",
                "ProcessorInfo": {
                    "SupportedArchitectures": ["i386", "x86_64"],
                    "SustainedClockSpeedInGhz": 2.3,
                },
                "VCpuInfo": {
                    "DefaultVCpus": 2,
                    "DefaultCores": 2,
                    "DefaultThreadsPerCore": 1,
                },
                "MemoryInfo": {},
                "InstanceStorageSupported": False,
                "EbsInfo": {
                    "EbsOptimizedSupport": "unsupported",
                    "EncryptionSupport": "supported",
                    "NvmeSupport": "unsupported",
                },
                "NetworkInfo": {
                    "NetworkPerformance": "Low to Moderate",
                    "MaximumNetworkInterfaces": 3,
                    "MaximumNetworkCards": 1,
                    "DefaultNetworkCardIndex": 0,
                    "NetworkCards": [
                        {
                            "NetworkCardIndex": 0,
                            "NetworkPerformance": "Low to Moderate",
                            "MaximumNetworkInterfaces": 3,
                        },
                    ],
                    "Ipv4AddressesPerInterface": 6,
                    "Ipv6AddressesPerInterface": 6,
                    "Ipv6Supported": True,
                    "EnaSupport": "unsupported",
                    "EfaSupported": False,
                    "EncryptionInTransitSupported": False,
                },
                "PlacementGroupInfo": {"SupportedStrategies": ["partition", "spread"]},
                "HibernationSupported": True,
                "BurstablePerformanceSupported": True,
                "DedicatedHostsSupported": False,
                "AutoRecoverySupported": True,
                "SupportedBootModes": ["legacy-bios"],
            },
            "EC2 does not provide memory information for instance type 't3.medium'.",
        ),
    ],
)
def test_instance_type_memory_info_validator(mocker, instance_type, instance_type_data, expected_message):
    mock_aws_api(mocker)
    mocker.patch("pcluster.aws.ec2.Ec2Client.list_instance_types", return_value=["t3.medium"])

    actual_failures = InstanceTypeMemoryInfoValidator().execute(instance_type, instance_type_data)
    assert_failure_messages(actual_failures, expected_message)


@pytest.mark.parametrize(
    "instance_type, parent_image, expected_message, ami_response, ami_side_effect, instance_response, "
    "instance_architectures",
    [
        (
            "c5.xlarge",
            "arn:aws:imagebuilder:us-east-1:aws:image/amazon-linux-2-x86/x.x.x",
            None,
            {
                "ImageId": "ami-0185634c5a8a37250",
                "Architecture": "x86_64",
                "Description": "AWS ParallelCluster AMI",
                "BlockDeviceMappings": [
                    {
                        "DeviceName": "/dev/xvda",
                        "Ebs": {
                            "DeleteOnTermination": True,
                            "SnapshotId": "snap-0a20b6671bc5e3ead",
                            "VolumeSize": 25,
                            "VolumeType": "gp2",
                            "Encrypted": False,
                        },
                    }
                ],
            },
            None,
            ["m6g.xlarge", "c5.xlarge"],
            ["x86_64"],
        ),
        (
            "m6g.xlarge",
            "ami-0185634c5a8a37250",
            "AMI ami-0185634c5a8a37250's architecture \\(x86_64\\) is incompatible with the architecture supported by "
            "the instance type m6g.xlarge chosen \\(\\['arm64'\\]\\). "
            "Use either a different AMI or a different instance type.",
            {
                "ImageId": "ami-0185634c5a8a37250",
                "Architecture": "x86_64",
                "Description": "AWS ParallelCluster AMI",
                "BlockDeviceMappings": [
                    {
                        "DeviceName": "/dev/xvda",
                        "Ebs": {
                            "DeleteOnTermination": True,
                            "SnapshotId": "snap-0a20b6671bc5e3ead",
                            "VolumeSize": 25,
                            "VolumeType": "gp2",
                            "Encrypted": False,
                        },
                    }
                ],
            },
            None,
            ["m6g.xlarge", "c5.xlarge"],
            ["arm64"],
        ),
        (
            "m6g.xlarge",
            "ami-000000000000",
            "Invalid image 'ami-000000000000'",
            None,
            AWSClientError(function_name="describe_image", message="error"),
            ["m6g.xlarge", "c5.xlarge"],
            ["arm64"],
        ),
        (
            "p4d.24xlarge",
            "ami-0185634c5a8a37250",
            "The instance type 'p4d.24xlarge' is not supported.",
            {
                "ImageId": "ami-0185634c5a8a37250",
                "Architecture": "x86_64",
                "Description": "AWS ParallelCluster AMI",
                "BlockDeviceMappings": [
                    {
                        "DeviceName": "/dev/xvda",
                        "Ebs": {
                            "DeleteOnTermination": True,
                            "SnapshotId": "snap-0a20b6671bc5e3ead",
                            "VolumeSize": 25,
                            "VolumeType": "gp2",
                            "Encrypted": False,
                        },
                    }
                ],
            },
            None,
            ["m6g.xlarge", "c5.xlarge"],
            [],
        ),
        (  # Test Nvidia OpenRM with AWS ParallelCluster AMI
            "p3.2xlarge",
            "ami-0185634c5a8a37250",
            "The instance type 'p3.2xlarge' is not supported by NVIDIA OpenRM drivers. "
            "OpenRM can only be used on any Turing or later GPU architectures. "
            "Please consider building a custom AMI with closed source NVIDIA drivers "
            "and then suppress this validator or using a different instance type.",
            {
                "ImageId": "ami-0185634c5a8a37250",
                "Architecture": "x86_64",
                "Description": "AWS ParallelCluster AMI",
                "BlockDeviceMappings": [
                    {
                        "DeviceName": "/dev/xvda",
                        "Ebs": {
                            "DeleteOnTermination": True,
                            "SnapshotId": "snap-0a20b6671bc5e3ead",
                            "VolumeSize": 25,
                            "VolumeType": "gp2",
                            "Encrypted": False,
                        },
                    }
                ],
            },
            None,
            ["p3.2xlarge", "c5.xlarge"],
            ["x86_64"],
        ),
        (  # Test Nvidia OpenRM with custom AMI with AMI description
            "p3.2xlarge",
            "ami-0185634c5a8a37250",
            None,
            {
                "ImageId": "ami-0185634c5a8a37250",
                "Architecture": "x86_64",
                "Description": "Custom AMI",
                "BlockDeviceMappings": [
                    {
                        "DeviceName": "/dev/xvda",
                        "Ebs": {
                            "DeleteOnTermination": True,
                            "SnapshotId": "snap-0a20b6671bc5e3ead",
                            "VolumeSize": 25,
                            "VolumeType": "gp2",
                            "Encrypted": False,
                        },
                    }
                ],
            },
            None,
            ["p3.2xlarge", "c5.xlarge"],
            ["x86_64"],
        ),
        (  # Test Nvidia OpenRM with custom AMI without AMI description
            "p3.2xlarge",
            "ami-0185634c5a8a37250",
            None,
            {
                "ImageId": "ami-0185634c5a8a37250",
                "Architecture": "x86_64",
                "Description": None,
                "BlockDeviceMappings": [
                    {
                        "DeviceName": "/dev/xvda",
                        "Ebs": {
                            "DeleteOnTermination": True,
                            "SnapshotId": "snap-0a20b6671bc5e3ead",
                            "VolumeSize": 25,
                            "VolumeType": "gp2",
                            "Encrypted": False,
                        },
                    }
                ],
            },
            None,
            ["p3.2xlarge", "c5.xlarge"],
            ["x86_64"],
        ),
    ],
)
def test_instance_type_base_ami_compatible_validator(
    mocker,
    instance_type,
    parent_image,
    expected_message,
    ami_response,
    ami_side_effect,
    instance_response,
    instance_architectures,
):
    mocker.patch("pcluster.imagebuilder_utils.get_ami_id", return_value="ami-0185634c5a8a37250")
    mock_aws_api(mocker)
    mocker.patch(
        "pcluster.aws.ec2.Ec2Client.describe_image", return_value=ImageInfo(ami_response), side_effect=ami_side_effect
    )
    mocker.patch("pcluster.aws.ec2.Ec2Client.list_instance_types", return_value=instance_response)
    mocker.patch("pcluster.aws.ec2.Ec2Client.get_supported_architectures", return_value=instance_architectures)
    actual_failures = InstanceTypeBaseAMICompatibleValidator().execute(instance_type=instance_type, image=parent_image)
    assert_failure_messages(actual_failures, expected_message)


@pytest.mark.parametrize(
    "instance_type, os, expected_message",
    [
        (
            "c5.xlarge",
            "rhel9",
            None,
        ),
        (
            "t3.micro",
            "rhel9",
            "It is not recommended to use instance type t3.micro with rhel9. "
            "If you want to use rhel9 it is recommended to use an instance type with at least 1.7 GB of memory.",
        ),
        (
            "t3.micro",
            "alinux2023",
            None,
        ),
        (
            "t3.nano",
            "rocky9",
            "It is not recommended to use instance type t3.nano with rocky9. "
            "If you want to use rocky9 it is recommended to use an instance type with at least 1.7 GB of memory.",
        ),
        (
            "p6e-gb200.36xlarge",
            "rocky8",
            "The instance type p6e-gb200.36xlarge is not officially supported with OS rocky8. "
            "Please use one of the following OS",
        ),
        (
            "p6e-gb200.36xlarge",
            "rocky9",
            None,
        ),
        (
            "p6-b300.WHATEVER_SIZE",
            "alinux2023",
            None,
        ),
    ],
)
def test_instance_type_os_compatible_validator(instance_type, os, expected_message):
    actual_failures = InstanceTypeOSCompatibleValidator().execute(instance_type=instance_type, os=os)
    assert_failure_messages(actual_failures, expected_message)


GoodKeyPairsDict = {"KeyPairs": [{"KeyType": "ed25519"}]}
BadKeyPairsDict = {"KeyPairs": [{"KeyType": "rsa"}]}


@pytest.mark.parametrize(
    "key_pair, ec2_return, os, side_effect, expected_message",
    [
        ("key-name", GoodKeyPairsDict, None, None, None),
        (None, None, None, None, "If you do not specify a key pair"),
        (
            "c5.xlarge",
            None,
            None,
            AWSClientError(function_name="describe_key_pair", message="does not exist"),
            "does not exist",
        ),
        ("key-name", GoodKeyPairsDict, "ubuntu2204", None, None),
        (
            "key-name",
            BadKeyPairsDict,
            "ubuntu2204",
            None,
            "ubuntu2204 does not support RSA keys. Please generate and use an ed25519 key",
        ),
        ("key-name", GoodKeyPairsDict, "ubuntu2404", None, None),
        (
            "key-name",
            BadKeyPairsDict,
            "ubuntu2404",
            None,
            "ubuntu2404 does not support RSA keys. Please generate and use an ed25519 key",
        ),
        ("key-name", GoodKeyPairsDict, "rhel8", None, None),
        ("key-name", BadKeyPairsDict, "rhel8", None, None),
        ("key-name", GoodKeyPairsDict, "alinux2023", None, None),
        ("key-name", BadKeyPairsDict, "alinux2023", None, None),
    ],
)
def test_key_pair_validator(mocker, key_pair, ec2_return, os, side_effect, expected_message):
    mock_aws_api(mocker)
    mocker.patch("pcluster.aws.ec2.Ec2Client.describe_key_pair", return_value=ec2_return, side_effect=side_effect)
    actual_failures = KeyPairValidator().execute(key_name=key_pair, os=os)
    assert_failure_messages(actual_failures, expected_message)


@pytest.mark.parametrize(
    "capacity_type, supported_usage_classes, capacity_reservation_id, expected_message",
    [
        (CapacityType.ONDEMAND, ["ondemand", "spot", "capacity-block"], None, None),
        (CapacityType.CAPACITY_BLOCK, ["ondemand", "spot", "capacity-block"], "cr-123456", None),
        (
            CapacityType.CAPACITY_BLOCK,
            ["ondemand", "spot", "capacity-block"],
            None,
            "Capacity Reservation id is required when using CAPACITY_BLOCK as capacity type",
        ),
        (CapacityType.SPOT, ["ondemand", "spot", "capacity-block"], None, None),
        (CapacityType.ONDEMAND, ["ondemand"], None, None),
        (CapacityType.SPOT, ["spot"], None, None),
        (CapacityType.CAPACITY_BLOCK, ["capacity-block"], "cr-123456", None),
        (
            CapacityType.CAPACITY_BLOCK,
            ["capacity-block"],
            None,
            "Capacity Reservation id is required when using CAPACITY_BLOCK as capacity type",
        ),
        (
            CapacityType.SPOT,
            [],
            None,
            "Could not check support for usage class 'spot' with instance type 'instance-type'",
        ),
        (
            CapacityType.ONDEMAND,
            [],
            None,
            "Could not check support for usage class 'ondemand' with instance type 'instance-type'",
        ),
        (CapacityType.SPOT, ["ondemand"], None, "Usage type 'spot' not supported with instance type 'instance-type'"),
        (
            CapacityType.ONDEMAND,
            ["spot"],
            None,
            "Usage type 'ondemand' not supported with instance type 'instance-type'",
        ),
        (
            CapacityType.CAPACITY_BLOCK,
            ["ondemand"],
            None,
            "Usage type 'capacity-block' not supported with instance type 'instance-type'",
        ),
        (
            CapacityType.CAPACITY_BLOCK,
            ["spot"],
            None,
            "Usage type 'capacity-block' not supported with instance type 'instance-type'",
        ),
    ],
)
def test_capacity_type_validator(
    mocker, capacity_type, supported_usage_classes, capacity_reservation_id, expected_message
):
    mock_aws_api(mocker)
    mocker.patch(
        "pcluster.aws.ec2.Ec2Client.get_instance_type_info",
        return_value=InstanceTypeInfo(
            {"InstanceType": "instance-type", "SupportedUsageClasses": supported_usage_classes}
        ),
    )
    actual_failures = CapacityTypeValidator().execute(
        capacity_type=capacity_type, instance_type="instance-type", capacity_reservation_id=capacity_reservation_id
    )
    assert_failure_messages(actual_failures, expected_message)


@pytest.mark.parametrize(
    "image_id, os, ami_info, expected_message",
    [
        (
            "ami-000000000000",
            "alinux2023",
            ImageInfo({"Tags": [{"Key": "parallelcluster:os", "Value": "alinux2023"}]}),
            None,
        ),
        (
            "ami-111111111111",
            "alinux2023",
            ImageInfo({"Tags": [{"Key": "parallelcluster:os", "Value": "ubuntu2404"}]}),
            "The OS of node AMI ami-111111111111 is ubuntu2404, it is not compatible with cluster OS alinux2023.",
        ),
        (
            "ami-222222222222",
            "alinux2023",
            ImageInfo({"Tags": {}}),
            "Could not check node AMI ami-222222222222 OS and cluster OS alinux2023 compatibility, "
            "please make sure they are compatible before cluster creation and update operations.",
        ),
    ],
)
def test_compute_ami_os_compatible_validator(mocker, image_id, os, ami_info, expected_message):
    mock_aws_api(mocker)
    mocker.patch("pcluster.aws.ec2.Ec2Client.describe_image", return_value=ami_info)
    actual_failures = AmiOsCompatibleValidator().execute(image_id=image_id, os=os)
    assert_failure_messages(actual_failures, expected_message)


@pytest.mark.parametrize(
    "placement_group, describe_placement_group_return, side_effect, expected_message",
    [
        (
            PlacementGroup(enabled=True, id="pg-0123456789abcdef0"),
            {
                "PlacementGroups": [
                    {"GroupName": "test", "State": "available", "Strategy": "cluster", "GroupId": "pg-0123"}
                ]
            },
            None,
            None,
        ),
        (
            PlacementGroup(enabled=True, name="test"),
            {
                "PlacementGroups": [
                    {"GroupName": "test", "State": "available", "Strategy": "cluster", "GroupId": "pg-0123"}
                ]
            },
            None,
            None,
        ),
        (
            PlacementGroup(enabled=True),
            {
                "PlacementGroups": [
                    {"GroupName": "test", "State": "available", "Strategy": "cluster", "GroupId": "pg-0123"}
                ]
            },
            None,
            None,
        ),
        (
            PlacementGroup(id="pg-0123456789abcdef0"),
            {
                "PlacementGroups": [
                    {"GroupName": "test", "State": "available", "Strategy": "cluster", "GroupId": "pg-0123"}
                ]
            },
            None,
            None,
        ),
        (
            PlacementGroup(name="test"),
            {
                "PlacementGroups": [
                    {"GroupName": "test", "State": "available", "Strategy": "cluster", "GroupId": "pg-0123"}
                ]
            },
            None,
            None,
        ),
        (
            PlacementGroup(id="pg-0123456789abcdef0"),
            None,
            AWSClientError(
                function_name="describe_placement_group",
                message="The Placement Group 'pg-0123456789abcdef0' is unknown",
            ),
            "The Placement Group 'pg-0123456789abcdef0' is unknown",
        ),
        (
            PlacementGroup(name="test"),
            None,
            AWSClientError(function_name="describe_placement_group", message="The Placement Group 'test' is unknown"),
            "The Placement Group 'test' is unknown",
        ),
        (
            PlacementGroup(enabled=False, id="pg-0123456789abcdef0"),
            {
                "PlacementGroups": [
                    {"GroupName": "test", "State": "available", "Strategy": "cluster", "GroupId": "pg-0123"}
                ]
            },
            None,
            "The PlacementGroup feature must be enabled (Enabled: true) in order "
            "to assign a Name or Id parameter.  Please either remove the Name/Id parameter to disable the "
            "feature, set Enabled: true to enable it, or remove the Enabled parameter to imply it is enabled "
            "with the Name/Id given",
        ),
        (
            PlacementGroup(enabled=False, name="test"),
            {
                "PlacementGroups": [
                    {"GroupName": "test", "State": "available", "Strategy": "cluster", "GroupId": "pg-0123"}
                ]
            },
            None,
            "The PlacementGroup feature must be enabled (Enabled: true) in order "
            "to assign a Name or Id parameter.  Please either remove the Name/Id parameter to disable the "
            "feature, set Enabled: true to enable it, or remove the Enabled parameter to imply it is enabled "
            "with the Name/Id given",
        ),
        (
            PlacementGroup(enabled=True, id="pg-0123456789abcdef0", name="test2"),
            {
                "PlacementGroups": [
                    {"GroupName": "test", "State": "available", "Strategy": "cluster", "GroupId": "pg-0123"}
                ]
            },
            None,
            "PlacementGroup Id cannot be set when setting PlacementGroup Name.  Please "
            "set either Id or Name but not both.",
        ),
    ],
)
def test_placement_group_validator(
    mocker, placement_group, describe_placement_group_return, side_effect, expected_message
):
    mock_aws_api(mocker)
    mocker.patch(
        "pcluster.aws.ec2.Ec2Client.describe_placement_group",
        return_value=describe_placement_group_return,
        side_effect=side_effect,
    )
    actual_failures = PlacementGroupNamingValidator().execute(placement_group=placement_group)
    assert_failure_messages(actual_failures, expected_message)


@pytest.mark.parametrize(
    "placement_group, expected_lookup, expected_message",
    [
        # A group given by name is looked up by name
        (PlacementGroup(enabled=True, name="test"), {"group_name": "test", "group_id": None}, None),
        # A group given by id is looked up by id, since GroupNames only resolves names
        (
            PlacementGroup(enabled=True, id="pg-08ffdeae747b4a0f1"),
            {"group_name": None, "group_id": "pg-08ffdeae747b4a0f1"},
            None,
        ),
        # Id and Name together are rejected, and the group is looked up by id only, as in PlacementGroup.placement
        (
            PlacementGroup(enabled=True, name="test", id="pg-08ffdeae747b4a0f1"),
            {"group_name": None, "group_id": "pg-08ffdeae747b4a0f1"},
            "PlacementGroup Id cannot be set when setting PlacementGroup Name",
        ),
    ],
)
def test_placement_group_validator_lookup(mocker, placement_group, expected_lookup, expected_message):
    mock_aws_api(mocker)
    describe_placement_group = mocker.patch("pcluster.aws.ec2.Ec2Client.describe_placement_group")

    actual_failures = PlacementGroupNamingValidator().execute(placement_group=placement_group)

    assert_failure_messages(actual_failures, expected_message)
    describe_placement_group.assert_called_once_with(**expected_lookup)


@pytest.mark.parametrize(
    (
        "capacity_reservation_info",
        "instance_types",
        "is_flexible",
        "subnet_availability_zone",
        "capacity_type",
        "os",
        "expected_messages",
    ),
    [
        (
            CapacityReservationInfo(
                {"InstanceType": "c5.xlarge", "AvailabilityZone": "us-east-1a", "InstancePlatform": "Linux/UNIX"}
            ),
            ["c5.xlarge"],
            False,
            "us-east-1a",
            None,
            "alinux2023",
            [],
        ),
        # Wrong instance type
        (
            CapacityReservationInfo(
                {"InstanceType": "m5.xlarge", "AvailabilityZone": "us-east-1a", "InstancePlatform": "Linux/UNIX"}
            ),
            ["c5.xlarge"],
            False,
            "us-east-1a",
            CapacityType.ONDEMAND,
            "alinux2023",
            ["Capacity reservation .* must have the same instance type as c5.xlarge."],
        ),
        # Wrong availability zone
        (
            CapacityReservationInfo(
                {"InstanceType": "c5.xlarge", "AvailabilityZone": "us-east-1b", "InstancePlatform": "Ubuntu Pro Linux"}
            ),
            ["c5.xlarge"],
            False,
            "us-east-1a",
            CapacityType.SPOT,
            "ubuntu2404",
            [
                "Capacity reservation .* has platform Ubuntu Pro Linux, which is not compatible with "
                + "the cluster OS ubuntu2404. Please use a reservation with platform Linux/UNIX.",
                "Capacity reservation .* must use the same availability zone as subnet",
            ],
        ),
        # Both instance type and availability zone are wrong
        (
            CapacityReservationInfo(
                {"InstanceType": "m5.xlarge", "AvailabilityZone": "us-east-1b", "InstancePlatform": "Ubuntu Pro"}
            ),
            ["c5.xlarge"],
            False,
            "us-east-1a",
            CapacityType.ONDEMAND,
            "ubuntu2204",
            [
                "Capacity reservation .* must have the same instance type as c5.xlarge.",
                "Capacity reservation .* must use the same availability zone as subnet",
            ],
        ),
        (
            CapacityReservationInfo(
                {
                    "InstanceType": "m5.xlarge",
                    "AvailabilityZone": "us-east-1b",
                    "InstancePlatform": "Red Hat Enterprise Linux",
                }
            ),
            ["c5.xlarge"],
            False,
            "us-east-1a",
            CapacityType.SPOT,
            "ubuntu2404",
            [
                "Capacity reservation .* has platform Red Hat Enterprise Linux, which is not "
                + "compatible with the cluster OS ubuntu2404. Please use a reservation with platform Linux/UNIX.",
                "Capacity reservation .* must use the same availability zone as subnet",
            ],
        ),
        # empty instance type, this should not happen because instance type is automatically retrieved when usinc cr-id
        (
            CapacityReservationInfo(
                {"InstanceType": "m5.xlarge", "AvailabilityZone": "us-east-1b", "InstancePlatform": "Linux/UNIX"}
            ),
            None,
            False,
            "us-east-1a",
            CapacityType.ONDEMAND,
            "alinux2023",
            [
                "Unexpected failure. InstanceType parameter cannot be empty when using CapacityReservationId",
                "Capacity reservation .* must use the same availability zone as subnet",
            ],
        ),
        # empty instance type, this should not happen because instance type is automatically retrieved when usinc cr-id
        (
            CapacityReservationInfo(
                {
                    "InstanceType": "m5.xlarge",
                    "AvailabilityZone": "us-east-1b",
                    "InstancePlatform": "Red Hat Enterprise Linux",
                }
            ),
            "",
            False,
            "us-east-1a",
            CapacityType.SPOT,
            "rocky9",
            [
                "Unexpected failure. InstanceType parameter cannot be empty when using CapacityReservationId",
                "Capacity reservation .* must use the same availability zone as subnet",
            ],
        ),
        # wrong capacity type
        (
            CapacityReservationInfo(
                {
                    "InstanceType": "c5.xlarge",
                    "AvailabilityZone": "us-east-1a",
                    "InstancePlatform": "Red Hat Enterprise Linux",
                }
            ),
            ["c5.xlarge"],
            False,
            "us-east-1a",
            CapacityType.CAPACITY_BLOCK,
            "rocky8",
            [
                "Capacity reservation cr-123 is not a Capacity Block reservation. "
                "It cannot be used when specifying CapacityType: CAPACITY_BLOCK."
            ],
        ),
        (
            CapacityReservationInfo(
                {
                    "InstanceType": "c5.xlarge",
                    "AvailabilityZone": "us-east-1a",
                    "ReservationType": "capacity-block",
                    "InstancePlatform": "Linux/UNIX",
                }
            ),
            ["c5.xlarge"],
            False,
            "us-east-1a",
            CapacityType.ONDEMAND,
            "ubuntu2204",
            [],  # Do not check Ondemand capacity type
        ),
        (
            CapacityReservationInfo(
                {
                    "InstanceType": "c5.xlarge",
                    "AvailabilityZone": "us-east-1a",
                    "ReservationType": "ondemand",
                    "InstancePlatform": "Linux/UNIX",
                }
            ),
            ["c5.xlarge"],
            False,
            "us-east-1a",
            CapacityType.CAPACITY_BLOCK,
            "alinux2023",
            [
                "Capacity reservation cr-123 is not a Capacity Block reservation. "
                "It cannot be used when specifying CapacityType: CAPACITY_BLOCK."
            ],
        ),
        # right capacity type
        (
            CapacityReservationInfo(
                {
                    "InstanceType": "c5.xlarge",
                    "AvailabilityZone": "us-east-1a",
                    "ReservationType": "ondemand",
                    "InstancePlatform": "Linux/UNIX",
                }
            ),
            ["c5.xlarge"],
            False,
            "us-east-1a",
            CapacityType.ONDEMAND,
            "alinux2023",
            [],
        ),
        (
            CapacityReservationInfo(
                {
                    "InstanceType": "c5.xlarge",
                    "AvailabilityZone": "us-east-1a",
                    "ReservationType": "capacity-block",
                    "InstancePlatform": "Linux/UNIX",
                }
            ),
            ["c5.xlarge"],
            False,
            "us-east-1a",
            CapacityType.CAPACITY_BLOCK,
            "alinux2023",
            [],
        ),
        (
            CapacityReservationInfo(
                {"InstanceType": "c5.xlarge", "AvailabilityZone": "us-east-1a", "InstancePlatform": "SUSE Linux"}
            ),
            ["c5.xlarge"],
            False,
            "us-east-1a",
            CapacityType.ONDEMAND,
            "alinux2023",
            [
                "Capacity reservation .* has platform SUSE Linux, which is not compatible"
                + " with the cluster OS alinux2023. Please use a reservation with platform Linux/UNIX."
            ],
        ),
        # Flexible instance type, with a single instance and capacity_reservation_id
        (
            CapacityReservationInfo(
                {
                    "InstanceType": "c5.xlarge",
                    "AvailabilityZone": "us-east-1a",
                    "InstancePlatform": "Linux/UNIX with HA",
                }
            ),
            ["c5.xlarge"],
            True,
            "us-east-1a",
            None,
            "alinux2023",
            [
                "Capacity reservation .* has platform Linux/UNIX with HA, which is not compatible "
                + "with the cluster OS alinux2023. Please use a reservation with platform Linux/UNIX.",
                "CapacityReservationId parameter cannot be used with Instances parameter.",
            ],
        ),
        # Flexible instance type with multiple instance types and capacity_reservation_id
        (
            CapacityReservationInfo(
                {
                    "InstanceType": "c5.xlarge",
                    "AvailabilityZone": "us-east-1a",
                    "ReservationType": "ondemand",
                    "InstancePlatform": "Ubuntu Pro",
                }
            ),
            ["c5.xlarge", "m5.2xlarge"],
            True,
            "us-east-1a",
            CapacityType.ONDEMAND,
            "ubuntu2204",
            [
                "CapacityReservationId parameter cannot be used with Instances parameter.",
            ],
        ),
    ],
)
def test_capacity_reservation_validator(
    mocker,
    capacity_reservation_info,
    instance_types,
    subnet_availability_zone,
    is_flexible,
    capacity_type,
    os,
    expected_messages,
):
    mock_aws_api(mocker)
    mocker.patch("pcluster.aws.ec2.Ec2Client.describe_capacity_reservations", return_value=[capacity_reservation_info])
    mocker.patch("pcluster.aws.ec2.Ec2Client.get_subnet_avail_zone", return_value=subnet_availability_zone)
    actual_failures = CapacityReservationValidator().execute(
        capacity_reservation_id="cr-123",
        instance_types=instance_types,
        is_flexible=is_flexible,
        subnet="subnet-123",
        capacity_type=capacity_type,
        os=os,
    )
    assert_failure_messages(actual_failures, expected_messages)


@pytest.mark.parametrize(
    "capacity_reservation_info, num_of_instances, expected_messages",
    [
        (CapacityReservationInfo({"TotalInstanceCount": 1}), 1, []),
        (CapacityReservationInfo({"TotalInstanceCount": 2}), 1, []),
        (
            CapacityReservationInfo(
                {
                    "TotalInstanceCount": 0,
                    "Tags": [
                        {"Key": CAPACITY_BLOCK_REQUESTED_QUANTITY_TAG_KEY, "Value": "1"},
                    ],
                }
            ),
            1,
            [],
        ),
        (
            CapacityReservationInfo(
                {
                    "Tags": [
                        {"Key": CAPACITY_BLOCK_REQUESTED_QUANTITY_TAG_KEY, "Value": "1"},
                    ],
                }
            ),
            1,
            [],
        ),
        (
            CapacityReservationInfo({}),
            1,
            ["Number of instances .* cr-123: 1 is exceeding .* instances count .* for the Capacity Reservation: 0"],
        ),
        (
            CapacityReservationInfo({"TotalInstanceCount": 1}),
            2,
            ["Number of instances .* cr-123: 2 is exceeding .* instances count .* for the Capacity Reservation: 1"],
        ),
        (
            CapacityReservationInfo({"Tags": []}),
            1,
            ["Number of instances .* cr-123: 1 is exceeding .* instances count .* for the Capacity Reservation: 0"],
        ),
        (
            CapacityReservationInfo(
                {
                    "TotalInstanceCount": 0,
                    "Tags": [
                        {"Key": CAPACITY_BLOCK_REQUESTED_QUANTITY_TAG_KEY, "Value": "1"},
                    ],
                }
            ),
            2,
            ["Number of instances .* cr-123: 2 is exceeding .* instances count .* for the Capacity Reservation: 1"],
        ),
        # Corner cases, incrementalRequestedQuantity with strange values, should not happen:
        (
            CapacityReservationInfo(
                {
                    "TotalInstanceCount": 1,
                    "Tags": [  # this should not happen
                        {"Key": CAPACITY_BLOCK_REQUESTED_QUANTITY_TAG_KEY, "Value": "0"},
                    ],
                }
            ),
            1,
            [],
        ),
        (
            CapacityReservationInfo(
                {
                    "TotalInstanceCount": 1,
                    "Tags": [  # this should not happen
                        {"Key": CAPACITY_BLOCK_REQUESTED_QUANTITY_TAG_KEY, "Value": "0"},
                    ],
                }
            ),
            2,
            ["Number of instances .* cr-123: 2 is exceeding .* instances count .* for the Capacity Reservation: 1"],
        ),
        (
            CapacityReservationInfo(
                {
                    "TotalInstanceCount": 1,
                    "Tags": [  # this should not happen
                        {"Key": CAPACITY_BLOCK_REQUESTED_QUANTITY_TAG_KEY, "Value": "0"},
                    ],
                }
            ),
            2,
            ["Number of instances .* cr-123: 2 is exceeding .* instances count .* for the Capacity Reservation: 1"],
        ),
        (
            CapacityReservationInfo(
                {
                    "TotalInstanceCount": 0,
                    "Tags": [  # this should not happen
                        {"Key": CAPACITY_BLOCK_REQUESTED_QUANTITY_TAG_KEY, "Value": ""},
                    ],
                }
            ),
            2,
            ["Number of instances .* cr-123: 2 is exceeding .* instances count .* for the Capacity Reservation: 0"],
        ),
    ],
)
def test_capacity_reservation_size_validator(mocker, capacity_reservation_info, num_of_instances, expected_messages):
    mock_aws_api(mocker)
    mocker.patch("pcluster.aws.ec2.Ec2Client.describe_capacity_reservations", return_value=[capacity_reservation_info])
    actual_failures = CapacityReservationSizeValidator().execute(
        capacity_reservation_id="cr-123", num_of_instances=num_of_instances
    )
    assert_failure_messages(actual_failures, expected_messages)


mock_good_config = {"GroupConfiguration": {"Configuration": [{"Type": "AWS::EC2::CapacityReservationPool"}]}}

mock_bad_config = {"GroupConfiguration": {"Configuration": [{"Type": "AWS::EC2::MockService"}]}}

at_least_one_capacity_reservation_error_message = (
    "Capacity reservation resource group .* must have at least one capacity reservation for c5.xlarge."
)
capacity_reservation = namedtuple("CapacityReservation", "id instance_type az")


@pytest.mark.parametrize(
    "capacity_reservations_in_resource_group, group_configuration, desired_instance_type, subnet_az_map, "
    "expected_message",
    [
        (
            [capacity_reservation(id="cr-good", instance_type="c5.xlarge", az="us-east-1b")],
            mock_good_config,
            ["c5.xlarge"],
            {"subnet-123": "us-east-1b"},
            None,
        ),
        (
            [
                capacity_reservation(id="cr-bad-1", instance_type="c5.xlarge", az="us-east-1b"),
                capacity_reservation(id="cr-good", instance_type="c5.xlarge", az="us-east-1b"),
                capacity_reservation(id="cr-bad-2", instance_type="c5.xlarge", az="us-east-1b"),
            ],
            mock_good_config,
            ["c5.xlarge"],
            {"subnet-123": "us-east-1b"},
            None,
        ),
        (
            [],
            mock_good_config,
            ["c5.xlarge"],
            {"subnet-123": "us-east-1b"},
            at_least_one_capacity_reservation_error_message,
        ),
        (
            [capacity_reservation(id="cr-bad-1", instance_type="m5.xlarge", az="us-east-1b")],
            mock_good_config,
            ["c5.xlarge"],
            {"subnet-123": "us-east-1b"},
            at_least_one_capacity_reservation_error_message,
        ),
        (
            [
                capacity_reservation(id="cr-bad-1", instance_type="m5.xlarge", az="us-east-1b"),
                capacity_reservation(id="cr-bad-2", instance_type="m5.xlarge", az="us-east-1b"),
            ],
            mock_good_config,
            ["c5.xlarge"],
            {"subnet-123": "us-east-1b"},
            at_least_one_capacity_reservation_error_message,
        ),
        (
            [
                capacity_reservation(id="cr-good", instance_type="c5.xlarge", az="us-east-1b"),
            ],
            mock_bad_config,
            ["c5.xlarge"],
            {"subnet-123": "us-east-1b"},
            "Capacity reservation resource group (arn:aws:resource-groups:eu-west-1:12345678:group/skip_dummy) must be "
            "a Service Linked Group created from the AWS CLI.  See "
            "https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/create-cr-group.html for more details.",
        ),
        (
            [
                capacity_reservation(id="cr-good", instance_type="c5.xlarge", az="us-east-1b"),
            ],
            "AWSClientError",
            ["c5.xlarge"],
            {"subnet-123": "us-east-1b"},
            "Capacity reservation resource group (arn:aws:resource-groups:eu-west-1:12345678:group/skip_dummy) must be"
            " a Service Linked Group created from the AWS CLI.  See "
            "https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/create-cr-group.html for more details.",
        ),
        (
            [
                capacity_reservation(id="cr-test-1", instance_type="c5.xlarge", az="us-east-1b"),
            ],
            mock_good_config,
            ["c5.xlarge"],
            {"subnet-123": "us-east-1b", "subnet-456": "us-east-1a"},
            "Queue 'TestQueue' has a subnet configuration mapping to the following availability zones: 'us-east-1a' "
            "but the Capacity Reservation Group 'arn:aws:resource-groups:eu-west-1:12345678:group/skip_dummy' "
            "reserves capacity in these availability zones: 'us-east-1b'. Consider adding capacity reservations in "
            "all the availability zones covered by the queue.",
        ),
        (
            [
                capacity_reservation(id="cr-test-1", instance_type="c5.xlarge", az="us-east-1b"),
            ],
            mock_good_config,
            ["c5.xlarge"],
            {"subnet-123": "us-east-1c", "subnet-456": "us-east-1a"},
            "Queue 'TestQueue' has a subnet configuration mapping to the following availability zones: "
            "'(subnet-123: us-east-1c), (subnet-456: us-east-1a)' but the Capacity Reservation Resource Group "
            "'arn:aws:resource-groups:eu-west-1:12345678:group/skip_dummy' has reservations in these availability "
            "zones: 'us-east-1b'. You can either add a capacity reservation in the availability zones that the subnets "
            "are in or remove the Capacity Reservation from the Cluster Configuration.",
        ),
        (
            [
                capacity_reservation(id="cr-test-1", instance_type="c5.xlarge", az="us-east-1b"),
                capacity_reservation(id="cr-test-2", instance_type="c5.xlarge", az="us-east-1d"),
            ],
            mock_good_config,
            ["c5.xlarge"],
            {"subnet-123": "us-east-1c", "subnet-456": "us-east-1a"},
            "Queue 'TestQueue' has a subnet configuration mapping to the following availability zones: "
            "'(subnet-123: us-east-1c), (subnet-456: us-east-1a)' but the Capacity Reservation Resource Group "
            "'arn:aws:resource-groups:eu-west-1:12345678:group/skip_dummy' has reservations in these availability "
            "zones: 'us-east-1b, us-east-1d'. You can either add a capacity reservation in the availability zones "
            "that the subnets are in or remove the Capacity Reservation from the Cluster Configuration.",
        ),
        (
            [
                capacity_reservation(id="cr-test-1", instance_type="c5.xlarge", az="us-east-1b"),
                capacity_reservation(id="cr-test-2", instance_type="c5.xlarge", az="us-east-1d"),
            ],
            mock_good_config,
            ["c5.xlarge"],
            {"subnet-123": "us-east-1b", "subnet-456": "us-east-1d"},
            "",
        ),
        # Include CRs with instance types that have reservations in SOME of the AZs
        (
            [
                capacity_reservation(id="cr-test-1", instance_type="c5.xlarge", az="us-east-1b"),
                capacity_reservation(id="cr-test-2", instance_type="c5n.xlarge", az="us-east-1d"),
            ],
            mock_good_config,
            ["c5.xlarge", "c5n.xlarge"],
            {"subnet-123": "us-east-1b", "subnet-456": "us-east-1d"},
            "The Capacity Reservation Resource Group 'arn:aws:resource-groups:eu-west-1:12345678:group/skip_dummy' "
            "has reservations for these InstanceTypes and Availability Zones: '(c5.xlarge: us-east-1b), "
            "(c5n.xlarge: us-east-1d)'. Please consider that the cluster can launch instances in these "
            "Availability Zones that have no capacity reservations in the Resource Group for the given instance types: "
            "'{us-east-1b: ['c5n.xlarge']}, {us-east-1d: ['c5.xlarge']}'.",
        ),
        # Include CRs with instance types that have reservations in SOME of the AZs
        # and one of the Subnets/AZs in NOT covered by any of the CRs
        (
            [
                capacity_reservation(id="cr-test-1", instance_type="c5.xlarge", az="us-east-1b"),
                capacity_reservation(id="cr-test-2", instance_type="c5n.xlarge", az="us-east-1d"),
            ],
            mock_good_config,
            ["c5.xlarge", "c5n.xlarge"],
            {"subnet-123": "us-east-1b", "subnet-456": "us-east-1d", "subnet-789": "us-east-1c"},
            "The Capacity Reservation Resource Group 'arn:aws:resource-groups:eu-west-1:12345678:group/skip_dummy' "
            "has reservations for these InstanceTypes and Availability Zones: '(c5.xlarge: us-east-1b), "
            "(c5n.xlarge: us-east-1d)'. Please consider that the cluster can launch instances in these "
            "Availability Zones that have no capacity reservations in the Resource Group for the given instance types: "
            "'{us-east-1b: ['c5n.xlarge']}, {us-east-1c: ['c5.xlarge', 'c5n.xlarge']}, {us-east-1d: ['c5.xlarge']}'.",
        ),
    ],
)
def test_capacity_reservation_resource_group_validator(
    mocker,
    capacity_reservations_in_resource_group,
    group_configuration,
    desired_instance_type,
    subnet_az_map,
    expected_message,
):
    mock_aws_api(mocker)
    mocker.patch(
        "pcluster.aws.resource_groups.ResourceGroupsClient.get_capacity_reservation_ids_from_group_resources",
        side_effect=lambda group: [cr.id for cr in capacity_reservations_in_resource_group],
    )
    mocker.patch(
        "pcluster.aws.resource_groups.ResourceGroupsClient.get_group_configuration",
        side_effect=(
            AWSClientError("mock-func", "mock-error")
            if group_configuration == "AWSClientError"
            else lambda group: group_configuration
        ),
    )

    mocker.patch(
        "pcluster.aws.ec2.Ec2Client.describe_capacity_reservations",
        side_effect=lambda capacity_reservation_ids: [
            CapacityReservationInfo(
                {"CapacityReservationId": cr.id, "InstanceType": cr.instance_type, "AvailabilityZone": cr.az}
            )
            for cr in capacity_reservations_in_resource_group
        ],
    )
    mocker.patch(
        "pcluster.aws.ec2.Ec2Client.get_subnet_avail_zone",
        side_effect=lambda subnet_id: subnet_az_map.get(subnet_id),
    )
    actual_failures = CapacityReservationResourceGroupValidator().execute(
        capacity_reservation_resource_group_arn="arn:aws:resource-groups:eu-west-1:12345678:group/skip_dummy",
        instance_types=desired_instance_type,
        subnet_ids=subnet_az_map.keys(),
        queue_name="TestQueue",
        subnet_id_az_mapping=subnet_az_map,
    )
    assert_failure_messages(actual_failures, expected_message)


mock_capacity_reservations = [
    CapacityReservationInfo(
        {
            "CapacityReservationId": "cr-123",
            "InstanceType": "mock-type",
            "AvailabilityZone": "mock-zone",
        }
    ),
    CapacityReservationInfo(
        {
            "CapacityReservationId": "cr-321",
            "InstanceType": "mock-type",
            "AvailabilityZone": "mock-zone",
            "PlacementGroupArn": "mock-acct/mock-arn",
        }
    ),
    CapacityReservationInfo(
        {
            "CapacityReservationId": "cr-456",
            "InstanceType": "mock-type-2",
            "AvailabilityZone": "mock-zone",
            "PlacementGroupArn": "mock-acct/mock-arn",
        }
    ),
    CapacityReservationInfo(
        {
            "CapacityReservationId": "cr-789",
            "InstanceType": "mock-type-2",
            "AvailabilityZone": "mock-zone",
        }
    ),
]


@pytest.mark.parametrize(
    "placement_group, odcr, subnets, instance_types, capacity_reservations, " "multi_az_enabled, expected_message",
    [
        (
            None,
            None,
            "mock-subnet-1",
            ["mock-type"],
            mock_capacity_reservations[:2],
            False,
            None,
        ),
        (
            None,
            CapacityReservationTarget(capacity_reservation_id="cr-123"),
            ["mock-subnet-1"],
            ["mock-type"],
            mock_capacity_reservations[:2],
            False,
            None,
        ),
        (
            None,
            CapacityReservationTarget(capacity_reservation_resource_group_arn="cr-123"),
            ["mock-subnet-1"],
            ["mock-type", "mock-type-2"],
            mock_capacity_reservations[:3],
            False,
            None,
        ),
        (
            None,
            CapacityReservationTarget(capacity_reservation_resource_group_arn="cr-123"),
            ["mock-subnet-1"],
            ["mock-type", "mock-type-2"],
            mock_capacity_reservations[:4],
            False,
            None,
        ),
        (
            None,
            CapacityReservationTarget(capacity_reservation_id="cr-123"),
            ["mock-subnet-1"],
            ["mock-type", "mock-type-2"],
            mock_capacity_reservations[:2],
            False,
            None,
        ),
        (
            PlacementGroup(name="mock-placement"),
            CapacityReservationTarget(capacity_reservation_id="cr-123"),
            ["mock-subnet-2"],
            ["mock-type"],
            mock_capacity_reservations[:2],
            False,
            "When using an open or targeted capacity reservation with an unrelated placement group, "
            "insufficient capacity errors may occur due to placement constraints outside of the "
            "reservation even if the capacity reservation has remaining capacity. Please consider either "
            "not using a placement group for the compute resource or creating a new capacity reservation "
            "in a related placement group.",
        ),
        (
            PlacementGroup(name="test"),
            CapacityReservationTarget(capacity_reservation_id="cr-123"),
            ["mock-subnet-3"],
            ["mock-type"],
            mock_capacity_reservations[1:2],
            False,
            "The placement group provided 'test' targets the 'mock-type' instance type but there "
            "are no ODCRs included in the resource group that target that instance type.",
        ),
        (
            PlacementGroup(name="test-2"),
            CapacityReservationTarget(capacity_reservation_id="cr-123"),
            ["mock-subnet-3"],
            ["mock-type"],
            mock_capacity_reservations[1:2],
            False,
            "The placement group provided 'test-2' targets the 'mock-type' instance type but there "
            "are no ODCRs included in the resource group that target that instance type.",
        ),
        # A placement group managed by ParallelCluster is never the one of an existing capacity reservation
        (
            PlacementGroup(enabled=True),
            CapacityReservationTarget(capacity_reservation_id="cr-123"),
            ["mock-subnet-3"],
            ["mock-type"],
            mock_capacity_reservations[1:2],
            False,
            "The placement group managed by ParallelCluster targets the 'mock-type' instance type but there "
            "are no ODCRs included in the resource group that target that instance type.",
        ),
        (
            None,
            CapacityReservationTarget(capacity_reservation_resource_group_arn="cr-123"),
            ["mock-subnet-1", "mock-subnet-2"],
            ["mock-type", "mock-type-2"],
            mock_capacity_reservations[:3],
            True,
            None,
        ),
        (
            None,
            CapacityReservationTarget(capacity_reservation_resource_group_arn="cr-123"),
            ["mock-subnet-1", "mock-subnet-2"],
            ["mock-type"],
            mock_capacity_reservations[:3],
            True,
            None,
        ),
        # The capacity reservation exposes its placement group by name, so the configured id is resolved into its
        # name before the two are compared: they match and no failure is reported.
        (
            PlacementGroup(id="pg-08ffdeae747b4a0f1"),
            CapacityReservationTarget(capacity_reservation_id="cr-321"),
            ["mock-subnet-1"],
            ["mock-type"],
            mock_capacity_reservations[1:2],
            False,
            None,
        ),
        # The id resolves into the name of a group the capacity reservation is not in
        (
            PlacementGroup(id="pg-08ffdeae747b4a0f2"),
            CapacityReservationTarget(capacity_reservation_id="cr-321"),
            ["mock-subnet-1"],
            ["mock-type"],
            mock_capacity_reservations[1:2],
            False,
            "The placement group provided 'other-pg' targets the 'mock-type' instance type but there "
            "are no ODCRs included in the resource group that target that instance type.",
        ),
        # The placement group cannot be described: the error is reported even if PlacementGroupNamingValidator,
        # which reports it too, is suppressed
        (
            PlacementGroup(id="pg-08ffdeae747b4a0f3"),
            CapacityReservationTarget(capacity_reservation_id="cr-321"),
            ["mock-subnet-1"],
            ["mock-type"],
            mock_capacity_reservations[1:2],
            False,
            "The placement group does not exist",
        ),
        # A group given by name is compared as is, without being resolved
        (
            PlacementGroup(name="mock-arn"),
            CapacityReservationTarget(capacity_reservation_id="cr-321"),
            ["mock-subnet-1"],
            ["mock-type"],
            mock_capacity_reservations[1:2],
            False,
            None,
        ),
    ],
)
def test_placement_group_capacity_reservation_validator(
    mocker,
    placement_group,
    odcr,
    subnets,
    instance_types,
    capacity_reservations,
    multi_az_enabled,
    expected_message,
):
    mock_aws_api(mocker)
    desired_availability_zone = "mock-zone"
    mocker.patch(
        "pcluster.aws.ec2.Ec2Client.describe_capacity_reservations",
        side_effect=lambda capacity_reservation_ids: capacity_reservations,
    )
    mocker.patch("pcluster.aws.ec2.Ec2Client.get_subnet_avail_zone", return_value=desired_availability_zone)
    group_names = {"pg-08ffdeae747b4a0f1": "mock-arn", "pg-08ffdeae747b4a0f2": "other-pg"}

    def describe_placement_group(group_id):
        if group_id not in group_names:
            raise AWSClientError("describe_placement_groups", "The placement group does not exist")
        return {"PlacementGroups": [{"GroupName": group_names[group_id], "GroupId": group_id}]}

    describe_placement_group_mock = mocker.patch(
        "pcluster.aws.ec2.Ec2Client.describe_placement_group", side_effect=describe_placement_group
    )

    # Executed as the validation framework does, which reports an exception raised by the validator as an error
    actual_failure = Resource._validator_execute_sync(
        dict(
            placement_group=placement_group,
            odcr=odcr,
            subnet=subnets[0],
            instance_types=instance_types,
            multi_az_enabled=multi_az_enabled,
        ),
        PlacementGroupCapacityReservationValidator(),
    )
    assert_failure_messages(actual_failure, expected_message)
    # Only a group given by id is looked up, to be resolved into its name
    if placement_group and placement_group.id:
        describe_placement_group_mock.assert_called_once_with(group_id=placement_group.id)
    else:
        describe_placement_group_mock.assert_not_called()


@pytest.mark.parametrize(
    "capacity_type, placement_group_enabled, expected_failure_level, expected_message",
    [
        (
            CapacityType.ONDEMAND,
            True,
            None,
            None,
        ),
        (
            CapacityType.ONDEMAND,
            False,
            None,
            None,
        ),
        (
            CapacityType.SPOT,
            True,
            None,
            None,
        ),
        (
            CapacityType.SPOT,
            False,
            None,
            None,
        ),
        (
            CapacityType.CAPACITY_BLOCK,
            True,
            FailureLevel.WARNING,
            "When using a capacity block reservation, a placement group constraint should not be set "
            "as insufficient capacity errors may occur due to placement constraints outside of the "
            "reservation even if the capacity reservation has remaining capacity. "
            "Please remove the placement group for the compute resource.",
        ),
        (
            CapacityType.CAPACITY_BLOCK,
            False,
            None,
            None,
        ),
    ],
)
def test_placement_group_capacity_type_validator(
    capacity_type,
    placement_group_enabled,
    expected_failure_level,
    expected_message,
):
    actual_failures = PlacementGroupCapacityTypeValidator().execute(
        capacity_type=capacity_type,
        placement_group_enabled=placement_group_enabled,
    )
    assert_failure_level(actual_failures, expected_failure_level)
    assert_failure_messages(actual_failures, expected_message)


@pytest.mark.parametrize(
    "instance_type, instance_type_data, expected_message, logger_message",
    [
        (
            "p4d.24xlarge",
            {
                "InstanceType": "p4d.24xlarge",
                "GpuInfo": {
                    "Gpus": [
                        {"Name": "A100", "Manufacturer": "NVIDIA", "Count": 8, "MemoryInfo": {"SizeInMiB": 40960}}
                    ],
                    "TotalGpuMemoryInMiB": 327680,
                },
            },
            None,
            "",
        ),
        (
            "dl1.24xlarge",
            {
                "InstanceType": "dl1.24xlarge",
                "GpuInfo": {
                    "Gpus": [
                        {
                            "Name": "Gaudi HL-205",
                            "Manufacturer": "Habana",
                            "Count": 8,
                            "MemoryInfo": {"SizeInMiB": 32768},
                        }
                    ],
                    "TotalGpuMemoryInMiB": 262144,
                },
            },
            "The accelerator manufacturer 'Habana' for instance type 'dl1.24xlarge' is not supported.",
            "offers native support for NVIDIA manufactured GPUs only.* GPU Info: .*Please "
            "make sure to use a custom AMI",
        ),
        (
            "g4ad.16xlarge",
            {
                "InstanceType": "g4ad.16xlarge",
                "GpuInfo": {
                    "Gpus": [
                        {
                            "Name": "Radeon Pro V520",
                            "Manufacturer": "AMD",
                            "Count": 4,
                            "MemoryInfo": {"SizeInMiB": 8192},
                        }
                    ],
                    "TotalGpuMemoryInMiB": 32768,
                },
            },
            "The accelerator manufacturer 'AMD' for instance type 'g4ad.16xlarge' is not supported.",
            "offers native support for NVIDIA manufactured GPUs only.* GPU Info: .*Please "
            "make sure to use a custom AMI",
        ),
        (
            "t3.medium",
            {
                "InstanceType": "t3.medium",
            },
            None,
            "",
        ),
        (
            "inf1.24xlarge",
            {
                "InstanceType": "inf1.24xlarge",
                "InferenceAcceleratorInfo": {
                    "Accelerators": [{"Count": 16, "Name": "Inferentia", "Manufacturer": "AWS"}]
                },
            },
            None,
            "",
        ),
        (
            "noexist.24xlarge",
            {
                "InstanceType": "noexist.24xlarge",
                "InferenceAcceleratorInfo": {
                    "Accelerators": [{"Count": 8, "Name": "Inferentia", "Manufacturer": "Company"}]
                },
            },
            "The accelerator manufacturer 'Company' for instance type 'noexist.24xlarge' is not supported.",
            "offers native support for 'AWS' manufactured Inference Accelerators only.* accelerator info: .*Please "
            "make sure to use a custom AMI",
        ),
    ],
)
def test_instance_type_accelerator_manufacturer_validator(
    mocker, instance_type, instance_type_data, expected_message, logger_message, caplog
):
    mock_aws_api(mocker)
    mocker.patch("pcluster.aws.ec2.Ec2Client.list_instance_types", return_value=[instance_type])

    actual_failures = InstanceTypeAcceleratorManufacturerValidator().execute(instance_type, instance_type_data)
    assert_failure_messages(actual_failures, expected_message)
    if logger_message:
        assert_that(caplog.text).matches(logger_message)


@pytest.mark.parametrize(
    "instance_type, instance_type_data, placement_group_enabled, expected_message",
    [
        (
            "t3.large",
            {
                "InstanceType": "t3.large",
                "PlacementGroupInfo": {"SupportedStrategies": ["partition", "spread"]},
            },
            True,
            "The instance type 't3.large' doesn't support being launched in a cluster placement group.",
        ),
        (
            "t3.large",
            {
                "InstanceType": "t3.large",
                "PlacementGroupInfo": {"SupportedStrategies": ["partition", "spread"]},
            },
            False,
            "",
        ),
        (
            "c5.large",
            {
                "InstanceType": "c5.large",
                "PlacementGroupInfo": {"SupportedStrategies": ["cluster", "partition", "spread"]},
            },
            True,
            "",
        ),
        (
            "t3.large",
            {
                "InstanceType": "t3.large",
                "PlacementGroupInfo": {"SupportedStrategies": ["cluster", "partition", "spread"]},
            },
            False,
            "",
        ),
        (
            "noexist.24xlarge",
            {
                "InstanceType": "noexist.24xlarge",
                "PlacementGroupInfo": {},
            },
            True,
            "The instance type 'noexist.24xlarge' doesn't support being launched in a cluster placement group.",
        ),
        (
            "noexist.24xlarge",
            {
                "InstanceType": "noexist.24xlarge",
                "PlacementGroupInfo": {},
            },
            False,
            "",
        ),
    ],
)
def test_instance_type_placement_group_validator(
    mocker,
    instance_type,
    instance_type_data,
    placement_group_enabled,
    expected_message,
):
    mock_aws_api(mocker)
    mocker.patch("pcluster.aws.ec2.Ec2Client.list_instance_types", return_value=[instance_type])

    actual_failures = InstanceTypePlacementGroupValidator().execute(
        instance_type, instance_type_data, placement_group_enabled
    )
    assert_failure_messages(actual_failures, expected_message)


@pytest.mark.parametrize(
    "capacity_reservation_ids, describe_block_response, describe_block_side_effect, describe_reservation_response, "
    "expected_message, expected_level",
    [
        # Healthy capacity blocks
        (
            ["cr-123"],
            [
                {
                    "CapacityBlockId": "cbr-123",
                    "InterconnectStatus": "ok",
                    "CapacityReservationStatuses": [
                        {
                            "CapacityReservationId": "cr-123",
                        },
                    ],
                },
            ],
            None,
            [CapacityReservationInfo({"State": "active", "TotalInstanceCount": 2, "AvailableInstanceCount": 2})],
            None,
            None,
        ),
        # Unhealthy capacity block - impaired interconnect
        (
            ["cr-123"],
            [
                {
                    "CapacityBlockId": "cbr-123",
                    "InterconnectStatus": "impaired",
                    "CapacityReservationStatuses": [
                        {
                            "CapacityReservationId": "cr-123",
                        },
                    ],
                },
            ],
            None,
            [CapacityReservationInfo({"State": "active", "TotalInstanceCount": 2, "AvailableInstanceCount": 2})],
            "One or more capacity blocks are not healthy or have insufficient capacity: "
            "cr-123\\[InterconnectStatus=impaired\\]. "
            "Please ensure each capacity block is healthy and all reserved capacities are available.",
            FailureLevel.ERROR,
        ),
        # Unhealthy capacity block - insufficient data
        (
            ["cr-456"],
            [
                {
                    "CapacityBlockId": "cbr-456",
                    "InterconnectStatus": "insufficient-data",
                    "CapacityReservationStatuses": [
                        {
                            "CapacityReservationId": "cr-456",
                        },
                    ],
                },
            ],
            None,
            [CapacityReservationInfo({"State": "active", "TotalInstanceCount": 2, "AvailableInstanceCount": 2})],
            "One or more capacity blocks are not healthy or have insufficient capacity: "
            "cr-456\\[InterconnectStatus=insufficient-data\\]. "
            "Please ensure each capacity block is healthy and all reserved capacities are available.",
            FailureLevel.ERROR,
        ),
        # Unhealthy capacity block - unavailable capacity
        (
            ["cr-789"],
            [
                {
                    "CapacityBlockId": "cbr-789",
                    "InterconnectStatus": "ok",
                    "CapacityReservationStatuses": [
                        {
                            "CapacityReservationId": "cr-789",
                        },
                    ],
                },
            ],
            None,
            [CapacityReservationInfo({"State": "active", "TotalInstanceCount": 2, "AvailableInstanceCount": 1})],
            "One or more capacity blocks are not healthy or have insufficient capacity: "
            "cr-789\\[TotalInstanceCount=2, AvailableInstanceCount=1\\]. "
            "Please ensure each capacity block is healthy and all reserved capacities are available.",
            FailureLevel.ERROR,
        ),
        # Scheduled capacity block (inactive state) - CRID not found in capacity block status
        (
            ["cr-scheduled"],
            [],  # Empty list means CRID not found in capacity block status
            None,
            [CapacityReservationInfo({"State": "scheduled"})],
            "Cannot verify health status for inactive capacity blocks: cr-scheduled.",
            FailureLevel.WARNING,
        ),
        # Payment-pending capacity block (inactive state) - CRID not found in capacity block status
        (
            ["cr-pending"],
            [],  # Empty list means CRID not found in capacity block status
            None,
            [CapacityReservationInfo({"State": "payment-pending"})],
            "Cannot verify health status for inactive capacity blocks: cr-pending.",
            FailureLevel.WARNING,
        ),
        # API error for non-inactive capacity block - CRID not found in capacity block status
        (
            ["cr-error"],
            [],  # Empty list means CRID not found in capacity block status
            None,
            [CapacityReservationInfo({"State": "active"})],
            "Unable to retrieve status for Capacity Block cr-error. "
            "Please verify the Capacity Block ID is valid and accessible.",
            FailureLevel.ERROR,
        ),
        # describe_capacity_block_status API failure
        (
            ["cr-api-fail"],
            None,
            AWSClientError(function_name="describe_capacity_block_status", message="API failure"),
            None,
            "Unable to retrieve capacity block statuses.",
            FailureLevel.ERROR,
        ),
    ],
)
def test_capacity_block_health_status_validator(
    mocker,
    capacity_reservation_ids,
    describe_block_response,
    describe_block_side_effect,
    describe_reservation_response,
    expected_message,
    expected_level,
):
    mock_aws_api(mocker)
    mocker.patch(
        "pcluster.aws.ec2.Ec2Client.describe_capacity_block_status",
        return_value=describe_block_response,
        side_effect=describe_block_side_effect,
    )
    mocker.patch(
        "pcluster.aws.ec2.Ec2Client.describe_capacity_reservations",
        return_value=describe_reservation_response,
    )

    # Mock get_needed_ultraserver_capacity_block_statuses to return the expected statuses
    mocker.patch(
        "pcluster.validators.ec2_validators.get_needed_ultraserver_capacity_block_statuses",
        return_value=describe_block_response or [],
    )

    # Mock get_missed_capacity_block_ids to return the CRIDs when describe_block_response is empty
    def mock_get_missed_capacity_block_ids(statuses, cr_ids):
        if not statuses:  # If statuses is empty, all CRIDs are missed
            return cr_ids
        return []  # Otherwise no CRIDs are missed

    mocker.patch(
        "pcluster.validators.ec2_validators.get_missed_capacity_block_ids",
        side_effect=mock_get_missed_capacity_block_ids,
    )

    actual_failures = CapacityBlockHealthStatusValidator().execute(capacity_reservation_ids)
    assert_failure_messages(actual_failures, expected_message)
    if expected_level:
        assert_failure_level(actual_failures, expected_level)


@pytest.mark.parametrize(
    "cluster_ultraserver_capacity_block_dict, describe_block_response, expected_message",
    [
        # Valid capacity block sizes
        (
            {"p6e-gb200": ["cr-123"]},
            [
                {
                    "CapacityBlockId": "cbr-123",
                    "TotalCapacity": 9,
                    "CapacityReservationStatuses": [
                        {
                            "CapacityReservationId": "cr-123",
                            "TotalCapacity": 9,
                        }
                    ],
                },
            ],
            None,
        ),
        # Invalid capacity block size
        (
            {"p6e-gb200": ["cr-456"]},
            [
                {
                    "CapacityBlockId": "cbr-456",
                    "TotalCapacity": 16,
                    "CapacityReservationStatuses": [
                        {
                            "CapacityReservationId": "cr-456",
                            "TotalCapacity": 16,
                        }
                    ],
                },
            ],
            "The following capacity blocks have invalid block sizes: cbr-456 \\(size: 16, allowed: \\[9, 18\\]\\).",
        ),
        # Multiple capacity blocks with mixed validity
        (
            {"p6e-gb200": ["cr-123", "cr-456"]},
            [
                {
                    "CapacityBlockId": "cbr-123",
                    "TotalCapacity": 18,
                    "CapacityReservationStatuses": [
                        {
                            "CapacityReservationId": "cr-123",
                            "TotalCapacity": 18,
                        }
                    ],
                },
                {
                    "CapacityBlockId": "cbr-456",
                    "TotalCapacity": 16,
                    "CapacityReservationStatuses": [
                        {
                            "CapacityReservationId": "cr-456",
                            "TotalCapacity": 16,
                        }
                    ],
                },
            ],
            "The following capacity blocks have invalid block sizes: cbr-456 \\(size: 16, allowed: \\[9, 18\\]\\).",
        ),
        # Empty capacity block dict
        (
            {},
            [],
            None,
        ),
        # No capacity reservation IDs for ultraserver prefix
        (
            {"p6e-gb200": []},
            [],
            None,
        ),
    ],
)
def test_ultraserver_capacity_block_size_validator(
    mocker, cluster_ultraserver_capacity_block_dict, describe_block_response, expected_message
):

    mock_aws_api(mocker)
    mocker.patch(
        "pcluster.aws.ec2.Ec2Client.describe_capacity_block_status",
        return_value=describe_block_response,
    )
    mocker.patch(
        "pcluster.validators.ec2_validators.get_needed_ultraserver_capacity_block_statuses",
        return_value=describe_block_response,
    )

    actual_failures = UltraserverCapacityBlockSizeValidator().execute(
        cluster_ultraserver_capacity_block_dict=cluster_ultraserver_capacity_block_dict
    )
    assert_failure_messages(actual_failures, expected_message)
