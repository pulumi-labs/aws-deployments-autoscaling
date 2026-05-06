# aws-deployments-autoscaling — Design

Date: 2026-05-06
Status: Draft (pending user review)

## 1. Goal

Autoscale an AWS Auto Scaling Group of Pulumi Customer-Managed Workflow Runners (CMWR) in response to deployment queue depth reported by the Pulumi Cloud REST API. Owns the full stack: networking references, IAM, OIDC trust, Pulumi agent pool, ASG + launch template, and the autoscaler control loop.

Pulumi org for development: `demo`. Region: `eu-central-1`.

## 2. Scope

In scope:

- Pulumi program (Python, `pulumi-aws`, `pulumi-pulumiservice`) provisioning all infrastructure for runners and the autoscaler control loop.
- Durable Lambda autoscaler that polls the Pulumi Cloud REST endpoint and adjusts ASG `desired_capacity`.
- AWS STS OIDC outbound auth from both the Lambda and EC2 runners to Pulumi Cloud, with separate IAM roles and Pulumi scopes.
- Cloud-init based runner provisioning. No prebuilt AMI.
- CloudWatch logs + custom metrics.

Out of scope (deferred):

- Selective per-instance termination via instance scale-in protection.
- Multi-region deployment.
- Dashboards and alarms beyond raw metrics emission.
- Cost-based or predictive scaling.
- ASG warm pools.

## 3. Configuration

All Pulumi config keys live under the namespace `aws-deployments-autoscaling:`. All values are optional with sane defaults.

| key | type | default | meaning |
|---|---|---|---|
| `pulumiOrg` | string | `demo` | Pulumi org name |
| `agentPoolName` | string | `cmwr-pool` | name for the new agent pool |
| `pollIntervalSeconds` | int | `10` | duration of `wait` between polls |
| `cooldownSeconds` | int | `600` | idle time before scaling to `warmFloor` |
| `warmFloor` | int | `0` | desired count after cooldown when idle |
| `asgMinSize` | int | `0` | ASG hard minimum |
| `asgMaxSize` | int | `5` | ASG hard maximum |
| `instanceType` | string | `t3.medium` | EC2 instance type |
| `vpcId` | string | (default VPC) | existing VPC id; falls back to default VPC |
| `subnetIds` | list[string] | (default VPC subnets) | existing subnets; falls back to default VPC subnets |
| `runnerAuthMode` | enum | `oidc` | `oidc` (preferred) or `pat` (fallback) |
| `runnerAgentVersion` | string | `latest` | pinned Pulumi deployment-agent version |
| `logRetentionDays` | int | `14` | CloudWatch log retention |
| `awsRegion` | string | `aws:region` value | region for runners and Lambda |

## 4. Architecture

```
┌──────────────────────────────────────────────────────────────────┐
│ Pulumi Stack (eu-central-1)                                      │
│                                                                  │
│  ┌────────────────────────┐    ┌─────────────────────────────┐   │
│  │ pulumi-pulumiservice   │    │ pulumi-aws / aws-native     │   │
│  │  - Org OIDC issuer cfg │    │  - 2x IAM roles (autoscaler,│   │
│  │  - Agent pool          │    │    runner) + instance prof. │   │
│  │  - Pool token (PAT     │    │  - Launch template          │   │
│  │    fallback only)      │    │  - Auto Scaling Group       │   │
│  └────────────────────────┘    │  - Lambda (durable, Python) │   │
│                                │  - First-start invocation   │   │
│                                │  - Watchdog EventBridge     │   │
│                                │    schedule (daily)         │   │
│                                │  - CloudWatch log group     │   │
│                                │  - SSM SecureString (PAT    │   │
│                                │    fallback only)           │   │
│                                └─────────────────────────────┘   │
└──────────────────────────────────────────────────────────────────┘
                  │                                    ▲
                  │ poll every pollIntervalSeconds     │ UpdateAutoScalingGroup
                  ▼                                    │
            Pulumi Cloud REST                  AWS Auto Scaling
            /api/orgs/demo/deployments/metadata
```

Components communicate as follows:

- The **autoscaler Lambda** polls Pulumi Cloud for queue depths, decides desired count, and updates the ASG.
- The **ASG** launches EC2 runners from the launch template; cloud-init installs and starts the Pulumi deployment agent.
- Each **runner** authenticates to Pulumi Cloud and pulls jobs from the agent pool.
- A **watchdog EventBridge schedule** runs daily and invokes the Lambda only if no autoscaler durable execution is currently running. Defends against any loss of execution after the 1-year boundary.

## 5. Authentication — AWS STS OIDC outbound to Pulumi Cloud

The Pulumi org `demo` is configured (via `pulumi-pulumiservice`) to trust AWS STS as an OIDC issuer. AWS STS mints OIDC JWTs (audience = Pulumi Cloud) which we exchange for short-lived Pulumi access tokens via Pulumi's OIDC token exchange endpoint.

Two distinct IAM roles, both with web-identity-style trust policies, no long-lived AWS access keys:

- **`autoscaler-role`** — assumed by the Lambda. Pulumi-side scope: `read:deployments` on the org.
- **`runner-role`** — bound to the EC2 instance profile. Pulumi-side scope: `agent-pool:worker` on `cmwr-pool`.

The autoscaler Lambda role also has direct AWS permissions:

- `autoscaling:DescribeAutoScalingGroups`, `autoscaling:UpdateAutoScalingGroup`, `autoscaling:SetDesiredCapacity` (scoped to the autoscaler's ASG by ARN)
- `cloudwatch:PutMetricData` (scoped by namespace)
- `logs:CreateLogStream`, `logs:PutLogEvents`

The runner instance profile additionally receives:

- `ssm:GetParameter` only on the PAT parameter path (used only when `runnerAuthMode=pat`)

### 5.1 Token lifecycle and caching

Two token layers, each with its own TTL:

- **AWS STS OIDC JWT** (audience = `pulumi-cloud`): TTL = role's `MaxSessionDuration` (default 1h).
- **Pulumi access token** (from `POST /api/oidc/token` exchange): TTL set by Pulumi Cloud, typically ≤ 1h.

Cache lives in process memory only. Token mint must NOT be a durable step. Reason: durable steps checkpoint return values, and a token cached in a checkpoint would be replayed long after expiry. Token mint runs inside the regular function called by the durable step that needs it; the step's checkpoint contains the API response, not the token.

Pseudocode (Lambda):

```python
_token = None
_expires_at = 0

def get_pulumi_token():
    global _token, _expires_at
    if _token and time.time() < _expires_at - 60:
        return _token
    aws_jwt = sts_get_caller_identity_oidc(audience="pulumi-cloud")
    resp = pulumi_api.exchange_oidc(aws_jwt)
    _token = resp["accessToken"]
    _expires_at = resp["expiresAt"]
    return _token
```

The 60-second margin prevents handing back a token that expires mid-call.

### 5.2 Runner-side token refresh

Each EC2 runner runs two systemd units installed by cloud-init:

- `pulumi-token-refresh.service` (driven by `pulumi-token-refresh.timer`, every 25 minutes): runs `refresh-token.py`, which performs the same STS-OIDC → Pulumi exchange using the instance profile, writes the result to `/etc/pulumi/agent.env` (mode 0600), then signals the agent (`systemctl reload pulumi-agent` or restart if reload unsupported).
- `pulumi-agent.service`: starts the Pulumi deployment agent, reads `/etc/pulumi/agent.env`, and depends on `pulumi-token-refresh.service`.

When `runnerAuthMode=pat`:

- A Pulumi PAT (created via `pulumiservice.AgentPoolToken`) is stored in SSM Parameter Store as a `SecureString`.
- The runner role is allowed `ssm:GetParameter` only on that parameter ARN.
- `refresh-token.py` is replaced with `bootstrap-token.py`, which fetches once at instance start and writes `/etc/pulumi/agent.env`. No periodic refresh.

## 6. Autoscaler — Durable Lambda

Runtime: Python 3.12, AWS Durable Execution SDK.

A single durable handler runs an indefinite poll loop. The whole loop is one durable execution; `wait()` suspends without compute charges.

Pseudocode:

```python
MAX_EXECUTION_SECONDS = 350 * 24 * 3600  # 350 days; safety margin under 1y limit

@durable_handler
def main(ctx, event):
    started_at = ctx.step("started_at", lambda: time.time())
    state = {"idle_since": None}
    while True:
        m = ctx.step("poll", lambda: pulumi_api.get_metadata(cfg.org))
        current = ctx.step("describe_asg", lambda: asg.get_desired(cfg.asg_name))
        next_desired, state = ctx.step(
            "decide", lambda: decide(state, m, current, cfg)
        )
        if next_desired != current:
            ctx.step("apply", lambda: asg.set_desired(cfg.asg_name, next_desired))
        ctx.step("emit", lambda: cw.put_metrics(m, current, next_desired, cfg))
        if time.time() - started_at > MAX_EXECUTION_SECONDS:
            ctx.continue_as_new()
            return
        ctx.wait(cfg.poll_interval_seconds)
```

### 6.1 Scale algorithm (`decide`)

`decide()` is a pure function. Inputs: prior `state`, latest queue metadata `m`, current ASG `desired`, config. Outputs: `next_desired`, updated `state`.

```
pending = m.notStarted + m.accepted

if pending > 0:
    next_desired = min(current_desired + 1, asgMaxSize)
    state.idle_since = None
elif m.running > 0:
    next_desired = current_desired             # hold; never shrink while running
    state.idle_since = None
else:  # pending + running == 0
    if state.idle_since is None:
        state.idle_since = now
        next_desired = current_desired
    elif now - state.idle_since >= cooldownSeconds:
        next_desired = warmFloor               # configurable, default 0
    else:
        next_desired = current_desired

next_desired = clamp(next_desired, asgMinSize, asgMaxSize)
```

This is the **coarse** scale-down model (agreed): we never shrink while any job is running or queued. Selective per-instance termination is deferred.

### 6.2 State recovery on cold start and 1-year boundary

State that persists across cycles is decomposed:

| state | where it lives | recovery strategy |
|---|---|---|
| current `desired` | ASG, queried each cycle via `DescribeAutoScalingGroups` | always authoritative live; nothing to recover |
| queue depths | Pulumi REST, polled each cycle | nothing to recover |
| `idle_since` | in-process variable in handler | recreated on first idle cycle; one extra cooldown window worst case |

On first invocation after stack creation, no state needs to be loaded. On the 1-year boundary, `continue_as_new()` spawns a successor execution; the successor starts the same way — fully fresh, observes ASG and queue, re-establishes `idle_since` naturally.

### 6.3 Triggering and watchdog

The Lambda has two entrypoints in the same package, distinguished by the event payload:

- `start` (default): the durable poll loop described above.
- `ensure_running`: a short, non-durable handler. Lists the function's active durable executions; if none are running, invokes the function asynchronously with `start`. Idempotent and cheap to run repeatedly.

Triggers:

- **First start**: `aws.lambda.Invocation` resource invokes the function with `ensure_running` payload on stack create / update. Re-runs of `pulumi up` are safe — `ensure_running` exits early if an execution is already active.
- **Watchdog**: an EventBridge schedule fires daily and invokes the function with `ensure_running`. Defends against catastrophic loss (Lambda function deletion + recreation, AWS-side incidents, bugs leaving the loop terminated).

### 6.4 Failure modes

| failure | handling |
|---|---|
| Pulumi API timeout / 5xx | step exception, durable retry per SDK default backoff; on persistent failure, log and continue with last known metadata for one cycle, then re-raise |
| OIDC token mint fails | step exception; durable retry; fail loud after retries exhausted |
| ASG `UpdateAutoScalingGroup` fails | log, continue; idempotent absolute set on next cycle |
| Lambda runtime crash | durable checkpoint replay |
| 1-year execution limit | `continue_as_new()` triggered before limit |
| Misconfigured org / pool | first poll fails fast, surfaces in CloudWatch logs and the `IdleSeconds` metric stalls (alarm-able) |

## 7. Launch Template + ASG

- AMI: Amazon Linux 2023 latest x86_64, looked up at preview time via `aws.ec2.getAmi`.
- Instance type: `instanceType` config.
- IAM: `runner-role` instance profile.
- User data (cloud-init `cloud-config`):
  1. install dependencies: `curl`, `python3`, `jq`, `awscli`
  2. download Pulumi deployment agent at `runnerAgentVersion`
  3. write systemd units: `pulumi-token-refresh.{service,timer}` and `pulumi-agent.service`
  4. `systemctl enable --now pulumi-token-refresh.timer pulumi-agent.service`
- Tags propagated to instances:
  - `pulumi:project`, `pulumi:stack`, `pulumi:org` (= cfg.pulumiOrg), `pool:<agentPoolName>`
- ASG:
  - `min_size = asgMinSize`, `max_size = asgMaxSize`, `desired_capacity = asgMinSize` initial.
  - No scaling policies. `desired_capacity` is owned exclusively by the Lambda.
  - `default_termination_policy = OldestInstance` (acceptable under coarse scale-down).
  - No load balancer attached. No external health check beyond EC2 instance health.

## 8. Observability

CloudWatch log group `/aws/lambda/<stack>-autoscaler`, retention `logRetentionDays`.

Custom metrics, namespace `PulumiAutoscaler`, dimensions: `Stack`, `PulumiOrg`, `AgentPool`:

- `QueueNotStarted`, `QueueAccepted`, `QueueRunning`, `QueueTotal`
- `DesiredCount`, `ActualCount`
- `IdleSeconds` (0 if idle timer not set, else `now - idle_since`)

Pulumi stack outputs:

- `asgName`, `agentPoolName`, `autoscalerFunctionName`, `logGroupName`, `runnerRoleArn`, `autoscalerRoleArn`.

## 9. Repository layout

```
__main__.py                          # Pulumi program; orchestrates components
components/
  __init__.py
  network.py                         # resolve vpc_id / subnet_ids, default-VPC fallback
  iam.py                             # roles, OIDC trust, instance profile
  pulumi_cloud.py                    # pulumi-pulumiservice resources (org OIDC, pool, optional PAT)
  runner_asg.py                      # launch template + ASG
  autoscaler.py                      # Lambda packaging + invocation + watchdog
autoscaler/
  handler.py                         # durable handler entrypoint
  decide.py                          # pure scale algorithm
  pulumi_api.py                      # REST client for /deployments/metadata
  oidc.py                            # STS → Pulumi token exchange + cache
  asg.py                             # AWS SDK helpers
  metrics.py                         # CloudWatch put_metric_data helpers
  tests/
    __init__.py
    test_decide.py                   # table tests for scale algorithm
runner/
  cloud-init.yaml.tpl
  systemd/
    pulumi-token-refresh.service
    pulumi-token-refresh.timer
    pulumi-agent.service
  scripts/
    refresh-token.py                 # OIDC mode
    bootstrap-token.py               # PAT mode
docs/superpowers/specs/2026-05-06-aws-deployments-autoscaling-design.md
README.md
```

## 10. Testing

- **Unit**: `decide()` is pure; table tests cover scale-up, hold, cooldown start, cooldown expiry, max-size cap, warmFloor behavior, transitions across boundaries.
- **Static**: `pulumi preview` validates resource graph and types.
- **Integration (manual, dev stack)**:
  1. `pulumi up` to deploy.
  2. Trigger queue load by submitting deployments to the `cmwr-pool` agent pool.
  3. Observe ASG scale-up via CloudWatch metrics and `aws autoscaling describe-auto-scaling-groups`.
  4. Drain queue, wait `cooldownSeconds`, observe scale-down to `warmFloor`.
  5. Verify token rotation: tail `pulumi-token-refresh.service` logs on a runner.

## 11. Open implementation questions (resolve during build)

- Exact name of the AWS Durable Execution SDK primitive equivalent to "continue as new"; if the primitive does not exist, replace with explicit `terminate + start_new_execution` from outside (watchdog).
- Whether the Pulumi deployment agent natively reloads tokens via `systemctl reload`, or if a full restart is required on rotation. If restart-only, accept brief interruption every 25 minutes; alternative is to rotate just before expiry instead of every 25 minutes.
- Pulumi OIDC endpoint and request shape for token exchange — confirm against current Pulumi Cloud REST docs at implementation time.
