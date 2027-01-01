# Copyright 2020 Amazon.com, Inc. or its affiliates. All Rights Reserved.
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
import datetime
import json
import logging
import math
import time

import boto3
import pytest
from assertpy import assert_that
from botocore.exceptions import ClientError
from remote_command_executor import RemoteCommandExecutor
from retrying import retry
from time_utils import minutes

from tests.common.assertions import assert_no_access_denied_in_cloudwatch_agent_log, assert_no_errors_in_service_log

CUSTOM_CW_AGENT_CONFIG_SCRIPT = "custom_cw_agent_config.sh"
FAKE_INSTANCE_ID = "i-00000000000000000"


# TODO This test should be converted into a unit test validating the content of the CFN template +
# a kitchen test validating that the CloudWatch Agent is emitting the expected metrics.
@pytest.mark.usefixtures("instance", "os", "scheduler")
@pytest.mark.parametrize(
    "dashboard_enabled, cw_log_enabled, alarms_enabled",
    [(True, True, True)],
)
def test_monitoring(
    dashboard_enabled,
    cw_log_enabled,
    alarms_enabled,
    region,
    scheduler,
    pcluster_config_reader,
    s3_bucket_factory,
    clusters_factory,
    test_datadir,
):
    # Upload custom CloudWatch agent config script to S3
    bucket_name = s3_bucket_factory()
    bucket = boto3.resource("s3", region_name=region).Bucket(bucket_name)
    bucket.upload_file(str(test_datadir / CUSTOM_CW_AGENT_CONFIG_SCRIPT), CUSTOM_CW_AGENT_CONFIG_SCRIPT)

    cluster_config = pcluster_config_reader(
        dashboard_enabled=str(dashboard_enabled).lower(),
        cw_log_enabled=str(cw_log_enabled).lower(),
        alarms_enabled=str(alarms_enabled).lower(),
        bucket_name=bucket_name,
        custom_cw_agent_script_url=f"s3://{bucket_name}/{CUSTOM_CW_AGENT_CONFIG_SCRIPT}",
    )
    cluster = clusters_factory(cluster_config)
    cw_client = boto3.client("cloudwatch", region_name=region)

    headnode_instance_id = cluster.get_cluster_instance_ids(node_type="HeadNode")[0]
    compute_instance_ids = cluster.get_cluster_instance_ids(node_type="Compute")
    # the MinCount is set to 1, so we should have at least one compute node
    logging.info(f"Retrieved compute nodes: {compute_instance_ids}")
    assert_that(compute_instance_ids).is_not_empty()

    # test CWAgent metrics
    # we only perform this test for one of the 3 test conditions
    # because this test could be time-consuming (we allow some retries to ensure we can get metrics data)
    if dashboard_enabled and cw_log_enabled:
        other_cluster_name = f"{cluster.cfn_name}-other"
        _publish_heartbeat_events(
            region, cluster.cfn_resources["CloudWatchLogGroup"], cluster_names=[cluster.cfn_name, other_cluster_name]
        )
        _test_metrics(cw_client, headnode_instance_id, compute_instance_ids[0], cluster.cfn_name, scheduler)
        _test_metrics_of_other_clusters(cw_client, cluster.cfn_name, other_cluster_name)

    # test dashboard and alarms
    _test_dashboard(cw_client, cluster.cfn_name, region, dashboard_enabled, cw_log_enabled)
    _test_alarms(cw_client, cluster.cfn_name, headnode_instance_id, alarms_enabled)

    # test detailed monitoring
    _test_detailed_monitoring(region, compute_instance_ids)

    # test custom CWAgent metric from OnNodeConfigured custom action
    _test_custom_metrics(cw_client, headnode_instance_id)

    # verify no errors in CloudWatch agent log
    remote_command_executor = RemoteCommandExecutor(cluster)
    assert_no_errors_in_service_log(remote_command_executor, "amazon-cloudwatch-agent")
    assert_no_access_denied_in_cloudwatch_agent_log(cluster)


@retry(stop_max_attempt_number=8, wait_fixed=minutes(2))
def _test_metrics(cw_client, headnode_instance_id, compute_instance_id, cluster_name, scheduler):
    # query for the past 20 minutes
    start_timestamp, end_timestamp = _get_start_end_timestamp(minutes=20)

    # test memory, disk, and clustermgtd heartbeat metrics are collected for the head node
    logging.info(f"Retrieving head node metrics from {start_timestamp} to {end_timestamp}")
    metrics_response_headnode = _get_metric_data(
        cw_client, start_timestamp, end_timestamp, instance_id=headnode_instance_id, cluster_name=cluster_name
    )
    logging.info("Head node metrics retrieved")
    mem_values = _get_metric_data_values(metrics_response_headnode, "mem")
    disk_values = _get_metric_data_values(metrics_response_headnode, "disk")
    clustermgtd_heartbeat_values = _get_metric_data_values(metrics_response_headnode, "clustermgtd_heartbeat")
    assert_that(mem_values).is_not_empty()
    assert_that(disk_values).is_not_empty()

    assert_that(clustermgtd_heartbeat_values).is_not_empty()

    # wait for additional 1 minute to reduce the chance of false negative result for compute nodes
    sleep_seconds = 60
    logging.info(f"Waiting {sleep_seconds} seconds for compute node metrics")
    time.sleep(sleep_seconds)

    # test memory and disk metrics are not collected for compute nodes
    metrics_response_compute = _get_metric_data(cw_client, start_timestamp, end_timestamp, compute_instance_id)
    mem_values = _get_metric_data_values(metrics_response_compute, "mem")
    disk_values = _get_metric_data_values(metrics_response_compute, "disk")
    assert_that(mem_values).is_empty()
    assert_that(disk_values).is_empty()


def _publish_heartbeat_events(region, log_group_name, cluster_names):
    """Write to the log group a clustermgtd heartbeat event for each cluster name, with a fake instance id."""
    logs_client = boto3.client("logs", region_name=region)
    log_stream_name = "test-monitoring-heartbeat-events"
    logs_client.create_log_stream(logGroupName=log_group_name, logStreamName=log_stream_name)
    logs_client.put_log_events(
        logGroupName=log_group_name,
        logStreamName=log_stream_name,
        logEvents=[
            {
                "timestamp": int(time.time() * 1000),
                "message": json.dumps(
                    {
                        "event-type": "clustermgtd-heartbeat",
                        "cluster-name": cluster_name,
                        "instance-id": FAKE_INSTANCE_ID,
                    }
                ),
            }
            for cluster_name in cluster_names
        ],
    )


@retry(stop_max_attempt_number=10, wait_fixed=minutes(1))
def _test_metrics_of_other_clusters(cw_client, cluster_name, other_cluster_name):
    """Verify that a log event with the name of another cluster does not generate a metric for that cluster."""
    start_timestamp, end_timestamp = _get_start_end_timestamp(minutes=20)
    heartbeat_values = {
        name: _get_metric_data_values(
            _get_metric_data(cw_client, start_timestamp, end_timestamp, FAKE_INSTANCE_ID, cluster_name=name),
            "clustermgtd_heartbeat",
        )
        for name in (cluster_name, other_cluster_name)
    }
    # The event with the name of the cluster shows that the metric filter has processed the events.
    assert_that(heartbeat_values[cluster_name]).is_not_empty()
    assert_that(heartbeat_values[other_cluster_name]).is_empty()


@retry(stop_max_attempt_number=10, wait_fixed=minutes(1))
def _test_custom_metrics(cw_client, headnode_instance_id):
    """Verify that the custom cpu_usage_idle metric from the OnNodeStart CWAgent config is available."""
    start_timestamp, end_timestamp = _get_start_end_timestamp(minutes=20)

    logging.info(f"Retrieving custom cpu_usage_idle metric for head node {headnode_instance_id}")
    response = cw_client.get_metric_data(
        MetricDataQueries=[
            {
                "Id": "cpu_idle",
                "MetricStat": {
                    "Metric": {
                        "Namespace": "CWAgent",
                        "MetricName": "cpu_usage_idle",
                        "Dimensions": [
                            {"Name": "InstanceId", "Value": headnode_instance_id},
                            {"Name": "cpu", "Value": "cpu-total"},
                        ],
                    },
                    "Period": 60,
                    "Stat": "Average",
                },
            },
        ],
        StartTime=start_timestamp,
        EndTime=end_timestamp,
    )
    cpu_idle_values = _get_metric_data_values(response, "cpu_idle")
    logging.info(f"cpu_usage_idle values: {cpu_idle_values}")
    assert_that(cpu_idle_values).is_not_empty()


def _test_dashboard(cw_client, cluster_name, region, dashboard_enabled, cw_log_enabled):
    # TODO: This assertion can be removed because the content of cluster dashboard is covered by unit tests.
    #       At least let's not expand this assertion with more conditions.
    dashboard_name = "{0}-{1}".format(cluster_name, region)
    if dashboard_enabled:
        dashboard_response = cw_client.get_dashboard(DashboardName=dashboard_name)
        assert_that(dashboard_response["DashboardName"]).is_equal_to(dashboard_name)
        if cw_log_enabled:
            assert_that(dashboard_response["DashboardBody"]).contains("Head Node Logs")
            if "us-iso" in region:
                assert_that(dashboard_response["DashboardBody"]).does_not_contain("Cluster Health Metrics")
            else:
                assert_that(dashboard_response["DashboardBody"]).contains("Cluster Health Metrics")
        else:
            assert_that(dashboard_response["DashboardBody"]).does_not_contain("Head Node Logs")
            assert_that(dashboard_response["DashboardBody"]).does_not_contain("Cluster Health Metrics")
    else:
        try:
            cw_client.get_dashboard(DashboardName=dashboard_name)
        except ClientError as e:
            assert_that(e.response["Error"]["Code"]).is_equal_to("ResourceNotFound")


def _test_alarms(cw_client, cluster_name, headnode_instance_id, alarms_enabled):
    # TODO: This assertion can be removed because the settings of cluster alarms are covered by unit tests.
    #       At least let's not expand this assertion with more conditions.
    alarm_response = cw_client.describe_alarms(AlarmNamePrefix=cluster_name)
    if alarms_enabled:
        health_alarm_name = f"{cluster_name}-HeadNode-Health"
        cpu_alarm_name = f"{cluster_name}-HeadNode-Cpu"
        mem_alarm_name = f"{cluster_name}-HeadNode-Mem"
        disk_alarm_name = f"{cluster_name}-HeadNode-Disk"

        health_alarms = _get_alarm_records(alarm_response, health_alarm_name)
        cpu_alarms = _get_alarm_records(alarm_response, cpu_alarm_name)
        mem_alarms = _get_alarm_records(alarm_response, mem_alarm_name)
        disk_alarms = _get_alarm_records(alarm_response, disk_alarm_name)
        _verify_alarms(health_alarms, "AWS/EC2", "StatusCheckFailed", 0, headnode_instance_id)
        _verify_alarms(cpu_alarms, "AWS/EC2", "CPUUtilization", 90, headnode_instance_id)
        _verify_alarms(mem_alarms, "CWAgent", "mem_used_percent", 90, headnode_instance_id)
        _verify_alarms(disk_alarms, "CWAgent", "disk_used_percent", 90, headnode_instance_id)
    else:
        assert_that(alarm_response["MetricAlarms"]).is_empty()


def _get_start_end_timestamp(minutes):
    """
    The end time for query will be the current time rounded to minute that is not earlier than the current time (ceil).
    For instance, if the current time is 09:34:20, then the end time for query will be 09:35:00.
    This is because our metrics have a period of 1 minute, and according to public documentation of GetMetricData:
    "For better performance, specify StartTime and EndTime values that align with the value of the metric's Period
    and sync up with the beginning and end of an hour."
    Reference: https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_GetMetricData.html
    """
    now_utc = datetime.datetime.now().astimezone(datetime.timezone.utc)
    end_timestamp_ceil = math.ceil(now_utc.timestamp() / 60) * 60
    end_dt = datetime.datetime.fromtimestamp(end_timestamp_ceil)
    start_dt = end_dt - datetime.timedelta(minutes=minutes)
    start_timestamp = start_dt.timestamp()
    return start_timestamp, end_timestamp_ceil


def _get_metric_data(cw_client, start_timestamp, end_timestamp, instance_id, cluster_name=None):
    """
    Query CloudWatch metrics.

    Args:
        cw_client: CloudWatch client
        start_timestamp: Start time for the query
        end_timestamp: End time for the query
        instance_id: EC2 instance ID for CWAgent metrics
        cluster_name: Cluster name for ParallelCluster metrics (optional)
    """
    queries = [
        {
            "Id": "mem",
            "MetricStat": {
                "Metric": {
                    "Namespace": "CWAgent",
                    "MetricName": "mem_used_percent",
                    "Dimensions": [{"Name": "InstanceId", "Value": instance_id}],
                },
                "Period": 60,
                "Stat": "Maximum",
            },
        },
        {
            "Id": "disk",
            "MetricStat": {
                "Metric": {
                    "Namespace": "CWAgent",
                    "MetricName": "disk_used_percent",
                    "Dimensions": [
                        {"Name": "InstanceId", "Value": instance_id},
                        {"Name": "path", "Value": "/"},
                    ],
                },
                "Period": 60,
                "Stat": "Maximum",
            },
        },
    ]

    if cluster_name:
        queries.append(
            {
                "Id": "clustermgtd_heartbeat",
                "MetricStat": {
                    "Metric": {
                        "Namespace": "ParallelCluster",
                        "MetricName": "ClustermgtdHeartbeat",
                        "Dimensions": [
                            {"Name": "ClusterName", "Value": cluster_name},
                            {"Name": "InstanceId", "Value": instance_id},
                        ],
                    },
                    "Period": 60,
                    "Stat": "Sum",
                },
            }
        )

    return cw_client.get_metric_data(
        MetricDataQueries=queries,
        StartTime=start_timestamp,
        EndTime=end_timestamp,
    )


def _get_metric_data_values(response, query_id):
    return [record["Values"] for record in response["MetricDataResults"] if record["Id"] == query_id][0]


def _get_alarm_records(response, alarm_name):
    return [alarm for alarm in response["MetricAlarms"] if alarm["AlarmName"] == alarm_name]


def _verify_alarms(alarms, namespace, metric_name, threshold, instance_id):
    assert_that(alarms).is_length(1)
    assert_that(alarms[0]["MetricName"]).is_equal_to(metric_name)
    assert_that(alarms[0]["Namespace"]).is_equal_to(namespace)
    assert_that(alarms[0]["Statistic"]).is_equal_to("Maximum")
    assert_that(alarms[0]["Period"]).is_equal_to(60)
    assert_that(alarms[0]["Threshold"]).is_equal_to(threshold)
    assert_that(alarms[0]["ComparisonOperator"]).is_equal_to("GreaterThanThreshold")
    if metric_name == "mem_used_percent":
        assert_that(alarms[0]["Dimensions"]).contains({"Name": "InstanceId", "Value": instance_id})
    elif metric_name == "disk_used_percent":
        assert_that(alarms[0]["Dimensions"]).contains({"Name": "path", "Value": "/"}).contains(
            {"Name": "InstanceId", "Value": instance_id}
        )


def _test_detailed_monitoring(region, compute_instance_ids):
    ec2_response = boto3.client("ec2", region_name=region).describe_instances(InstanceIds=compute_instance_ids)
    monitoring_states = [
        instance.get("Monitoring").get("State")
        for reservation in ec2_response.get("Reservations")
        for instance in reservation.get("Instances")
    ]
    assert_that(monitoring_states).is_not_empty()
    assert_that(set(monitoring_states)).is_length(1)
    assert_that(monitoring_states[0]).is_equal_to("enabled")
