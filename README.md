# aws-deployments-autoscaling

Autoscale an AWS Auto Scaling Group of Pulumi Customer-Managed Workflow Runners
based on the deployment queue depth reported by the Pulumi Cloud REST API.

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
| `runnerAgentVersion` | `latest` | Pulumi customer-managed-workflow-agent version (`2.1.1` recommended; v2.2+ adds Insights polling that may 404 on unenabled orgs) |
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

## Known v1 limitations

- 1-year durable execution boundary not handled. After 1 year, the autoscaler stops; manual `pulumi up` re-invokes it. A daily watchdog is documented in the spec but deferred.
- Scale-down is coarse: never shrinks while any deployment is running or queued. Selective per-instance termination via instance scale-in protection is deferred.
- Re-running `pulumi up` always invokes a fresh durable execution; old executions don't terminate. Use `aws lambda stop-durable-execution` to clean up duplicates, or wait for them to crash.
