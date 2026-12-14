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

import boto3
import pytest
from assertpy import assert_that
from remote_command_executor import RemoteCommandExecutor
from utils import get_username_for_os, is_fsx_lustre_supported, is_fsx_ontap_supported, is_fsx_openzfs_supported

from tests.storage.storage_common import (
    assert_fsx_correctly_shared,
    check_fsx,
    create_fsx_ontap,
    create_fsx_open_zfs,
    test_directory_correctly_shared_between_ln_and_hn,
    test_efs_correctly_mounted,
    verify_directory_correctly_shared,
)
from tests.storage.test_fsx_lustre import create_file_cache  # noqa  # pylint: disable=unused-import

# flake8: noqa


@pytest.mark.parametrize(
    ("storage_type", "shared_storage_type"),
    [("Efs", "Efs"), ("FsxLustre", "Efs"), ("FsxOpenZfs", "Efs"), ("FsxOntap", "Efs"), ("Ebs", "Efs")],
    # TODO: Include Ebs as shared_storage_type as well as Efs
    # Full [("Efs","Ebs"), ("FsxLustre","Ebs"), ("FsxOpenZfs","Ebs"), ("FsxOntap","Efs"), ("Ebs","Ebs"),
    #      ("Efs","Efs"), ("FsxLustre","Efs"), ("FsxOpenZfs","Efs"), ("FsxOntap","Efs"), ("Ebs","Efs")],
)
@pytest.mark.usefixtures("os", "scheduler", "instance")
def test_shared_home(
    region,
    scheduler,
    os,
    pcluster_config_reader,
    create_file_cache,
    vpc_stack,
    scheduler_commands_factory,
    storage_type,
    shared_storage_type,
    fsx_factory,
    svm_factory,
    open_zfs_volume_factory,
    s3_bucket_factory,
    test_datadir,
    clusters_factory,
):
    """Verify the shared /home storage fs is available when set"""
    mount_dir = "/home"
    bucket_name = None
    cluster2_config = None

    if is_fsx_openzfs_supported(region) and storage_type == "FsxOpenZfs":
        fsx_open_zfs_root_volume_id = create_fsx_open_zfs(fsx_factory, num=1)[0]
        fsx_open_zfs_volume_id = open_zfs_volume_factory(fsx_open_zfs_root_volume_id, num_volumes=1)[0]
        cluster_config = pcluster_config_reader(
            mount_dir=mount_dir,
            storage_type=storage_type,
            volume_id=fsx_open_zfs_volume_id,
            shared_storage_type=shared_storage_type,
        )
        cluster2_config = cluster_config
    elif is_fsx_ontap_supported(region) and storage_type == "FsxOntap":
        fsx_ontap_fs_id = create_fsx_ontap(fsx_factory, num=1)[0]
        fsx_on_tap_volume_id = svm_factory(fsx_ontap_fs_id, num_volumes=1)[0]
        cluster_config = pcluster_config_reader(
            output_file="pcluster.config.cluster1.yaml",
            mount_dir=mount_dir,
            storage_type=storage_type,
            volume_id=fsx_on_tap_volume_id,
            shared_storage_type=shared_storage_type,
            mount_dir_permissions="711",
        )
        # The clusters share the volume: the second one leaves the mode set by the first
        cluster2_config = pcluster_config_reader(
            output_file="pcluster.config.cluster2.yaml",
            mount_dir=mount_dir,
            storage_type=storage_type,
            volume_id=fsx_on_tap_volume_id,
            shared_storage_type=shared_storage_type,
            set_mount_dir_permissions=False,
        )
    elif (is_fsx_lustre_supported(region) and storage_type == "FsxLustre") or storage_type in ["Efs", "Ebs"]:
        cluster_config = pcluster_config_reader(
            output_file="pcluster.config.cluster1.yaml",
            mount_dir=mount_dir,
            storage_type=storage_type,
            shared_storage_type=shared_storage_type,
            mount_dir_permissions="711",
        )
        cluster2_config = pcluster_config_reader(
            output_file="pcluster.config.cluster2.yaml",
            mount_dir=mount_dir,
            storage_type=storage_type,
            shared_storage_type=shared_storage_type,
        )
    else:
        pytest.skip("Skipping due to unsupported storage type")
    cluster1 = clusters_factory(cluster_config)
    _check_shared_home(cluster1, os, scheduler_commands_factory, storage_type, mount_dir, region, bucket_name, None)
    cluster2 = clusters_factory(cluster2_config)
    _check_shared_home(cluster2, os, scheduler_commands_factory, storage_type, mount_dir, region, bucket_name, None)
    # FSx for OpenZFS does not allow changing the permissions of its root directory
    if storage_type != "FsxOpenZfs":
        _check_mount_dir_mode(cluster1, mount_dir, "711")
        # The second cluster keeps the default mode of /home, or the mode of the volume shared with the first cluster
        _check_mount_dir_mode(cluster2, mount_dir, "711" if storage_type == "FsxOntap" else "755")


def _check_shared_home(
    cluster, os, scheduler_commands_factory, storage_type, mount_dir, region, bucket_name, file_cache_path
):
    remote_command_executor = RemoteCommandExecutor(cluster)
    remote_command_executor_login_node = RemoteCommandExecutor(cluster, use_login_node=True)

    scheduler_commands = scheduler_commands_factory(remote_command_executor)
    if storage_type == "Efs":
        test_efs_correctly_mounted(remote_command_executor, mount_dir)
        logging.info("Testing efs correctly mounted on compute nodes")
        verify_directory_correctly_shared(
            remote_command_executor, f"{mount_dir}/{get_username_for_os(os)}", scheduler_commands
        )
        test_efs_correctly_mounted(remote_command_executor_login_node, mount_dir)
        test_directory_correctly_shared_between_ln_and_hn(
            remote_command_executor, remote_command_executor_login_node, f"{mount_dir}/{get_username_for_os(os)}"
        )
    elif storage_type in ["FsxLustre", "FsxOpenZfs", "FsxOntap"]:
        # Use headnode only to skip the file test and run that test separately for the user's home directory
        check_fsx(
            cluster,
            region,
            scheduler_commands_factory,
            [mount_dir],
            bucket_name,
            file_cache_path=file_cache_path,
            run_sudo=True,
            headnode_only=True,
        )
        assert_fsx_correctly_shared(
            scheduler_commands, remote_command_executor, f"{mount_dir}/{get_username_for_os(os)}"
        )
    elif storage_type == "Ebs":
        _test_ebs_correctly_mounted(remote_command_executor, mount_dir, volume_size=45)
        _test_ebs_correctly_mounted(remote_command_executor_login_node, mount_dir, volume_size=45)
        # Test ebs correctly shared between HeadNode and ComputeNodes
        logging.info("Testing ebs correctly mounted on compute nodes")
        verify_directory_correctly_shared(
            remote_command_executor, f"{mount_dir}/{get_username_for_os(os)}", scheduler_commands
        )


def _check_mount_dir_mode(cluster, mount_dir, expected_mode):
    logging.info(f"Testing the mode of {mount_dir} on the head node")
    mode = RemoteCommandExecutor(cluster).run_remote_command(f"stat -c %a {mount_dir}").stdout.strip()
    assert_that(mode).described_as(f"Mode of {mount_dir}").is_equal_to(expected_mode)


def _test_ebs_correctly_mounted(remote_command_executor, mount_dir, volume_size):
    logging.info(f"Testing ebs {mount_dir} is correctly mounted on login")
    result = remote_command_executor.run_remote_command(f"df -h | grep {mount_dir}")
    assert_that(result.stdout).matches(
        r"({size}|{size_minus_one})G.*{mount_dir}".format(
            size=volume_size, size_minus_one=volume_size - 1, mount_dir=mount_dir
        )
    )

    result = remote_command_executor.run_remote_command("cat /etc/fstab")
    assert_that(result.stdout).matches(r"{mount_dir}.*_netdev".format(mount_dir=mount_dir))
