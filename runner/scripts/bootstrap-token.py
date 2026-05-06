#!/usr/bin/env python3
"""PAT-mode bootstrap: fetch the agent pool PAT from SSM once at boot."""

from __future__ import annotations

import json
import os
import subprocess
import sys


CONFIG_PATH = "/etc/pulumi/agent.config"
ENV_PATH = "/etc/pulumi/agent.env"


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


def get_pat(parameter: str) -> str:
    out = subprocess.check_output([
        "aws", "ssm", "get-parameter",
        "--name", parameter,
        "--with-decryption",
        "--output", "json",
    ])
    return json.loads(out)["Parameter"]["Value"]


def main() -> int:
    cfg = load_config()
    parameter = cfg["PULUMI_PAT_SSM_PARAMETER"]
    token = get_pat(parameter)
    tmp = ENV_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"PULUMI_ACCESS_TOKEN={token}\n")
    os.replace(tmp, ENV_PATH)
    return 0


if __name__ == "__main__":
    sys.exit(main())
