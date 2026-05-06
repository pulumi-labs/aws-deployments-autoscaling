"""Pulumi Cloud REST client used by the autoscaler Lambda.

Endpoints used:
- POST /api/oidc/token  -- exchange AWS STS OIDC JWT for a Pulumi access token
- GET  /api/orgs/{org}/deployments/metadata  -- queue depth metadata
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
