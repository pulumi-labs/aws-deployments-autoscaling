"""Pulumi Cloud configuration: org OIDC trust + agent pool.

Trusts AWS STS as an OIDC issuer for the configured Pulumi org. Creates
the agent pool the runners will join. The pool's `token_value` (a secret
output of `AgentPool`) is what the runner uses in `pat` mode.
"""

from __future__ import annotations

from dataclasses import dataclass

import pulumi
import pulumi_pulumiservice as ps


@dataclass(frozen=True)
class PulumiCloud:
    agent_pool_id: pulumi.Output[str]
    pat_secret: pulumi.Output[str] | None  # AgentPool.token_value when pat mode requested


_AWS_STS_OIDC_ISSUER_URL = "https://oidc.amazonaws.com"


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
        url=_AWS_STS_OIDC_ISSUER_URL,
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
    return PulumiCloud(agent_pool_id=pool.agent_pool_id, pat_secret=pat_secret)
