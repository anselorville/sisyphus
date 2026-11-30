"""Tests for the debug hub (live session/turn/log visibility) and its endpoints."""

from __future__ import annotations

import asyncio
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocket, WebSocketDisconnect

from app.debug_hub import DebugHub, watch_close_code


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


def test_device_link_counts_refusals_and_keeps_the_last_close_code() -> None:
    hub = DebugHub()
    hub.device_handshake("192.168.1.9", accepted=False, reason="bad or missing device token")
    hub.device_handshake("192.168.1.9", accepted=True)
    hub.open_session("dev-3", "device", {"peer": "192.168.1.9", "turn_mode": "manual"})

    link = hub.snapshot()["device"]
    assert link["connected"] is True and link["current"]["id"] == "dev-3"
    assert (link["attempts"], link["refused"]) == (2, 1)
    assert link["last_attempt"]["accepted"] is True
    assert link["last_disconnect"] is None

    hub.note_close_code("dev-3", 1000)
    hub.close_session("dev-3")
    link = hub.snapshot()["device"]
    assert link["connected"] is False and link["current"] is None
    assert link["last_disconnect"]["code"] == 1000
    assert link["last_disconnect"]["peer"] == "192.168.1.9"


def test_closed_sessions_are_bounded_and_live_ones_are_never_dropped() -> None:
    hub = DebugHub(max_closed_sessions=2)
    hub.open_session("live", "device", {"peer": "10.0.0.2"})
    for i in range(5):
        hub.open_session(f"old-{i}", "webrtc")
        hub.close_session(f"old-{i}")

    ids = {s["id"] for s in hub.snapshot()["sessions"]}
    assert ids == {"live", "old-3", "old-4"}


def test_close_code_is_read_from_the_socket_the_peer_closes() -> None:
    hub = DebugHub()
    hub.open_session("dev-4", "device", {"peer": "10.0.0.3"})
    messages = iter([
        {"type": "websocket.connect"},
        {"type": "websocket.disconnect", "code": 1000, "reason": ""},
    ])
    scope = {
        "type": "websocket", "path": "/ws/device", "headers": [], "query_string": b"",
        "client": ("10.0.0.3", 5000), "server": ("testserver", 80), "scheme": "ws", "root_path": "",
    }

    async def receive() -> dict:
        return next(messages)

    async def send(_message: dict) -> None:
        raise AssertionError("the test sends nothing")

    websocket = WebSocket(scope, receive=receive, send=send)
    watch_close_code(websocket, "dev-4", hub)

    async def read_until_peer_closes() -> dict:
        await websocket.receive()
        return await websocket.receive()

    assert asyncio.run(read_until_peer_closes())["type"] == "websocket.disconnect"
    hub.close_session("dev-4")
    assert hub.snapshot()["device"]["last_disconnect"]["code"] == 1000


def test_device_socket_without_the_token_is_refused_and_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.server import app

    monkeypatch.setenv("SISYPHUS_DEVICE_TOKEN", "token-for-this-test-only")
    client = TestClient(app)
    before = client.get("/api/debug/snapshot").json()["device"]

    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect("/ws/device"):
            pass
    assert refused.value.code == 1008

    after = client.get("/api/debug/snapshot").json()["device"]
    assert after["attempts"] == before["attempts"] + 1
    assert after["refused"] == before["refused"] + 1
    assert after["last_attempt"]["accepted"] is False
    assert after["last_attempt"]["reason"] == "bad or missing device token"
