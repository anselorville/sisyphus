"""Safe `.env` management, secret masking, and LAN discovery for Sisyphus Settings UI.

Provides a single source of truth for reading and updating user-facing runtime
settings and API keys without requiring manual `.env` file editing. Raw secrets
are NEVER returned to callers; only masked previews and `configured` booleans
are exposed over HTTP.
"""

from __future__ import annotations

import os
import re
import socket
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.config import VALID_ENGINES

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_PATH = REPO_ROOT / ".env"


@dataclass(frozen=True)
class SecretFieldSpec:
    key: str
    label: str
    group: str  # "llm" | "speech" | "search" | "hardware"
    hint: str
    affects_sidecar: bool = False
    affects_gateway: bool = False


SECRET_FIELDS: tuple[SecretFieldSpec, ...] = (
    SecretFieldSpec(
        key="DEEPSEEK_API_KEY",
        label="DeepSeek API Key",
        group="llm",
        hint="默认大脑模型（agent-runtime / 8 角色会话）",
        affects_sidecar=True,
    ),
    SecretFieldSpec(
        key="MINIMAX_API_KEY",
        label="MiniMax API Key",
        group="speech",
        hint="首选低延迟中文语音合成（TTS）与识别（ASR）",
        affects_gateway=True,
    ),
    SecretFieldSpec(
        key="MIMO_API_KEY",
        label="小米 MiMo API Key",
        group="speech",
        hint="备选高性价比语音合成与识别",
        affects_gateway=True,
    ),
    SecretFieldSpec(
        key="GLM_API_KEY",
        label="智谱 GLM API Key",
        group="speech",
        hint="智谱 ASR 识别与 GLM MCP 联网搜索",
        affects_sidecar=True,
        affects_gateway=True,
    ),
    SecretFieldSpec(
        key="BRAVE_SEARCH_API_KEY",
        label="Brave Search API Key",
        group="search",
        hint="多源联网搜索（Brave）",
        affects_sidecar=True,
    ),
    SecretFieldSpec(
        key="TAVILY_API_KEY",
        label="Tavily API Key",
        group="search",
        hint="多源深度检索（Tavily）",
        affects_sidecar=True,
    ),
    SecretFieldSpec(
        key="OPENROUTER_API_KEY",
        label="OpenRouter API Key",
        group="llm",
        hint="OpenRouter 聚合云模型（可选）",
        affects_sidecar=True,
        affects_gateway=True,
    ),
    SecretFieldSpec(
        key="ANTHROPIC_API_KEY",
        label="Anthropic API Key",
        group="llm",
        hint="Claude 备用大模型（可选）",
        affects_sidecar=True,
    ),
    SecretFieldSpec(
        key="CARTESIA_API_KEY",
        label="Cartesia API Key",
        group="speech",
        hint="Cartesia Sonic 低延迟语音合成（可选）",
        affects_gateway=True,
    ),
    SecretFieldSpec(
        key="DEEPGRAM_API_KEY",
        label="Deepgram API Key",
        group="speech",
        hint="Deepgram 语音识别（可选）",
        affects_gateway=True,
    ),
    SecretFieldSpec(
        key="ASSEMBLYAI_API_KEY",
        label="AssemblyAI API Key",
        group="speech",
        hint="AssemblyAI 流式语音识别（可选）",
    ),
    SecretFieldSpec(
        key="SISYPHUS_DEVICE_TOKEN",
        label="硬件设备 Token",
        group="hardware",
        hint="ESP32 /ws/device 鉴权令牌；留空表示局域网免 Token 直连",
    ),
    SecretFieldSpec(
        key="OMLX_API_KEY",
        label="oMLX 本地 API Key",
        group="hardware",
        hint="Mac 本地 oMLX 推理服务密钥（仅本地模式需要）",
    ),
)

SECRET_SPECS_BY_KEY: dict[str, SecretFieldSpec] = {spec.key: spec for spec in SECRET_FIELDS}

VALID_TURN_MODES = ("auto", "manual")
VALID_ROUTING_PROFILES = ("zh-en-mixed", "zh", "en", "balanced")

_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")


def mask_secret(value: str) -> str:
    """Return a safe masked preview of a secret without exposing its body."""
    cleaned = value.strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 8:
        return "••••"
    return f"{cleaned[:4]}••••{cleaned[-4:]}"


def _format_env_value(value: str) -> str:
    """Format a `.env` value cleanly, quoting only when needed."""
    if value == "":
        return ""
    needs_quote = any(ch in value for ch in (' ', '\t', '#', '"', "'", "\n", "\r"))
    if not needs_quote:
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def _read_env_map(env_path: Path) -> dict[str, str]:
    """Parse raw key/value pairs from a `.env` file (without mutating os.environ)."""
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ENV_LINE_RE.match(raw_line)
        if not match:
            continue
        key, raw_val = match.group(1), match.group(2).strip()
        if len(raw_val) >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in ('"', "'"):
            raw_val = raw_val[1:-1]
        values[key] = raw_val
    return values


def update_env_file(env_path: Path, updates: dict[str, str]) -> None:
    """Atomically upsert keys in `.env`, preserving comments and unrelated entries."""
    if not updates:
        return

    existing_lines: list[str] = []
    if env_path.is_file():
        existing_lines = env_path.read_text(encoding="utf-8", errors="replace").splitlines()

    remaining = dict(updates)
    new_lines: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            match = _ENV_LINE_RE.match(line)
            if match and match.group(1) in remaining:
                key = match.group(1)
                val = remaining.pop(key)
                new_lines.append(f"{key}={_format_env_value(val)}")
                continue
        new_lines.append(line)

    if remaining:
        if new_lines and new_lines[-1].strip() != "":
            new_lines.append("")
        for key, val in remaining.items():
            new_lines.append(f"{key}={_format_env_value(val)}")

    content = "\n".join(new_lines) + "\n"
    env_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".env.tmp.", dir=str(env_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(content)
        os.replace(tmp_name, env_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def apply_env_updates_to_process(updates: dict[str, str]) -> None:
    """Apply updated `.env` values directly to `os.environ` for immediate effect."""
    for key, value in updates.items():
        if value == "":
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def detect_lan_ips() -> list[str]:
    """Detect non-loopback IPv4 addresses on this host for ESP32 hardware pairing."""
    candidates: list[str] = []
    for target in ("223.5.5.5", "8.8.8.8"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((target, 80))
                ip = sock.getsockname()[0]
                if ip and not ip.startswith("127.") and ip not in candidates:
                    candidates.append(ip)
        except OSError:
            continue

    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip = str(info[4][0])
            if ip and not ip.startswith("127.") and ip not in candidates:
                candidates.append(ip)
    except OSError:
        pass

    return candidates


def build_secrets_summary(env_path: Path = DEFAULT_ENV_PATH) -> list[dict[str, Any]]:
    """Build masked status entries for all user-configurable secrets."""
    file_map = _read_env_map(env_path)
    entries: list[dict[str, Any]] = []
    for spec in SECRET_FIELDS:
        # Process env reflects live runtime (updated on PUT); fallback to file if present.
        raw = os.environ.get(spec.key)
        if raw is None:
            raw = file_map.get(spec.key, "")
        cleaned = raw.strip()
        entries.append(
            {
                "key": spec.key,
                "label": spec.label,
                "group": spec.group,
                "hint": spec.hint,
                "configured": bool(cleaned),
                "masked": mask_secret(cleaned),
                "affects_sidecar": spec.affects_sidecar,
                "affects_gateway": spec.affects_gateway,
            }
        )
    return entries


def validate_runtime_updates(runtime: dict[str, Any]) -> dict[str, str]:
    """Validate and normalize runtime setting updates into `.env` string values."""
    updates: dict[str, str] = {}
    if "engine" in runtime and runtime["engine"] is not None:
        engine = str(runtime["engine"]).strip().lower()
        if engine not in VALID_ENGINES:
            raise ValueError(f"engine must be one of {VALID_ENGINES}, got {engine!r}")
        updates["ENGINE"] = engine
        # Clear legacy overrides so explicit ENGINE always behaves predictably.
        updates["FORCE_OFFLINE"] = ""
        updates["FORCE_ONLINE"] = ""

    if "turn_mode" in runtime and runtime["turn_mode"] is not None:
        turn_mode = str(runtime["turn_mode"]).strip().lower()
        if turn_mode not in VALID_TURN_MODES:
            raise ValueError(f"turn_mode must be one of {VALID_TURN_MODES}, got {turn_mode!r}")
        updates["TURN_MODE"] = turn_mode

    if "model_routing_profile" in runtime and runtime["model_routing_profile"] is not None:
        profile = str(runtime["model_routing_profile"]).strip()
        if profile not in VALID_ROUTING_PROFILES:
            raise ValueError(
                f"model_routing_profile must be one of {VALID_ROUTING_PROFILES}, got {profile!r}"
            )
        updates["MODEL_ROUTING_PROFILE"] = profile

    if "model_gateway_enabled" in runtime and runtime["model_gateway_enabled"] is not None:
        val = runtime["model_gateway_enabled"]
        enabled = val if isinstance(val, bool) else str(val).strip().lower() in ("true", "1", "yes", "on")
        updates["MODEL_GATEWAY_ENABLED"] = "true" if enabled else "false"

    if "denoise_enabled" in runtime and runtime["denoise_enabled"] is not None:
        val = runtime["denoise_enabled"]
        enabled = val if isinstance(val, bool) else str(val).strip().lower() in ("true", "1", "yes", "on")
        updates["DENOISE_ENABLED"] = "true" if enabled else "false"

    if "omlx_base_url" in runtime and runtime["omlx_base_url"] is not None:
        url = str(runtime["omlx_base_url"]).strip()
        if url and not (url.startswith("http://") or url.startswith("https://")):
            raise ValueError("omlx_base_url must start with http:// or https://")
        updates["OMLX_BASE_URL"] = url

    return updates
