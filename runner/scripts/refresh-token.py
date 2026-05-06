#!/usr/bin/env python3
"""Refresh /etc/pulumi/agent.env from AWS STS GetWebIdentityToken + Pulumi exchange.

Run periodically by systemd timer. The instance profile authorises the
sts:GetWebIdentityToken call. The resulting JWT is exchanged with
Pulumi Cloud's OAuth2 token endpoint for a short-lived access token.
The agent reads the token via PULUMI_AGENT_TOKEN env var.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request


CONFIG_PATH = "/etc/pulumi/agent.config"
ENV_PATH = "/etc/pulumi/agent.env"

PULUMI_API_BASE = "https://api.pulumi.com"
GRANT_TYPE = "urn:ietf:params:oauth:grant-type:token-exchange"
SUBJECT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:id_token"
REQUESTED_TOKEN_TYPE = "urn:pulumi:token-type:access_token:organization"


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


def get_aws_jwt(audience: str) -> str:
    out = subprocess.check_output([
        "aws", "sts", "get-web-identity-token",
        "--audience", audience,
        "--signing-algorithm", "RS256",
        "--output", "json",
    ])
    return json.loads(out)["WebIdentityToken"]


def exchange_for_pulumi(aws_jwt: str, audience: str) -> str:
    body = {
        "audience": audience,
        "grant_type": GRANT_TYPE,
        "subject_token_type": SUBJECT_TOKEN_TYPE,
        "requested_token_type": REQUESTED_TOKEN_TYPE,
        "subject_token": aws_jwt,
    }
    req = urllib.request.Request(
        f"{PULUMI_API_BASE}/api/oauth/token",
        method="POST",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.load(resp)["access_token"]


def main() -> int:
    cfg = load_config()
    org = cfg["PULUMI_ORG"]
    audience = f"urn:pulumi:org:{org}"
    aws_jwt = get_aws_jwt(audience)
    token = exchange_for_pulumi(aws_jwt, audience)
    tmp = ENV_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"PULUMI_AGENT_TOKEN={token}\n")
    os.replace(tmp, ENV_PATH)
    return 0


if __name__ == "__main__":
    sys.exit(main())
