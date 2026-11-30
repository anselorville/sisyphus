"""In-process debug hub: live visibility into sessions, events, turn latency and logs.

Why it exists: hardware terminals (sisyphus-voice) connect over /ws/device with no
UI, so the server used to be a black box. Everything that crosses a session is
tapped into small bounded ring buffers here, then exposed as JSON
(`GET /api/debug/snapshot`) and as a self-contained page (`GET /debug`). Both the
human and a debugging agent read the same snapshot (`curl .../api/debug/snapshot`).

Nothing here touches audio payloads, only sizes/counters, and every buffer is
bounded, so it is safe to leave on permanently.
"""

from __future__ import annotations

import collections
import threading
import time
from typing import Any

# Message types that mark the stages of one voice turn (all relative to mic close).
_TURN_START = {"voice.user.started"}
_TURN_STOP = {"voice.user.stopped"}


def _now() -> float:
    return time.time()


class DebugHub:
    def __init__(self, max_events: int = 600, max_logs: int = 800, max_turns: int = 30) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._events: collections.deque[dict[str, Any]] = collections.deque(maxlen=max_events)
        self._logs: collections.deque[dict[str, Any]] = collections.deque(maxlen=max_logs)
        self._turns: collections.deque[dict[str, Any]] = collections.deque(maxlen=max_turns)
        self._sessions: dict[str, dict[str, Any]] = {}
        self._started_at = _now()

    # ---- sessions -------------------------------------------------------
    def open_session(self, sid: str, kind: str, meta: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._sessions[sid] = {
                "id": sid,
                "kind": kind,
                "meta": meta or {},
                "connected_at": _now(),
                "closed_at": None,
                "audio_in_bytes": 0,
                "audio_out_bytes": 0,
                "messages_in": 0,
                "messages_out": 0,
                "last_activity_at": _now(),
                "turn": None,
            }
        self.record(sid, "sys", {"type": "session.opened", "kind": kind, **(meta or {})})

    def close_session(self, sid: str) -> None:
        with self._lock:
            sess = self._sessions.get(sid)
            if sess is None or sess["closed_at"] is not None:
                return
            sess["closed_at"] = _now()
        self.record(sid, "sys", {"type": "session.closed"})

    def audio(self, sid: str, direction: str, nbytes: int) -> None:
        with self._lock:
            sess = self._sessions.get(sid)
            if sess is None:
                return
            now = _now()
            key = "audio_in_bytes" if direction == "in" else "audio_out_bytes"
            sess[key] += nbytes
            sess["last_activity_at"] = now
            turn = sess["turn"]
            if direction == "out" and turn is not None and turn.get("t_stop") and not turn.get("t_audio"):
                turn["t_audio"] = now

    # ---- events ---------------------------------------------------------
    def record(self, sid: str, direction: str, message: dict[str, Any]) -> None:
        """direction: 'in' (device/browser -> server), 'out' (server -> client), 'sys'."""
        mtype = str(message.get("type", "?"))
        now = _now()
        summary = {k: v for k, v in message.items() if k not in ("type", "timestamp") and not isinstance(v, (bytes, bytearray))}
        for k, v in list(summary.items()):
            if isinstance(v, str) and len(v) > 160:
                summary[k] = v[:160] + "…"
            elif isinstance(v, (dict, list)):
                summary[k] = str(v)[:160]
        with self._lock:
            self._seq += 1
            self._events.append({"seq": self._seq, "t": now, "session": sid, "dir": direction, "type": mtype, "data": summary})
            sess = self._sessions.get(sid)
            if sess is not None:
                sess["last_activity_at"] = now
                if direction == "in":
                    sess["messages_in"] += 1
                elif direction == "out":
                    sess["messages_out"] += 1
                self._advance_turn(sess, direction, mtype, message, now)

    def _advance_turn(self, sess: dict[str, Any], direction: str, mtype: str, message: dict[str, Any], now: float) -> None:
        turn = sess["turn"]
        mic_open = direction == "in" and mtype == "mic" and bool(message.get("open"))
        mic_close = direction == "in" and mtype == "mic" and not message.get("open")
        if mic_open or (mtype in _TURN_START and (turn is None or turn.get("done"))):
            if turn is None or turn.get("done") or mic_open:
                turn = {"session": sess["id"], "t_start": now, "t_stop": None, "t_transcript": None,
                        "t_agent": None, "t_audio": None, "t_done": None, "done": False, "user": "", "agent": ""}
                sess["turn"] = turn
            return
        if turn is None:
            return
        if mic_close and turn["t_stop"] is None:
            turn["t_stop"] = now
            if message.get("discard"):
                turn["done"] = True
                turn["discarded"] = True
                self._turns.append(turn)
        elif mtype in _TURN_STOP and turn["t_stop"] is None:
            turn["t_stop"] = now
        elif mtype == "user.transcript":
            turn["t_transcript"] = turn["t_transcript"] or now
            turn["user"] = str(message.get("text", ""))
        elif mtype == "agent.transcript":
            turn["t_agent"] = turn["t_agent"] or now
            turn["agent"] = (turn["agent"] + " " + str(message.get("text", ""))).strip()[:300]
        elif mtype in ("task.completed", "task.failed") and not turn["done"]:
            turn["t_done"] = now
            turn["done"] = True
            self._turns.append(turn)

    # ---- logs -----------------------------------------------------------
    def log_sink(self, message: Any) -> None:
        record = message.record
        with self._lock:
            self._seq += 1
            self._logs.append({"seq": self._seq, "t": record["time"].timestamp(), "level": record["level"].name,
                               "where": f"{record['name']}:{record['function']}", "msg": record["message"][:400]})

    # ---- snapshot -------------------------------------------------------
    @staticmethod
    def _ms(a: float | None, b: float | None) -> int | None:
        return None if a is None or b is None else round((a - b) * 1000)

    def _turn_view(self, t: dict[str, Any]) -> dict[str, Any]:
        stop = t.get("t_stop")
        return {
            "session": t["session"], "user": t["user"], "agent": t["agent"], "discarded": bool(t.get("discarded")),
            "started_at": t["t_start"], "speech_ms": self._ms(stop, t["t_start"]),
            "to_transcript_ms": self._ms(t["t_transcript"], stop), "to_agent_text_ms": self._ms(t["t_agent"], stop),
            "to_first_audio_ms": self._ms(t["t_audio"], stop), "to_task_done_ms": self._ms(t["t_done"], stop),
        }

    def snapshot(self, since: int = 0, limit: int = 120) -> dict[str, Any]:
        now = _now()
        with self._lock:
            sessions = []
            for s in self._sessions.values():
                sessions.append({k: v for k, v in s.items() if k != "turn"} | {
                    "active": s["closed_at"] is None,
                    "idle_s": round(now - s["last_activity_at"], 1),
                    "current_turn": self._turn_view(s["turn"]) if s["turn"] and not s["turn"]["done"] else None,
                })
            sessions.sort(key=lambda s: s["connected_at"], reverse=True)
            events = [e for e in self._events if e["seq"] > since][-limit:]
            logs = [e for e in self._logs if e["seq"] > since][-limit:]
            turns = [self._turn_view(t) for t in list(self._turns)[-15:]][::-1]
            return {"now": now, "uptime_s": round(now - self._started_at, 1), "seq": self._seq,
                    "sessions": sessions[:20], "turns": turns, "events": events, "logs": logs}


HUB = DebugHub()
_log_installed = False


def install_log_sink(loguru_logger: Any) -> None:
    global _log_installed
    if not _log_installed:
        loguru_logger.add(HUB.log_sink, level="INFO", enqueue=False)
        _log_installed = True
