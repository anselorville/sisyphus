"""WebRTC signaling (/api/offer) and hardware WebSocket (/ws/device) routes."""

from __future__ import annotations

import asyncio
import contextlib
import json as json_module
import secrets
import time

from fastapi import APIRouter, BackgroundTasks, FastAPI, WebSocket, WebSocketDisconnect
from loguru import logger
import msgspec
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.websocket.fastapi import FastAPIWebsocketTransport
from pipecat.workers.runner import WorkerRunner

from app.config import load_settings
from app.debug_hub import HUB, watch_close_code
from app.device_context import DeviceContext, build_device_context
from app.realtime.browser_wire import (
    BROWSER_ONLY_EVENT_TYPES,
    browser_message_for_media_event,
    browser_message_for_sidecar_event,
)
from app.realtime.device_wire import DeviceWebSocketSerializer, is_device_authorized
from app.realtime.event_bridge import SidecarEventBridge
from app.realtime.events import EventSequence
from app.realtime.media_pipeline import (
    build_device_websocket_worker,
    build_pipeline_worker,
)
from app.realtime.queueing import priority_for_event
from app.realtime.session_ledger import SESSION_LEDGER, ConversationSessionLedger
from app.realtime.speech_queue import SpeechQueue, speech_request_from_directive

router = APIRouter()

ICE_SERVERS = ["stun:stun.l.google.com:19302"]
pcs_map: dict[str, SmallWebRTCConnection] = {}

_app_ref: FastAPI | None = None
_BRIDGE_SEQUENCE = EventSequence()


def configure_realtime_router(app: FastAPI) -> None:
    """Bind the FastAPI app instance so realtime handlers read app.state.event_bridge."""
    global _app_ref
    _app_ref = app


def _current_bridge() -> SidecarEventBridge | None:
    if _app_ref is None:
        return None
    return getattr(_app_ref.state, "event_bridge", None)


def _create_session_event_sink(
    bridge: SidecarEventBridge | None,
    send_client_message,
    context_provider=None,
    *,
    session_id: str | None = None,
    notify_empty_turn: bool = False,
    empty_turn_grace_s: float = 0.75,
    session_ledger: ConversationSessionLedger | None = None,
    endpoint_key_provider=None,
):
    """Build an event_sink shared by WebRTC and device WebSocket pipelines."""
    last_final_text = ""
    last_final_at = 0.0
    dedup_window_s = 3.0
    turn_id = 0
    turn_had_transcript = False
    pending_empty_task: asyncio.Task[None] | None = None

    def _cancel_pending_empty() -> None:
        nonlocal pending_empty_task
        if pending_empty_task is not None and not pending_empty_task.done():
            pending_empty_task.cancel()
        pending_empty_task = None

    async def _emit_empty_turn_error(expected_turn: int, ts: str) -> None:
        nonlocal pending_empty_task
        try:
            await asyncio.sleep(empty_turn_grace_s)
            if expected_turn == turn_id and not turn_had_transcript:
                with contextlib.suppress(Exception):
                    await send_client_message(
                        {
                            "type": "voice.error",
                            "code": "stt_empty",
                            "message": "没听清，请再说一次",
                            "recoverable": True,
                            "timestamp": ts,
                        }
                    )
        except asyncio.CancelledError:
            return
        finally:
            if expected_turn == turn_id:
                pending_empty_task = None

    async def event_sink(event) -> None:
        nonlocal last_final_text, last_final_at, turn_id, turn_had_transcript, pending_empty_task
        if session_id and getattr(event, "interaction_id", None) is None:
            event = msgspec.structs.replace(event, interaction_id=session_id)
        if event.type == "voice.user.started":
            turn_id += 1
            turn_had_transcript = False
            _cancel_pending_empty()
        elif event.type == "voice.user.stopped":
            if notify_empty_turn and not turn_had_transcript:
                _cancel_pending_empty()
                pending_empty_task = asyncio.create_task(
                    _emit_empty_turn_error(turn_id, event.timestamp)
                )
        elif event.type == "voice.transcript.final":
            turn_had_transcript = True
            _cancel_pending_empty()
            text = event.payload.get("text", "")
            now = time.monotonic()
            if text and text == last_final_text and (now - last_final_at) < dedup_window_s:
                logger.info(f"[dedup] dropped duplicate transcript: {text}")
                return
            last_final_text = text
            last_final_at = now
            logger.info(f"[subtitles] USER -> agent: {text}")
            if session_ledger is not None and endpoint_key_provider is not None:
                endpoint_key = endpoint_key_provider()
                conv_session, rotated = session_ledger.touch_turn(endpoint_key)
                event.payload["conversation_session_id"] = conv_session.session_id
                event.payload["session_rotated"] = rotated
                logger.info(
                    f"[session-ledger] endpoint={endpoint_key} session={conv_session.session_id} "
                    f"turn={conv_session.turn_count} rotated={rotated} "
                    f"pinned_tts={conv_session.pinned_tts_provider or 'auto'}/{conv_session.pinned_tts_voice or 'default'}"
                )
            if context_provider is not None:
                with contextlib.suppress(Exception):
                    device_context = context_provider()
                    if device_context is not None:
                        event.payload["context"] = {
                            "prompt": device_context.prompt_block()
                        }
            with contextlib.suppress(Exception):
                await send_client_message(
                    {
                        "type": "user.transcript",
                        "text": text,
                        "timestamp": event.timestamp,
                    }
                )
            if bridge is None or not bridge.is_connected:
                with contextlib.suppress(Exception):
                    await send_client_message(
                        {
                            "type": "voice.error",
                            "code": "sidecar_unavailable",
                            "message": "智能体服务未连接，请稍后重试",
                            "recoverable": True,
                            "timestamp": event.timestamp,
                        }
                    )
        browser_message = browser_message_for_media_event(event)
        if browser_message is not None:
            with contextlib.suppress(Exception):
                await send_client_message(browser_message)
        if bridge is not None and event.type not in BROWSER_ONLY_EVENT_TYPES:
            await bridge.send(event, priority_for_event(event))

    return event_sink


def _start_sidecar_forwarder(
    bridge: SidecarEventBridge | None,
    speech_queue: SpeechQueue | None,
    send_client_message,
    *,
    session_id: str | None = None,
    endpoint_kind: str = "webrtc",
) -> asyncio.Task[None] | None:
    """Forward sidecar TTS directives and lifecycle events to one client session."""
    if not bridge or speech_queue is None:
        return None

    async def _forward_sidecar_events() -> None:
        try:
            async for event in bridge.events():
                event_session = getattr(event, "interaction_id", None)
                belongs_to_session = (
                    session_id is None
                    or event_session is None
                    or event_session == session_id
                )
                if event.type == "voice.speech.enqueue":
                    if not belongs_to_session:
                        continue
                    raw_text = event.payload.get("text")
                    if isinstance(raw_text, str) and raw_text:
                        text = raw_text
                        logger.info(f"[subtitles] AGENT -> TTS: {text[:100]}")
                        raw_task_id = event.task_id or event.payload.get("task_id")
                        task_id = raw_task_id if isinstance(raw_task_id, str) else "unknown"
                        raw_kind = event.payload.get("kind")
                        directive_kind = raw_kind if isinstance(raw_kind, str) else None
                        raw_replaceable = event.payload.get("replaceable")
                        replaceable = raw_replaceable if isinstance(raw_replaceable, bool) else None
                        await speech_queue.enqueue(
                            speech_request_from_directive(
                                text,
                                task_id,
                                directive_kind,
                                replaceable=replaceable,
                            ),
                        )
                        with contextlib.suppress(Exception):
                            await send_client_message(
                                {
                                    "type": "agent.transcript",
                                    "text": text,
                                    "task_id": event.task_id,
                                    "timestamp": event.timestamp,
                                }
                            )
                wire = browser_message_for_sidecar_event(event)
                if wire is not None:
                    if endpoint_kind == "device" and not belongs_to_session:
                        continue
                    if endpoint_kind == "webrtc" and event_session and "session_id" not in wire:
                        wire = {**wire, "session_id": event_session}
                    with contextlib.suppress(Exception):
                        await send_client_message(wire)
        except Exception as exc:
            logger.warning(f"Sidecar event forwarder stopped: {exc}")

    return asyncio.create_task(_forward_sidecar_events())


async def run_bot(
    webrtc_connection: SmallWebRTCConnection,
) -> None:
    """Build and run the media plane for one WebRTC connection."""
    settings = load_settings()
    conn_id = getattr(webrtc_connection, "pc_id", "unknown")
    logger.info(f"[conn:{conn_id}] Starting voice-agent media pipeline")

    bridge = _current_bridge()
    logger.info(f"Event bridge: {bridge}, connected: {bridge.is_connected if bridge else 'N/A'}")

    async def _send_webrtc_message(message: dict) -> None:
        HUB.record(conn_id, "out", message)
        webrtc_connection.send_app_message(message)

    HUB.open_session(conn_id, "webrtc")
    desktop_context_holder: dict[str, DeviceContext | None] = {"value": None}

    async def _resolve_desktop_context() -> None:
        try:
            desktop_context_holder["value"] = await asyncio.to_thread(
                build_device_context,
                {"device_id": conn_id, "board": "desktop-webrtc"},
            )
            ctx = desktop_context_holder["value"]
            if ctx is not None:
                logger.info(
                    f"[conn:{conn_id}] desktop context: city={ctx.city or 'unknown'} "
                    f"tz={ctx.timezone or 'local'}"
                )
        except Exception as exc:
            logger.warning(f"[conn:{conn_id}] desktop context unavailable: {exc}")

    desktop_endpoint_key = lambda: "desktop-webrtc"
    context_task = asyncio.create_task(_resolve_desktop_context())
    event_sink = _create_session_event_sink(
        bridge,
        _send_webrtc_message,
        context_provider=lambda: desktop_context_holder["value"],
        session_id=conn_id,
        notify_empty_turn=(settings.turn_mode == "manual"),
        session_ledger=SESSION_LEDGER,
        endpoint_key_provider=desktop_endpoint_key,
    )

    speech_queue_holder: list[SpeechQueue] = []
    worker = build_pipeline_worker(
        webrtc_connection,
        settings,
        agent_link=None,
        event_sink=event_sink,
        speech_queue_sink=speech_queue_holder,
        sequence=_BRIDGE_SEQUENCE,
        session_ledger=SESSION_LEDGER,
        endpoint_key_provider=desktop_endpoint_key,
    )
    speech_queue = speech_queue_holder[0] if speech_queue_holder else None
    forwarder_task = _start_sidecar_forwarder(
        bridge,
        speech_queue,
        _send_webrtc_message,
        session_id=conn_id,
        endpoint_kind="webrtc",
    )

    @webrtc_connection.event_handler("closed")
    async def _on_closed(_connection: SmallWebRTCConnection) -> None:
        logger.info(f"[conn:{conn_id}] Connection closed, cancelling pipeline worker")
        HUB.close_session(conn_id)
        if not context_task.done():
            context_task.cancel()
        if forwarder_task is not None:
            forwarder_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await forwarder_task
        await worker.cancel()

    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)
    await runner.run()


@router.websocket("/ws/device")
async def device_ws(websocket: WebSocket) -> None:
    """Hardware voice terminal WebSocket endpoint (16 kHz PCM16 + JSON control/events)."""
    settings = load_settings()
    peer = getattr(websocket.client, "host", "?")
    if not is_device_authorized(websocket, settings.device_token):
        HUB.device_handshake(peer, accepted=False, reason="bad or missing device token")
        await websocket.close(code=1008)
        return

    HUB.device_handshake(peer, accepted=True)
    await websocket.accept()
    conn_id = f"dev-{secrets.token_hex(4)}"
    requested_mode = websocket.query_params.get("turn_mode", "manual").strip().lower()
    turn_mode = requested_mode if requested_mode in ("manual", "auto") else "manual"
    logger.info(f"[conn:{conn_id}] Hardware device connected (turn_mode={turn_mode})")
    HUB.open_session(conn_id, "device", {"turn_mode": turn_mode, "peer": peer})
    watch_close_code(websocket, conn_id)

    send_lock = asyncio.Lock()
    raw_ws_send = websocket.send

    async def _locked_ws_send(message: dict) -> None:
        async with send_lock:
            await raw_ws_send(message)

    websocket.send = _locked_ws_send  # type: ignore[method-assign]

    async def _send_ws_json(message: dict) -> None:
        HUB.record(conn_id, "out", message)
        try:
            await websocket.send_text(json_module.dumps(message, ensure_ascii=False))
        except (WebSocketDisconnect, RuntimeError) as exc:
            logger.debug(f"[conn:{conn_id}] skipping JSON send on closing WebSocket: {exc}")

    speech_queue_holder: list[SpeechQueue] = []
    transport_holder: list[FastAPIWebsocketTransport] = []
    device_context_holder: dict[str, DeviceContext | None] = {"value": None}
    endpoint_key_holder: dict[str, str] = {"value": conn_id}

    def _device_endpoint_key() -> str:
        return endpoint_key_holder["value"]

    async def _on_control_message(payload: dict) -> None:
        HUB.record(conn_id, "in", payload)
        msg_type = payload.get("type")
        if msg_type == "hello":
            meta_updates: dict[str, object] = {}
            for key in ("device_id", "board", "fw", "ssid", "ip", "protocol_version"):
                val = payload.get(key)
                if isinstance(val, str) and val.strip():
                    meta_updates[key] = val.strip()
            if isinstance(meta_updates.get("device_id"), str) and meta_updates["device_id"]:
                endpoint_key_holder["value"] = f"device:{meta_updates['device_id']}"
                replaced = HUB.close_stale_device_sessions(
                    meta_updates["device_id"], except_sid=conn_id
                )
                if replaced:
                    logger.info(
                        f"[conn:{conn_id}] closed stale duplicate device sessions for "
                        f"{meta_updates['device_id']}: {replaced}"
                    )
            caps = payload.get("capabilities")
            if isinstance(caps, dict):
                meta_updates["capabilities"] = caps
                dev_ip = meta_updates.get("ip")
                if caps.get("ota_http") and isinstance(dev_ip, str) and dev_ip:
                    ota_port = caps.get("ota_port", 80)
                    meta_updates["ota_url"] = (
                        f"http://{dev_ip}" if ota_port == 80 else f"http://{dev_ip}:{ota_port}"
                    )
            if payload.get("turn_mode") == "auto" and turn_mode == "manual":
                logger.info(
                    f"[conn:{conn_id}] device requested turn_mode=auto; keeping active pipeline turn_mode=manual"
                )
            HUB.update_session_meta(conn_id, meta_updates)
            try:
                device_context_holder["value"] = await asyncio.to_thread(
                    build_device_context, payload
                )
                ctx = device_context_holder["value"]
                logger.info(
                    f"[conn:{conn_id}] device context: city={ctx.city or 'unknown'} "
                    f"tz={ctx.timezone or 'local'} ssid={ctx.ssid or 'unknown'}"
                )
            except Exception as exc:
                logger.warning(f"[conn:{conn_id}] device context unavailable: {exc}")
            current_bridge = _current_bridge()
            await _send_ws_json(
                {
                    "type": "welcome",
                    "protocol_version": "1.1",
                    "session_id": conn_id,
                    "turn_mode": turn_mode,
                    "sidecar_connected": bool(current_bridge is not None and current_bridge.is_connected),
                    "audio": {
                        "format": "pcm_s16le",
                        "sample_rate": 16000,
                        "channels": 1,
                        "frame_ms": 20,
                    },
                }
            )
        elif msg_type == "ping":
            await _send_ws_json({"type": "pong"})
        elif msg_type == "interrupt":
            if speech_queue_holder:
                await speech_queue_holder[0].cancel_current("user_interrupt")

    serializer = DeviceWebSocketSerializer(
        sample_rate=16000,
        num_channels=1,
        on_control_message=_on_control_message,
        on_audio=lambda direction, nbytes: HUB.audio(conn_id, direction, nbytes),
    )
    bridge = _current_bridge()
    event_sink = _create_session_event_sink(
        bridge,
        _send_ws_json,
        context_provider=lambda: device_context_holder["value"],
        session_id=conn_id,
        notify_empty_turn=True,
        session_ledger=SESSION_LEDGER,
        endpoint_key_provider=_device_endpoint_key,
    )
    worker = build_device_websocket_worker(
        websocket,
        settings,
        serializer,
        agent_link=None,
        event_sink=event_sink,
        speech_queue_sink=speech_queue_holder,
        transport_sink=transport_holder,
        turn_mode=turn_mode,
        sequence=_BRIDGE_SEQUENCE,
        session_ledger=SESSION_LEDGER,
        endpoint_key_provider=_device_endpoint_key,
    )
    speech_queue = speech_queue_holder[0] if speech_queue_holder else None
    forwarder_task = _start_sidecar_forwarder(
        bridge,
        speech_queue,
        _send_ws_json,
        session_id=conn_id,
        endpoint_kind="device",
    )

    async def _cleanup() -> None:
        HUB.close_session(conn_id)
        if forwarder_task is not None:
            forwarder_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await forwarder_task
        await worker.cancel()

    if transport_holder:
        @transport_holder[0].event_handler("on_client_disconnected")
        async def _on_device_disconnected(_transport, _ws) -> None:
            logger.info(f"[conn:{conn_id}] Hardware device disconnected")
            await _cleanup()

    runner = WorkerRunner(handle_sigint=False)
    await runner.add_workers(worker)
    try:
        await runner.run()
    except WebSocketDisconnect:
        logger.info(f"[conn:{conn_id}] Hardware WebSocket disconnected")
    finally:
        await _cleanup()


@router.post("/api/offer")
async def offer(request: dict, background_tasks: BackgroundTasks):
    """WebRTC signaling endpoint: accepts an SDP offer, returns an SDP answer."""
    pc_id = request.get("pc_id")

    if pc_id and pc_id in pcs_map:
        connection = pcs_map[pc_id]
        logger.info(f"Renegotiating existing connection: {pc_id}")
        await connection.renegotiate(
            sdp=request["sdp"],
            type=request["type"],
            restart_pc=request.get("restart_pc", False),
        )
    else:
        connection = SmallWebRTCConnection(ICE_SERVERS)
        await connection.initialize(sdp=request["sdp"], type=request["type"])

        @connection.event_handler("closed")
        async def _on_closed(conn: SmallWebRTCConnection) -> None:
            logger.info(f"Discarding peer connection: {conn.pc_id}")
            pcs_map.pop(conn.pc_id, None)

        background_tasks.add_task(run_bot, connection)

    answer = connection.get_answer()
    pcs_map[answer["pc_id"]] = connection
    return answer
