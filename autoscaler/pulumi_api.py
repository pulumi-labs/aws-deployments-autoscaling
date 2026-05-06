"""Pulumi Cloud REST client used by the autoscaler Lambda.

Endpoints used:
- POST /api/oauth/token  -- OAuth2 token exchange: AWS STS JWT -> Pulumi access token
- GET  /api/orgs/{org}/deployments/metadata  -- queue depth metadata
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import requests

from autoscaler.decide import QueueMetrics


PULUMI_API_BASE = "https://api.pulumi.com"
TIMEOUT_SECONDS = 10

GRANT_TYPE_TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
SUBJECT_TOKEN_TYPE_ID_TOKEN = "urn:ietf:params:oauth:token-type:id_token"
REQUESTED_TOKEN_TYPE_ORG = "urn:pulumi:token-type:access_token:organization"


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


def org_audience(org: str) -> str:
    """Audience URN expected by Pulumi Cloud OAuth2 token exchange."""
    return f"urn:pulumi:org:{org}"


def exchange_oidc(aws_jwt: str, org: str) -> tuple[str, float]:
    """Exchange an AWS STS web identity JWT for a Pulumi access token.

    Returns (access_token, expires_at_epoch_seconds).
    """
    resp = requests.post(
        f"{PULUMI_API_BASE}/api/oauth/token",
        json={
            "audience": org_audience(org),
            "grant_type": GRANT_TYPE_TOKEN_EXCHANGE,
            "subject_token_type": SUBJECT_TOKEN_TYPE_ID_TOKEN,
            "requested_token_type": REQUESTED_TOKEN_TYPE_ORG,
            "subject_token": aws_jwt,
        },
        timeout=TIMEOUT_SECONDS,
    )
    resp.raise_for_status()
    body = resp.json()
    expires_in = int(body.get("expires_in", 3600))
    return body["access_token"], time.time() + expires_in


def get_metadata(org: str, token: str) -> DeploymentsMetadata:
    resp = requests.get(
        f"{PULUMI_API_BASE}/api/orgs/{org}/deployments/metadata",
        headers={"Authorization": f"token {token}"},
        timeout=TIMEOUT_SECONDS,
    )
    resp.raise_for_status()
    body = resp.json()
    counts = body["deploymentCounts"]
    return DeploymentsMetadata(
        not_started=int(counts["notStarted"]),
        accepted=int(counts["accepted"]),
        running=int(counts["running"]),
        failed=int(counts["failed"]),
        succeeded=int(counts["succeeded"]),
        skipped=int(counts["skipped"]),
        total=int(counts["total"]),
    )
