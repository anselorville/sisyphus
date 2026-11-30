#!/usr/bin/env python3
"""Where Sisyphus's ports come from -- shared by scripts/doctor.py and scripts/status.py.

The values live in scripts/ports.env (the table and the reasons are in
docs/ports.md); scripts/ports.sh reads the same file for the shell scripts.
Three ports can be overridden for one machine in .env or for one command in
the environment:

    environment variable  >  .env  >  scripts/ports.env

    python3 scripts/ports.py      # print what applies right now
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Start-up order, which is also the order scripts list them in.
SERVICES = ("sidecar", "gateway", "backend", "frontend")

# service -> environment variable that names its port.
VARIABLES = {
    "backend": "WEBRTC_PORT",
    "sidecar": "AGENT_RUNTIME_PORT",
    "gateway": "MODEL_GATEWAY_PORT",
    "frontend": "FRONTEND_PORT",
}

# Services whose port is pinned by other config (client/vite.config.ts and the
# Tauri devUrl). An override would only desynchronise the scripts from the real
# listener, so they ignore the environment and .env.
FIXED = frozenset({"frontend"})

LOGS = {
    "sidecar": "/tmp/sisyphus-sidecar.log",
    "gateway": "/tmp/sisyphus-gateway.log",
    "backend": "/tmp/sisyphus-backend.log",
    "frontend": "/tmp/sisyphus-frontend.log",
}


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines of a dotenv-style file; comments and blanks skipped.

    A trailing ``  # comment`` (whitespace before the ``#``) is dropped, the
    same way python-dotenv treats unquoted values, so ports.env can carry
    explanations next to each port.
    """
    values: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                value = re.split(r"\s+#", value, maxsplit=1)[0]
                values[key.strip()] = value.strip().strip("'\"")
    return values


def defaults(repo_root: Path = REPO_ROOT) -> dict[str, str]:
    return read_env_file(repo_root / "scripts" / "ports.env")


def markers(repo_root: Path = REPO_ROOT) -> dict[str, str]:
    """service -> the part of its command line that names it (MARK_* in ports.env)."""
    values = defaults(repo_root)
    return {service: values[f"MARK_{service.upper()}"] for service in SERVICES}


def is_owned(service: str, command: str, repo_root: Path = REPO_ROOT) -> bool:
    """Whether `command` is this checkout's `service`.

    The marker must appear, and a configurable service must also run from this
    checkout. The path is matched with its trailing slash, so ".../sisyphus/"
    does not claim ".../sisyphus-voice/". The fixed frontend port is reclaimed
    from any vite process, as scripts/start.sh has always done.
    """
    if markers(repo_root)[service] not in command:
        return False
    return service in FIXED or f"{repo_root}{os.sep}" in command


def resolve_ports(repo_root: Path = REPO_ROOT, environ: dict[str, str] | None = None) -> dict[str, int]:
    """service -> port, after applying the overrides described in the module doc."""
    environ = os.environ if environ is None else environ
    fixed_defaults = defaults(repo_root)
    local = read_env_file(repo_root / ".env")
    ports: dict[str, int] = {}
    for service in SERVICES:
        variable = VARIABLES[service]
        raw = fixed_defaults.get(variable, "")
        if service not in FIXED:
            raw = environ.get(variable, "").strip() or local.get(variable, "").strip() or raw
        try:
            ports[service] = int(raw)
        except ValueError:
            raise SystemExit(f"{variable} must be an integer, got {raw!r} (check .env and scripts/ports.env)") from None
    return ports


def main() -> int:
    for service, port in resolve_ports().items():
        print(f"{VARIABLES[service]}={port}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
