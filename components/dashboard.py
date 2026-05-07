"""Optional CloudWatch dashboard combining PulumiAutoscaler + ASG metrics."""

from __future__ import annotations

import json

import pulumi
import pulumi_aws as aws


_NAMESPACE = "PulumiAutoscaler"


def _autoscaler_metric(name: str, stack: str, org: str, pool: str) -> list:
    return [_NAMESPACE, name,
            "Stack", stack,
            "PulumiOrg", org,
            "AgentPool", pool]


def _build_body(*, region: str, stack: str, org: str, pool: str, asg_name: str) -> str:
    queue_metrics = [
        _autoscaler_metric("QueueNotStarted", stack, org, pool),
        _autoscaler_metric("QueueAccepted", stack, org, pool),
        _autoscaler_metric("QueueRunning", stack, org, pool),
        _autoscaler_metric("QueueTotal", stack, org, pool),
    ]
    capacity_metrics = [
        _autoscaler_metric("DesiredCount", stack, org, pool),
        _autoscaler_metric("ActualCount", stack, org, pool),
    ]
    asg_metrics = [
        ["AWS/AutoScaling", "GroupDesiredCapacity", "AutoScalingGroupName", asg_name],
        ["AWS/AutoScaling", "GroupInServiceInstances", "AutoScalingGroupName", asg_name],
        ["AWS/AutoScaling", "GroupPendingInstances", "AutoScalingGroupName", asg_name],
        ["AWS/AutoScaling", "GroupTerminatingInstances", "AutoScalingGroupName", asg_name],
    ]
    idle_metrics = [_autoscaler_metric("IdleSeconds", stack, org, pool)]

    body = {
        "widgets": [
            {
                "type": "metric", "x": 0, "y": 0, "width": 12, "height": 6,
                "properties": {
                    "title": "Pulumi deployment queue depth",
                    "metrics": queue_metrics,
                    "view": "timeSeries", "stacked": False,
                    "region": region, "stat": "Maximum", "period": 60,
                },
            },
            {
                "type": "metric", "x": 12, "y": 0, "width": 12, "height": 6,
                "properties": {
                    "title": "Autoscaler capacity decisions",
                    "metrics": capacity_metrics,
                    "view": "timeSeries", "stacked": False,
                    "region": region, "stat": "Maximum", "period": 60,
                },
            },
            {
                "type": "metric", "x": 0, "y": 6, "width": 12, "height": 6,
                "properties": {
                    "title": "ASG instance lifecycle",
                    "metrics": asg_metrics,
                    "view": "timeSeries", "stacked": False,
                    "region": region, "stat": "Average", "period": 60,
                },
            },
            {
                "type": "metric", "x": 12, "y": 6, "width": 12, "height": 6,
                "properties": {
                    "title": "Idle cooldown timer",
                    "metrics": idle_metrics,
                    "view": "timeSeries", "stacked": False,
                    "region": region, "stat": "Maximum", "period": 60,
                    "yAxis": {"left": {"label": "seconds idle"}},
                },
            },
        ],
    }
    return json.dumps(body)


def build(
    *,
    stack: str,
    org: str,
    pool: str,
    region: str,
    asg_name: pulumi.Output[str],
) -> aws.cloudwatch.Dashboard:
    body = asg_name.apply(lambda n: _build_body(
        region=region, stack=stack, org=org, pool=pool, asg_name=n,
    ))
    return aws.cloudwatch.Dashboard(
        "autoscaler-dashboard",
        dashboard_name=pulumi.Output.concat(stack, "-pulumi-autoscaler"),
        dashboard_body=body,
    )
