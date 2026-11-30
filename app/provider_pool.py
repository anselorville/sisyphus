"""Priority-ordered, Mandarin-fitness and efficiency-aware provider pooling."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from app.config import Settings

DEFAULT_SPEECH_PRIORITY: tuple[str, ...] = (
    "minimax",
    "mimo",
    "VoxCPM2-CUDA",
    "cartesia",
    "edge_tts",
    "openrouter",
)

DEFAULT_TRANSCRIPTION_PRIORITY: tuple[str, ...] = (
    "minimax",
    "mimo",
    "zhipu",
    "openrouter",
    "deepgram",
    "assemblyai",
)


@dataclass(frozen=True)
class FitnessPrior:
    mandarin_fit: float
    efficiency_prior: float
    target_latency_ms: float


@dataclass(frozen=True)
class RoutingWeights:
    mandarin_fit: float = 0.45
    efficiency: float = 0.40
    priority: float = 0.15


@dataclass(frozen=True)
class RoutingPolicy:
    profile: str = "zh-en-mixed"
    strategy: str = "adaptive_mandarin_hedged"
    hedge_after_tts_ms: int = 500
    hedge_after_asr_ms: int = 1000
    attempt_timeout_tts_ms: int = 8000
    attempt_timeout_asr_ms: int = 10000
    warm_pool_size: int = 2
    weights: RoutingWeights | None = None
    provider_preferences: dict[str, dict[str, object]] = field(default_factory=dict)

    def effective_weights(self, profile_override: str | None = None) -> RoutingWeights:
        if self.weights is not None:
            return self.weights
        prof = profile_override or self.profile
        if prof == "en":
            return RoutingWeights(mandarin_fit=0.10, efficiency=0.70, priority=0.20)
        if prof == "balanced":
            return RoutingWeights(mandarin_fit=0.25, efficiency=0.55, priority=0.20)
        return RoutingWeights()


def baseline_fitness(capability: str, provider: str, profile: str = "zh-en-mixed") -> FitnessPrior:
    """Business-preference prior for Mandarin+English accuracy and latency."""
    is_mandarin = profile in ("zh-en-mixed", "zh")
    if capability == "speech":
        table = {
            "minimax": FitnessPrior(96.0 if is_mandarin else 88.0, 95.0, 500.0),
            "mimo": FitnessPrior(92.0 if is_mandarin else 85.0, 84.0, 1200.0),
            "VoxCPM2-CUDA": FitnessPrior(90.0 if is_mandarin else 80.0, 84.0, 1200.0),
            "edge_tts": FitnessPrior(78.0, 60.0, 1500.0),
            "cartesia": FitnessPrior(72.0, 42.0, 2000.0),
            "openrouter": FitnessPrior(65.0, 30.0, 2500.0),
        }
        return table.get(provider, FitnessPrior(60.0, 50.0, 1500.0))

    table = {
        "zhipu": FitnessPrior(96.0 if is_mandarin else 82.0, 92.0, 900.0),
        "mimo": FitnessPrior(95.0 if is_mandarin else 88.0, 90.0, 900.0),
        "minimax": FitnessPrior(93.0 if is_mandarin else 85.0, 92.0, 900.0),
        "openrouter": FitnessPrior(76.0, 62.0, 1500.0),
        "deepgram": FitnessPrior(68.0 if is_mandarin else 92.0, 65.0, 1500.0),
        "assemblyai": FitnessPrior(42.0 if is_mandarin else 92.0, 35.0, 1500.0),
    }
    return table.get(provider, FitnessPrior(60.0, 50.0, 1500.0))


def classify_error_kind(error: str) -> str:
    """Classify provider error text into auth/quota/rate_limit/transient."""
    low = error.lower()
    if any(
        tok in low
        for tok in ("401", "unauthorized", "invalid api key", "invalid_key", "403", "forbidden")
    ):
        return "auth"
    if any(
        tok in low
        for tok in ("1113", "2056", "余额不足", "资源包", "insufficient", "quota", "credit", "billing")
    ):
        return "quota"
    if "429" in low or "rate limit" in low or "rate_limit" in low or "too many requests" in low:
        return "rate_limit"
    return "transient"


@dataclass
class _HealthRecord:
    calls: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    cooldown_until: float = 0.0
    ewma_ms: float | None = None
    last_error: str | None = None


class ProviderPoolHealth:
    """Thread-safe health, efficiency EWMA & Mandarin-aware ranking tracker."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        base_cooldown_s: float = 15.0,
        max_cooldown_s: float = 180.0,
        quota_cooldown_s: float = 1800.0,
    ) -> None:
        self._clock = clock or time.monotonic
        self._base_cooldown_s = base_cooldown_s
        self._max_cooldown_s = max_cooldown_s
        self._quota_cooldown_s = quota_cooldown_s
        self._lock = threading.Lock()
        self._records: dict[str, _HealthRecord] = {}

    def is_available(self, provider_id: str) -> bool:
        now = self._clock()
        with self._lock:
            rec = self._records.get(provider_id)
            return rec is None or now >= rec.cooldown_until

    def record_success(self, provider_id: str, latency_ms: float | None = None) -> None:
        with self._lock:
            rec = self._records.setdefault(provider_id, _HealthRecord())
            rec.calls += 1
            rec.consecutive_failures = 0
            rec.cooldown_until = 0.0
            rec.last_error = None
            if latency_ms is not None and latency_ms >= 0:
                rec.ewma_ms = (
                    latency_ms
                    if rec.ewma_ms is None
                    else rec.ewma_ms * 0.7 + latency_ms * 0.3
                )

    def record_failure(self, provider_id: str, error: str) -> None:
        now = self._clock()
        kind = classify_error_kind(error)
        with self._lock:
            rec = self._records.setdefault(provider_id, _HealthRecord())
            rec.calls += 1
            rec.failures += 1
            rec.consecutive_failures += 1
            rec.last_error = error
            if kind in ("auth", "quota"):
                backoff = self._quota_cooldown_s
            else:
                base = 30.0 if kind == "rate_limit" else self._base_cooldown_s
                backoff = min(
                    base * (2 ** max(0, rec.consecutive_failures - 1)),
                    self._max_cooldown_s,
                )
            rec.cooldown_until = now + backoff

    def ordered_candidates(self, priority_list: list[str]) -> list[str]:
        """Return candidates in strict priority order, deferring cooled-down providers last."""
        now = self._clock()
        healthy: list[str] = []
        cooled: list[str] = []
        with self._lock:
            for pid in priority_list:
                rec = self._records.get(pid)
                if rec is None or now >= rec.cooldown_until:
                    healthy.append(pid)
                else:
                    cooled.append(pid)
        return healthy + cooled

    def rank_candidates(
        self,
        capability: str,
        priority_list: list[str],
        policy: RoutingPolicy | None = None,
        *,
        profile_override: str | None = None,
    ) -> list[dict[str, object]]:
        """Rank candidates by availability, Mandarin fit, live efficiency EWMA, and priority."""
        eff_policy = policy or RoutingPolicy()
        profile = profile_override or eff_policy.profile
        weights = eff_policy.effective_weights(profile)
        strict = eff_policy.strategy == "strict_priority"
        is_mandarin_scene = profile in ("zh-en-mixed", "zh")
        total = max(1, len(priority_list))
        now = self._clock()

        with self._lock:
            rows: list[tuple[int, dict[str, object]]] = []
            for idx, pid in enumerate(priority_list):
                rec = self._records.get(pid)
                cooldown_remaining_s = (
                    max(0.0, rec.cooldown_until - now) if rec is not None else 0.0
                )
                available = cooldown_remaining_s <= 0.0
                prior = baseline_fitness(capability, pid, profile)
                pref = eff_policy.provider_preferences.get(pid) or {}
                mandarin_fit = float(pref.get("mandarin_fit", prior.mandarin_fit))
                eff_prior = float(pref.get("efficiency_prior", prior.efficiency_prior))

                calls = rec.calls if rec is not None else 0
                ewma_ms = rec.ewma_ms if rec is not None else None
                if ewma_ms is not None and calls > 0:
                    live_eff = max(0.0, min(100.0, 100.0 * math.exp(-ewma_ms / prior.target_latency_ms)))
                    alpha = min(1.0, calls / 5.0)
                    efficiency_score = (1.0 - alpha) * eff_prior + alpha * live_eff
                else:
                    efficiency_score = eff_prior

                priority_score = max(0.0, 100.0 - idx * (100.0 / total))
                failure_penalty = (rec.consecutive_failures if rec is not None else 0) * 8.0
                composite_score = (
                    priority_score
                    if strict
                    else max(
                        0.0,
                        min(
                            100.0,
                            weights.mandarin_fit * mandarin_fit
                            + weights.efficiency * efficiency_score
                            + weights.priority * priority_score
                            - failure_penalty,
                        ),
                    )
                )
                mandarin_demoted = (not strict) and is_mandarin_scene and mandarin_fit < 50.0

                rows.append(
                    (
                        idx,
                        {
                            "provider": pid,
                            "available": available,
                            "cooldown_remaining_s": round(cooldown_remaining_s, 2),
                            "calls": calls,
                            "failures": rec.failures if rec is not None else 0,
                            "consecutive_failures": rec.consecutive_failures if rec is not None else 0,
                            "ewma_ms": round(ewma_ms, 1) if ewma_ms is not None else None,
                            "mandarin_fit": round(mandarin_fit, 1),
                            "efficiency_score": round(efficiency_score, 1),
                            "priority_score": round(priority_score, 1),
                            "composite_score": round(composite_score, 1),
                            "mandarin_demoted": mandarin_demoted,
                            "last_error": rec.last_error if rec is not None else None,
                        },
                    )
                )

        if strict:
            rows.sort(key=lambda item: (not item[1]["available"], item[0]))
        else:
            rows.sort(
                key=lambda item: (
                    not item[1]["available"],
                    bool(item[1]["mandarin_demoted"]),
                    -float(item[1]["composite_score"]),
                    item[0],
                )
            )
        return [row for _, row in rows]

    def snapshot(
        self,
        priority_list: list[str],
        *,
        capability: str | None = None,
        policy: RoutingPolicy | None = None,
    ) -> list[dict[str, object]]:
        if capability is not None:
            return self.rank_candidates(capability, priority_list, policy)
        now = self._clock()
        with self._lock:
            rows: list[dict[str, object]] = []
            for pid in priority_list:
                rec = self._records.get(pid)
                cooldown_remaining_s = (
                    max(0.0, rec.cooldown_until - now) if rec is not None else 0.0
                )
                rows.append(
                    {
                        "provider": pid,
                        "available": rec is None or now >= rec.cooldown_until,
                        "cooldown_remaining_s": round(cooldown_remaining_s, 2),
                        "calls": rec.calls if rec is not None else 0,
                        "failures": rec.failures if rec is not None else 0,
                        "consecutive_failures": rec.consecutive_failures if rec is not None else 0,
                        "ewma_ms": round(rec.ewma_ms, 1) if rec and rec.ewma_ms is not None else None,
                        "last_error": rec.last_error if rec is not None else None,
                    }
                )
            return rows

    def reset(self) -> None:
        with self._lock:
            self._records.clear()


SPEECH_POOL_HEALTH = ProviderPoolHealth()
TRANSCRIPTION_POOL_HEALTH = ProviderPoolHealth()


def is_provider_configured(settings: Settings, capability: str, provider: str) -> bool:
    """Whether `provider` has the credentials/endpoint required to serve `capability`."""
    if capability == "speech":
        if provider == "mimo":
            return bool(settings.mimo_api_key)
        if provider == "minimax":
            return bool(settings.minimax_api_key)
        if provider == "cartesia":
            return bool(settings.cartesia_api_key)
        if provider == "edge_tts":
            return True
        if provider == "openrouter":
            return bool(settings.openrouter_api_key and settings.openrouter_tts_models)
        if provider == "VoxCPM2-CUDA":
            return bool(settings.voxcpm2_cuda_base_url)
        return False

    if capability == "transcription":
        if provider == "zhipu":
            return bool(settings.zhipu_api_key)
        if provider == "minimax":
            return bool(settings.minimax_api_key)
        if provider == "mimo":
            return bool(settings.mimo_api_key)
        if provider == "assemblyai":
            return bool(settings.assemblyai_api_key)
        if provider == "deepgram":
            return bool(settings.deepgram_api_key)
        if provider == "openrouter":
            return bool(settings.openrouter_api_key and settings.openrouter_asr_models)
        return False

    return False


def merge_priority_order(
    *,
    primary: str | None,
    configured_priority: list[str] | tuple[str, ...] | None,
    env_priority: tuple[str, ...],
    default_priority: tuple[str, ...],
    allowed: tuple[str, ...],
) -> list[str]:
    """Build a deduplicated priority list from primary + configured/env/default tiers."""
    allowed_set = set(allowed)
    seen: set[str] = set()
    ordered: list[str] = []

    def _add(item: str | None) -> None:
        if not item or item in seen or item not in allowed_set:
            return
        seen.add(item)
        ordered.append(item)

    _add(primary)
    if configured_priority:
        for item in configured_priority:
            _add(item)
    if env_priority:
        for item in env_priority:
            _add(item)
    for item in default_priority:
        _add(item)
    for item in allowed:
        _add(item)
    return ordered
