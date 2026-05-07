"""Pulumi Cloud configuration: org OIDC trust + agent pool.

Trusts AWS STS as an OIDC issuer for the configured Pulumi org so the
autoscaler Lambda can mint short-lived Pulumi tokens via outbound web
identity federation. The agent pool's auto-generated `token_value` is
used by the EC2 runners (long-lived PAT, fetched from SSM at boot).
"""

from __future__ import annotations

from dataclasses import dataclass

import boto3
import pulumi
import pulumi_pulumiservice as ps


@dataclass(frozen=True)
class PulumiCloud:
    agent_pool_id: pulumi.Output[str]
    pat_secret: pulumi.Output[str]


def _extract_pool_id(resource_id: str) -> str:
    """Workaround: pulumi-pulumiservice exposes the pool's UUID under output
    key `agentPoolID` (capital D); SDK getter looks for `agentPoolId`, so
    `pool.agent_pool_id` resolves to None. Pool's primary id is
    `<org>/<name>/<uuid>` — last segment is the UUID.
    """
    return resource_id.split("/")[-1]


def _aws_outbound_oidc_issuer_url() -> str:
    """Fetch the account-specific outbound OIDC issuer URL.

    The URL is generated when outbound federation is enabled. We do not
    auto-enable here — that is an account-level setting requiring explicit
    operator intent. If disabled, fail with a clear remediation hint.
    pulumi-aws does not expose this resource yet.
    """
    info = boto3.client("iam").get_outbound_web_identity_federation_info()
    if not info.get("JwtVendingEnabled"):
        raise RuntimeError(
            "AWS outbound web identity federation is disabled. Enable it first: "
            "`aws iam enable-outbound-web-identity-federation`"
        )
    return info["IssuerIdentifier"]


def build(
    *,
    org: str,
    agent_pool_name: str,
    autoscaler_role_arn: pulumi.Output[str],
    runner_role_arn: pulumi.Output[str] | None = None,
) -> PulumiCloud:
    pool = ps.AgentPool(
        agent_pool_name,
        organization_name=org,
        name=agent_pool_name,
        description="Managed by aws-deployments-autoscaling",
    )
    pool_id = pool.id.apply(_extract_pool_id)

    policies = [
        ps.AuthPolicyDefinitionArgs(
            decision=ps.AuthPolicyDecision.ALLOW,
            token_type=ps.AuthPolicyTokenType.ORGANIZATION,
            authorized_permissions=[ps.AuthPolicyPermissionLevel.STANDARD],
            rules={"sub": autoscaler_role_arn},
        ),
    ]
    if runner_role_arn is not None:
        # Agent exchanges its OIDC JWT for a RUNNER-scoped Pulumi token bound
        # to the specific agent pool. Policy must authorise the runner role
        # as `sub` and the pool ID as `runnerID`.
        policies.append(ps.AuthPolicyDefinitionArgs(
            decision=ps.AuthPolicyDecision.ALLOW,
            token_type=ps.AuthPolicyTokenType.RUNNER,
            runner_id=pool_id,
            rules={"sub": runner_role_arn},
        ))

    ps.OidcIssuer(
        f"{org}-aws-sts",
        organization=org,
        name="aws-sts",
        url=_aws_outbound_oidc_issuer_url(),
        policies=policies,
        # Pulumi auto-fetches thumbprints on initial register; subsequent
        # updates must keep at least one. Ignore in our state.
        opts=pulumi.ResourceOptions(ignore_changes=["thumbprints"]),
    )

    return PulumiCloud(agent_pool_id=pool_id, pat_secret=pool.token_value)
