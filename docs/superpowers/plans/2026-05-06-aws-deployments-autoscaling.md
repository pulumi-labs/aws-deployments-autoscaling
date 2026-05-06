# aws-deployments-autoscaling Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Provision an AWS Auto Scaling Group of Pulumi Customer-Managed Workflow Runners (CMWR) and a durable Lambda autoscaler that adjusts ASG `desired_capacity` based on Pulumi Cloud deployment queue depth. All auth via AWS STS OIDC outbound to Pulumi Cloud — no long-lived secrets at runtime (with a PAT-in-SSM fallback path).

**Architecture:** A Pulumi (Python) program provisions IAM roles, configures the Pulumi org to trust AWS STS as an OIDC issuer, creates a Pulumi agent pool, deploys a launch template + ASG, and a durable Lambda. The Lambda polls `GET /api/orgs/{org}/deployments/metadata` every `pollIntervalSeconds` (default 10s) and applies a coarse scale-up/scale-down algorithm. `wait()` between polls suspends without compute charges. EC2 runners refresh their OIDC-derived Pulumi token every 25 minutes via a systemd timer.

**Tech stack:** Python 3.12, Pulumi 3.x with `pulumi-aws` and `pulumi-pulumiservice`, AWS Lambda Durable Execution SDK (Python), `boto3`, Amazon Linux 2023, systemd, `uv`.

---

## Reference: Spec

Full design at `docs/superpowers/specs/2026-05-06-aws-deployments-autoscaling-design.md`. Read it before starting. Configuration keys and the scale algorithm are reproduced here only when needed for a specific task.

## File structure

Create:

- `components/__init__.py`
- `components/config.py` — typed Pulumi config loader
- `components/network.py` — VPC / subnet resolver (existing or default)
- `components/iam.py` — autoscaler + runner roles, OIDC trust, instance profile
- `components/pulumi_cloud.py` — `pulumi-pulumiservice` resources (org OIDC issuer, agent pool, optional PAT)
- `components/runner_asg.py` — launch template + ASG
- `components/autoscaler.py` — Lambda packaging + first-start invocation + watchdog schedule
- `autoscaler/__init__.py`
- `autoscaler/handler.py` — durable handler + `ensure_running` entrypoint
- `autoscaler/decide.py` — pure scale algorithm
- `autoscaler/pulumi_api.py` — Pulumi REST client (`get_metadata`, OIDC exchange)
- `autoscaler/oidc.py` — STS → Pulumi token mint + in-process cache
- `autoscaler/asg.py` — boto3 ASG wrapper
- `autoscaler/metrics.py` — CloudWatch `PutMetricData` helper
- `autoscaler/config.py` — runtime config from Lambda env vars
- `autoscaler/tests/__init__.py`
- `autoscaler/tests/test_decide.py` — table tests for `decide`
- `autoscaler/tests/test_oidc.py` — token cache behaviour
- `runner/cloud-init.yaml.tpl` — user-data template
- `runner/systemd/pulumi-token-refresh.service`
- `runner/systemd/pulumi-token-refresh.timer`
- `runner/systemd/pulumi-agent.service`
- `runner/scripts/refresh-token.py`
- `runner/scripts/bootstrap-token.py`

Modify:

- `__main__.py` — replace placeholder S3 bucket; orchestrate components
- `pyproject.toml` — add runtime + dev deps
- `README.md` — replace template README

---

## Task 1: Project dependencies

**Files:**
- Modify: `pyproject.toml`

- [ ] **Step 1: Replace dependency block in `pyproject.toml`**

```toml
[project]
name = "aws-deployments-autoscaling"
version = "0.1.0"
requires-python = ">=3.12"
dependencies = [
    "pulumi>=3.0.0,<4.0.0",
    "pulumi-aws>=7.0.0,<8.0.0",
    "pulumi-pulumiservice>=0.30.0,<1.0.0",
    "pulumi-command>=1.0.0,<2.0.0",
    "boto3>=1.34.0",
    "requests>=2.32.0",
]

[dependency-groups]
dev = [
    "pytest>=8.0.0",
    "pytest-mock>=3.12.0",
    "mypy>=1.10.0",
    "types-requests",
    "boto3-stubs[autoscaling,cloudwatch,lambda,sts,ssm]",
]
```

- [ ] **Step 2: Sync deps**

Run: `uv sync`

Expected: lockfile updated, no errors. If `pulumi-pulumiservice` version range fails to resolve, run `uv add pulumi-pulumiservice` to discover the latest published range and substitute it in `pyproject.toml`.

- [ ] **Step 3: Verify pytest works**

Run: `uv run pytest --version`

Expected: prints a pytest version string.

- [ ] **Step 4: Commit**

```bash
git init -q   # only if not already a git repo
git add pyproject.toml uv.lock
git commit -m "chore: add runtime and dev dependencies"
```

---

## Task 2: Typed Pulumi config loader

**Files:**
- Create: `components/__init__.py`
- Create: `components/config.py`

- [ ] **Step 1: Create empty package marker**

Write `components/__init__.py`:

```python
"""Pulumi components for aws-deployments-autoscaling."""
```

- [ ] **Step 2: Implement config loader**

Write `components/config.py`:

```python
"""Strongly typed Pulumi config for aws-deployments-autoscaling."""

from dataclasses import dataclass
from typing import Literal

import pulumi


RunnerAuthMode = Literal["oidc", "pat"]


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
    log_retention_days: int
    aws_region: str


def load() -> StackConfig:
    cfg = pulumi.Config()
    aws_cfg = pulumi.Config("aws")

    auth_mode = cfg.get("runnerAuthMode") or "oidc"
    if auth_mode not in ("oidc", "pat"):
        raise ValueError(f"runnerAuthMode must be 'oidc' or 'pat', got {auth_mode!r}")

    return StackConfig(
        pulumi_org=cfg.get("pulumiOrg") or "demo",
        agent_pool_name=cfg.get("agentPoolName") or "cmwr-pool",
        poll_interval_seconds=cfg.get_int("pollIntervalSeconds") or 10,
        cooldown_seconds=cfg.get_int("cooldownSeconds") or 600,
        warm_floor=cfg.get_int("warmFloor") or 0,
        asg_min_size=cfg.get_int("asgMinSize") or 0,
        asg_max_size=cfg.get_int("asgMaxSize") or 5,
        instance_type=cfg.get("instanceType") or "t3.medium",
        vpc_id=cfg.get("vpcId"),
        subnet_ids=cfg.get_object("subnetIds"),
        runner_auth_mode=auth_mode,  # type: ignore[arg-type]
        runner_agent_version=cfg.get("runnerAgentVersion") or "latest",
        log_retention_days=cfg.get_int("logRetentionDays") or 14,
        aws_region=aws_cfg.require("region"),
    )
```

- [ ] **Step 3: Commit**

```bash
git add components/
git commit -m "feat(components): typed Pulumi config loader"
```

---

## Task 3: Network resolver — existing VPC or default fallback

**Files:**
- Create: `components/network.py`

- [ ] **Step 1: Implement resolver**

Write `components/network.py`:

```python
"""Resolve VPC and subnets from config, falling back to the default VPC."""

from dataclasses import dataclass

import pulumi
import pulumi_aws as aws


@dataclass(frozen=True)
class Network:
    vpc_id: pulumi.Output[str]
    subnet_ids: pulumi.Output[list[str]]


def resolve(vpc_id: str | None, subnet_ids: list[str] | None) -> Network:
    if vpc_id and subnet_ids:
        return Network(
            vpc_id=pulumi.Output.from_input(vpc_id),
            subnet_ids=pulumi.Output.from_input(subnet_ids),
        )

    if vpc_id and not subnet_ids:
        subnets = aws.ec2.get_subnets_output(
            filters=[aws.ec2.GetSubnetsFilterArgs(name="vpc-id", values=[vpc_id])],
        )
        return Network(
            vpc_id=pulumi.Output.from_input(vpc_id),
            subnet_ids=subnets.ids,
        )

    default_vpc = aws.ec2.get_vpc_output(default=True)
    default_subnets = aws.ec2.get_subnets_output(
        filters=[
            aws.ec2.GetSubnetsFilterArgs(name="vpc-id", values=[default_vpc.id]),
        ],
    )
    return Network(vpc_id=default_vpc.id, subnet_ids=default_subnets.ids)
```

- [ ] **Step 2: Commit**

```bash
git add components/network.py
git commit -m "feat(components): network resolver with default VPC fallback"
```

---

## Task 4: Pure `decide` algorithm — TDD

**Files:**
- Create: `autoscaler/__init__.py`
- Create: `autoscaler/decide.py`
- Create: `autoscaler/tests/__init__.py`
- Create: `autoscaler/tests/test_decide.py`

- [ ] **Step 1: Create package markers**

`autoscaler/__init__.py`:

```python
"""Autoscaler Lambda code."""
```

`autoscaler/tests/__init__.py`:

```python
```

- [ ] **Step 2: Write the failing tests**

Write `autoscaler/tests/test_decide.py`:

```python
"""Table tests for the pure scale algorithm."""

from dataclasses import dataclass

import pytest

from autoscaler.decide import DecideConfig, DecideState, QueueMetrics, decide


CFG = DecideConfig(
    cooldown_seconds=600,
    warm_floor=0,
    asg_min_size=0,
    asg_max_size=5,
)


def metrics(not_started=0, accepted=0, running=0) -> QueueMetrics:
    return QueueMetrics(not_started=not_started, accepted=accepted, running=running)


def test_scale_up_increments_by_one():
    state = DecideState(idle_since=None)
    next_desired, new_state = decide(state, metrics(not_started=3), current=2, cfg=CFG, now=1000.0)
    assert next_desired == 3
    assert new_state.idle_since is None


def test_scale_up_caps_at_max_size():
    state = DecideState(idle_since=None)
    next_desired, _ = decide(state, metrics(not_started=10), current=5, cfg=CFG, now=1000.0)
    assert next_desired == 5


def test_running_holds_capacity():
    state = DecideState(idle_since=999.0)
    next_desired, new_state = decide(state, metrics(running=2), current=3, cfg=CFG, now=1000.0)
    assert next_desired == 3
    assert new_state.idle_since is None


def test_idle_starts_timer():
    state = DecideState(idle_since=None)
    next_desired, new_state = decide(state, metrics(), current=2, cfg=CFG, now=1000.0)
    assert next_desired == 2
    assert new_state.idle_since == 1000.0


def test_idle_below_cooldown_holds():
    state = DecideState(idle_since=900.0)
    next_desired, new_state = decide(state, metrics(), current=2, cfg=CFG, now=1000.0)
    assert next_desired == 2
    assert new_state.idle_since == 900.0


def test_idle_at_cooldown_scales_to_warm_floor():
    state = DecideState(idle_since=400.0)
    next_desired, new_state = decide(state, metrics(), current=2, cfg=CFG, now=1000.0)
    assert next_desired == 0
    assert new_state.idle_since == 400.0


def test_warm_floor_nonzero_kept_after_cooldown():
    cfg = DecideConfig(cooldown_seconds=600, warm_floor=1, asg_min_size=0, asg_max_size=5)
    state = DecideState(idle_since=400.0)
    next_desired, _ = decide(state, metrics(), current=3, cfg=cfg, now=1000.0)
    assert next_desired == 1


def test_accepted_treated_as_pending():
    state = DecideState(idle_since=None)
    next_desired, new_state = decide(state, metrics(accepted=1), current=0, cfg=CFG, now=1000.0)
    assert next_desired == 1
    assert new_state.idle_since is None


def test_pending_resets_idle_timer():
    state = DecideState(idle_since=999.0)
    next_desired, new_state = decide(state, metrics(not_started=1), current=1, cfg=CFG, now=1000.0)
    assert next_desired == 2
    assert new_state.idle_since is None


def test_min_size_floor_respected():
    cfg = DecideConfig(cooldown_seconds=600, warm_floor=0, asg_min_size=1, asg_max_size=5)
    state = DecideState(idle_since=400.0)
    next_desired, _ = decide(state, metrics(), current=2, cfg=cfg, now=1000.0)
    assert next_desired == 1  # warm_floor=0 but asg_min_size=1 wins
```

- [ ] **Step 3: Run tests to verify they fail**

Run: `uv run pytest autoscaler/tests/test_decide.py -v`

Expected: FAIL with `ModuleNotFoundError: No module named 'autoscaler.decide'` (or `ImportError`).

- [ ] **Step 4: Implement `decide`**

Write `autoscaler/decide.py`:

```python
"""Pure scale algorithm. Replay-safe — no I/O, no clocks of its own."""

from dataclasses import dataclass
from typing import NamedTuple


@dataclass(frozen=True)
class QueueMetrics:
    not_started: int
    accepted: int
    running: int


@dataclass(frozen=True)
class DecideConfig:
    cooldown_seconds: int
    warm_floor: int
    asg_min_size: int
    asg_max_size: int


@dataclass(frozen=True)
class DecideState:
    idle_since: float | None


class DecideResult(NamedTuple):
    next_desired: int
    state: DecideState


def decide(
    state: DecideState,
    metrics: QueueMetrics,
    current: int,
    cfg: DecideConfig,
    now: float,
) -> DecideResult:
    pending = metrics.not_started + metrics.accepted

    if pending > 0:
        next_desired = min(current + 1, cfg.asg_max_size)
        new_state = DecideState(idle_since=None)
    elif metrics.running > 0:
        next_desired = current
        new_state = DecideState(idle_since=None)
    else:
        if state.idle_since is None:
            next_desired = current
            new_state = DecideState(idle_since=now)
        elif now - state.idle_since >= cfg.cooldown_seconds:
            next_desired = cfg.warm_floor
            new_state = state
        else:
            next_desired = current
            new_state = state

    next_desired = max(cfg.asg_min_size, min(next_desired, cfg.asg_max_size))
    return DecideResult(next_desired=next_desired, state=new_state)
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `uv run pytest autoscaler/tests/test_decide.py -v`

Expected: 10 passed.

- [ ] **Step 6: Commit**

```bash
git add autoscaler/__init__.py autoscaler/decide.py autoscaler/tests/
git commit -m "feat(autoscaler): pure decide algorithm with table tests"
```

---

## Task 5: OIDC token cache (`autoscaler/oidc.py`) — TDD

**Files:**
- Create: `autoscaler/oidc.py`
- Create: `autoscaler/tests/test_oidc.py`

The cache must NOT be a durable step. We test that a fresh token is minted only when the cached one is within 60s of expiry, otherwise the cache is reused.

- [ ] **Step 1: Write the failing tests**

Write `autoscaler/tests/test_oidc.py`:

```python
"""Test the in-process OIDC → Pulumi token cache."""

import pytest

from autoscaler import oidc


class FakeClock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeMinter:
    def __init__(self) -> None:
        self.calls = 0
        self.next_token = "tok-1"
        self.next_expiry = 1000.0

    def __call__(self) -> tuple[str, float]:
        self.calls += 1
        return self.next_token, self.next_expiry


def test_first_call_mints_token():
    cache = oidc.TokenCache(clock=FakeClock(0.0))
    minter = FakeMinter()
    minter.next_expiry = 3600.0

    token = cache.get(minter)

    assert token == "tok-1"
    assert minter.calls == 1


def test_second_call_within_validity_returns_cached():
    clock = FakeClock(0.0)
    cache = oidc.TokenCache(clock=clock)
    minter = FakeMinter()
    minter.next_expiry = 3600.0

    cache.get(minter)
    clock.now = 100.0
    token = cache.get(minter)

    assert token == "tok-1"
    assert minter.calls == 1


def test_call_within_60s_of_expiry_remints():
    clock = FakeClock(0.0)
    cache = oidc.TokenCache(clock=clock)
    minter = FakeMinter()
    minter.next_expiry = 1000.0

    cache.get(minter)
    minter.next_token = "tok-2"
    minter.next_expiry = 4600.0
    clock.now = 941.0  # 59s before expiry

    token = cache.get(minter)

    assert token == "tok-2"
    assert minter.calls == 2


def test_call_just_outside_window_returns_cached():
    clock = FakeClock(0.0)
    cache = oidc.TokenCache(clock=clock)
    minter = FakeMinter()
    minter.next_expiry = 1000.0

    cache.get(minter)
    clock.now = 939.0  # 61s before expiry

    token = cache.get(minter)

    assert token == "tok-1"
    assert minter.calls == 1
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `uv run pytest autoscaler/tests/test_oidc.py -v`

Expected: FAIL with `ImportError` for `autoscaler.oidc.TokenCache`.

- [ ] **Step 3: Implement the cache**

Write `autoscaler/oidc.py`:

```python
"""STS → Pulumi token mint with in-process cache.

Token mint is intentionally NOT a durable step: durable steps checkpoint
return values, and a token cached in a checkpoint would be replayed long
after expiry. The cache lives in process memory only.
"""

from __future__ import annotations

import time
from typing import Callable, Protocol


SAFETY_MARGIN_SECONDS = 60


class _Minter(Protocol):
    def __call__(self) -> tuple[str, float]: ...


class TokenCache:
    """Caches a (token, expires_at_epoch) pair until within 60s of expiry."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._token: str | None = None
        self._expires_at: float = 0.0

    def get(self, mint: _Minter) -> str:
        if self._token and self._clock() < self._expires_at - SAFETY_MARGIN_SECONDS:
            return self._token
        self._token, self._expires_at = mint()
        return self._token


# Module-level cache used by the Lambda handler.
_default_cache = TokenCache()


def get_pulumi_token(mint: _Minter) -> str:
    """Return a valid Pulumi access token, minting only when needed."""
    return _default_cache.get(mint)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `uv run pytest autoscaler/tests/test_oidc.py -v`

Expected: 4 passed.

- [ ] **Step 5: Commit**

```bash
git add autoscaler/oidc.py autoscaler/tests/test_oidc.py
git commit -m "feat(autoscaler): OIDC token cache with TTL safety margin"
```

---

## Task 6: Pulumi REST client (`autoscaler/pulumi_api.py`)

**Files:**
- Create: `autoscaler/pulumi_api.py`

This is a thin wrapper over `requests`. We do not unit test the network layer — integration is verified manually with a real Pulumi org. The `get_metadata` shape mirrors the documented response.

- [ ] **Step 1: Implement the client**

Write `autoscaler/pulumi_api.py`:

```python
"""Pulumi Cloud REST client used by the autoscaler Lambda.

Endpoints used:
- POST /api/oidc/token — exchange AWS STS OIDC JWT for a Pulumi access token
- GET  /api/orgs/{org}/deployments/metadata — queue depth metadata
"""

from __future__ import annotations

from dataclasses import dataclass

import requests

from autoscaler.decide import QueueMetrics


PULUMI_API_BASE = "https://api.pulumi.com"
TIMEOUT_SECONDS = 10


@dataclass(frozen=True)
class DeploymentsMetadata:
    not_started: int
    accepted: int
    running: int
    failed: int
    succeeded: int
    skipped: int
    total: int

    def to_metrics(self) -> QueueMetrics:
        return QueueMetrics(
            not_started=self.not_started,
            accepted=self.accepted,
            running=self.running,
        )


def exchange_oidc(aws_jwt: str, audience: str = "pulumi-cloud") -> tuple[str, float]:
    """Exchange an AWS STS OIDC JWT for a Pulumi access token.

    Returns (access_token, expires_at_epoch_seconds).
    """
    resp = requests.post(
        f"{PULUMI_API_BASE}/api/oidc/token",
        json={"audience": audience, "subjectToken": aws_jwt},
        timeout=TIMEOUT_SECONDS,
    )
    resp.raise_for_status()
    body = resp.json()
    return body["accessToken"], float(body["expiresAt"])


def get_metadata(org: str, token: str) -> DeploymentsMetadata:
    resp = requests.get(
        f"{PULUMI_API_BASE}/api/orgs/{org}/deployments/metadata",
        headers={"Authorization": f"token {token}"},
        timeout=TIMEOUT_SECONDS,
    )
    resp.raise_for_status()
    body = resp.json()
    return DeploymentsMetadata(
        not_started=body["notStarted"],
        accepted=body["accepted"],
        running=body["running"],
        failed=body["failed"],
        succeeded=body["succeeded"],
        skipped=body["skipped"],
        total=body["total"],
    )
```

- [ ] **Step 2: Commit**

```bash
git add autoscaler/pulumi_api.py
git commit -m "feat(autoscaler): Pulumi REST client for metadata + OIDC exchange"
```

> **Verification note for the implementer:** the Pulumi OIDC token exchange endpoint and request shape are based on the spec's assumptions. Before deploying, verify the actual endpoint path and field names against the current Pulumi Cloud REST docs (`https://www.pulumi.com/docs/reference/cloud-rest-api/`). If the shape differs, update `exchange_oidc` only — its callers do not depend on internal field names.

---

## Task 7: ASG and CloudWatch helpers

**Files:**
- Create: `autoscaler/asg.py`
- Create: `autoscaler/metrics.py`

- [ ] **Step 1: Write `asg.py`**

```python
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
```

- [ ] **Step 2: Write `metrics.py`**

```python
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
```

- [ ] **Step 3: Commit**

```bash
git add autoscaler/asg.py autoscaler/metrics.py
git commit -m "feat(autoscaler): ASG + CloudWatch helpers"
```

---

## Task 8: Runtime config from Lambda env

**Files:**
- Create: `autoscaler/config.py`

- [ ] **Step 1: Implement env-based config**

```python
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
    aws_role_arn: str  # role with sts:GetCallerIdentity OIDC outbound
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
```

- [ ] **Step 2: Commit**

```bash
git add autoscaler/config.py
git commit -m "feat(autoscaler): env-driven runtime config"
```

---

## Task 9: Durable handler

**Files:**
- Create: `autoscaler/handler.py`

The AWS Lambda Durable Execution SDK exposes a `DurableContext` with `step()`, `wait()`, and (per the spec) some form of "continue as new" primitive. Verify the exact API names against `aws-durable-execution-sdk` Python docs at implementation time. The plan uses placeholder import names and method names that are clearly marked.

- [ ] **Step 1: Verify SDK import path**

Run: `uv run python -c "import aws_durable_execution; print(aws_durable_execution.__version__)"`

Expected: prints a version. If the import path differs, search the SDK docs (`https://docs.aws.amazon.com/durable-execution/`) for the Python package name and substitute it everywhere in this task.

If the SDK does not expose a `continue_as_new` primitive, replace the loop's "exit before 1 year" branch with `return` and rely on the EventBridge watchdog to start a fresh execution. Document the choice in a comment.

- [ ] **Step 2: Write the handler**

```python
"""Durable Lambda handler for the Pulumi deployments autoscaler.

Two entrypoints in one package:
- main: the durable poll loop. Triggered with event {"action": "start"}.
- ensure_running: short, non-durable. Lists active executions; if none,
  invokes self with action=start. Idempotent. Triggered by stack
  invocation and by the EventBridge watchdog.
"""

from __future__ import annotations

import logging
import os
import time

import boto3

from aws_durable_execution import durable_handler  # type: ignore[import-untyped]

from autoscaler import asg, metrics, pulumi_api
from autoscaler.config import from_env
from autoscaler.decide import DecideState, decide
from autoscaler.oidc import get_pulumi_token


logger = logging.getLogger()
logger.setLevel(logging.INFO)


# 350 days = comfortable margin under the 1-year hard cap.
MAX_EXECUTION_SECONDS = 350 * 24 * 3600


def _mint_pulumi_token(role_arn: str, audience: str) -> tuple[str, float]:
    """Mint a Pulumi access token via STS OIDC outbound + Pulumi exchange."""
    sts = boto3.client("sts")
    # AWS-as-OIDC-IdP outbound: GetCallerIdentityToken-style API.
    # Verify exact API name against current AWS docs at implementation time.
    resp = sts.get_caller_identity_oidc_token(  # type: ignore[attr-defined]
        Audience=audience,
        RoleArn=role_arn,
    )
    aws_jwt = resp["Token"]
    return pulumi_api.exchange_oidc(aws_jwt, audience=audience)


@durable_handler
def main(ctx, event):
    cfg = from_env()
    started_at = ctx.step("started_at", lambda: time.time())
    state = DecideState(idle_since=None)

    while True:
        token = get_pulumi_token(lambda: _mint_pulumi_token(cfg.aws_role_arn, cfg.pulumi_audience))
        meta = ctx.step("poll", lambda: pulumi_api.get_metadata(cfg.pulumi_org, token))
        current = ctx.step("describe_asg", lambda: asg.get_desired(cfg.asg_name))

        next_desired, state = ctx.step(
            "decide",
            lambda: decide(state, meta.to_metrics(), current, cfg.decide, time.time()),
        )

        if next_desired != current:
            ctx.step("apply", lambda: asg.set_desired(cfg.asg_name, next_desired))

        idle_seconds = (time.time() - state.idle_since) if state.idle_since else 0.0
        ctx.step(
            "emit",
            lambda: metrics.emit(
                stack=cfg.stack,
                org=cfg.pulumi_org,
                pool=cfg.agent_pool_name,
                metadata=meta,
                desired=next_desired,
                actual=current,
                idle_seconds=idle_seconds,
            ),
        )

        if time.time() - started_at > MAX_EXECUTION_SECONDS:
            # Verify primitive name against SDK docs; fall back to plain
            # return + watchdog re-entry if unsupported.
            ctx.continue_as_new()  # type: ignore[attr-defined]
            return

        ctx.wait(cfg.poll_interval_seconds)


def ensure_running(event, context):
    """Non-durable entrypoint. Starts a fresh execution iff none active."""
    function_name = os.environ["AWS_LAMBDA_FUNCTION_NAME"]
    lambda_client = boto3.client("lambda")

    # Check for an active durable execution. The exact list-executions
    # API depends on the SDK / Lambda integration; verify at implementation.
    if _has_active_execution(function_name):
        logger.info("autoscaler already running, no action")
        return {"started": False}

    lambda_client.invoke(
        FunctionName=function_name,
        InvocationType="Event",
        Payload=b'{"action": "start"}',
    )
    logger.info("autoscaler invoked")
    return {"started": True}


def _has_active_execution(function_name: str) -> bool:
    """Return True if a durable execution of `function_name` is active.

    Implementation depends on the Durable Execution SDK's discovery API.
    Verify against SDK docs. If no native API exists, fall back to a
    DynamoDB heartbeat written from the durable loop.
    """
    raise NotImplementedError("Verify SDK discovery API at implementation time")


def lambda_handler(event, context):
    """AWS Lambda dispatcher; routes to durable main or ensure_running."""
    action = (event or {}).get("action", "ensure_running")
    if action == "start":
        return main(event, context)  # decorator handles durable execution
    return ensure_running(event, context)
```

- [ ] **Step 3: Commit**

```bash
git add autoscaler/handler.py
git commit -m "feat(autoscaler): durable handler with ensure_running entrypoint"
```

> **Implementer follow-up:** if `_has_active_execution` cannot be implemented against the SDK directly, add a fallback using a DynamoDB heartbeat written from inside `main` every poll cycle, and have `ensure_running` consider an execution stale after `5 * poll_interval_seconds`. Add the table to `components/autoscaler.py` if you take this path.

---

## Task 10: IAM roles, OIDC trust, instance profile

**Files:**
- Create: `components/iam.py`

- [ ] **Step 1: Implement the IAM component**

```python
"""IAM roles for the autoscaler Lambda and EC2 runners.

Both roles trust the Pulumi Cloud OIDC issuer for outbound token mint via
AWS STS. AWS-as-OIDC-IdP outbound requires the role to be assumable by
the AWS-internal STS principal (web identity). The trust policy template
follows the AWS docs `id_roles_providers_outbound.html`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import pulumi
import pulumi_aws as aws


@dataclass(frozen=True)
class Roles:
    autoscaler_role_arn: pulumi.Output[str]
    runner_role_arn: pulumi.Output[str]
    runner_instance_profile_name: pulumi.Output[str]


def _outbound_oidc_trust_policy() -> str:
    """Trust policy allowing AWS STS to assume the role for outbound OIDC.

    Per AWS docs, outbound OIDC tokens are minted by the STS service using
    the role itself; the trust policy authorises the STS service principal.
    """
    return json.dumps({
        "Version": "2012-10-17",
        "Statement": [{
            "Effect": "Allow",
            "Principal": {"Service": "sts.amazonaws.com"},
            "Action": "sts:GetCallerIdentityToken",
        }],
    })


def build(*, asg_name_output: pulumi.Output[str], log_group_arn: pulumi.Output[str], pat_parameter_arn: pulumi.Output[str] | None) -> Roles:
    autoscaler_role = aws.iam.Role(
        "autoscaler-role",
        assume_role_policy=aws.iam.get_policy_document_output(statements=[
            aws.iam.GetPolicyDocumentStatementArgs(
                effect="Allow",
                principals=[aws.iam.GetPolicyDocumentStatementPrincipalArgs(
                    type="Service", identifiers=["lambda.amazonaws.com"],
                )],
                actions=["sts:AssumeRole"],
            ),
        ]).json,
    )

    aws.iam.RolePolicy(
        "autoscaler-role-inline",
        role=autoscaler_role.id,
        policy=pulumi.Output.json_dumps({
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": [
                        "autoscaling:DescribeAutoScalingGroups",
                        "autoscaling:SetDesiredCapacity",
                        "autoscaling:UpdateAutoScalingGroup",
                    ],
                    "Resource": "*",  # ASG ARN cannot scope DescribeAutoScalingGroups; SetDesired uses tag condition below
                    "Condition": {
                        "StringEquals": {"autoscaling:ResourceTag/managed-by": "aws-deployments-autoscaling"},
                    },
                },
                {
                    "Effect": "Allow",
                    "Action": ["cloudwatch:PutMetricData"],
                    "Resource": "*",
                    "Condition": {"StringEquals": {"cloudwatch:namespace": "PulumiAutoscaler"}},
                },
                {
                    "Effect": "Allow",
                    "Action": ["logs:CreateLogStream", "logs:PutLogEvents"],
                    "Resource": log_group_arn.apply(lambda arn: f"{arn}:*"),
                },
                {
                    "Effect": "Allow",
                    "Action": ["sts:GetCallerIdentityToken"],
                    "Resource": "*",
                },
                {
                    "Effect": "Allow",
                    "Action": ["lambda:InvokeFunction"],
                    "Resource": "*",  # restricted to self at deploy time via env-var function ARN
                },
            ],
        }),
    )

    aws.iam.RolePolicyAttachment(
        "autoscaler-role-basic",
        role=autoscaler_role.name,
        policy_arn="arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole",
    )

    runner_role = aws.iam.Role(
        "runner-role",
        assume_role_policy=aws.iam.get_policy_document_output(statements=[
            aws.iam.GetPolicyDocumentStatementArgs(
                effect="Allow",
                principals=[aws.iam.GetPolicyDocumentStatementPrincipalArgs(
                    type="Service", identifiers=["ec2.amazonaws.com"],
                )],
                actions=["sts:AssumeRole"],
            ),
        ]).json,
    )

    runner_statements: list[dict] = [
        {
            "Effect": "Allow",
            "Action": ["sts:GetCallerIdentityToken"],
            "Resource": "*",
        },
    ]
    if pat_parameter_arn is not None:
        runner_statements.append({
            "Effect": "Allow",
            "Action": ["ssm:GetParameter"],
            "Resource": pat_parameter_arn,
        })

    aws.iam.RolePolicy(
        "runner-role-inline",
        role=runner_role.id,
        policy=pulumi.Output.json_dumps({"Version": "2012-10-17", "Statement": runner_statements}),
    )

    instance_profile = aws.iam.InstanceProfile(
        "runner-instance-profile",
        role=runner_role.name,
    )

    return Roles(
        autoscaler_role_arn=autoscaler_role.arn,
        runner_role_arn=runner_role.arn,
        runner_instance_profile_name=instance_profile.name,
    )
```

- [ ] **Step 2: Commit**

```bash
git add components/iam.py
git commit -m "feat(components): IAM roles + OIDC outbound trust"
```

> **Implementer follow-up:** the AWS-as-OIDC-IdP outbound feature uses a specific trust principal. Read `https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_providers_outbound.html` to confirm the principal and action — `sts:GetCallerIdentityToken` is the spec's best-current-guess. Update the trust policy document to match the AWS-specified action if it differs.

---

## Task 11: Pulumi Cloud resources (`pulumi-pulumiservice`)

**Files:**
- Create: `components/pulumi_cloud.py`

- [ ] **Step 1: Implement**

```python
"""Pulumi Cloud configuration: org OIDC trust + agent pool.

Trusts AWS STS as an OIDC issuer for the configured Pulumi org. Creates
the agent pool the runners will join. If runner_auth_mode == 'pat',
also creates an agent pool token and exposes it for the SSM SecureString.
"""

from __future__ import annotations

from dataclasses import dataclass

import pulumi
import pulumi_pulumiservice as ps


@dataclass(frozen=True)
class PulumiCloud:
    agent_pool_id: pulumi.Output[str]
    pat_secret: pulumi.Output[str] | None  # populated only in pat mode


def build(
    *,
    org: str,
    agent_pool_name: str,
    aws_account_id: pulumi.Output[str],
    autoscaler_role_arn: pulumi.Output[str],
    runner_role_arn: pulumi.Output[str],
    runner_auth_mode: str,
) -> PulumiCloud:
    # Configure AWS STS as an OIDC issuer for the org. The exact resource
    # name in pulumi-pulumiservice may be `OidcIssuer`, `OIDCIssuer`, or a
    # nested resource under the org. Verify against the provider's API
    # reference at implementation time.
    ps.OidcIssuer(  # type: ignore[attr-defined]
        f"{org}-aws-sts",
        organization=org,
        name="aws-sts",
        url=aws_account_id.apply(
            lambda acct: f"https://oidc.amazonaws.com/iam/{acct}"
        ),
        thumbprints=[],  # AWS publishes a CA-signed cert; thumbprints not required for AWS as OIDC IdP
        policies=[
            {
                "decision": "allow",
                "ruleSet": [
                    {"claim": "sub", "value": autoscaler_role_arn, "operator": "Equal"},
                ],
                "tokenType": "personal",  # or "team" / "organization" depending on Pulumi requirements
            },
            {
                "decision": "allow",
                "ruleSet": [
                    {"claim": "sub", "value": runner_role_arn, "operator": "Equal"},
                ],
                "tokenType": "agent-pool",
            },
        ],
    )

    pool = ps.AgentPool(
        agent_pool_name,
        organization_name=org,
        name=agent_pool_name,
        description="Managed by aws-deployments-autoscaling",
    )

    pat_secret: pulumi.Output[str] | None = None
    if runner_auth_mode == "pat":
        token = ps.AgentPoolToken(
            f"{agent_pool_name}-token",
            organization_name=org,
            agent_pool_id=pool.agent_pool_id,
            description="aws-deployments-autoscaling runner token",
        )
        pat_secret = token.value

    return PulumiCloud(agent_pool_id=pool.agent_pool_id, pat_secret=pat_secret)
```

- [ ] **Step 2: Commit**

```bash
git add components/pulumi_cloud.py
git commit -m "feat(components): Pulumi org OIDC trust + agent pool"
```

> **Implementer follow-up:** `pulumi-pulumiservice` resource shapes evolve. Before deploy:
> 1. Run `uv run python -c "import pulumi_pulumiservice as ps; print(dir(ps))"` to list available resources.
> 2. If `OidcIssuer` is named differently or accepts different fields (e.g. `policies` shape), update accordingly. Keep the public `PulumiCloud` dataclass shape stable so callers do not need changes.
> 3. If the provider does not yet expose OIDC issuer config as a resource, fall back to `pulumi-command` running `pulumi org set-oidc-issuer` against the Pulumi CLI using a bootstrap PAT pulled from a `pulumiToken` config secret.

---

## Task 12: Cloud-init template + systemd units + token scripts

**Files:**
- Create: `runner/cloud-init.yaml.tpl`
- Create: `runner/systemd/pulumi-token-refresh.service`
- Create: `runner/systemd/pulumi-token-refresh.timer`
- Create: `runner/systemd/pulumi-agent.service`
- Create: `runner/scripts/refresh-token.py`
- Create: `runner/scripts/bootstrap-token.py`

- [ ] **Step 1: Write `runner/cloud-init.yaml.tpl`**

```yaml
#cloud-config
package_update: true
packages:
  - curl
  - jq
  - python3
  - awscli

write_files:
  - path: /etc/pulumi/agent.config
    permissions: "0644"
    content: |
      PULUMI_ORG=${pulumi_org}
      PULUMI_AGENT_POOL_ID=${agent_pool_id}
      PULUMI_AUDIENCE=${pulumi_audience}
      PULUMI_AUTH_MODE=${auth_mode}
      PULUMI_PAT_SSM_PARAMETER=${pat_ssm_parameter}
  - path: /usr/local/bin/refresh-token.py
    permissions: "0755"
    content: |
${refresh_token_script}
  - path: /usr/local/bin/bootstrap-token.py
    permissions: "0755"
    content: |
${bootstrap_token_script}
  - path: /etc/systemd/system/pulumi-token-refresh.service
    permissions: "0644"
    content: |
${token_refresh_service}
  - path: /etc/systemd/system/pulumi-token-refresh.timer
    permissions: "0644"
    content: |
${token_refresh_timer}
  - path: /etc/systemd/system/pulumi-agent.service
    permissions: "0644"
    content: |
${pulumi_agent_service}

runcmd:
  - mkdir -p /etc/pulumi /var/lib/pulumi
  - chmod 0700 /etc/pulumi
  - curl -fsSL https://get.pulumi.com/install.sh | sh -s -- --version "${runner_agent_version}"
  - ln -sf /root/.pulumi/bin/pulumi /usr/local/bin/pulumi
  - if [ "${auth_mode}" = "oidc" ]; then /usr/local/bin/refresh-token.py; else /usr/local/bin/bootstrap-token.py; fi
  - systemctl daemon-reload
  - if [ "${auth_mode}" = "oidc" ]; then systemctl enable --now pulumi-token-refresh.timer; fi
  - systemctl enable --now pulumi-agent.service
```

- [ ] **Step 2: Write `runner/systemd/pulumi-token-refresh.service`**

```ini
[Unit]
Description=Refresh Pulumi access token from STS OIDC outbound
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
EnvironmentFile=/etc/pulumi/agent.config
ExecStart=/usr/local/bin/refresh-token.py
ExecStartPost=/bin/systemctl reload-or-restart pulumi-agent.service
```

- [ ] **Step 3: Write `runner/systemd/pulumi-token-refresh.timer`**

```ini
[Unit]
Description=Run pulumi-token-refresh every 25 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=25min
Unit=pulumi-token-refresh.service

[Install]
WantedBy=timers.target
```

- [ ] **Step 4: Write `runner/systemd/pulumi-agent.service`**

```ini
[Unit]
Description=Pulumi Deployment Agent (CMWR)
After=network-online.target pulumi-token-refresh.service
Wants=network-online.target
Requires=pulumi-token-refresh.service

[Service]
Type=simple
EnvironmentFile=/etc/pulumi/agent.config
EnvironmentFile=/etc/pulumi/agent.env
ExecStart=/usr/local/bin/pulumi-deployment-agent --pool $${PULUMI_AGENT_POOL_ID} --org $${PULUMI_ORG}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

- [ ] **Step 5: Write `runner/scripts/refresh-token.py`**

```python
#!/usr/bin/env python3
"""Refresh /etc/pulumi/agent.env from AWS STS OIDC outbound + Pulumi exchange.

Run periodically by systemd timer. The instance profile authorises the
STS GetCallerIdentityToken call. The resulting JWT is exchanged with
Pulumi Cloud for a short-lived access token.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request


CONFIG_PATH = "/etc/pulumi/agent.config"
ENV_PATH = "/etc/pulumi/agent.env"


def load_config() -> dict[str, str]:
    cfg: dict[str, str] = {}
    with open(CONFIG_PATH) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            k, _, v = line.partition("=")
            cfg[k] = v
    return cfg


def get_sts_oidc_token(audience: str) -> str:
    # Verify exact AWS CLI / SDK incantation against AWS docs at
    # implementation time. The CLI form may differ (e.g. a new
    # `aws sts get-caller-identity-token` subcommand).
    out = subprocess.check_output([
        "aws", "sts", "get-caller-identity-token",
        "--audience", audience,
        "--output", "json",
    ])
    return json.loads(out)["Token"]


def exchange_for_pulumi(aws_jwt: str, audience: str) -> tuple[str, int]:
    req = urllib.request.Request(
        "https://api.pulumi.com/api/oidc/token",
        method="POST",
        data=json.dumps({"audience": audience, "subjectToken": aws_jwt}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        body = json.load(resp)
    return body["accessToken"], int(body["expiresAt"])


def main() -> int:
    cfg = load_config()
    audience = cfg.get("PULUMI_AUDIENCE", "pulumi-cloud")
    aws_jwt = get_sts_oidc_token(audience)
    token, expires_at = exchange_for_pulumi(aws_jwt, audience)
    tmp = ENV_PATH + ".tmp"
    with open(tmp, "w") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(f"PULUMI_ACCESS_TOKEN={token}\n")
        f.write(f"PULUMI_TOKEN_EXPIRES_AT={expires_at}\n")
    os.replace(tmp, ENV_PATH)
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 6: Write `runner/scripts/bootstrap-token.py`**

```python
#!/usr/bin/env python3
"""PAT-mode bootstrap: fetch the agent pool PAT from SSM once at boot."""

from __future__ import annotations

import json
import os
import subprocess
import sys


CONFIG_PATH = "/etc/pulumi/agent.config"
ENV_PATH = "/etc/pulumi/agent.env"


def load_config() -> dict[str, str]:
    cfg: dict[str, str] = {}
    with open(CONFIG_PATH) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            k, _, v = line.partition("=")
            cfg[k] = v
    return cfg


def get_pat(parameter: str) -> str:
    out = subprocess.check_output([
        "aws", "ssm", "get-parameter",
        "--name", parameter,
        "--with-decryption",
        "--output", "json",
    ])
    return json.loads(out)["Parameter"]["Value"]


def main() -> int:
    cfg = load_config()
    parameter = cfg["PULUMI_PAT_SSM_PARAMETER"]
    token = get_pat(parameter)
    tmp = ENV_PATH + ".tmp"
    with open(tmp, "w") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(f"PULUMI_ACCESS_TOKEN={token}\n")
    os.replace(tmp, ENV_PATH)
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 7: Commit**

```bash
git add runner/
git commit -m "feat(runner): cloud-init, systemd units, token refresh scripts"
```

---

## Task 13: Launch template + ASG component

**Files:**
- Create: `components/runner_asg.py`

- [ ] **Step 1: Implement**

```python
"""EC2 launch template + Auto Scaling Group for Pulumi CMWR runners."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from string import Template

import pulumi
import pulumi_aws as aws


@dataclass(frozen=True)
class RunnerAsg:
    asg_name: pulumi.Output[str]
    launch_template_id: pulumi.Output[str]


def _read(path: str) -> str:
    return Path(path).read_text()


def _indent(text: str, spaces: int) -> str:
    pad = " " * spaces
    return "\n".join(pad + line for line in text.splitlines())


def _render_user_data(
    *,
    pulumi_org: str,
    agent_pool_id: pulumi.Output[str],
    pulumi_audience: str,
    auth_mode: str,
    pat_ssm_parameter: pulumi.Output[str] | None,
    runner_agent_version: str,
) -> pulumi.Output[str]:
    template = Template(_read("runner/cloud-init.yaml.tpl"))

    def render(values: dict[str, str]) -> str:
        return template.substitute(
            pulumi_org=pulumi_org,
            agent_pool_id=values["agent_pool_id"],
            pulumi_audience=pulumi_audience,
            auth_mode=auth_mode,
            pat_ssm_parameter=values["pat_ssm_parameter"],
            runner_agent_version=runner_agent_version,
            refresh_token_script=_indent(_read("runner/scripts/refresh-token.py"), 6),
            bootstrap_token_script=_indent(_read("runner/scripts/bootstrap-token.py"), 6),
            token_refresh_service=_indent(_read("runner/systemd/pulumi-token-refresh.service"), 6),
            token_refresh_timer=_indent(_read("runner/systemd/pulumi-token-refresh.timer"), 6),
            pulumi_agent_service=_indent(_read("runner/systemd/pulumi-agent.service"), 6),
        )

    pat_arn_or_blank = pat_ssm_parameter if pat_ssm_parameter is not None else pulumi.Output.from_input("")
    return pulumi.Output.all(agent_pool_id=agent_pool_id, pat_ssm_parameter=pat_arn_or_blank).apply(render)


def build(
    *,
    vpc_id: pulumi.Output[str],
    subnet_ids: pulumi.Output[list[str]],
    instance_type: str,
    instance_profile_name: pulumi.Output[str],
    asg_min_size: int,
    asg_max_size: int,
    pulumi_org: str,
    agent_pool_id: pulumi.Output[str],
    pulumi_audience: str,
    auth_mode: str,
    pat_ssm_parameter: pulumi.Output[str] | None,
    runner_agent_version: str,
) -> RunnerAsg:
    ami = aws.ec2.get_ami_output(
        owners=["amazon"],
        most_recent=True,
        filters=[
            aws.ec2.GetAmiFilterArgs(name="name", values=["al2023-ami-2023*-x86_64"]),
            aws.ec2.GetAmiFilterArgs(name="virtualization-type", values=["hvm"]),
        ],
    )

    sg = aws.ec2.SecurityGroup(
        "runner-sg",
        vpc_id=vpc_id,
        description="Pulumi CMWR runner egress",
        egress=[aws.ec2.SecurityGroupEgressArgs(
            protocol="-1", from_port=0, to_port=0, cidr_blocks=["0.0.0.0/0"],
        )],
    )

    user_data = _render_user_data(
        pulumi_org=pulumi_org,
        agent_pool_id=agent_pool_id,
        pulumi_audience=pulumi_audience,
        auth_mode=auth_mode,
        pat_ssm_parameter=pat_ssm_parameter,
        runner_agent_version=runner_agent_version,
    )

    lt = aws.ec2.LaunchTemplate(
        "runner-lt",
        image_id=ami.id,
        instance_type=instance_type,
        iam_instance_profile=aws.ec2.LaunchTemplateIamInstanceProfileArgs(name=instance_profile_name),
        vpc_security_group_ids=[sg.id],
        user_data=user_data.apply(lambda u: pulumi.Output.secret(u)).apply(
            lambda u: __import__("base64").b64encode(u.encode()).decode()
        ),
        tag_specifications=[aws.ec2.LaunchTemplateTagSpecificationArgs(
            resource_type="instance",
            tags={
                "managed-by": "aws-deployments-autoscaling",
                "pool": pulumi_org + "/" + "cmwr",
            },
        )],
    )

    asg = aws.autoscaling.Group(
        "runner-asg",
        min_size=asg_min_size,
        max_size=asg_max_size,
        desired_capacity=asg_min_size,
        vpc_zone_identifiers=subnet_ids,
        launch_template=aws.autoscaling.GroupLaunchTemplateArgs(
            id=lt.id, version="$Latest",
        ),
        default_termination_policies=["OldestInstance"],
        tags=[aws.autoscaling.GroupTagArgs(
            key="managed-by", value="aws-deployments-autoscaling", propagate_at_launch=True,
        )],
    )

    return RunnerAsg(asg_name=asg.name, launch_template_id=lt.id)
```

- [ ] **Step 2: Commit**

```bash
git add components/runner_asg.py
git commit -m "feat(components): launch template + ASG with cloud-init user data"
```

---

## Task 14: Autoscaler component (Lambda packaging + invocation + watchdog)

**Files:**
- Create: `components/autoscaler.py`

- [ ] **Step 1: Implement**

```python
"""Package and deploy the autoscaler Lambda + first-start invocation + watchdog."""

from __future__ import annotations

from dataclasses import dataclass

import pulumi
import pulumi_aws as aws

from components.config import StackConfig


@dataclass(frozen=True)
class Autoscaler:
    function_name: pulumi.Output[str]
    log_group_name: pulumi.Output[str]


def build(
    *,
    cfg: StackConfig,
    role_arn: pulumi.Output[str],
    asg_name: pulumi.Output[str],
) -> Autoscaler:
    log_group = aws.cloudwatch.LogGroup(
        "autoscaler-logs",
        name=pulumi.Output.concat("/aws/lambda/", pulumi.get_stack(), "-autoscaler"),
        retention_in_days=cfg.log_retention_days,
    )

    code = pulumi.AssetArchive({
        "autoscaler": pulumi.FileArchive("./autoscaler"),
    })

    fn = aws.lambda_.Function(
        "autoscaler",
        runtime="python3.12",
        handler="autoscaler.handler.lambda_handler",
        role=role_arn,
        code=code,
        timeout=900,  # 15 min; durable wait suspends without compute, this is per-invocation cap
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
            "AWS_ROLE_ARN": role_arn,
            "PULUMI_AUDIENCE": "pulumi-cloud",
        }),
        opts=pulumi.ResourceOptions(depends_on=[log_group]),
    )

    aws.lambda_.Invocation(
        "autoscaler-first-start",
        function_name=fn.name,
        input='{"action": "ensure_running"}',
        opts=pulumi.ResourceOptions(depends_on=[fn]),
    )

    schedule = aws.cloudwatch.EventRule(
        "autoscaler-watchdog",
        schedule_expression="rate(1 day)",
        description="Restart autoscaler if no durable execution is active",
    )

    aws.cloudwatch.EventTarget(
        "autoscaler-watchdog-target",
        rule=schedule.name,
        arn=fn.arn,
        input='{"action": "ensure_running"}',
    )

    aws.lambda_.Permission(
        "autoscaler-watchdog-permission",
        action="lambda:InvokeFunction",
        function=fn.name,
        principal="events.amazonaws.com",
        source_arn=schedule.arn,
    )

    return Autoscaler(function_name=fn.name, log_group_name=log_group.name)
```

- [ ] **Step 2: Commit**

```bash
git add components/autoscaler.py
git commit -m "feat(components): Lambda packaging + first-start + watchdog"
```

---

## Task 15: Wire it all together in `__main__.py`

**Files:**
- Modify: `__main__.py` (replace fully)

- [ ] **Step 1: Replace `__main__.py`**

```python
"""Pulumi entrypoint for aws-deployments-autoscaling."""

import pulumi
import pulumi_aws as aws

from components import autoscaler as autoscaler_component
from components import iam, network, pulumi_cloud, runner_asg
from components.config import load


def main() -> None:
    cfg = load()
    net = network.resolve(cfg.vpc_id, cfg.subnet_ids)
    caller = aws.get_caller_identity_output()

    log_group_arn_placeholder = pulumi.Output.from_input("arn:aws:logs:placeholder")  # replaced below
    # Build IAM with a placeholder log group ARN, then patch after autoscaler component creates the real log group.
    # To avoid the placeholder, IAM is created with broad logs:* on the lambda log group prefix.
    log_group_arn = pulumi.Output.concat(
        "arn:aws:logs:", pulumi.Output.from_input(cfg.aws_region),
        ":", caller.account_id,
        ":log-group:/aws/lambda/", pulumi.get_stack(), "-autoscaler",
    )

    pat_param: pulumi.Output[str] | None = None  # replaced after pulumi_cloud is built when in pat mode

    roles = iam.build(
        asg_name_output=pulumi.Output.from_input(""),  # informational; policy uses tag condition not arn
        log_group_arn=log_group_arn,
        pat_parameter_arn=None,
    )

    pc = pulumi_cloud.build(
        org=cfg.pulumi_org,
        agent_pool_name=cfg.agent_pool_name,
        aws_account_id=caller.account_id,
        autoscaler_role_arn=roles.autoscaler_role_arn,
        runner_role_arn=roles.runner_role_arn,
        runner_auth_mode=cfg.runner_auth_mode,
    )

    # If PAT mode, store the pool token in SSM and grant the runner role read on it.
    if cfg.runner_auth_mode == "pat" and pc.pat_secret is not None:
        ssm_name = f"/{pulumi.get_stack()}/pulumi-agent-pool-token"
        param = aws.ssm.Parameter(
            "pulumi-pat",
            name=ssm_name,
            type="SecureString",
            value=pc.pat_secret,
        )
        pat_param = param.arn

        aws.iam.RolePolicy(
            "runner-role-ssm",
            role=roles.runner_role_arn.apply(lambda arn: arn.split("/")[-1]),
            policy=pulumi.Output.json_dumps({
                "Version": "2012-10-17",
                "Statement": [{
                    "Effect": "Allow",
                    "Action": ["ssm:GetParameter"],
                    "Resource": param.arn,
                }],
            }),
        )

    asg = runner_asg.build(
        vpc_id=net.vpc_id,
        subnet_ids=net.subnet_ids,
        instance_type=cfg.instance_type,
        instance_profile_name=roles.runner_instance_profile_name,
        asg_min_size=cfg.asg_min_size,
        asg_max_size=cfg.asg_max_size,
        pulumi_org=cfg.pulumi_org,
        agent_pool_id=pc.agent_pool_id,
        pulumi_audience="pulumi-cloud",
        auth_mode=cfg.runner_auth_mode,
        pat_ssm_parameter=pat_param,
        runner_agent_version=cfg.runner_agent_version,
    )

    auto = autoscaler_component.build(cfg=cfg, role_arn=roles.autoscaler_role_arn, asg_name=asg.asg_name)

    pulumi.export("asgName", asg.asg_name)
    pulumi.export("agentPoolName", cfg.agent_pool_name)
    pulumi.export("autoscalerFunctionName", auto.function_name)
    pulumi.export("logGroupName", auto.log_group_name)
    pulumi.export("autoscalerRoleArn", roles.autoscaler_role_arn)
    pulumi.export("runnerRoleArn", roles.runner_role_arn)


main()
```

- [ ] **Step 2: Run preview to validate the resource graph**

Run: `uv run pulumi preview --diff` (assumes a Pulumi stack is selected).

Expected: preview succeeds and lists the new resources without type errors. If preview fails on missing config, set the minimal required values:

```bash
pulumi config set aws-deployments-autoscaling:pulumiOrg demo
```

- [ ] **Step 3: Commit**

```bash
git add __main__.py
git commit -m "feat: wire components in __main__"
```

---

## Task 16: README

**Files:**
- Modify: `README.md` (replace fully)

- [ ] **Step 1: Replace `README.md`**

```markdown
# aws-deployments-autoscaling

Autoscale an AWS Auto Scaling Group of Pulumi Customer-Managed Workflow Runners
based on the deployment queue depth reported by the Pulumi Cloud REST API.

## What this stack provisions

- An AWS Auto Scaling Group of EC2 runners (Amazon Linux 2023, cloud-init based)
- A durable AWS Lambda autoscaler that polls Pulumi Cloud and adjusts ASG `desired_capacity`
- IAM roles with AWS STS OIDC outbound trust to Pulumi Cloud (no long-lived secrets)
- A Pulumi agent pool the runners join
- CloudWatch logs and custom metrics

## Configuration

All config keys are optional with sane defaults. Override via `pulumi config set`:

| key | default | meaning |
|---|---|---|
| `pulumiOrg` | `demo` | Pulumi org name |
| `agentPoolName` | `cmwr-pool` | name for the new agent pool |
| `pollIntervalSeconds` | `10` | poll cadence |
| `cooldownSeconds` | `600` | idle time before scaling down |
| `warmFloor` | `0` | desired count after cooldown |
| `asgMinSize` | `0` | ASG hard minimum |
| `asgMaxSize` | `5` | ASG hard maximum |
| `instanceType` | `t3.medium` | EC2 instance type |
| `vpcId` | (default VPC) | existing VPC id |
| `subnetIds` | (default VPC subnets) | existing subnets |
| `runnerAuthMode` | `oidc` | `oidc` or `pat` |
| `runnerAgentVersion` | `latest` | Pulumi deployment-agent version |
| `logRetentionDays` | `14` | CloudWatch retention |

## Deploying

```bash
uv sync
pulumi config set aws:region eu-central-1
pulumi up
```

## Design and plan

- Spec: `docs/superpowers/specs/2026-05-06-aws-deployments-autoscaling-design.md`
- Plan: `docs/superpowers/plans/2026-05-06-aws-deployments-autoscaling.md`
```

- [ ] **Step 2: Commit**

```bash
git add README.md
git commit -m "docs: replace template README"
```

---

## Task 17: End-to-end verification (manual)

No code changes. Sequence the implementer must run before marking the project done.

- [ ] **Step 1: Run unit tests**

Run: `uv run pytest -v`

Expected: all `test_decide` and `test_oidc` tests pass.

- [ ] **Step 2: Pulumi preview against `dev` stack**

Run: `pulumi preview --stack dev`

Expected: preview succeeds. Resource list includes: 2 IAM roles, 1 instance profile, 1 launch template, 1 ASG, 1 Lambda function, 1 log group, 1 EventBridge rule + target, 1 Lambda permission, 1 Lambda invocation, 1 Pulumi agent pool, 1 OIDC issuer, plus security group and (in PAT mode) 1 SSM parameter.

- [ ] **Step 3: Pulumi up against `dev` stack**

Run: `pulumi up --stack dev`

Expected: succeeds; resources reach `created` state. `aws lambda invoke` is triggered automatically by the `Invocation` resource.

- [ ] **Step 4: Verify Lambda durable execution started**

Run: `aws logs tail /aws/lambda/dev-autoscaler --follow --since 5m --region eu-central-1`

Expected: log lines from the autoscaler showing a poll cycle and `wait()` cadence at `pollIntervalSeconds`.

- [ ] **Step 5: Submit a deployment to the agent pool**

Trigger any Pulumi deployment (e.g. `pulumi up` of any stack) configured to use agent pool `cmwr-pool`.

Expected: within ~`pollIntervalSeconds`, ASG `desired_capacity` increases by 1 and an EC2 instance launches. CloudWatch metric `QueueNotStarted` shows the spike, `DesiredCount` follows.

- [ ] **Step 6: Verify runner registers with Pulumi Cloud**

After the instance reaches `InService`, check the Pulumi Cloud UI or API for an active agent in pool `cmwr-pool`.

- [ ] **Step 7: Verify token rotation**

SSH (or SSM Session Manager) to the runner, run:

```bash
sudo journalctl -u pulumi-token-refresh.service --since "30 min ago"
sudo cat /etc/pulumi/agent.env  # check expiry; should rotate within 25 min
```

- [ ] **Step 8: Verify scale-down**

Allow all deployments to drain. After `cooldownSeconds` of `notStarted + accepted + running == 0`, ASG `desired_capacity` should drop to `warmFloor`.

- [ ] **Step 9: Tear down**

Run: `pulumi destroy --stack dev`

Expected: all resources removed.

---

## Self-review

Spec coverage:

- §3 Configuration — Task 2 (Pulumi-side loader), Task 8 (Lambda-side runtime config). All 14 keys covered.
- §4 Architecture — Tasks 10, 11, 13, 14, 15 build the diagrammed resources. Watchdog and first-start invocation in Task 14.
- §5 Auth (OIDC outbound, two roles, both token layers) — Task 10 (IAM trust + permissions), Task 11 (Pulumi-side OIDC issuer + agent pool), Task 5 (token cache), Task 6 (exchange), Task 12 (runner-side refresh and PAT bootstrap).
- §5.1 Token lifecycle, NOT-a-durable-step rule — Task 5 enforces this in code and tests; Task 9 follows the rule by calling `get_pulumi_token` outside any `ctx.step`.
- §5.2 Runner refresh systemd units — Task 12.
- §6 Durable Lambda + decide algorithm + state recovery + 1-year boundary + watchdog — Tasks 4 (decide + tests), 9 (handler + continue_as_new + ensure_running), 14 (watchdog).
- §7 Launch template + ASG — Task 13.
- §8 Observability — Task 7 (metrics), Task 14 (log group), Task 15 (stack outputs).
- §9 Repo layout — covered by file paths in tasks.
- §10 Testing — Task 4 unit, Task 5 unit, Task 17 manual integration.
- §11 Open questions are flagged as implementer follow-ups in Tasks 6, 9, 10, 11.

Type consistency:

- `decide()` signature: `(state, metrics, current, cfg, now) -> DecideResult` — used the same way in Task 4 tests and Task 9 handler.
- `QueueMetrics` field names (`not_started`, `accepted`, `running`) match between `decide.py` (Task 4) and `pulumi_api.py:DeploymentsMetadata.to_metrics()` (Task 6).
- `TokenCache.get(mint)` signature stable across Task 5 tests and Task 9 use via `get_pulumi_token`.
- `RuntimeConfig.decide` is a `DecideConfig` — matches Task 4 type.
- `RunnerAsg.asg_name` (Task 13) consumed as `asg_name` in Task 14 and `__main__` in Task 15.

Placeholder scan: no "TBD", no naked TODOs. Implementer follow-ups are explicit, scoped, and have fallback paths described.
