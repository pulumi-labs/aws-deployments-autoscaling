"""CloudWatch metric emission for the autoscaler."""

from __future__ import annotations

import boto3

from autoscaler.pulumi_api import DeploymentsMetadata


_NAMESPACE = "PulumiAutoscaler"
_client = boto3.client("cloudwatch")


def emit(
    *,
    stack: str,
    org: str,
    pool: str,
    metadata: DeploymentsMetadata,
    desired: int,
    actual: int,
    idle_seconds: float,
) -> None:
    dims = [
        {"Name": "Stack", "Value": stack},
        {"Name": "PulumiOrg", "Value": org},
        {"Name": "AgentPool", "Value": pool},
    ]
    _client.put_metric_data(
        Namespace=_NAMESPACE,
        MetricData=[
            {"MetricName": "QueueNotStarted", "Value": metadata.not_started, "Dimensions": dims},
            {"MetricName": "QueueAccepted", "Value": metadata.accepted, "Dimensions": dims},
            {"MetricName": "QueueRunning", "Value": metadata.running, "Dimensions": dims},
            {"MetricName": "QueueTotal", "Value": metadata.total, "Dimensions": dims},
            {"MetricName": "DesiredCount", "Value": desired, "Dimensions": dims},
            {"MetricName": "ActualCount", "Value": actual, "Dimensions": dims},
            {"MetricName": "IdleSeconds", "Value": idle_seconds, "Dimensions": dims},
        ],
    )
