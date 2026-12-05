"""Session context for the hardware voice terminal.

The board knows almost nothing about the world it sits in: no RTC, no
location, no city. Without that, every weather question turns into "which
city?" -- the agent has to ask, the user has to answer, and a one-shot
voice turn becomes two.

So the backend resolves what it can at connect time (the network the device
joined, and where that network is on the planet) and hands the agent a
short environment block with each final transcript. The block is generated
here rather than in TypeScript so the wording lives in one place and can be
unit-tested.

Location resolution order:
  1. VOICE_HOME_CITY, an explicit override for people whose IP geolocates
     somewhere else (VPN, CGNAT, a shared uplink). Time comes from
     VOICE_TIMEZONE, else the host's own timezone, because the terminal sits
     with the host.
  2. IP geolocation of the network's public address, cached for 12 hours,
     labelled as a guess in the block -- a VPN exit makes it wrong.
  3. Nothing -- the block says the location is unknown and the agent may
     ask.

Timezone always prefers the host: a machine whose traffic leaves through a
tunnel still keeps the wall clock the user lives by.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import time
import urllib.request
from dataclasses import dataclass
from typing import Any

_GEO_URL = (
    "http://ip-api.com/json/?lang=zh-CN"
    "&fields=status,country,regionName,city,timezone"
)
_GEO_TIMEOUT_S = 2.5
_GEO_TTL_S = 12 * 3600
_GEO_CACHE_KEY = "public"
_GEO_CACHE: dict[str, tuple[float, dict[str, str]]] = {}

_WEEKDAYS = "一二三四五六日"


@dataclass
class DeviceContext:
    """What the board is, where it is, and what time it is there."""

    device_id: str = ""
    board: str = ""
    firmware: str = ""
    ssid: str = ""
    ip: str = ""
    city: str = ""
    region: str = ""
    country: str = ""
    timezone: str = ""
    locale: str = "zh-CN"
    units: str = "metric"
    # "home" when VOICE_HOME_CITY supplied the city, "ip" when it is only a
    # geolocation guess, "" when nothing is known.
    location_source: str = ""

    def prompt_block(self, now: dt.datetime | None = None) -> str:
        """The [环境] block prepended to every turn from this device."""
        local_now = _local_now(now, self.timezone)
        lines = ["[环境]"]
        device = "马库斯"
        details = [d for d in (self.board, f"固件 {self.firmware}" if self.firmware else "") if d]
        if details:
            device += f"（{'，'.join(details)}）"
        lines.append(f"设备: {device}")

        network = self.ssid or "未知网络"
        if self.ip:
            network += f" / {self.ip}"
        lines.append(f"网络: {network}")

        parts = [p for p in (self.region, self.city) if p]
        if len(parts) == 2 and parts[0] == parts[1]:
            parts = parts[1:]
        place = " ".join(parts)
        if place:
            suffix = f"（{self.country}）" if self.country else ""
            guess = "（IP 推测，可能不准）" if self.location_source == "ip" else ""
            lines.append(f"位置: {place}{suffix}{guess}")
        else:
            lines.append("位置: 未知（未配置家庭城市，IP 定位没有结果或不可信）")

        if self.timezone:
            lines.append(f"时区: {self.timezone}")
        lines.append(f"现在: {local_now.strftime('%Y-%m-%d %H:%M')} 周{_WEEKDAYS[local_now.weekday()]}")
        unit = "摄氏度" if self.units == "metric" else "华氏度"
        lines.append(f"语言: 中文；单位: {unit}")
        lines.append(
            "规则: 天气、时间、附近这类问题默认按上述位置和现在的时间回答；"
            "用户明确说出别的城市时以用户为准。"
        )
        return "\n".join(lines)


def _local_now(now: dt.datetime | None, timezone: str) -> dt.datetime:
    base = now or dt.datetime.now(dt.UTC)
    if timezone:
        try:
            from zoneinfo import ZoneInfo

            return base.astimezone(ZoneInfo(timezone))
        except Exception:
            pass
    return base.astimezone()


def _ip_geo() -> dict[str, str]:
    """Best-effort geolocation of this host's public address, cached."""
    cached = _GEO_CACHE.get(_GEO_CACHE_KEY)
    if cached is not None and time.time() - cached[0] < _GEO_TTL_S:
        return cached[1]

    data: dict[str, str] = {}
    try:
        with urllib.request.urlopen(_GEO_URL, timeout=_GEO_TIMEOUT_S) as response:
            payload = json.loads(response.read().decode("utf-8"))
        if isinstance(payload, dict) and payload.get("status") == "success":
            data = {
                key: str(payload.get(key) or "")
                for key in ("country", "regionName", "city", "timezone")
            }
    except Exception:
        data = {}
    _GEO_CACHE[_GEO_CACHE_KEY] = (time.time(), data)
    return data


def build_device_context(hello: dict[str, Any]) -> DeviceContext:
    """Build the context from a device `hello`, resolving location once."""
    context = DeviceContext(
        device_id=str(hello.get("device_id") or ""),
        board=str(hello.get("board") or ""),
        firmware=str(hello.get("fw") or ""),
        ssid=str(hello.get("ssid") or ""),
        ip=str(hello.get("ip") or ""),
    )

    geo = _ip_geo()
    context.region = geo.get("regionName", "")
    context.country = geo.get("country", "")
    context.timezone = (
        os.getenv("VOICE_TIMEZONE", "").strip()
        or _system_timezone()
        or geo.get("timezone", "")
    )

    override = os.getenv("VOICE_HOME_CITY", "").strip()
    if override:
        # The explicit home city is the whole answer: a region or country
        # guessed from a tunnel exit would contradict it.
        context.city = override
        context.region = ""
        context.country = ""
        context.location_source = "home"
    else:
        context.city = geo.get("city", "")
        context.location_source = "ip" if context.city else ""
        if (
            context.location_source == "ip"
            and context.timezone
            and geo.get("timezone")
            and context.timezone != geo["timezone"]
        ):
            # The public address exits in a different timezone from the room
            # the terminal sits in -- almost always a tunnel or a remote
            # uplink. A wrong city is worse than none: the agent would
            # confidently answer weather for wherever the VPN lands.
            context.city = ""
            context.region = ""
            context.country = ""
            context.location_source = ""

    return context


def _system_timezone() -> str:
    """The host's IANA timezone, read from the /etc/localtime symlink."""
    try:
        target = os.readlink("/etc/localtime")
    except OSError:
        return ""
    marker = "zoneinfo/"
    index = target.find(marker)
    return target[index + len(marker) :] if index >= 0 else ""
