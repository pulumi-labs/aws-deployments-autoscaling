"""Package and deploy the autoscaler Lambda + first-start invocation.

The Lambda runtime needs vendored dependencies (requests,
aws-durable-execution-sdk-python). We use pulumi-command to install them
into ./build/lambda before zipping. The autoscaler source is overlaid on
top so its imports resolve from the same archive.

Watchdog / ensure_running entrypoint deferred to a follow-up; v1 ships
with a single first-start invocation only.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

import pulumi
import pulumi_aws as aws
import pulumi_command as command

from components.config import StackConfig


@dataclass(frozen=True)
class Autoscaler:
    function_name: pulumi.Output[str]
    log_group_name: pulumi.Output[str]


_PROJECT_ROOT = Path(__file__).parent.parent
_BUILD_DIR = _PROJECT_ROOT / "build" / "lambda"


def _source_hash() -> str:
    h = hashlib.sha256()
    src_dir = _PROJECT_ROOT / "autoscaler"
    for path in sorted(src_dir.rglob("*.py")):
        if "tests" in path.parts:
            continue
        h.update(path.relative_to(_PROJECT_ROOT).as_posix().encode())
        h.update(path.read_bytes())
    return h.hexdigest()


def build(
    *,
    cfg: StackConfig,
    role: aws.iam.Role,
    asg_name: pulumi.Output[str],
) -> Autoscaler:
    log_group = aws.cloudwatch.LogGroup(
        "autoscaler-logs",
        name=pulumi.Output.concat("/aws/lambda/", pulumi.get_stack(), "-autoscaler"),
        retention_in_days=cfg.log_retention_days,
    )

    builder = command.local.Command(
        "autoscaler-build",
        create=(
            f"rm -rf {_BUILD_DIR} && mkdir -p {_BUILD_DIR} && "
            f"uv pip install --target {_BUILD_DIR} "
            f"boto3 requests aws-durable-execution-sdk-python && "
            f"cp -r {_PROJECT_ROOT / 'autoscaler'} {_BUILD_DIR}/ && "
            f"rm -rf {_BUILD_DIR}/autoscaler/tests"
        ),
        triggers=[_source_hash()],
    )

    code = pulumi.AssetArchive({".": pulumi.FileArchive(str(_BUILD_DIR))})

    fn = aws.lambda_.Function(
        "autoscaler",
        runtime="python3.12",
        handler="autoscaler.handler.lambda_handler",
        role=role.arn,
        code=code,
        timeout=900,  # 15 min per-invocation cap; durable wait suspends without compute
        memory_size=512,
        environment=aws.lambda_.FunctionEnvironmentArgs(variables={
            "PULUMI_ORG": cfg.pulumi_org,
            "AGENT_POOL_NAME": cfg.agent_pool_name,
            "ASG_NAME": asg_name,
            "POLL_INTERVAL_SECONDS": str(cfg.poll_interval_seconds),
            "COOLDOWN_SECONDS": str(cfg.cooldown_seconds),
            "WARM_FLOOR": str(cfg.warm_floor),
            "ASG_MIN_SIZE": str(cfg.asg_min_size),
            "ASG_MAX_SIZE": str(cfg.asg_max_size),
            "PULUMI_STACK": pulumi.get_stack(),
        }),
        opts=pulumi.ResourceOptions(depends_on=[log_group, builder]),
    )

    aws.lambda_.Invocation(
        "autoscaler-first-start",
        function_name=fn.name,
        input='{}',
        opts=pulumi.ResourceOptions(depends_on=[fn]),
    )

    return Autoscaler(function_name=fn.name, log_group_name=log_group.name)
