"""Tests for the debug hub (live session/turn/log visibility) and its endpoints."""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from app.debug_hub import DebugHub


def test_turn_timeline_is_measured_from_mic_close() -> None:
    hub = DebugHub()
    hub.open_session("dev-1", "device", {"peer": "192.168.1.9"})
    hub.record("dev-1", "in", {"type": "mic", "open": True})
    time.sleep(0.01)
    hub.record("dev-1", "in", {"type": "mic", "open": False})
    hub.record("dev-1", "out", {"type": "user.transcript", "text": "你好"})
    hub.record("dev-1", "out", {"type": "agent.transcript", "text": "你好，我是 Marcus。"})
    hub.audio("dev-1", "out", 640)
    hub.record("dev-1", "out", {"type": "task.completed", "task_id": "t1"})

    snap = hub.snapshot()
    assert len(snap["turns"]) == 1
    turn = snap["turns"][0]
    assert turn["user"] == "你好" and "Marcus" in turn["agent"]
    for key in ("to_transcript_ms", "to_agent_text_ms", "to_first_audio_ms", "to_task_done_ms"):
        assert turn[key] is not None and turn[key] >= 0
    session = snap["sessions"][0]
    assert session["audio_out_bytes"] == 640 and session["messages_in"] == 2 and session["active"]


def test_discarded_turn_is_marked_and_snapshot_since_filters_events() -> None:
    hub = DebugHub()
    hub.open_session("dev-2", "device")
    hub.record("dev-2", "in", {"type": "mic", "open": True})
    hub.record("dev-2", "in", {"type": "mic", "open": False, "discard": True})
    first = hub.snapshot()
    assert first["turns"][0]["discarded"] is True

    hub.record("dev-2", "in", {"type": "ping"})
    newer = hub.snapshot(since=first["seq"])
    assert [e["type"] for e in newer["events"]] == ["ping"]


def test_buffers_are_bounded_and_long_text_is_clipped() -> None:
    hub = DebugHub(max_events=5)
    hub.open_session("s", "webrtc")
    for i in range(20):
        hub.record("s", "out", {"type": "agent.transcript", "text": "x" * 500, "n": i})
    snap = hub.snapshot()
    assert len(snap["events"]) == 5
    assert len(snap["events"][-1]["data"]["text"]) <= 161


def test_debug_endpoints_serve_snapshot_and_page() -> None:
    from app.server import app

    client = TestClient(app)
    snap = client.get("/api/debug/snapshot").json()
    assert {"sessions", "turns", "events", "logs", "stack", "gateway"} <= snap.keys()
    assert "sidecar_connected" in snap["stack"]
    page = client.get("/debug")
    assert page.status_code == 200 and "Sisyphus" in page.text
