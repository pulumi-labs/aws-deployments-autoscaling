"""Package and deploy the autoscaler Lambda + first-start invocation.

Lambda runtime needs vendored dependencies (requests,
aws-durable-execution-sdk-python). They are installed into ./build/lambda
synchronously at program start, before Pulumi computes the archive hash.

Watchdog / ensure_running entrypoint deferred to a follow-up; v1 ships
with a single first-start invocation only.
"""

from __future__ import annotations

import shutil
import subprocess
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
_LAMBDA_DEPS = ["boto3", "requests", "aws-durable-execution-sdk-python"]


def _build_package() -> None:
    """Install Lambda deps + copy source into ./build/lambda. Synchronous."""
    if _BUILD_DIR.exists():
        shutil.rmtree(_BUILD_DIR)
    _BUILD_DIR.mkdir(parents=True)
    subprocess.run(
        ["uv", "pip", "install", "--target", str(_BUILD_DIR), *_LAMBDA_DEPS],
        check=True,
        cwd=str(_PROJECT_ROOT),
    )
    src = _PROJECT_ROOT / "autoscaler"
    dst = _BUILD_DIR / "autoscaler"
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("tests", "__pycache__"))


def build(
    *,
    cfg: StackConfig,
    role: aws.iam.Role,
    asg_name: pulumi.Output[str],
) -> Autoscaler:
    _build_package()

    log_group = aws.cloudwatch.LogGroup(
        "autoscaler-logs",
        name=pulumi.Output.concat("/aws/lambda/", pulumi.get_stack(), "-autoscaler"),
        retention_in_days=cfg.log_retention_days,
    )

    code = pulumi.AssetArchive({".": pulumi.FileArchive(str(_BUILD_DIR))})

    fn = aws.lambda_.Function(
        "autoscaler",
        runtime="python3.13",
        handler="autoscaler.handler.lambda_handler",
        role=role.arn,
        code=code,
        timeout=900,
        memory_size=512,
        durable_config=aws.lambda_.FunctionDurableConfigArgs(
            execution_timeout=31536000,  # 365 days; max is 366
            retention_period=cfg.log_retention_days,
        ),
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
        opts=pulumi.ResourceOptions(depends_on=[log_group]),
    )

    command.local.Command(
        "autoscaler-first-start",
        create=fn.name.apply(lambda n: (
            f"aws lambda invoke --function-name {n} --qualifier '$LATEST' "
            f"--invocation-type Event --payload '{{}}' /tmp/autoscaler-first-start.out"
        )),
        triggers=[fn.last_modified],
        opts=pulumi.ResourceOptions(depends_on=[fn]),
    )

    return Autoscaler(function_name=fn.name, log_group_name=log_group.name)
