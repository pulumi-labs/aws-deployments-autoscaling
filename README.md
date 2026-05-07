# aws-deployments-autoscaling

Autoscale an AWS Auto Scaling Group of Pulumi Customer-Managed Workflow Runners
based on the deployment queue depth reported by the Pulumi Cloud REST API.

## Highlights

- **Scale to zero.** When the queue is fully drained for `cooldownSeconds`, the ASG drops to `warmFloor` (default 0). No idle EC2 spend.
- **Short-lived credentials for the autoscaler.** The Lambda authenticates to Pulumi Cloud via AWS STS `GetWebIdentityToken` outbound web identity federation. No long-lived Pulumi PAT in the autoscaler runtime.
- **Short-lived runner credentials via OIDC.** Runners mint AWS STS web identity JWTs to a local file; the agent exchanges them with Pulumi Cloud for short-lived RUNNER tokens, rotating on expiry. Auditable per-exchange in Pulumi audit log. (Toggle to long-lived PAT-in-SSM via `runnerAuthMode=pat`.)
- **Durable Lambda poll loop.** `wait()` between polls suspends the function with no compute charge — cheap to poll continuously.
- **Optional CloudWatch dashboard.** `enableDashboard=true` creates a single dashboard combining queue depth, capacity decisions, ASG lifecycle, and idle timer.

## What this stack provisions

- An AWS Auto Scaling Group of EC2 runners (Amazon Linux 2023, cloud-init based)
- A durable AWS Lambda autoscaler that polls Pulumi Cloud and adjusts ASG `desired_capacity`
- A Pulumi agent pool the runners join
- A Pulumi org OIDC issuer trusting AWS STS so the Lambda mints tokens via outbound web identity federation (no long-lived secrets in the autoscaler)
- A SecureString SSM Parameter holding the agent pool's runner PAT (long-lived; consumed only by EC2 runners)
- CloudWatch logs, custom metrics, optional dashboard

## Architecture

```mermaid
flowchart LR
  subgraph PC["Pulumi Cloud (org: demo)"]
    OIDC[OIDC Issuer trust<br/>AWS STS]
    POOL[Agent Pool<br/>cmwr-pool]
    QUEUE[(Deployment queue)]
  end

  subgraph AWS["AWS account (eu-central-1)"]
    direction TB
    LAMBDA[Durable Lambda<br/>autoscaler]
    LAMBDAROLE[IAM role<br/>autoscaler-role]
    ASG[Auto Scaling Group<br/>min=0, max=5]
    LT[Launch Template<br/>AL2023, gp3 50GiB]
    RUNNERROLE[IAM role<br/>runner-role]
    SSM[(SSM SecureString<br/>pool PAT)]
    CW[CloudWatch<br/>metrics + dashboard]
    subgraph EC2[EC2 runners]
      R1[CMWR agent<br/>+ docker]
    end
  end

  LAMBDA -- "polls /deployments/metadata" --> QUEUE
  LAMBDA -- "set_desired_capacity" --> ASG
  LAMBDA -- "PutMetricData" --> CW
  ASG --> LT --> EC2
  R1 -- "claim & run jobs" --> POOL
  R1 -- "GetParameter at boot" --> SSM
  LAMBDAROLE -. "trusts AWS STS<br/>via Pulumi org OIDC" .- OIDC
  RUNNERROLE -. "ssm:GetParameter" .- SSM
```

## OIDC outbound token exchange (Lambda → Pulumi Cloud)

```mermaid
sequenceDiagram
  participant L as Lambda<br/>(autoscaler-role)
  participant STS as AWS STS
  participant PC as Pulumi Cloud
  L->>STS: GetWebIdentityToken<br/>Audience=urn:pulumi:org:demo<br/>SigningAlgorithm=RS256
  STS-->>L: signed JWT (iss=tokens.sts.global.api.aws, sub=role ARN)
  L->>PC: POST /api/oauth/token<br/>grant_type=token-exchange<br/>subject_token=JWT<br/>requested_token_type=organization
  PC->>PC: verify JWT against trusted OIDC issuer<br/>match policy rules
  PC-->>L: {access_token: "pul-...", expires_in: ...}
  L->>PC: GET /api/orgs/demo/deployments/metadata<br/>Authorization: token pul-...
  PC-->>L: {deploymentCounts: {notStarted, accepted, running, ...}}
```

The token cache is in process memory, refreshed only when within 60s of expiry. It is intentionally NOT a durable step (durable steps checkpoint return values; a cached token in a checkpoint would be replayed long after expiry).

## Durable Lambda execution loop

```mermaid
stateDiagram-v2
  [*] --> StartedAt: durable_execution begins
  StartedAt --> Poll
  Poll: ctx.step("poll")<br/>GET /deployments/metadata
  Poll --> DescribeAsg
  DescribeAsg: ctx.step("describe_asg")<br/>aws autoscaling DescribeAutoScalingGroups
  DescribeAsg --> Decide
  Decide: ctx.step("decide")<br/>pure pending/running/idle algorithm
  Decide --> ApplyOrSkip
  ApplyOrSkip: if next_desired != current
  ApplyOrSkip --> Apply: changed
  ApplyOrSkip --> Emit: unchanged
  Apply: ctx.step("apply")<br/>SetDesiredCapacity
  Apply --> Emit
  Emit: ctx.step("emit")<br/>CloudWatch PutMetricData
  Emit --> Wait
  Wait: ctx.wait(pollIntervalSeconds)<br/>Lambda suspends, no compute charge
  Wait --> Poll
  note right of Wait
    Each ctx.step is checkpointed.
    Replay returns saved results without re-executing.
    Token mint is NOT a step (would cache an expired token).
  end note
```

## Runner bootstrap

```mermaid
sequenceDiagram
  participant ASG
  participant EC2 as EC2 instance<br/>(runner-role profile)
  participant CI as cloud-init
  participant SSM
  participant Agent as customer-managed-workflow-agent
  participant PC as Pulumi Cloud
  ASG->>EC2: launch from template (AL2023, gp3 50GiB)
  EC2->>CI: run user-data
  CI->>CI: dnf install docker, enable & start docker
  CI->>CI: install agent (HOME=/root sh install.sh --version 2.1.1)
  CI->>SSM: aws ssm get-parameter --with-decryption<br/>(/dev/pulumi-agent-pool-token)
  SSM-->>CI: PAT
  CI->>EC2: write /etc/pulumi/agent.env<br/>PULUMI_AGENT_TOKEN=pul-...
  CI->>Agent: systemctl enable --now pulumi-agent.service
  loop every poll cycle
    Agent->>PC: POST workflow-jobs/next
    PC-->>Agent: deployment job (or "no work")
    Agent->>Agent: docker run executor → pulumi up
    Agent->>PC: report status
  end
```

## Configuration

All config keys are optional with sane defaults. Override via `pulumi config set aws-deployments-autoscaling:<key> <value>`:

| key | default | meaning |
|---|---|---|
| `pulumiOrg` | `demo` | Pulumi org name |
| `agentPoolName` | `cmwr-pool` | name for the new agent pool |
| `pollIntervalSeconds` | `60` | poll cadence |
| `cooldownSeconds` | `600` | idle time before scaling down |
| `warmFloor` | `0` | desired count after cooldown |
| `asgMinSize` | `0` | ASG hard minimum |
| `asgMaxSize` | `5` | ASG hard maximum |
| `instanceType` | `t3.medium` | EC2 instance type |
| `vpcId` | (default VPC) | existing VPC id |
| `subnetIds` | (default VPC subnets) | existing subnets |
| `runnerAuthMode` | `oidc` | `oidc` (AWS STS web identity JWT, agent rotates Pulumi token automatically — recommended) or `pat` (long-lived agent pool token in SSM) |
| `runnerAgentVersion` | `latest` | Pulumi customer-managed-workflow-agent version (`2.1.1` recommended; v2.2+ adds Insights polling that may 404 on unenabled orgs) |
| `runnerRootVolumeSizeGb` | `50` | EC2 runner root EBS volume size (gp3) |
| `logRetentionDays` | `14` | CloudWatch retention |
| `enableDashboard` | `false` | create CloudWatch dashboard combining custom + ASG metrics |

## Prerequisites

### 1. Enable AWS outbound web identity federation (account-wide)

This stack uses AWS STS `GetWebIdentityToken` for the Lambda's auth to Pulumi Cloud. The feature is off by default and must be enabled once per account:

```bash
aws iam enable-outbound-web-identity-federation
```

The response includes the account-specific OIDC issuer URL (e.g. `https://<uuid>.tokens.sts.global.api.aws`). The Pulumi program reads this URL automatically via `iam:GetOutboundWebIdentityFederationInfo` at preview time — no Pulumi config required.

To inspect:

```bash
aws iam get-outbound-web-identity-federation-info
```

`pulumi-aws` does not yet expose a resource for this account-level feature, so this remains a manual one-time step. References:

- [AWS outbound identity federation overview](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_providers_outbound.html)
- [Getting started](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_providers_outbound_getting_started.html)
- [`GetOutboundWebIdentityFederationInfo` API](https://docs.aws.amazon.com/IAM/latest/APIReference/API_GetOutboundWebIdentityFederationInfo.html)

### 2. Region with Lambda durable functions support

The autoscaler is a Lambda durable function. The feature is currently available only in [limited regions](https://builder.aws.com/build/capabilities). Setting `aws:region` to an unsupported region fails at `pulumi up` with a clear error from the AWS API.

### 3. Pulumi Cloud + tooling

- Pulumi Cloud organization with permission to register OIDC issuers and create agent pools.
- `pulumi`, `uv`, and AWS credentials configured locally.

## Deploying

```bash
uv sync
pulumi config set aws:region eu-central-1
pulumi config set aws-deployments-autoscaling:pulumiOrg demo
pulumi up
```

## Design and plan

- Spec: `docs/superpowers/specs/2026-05-06-aws-deployments-autoscaling-design.md`
- Plan: `docs/superpowers/plans/2026-05-06-aws-deployments-autoscaling.md`

## Design notes and follow-ups

### Runner token: SSM SecureString today, ESC tomorrow?

The agent pool's runner PAT is stored in **SSM Parameter Store (SecureString)** and the runner reads it once at boot via `aws ssm get-parameter --with-decryption`. This is the simplest cloud-native pattern: the EC2 instance profile already has IAM, no extra credentials to bootstrap.

A natural alternative is **Pulumi ESC** (Environments, Secrets, Configuration). ESC could hold the same secret with rotation, audit, and shared environments. The runner would access it via:

```bash
pulumi env open <env> --format shell --value PULUMI_AGENT_TOKEN
```

The catch is access to ESC itself: `pulumi env open` needs a Pulumi access token, which is exactly what we're trying to fetch. There are two ways out:

1. **OIDC into ESC.** Configure ESC with the same AWS-as-OIDC issuer the Lambda already uses. The runner instance role then mints an STS web identity JWT, exchanges it for a Pulumi token via `/api/oauth/token`, and uses that to open the ESC env. This eliminates the SSM SecureString entirely — same OIDC pattern end-to-end — at the cost of more boot-time logic and a second OIDC trust binding for the runner role.
2. **ESC referencing the SSM value.** ESC environment definition pulls from `aws.secrets.SsmParameter` or similar. This adds an indirection without removing SSM from the picture.

For v1, **SSM SecureString is the better choice**: one read at boot, IAM-scoped, no extra Pulumi auth dance on the runner. Migration to OIDC-into-ESC is straightforward later: add a small wrapper that mints the Pulumi token via STS+exchange (we already do this in the Lambda), then `pulumi env open`. Reuse `autoscaler/oidc.py` and `autoscaler/pulumi_api.py` as the runtime.

### CMWR install: cloud-init now, golden AMI later

The runner currently installs the Customer-Managed Workflow Agent + Docker via cloud-init on every fresh launch. This is great for fast iteration on agent versions and configuration but is **not optimal for production**:

- Each launch pulls ~125 MiB of agent tarball plus Docker package set from the public internet.
- Behind a NAT gateway this is per-instance NAT data-transfer cost, every scale-up.
- Boot time before the agent is ready to claim a job is ~60-90s, dominated by `dnf install docker` and the agent download.

For mid-to-long term, **bake a golden AMI** with:

- Amazon Linux 2023 base
- Docker installed and enabled
- `customer-managed-workflow-agent` binary at a known path
- All systemd units pre-installed
- Docker pre-pulled deployment-executor images

The launch template references the golden AMI; cloud-init shrinks to writing `/etc/pulumi/agent.config` + fetching the SSM token + `systemctl enable --now pulumi-agent`. Boot to ready drops to ~15-30s, NAT data transfer ~near zero.

Recommended tooling: [packer-pulumi-image-builder](https://github.com/pulumi/packer) or `aws.imagebuilder.*` resources in Pulumi to keep the AMI build in IaC.

## Known v1 limitations

- 1-year durable execution boundary not handled. After 1 year, the autoscaler stops; manual `pulumi up` re-invokes it. A daily watchdog is documented in the spec but deferred.
- Scale-down is coarse: never shrinks while any deployment is running or queued. Selective per-instance termination via instance scale-in protection is deferred.
- Re-running `pulumi up` always invokes a fresh durable execution; old executions don't terminate. Use `aws lambda stop-durable-execution` to clean up duplicates, or wait for them to crash.
