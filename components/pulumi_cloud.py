"""Pulumi Cloud configuration: org OIDC trust + agent pool.

Trusts AWS STS as an OIDC issuer for the configured Pulumi org. Creates
the agent pool the runners will join. The pool's `token_value` (a secret
output of `AgentPool`) is what the runner uses in `pat` mode.
"""

from __future__ import annotations

from dataclasses import dataclass

import boto3
import pulumi
import pulumi_pulumiservice as ps


@dataclass(frozen=True)
class PulumiCloud:
    agent_pool_id: pulumi.Output[str]
    pat_secret: pulumi.Output[str] | None  # AgentPool.token_value when pat mode requested


def _extract_pool_id(resource_id: str) -> str:
    """Workaround: pulumi-pulumiservice exposes the pool's UUID under output
    key `agentPoolID` (capital D), but the SDK getter looks for `agentPoolId`,
    so `pool.agent_pool_id` resolves to None. The resource's primary id is
    `<org>/<name>/<uuid>` — last segment is the UUID we need.
    """
    return resource_id.split("/")[-1]


def _aws_outbound_oidc_issuer_url() -> str:
    """Fetch the account-specific outbound OIDC issuer URL.

    The URL is generated when outbound federation is enabled. We do not
    auto-enable here — that is an account-level setting requiring explicit
    operator intent. If disabled, fail with a clear remediation hint.
    pulumi-aws does not expose this resource yet (feature is brand new).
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
    runner_role_arn: pulumi.Output[str],
    runner_auth_mode: str,
) -> PulumiCloud:
    ps.OidcIssuer(
        f"{org}-aws-sts",
        organization=org,
        name="aws-sts",
        url=_aws_outbound_oidc_issuer_url(),
        policies=[
            ps.AuthPolicyDefinitionArgs(
                decision=ps.AuthPolicyDecision.ALLOW,
                token_type=ps.AuthPolicyTokenType.ORGANIZATION,
                authorized_permissions=[ps.AuthPolicyPermissionLevel.STANDARD],
                rules={"sub": autoscaler_role_arn},
            ),
            ps.AuthPolicyDefinitionArgs(
                decision=ps.AuthPolicyDecision.ALLOW,
                token_type=ps.AuthPolicyTokenType.ORGANIZATION,
                authorized_permissions=[ps.AuthPolicyPermissionLevel.STANDARD],
                rules={"sub": runner_role_arn},
            ),
        ],
    )

    pool = ps.AgentPool(
        agent_pool_name,
        organization_name=org,
        name=agent_pool_name,
        description="Managed by aws-deployments-autoscaling",
    )

    pat_secret = pool.token_value if runner_auth_mode == "pat" else None
    return PulumiCloud(
        agent_pool_id=pool.id.apply(_extract_pool_id),
        pat_secret=pat_secret,
    )
