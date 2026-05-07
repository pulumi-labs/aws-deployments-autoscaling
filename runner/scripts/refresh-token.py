#!/usr/bin/env python3
"""Refresh /etc/pulumi/oidc.jwt with a fresh AWS STS web identity JWT.

The customer-managed-workflow-agent is configured with
PULUMI_AGENT_OIDC_TOKEN_FILE pointing at this file. The agent performs
the Pulumi OAuth2 exchange itself and caches the resulting Pulumi access
token until expiry; our only job is to keep the JWT fresh on disk.

Run by systemd timer every 30 minutes; JWT TTL = 3600s gives a
comfortable overlap window so the agent can never read a stale value.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys


CONFIG_PATH = "/etc/pulumi/agent.config"
OUT_PATH = "/etc/pulumi/oidc.jwt"
DURATION_SECONDS = 3600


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


def main() -> int:
    cfg = load_config()
    org = cfg["PULUMI_ORG"]
    audience = f"urn:pulumi:org:{org}"
    out = subprocess.check_output([
        "aws", "sts", "get-web-identity-token",
        "--audience", audience,
        "--signing-algorithm", "RS256",
        "--duration-seconds", str(DURATION_SECONDS),
        "--output", "json",
    ])
    jwt = json.loads(out)["WebIdentityToken"]
    tmp = OUT_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(jwt)
    os.replace(tmp, OUT_PATH)
    return 0


if __name__ == "__main__":
    sys.exit(main())
