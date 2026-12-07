"""Timeline-based conversation session ledger and session-pinned TTS state.

Unlike transport-level ``conn_id`` (which changes on every WebSocket or WebRTC
reconnect), a ``ConversationSession`` tracks the human-perceived conversation
boundary using wall/monotonic idle gaps:

- Turns within ``idle_timeout_s`` (default 10 minutes, configurable via
  ``SESSION_IDLE_TIMEOUT_SECONDS``) stay in the same conversation session,
  sharing Scribe topic segmentation, role short-term context, and a pinned
  ``(tts_provider, tts_model, tts_voice)`` tuple so the assistant never
  switches voices mid-reply or mid-conversation.
- A wake-up after ``idle_timeout_s`` archives the previous session into the
  bounded ledger history and opens a fresh conversation session.
"""

from __future__ import annotations

import os
import secrets
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

DEFAULT_SESSION_IDLE_TIMEOUT_S = 600.0
_MAX_HISTORY = 50


def _env_idle_timeout_s() -> float:
    raw = os.environ.get("SESSION_IDLE_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return DEFAULT_SESSION_IDLE_TIMEOUT_S
    try:
        value = float(raw)
        return value if value > 0 else DEFAULT_SESSION_IDLE_TIMEOUT_S
    except ValueError:
        return DEFAULT_SESSION_IDLE_TIMEOUT_S


@dataclass
class ConversationSession:
    """One timeline-bounded conversation session for a voice endpoint."""

    session_id: str
    endpoint_key: str
    started_at_wall: float
    started_at_mono: float
    last_active_mono: float
    turn_count: int = 0
    pinned_tts_provider: str | None = None
    pinned_tts_model: str | None = None
    pinned_tts_voice: str | None = None
    ended_at_wall: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "endpoint_key": self.endpoint_key,
            "started_at": self.started_at_wall,
            "ended_at": self.ended_at_wall,
            "turn_count": self.turn_count,
            "tts": {
                "provider": self.pinned_tts_provider,
                "model": self.pinned_tts_model,
                "voice": self.pinned_tts_voice,
            },
        }


class ConversationSessionLedger:
    """Programmatic timeline ledger governing conversation session boundaries."""

    def __init__(
        self,
        *,
        idle_timeout_s: float | None = None,
        mono_clock: Callable[[], float] | None = None,
        wall_clock: Callable[[], float] | None = None,
        max_history: int = _MAX_HISTORY,
    ) -> None:
        self._idle_timeout_s = (
            float(idle_timeout_s)
            if idle_timeout_s is not None and idle_timeout_s > 0
            else _env_idle_timeout_s()
        )
        self._mono = mono_clock or time.monotonic
        self._wall = wall_clock or time.time
        self._active: dict[str, ConversationSession] = {}
        self._history: deque[ConversationSession] = deque(maxlen=max_history)

    @property
    def idle_timeout_s(self) -> float:
        return self._idle_timeout_s

    def _is_expired(self, session: ConversationSession, now_mono: float) -> bool:
        return (now_mono - session.last_active_mono) > self._idle_timeout_s

    def _open_new(self, endpoint_key: str, now_mono: float, now_wall: float) -> ConversationSession:
        existing = self._active.get(endpoint_key)
        if existing is not None:
            existing.ended_at_wall = now_wall
            self._history.append(existing)
        session = ConversationSession(
            session_id=f"conv-{secrets.token_hex(4)}",
            endpoint_key=endpoint_key,
            started_at_wall=now_wall,
            started_at_mono=now_mono,
            last_active_mono=now_mono,
            turn_count=0,
        )
        self._active[endpoint_key] = session
        return session

    def touch_turn(self, endpoint_key: str) -> tuple[ConversationSession, bool]:
        """Record a user turn on ``endpoint_key``.

        Returns ``(session, rotated)`` where ``rotated`` is True when a brand-new
        timeline session was opened (first interaction or previous session aged
        past ``idle_timeout_s``).
        """
        key = endpoint_key.strip() or "default"
        now_mono = self._mono()
        now_wall = self._wall()
        current = self._active.get(key)
        rotated = False
        if current is None or self._is_expired(current, now_mono):
            current = self._open_new(key, now_mono, now_wall)
            rotated = True
        current.last_active_mono = now_mono
        current.turn_count += 1
        return current, rotated

    def current_session(self, endpoint_key: str) -> ConversationSession | None:
        """Return the active (non-expired) session for ``endpoint_key``, if any."""
        key = endpoint_key.strip() or "default"
        current = self._active.get(key)
        if current is None:
            return None
        if self._is_expired(current, self._mono()):
            return None
        return current

    def ensure_active(self, endpoint_key: str) -> ConversationSession:
        """Return active session or open one without incrementing ``turn_count``."""
        key = endpoint_key.strip() or "default"
        now_mono = self._mono()
        now_wall = self._wall()
        current = self._active.get(key)
        if current is None or self._is_expired(current, now_mono):
            current = self._open_new(key, now_mono, now_wall)
        else:
            current.last_active_mono = now_mono
        return current

    def pin_tts(
        self,
        endpoint_key: str,
        *,
        provider: str,
        model: str | None = None,
        voice: str | None = None,
    ) -> ConversationSession:
        """Pin the TTS provider/model/voice on the active conversation session."""
        session = self.ensure_active(endpoint_key)
        if provider:
            session.pinned_tts_provider = provider
        if model:
            session.pinned_tts_model = model
        if voice:
            session.pinned_tts_voice = voice
        return session

    def snapshot(self) -> dict[str, Any]:
        now_mono = self._mono()
        active_list = [
            s.to_dict()
            for s in self._active.values()
            if not self._is_expired(s, now_mono)
        ]
        return {
            "idle_timeout_s": self._idle_timeout_s,
            "active": active_list,
            "recent_closed": [s.to_dict() for s in list(self._history)[-10:]],
        }


SESSION_LEDGER = ConversationSessionLedger()
