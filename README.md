# aws-deployments-autoscaling

Autoscale an AWS Auto Scaling Group of Pulumi Customer-Managed Workflow Runners
based on the deployment queue depth reported by the Pulumi Cloud REST API.

## What this stack provisions

- An AWS Auto Scaling Group of EC2 runners (Amazon Linux 2023, cloud-init based)
- A durable AWS Lambda autoscaler that polls Pulumi Cloud and adjusts ASG `desired_capacity`
- IAM roles with AWS STS `GetWebIdentityToken` for outbound OIDC federation to Pulumi Cloud (no long-lived secrets in the OIDC mode)
- A Pulumi agent pool that the runners join
- A Pulumi org OIDC issuer trusting AWS STS
- CloudWatch logs and custom metrics

## Configuration

All config keys are optional with sane defaults. Override via `pulumi config set aws-deployments-autoscaling:<key> <value>`:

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

## Prerequisites

### 1. Enable AWS outbound web identity federation (account-wide)

This stack uses AWS STS `GetWebIdentityToken` to mint OIDC JWTs that Pulumi Cloud verifies. The feature is off by default and must be enabled once per account:

```bash
aws iam enable-outbound-web-identity-federation
```

The response includes the account-specific OIDC issuer URL (e.g. `https://<uuid>.tokens.sts.global.api.aws`). The Pulumi program reads this URL automatically via `iam:GetOutboundWebIdentityFederationInfo` at preview time, so no Pulumi config is required.

If you ever need to inspect or change it:

```bash
aws iam get-outbound-web-identity-federation-info
```

`pulumi-aws` does not yet expose a resource for this account-level feature (too new), so this remains a manual one-time step. References:

- [AWS outbound identity federation overview](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_providers_outbound.html)
- [Getting started](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_providers_outbound_getting_started.html)
- [`GetOutboundWebIdentityFederationInfo` API](https://docs.aws.amazon.com/IAM/latest/APIReference/API_GetOutboundWebIdentityFederationInfo.html)

### 2. Region with Lambda durable functions support

The autoscaler is a Lambda durable function. The feature is currently available only in [limited regions](https://builder.aws.com/build/capabilities), including `us-east-2`. Setting `aws:region` to an unsupported region will fail at `pulumi up` with a clear error from the AWS API.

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
- The Pulumi org OIDC issuer URL (`https://oidc.amazonaws.com`) is a best-current-guess; verify against AWS outbound OIDC documentation if token verification fails.
