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

# pylint: disable=too-many-lines

import collections.abc

#
# This module contains all the classes required to convert a Cluster into a CFN template by using CDK.
#
import json
from collections import defaultdict, namedtuple
from datetime import datetime, timezone

from aws_cdk import aws_cloudformation as cfn
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_dynamodb as dynamomdb
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_efs as efs
from aws_cdk import aws_fsx as fsx
from aws_cdk import aws_iam as iam
from aws_cdk import aws_logs as logs
from aws_cdk.core import (
    CfnDeletionPolicy,
    CfnOutput,
    CfnParameter,
    CfnStack,
    CfnTag,
    Construct,
    CustomResource,
    Duration,
    Fn,
    Stack,
)

from pcluster.aws.aws_api import AWSApi
from pcluster.aws.common import AWSClientError
from pcluster.config.cluster_config import (
    BaseSharedFsx,
    ExistingFileCache,
    ExistingFsxOntap,
    ExistingFsxOpenZfs,
    SharedEbs,
    SharedEfs,
    SharedFsxLustre,
    SlurmClusterConfig,
)
from pcluster.config.common import DefaultUserHomeType, SharedStorageType
from pcluster.constants import (
    ALL_PORTS_RANGE,
    CW_ALARM_DATAPOINTS_TO_ALARM_DEFAULT,
    CW_ALARM_EVALUATION_PERIODS_DEFAULT,
    CW_ALARM_PERCENT_THRESHOLD_DEFAULT,
    CW_ALARM_PERIOD_DEFAULT,
    CW_LOG_GROUP_NAME_PREFIX,
    CW_LOGS_CFN_PARAM_NAME,
    CW_METRICS_CLUSTERMGTD_HEARTBEAT,
    CW_METRICS_DIMENSION_CLUSTER_NAME,
    CW_METRICS_DIMENSION_INSTANCE_ID,
    CW_METRICS_NAMESPACE,
    DEFAULT_EPHEMERAL_DIR,
    EFS_PORT,
    FSX_PORTS,
    LUSTRE,
    NFS_PORT,
    NODE_BOOTSTRAP_TIMEOUT,
    OS_MAPPING,
    P6E_GB200,
    PCLUSTER_DYNAMODB_PREFIX,
    PCLUSTER_S3_ARTIFACTS_DICT,
    PCLUSTER_TMP_DIR,
    SLURM_PORTS_RANGE,
)
from pcluster.models.s3_bucket import S3Bucket
from pcluster.templates.cdk_builder_utils import (
    CdkLaunchTemplateBuilder,
    HeadNodeIamResources,
    PclusterLambdaConstruct,
    add_lambda_cfn_role,
    apply_permissions_boundary,
    convert_deletion_policy,
    create_hash_suffix,
    get_cloud_watch_logs_policy_statement,
    get_cloud_watch_logs_retention_days,
    get_cluster_events_filter_pattern,
    get_common_user_data_env,
    get_custom_tags,
    get_default_instance_tags,
    get_directory_service_dna_json_for_head_node,
    get_lambda_log_group_prefix,
    get_log_group_deletion_policy,
    get_shared_storage_ids_by_type,
    get_slurm_specific_dna_json_for_head_node,
    get_source_ingress_rule,
    get_user_data_content,
    process_ultraserver_capacity_block_sizes,
    to_comma_separated_string,
)
from pcluster.templates.compute_fleet_stack import ComputeFleetConstruct
from pcluster.templates.cw_dashboard_builder import CWDashboardConstruct
from pcluster.templates.login_nodes_stack import LoginNodesStack
from pcluster.templates.slurm_builder import SlurmConstruct
from pcluster.utils import get_attr, get_http_tokens_setting, get_service_endpoint

StorageInfo = namedtuple("StorageInfo", ["id", "config"])


class ClusterCdkStack:
    """Create the CloudFormation stack template for the Cluster."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        stack_name: str,
        cluster_config: SlurmClusterConfig,
        bucket: S3Bucket,
        log_group_name=None,
        **kwargs,
    ) -> None:
        self.stack = Stack(scope=scope, id=construct_id, **kwargs)
        self._stack_name = stack_name
        self._launch_template_builder = CdkLaunchTemplateBuilder()
        self.config = cluster_config
        self.bucket = bucket
        self.timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        if self.config.is_cw_logging_enabled:
            if log_group_name:
                # pcluster update keep the log group,
                # It has to be passed in order to avoid the change of log group name because of the suffix.
                self.log_group_name = log_group_name
            else:
                # pcluster create create a log group with timestamp suffix
                timestamp = f"{datetime.now(timezone.utc).strftime('%Y%m%d%H%M')}"
                self.log_group_name = f"{CW_LOG_GROUP_NAME_PREFIX}{self.stack.stack_name}-{timestamp}"

        self.shared_storage_infos = {storage_type: [] for storage_type in SharedStorageType}
        self.shared_storage_mount_dirs = {storage_type: [] for storage_type in SharedStorageType}
        self.shared_storage_attributes = {storage_type: defaultdict(list) for storage_type in SharedStorageType}

        self._add_parameters()
        self._add_resources()
        self._add_outputs()

        try:
            apply_permissions_boundary(cluster_config.iam.permissions_boundary, self.stack)
        except AttributeError:
            pass

    # -- Utility methods --------------------------------------------------------------------------------------------- #

    def _stack_unique_id(self):
        return Fn.select(2, Fn.split("/", self.stack.stack_id))

    def _build_resource_path(self):
        return self.stack.stack_id

    def _get_head_node_security_groups(self):
        """Return the security groups to be used for the head node, created by us OR provided by the user."""
        return self.config.head_node.networking.security_groups or [self._head_security_group.ref]

    def _get_head_node_security_groups_full(self):
        """Return full security groups to be used for the head node, default plus additional ones."""
        head_node_group_set = self._get_head_node_security_groups()
        # Additional security groups
        if self.config.head_node.networking.additional_security_groups:
            head_node_group_set.extend(self.config.head_node.networking.additional_security_groups)

        return head_node_group_set

    def _get_compute_security_groups(self):
        """Return list of security groups to be used for the compute, created by us AND provided by the user."""
        compute_group_set = self.config.compute_security_groups
        if self._compute_security_group:
            compute_group_set.append(self._compute_security_group.ref)

        return compute_group_set

    def _get_login_security_groups(self):
        """Return list of security groups to be used for the login nodes, created by us AND provided by the user."""
        login_security_groups = (
            [
                security_group
                for pool in self.config.login_nodes.pools
                if pool.networking.security_groups
                for security_group in pool.networking.security_groups
            ]
            if isinstance(self.config, SlurmClusterConfig) and self.config.login_nodes
            else []
        )
        # Add the managed login node security groups
        if self._login_security_group:
            for _, managed_security_group in self._login_security_group.items():
                login_security_groups.append(managed_security_group.ref)

        return login_security_groups

    # -- Parameters -------------------------------------------------------------------------------------------------- #

    def _add_parameters(self):
        CfnParameter(
            self.stack,
            "ClusterUser",
            description="Username to login to head node",
            default=OS_MAPPING[self.config.image.os]["user"],
        )
        CfnParameter(
            self.stack,
            "ResourcesS3Bucket",
            description="S3 user bucket where AWS ParallelCluster resources are stored",
            default=self.bucket.name,
        )
        CfnParameter(
            self.stack,
            "ArtifactS3RootDirectory",
            description="Root directory in S3 bucket where cluster artifacts are stored",
            default=self.bucket.artifact_directory,
        )
        CfnParameter(self.stack, "Scheduler", default=self.config.scheduling.scheduler)

        try:
            CfnParameter(self.stack, "OfficialAmi", default=self.config.official_ami)
        except AWSClientError:
            # This might happen if there is no official AMI
            # and custom AMIs are defined for the head node and compute nodes
            pass

        CfnParameter(
            self.stack,
            "ConfigVersion",
            description="Version of the original config used to generate the stack",
            default=self.config.original_config_version,
        )
        if self.config.is_cw_logging_enabled:
            CfnParameter(
                self.stack,
                CW_LOGS_CFN_PARAM_NAME,
                description="CloudWatch Log Group associated to the cluster",
                default=self.log_group_name,
            )

    # -- Resources --------------------------------------------------------------------------------------------------- #

    def _add_resources(self):
        # Cloud Watch Logs
        self.log_group = None
        if self.config.is_cw_logging_enabled:
            self.log_group = self._add_cluster_log_group()

        # Managed security groups
        (
            self._head_security_group,
            self._compute_security_group,
            self._login_security_group,
        ) = self._add_security_groups()
        # Head Node ENI
        self._head_eni = self._add_head_eni()

        # Add the internal use shared storage to the stack
        # This FS will be mounted, the shared dirs will be added,
        # then it will be unmounted and the shared dirs will be
        # mounted. We need to create the additional mount points first.
        if self.config.head_node.shared_storage_type.lower() == SharedStorageType.EFS.value:
            self._add_internal_efs_shared_storage()

        # Add user configured shared storage
        if self.config.shared_storage:
            for storage in self.config.shared_storage:
                self._add_shared_storage(storage)

        self._add_iam_resources()

        # Additional Cfn Stack
        if self.config.additional_resources:
            CfnStack(self.stack, "AdditionalCfnStack", template_url=self.config.additional_resources)

        # Cleanup Resources Lambda Function
        cleanup_lambda_role, cleanup_lambda = self._add_cleanup_resources_lambda()

        self._add_fleet_and_scheduler_resources(cleanup_lambda, cleanup_lambda_role)

        # Wait condition
        self.wait_condition, self.wait_condition_handle = self._add_wait_condition()

        # Head Node
        self.head_node_instance = self._add_head_node()
        # Add a dependency to the cleanup Route53 resource, so that Route53 Hosted Zone is cleaned after node is deleted
        if hasattr(self.scheduler_resources, "cleanup_route53_custom_resource"):
            self.head_node_instance.add_depends_on(self.scheduler_resources.cleanup_route53_custom_resource)

        # Initialize Login Nodes
        self._add_login_nodes_resources()

        # Alarms
        if self.config.are_alarms_enabled:
            self._add_head_node_alarms()
        else:
            self.head_node_alarms = []

        # CloudWatch Dashboard
        if self.config.is_cw_dashboard_enabled:
            self.cloudwatch_dashboard = CWDashboardConstruct(
                scope=self.stack,
                id="PclusterDashboard",
                stack_name=self.stack.stack_name,
                cluster_config=self.config,
                head_node_instance=self.head_node_instance,
                shared_storage_infos=self.shared_storage_infos,
                cw_log_group_name=self.log_group.log_group_name if self.config.is_cw_logging_enabled else None,
                cw_log_group=self.log_group,
                head_node_alarms=self.head_node_alarms,
            )

    def _add_internal_efs_shared_storage(self):
        if self.config.head_node.shared_storage_efs_settings:
            encrypted = self.config.head_node.shared_storage_efs_settings.encrypted
        else:
            encrypted = None
        internal_efs_storage_shared = SharedEfs(
            mount_dir="/opt/parallelcluster/init_shared",
            name="internal_pcluster_shared",
            throughput_mode="elastic",
            encrypted=encrypted,
        )
        self._add_shared_storage(internal_efs_storage_shared)

    def _cw_metric_head_node(
        self, namespace, metric_name, statistic="Maximum", period_seconds=CW_ALARM_PERIOD_DEFAULT, extra_dimensions=None
    ):
        dimensions = {"InstanceId": self.head_node_instance.ref}
        if extra_dimensions:
            dimensions.update(extra_dimensions)
        return cloudwatch.Metric(
            namespace=namespace,
            metric_name=metric_name,
            dimensions_map=dimensions,
            statistic=statistic,
            period=Duration.seconds(period_seconds),
        )

    def _add_head_node_alarms(self):
        self.head_node_alarms = []

        # Metric-specific configurations (only specify overrides from defaults)
        metrics_for_alarms = {
            "Health": {
                "metric": self._cw_metric_head_node("AWS/EC2", "StatusCheckFailed"),
                "threshold": 0,
            },
            "Cpu": {
                "metric": self._cw_metric_head_node("AWS/EC2", "CPUUtilization"),
            },
            "Mem": {
                "metric": self._cw_metric_head_node("CWAgent", "mem_used_percent"),
            },
            "Disk": {
                "metric": self._cw_metric_head_node("CWAgent", "disk_used_percent", extra_dimensions={"path": "/"}),
            },
        }

        # These alarms required Cw logging enabled because they are based on CW Metrics Filters.
        if self.config.is_cw_logging_enabled:
            # Create metric filter to extract heartbeat metric from clustermgtd event logs
            clustermgtd_heartbeat_metric_filter = logs.CfnMetricFilter(
                scope=self.stack,
                id=f"{CW_METRICS_CLUSTERMGTD_HEARTBEAT}Filter",
                filter_pattern=get_cluster_events_filter_pattern(
                    self.config.cluster_name, '$.event-type = "clustermgtd-heartbeat"'
                ),
                log_group_name=self.log_group_name,
                metric_transformations=[
                    logs.CfnMetricFilter.MetricTransformationProperty(
                        metric_namespace=CW_METRICS_NAMESPACE,
                        metric_name=CW_METRICS_CLUSTERMGTD_HEARTBEAT,
                        metric_value="1",
                        unit="Count",
                        dimensions=[
                            logs.CfnMetricFilter.DimensionProperty(
                                key=CW_METRICS_DIMENSION_CLUSTER_NAME, value="$.cluster-name"
                            ),
                            logs.CfnMetricFilter.DimensionProperty(
                                key=CW_METRICS_DIMENSION_INSTANCE_ID, value="$.instance-id"
                            ),
                        ],
                    )
                ],
            )
            clustermgtd_heartbeat_metric_filter.add_depends_on(self.log_group)

            metrics_for_alarms[CW_METRICS_CLUSTERMGTD_HEARTBEAT] = {
                "metric": self._cw_metric_head_node(
                    CW_METRICS_NAMESPACE,
                    CW_METRICS_CLUSTERMGTD_HEARTBEAT,
                    extra_dimensions={CW_METRICS_DIMENSION_CLUSTER_NAME: self.config.cluster_name},
                ),
                "evaluation_periods": 10,
                "datapoints_to_alarm": 10,
                "comparison_operator": cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
                "threshold": 1,
                "treat_missing_data": cloudwatch.TreatMissingData.BREACHING,
            }

        for metric_key, alarm_config in metrics_for_alarms.items():
            alarm_id = f"HeadNode{metric_key}Alarm"
            alarm_name = f"{self.stack.stack_name}-HeadNode-{metric_key}"
            alarm = cloudwatch.Alarm(
                scope=self.stack,
                id=alarm_id,
                alarm_name=alarm_name,
                metric=alarm_config["metric"],
                evaluation_periods=alarm_config.get("evaluation_periods", CW_ALARM_EVALUATION_PERIODS_DEFAULT),
                threshold=alarm_config.get("threshold", CW_ALARM_PERCENT_THRESHOLD_DEFAULT),
                comparison_operator=alarm_config.get(
                    "comparison_operator", cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD
                ),
                datapoints_to_alarm=alarm_config.get("datapoints_to_alarm", CW_ALARM_DATAPOINTS_TO_ALARM_DEFAULT),
                treat_missing_data=alarm_config.get("treat_missing_data", cloudwatch.TreatMissingData.MISSING),
            )
            alarm.node.add_dependency(self.wait_condition)
            self.head_node_alarms.append(alarm)

        composite_alarm = cloudwatch.CompositeAlarm(
            scope=self.stack,
            id="HeadNodeAlarm",
            composite_alarm_name=f"{self.stack.stack_name}-HeadNode",
            alarm_rule=cloudwatch.AlarmRule.any_of(*self.head_node_alarms),
        )
        composite_alarm.node.add_dependency(self.wait_condition)
        self.head_node_alarms.append(composite_alarm)

    def _add_iam_resources(self):
        head_node_iam_resources = HeadNodeIamResources(
            self.stack,
            "HeadNodeIamResources",
            self.config,
            self.config.head_node,
            self.shared_storage_infos,
            "HeadNode",
            self.bucket,
            log_group_name=self.log_group.log_group_name if self.log_group else None,
        )
        self._head_node_instance_profile = head_node_iam_resources.instance_profile
        self._managed_head_node_instance_role = head_node_iam_resources.instance_role

    def _add_cluster_log_group(self):
        log_group = logs.CfnLogGroup(
            self.stack,
            "CloudWatchLogGroup",
            log_group_name=self.log_group_name,
            retention_in_days=get_cloud_watch_logs_retention_days(self.config),
        )
        log_group.cfn_options.deletion_policy = get_log_group_deletion_policy(self.config)
        return log_group

    def _add_fleet_and_scheduler_resources(self, cleanup_lambda, cleanup_lambda_role):
        # Compute Fleet and scheduler related resources
        self.scheduler_resources = None
        self.scheduler_resources = SlurmConstruct(
            scope=self.stack,
            id="Slurm",
            stack_name=self._stack_name,
            cluster_config=self.config,
            bucket=self.bucket,
            managed_head_node_instance_role=self._managed_head_node_instance_role,
            cleanup_lambda_role=cleanup_lambda_role,  # None if provided by the user
            cleanup_lambda=cleanup_lambda,
        )
        _dynamodb_table_status = dynamomdb.CfnTable(
            self.stack,
            "DynamoDBTable",
            table_name=PCLUSTER_DYNAMODB_PREFIX + self.stack.stack_name,
            attribute_definitions=[
                dynamomdb.CfnTable.AttributeDefinitionProperty(attribute_name="Id", attribute_type="S"),
            ],
            key_schema=[dynamomdb.CfnTable.KeySchemaProperty(attribute_name="Id", key_type="HASH")],
            billing_mode="PAY_PER_REQUEST",
        )
        _dynamodb_table_status.cfn_options.update_replace_policy = CfnDeletionPolicy.RETAIN
        _dynamodb_table_status.cfn_options.deletion_policy = CfnDeletionPolicy.DELETE
        self.dynamodb_table_status = _dynamodb_table_status
        self.compute_fleet_resources = None
        self.compute_fleet_resources = ComputeFleetConstruct(
            scope=self.stack,
            id="ComputeFleet",
            cluster_config=self.config,
            log_group=self.log_group,
            cleanup_lambda=cleanup_lambda,
            cleanup_lambda_role=cleanup_lambda_role,
            compute_security_group=self._compute_security_group,
            shared_storage_infos=self.shared_storage_infos,
            shared_storage_mount_dirs=self.shared_storage_mount_dirs,
            shared_storage_attributes=self.shared_storage_attributes,
            cluster_hosted_zone=self.scheduler_resources.cluster_hosted_zone if self.scheduler_resources else None,
            dynamodb_table=self.scheduler_resources.dynamodb_table if self.scheduler_resources else None,
            head_eni=self._head_eni,
            slurm_construct=self.scheduler_resources,
            cluster_bucket=self.bucket,
        )

    def _add_login_nodes_resources(self):
        """Add Login Nodes related resources."""
        self.login_nodes_stack = None
        if self.config.login_nodes:
            self.login_nodes_stack = LoginNodesStack(
                scope=self.stack,
                id="LoginNodes",
                cluster_config=self.config,
                log_group=self.log_group,
                shared_storage_infos=self.shared_storage_infos,
                shared_storage_mount_dirs=self.shared_storage_mount_dirs,
                shared_storage_attributes=self.shared_storage_attributes,
                login_security_groups=self._login_security_group,
                head_eni=self._head_eni,
                cluster_hosted_zone=self.scheduler_resources.cluster_hosted_zone if self.scheduler_resources else None,
                cluster_bucket=self.bucket,
            )
            # Add dependency on the Head Node construct
            self.login_nodes_stack.node.add_dependency(self.head_node_instance)

    def _add_cleanup_resources_lambda(self):
        """Create Lambda cleanup resources function and its role."""
        cleanup_resources_lambda_role = None
        if self._condition_create_lambda_iam_role():
            s3_policy_actions = ["s3:DeleteObject", "s3:DeleteObjectVersion", "s3:ListBucket", "s3:ListBucketVersions"]

            cleanup_resources_lambda_role = add_lambda_cfn_role(
                scope=self.stack,
                config=self.config,
                function_id="CleanupResources",
                statements=[
                    iam.PolicyStatement(
                        actions=s3_policy_actions,
                        effect=iam.Effect.ALLOW,
                        resources=[
                            self.stack.format_arn(service="s3", resource=self.bucket.name, region="", account=""),
                            self.stack.format_arn(
                                service="s3",
                                resource=f"{self.bucket.name}/{self.bucket.artifact_directory}/*",
                                region="",
                                account="",
                            ),
                        ],
                        sid="S3BucketPolicy",
                    ),
                    get_cloud_watch_logs_policy_statement(
                        resource=self.stack.format_arn(
                            service="logs",
                            account=self.stack.account,
                            region=self.stack.region,
                            resource=get_lambda_log_group_prefix("CleanupResources-*"),
                        )
                    ),
                ],
                has_vpc_config=self.config.lambda_functions_vpc_config,
            )

        cleanup_resources_lambda = PclusterLambdaConstruct(
            scope=self.stack,
            id="CleanupResourcesFunctionConstruct",
            function_id="CleanupResources",
            bucket=self.bucket,
            config=self.config,
            execution_role=(
                cleanup_resources_lambda_role.attr_arn
                if cleanup_resources_lambda_role
                else self.config.iam.roles.lambda_functions_role
            ),
            handler_func="cleanup_resources",
        ).lambda_func

        CustomResource(
            self.stack,
            "CleanupResourcesS3BucketCustomResource",
            service_token=cleanup_resources_lambda.attr_arn,
            properties={
                "ResourcesS3Bucket": self.bucket.name,
                "ArtifactS3RootDirectory": self.bucket.artifact_directory,
                "Action": "DELETE_S3_ARTIFACTS",
            },
        )

        return cleanup_resources_lambda_role, cleanup_resources_lambda

    def _add_head_eni(self):
        """Create Head Node Elastic Network Interface."""
        head_eni_group_set = self._get_head_node_security_groups_full()

        head_eni = ec2.CfnNetworkInterface(
            self.stack,
            "HeadNodeENI",
            description="AWS ParallelCluster head node interface",
            subnet_id=self.config.head_node.networking.subnet_id,
            source_dest_check=False,
            group_set=head_eni_group_set,
        )

        elastic_ip = self.config.head_node.networking.headnode_elastic_ip
        if elastic_ip:
            # Create and associate EIP to Head Node
            if elastic_ip is True:
                allocation_id = ec2.CfnEIP(self.stack, "HeadNodeEIP", domain="vpc").attr_allocation_id
            # Attach existing EIP
            else:
                allocation_id = AWSApi.instance().ec2.get_eip_allocation_id(elastic_ip)
            ec2.CfnEIPAssociation(
                self.stack, "AssociateEIP", allocation_id=allocation_id, network_interface_id=head_eni.ref
            )

        return head_eni

    def _add_security_groups(self):
        head_node_security_groups, managed_head_security_group = self._head_security_groups()
        login_security_groups, managed_login_security_groups = self._login_security_groups()

        (
            compute_security_groups,
            managed_compute_security_group,
            custom_compute_security_groups,
        ) = self._compute_security_groups()

        self._add_inbounds_to_managed_security_groups(
            compute_security_groups,
            custom_compute_security_groups,
            head_node_security_groups,
            login_security_groups,
            managed_compute_security_group,
            managed_head_security_group,
            managed_login_security_groups,
        )

        return managed_head_security_group, managed_compute_security_group, managed_login_security_groups

    def _head_security_groups(self):
        managed_head_security_group = None
        custom_head_security_groups = self.config.head_node.networking.security_groups or []
        if not custom_head_security_groups:
            managed_head_security_group = self._add_head_security_group()
            head_node_security_groups = [managed_head_security_group.ref]
        else:
            head_node_security_groups = custom_head_security_groups
        return head_node_security_groups, managed_head_security_group

    def _login_security_groups(self):
        managed_login_security_groups = dict()
        custom_login_security_groups = set()
        managed_login_security_group_required = False
        if self.config.login_nodes:
            for pool in self.config.login_nodes.pools:
                pool_security_groups = pool.networking.security_groups
                if pool_security_groups:
                    for security_group in pool_security_groups:
                        custom_login_security_groups.add(security_group)
                else:
                    managed_login_security_group_required = True
        login_security_groups = list(custom_login_security_groups)
        if managed_login_security_group_required:
            managed_login_security_groups = self._add_login_nodes_security_group()
            login_security_groups.extend(
                [security_group.ref for security_group in managed_login_security_groups.values()]
            )
        return login_security_groups, managed_login_security_groups

    def _compute_security_groups(self):
        managed_compute_security_group = None
        custom_compute_security_groups = set()
        managed_compute_security_group_required = False
        for queue in self.config.scheduling.queues:
            queue_security_groups = queue.networking.security_groups
            if queue_security_groups:
                for security_group in queue_security_groups:
                    custom_compute_security_groups.add(security_group)
            else:
                managed_compute_security_group_required = True
        compute_security_groups = list(custom_compute_security_groups)
        if managed_compute_security_group_required:
            managed_compute_security_group = self._add_compute_security_group()
            compute_security_groups.append(managed_compute_security_group.ref)
        return compute_security_groups, managed_compute_security_group, custom_compute_security_groups

    def _add_inbounds_to_managed_security_groups(
        self,
        compute_security_groups,
        custom_compute_security_groups,
        head_node_security_groups,
        login_security_groups,
        managed_compute_security_group,
        managed_head_security_group,
        managed_login_security_groups,
    ):
        self._add_inbounds_to_managed_head_security_group(
            compute_security_groups, login_security_groups, managed_head_security_group
        )

        self._add_inbounds_to_managed_login_security_groups(
            head_node_security_groups,
            compute_security_groups,
            managed_login_security_groups,
        )

        self._add_inbounds_to_managed_compute_security_group(
            head_node_security_groups,
            login_security_groups,
            custom_compute_security_groups,
            managed_compute_security_group,
        )

    def _add_inbounds_to_managed_head_security_group(
        self, compute_security_groups, login_security_groups, managed_head_security_group
    ):
        if managed_head_security_group:
            for index, security_group in enumerate(compute_security_groups):
                # Access to head node from compute nodes
                self._allow_all_ingress(
                    f"HeadNodeSecurityGroupComputeIngress{index}", security_group, managed_head_security_group.ref
                )
            for index, security_group in enumerate(login_security_groups):
                # Access to head node from login nodes
                self._allow_all_ingress(
                    f"HeadNodeSecurityGroupLoginSlurmIngress{index}",
                    security_group,
                    managed_head_security_group.ref,
                    ip_protocol="tcp",
                    port=SLURM_PORTS_RANGE,
                )
                self._allow_all_ingress(
                    f"HeadNodeSecurityGroupLoginNfsIngress{index}",
                    security_group,
                    managed_head_security_group.ref,
                    ip_protocol="tcp",
                    port=NFS_PORT,
                )

    def _add_inbounds_to_managed_login_security_groups(
        self,
        head_node_security_groups,
        compute_security_groups,
        managed_login_security_groups,
    ):
        if managed_login_security_groups:
            for pool_name, managed_security_group in managed_login_security_groups.items():
                # Access to login nodes from head node
                for index, security_group in enumerate(head_node_security_groups):
                    self._allow_all_ingress(
                        f"{pool_name}LoginSecurityGroupHeadNodeIngress{index}",
                        security_group,
                        managed_security_group.ref,
                    )
                # Access to login nodes from compute nodes
                for index, security_group in enumerate(compute_security_groups):
                    self._allow_all_ingress(
                        f"{pool_name}LoginSecurityGroupComputeIngress{index}",
                        security_group,
                        managed_security_group.ref,
                    )

    def _add_inbounds_to_managed_compute_security_group(
        self,
        head_node_security_groups,
        login_security_groups,
        custom_compute_security_groups,
        managed_compute_security_group,
    ):
        if managed_compute_security_group:
            # Access to compute nodes from head node and login nodes
            for index, security_group in enumerate(head_node_security_groups):
                self._allow_all_ingress(
                    f"ComputeSecurityGroupHeadNodeIngress{index}",
                    security_group,
                    managed_compute_security_group.ref,
                )
            for index, security_group in enumerate(login_security_groups):
                self._allow_all_ingress(
                    f"ComputeSecurityGroupLoginIngress{index}",
                    security_group,
                    managed_compute_security_group.ref,
                )
            for index, security_group in enumerate(custom_compute_security_groups):
                self._allow_all_ingress(
                    f"ComputeSecurityGroupCustomComputeSecurityGroupIngress{index}",
                    security_group,
                    managed_compute_security_group.ref,
                )

    def _allow_all_ingress(self, description, source_security_group_id, group_id, ip_protocol="-1", port=(0, 65535)):
        return ec2.CfnSecurityGroupIngress(
            self.stack,
            description,
            ip_protocol=ip_protocol,
            from_port=port[0] if isinstance(port, collections.abc.Sequence) else port,
            to_port=port[1] if isinstance(port, collections.abc.Sequence) else port,
            source_security_group_id=source_security_group_id,
            group_id=group_id,
        )

    def _allow_all_egress(self, description, destination_security_group_id, group_id):
        return ec2.CfnSecurityGroupEgress(
            self.stack,
            description,
            ip_protocol="-1",
            from_port=0,
            to_port=65535,
            destination_security_group_id=destination_security_group_id,
            group_id=group_id,
        )

    def _add_storage_security_group(self, storage_cfn_id, storage):
        storage_type = storage.shared_storage_type
        storage_security_group = ec2.CfnSecurityGroup(
            self.stack,
            "{0}SecurityGroup".format(storage_cfn_id),
            group_description=f"Allow access to {storage_type} file system {storage_cfn_id}",
            vpc_id=self.config.vpc_id,
        )
        rules = []
        storage_deletion_policy = convert_deletion_policy(storage.deletion_policy)
        storage_security_group.cfn_options.deletion_policy = (
            storage_security_group.cfn_options.update_replace_policy
        ) = storage_deletion_policy

        target_security_groups = {
            "Head": self._get_head_node_security_groups(),
            "Compute": self._get_compute_security_groups(),
            "Login": self._get_login_security_groups(),
            "Storage": [storage_security_group.ref],
        }

        # Deduplicate SGs to avoid creating identical rules for the same security group.
        # This prevents EC2 duplicate rule errors which are susceptible to eventual consistency issues.
        seen_sgs = set()
        for sg_type, sg_refs in target_security_groups.items():
            for sg_ref_id, sg_ref in enumerate(sg_refs):
                # This conversion is required because sg_ref could either be a string or a CDK token reference.
                # A CDK token must be converted to a string to make it comparable within the set.
                sg_key = str(sg_ref)
                if sg_key in seen_sgs:
                    continue
                seen_sgs.add(sg_key)
                # TODO Scope down ingress rules to allow only traffic on the strictly necessary ports.
                #      Currently scoped down only on Login nodes to limit blast radius.
                ingress_protocol = "-1"
                ingress_port = ALL_PORTS_RANGE
                if sg_type == "Login":
                    if storage_type == SharedStorageType.EFS:
                        ingress_protocol = "tcp"
                        ingress_port = EFS_PORT
                    elif storage_type == SharedStorageType.FSX:
                        ingress_protocol = "tcp"
                        ingress_port = FSX_PORTS[LUSTRE]["tcp"][0]
                ingress_rule = self._allow_all_ingress(
                    description=f"{storage_cfn_id}SecurityGroup{sg_type}Ingress{sg_ref_id}",
                    source_security_group_id=sg_ref,
                    group_id=storage_security_group.ref,
                    ip_protocol=ingress_protocol,
                    port=ingress_port,
                )
                rules.append(ingress_rule)

                egress_rule = self._allow_all_egress(
                    description=f"{storage_cfn_id}SecurityGroup{sg_type}Egress{sg_ref_id}",
                    destination_security_group_id=sg_ref,
                    group_id=storage_security_group.ref,
                )
                rules.append(egress_rule)

                if sg_type == "Storage":
                    ingress_rule.cfn_options.deletion_policy = ingress_rule.cfn_options.update_replace_policy = (
                        storage_deletion_policy
                    )
                    egress_rule.cfn_options.deletion_policy = egress_rule.cfn_options.update_replace_policy = (
                        storage_deletion_policy
                    )

        return storage_security_group, rules

    def _add_compute_security_group(self):
        compute_security_group = ec2.CfnSecurityGroup(
            self.stack,
            "ComputeSecurityGroup",
            group_description="Allow access to compute nodes",
            vpc_id=self.config.vpc_id,
        )

        # ComputeSecurityGroupEgress
        # Access to other compute nodes from compute nodes
        compute_security_group_egress = ec2.CfnSecurityGroupEgress(
            self.stack,
            "ComputeSecurityGroupEgress",
            ip_protocol="-1",
            from_port=0,
            to_port=65535,
            destination_security_group_id=compute_security_group.ref,
            group_id=compute_security_group.ref,
        )

        # ComputeSecurityGroupNormalEgress
        # Internet access from compute nodes
        ec2.CfnSecurityGroupEgress(
            self.stack,
            "ComputeSecurityGroupNormalEgress",
            ip_protocol="-1",
            from_port=0,
            to_port=65535,
            cidr_ip="0.0.0.0/0",
            group_id=compute_security_group.ref,
        ).add_depends_on(compute_security_group_egress)

        # ComputeSecurityGroupIngress
        # Access to compute nodes from other compute nodes
        ec2.CfnSecurityGroupIngress(
            self.stack,
            "ComputeSecurityGroupIngress",
            ip_protocol="-1",
            from_port=0,
            to_port=65535,
            source_security_group_id=compute_security_group.ref,
            group_id=compute_security_group.ref,
        )

        return compute_security_group

    def _add_login_nodes_security_group(self):
        """Return a dictionary mapping each login node pool name to its respective managed security group."""
        pool_to_managed_security_group_dict = dict()

        for pool in self.config.login_nodes.pools:
            # Check if the pool has user-defined security groups
            if not pool.networking.security_groups:
                security_group_ingress_rules = [
                    # Add rule for SSH access
                    get_source_ingress_rule(pool.ssh.allowed_ips)
                ]
                # Add rule for DCV access if enabled
                if pool.has_dcv_enabled:
                    security_group_ingress_rules.append(
                        ec2.CfnSecurityGroup.IngressProperty(
                            ip_protocol="tcp",
                            from_port=pool.dcv.port,
                            to_port=pool.dcv.port,
                            cidr_ip=pool.dcv.allowed_ips,
                        )
                    )
                pool_to_managed_security_group_dict[pool.name] = ec2.CfnSecurityGroup(
                    self.stack,
                    f"{pool.name}LoginNodesSecurityGroup",
                    group_description=f"Enable access to {pool.name} login nodes",
                    vpc_id=self.config.vpc_id,
                    security_group_ingress=security_group_ingress_rules,
                )

        return pool_to_managed_security_group_dict

    def _add_head_security_group(self):
        head_security_group_ingress = [
            # SSH access
            get_source_ingress_rule(self.config.head_node.ssh.allowed_ips)
        ]

        if self.config.is_dcv_enabled:
            head_security_group_ingress.append(
                # DCV access
                ec2.CfnSecurityGroup.IngressProperty(
                    ip_protocol="tcp",
                    from_port=self.config.head_node.dcv.port,
                    to_port=self.config.head_node.dcv.port,
                    cidr_ip=self.config.head_node.dcv.allowed_ips,
                )
            )
        return ec2.CfnSecurityGroup(
            self.stack,
            "HeadNodeSecurityGroup",
            group_description="Enable access to the head node",
            vpc_id=self.config.vpc_id,
            security_group_ingress=head_security_group_ingress,
        )

    def _add_shared_storage(self, storage):
        """Add specific Cfn Resources to map the shared storage and store the output filesystem id."""
        storage_list = self.shared_storage_infos[storage.shared_storage_type]
        cfn_resource_id = "{0}{1}".format(storage.shared_storage_type.name, create_hash_suffix(storage.name))
        if storage.shared_storage_type == SharedStorageType.FSX:
            storage_list.append(StorageInfo(self._add_fsx_storage(cfn_resource_id, storage), storage))
        elif storage.shared_storage_type == SharedStorageType.EBS:
            storage_list.append(StorageInfo(self._add_ebs_volume(cfn_resource_id, storage), storage))
        elif storage.shared_storage_type == SharedStorageType.EFS:
            storage_list.append(StorageInfo(self._add_efs_storage(cfn_resource_id, storage), storage))
        elif storage.shared_storage_type == SharedStorageType.RAID:
            storage_list.extend(self._add_raid_volume(cfn_resource_id, storage))
        self.shared_storage_mount_dirs[storage.shared_storage_type].append(storage.mount_dir)
        self.shared_storage_attributes[storage.shared_storage_type]["MountDirPermissions"].append(
            self._get_mount_dir_permissions(storage)
        )

    @staticmethod
    def _get_mount_dir_permissions(storage):
        """
        Return the value the cookbook uses to set the permissions of the mount directory of the storage.

        NONE when the permissions of the file system must be left unchanged, the mode set in Permissions if any,
        DEFAULT otherwise, so the cookbook keeps its default mode for the mount directory (1777, or 755 for /home).
        """
        mount_dir_permissions = storage.mount_dir_permissions
        if not mount_dir_permissions.set_permissions:
            return "NONE"
        return mount_dir_permissions.configured_permissions or "DEFAULT"

    def _add_fsx_storage(self, id: str, shared_fsx: BaseSharedFsx):
        """Add specific Cfn Resources to map the FSX storage."""
        if isinstance(shared_fsx, SharedFsxLustre):
            fsx_id = shared_fsx.file_system_id
        elif isinstance(shared_fsx, ExistingFileCache):
            fsx_id = shared_fsx.file_cache_id
        else:
            fsx_id = shared_fsx.volume_id
        mount_name = ""
        dns_name = ""
        volume_junction_path = ""
        if fsx_id:
            dns_name = shared_fsx.existing_dns_name
            if isinstance(shared_fsx, ExistingFsxOntap):
                volume_junction_path = shared_fsx.junction_path
            if isinstance(shared_fsx, ExistingFsxOpenZfs):
                volume_junction_path = shared_fsx.volume_path
            if isinstance(shared_fsx, SharedFsxLustre):
                mount_name = shared_fsx.existing_mount_name
            if isinstance(shared_fsx, ExistingFileCache):
                mount_name = shared_fsx.file_cache_mount_name
        else:
            fsx_id, mount_name = self._add_managed_fsx(fsx_id, id, mount_name, shared_fsx)

        self.shared_storage_attributes[shared_fsx.shared_storage_type]["DNSNames"].append(dns_name)
        self.shared_storage_attributes[shared_fsx.shared_storage_type]["MountNames"].append(mount_name)
        self.shared_storage_attributes[shared_fsx.shared_storage_type]["VolumeJunctionPaths"].append(
            volume_junction_path
        )
        self.shared_storage_attributes[shared_fsx.shared_storage_type]["FileSystemTypes"].append(
            shared_fsx.file_system_type
        )

        return fsx_id

    def _add_managed_fsx(self, fsx_id, id, mount_name, shared_fsx):
        # Drive cache type must be set for HDD (Either "NONE" or "READ"), and must not be set for SDD (None).
        drive_cache_type = None
        if shared_fsx.fsx_storage_type == "HDD":
            if shared_fsx.drive_cache_type:
                drive_cache_type = shared_fsx.drive_cache_type
            else:
                drive_cache_type = "NONE"
        file_system_security_group, security_group_rules = self._add_storage_security_group(id, shared_fsx)
        fsx_resource = fsx.CfnFileSystem(
            self.stack,
            id,
            storage_capacity=shared_fsx.storage_capacity,
            lustre_configuration=fsx.CfnFileSystem.LustreConfigurationProperty(
                deployment_type=shared_fsx.deployment_type,
                data_compression_type=shared_fsx.data_compression_type,
                imported_file_chunk_size=shared_fsx.imported_file_chunk_size,
                export_path=shared_fsx.export_path,
                import_path=shared_fsx.import_path,
                weekly_maintenance_start_time=shared_fsx.weekly_maintenance_start_time,
                automatic_backup_retention_days=shared_fsx.automatic_backup_retention_days,
                copy_tags_to_backups=shared_fsx.copy_tags_to_backups,
                daily_automatic_backup_start_time=shared_fsx.daily_automatic_backup_start_time,
                per_unit_storage_throughput=shared_fsx.per_unit_storage_throughput,
                auto_import_policy=shared_fsx.auto_import_policy,
                drive_cache_type=drive_cache_type,
            ),
            backup_id=shared_fsx.backup_id,
            kms_key_id=shared_fsx.kms_key_id,
            file_system_type=LUSTRE,
            storage_type=shared_fsx.fsx_storage_type,
            subnet_ids=self.config.compute_subnet_ids[0:1],
            security_group_ids=[file_system_security_group.ref],
            file_system_type_version=shared_fsx.file_system_type_version,
            tags=[CfnTag(key="Name", value=shared_fsx.name)],
        )
        # If the file system already exists, keep it in its subnets, because changing them replaces the file system,
        # deleting the existing one and its data.
        # The subnets are kept even if no longer used by the cluster: the file system is reachable from any subnet
        # in the VPC.
        existing_subnet_ids = self.config.existing_fsx_file_system_subnets.get(
            self.stack.resolve(fsx_resource.logical_id)
        )
        if existing_subnet_ids:
            fsx_resource.subnet_ids = existing_subnet_ids
        for rule in security_group_rules:
            fsx_resource.add_depends_on(rule)
        fsx_resource.cfn_options.deletion_policy = fsx_resource.cfn_options.update_replace_policy = (
            convert_deletion_policy(shared_fsx.deletion_policy)
        )
        fsx_id = fsx_resource.ref
        self._add_dra(fsx_id, shared_fsx)
        # Get MountName for new filesystem. DNSName cannot be retrieved from CFN and will be generated in cookbook
        mount_name = fsx_resource.attr_lustre_mount_name
        return fsx_id, mount_name

    def _add_dra(self, fsx_id: str, shared_fsx: BaseSharedFsx):
        """Add Cfn Data Repository Association Resources."""
        if shared_fsx.data_repository_associations:
            for dra in shared_fsx.data_repository_associations:
                dra_id = "{0}{1}".format(dra.name, create_hash_suffix(dra.name))
                s3 = None
                if dra.auto_export_policy and dra.auto_import_policy:
                    s3 = fsx.CfnDataRepositoryAssociation.S3Property(
                        auto_export_policy=fsx.CfnDataRepositoryAssociation.AutoExportPolicyProperty(
                            events=dra.auto_export_policy
                        ),
                        auto_import_policy=fsx.CfnDataRepositoryAssociation.AutoImportPolicyProperty(
                            events=dra.auto_import_policy
                        ),
                    )
                elif dra.auto_import_policy:
                    s3 = fsx.CfnDataRepositoryAssociation.S3Property(
                        auto_import_policy=fsx.CfnDataRepositoryAssociation.AutoImportPolicyProperty(
                            events=dra.auto_import_policy
                        ),
                    )
                elif dra.auto_export_policy:
                    s3 = fsx.CfnDataRepositoryAssociation.S3Property(
                        auto_export_policy=fsx.CfnDataRepositoryAssociation.AutoExportPolicyProperty(
                            events=dra.auto_export_policy
                        ),
                    )
                fsx.CfnDataRepositoryAssociation(
                    self.stack,
                    dra_id,
                    batch_import_meta_data_on_create=dra.batch_import_meta_data_on_create,
                    data_repository_path=dra.data_repository_path,
                    file_system_id=fsx_id,
                    file_system_path=dra.file_system_path,
                    imported_file_chunk_size=dra.imported_file_chunk_size,
                    s3=s3,
                    tags=[CfnTag(key="Name", value=dra.name)],
                )

    def _add_efs_storage(self, id: str, shared_efs: SharedEfs):
        """Add specific Cfn Resources to map the EFS storage."""
        # EFS FileSystem
        efs_id = shared_efs.file_system_id
        deletion_policy = convert_deletion_policy(shared_efs.deletion_policy)
        if not efs_id and shared_efs.mount_dir:
            efs_resource = efs.CfnFileSystem(
                self.stack,
                id,
                encrypted=shared_efs.encrypted,
                kms_key_id=shared_efs.kms_key_id,
                performance_mode=shared_efs.performance_mode,
                provisioned_throughput_in_mibps=shared_efs.provisioned_throughput,
                throughput_mode=shared_efs.throughput_mode,
            )
            efs_resource.tags.set_tag(key="Name", value=shared_efs.name)
            efs_resource.cfn_options.deletion_policy = efs_resource.cfn_options.update_replace_policy = deletion_policy
            efs_id = efs_resource.ref

            # Create Mount Targets
            checked_availability_zones = []

            # Mount Targets for Compute Fleet
            compute_subnet_ids = self.config.compute_subnet_ids
            file_system_security_group, _ = self._add_storage_security_group(id, shared_efs)

            for subnet_id in compute_subnet_ids:
                self._add_efs_mount_target(
                    id,
                    efs_id,
                    [file_system_security_group],
                    subnet_id,
                    checked_availability_zones,
                    deletion_policy,
                )

            # Mount Target for Head Node
            self._add_efs_mount_target(
                id,
                efs_id,
                [file_system_security_group],
                self.config.head_node.networking.subnet_id,
                checked_availability_zones,
                deletion_policy,
            )

            # Mount Targets for Login Nodes
            if self.config.login_nodes:
                for pool in self.config.login_nodes.pools:
                    for subnet_id in pool.networking.subnet_ids:
                        self._add_efs_mount_target(
                            id,
                            efs_id,
                            [file_system_security_group],
                            subnet_id,
                            checked_availability_zones,
                            deletion_policy,
                        )

        self.shared_storage_attributes[SharedStorageType.EFS]["EncryptionInTransits"].append(
            shared_efs.encryption_in_transit
        )
        self.shared_storage_attributes[SharedStorageType.EFS]["IamAuthorizations"].append(shared_efs.iam_authorization)
        self.shared_storage_attributes[SharedStorageType.EFS]["AccessPointIds"].append(shared_efs.access_point_id)

        return efs_id

    def _add_efs_mount_target(
        self,
        efs_cfn_resource_id,
        file_system_id,
        security_groups,
        subnet_id,
        checked_availability_zones,
        deletion_policy,
    ):
        """Create a EFS Mount Point for the file system, if not already available on the same AZ."""
        availability_zone = AWSApi.instance().ec2.get_subnet_avail_zone(subnet_id)
        if availability_zone not in checked_availability_zones:
            efs_resource = efs.CfnMountTarget(
                self.stack,
                "{0}MT{1}".format(efs_cfn_resource_id, availability_zone),
                file_system_id=file_system_id,
                security_groups=[sg.ref for sg in security_groups],
                subnet_id=subnet_id,
            )
            # EFS allows a single mount target per AZ: if the mount target already exists, keep it in its subnet,
            # because moving it to another subnet of the same AZ makes the update fail.
            # The subnet is kept even if no longer used by the cluster: the mount target is reachable from any subnet
            # of the AZ in the VPC.
            existing_subnet_id = self.config.existing_efs_mount_target_subnets.get(
                self.stack.resolve(efs_resource.logical_id)
            )
            if existing_subnet_id:
                efs_resource.subnet_id = existing_subnet_id
            efs_resource.cfn_options.deletion_policy = efs_resource.cfn_options.update_replace_policy = deletion_policy
            checked_availability_zones.append(availability_zone)

    def _add_raid_volume(self, id_prefix: str, shared_ebs: SharedEbs):
        """Add specific Cfn Resources to map the RAID EBS storage."""
        ebs_ids = []
        for index in range(shared_ebs.raid.number_of_volumes):
            ebs_ids.append(StorageInfo(self._add_cfn_volume(f"{id_prefix}Volume{index}", shared_ebs), shared_ebs))

        self.shared_storage_attributes[shared_ebs.shared_storage_type]["Type"] = str(shared_ebs.raid.raid_type)

        return ebs_ids

    def _add_ebs_volume(self, id: str, shared_ebs: SharedEbs):
        """Add specific Cfn Resources to map the EBS storage."""
        ebs_id = shared_ebs.volume_id
        if not ebs_id and shared_ebs.mount_dir:
            ebs_id = self._add_cfn_volume(id, shared_ebs)
        return ebs_id

    def _add_cfn_volume(self, id: str, shared_ebs: SharedEbs):
        volume = ec2.CfnVolume(
            self.stack,
            id,
            availability_zone=self.config.head_node.networking.availability_zone,
            encrypted=shared_ebs.encrypted,
            iops=shared_ebs.iops,
            throughput=shared_ebs.throughput,
            kms_key_id=shared_ebs.kms_key_id,
            size=shared_ebs.size,
            snapshot_id=shared_ebs.snapshot_id,
            volume_type=shared_ebs.volume_type,
            tags=[CfnTag(key="Name", value=shared_ebs.name)],
        )
        volume.cfn_options.deletion_policy = volume.cfn_options.update_replace_policy = convert_deletion_policy(
            shared_ebs.deletion_policy
        )
        return volume.ref

    def _add_wait_condition(self):
        wait_condition_handle = cfn.CfnWaitConditionHandle(
            self.stack, id="HeadNodeWaitConditionHandle" + self.timestamp
        )
        wait_condition = cfn.CfnWaitCondition(
            self.stack,
            id="HeadNodeWaitCondition" + self.timestamp,
            count=1,
            handle=wait_condition_handle.ref,
            timeout=str(
                get_attr(self.config, "dev_settings.timeouts.head_node_bootstrap_timeout", NODE_BOOTSTRAP_TIMEOUT)
            ),
        )
        return wait_condition, wait_condition_handle

    def _add_head_node(self):
        head_node = self.config.head_node
        head_lt_security_groups = self._get_head_node_security_groups_full()

        # LT network interfaces
        head_lt_nw_interfaces = [
            ec2.CfnLaunchTemplate.NetworkInterfaceProperty(
                device_index=0,
                network_interface_id=self._head_eni.ref,
            )
        ]
        for network_card in head_node.network_cards_list[1:]:
            head_lt_nw_interfaces.append(
                ec2.CfnLaunchTemplate.NetworkInterfaceProperty(
                    device_index=0 if network_card.maximum_network_interfaces() == 1 else 1,
                    network_card_index=network_card.network_card_index(),
                    groups=head_lt_security_groups,
                    subnet_id=head_node.networking.subnet_id,
                )
            )

        cloudformation_url = get_service_endpoint("cloudformation", self.config.region)

        # Head node Launch Template
        launch_template_id = "HeadNodeLaunchTemplate"
        head_node_launch_template = ec2.CfnLaunchTemplate(
            self.stack,
            launch_template_id,
            launch_template_data=ec2.CfnLaunchTemplate.LaunchTemplateDataProperty(
                instance_type=head_node.instance_type,
                block_device_mappings=self._launch_template_builder.get_block_device_mappings(
                    head_node.local_storage.root_volume,
                    AWSApi.instance().ec2.describe_image(self.config.head_node_ami).device_name,
                ),
                key_name=head_node.ssh.key_name,
                network_interfaces=head_lt_nw_interfaces,
                image_id=self.config.head_node_ami,
                ebs_optimized=head_node.is_ebs_optimized,
                iam_instance_profile=ec2.CfnLaunchTemplate.IamInstanceProfileProperty(
                    name=self._head_node_instance_profile
                ),
                metadata_options=ec2.CfnLaunchTemplate.MetadataOptionsProperty(
                    http_tokens=get_http_tokens_setting(self.config.imds.imds_support)
                ),
                user_data=Fn.base64(
                    Fn.sub(
                        get_user_data_content("../resources/head_node/user_data.sh"),
                        {
                            **{
                                "DisableMultiThreadingManually": (
                                    "true" if head_node.disable_simultaneous_multithreading_manually else "false"
                                ),
                                "CloudFormationUrl": cloudformation_url,
                            },
                            **get_common_user_data_env(head_node, self.config),
                        },
                    )
                ),
            ),
        )

        # Metadata
        head_node_launch_template.add_metadata("Comment", "AWS ParallelCluster Head Node")
        # CloudFormation::Init metadata

        # Process ultraserver capacity block information for DNA JSON
        # This section collects capacity block sizes for ultraserver instances (e.g., p6e-gb200)
        # and validates that they conform to allowed size configurations for Slurm topology
        cluster_ultraserver_capacity_block_dict = self.config.ultraserver_capacity_block_dict
        cluster_ultraserver_capacity_block_sizes_dict = process_ultraserver_capacity_block_sizes(
            cluster_ultraserver_capacity_block_dict
        )

        dna_json = json.dumps(
            {
                "cluster": {
                    "stack_name": self._stack_name,
                    "stack_arn": self.stack.stack_id,
                    "raid_vol_ids": get_shared_storage_ids_by_type(self.shared_storage_infos, SharedStorageType.RAID),
                    "raid_mount_dir_permissions": to_comma_separated_string(
                        self.shared_storage_attributes[SharedStorageType.RAID]["MountDirPermissions"]
                    ),
                    "raid_shared_dir": to_comma_separated_string(
                        self.shared_storage_mount_dirs[SharedStorageType.RAID]
                    ),
                    "raid_type": to_comma_separated_string(
                        self.shared_storage_attributes[SharedStorageType.RAID]["Type"]
                    ),
                    "base_os": self.config.image.os,
                    "region": self.stack.region,
                    "shared_storage_type": self.config.head_node.shared_storage_type.lower(),
                    "default_user_home": (
                        self.config.deployment_settings.default_user_home.lower()
                        if (
                            self.config.deployment_settings is not None
                            and self.config.deployment_settings.default_user_home is not None
                        )
                        else DefaultUserHomeType.SHARED.value.lower()
                    ),
                    "efs_fs_ids": get_shared_storage_ids_by_type(self.shared_storage_infos, SharedStorageType.EFS),
                    "efs_mount_dir_permissions": to_comma_separated_string(
                        self.shared_storage_attributes[SharedStorageType.EFS]["MountDirPermissions"]
                    ),
                    "efs_shared_dirs": to_comma_separated_string(self.shared_storage_mount_dirs[SharedStorageType.EFS]),
                    "efs_encryption_in_transits": to_comma_separated_string(
                        self.shared_storage_attributes[SharedStorageType.EFS]["EncryptionInTransits"],
                        use_lower_case=True,
                    ),
                    "efs_iam_authorizations": to_comma_separated_string(
                        self.shared_storage_attributes[SharedStorageType.EFS]["IamAuthorizations"], use_lower_case=True
                    ),
                    "efs_access_point_ids": to_comma_separated_string(
                        self.shared_storage_attributes[SharedStorageType.EFS]["AccessPointIds"],
                        use_lower_case=True,
                    ),
                    "fsx_fs_ids": get_shared_storage_ids_by_type(self.shared_storage_infos, SharedStorageType.FSX),
                    "fsx_mount_names": to_comma_separated_string(
                        self.shared_storage_attributes[SharedStorageType.FSX]["MountNames"]
                    ),
                    "fsx_dns_names": to_comma_separated_string(
                        self.shared_storage_attributes[SharedStorageType.FSX]["DNSNames"]
                    ),
                    "fsx_volume_junction_paths": to_comma_separated_string(
                        self.shared_storage_attributes[SharedStorageType.FSX]["VolumeJunctionPaths"]
                    ),
                    "fsx_fs_types": to_comma_separated_string(
                        self.shared_storage_attributes[SharedStorageType.FSX]["FileSystemTypes"]
                    ),
                    "fsx_mount_dir_permissions": to_comma_separated_string(
                        self.shared_storage_attributes[SharedStorageType.FSX]["MountDirPermissions"]
                    ),
                    "fsx_shared_dirs": to_comma_separated_string(self.shared_storage_mount_dirs[SharedStorageType.FSX]),
                    "volume": get_shared_storage_ids_by_type(self.shared_storage_infos, SharedStorageType.EBS),
                    "scheduler": self.config.scheduling.scheduler,
                    "ephemeral_dir": (
                        head_node.local_storage.ephemeral_volume.mount_dir
                        if head_node.local_storage.ephemeral_volume
                        else DEFAULT_EPHEMERAL_DIR
                    ),
                    "ebs_mount_dir_permissions": to_comma_separated_string(
                        self.shared_storage_attributes[SharedStorageType.EBS]["MountDirPermissions"]
                    ),
                    "ebs_shared_dirs": to_comma_separated_string(self.shared_storage_mount_dirs[SharedStorageType.EBS]),
                    "proxy": head_node.networking.proxy.http_proxy_address if head_node.networking.proxy else "NONE",
                    "node_type": "HeadNode",
                    "cluster_user": OS_MAPPING[self.config.image.os]["user"],
                    "ddb_table": self.dynamodb_table_status.ref,
                    "log_group_name": (
                        self.log_group.log_group_name if self.config.monitoring.logs.cloud_watch.enabled else "NONE"
                    ),
                    "dcv_enabled": "head_node" if self.config.is_dcv_enabled else "false",
                    "dcv_port": head_node.dcv.port if head_node.dcv else "NONE",
                    "enable_intel_hpc_platform": "true" if self.config.is_intel_hpc_platform_enabled else "false",
                    "cw_logging_enabled": "true" if self.config.is_cw_logging_enabled else "false",
                    "log_rotation_enabled": "true" if self.config.is_log_rotation_enabled else "false",
                    "cluster_s3_bucket": self.bucket.name,
                    "cluster_config_s3_key": "{0}/configs/{1}".format(
                        self.bucket.artifact_directory, PCLUSTER_S3_ARTIFACTS_DICT.get("config_name")
                    ),
                    "cluster_config_version": self.config.config_version,
                    "instance_types_data_version": self.config.instance_types_data_version,
                    "change_set_s3_key": f"{self.bucket.artifact_directory}/configs/"
                    f"{PCLUSTER_S3_ARTIFACTS_DICT.get('change_set_name')}",
                    "instance_types_data_s3_key": f"{self.bucket.artifact_directory}/configs/"
                    f"{PCLUSTER_S3_ARTIFACTS_DICT.get('instance_types_data_name')}",
                    "custom_node_package": self.config.custom_node_package or "",
                    "head_node_imds_secured": str(self.config.head_node.imds.secured).lower(),
                    "compute_node_bootstrap_timeout": get_attr(
                        self.config, "dev_settings.timeouts.compute_node_bootstrap_timeout", NODE_BOOTSTRAP_TIMEOUT
                    ),
                    "disable_sudo_access_for_default_user": (
                        "true"
                        if self.config.deployment_settings
                        and self.config.deployment_settings.disable_sudo_access_default_user
                        else "false"
                    ),
                    "launch_template_id": launch_template_id,
                    **(
                        {"p6egb200_block_sizes": cluster_ultraserver_capacity_block_sizes_dict[P6E_GB200]}
                        if P6E_GB200 in cluster_ultraserver_capacity_block_sizes_dict
                        and cluster_ultraserver_capacity_block_sizes_dict[P6E_GB200]
                        else {}
                    ),
                    **(get_slurm_specific_dna_json_for_head_node(self.config, self.scheduler_resources)),
                    **get_directory_service_dna_json_for_head_node(self.config),
                },
            },
            indent=4,
        )

        cfn_init = {
            "configSets": {
                "deployFiles": ["deployConfigFiles"],
                "default": [
                    "chefPrepEnv",
                    "shellRunPreInstall",
                    "chefConfig",
                    "shellRunPostInstall",
                    "chefFinalize",
                ],
                "update": ["deployConfigFiles", "chefUpdate"],
            },
            "deployConfigFiles": {
                "files": {
                    f"{PCLUSTER_TMP_DIR}/dna.json": {
                        "content": dna_json,
                        "mode": "000644",
                        "owner": "root",
                        "group": "root",
                        "encoding": "plain",
                    },
                    f"{PCLUSTER_TMP_DIR}/extra.json": {
                        "mode": "000644",
                        "owner": "root",
                        "group": "root",
                        "content": self.config.extra_chef_attributes,
                    },
                    f"{PCLUSTER_TMP_DIR}/wait_condition_handle.txt": {
                        "mode": "000600",
                        "owner": "root",
                        "group": "root",
                        "content": self.wait_condition_handle.ref,
                    },
                },
                "commands": {
                    "mkdir": {"command": "mkdir -p /etc/chef/ohai/hints"},
                    "touch": {"command": "touch /etc/chef/ohai/hints/ec2.json"},
                    "jq": {
                        "command": (
                            f'jq -s ".[0] * .[1]" {PCLUSTER_TMP_DIR}/dna.json '
                            f"{PCLUSTER_TMP_DIR}/extra.json > /etc/chef/dna.json "
                            f'|| ( echo "jq not installed"; cp {PCLUSTER_TMP_DIR}/dna.json /etc/chef/dna.json )'
                        )
                    },
                },
            },
            "chefPrepEnv": {
                "commands": {
                    "chef": {
                        "command": (
                            "cinc-client --local-mode --config /etc/chef/client.rb --log_level info "
                            "--logfile /var/log/chef-client.log --force-formatter --no-color "
                            "--chef-zero-port 8889 --json-attributes /etc/chef/dna.json "
                            "--override-runlist aws-parallelcluster-entrypoints::init"
                        ),
                        "cwd": "/etc/chef",
                    }
                }
            },
            "shellRunPreInstall": {
                "commands": {"runpreinstall": {"command": "/opt/parallelcluster/scripts/fetch_and_run -preinstall"}}
            },
            "chefConfig": {
                "commands": {
                    "chef": {
                        "command": (
                            "cinc-client --local-mode --config /etc/chef/client.rb --log_level info "
                            "--logfile /var/log/chef-client.log --force-formatter --no-color "
                            "--chef-zero-port 8889 --json-attributes /etc/chef/dna.json "
                            "--override-runlist aws-parallelcluster-entrypoints::config"
                        ),
                        "cwd": "/etc/chef",
                    }
                }
            },
            "shellRunPostInstall": {
                "commands": {"runpostinstall": {"command": "/opt/parallelcluster/scripts/fetch_and_run -postinstall"}}
            },
            "chefFinalize": {
                "commands": {
                    "chef": {
                        "command": (
                            "cinc-client --local-mode --config /etc/chef/client.rb --log_level info "
                            "--logfile /var/log/chef-client.log --force-formatter --no-color "
                            "--chef-zero-port 8889 --json-attributes /etc/chef/dna.json "
                            "--override-runlist aws-parallelcluster-entrypoints::finalize"
                        ),
                        "cwd": "/etc/chef",
                    },
                    "bootstrap": {
                        "command": (
                            "[ ! -f /opt/parallelcluster/.bootstrapped ] && echo ${cookbook_version} "
                            "| tee /opt/parallelcluster/.bootstrapped || exit 0"
                        )  # TODO check
                    },
                }
            },
            "chefUpdate": {
                "commands": {
                    "chef": {
                        # This command runs the update recipe and signals CloudFormation with the result.
                        # The trailing "|| exit 0" ensures cfn-hup always updates its local metadata cache
                        # (metadata_db.json) regardless of whether cfn-signal succeeds or fails.
                        # Without this, if cfn-signal fails (e.g., due to an expired wait condition handle
                        # after a rollback to a state older than 24h), cfn-hup would not update its cache
                        # and would enter an endless loop, re-triggering the update recipe every minute.
                        "command": (
                            ". /etc/parallelcluster/pcluster_cookbook_environment.sh; "
                            "cinc-client --local-mode --config /etc/chef/client.rb --log_level info"
                            " --logfile /var/log/chef-client.log --force-formatter --no-color"
                            " --chef-zero-port 8889 --json-attributes /etc/chef/dna.json"
                            " --override-runlist aws-parallelcluster-entrypoints::update &&"
                            " /opt/parallelcluster/scripts/fetch_and_run -postupdate &&"
                            f" $CFN_BOOTSTRAP_VIRTUALENV_PATH/cfn-signal --exit-code=0 --reason='Update complete'"
                            f" --region {self.stack.region} --url {cloudformation_url}"
                            f" '{self.wait_condition_handle.ref}' ||"
                            f" $CFN_BOOTSTRAP_VIRTUALENV_PATH/cfn-signal --exit-code=1 --reason='Update failed'"
                            f" --region {self.stack.region} --url {cloudformation_url}"
                            f" '{self.wait_condition_handle.ref}'"
                            " || exit 0"
                        ),
                        "cwd": "/etc/chef",
                    }
                }
            },
        }

        cfn_init["deployConfigFiles"]["files"]["/opt/parallelcluster/shared/launch-templates-config.json"] = {
            "mode": "000644",
            "owner": "root",
            "group": "root",
            "content": self._get_launch_templates_config(),
        }

        head_node_launch_template.add_metadata("AWS::CloudFormation::Init", cfn_init)
        head_node_instance = ec2.CfnInstance(
            self.stack,
            "HeadNode",
            launch_template=ec2.CfnInstance.LaunchTemplateSpecificationProperty(
                launch_template_id=head_node_launch_template.ref,
                version=head_node_launch_template.attr_latest_version_number,
            ),
            propagate_tags_to_volume_on_creation=True,
            tags=get_default_instance_tags(
                self._stack_name, self.config, head_node, "HeadNode", self.shared_storage_infos
            )
            + get_custom_tags(self.config),
        )
        head_node_instance.node.add_dependency(self.compute_fleet_resources)

        return head_node_instance

    def _get_launch_templates_config(self):
        if not self.compute_fleet_resources:
            return None

        lt_config = {"Queues": {}}
        for queue, compute_resources in self.compute_fleet_resources.launch_templates.items():
            lt_config["Queues"][queue] = {"ComputeResources": {}}
            for compute_resource, launch_template in compute_resources.items():
                lt_config["Queues"][queue]["ComputeResources"][compute_resource] = {
                    "LaunchTemplate": {
                        "Id": launch_template.ref,
                        "Version": launch_template.attr_latest_version_number,
                        "LogicalId": launch_template.logical_id,
                    }
                }

        # LoginPools record Name (for DescribeLaunchTemplateVersions lookup) and LogicalId
        # (filename suffix for the shared dna.json, must match the login node's own
        # launch_template_id). Id/Version are omitted to avoid a CloudFormation circular dependency:
        # head node LT metadata -> LoginNodes nested stack -> head node.
        if self.config.login_nodes and self.config.login_nodes.pools:
            lt_config["LoginPools"] = {
                pool.name: {
                    "LaunchTemplate": {
                        "Name": f"{self._stack_name}-{pool.name}",
                        "Version": "$Latest",
                        "LogicalId": f"LoginNodeLaunchTemplate{create_hash_suffix(pool.name)}",
                    }
                }
                for pool in self.config.login_nodes.pools
            }

        return lt_config

    # -- Conditions -------------------------------------------------------------------------------------------------- #

    def _condition_create_lambda_iam_role(self):
        return (
            not self.config.iam
            or not self.config.iam.roles
            or not self.config.iam.roles.lambda_functions_role
            or self.config.iam.roles.get_param("lambda_functions_role").implied
        )

    # -- Outputs ----------------------------------------------------------------------------------------------------- #

    def _add_outputs(self):
        # Storage filesystem Ids
        for storage_type, storage_list in self.shared_storage_infos.items():
            CfnOutput(
                self.stack,
                "{0}Ids".format(storage_type.name),
                description="{0} Filesystem IDs".format(storage_type.name),
                value=",".join(storage.id for storage in storage_list),
            )

        CfnOutput(
            self.stack,
            "HeadNodeInstanceID",
            description="ID of the head node instance",
            value=self.head_node_instance.ref,
        )

        CfnOutput(
            self.stack,
            "HeadNodePrivateIP",
            description="Private IP Address of the head node",
            value=self.head_node_instance.attr_private_ip,
        )

        CfnOutput(
            self.stack,
            "HeadNodePrivateDnsName",
            description="Private DNS name of the head node",
            value=self.head_node_instance.attr_private_dns_name,
        )
