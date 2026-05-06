"""Thin boto3 wrapper for the ASG operations the autoscaler performs."""

import boto3


_client = boto3.client("autoscaling")


def get_desired(asg_name: str) -> int:
    resp = _client.describe_auto_scaling_groups(AutoScalingGroupNames=[asg_name])
    groups = resp["AutoScalingGroups"]
    if not groups:
        raise RuntimeError(f"ASG not found: {asg_name}")
    return int(groups[0]["DesiredCapacity"])


def set_desired(asg_name: str, desired: int) -> None:
    _client.set_desired_capacity(
        AutoScalingGroupName=asg_name,
        DesiredCapacity=desired,
        HonorCooldown=False,
    )
