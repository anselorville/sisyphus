"""The port table: one source (scripts/ports.env), and every reader agrees on it.

What this guards:
  - the numbers (7860 backend, 7861 sidecar, 7862 gateway, 1420 frontend);
  - the override rule (environment > .env > ports.env; the frontend is fixed);
  - Python (scripts/ports.py) and the shell (scripts/ports.sh) resolve the same ports;
  - every runtime's hard-coded default still matches the table;
  - process identity: start/stop/status never claim another project's process;
  - status.py's states (including the old bug where every empty port read FOREIGN).

Run:  uv run pytest -q tests/test_ports.py
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"
sys.path.insert(0, str(SCRIPTS))
import ports  # noqa: E402  -- scripts/ports.py


def _load_status():
    spec = importlib.util.spec_from_file_location("sisyphus_status", SCRIPTS / "status.py")
    module = importlib.util.module_from_spec(spec)
    # dataclasses look the defining module up in sys.modules, so register it first
    sys.modules["sisyphus_status"] = module
    spec.loader.exec_module(module)
    return module


status = _load_status()

ROOT = str(REPO)
EXPECTED = {"sidecar": 7861, "gateway": 7862, "backend": 7860, "frontend": 1420}

# second-brain's graph viewer owns 8765 (LaunchAgent local.sb-graph-viewer). Never ours.
VIEWER_PID = 9999
VIEWER_CMD = (
    "/usr/bin/python3 -m http.server 8765 --bind 100.64.0.1 "
    "--directory /Users/me/.sb-graph-viewer/www"
)

FULL_TABLE = """\
WEBRTC_PORT=7860          # backend
AGENT_RUNTIME_PORT=7861   # sidecar
MODEL_GATEWAY_PORT=7862   # gateway
FRONTEND_PORT=1420        # frontend
"""


def _repo(root: Path, *, dotenv: str | None = None) -> Path:
    """A throwaway checkout holding only the port table (and optionally a .env)."""
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "scripts" / "ports.env").write_text(FULL_TABLE)
    if dotenv is not None:
        (root / ".env").write_text(dotenv)
    return root


def _clean_env(**extra: str) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
        "HOME": os.environ.get("HOME", "/tmp"),
    }
    env.update(extra)
    return env


# --- the table itself -------------------------------------------------------


def test_ports_env_pins_the_documented_numbers() -> None:
    values = ports.defaults(REPO)
    assert values["WEBRTC_PORT"] == "7860"
    assert values["AGENT_RUNTIME_PORT"] == "7861"
    assert values["MODEL_GATEWAY_PORT"] == "7862"
    assert values["FRONTEND_PORT"] == "1420"


def test_every_service_has_a_process_marker() -> None:
    assert set(ports.markers(REPO)) == set(ports.SERVICES)


def test_the_doc_lists_every_port() -> None:
    doc = (REPO / "docs" / "ports.md").read_text()
    for service, port in EXPECTED.items():
        assert str(port) in doc, f"docs/ports.md does not mention {service}'s port {port}"


# --- override rules (scripts/ports.py) --------------------------------------


def test_a_trailing_comment_is_not_part_of_the_value(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    assert ports.resolve_ports(repo, environ={})["sidecar"] == 7861


def test_environment_beats_dotenv_beats_ports_env(tmp_path: Path) -> None:
    with_dotenv = _repo(tmp_path / "with-dotenv", dotenv="AGENT_RUNTIME_PORT=7901\n")
    assert ports.resolve_ports(with_dotenv, environ={})["sidecar"] == 7901
    assert ports.resolve_ports(with_dotenv, environ={"AGENT_RUNTIME_PORT": "7902"})["sidecar"] == 7902
    # a blank environment variable does not count as an override
    assert ports.resolve_ports(with_dotenv, environ={"AGENT_RUNTIME_PORT": "  "})["sidecar"] == 7901

    no_dotenv = _repo(tmp_path / "no-dotenv")
    assert ports.resolve_ports(no_dotenv, environ={})["sidecar"] == 7861


def test_the_frontend_port_cannot_be_overridden(tmp_path: Path) -> None:
    repo = _repo(tmp_path, dotenv="FRONTEND_PORT=9999\n")
    assert ports.resolve_ports(repo, environ={"FRONTEND_PORT": "9998"})["frontend"] == 1420


def test_a_non_numeric_port_fails_naming_the_variable(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    with pytest.raises(SystemExit, match="AGENT_RUNTIME_PORT must be an integer"):
        ports.resolve_ports(repo, environ={"AGENT_RUNTIME_PORT": "seven"})


# --- shell and Python agree -------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {},
        {"AGENT_RUNTIME_PORT": "7999", "MODEL_GATEWAY_PORT": "7998", "WEBRTC_PORT": "7997", "FRONTEND_PORT": "9999"},
    ],
)
def test_shell_and_python_resolve_the_same_ports(overrides: dict[str, str]) -> None:
    out = subprocess.run(
        ["bash", str(SCRIPTS / "ports.sh")],
        env=_clean_env(**overrides),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    shell = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    python = ports.resolve_ports(environ=overrides)

    assert int(shell["AGENT_RUNTIME_PORT"]) == python["sidecar"]
    assert int(shell["MODEL_GATEWAY_PORT"]) == python["gateway"]
    assert int(shell["WEBRTC_PORT"]) == python["backend"]
    assert int(shell["FRONTEND_PORT"]) == python["frontend"] == 1420


IDENTITY_SAMPLES = [
    ("sidecar", f"node {ROOT}/agent-runtime/dist/index.js"),
    ("sidecar", f"node {ROOT}-voice/agent-runtime/dist/index.js"),
    ("backend", f"{ROOT}/.venv/bin/python -m app.server"),
    ("backend", f"{ROOT}/.venv/bin/python -m http.server 8765"),
    ("gateway", f"{ROOT}/model-gateway/target/release/sisyphus-model-gateway"),
    ("gateway", f"node {ROOT}/agent-runtime/dist/index.js"),
    ("frontend", "node /elsewhere/node_modules/.bin/vite --port 1420"),
    ("sidecar", VIEWER_CMD),
]


def _shell_says_owned(service: str, command: str) -> bool:
    result = subprocess.run(
        ["bash", "-c", 'source "$1" && _is_owned "$2" "$3"', "_", str(SCRIPTS / "ports.sh"), service, command],
        env=_clean_env(),
        capture_output=True,
    )
    return result.returncode == 0


@pytest.mark.parametrize(("service", "command"), IDENTITY_SAMPLES)
def test_shell_and_python_agree_on_process_identity(service: str, command: str) -> None:
    assert _shell_says_owned(service, command) == ports.is_owned(service, command)


# --- process identity (who may be stopped) ----------------------------------


def test_a_process_is_ours_only_with_its_marker_and_this_checkout() -> None:
    assert ports.is_owned("sidecar", f"node {ROOT}/agent-runtime/dist/index.js")
    assert ports.is_owned("gateway", f"{ROOT}/model-gateway/target/release/sisyphus-model-gateway")
    assert ports.is_owned("backend", f"{ROOT}/.venv/bin/python -m app.server")
    # a sibling checkout whose name starts the same way is not ours (the trailing slash)
    assert not ports.is_owned("sidecar", f"node {ROOT}-voice/agent-runtime/dist/index.js")
    # right checkout, wrong program
    assert not ports.is_owned("gateway", f"node {ROOT}/agent-runtime/dist/index.js")
    # the graph viewer on 8765 is nobody's service of ours
    for service in ports.SERVICES:
        assert not ports.is_owned(service, VIEWER_CMD)


def test_the_frontend_port_is_reclaimed_from_any_vite() -> None:
    # the documented exception: start.sh has always stopped any vite on 1420
    assert ports.is_owned("frontend", "node /elsewhere/node_modules/.bin/vite --port 1420")


def _spawn_sleep(argv0: str) -> int:
    """A `sleep` whose ps line starts with `argv0`. Its parent exits at once, so
    launchd reaps it and it never becomes a zombie of this test."""
    out = subprocess.run(
        ["bash", "-c", 'exec -a "$1" sleep 120 </dev/null >/dev/null 2>&1 & echo $!', "_", argv0],
        capture_output=True,
        text=True,
        check=True,
    )
    return int(out.stdout.strip())


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _wait_gone(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.1)
    return False


def _kill(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_stop_service_stops_only_this_checkouts_processes(tmp_path: Path) -> None:
    # The real stop_service would match the real sidecar, so this runs an isolated
    # copy of ports.sh whose sidecar marker is unique to this test run.
    marker = f"sisyphus-port-test-{os.getpid()}.js"
    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPTS / "ports.sh", checkout / "scripts" / "ports.sh")
    table = (SCRIPTS / "ports.env").read_text()
    real_marker = "MARK_SIDECAR=agent-runtime/dist/index.js"
    assert real_marker in table
    (checkout / "scripts" / "ports.env").write_text(table.replace(real_marker, f"MARK_SIDECAR={marker}"))

    ours = _spawn_sleep(f"{checkout}/{marker}")
    sibling = _spawn_sleep(f"{checkout}-voice/{marker}")  # neighbouring checkout, same marker
    lookalike = _spawn_sleep(f"{ROOT}/agent-runtime/dist/index.js")  # real sidecar's path, other marker
    try:
        env = _clean_env(AGENT_RUNTIME_PORT=str(_free_port()))  # nothing listens there
        subprocess.run(
            ["bash", "-c", 'source "$1" && load_ports && stop_service sidecar', "_", str(checkout / "scripts" / "ports.sh")],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
        assert _wait_gone(ours), "this checkout's sidecar should have been stopped"
        assert _alive(sibling), "a sibling checkout must be left alone"
        assert _alive(lookalike), "a process without this run's marker must be left alone"
    finally:
        for pid in (ours, sibling, lookalike):
            _kill(pid)


# --- status.py states --------------------------------------------------------

COMMANDS = {
    "sidecar": f"node {ROOT}/agent-runtime/dist/index.js",
    "gateway": f"{ROOT}/model-gateway/target/release/sisyphus-model-gateway",
    "backend": f"{ROOT}/.venv/bin/python -m app.server",
    "frontend": f"node {ROOT}/client/node_modules/.bin/vite --port 1420",
}


@pytest.fixture
def no_process_start_times(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(status, "started_at", lambda pid: None)


def _states(listening: dict[int, set[int]], commands: dict[int, str]) -> dict:
    return {s.name: s for s in status.inspect(REPO, dict(EXPECTED), listening, commands)}


def test_a_stopped_service_reads_stopped_even_when_another_port_is_busy(no_process_start_times: None) -> None:
    # regression: status.py used to call every empty port FOREIGN
    states = _states({7860: {101}}, {101: COMMANDS["backend"]})
    assert states["backend"].state == status.RUNNING
    assert states["sidecar"].state == status.STOPPED
    assert states["gateway"].state == status.STOPPED
    assert states["frontend"].state == status.STOPPED


def test_our_process_on_an_old_port_reads_wrong_port(no_process_start_times: None) -> None:
    states = _states({8765: {202}}, {202: COMMANDS["sidecar"]})
    assert states["sidecar"].state == status.WRONG_PORT
    assert states["sidecar"].pid == 202


def test_someone_elses_process_on_our_port_is_foreign_and_not_ours(no_process_start_times: None) -> None:
    states = _states({7862: {303}}, {303: "/opt/other/bin/gateway --port 7862"})
    assert states["gateway"].state == status.FOREIGN
    assert states["gateway"].pid is None


def test_the_graph_viewer_on_8765_is_not_a_conflict(no_process_start_times: None) -> None:
    states = _states({8765: {VIEWER_PID}}, {VIEWER_PID: VIEWER_CMD})
    assert all(s.state == status.STOPPED for s in states.values())


def test_a_source_edited_after_start_is_reported_as_stale(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()
    source = tmp_path / "app" / "server.py"
    source.write_text("x = 1\n")
    mtime = source.stat().st_mtime

    started_before_edit = datetime.fromtimestamp(mtime - 60)
    started_after_edit = datetime.fromtimestamp(mtime + 60)
    assert status.changed_since(tmp_path, "backend", started_before_edit) == ["app/server.py"]
    assert status.changed_since(tmp_path, "backend", started_after_edit) == []


def test_a_build_finished_in_the_same_second_as_the_start_is_not_stale(tmp_path: Path) -> None:
    # regression: ps reports start times to the second, and the sidecar was flagged
    # "rebuilt after the process started" when its build had finished just before it
    (tmp_path / "agent-runtime" / "src").mkdir(parents=True)
    (tmp_path / "agent-runtime" / "dist").mkdir(parents=True)
    source = tmp_path / "agent-runtime" / "src" / "index.ts"
    built = tmp_path / "agent-runtime" / "dist" / "index.js"
    source.write_text("export {};\n")
    built.write_text("export {};\n")
    base = int(time.time()) - 100
    os.utime(source, (base, base))
    os.utime(built, (base + 0.3, base + 0.3))
    started = datetime.fromtimestamp(base)  # the same whole second as the build
    assert status.changed_since(tmp_path, "sidecar", started) == []


def test_an_edit_in_the_same_second_as_the_start_is_not_reported(tmp_path: Path) -> None:
    (tmp_path / "app").mkdir()
    source = tmp_path / "app" / "server.py"
    source.write_text("x = 1\n")
    mtime = source.stat().st_mtime
    assert status.changed_since(tmp_path, "backend", datetime.fromtimestamp(int(mtime))) == []


# --- cross-language defaults and retired ports ------------------------------


def test_each_runtime_default_matches_the_table() -> None:
    table = ports.defaults(REPO)
    sidecar, gateway = table["AGENT_RUNTIME_PORT"], table["MODEL_GATEWAY_PORT"]
    backend, frontend = table["WEBRTC_PORT"], table["FRONTEND_PORT"]
    expected = {
        "agent-runtime/src/config.ts": [rf'readPositiveInt\("AGENT_RUNTIME_PORT",\s*{sidecar}\)'],
        "agent-runtime/src/index.ts": [rf'process\.env\["WEBRTC_PORT"\]\)\s*\|\|\s*{backend}\b'],
        "agent-runtime/src/tools/device-system.ts": [rf"backend:\s*{backend},\s*frontend:\s*{frontend}\b"],
        "app/config.py": [
            rf'"WEBRTC_PORT",\s*"{backend}"',
            rf'"AGENT_RUNTIME_URL",\s*"ws://127\.0\.0\.1:{sidecar}/events"',
            rf'model_gateway_url: str = "http://127\.0\.0\.1:{gateway}"',
            rf'"MODEL_GATEWAY_URL",\s*"http://127\.0\.0\.1:{gateway}"',
        ],
        "model-gateway/src/main.rs": [rf'"MODEL_GATEWAY_PORT"[\s\S]{{0,120}}?unwrap_or\({gateway}\)'],
        "client/src/settings/serverAddress.ts": [rf'DEFAULT_SERVER_ADDRESS = "http://localhost:{backend}"'],
        "client/vite.config.ts": [rf"port:\s*{frontend},\s*strictPort:\s*true"],
        "client/src-tauri/tauri.conf.json": [rf'"devUrl":\s*"http://localhost:{frontend}"'],
        "scripts/raspberry-pi/install-kiosk.sh": [rf"127\.0\.0\.1:{frontend}/"],
        ".env.example": [
            rf"^WEBRTC_PORT={backend}$",
            rf"^MODEL_GATEWAY_PORT={gateway}$",
            rf"^MODEL_GATEWAY_URL=http://127\.0\.0\.1:{gateway}$",
        ],
    }
    drift = []
    for relative, patterns in expected.items():
        text = (REPO / relative).read_text()
        drift += [f"{relative} lacks /{pattern}/" for pattern in patterns if not re.search(pattern, text, re.M)]
    assert not drift, "ports drifted from scripts/ports.env:\n  " + "\n  ".join(drift)


# The old gateway port (7870) and the sidecar's old loopback port on 8765. The
# LAN VoxCPM host also listens on 8765, which is why only loopback spellings count.
RETIRED = (r"\b7870\b", r"(?:127\.0\.0\.1|localhost|\[::1\]):8765\b")
ACTIVE_DIRS = ("app", "agent-runtime/src", "model-gateway/src", "client/src", "scripts", "tests")


def test_no_active_code_uses_a_retired_port() -> None:
    me = Path(__file__).resolve()
    offenders = []
    for root in ACTIVE_DIRS:
        for path in (REPO / root).rglob("*"):
            if not path.is_file() or path.resolve() == me:
                continue
            if "__pycache__" in path.parts or "node_modules" in path.parts:
                continue
            text = path.read_text(errors="ignore")
            for pattern in RETIRED:
                for match in re.finditer(pattern, text):
                    line = text.count("\n", 0, match.start()) + 1
                    offenders.append(f"{path.relative_to(REPO)}:{line}")
    assert not offenders, "retired port still referenced: " + ", ".join(offenders)
