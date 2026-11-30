#!/usr/bin/env python3
"""One screen for every Sisyphus service: port, process, health, staleness.

Answers the questions that used to take a pile of lsof / ps / curl calls:

  - is each service up on its fixed port, and is the listener really ours?
  - is something else holding one of our ports (another project, say)?
  - is one of ours running on an OLD port (left over from before a port moved)?
  - did the process start BEFORE the code it runs was last changed? (Then the
    old code is what answers requests and a fix "does not take effect".)
  - is the backend connected to the sidecar, and who is connected now?
  - is the hardware terminal (sisyphus-voice) connected? If not: did it try
    since the backend started, was it refused, and how did its last session end?

    python3 scripts/status.py            # text
    python3 scripts/status.py --json     # for scripts and agents
    scripts/start.sh status              # the same, from the launcher

Read-only: it never starts or stops anything (scripts/start.sh does). Standard
library only, so it runs with any python3, without the venv. Needs lsof, which
ships with macOS. Exit status is 0 only when all four services are RUNNING.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ports  # noqa: E402  -- scripts/ports.py, the shared port table

RUNNING, STOPPED, FOREIGN, WRONG_PORT = "running", "stopped", "FOREIGN", "WRONG PORT"

# service -> (sources to watch, build artifact the process runs, or None when
# it runs the sources directly). A process is stale when its start predates
# the artifact, and a build is stale when a source is newer than the artifact.
# model_providers.json is left out on purpose: the backend hot-reloads it.
SOURCES: dict[str, tuple[tuple[str, ...], str | None]] = {
    "sidecar": (("agent-runtime/src/**/*.ts", "agent-runtime/package.json", "agent-runtime/package-lock.json"), "agent-runtime/dist/index.js"),
    "gateway": (("model-gateway/src/**/*.rs", "model-gateway/Cargo.toml", "model-gateway/Cargo.lock"), "model-gateway/target/release/sisyphus-model-gateway"),
    "backend": (("app/**/*.py", ".env"), None),
}

HTTP_TIMEOUT_S = 2.5
NOTES = {
    "sidecar": "ws://127.0.0.1:{port}/events",
    "gateway": "http://127.0.0.1:{port}",
    "backend": "http://localhost:{port}  (/debug)",
    "frontend": "http://localhost:{port}",
}


@dataclass
class Service:
    name: str
    port: int
    state: str = STOPPED
    pid: int | None = None
    started: dt.datetime | None = None
    command: str = ""
    others: list[str] = field(default_factory=list)  # what holds the port, or where our copy listens instead
    changed: list[str] = field(default_factory=list)  # files modified since the process started
    log: str = ""


def listeners() -> dict[int, set[int]]:
    """port -> pids holding a LISTEN TCP socket on it, for every port on the machine."""
    out = subprocess.run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fpn"], capture_output=True, text=True, check=False).stdout
    found: dict[int, set[int]] = {}
    pid: int | None = None
    for line in out.splitlines():
        if line.startswith("p"):
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            found.setdefault(int(line[1:].rsplit(":", 1)[-1]), set()).add(pid)
    return found


def all_commands() -> dict[int, str]:
    """pid -> full command line, for every process, in one ps call."""
    out = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, check=False).stdout
    commands: dict[int, str] = {}
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            commands[int(parts[0])] = parts[1]
    return commands


def started_at(pid: int) -> dt.datetime | None:
    env = {**os.environ, "LC_ALL": "C"}
    out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, env=env, check=False).stdout.strip()
    try:
        return dt.datetime.strptime(out, "%a %b %d %H:%M:%S %Y")
    except ValueError:
        return None


def newest_files(repo_root: Path, globs: tuple[str, ...]) -> list[tuple[float, Path]]:
    """(mtime, path) of every watched file, newest first."""
    found = []
    for pattern in globs:
        for path in repo_root.glob(pattern):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                found.append((path.stat().st_mtime, path))
    return sorted(found, reverse=True)


def changed_since(repo_root: Path, service: str, started: dt.datetime) -> list[str]:
    """What was modified after `service` started, newest first.

    `ps` reports a start time to the whole second, so the process really started
    somewhere in [started, started + 1s). A change inside that second could fall
    on either side, so only changes certainly later than that are reported.
    """
    globs, artifact = SOURCES[service]
    sources = newest_files(repo_root, globs)
    certainly_after = started.timestamp() + 1.0
    if artifact is None:
        return [str(p.relative_to(repo_root)) for mtime, p in sources if mtime >= certainly_after]
    built = repo_root / artifact
    if not built.is_file():
        return []  # never built here; scripts/start.sh builds it before starting
    built_at = built.stat().st_mtime
    changed = [str(p.relative_to(repo_root)) for mtime, p in sources if mtime > built_at]
    if built_at >= certainly_after:
        changed.insert(0, f"{artifact} (rebuilt after the process started)")
    return changed


def inspect(repo_root: Path, resolved: dict[str, int], listening: dict[int, set[int]], commands: dict[int, str]) -> list[Service]:
    services = []
    for name in ports.SERVICES:
        port = resolved[name]
        service = Service(name=name, port=port, log=ports.LOGS[name])
        here = sorted(listening.get(port, set()))
        owned = [pid for pid in here if ports.is_owned(name, commands.get(pid, ""), repo_root)]
        if owned:
            service.state, service.pid = RUNNING, owned[0]
        elif here:
            service.state = FOREIGN
            service.others = [f"pid={pid} {commands.get(pid, '?')[:70]}" for pid in here]
        else:
            elsewhere = sorted(
                (other_port, pid)
                for other_port, pids in listening.items()
                if other_port != port
                for pid in pids
                if ports.is_owned(name, commands.get(pid, ""), repo_root)
            )
            if elsewhere:
                service.state, service.pid = WRONG_PORT, elsewhere[0][1]
                service.others = [f"listening on :{other_port}, expected :{port}" for other_port, _pid in elsewhere]
        if service.pid is not None:
            service.command = commands.get(service.pid, "")
            service.started = started_at(service.pid)
            if service.started is not None and name in SOURCES and service.state == RUNNING:
                service.changed = changed_since(repo_root, name, service.started)
        services.append(service)
    return services


def get_json(url: str) -> dict | None:
    try:
        with urllib.request.urlopen(url, timeout=HTTP_TIMEOUT_S) as response:
            return json.loads(response.read().decode())
    except Exception:
        return None


def health(resolved: dict[str, int]) -> dict:
    out: dict = {"backend": None, "gateway": None, "sessions": []}
    runtime = get_json(f"http://127.0.0.1:{resolved['backend']}/api/agent-runtime/status")
    if runtime:
        media = runtime.get("media") or {}
        out["backend"] = {
            "engine": media.get("engine"),
            "stt": media.get("stt_provider"),
            "tts": media.get("tts_provider"),
            "sidecar_connected": bool((runtime.get("sidecar") or {}).get("connected")),
        }
        snapshot = get_json(f"http://127.0.0.1:{resolved['backend']}/api/debug/snapshot?limit=1")
        if snapshot:
            out["device"], out["now"] = snapshot.get("device"), snapshot.get("now")
            for session in snapshot.get("sessions", []):
                if session.get("active"):
                    meta = session.get("meta") or {}
                    out["sessions"].append(
                        {
                            "id": session.get("id"),
                            "kind": session.get("kind"),
                            "peer": meta.get("peer", "local"),
                            "turn_mode": meta.get("turn_mode", "auto"),
                            "idle_s": session.get("idle_s"),
                        }
                    )
    gateway = get_json(f"http://127.0.0.1:{resolved['gateway']}/health")
    if gateway:
        out["gateway"] = {key: gateway.get(key) for key in ("status", "profile", "warm_minimax_slots")}
    return out


# Close codes a device or the transport sends, in words for the status line.
CLOSE_CODES = {
    1000: "closed by the device",
    1001: "device going away",
    1006: "dropped without a close frame",
    1008: "refused by policy",
    1011: "server error",
    1012: "server restarting",
}


def _clock(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch).strftime("%H:%M:%S")


def _ago(seconds: float) -> str:
    seconds = max(0, round(seconds))
    return f"{seconds}s" if seconds < 120 else f"{seconds // 60}m"


def describe_device(device: dict | None, now: float | None) -> list[str]:
    """What the backend knows about the hardware terminal's link, in plain lines.

    The backend sees only what reached it: each handshake and its outcome, and each
    session with the close code the device sent. A device that never reaches the
    backend leaves no trace, so "no attempt" points at the device's power or network,
    not at the server.
    """
    if not device:
        return []
    current = device.get("current")
    if current:
        return [
            f"device: connected from {current['peer']} since {_clock(current['connected_at'])} "
            f"({current['turn_mode']} turns, idle {current['idle_s']}s)"
        ]
    attempts, refused = device["attempts"], device["refused"]
    since = _clock(device["since"])
    if attempts == 0:
        lines = [
            f"device: not connected. No connection attempt since backend start {since}. "
            "If it was connected before this restart and has not come back, power-cycle it."
        ]
    else:
        lines = [f"device: not connected. {attempts} attempt(s) since backend start {since}: {attempts - refused} accepted, {refused} refused."]
    last = device.get("last_attempt")
    if last:
        outcome = "accepted" if last["accepted"] else f"refused ({last['reason']})"
        age = "" if now is None else f", {_ago(now - last['at'])} ago"
        lines.append(f"  last attempt {_clock(last['at'])} from {last['peer']}: {outcome}{age}")
    gone = device.get("last_disconnect")
    if gone:
        code = gone["code"]
        if code is None:
            code_text = "no close code (the server ended it, or the device sent none)"
        else:
            code_text = f"close code {code}" + (f" ({CLOSE_CODES[code]})" if code in CLOSE_CODES else "")
        lines.append(f"  last session from {gone['peer']} ended {_clock(gone['at'])} after {gone['connected_s']}s, {code_text}")
    return lines


def render(services: list[Service], facts: dict, overridden: dict[str, int | None]) -> str:
    width = max(len(name) for name in ports.SERVICES)
    lines = [f"{'service':<{width}}  port  state       pid     started   note"]
    for service in services:
        if service.state == RUNNING:
            note = NOTES[service.name].format(port=service.port)
            if service.name == "backend" and facts.get("backend"):
                facts_backend = facts["backend"]
                note += f"  sidecar={'connected' if facts_backend['sidecar_connected'] else 'NOT connected'}"
                note += f"  stt={facts_backend['stt']} tts={facts_backend['tts']}"
            if service.name == "gateway" and facts.get("gateway"):
                note += f"  {facts['gateway']['status']}  warm slots={facts['gateway']['warm_minimax_slots']}"
        elif service.state == FOREIGN:
            note = "port held by another process -- left alone: " + "; ".join(service.others)
        elif service.state == WRONG_PORT:
            note = "ours, but on the old port (" + "; ".join(service.others) + ") -- scripts/start.sh moves it"
        else:
            note = f"stopped  (log: {service.log})"
        started = service.started.strftime("%m-%d %H:%M:%S") if service.started else "-" * 14
        pid = str(service.pid) if service.pid else "-"
        lines.append(f"{service.name:<{width}}  {service.port:<5} {service.state:<10}  {pid:<7} {started}  {note}")
    for service in services:
        if service.changed:
            what = ", ".join(service.changed[:3]) + (" ..." if len(service.changed) > 3 else "")
            lines.append(f"STALE {service.name}: started {service.started:%H:%M:%S}, but {what} changed -- scripts/start.sh reloads it")
    if any(value is not None for value in overridden.values()):
        lines.append("ports overridden from .env or the environment: " + ", ".join(f"{ports.VARIABLES[k]}={v}" for k, v in overridden.items() if v is not None))
    if facts.get("backend"):
        lines.extend(describe_device(facts.get("device"), facts.get("now")))
        browsers = [s for s in facts.get("sessions") or [] if s["kind"] != "device"]
        if browsers:
            lines.append("browser: " + "; ".join(f"{s['kind']} {s['peer']} ({s['turn_mode']}, idle {s['idle_s']}s)" for s in browsers))
        else:
            lines.append("browser: nobody connected")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true", help="machine-readable")
    args = parser.parse_args()
    if shutil.which("lsof") is None:
        print("status.py needs lsof (it ships with macOS)", file=sys.stderr)
        return 2

    repo_root = ports.REPO_ROOT
    resolved = ports.resolve_ports(repo_root)
    fixed = ports.defaults(repo_root)
    overridden = {
        name: resolved[name] if str(resolved[name]) != fixed.get(ports.VARIABLES[name], "") else None
        for name in ports.SERVICES
        if name not in ports.FIXED
    }
    services = inspect(repo_root, resolved, listeners(), all_commands())
    facts = health(resolved)

    if args.json:
        document = {
            "ports": resolved,
            "services": {
                s.name: {
                    "state": s.state,
                    "port": s.port,
                    "pid": s.pid,
                    "started": s.started.isoformat() if s.started else None,
                    "command": s.command,
                    "others": s.others,
                    "changed": s.changed,
                    "log": s.log,
                }
                for s in services
            },
            "health": facts,
        }
        print(json.dumps(document, ensure_ascii=False, indent=2))
    else:
        print(render(services, facts, overridden))
    return 0 if all(s.state == RUNNING for s in services) else 1


if __name__ == "__main__":
    sys.exit(main())
