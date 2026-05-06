"""Durable Lambda handler for the Pulumi deployments autoscaler.

Single durable execution that polls Pulumi Cloud, decides, applies, emits
metrics, then waits. Token mint and OIDC exchange are NOT durable steps:
the cache lives in process memory only because durable steps checkpoint
return values, and a token cached in a checkpoint would be replayed long
after expiry.

1-year-boundary handling: deferred. v1 ships without continue-as-new.
The watchdog re-invocation pattern is documented in the spec but not
implemented in this iteration.
"""

from __future__ import annotations

import logging
import time

import boto3

from aws_durable_execution_sdk_python import (
    DurableContext,
    StepContext,
    durable_execution,
    durable_step,
)
from aws_durable_execution_sdk_python.config import Duration

from autoscaler import asg, metrics, pulumi_api
from autoscaler.config import from_env
from autoscaler.decide import DecideConfig, DecideState, QueueMetrics, decide
from autoscaler.oidc import get_pulumi_token


logger = logging.getLogger()
logger.setLevel(logging.INFO)


def _mint_pulumi_token(org: str) -> tuple[str, float]:
    """Mint a Pulumi access token via STS web identity + Pulumi exchange."""
    sts = boto3.client("sts")
    audience = pulumi_api.org_audience(org)
    resp = sts.get_web_identity_token(  # type: ignore[attr-defined]
        Audience=[audience],
        SigningAlgorithm="RS256",
    )
    aws_jwt = resp["WebIdentityToken"]
    return pulumi_api.exchange_oidc(aws_jwt, org)


@durable_step
def now_step(step_ctx: StepContext) -> float:
    return time.time()


@durable_step
def poll_step(step_ctx: StepContext, org: str) -> dict:
    token = get_pulumi_token(lambda: _mint_pulumi_token(org))
    meta = pulumi_api.get_metadata(org, token)
    return {
        "not_started": meta.not_started,
        "accepted": meta.accepted,
        "running": meta.running,
        "failed": meta.failed,
        "succeeded": meta.succeeded,
        "skipped": meta.skipped,
        "total": meta.total,
    }


@durable_step
def describe_asg_step(step_ctx: StepContext, asg_name: str) -> int:
    return asg.get_desired(asg_name)


@durable_step
def decide_step(
    step_ctx: StepContext,
    idle_since: float | None,
    meta: dict,
    current: int,
    cfg: dict,
    now: float,
) -> dict:
    state = DecideState(idle_since=idle_since)
    metrics_obj = QueueMetrics(
        not_started=meta["not_started"],
        accepted=meta["accepted"],
        running=meta["running"],
    )
    cfg_obj = DecideConfig(
        cooldown_seconds=cfg["cooldown_seconds"],
        warm_floor=cfg["warm_floor"],
        asg_min_size=cfg["asg_min_size"],
        asg_max_size=cfg["asg_max_size"],
    )
    next_desired, new_state = decide(state, metrics_obj, current, cfg_obj, now)
    return {"next_desired": next_desired, "idle_since": new_state.idle_since}


@durable_step
def apply_step(step_ctx: StepContext, asg_name: str, desired: int) -> None:
    asg.set_desired(asg_name, desired)


@durable_step
def emit_step(
    step_ctx: StepContext,
    stack: str,
    org: str,
    pool: str,
    meta: dict,
    desired: int,
    actual: int,
    idle_since: float | None,
    now: float,
) -> None:
    idle_seconds = (now - idle_since) if idle_since else 0.0
    metadata = pulumi_api.DeploymentsMetadata(
        not_started=meta["not_started"],
        accepted=meta["accepted"],
        running=meta["running"],
        failed=meta["failed"],
        succeeded=meta["succeeded"],
        skipped=meta["skipped"],
        total=meta["total"],
    )
    metrics.emit(
        stack=stack,
        org=org,
        pool=pool,
        metadata=metadata,
        desired=desired,
        actual=actual,
        idle_seconds=idle_seconds,
    )


@durable_execution
def lambda_handler(event: dict, context: DurableContext) -> dict:
    cfg = from_env()
    cfg_dict = {
        "cooldown_seconds": cfg.decide.cooldown_seconds,
        "warm_floor": cfg.decide.warm_floor,
        "asg_min_size": cfg.decide.asg_min_size,
        "asg_max_size": cfg.decide.asg_max_size,
    }
    idle_since: float | None = None

    while True:
        now = context.step(now_step())
        meta = context.step(poll_step(cfg.pulumi_org))
        current = context.step(describe_asg_step(cfg.asg_name))
        decision = context.step(decide_step(idle_since, meta, current, cfg_dict, now))
        if decision["next_desired"] != current:
            context.step(apply_step(cfg.asg_name, decision["next_desired"]))
        idle_since = decision["idle_since"]
        context.step(emit_step(
            cfg.stack,
            cfg.pulumi_org,
            cfg.agent_pool_name,
            meta,
            decision["next_desired"],
            current,
            idle_since,
            now,
        ))
        context.wait(duration=Duration.from_seconds(cfg.poll_interval_seconds))
