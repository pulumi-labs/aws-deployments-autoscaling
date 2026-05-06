"""Runtime configuration for the Lambda handler, sourced from env vars.

The Pulumi program sets these env vars at deploy time. Defaults match the
spec but the program is the source of truth.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from autoscaler.decide import DecideConfig


@dataclass(frozen=True)
class RuntimeConfig:
    pulumi_org: str
    agent_pool_name: str
    asg_name: str
    poll_interval_seconds: int
    decide: DecideConfig
    stack: str
    aws_role_arn: str
    pulumi_audience: str


def from_env() -> RuntimeConfig:
    decide_cfg = DecideConfig(
        cooldown_seconds=int(os.environ["COOLDOWN_SECONDS"]),
        warm_floor=int(os.environ["WARM_FLOOR"]),
        asg_min_size=int(os.environ["ASG_MIN_SIZE"]),
        asg_max_size=int(os.environ["ASG_MAX_SIZE"]),
    )
    return RuntimeConfig(
        pulumi_org=os.environ["PULUMI_ORG"],
        agent_pool_name=os.environ["AGENT_POOL_NAME"],
        asg_name=os.environ["ASG_NAME"],
        poll_interval_seconds=int(os.environ["POLL_INTERVAL_SECONDS"]),
        decide=decide_cfg,
        stack=os.environ["PULUMI_STACK"],
        aws_role_arn=os.environ["AWS_ROLE_ARN"],
        pulumi_audience=os.environ.get("PULUMI_AUDIENCE", "pulumi-cloud"),
    )
