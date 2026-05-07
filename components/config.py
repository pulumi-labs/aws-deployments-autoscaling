"""Strongly typed Pulumi config for aws-deployments-autoscaling."""

from dataclasses import dataclass
from typing import Literal

import pulumi


RunnerAuthMode = Literal["pat", "oidc"]


@dataclass(frozen=True)
class StackConfig:
    pulumi_org: str
    agent_pool_name: str
    poll_interval_seconds: int
    cooldown_seconds: int
    warm_floor: int
    asg_min_size: int
    asg_max_size: int
    instance_type: str
    vpc_id: str | None
    subnet_ids: list[str] | None
    runner_auth_mode: RunnerAuthMode
    runner_agent_version: str
    runner_root_volume_size_gb: int
    log_retention_days: int
    aws_region: str
    enable_dashboard: bool


def load() -> StackConfig:
    cfg = pulumi.Config()
    aws_cfg = pulumi.Config("aws")

    auth_mode = cfg.get("runnerAuthMode") or "oidc"
    if auth_mode not in ("pat", "oidc"):
        raise ValueError(f"runnerAuthMode must be 'pat' or 'oidc', got {auth_mode!r}")

    return StackConfig(
        pulumi_org=cfg.get("pulumiOrg") or "demo",
        agent_pool_name=cfg.get("agentPoolName") or "cmwr-pool",
        poll_interval_seconds=cfg.get_int("pollIntervalSeconds") or 60,
        cooldown_seconds=cfg.get_int("cooldownSeconds") or 600,
        warm_floor=cfg.get_int("warmFloor") or 0,
        asg_min_size=cfg.get_int("asgMinSize") or 0,
        asg_max_size=cfg.get_int("asgMaxSize") or 5,
        instance_type=cfg.get("instanceType") or "t3.medium",
        vpc_id=cfg.get("vpcId"),
        subnet_ids=cfg.get_object("subnetIds"),
        runner_auth_mode=auth_mode,  # type: ignore[arg-type]
        runner_agent_version=cfg.get("runnerAgentVersion") or "latest",
        runner_root_volume_size_gb=cfg.get_int("runnerRootVolumeSizeGb") or 50,
        log_retention_days=cfg.get_int("logRetentionDays") or 14,
        aws_region=aws_cfg.require("region"),
        enable_dashboard=cfg.get_bool("enableDashboard") or False,
    )
