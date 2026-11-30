"""The device lines of scripts/status.py: the backend's device record, in plain words."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"


def _load_status():
    sys.path.insert(0, str(SCRIPTS))  # status.py imports its sibling ports.py
    spec = importlib.util.spec_from_file_location("sisyphus_status_device", SCRIPTS / "status.py")
    module = importlib.util.module_from_spec(spec)
    # dataclasses look the defining module up in sys.modules, so register it first
    sys.modules["sisyphus_status_device"] = module
    spec.loader.exec_module(module)
    return module


status = _load_status()
NOW = 1_800_000_000.0  # a fixed epoch: the assertions check wording and ages, not the wall clock


def _device(**changes) -> dict:
    base = {"since": NOW - 3600, "connected": False, "current": None, "attempts": 0, "refused": 0,
            "last_attempt": None, "last_disconnect": None}
    return base | changes


def test_no_attempt_since_start_says_so_and_suggests_a_power_cycle() -> None:
    lines = status.describe_device(_device(), NOW)

    assert len(lines) == 1
    assert "No connection attempt since backend start" in lines[0]
    assert "power-cycle it" in lines[0]


def test_refusals_name_the_reason_and_how_long_ago() -> None:
    last = {"at": NOW - 12, "peer": "192.168.1.174", "accepted": False, "reason": "bad or missing device token"}
    lines = status.describe_device(_device(attempts=3, refused=3, last_attempt=last), NOW)

    assert "3 attempt(s)" in lines[0] and "0 accepted, 3 refused" in lines[0]
    assert "from 192.168.1.174: refused (bad or missing device token), 12s ago" in lines[1]


def test_a_connected_device_is_reported_with_its_peer_and_turn_mode() -> None:
    current = {"id": "dev-1", "peer": "192.168.1.174", "turn_mode": "auto", "connected_at": NOW - 60, "idle_s": 0.4}
    lines = status.describe_device(_device(connected=True, current=current), NOW)

    assert len(lines) == 1
    assert lines[0].startswith("device: connected from 192.168.1.174 since ")
    assert lines[0].endswith("(auto turns, idle 0.4s)")


def test_a_session_that_ended_reports_its_close_code_in_words() -> None:
    last = {"at": NOW - 200, "peer": "192.168.1.174", "accepted": True, "reason": ""}
    ended = {"at": NOW - 150, "peer": "192.168.1.174", "code": 1006, "connected_s": 50.0}
    lines = status.describe_device(_device(attempts=2, refused=0, last_attempt=last, last_disconnect=ended), NOW)

    assert "2 accepted, 0 refused" in lines[0]
    assert "last attempt" in lines[1] and "accepted, 3m ago" in lines[1]
    assert "last session from 192.168.1.174 ended" in lines[2]
    assert lines[2].endswith("after 50.0s, close code 1006 (dropped without a close frame)")


def test_a_session_the_server_ended_has_no_close_code_and_no_backend_means_no_lines() -> None:
    ended = {"at": NOW - 30, "peer": "192.168.1.174", "code": None, "connected_s": 900.0}
    lines = status.describe_device(_device(attempts=1, refused=0, last_disconnect=ended), NOW)

    assert lines[-1].endswith("no close code (the server ended it, or the device sent none)")
    assert status.describe_device(None, NOW) == []
