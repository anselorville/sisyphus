"""The environment block a hardware terminal gets with every turn."""

from __future__ import annotations

from datetime import UTC, datetime

import app.device_context as device_context
from app.device_context import build_device_context


def _hello() -> dict[str, str]:
    return {
        "device_id": "e8:3d:c1:f1:c2:04",
        "board": "esp32-s3-n16r8-kit",
        "fw": "fc60478",
        "ssid": "CMCC-GMZU",
        "ip": "192.168.1.174",
    }


def test_block_carries_location_timezone_and_local_time(monkeypatch):
    monkeypatch.delenv("VOICE_HOME_CITY", raising=False)
    monkeypatch.delenv("VOICE_TIMEZONE", raising=False)
    monkeypatch.setattr(
        device_context,
        "_ip_geo",
        lambda: {
            "country": "中国",
            "regionName": "上海市",
            "city": "上海",
            "timezone": "Asia/Shanghai",
        },
    )
    monkeypatch.setattr(device_context, "_system_timezone", lambda: "Asia/Shanghai")

    context = build_device_context(_hello())
    block = context.prompt_block(datetime(2026, 12, 5, 18, 3, tzinfo=UTC))

    assert "设备: 马库斯" in block
    assert "esp32-s3-n16r8-kit" in block
    assert "CMCC-GMZU / 192.168.1.174" in block
    # An IP guess is labelled so the agent can hedge instead of asserting it.
    assert "位置: 上海市 上海（中国）（IP 推测，可能不准）" in block
    assert "时区: Asia/Shanghai" in block
    # 18:03 UTC is 02:03 the next day in Shanghai, which is what "明天" means.
    assert "现在: 2026-12-06 02:03 周日" in block
    assert "单位: 摄氏度" in block


def test_home_city_override_wins_over_ip_guess(monkeypatch):
    monkeypatch.setenv("VOICE_HOME_CITY", "杭州")
    monkeypatch.setenv("VOICE_TIMEZONE", "Asia/Shanghai")
    monkeypatch.setattr(
        device_context,
        "_ip_geo",
        lambda: {
            "country": "美国",
            "regionName": "Utah",
            "city": "Provo",
            "timezone": "America/Denver",
        },
    )

    context = build_device_context(_hello())
    block = context.prompt_block(datetime(2026, 12, 5, 0, 0, tzinfo=UTC))

    assert context.city == "杭州"
    assert "位置: 杭州" in block
    assert "Provo" not in block
    assert "（IP 推测" not in block
    assert "现在: 2026-12-05 08:00 周六" in block


def test_host_timezone_beats_the_tunnel_exit(monkeypatch):
    monkeypatch.delenv("VOICE_HOME_CITY", raising=False)
    monkeypatch.delenv("VOICE_TIMEZONE", raising=False)
    monkeypatch.setattr(
        device_context,
        "_ip_geo",
        lambda: {"country": "美国", "regionName": "Utah", "city": "Provo", "timezone": "America/Denver"},
    )
    monkeypatch.setattr(device_context, "_system_timezone", lambda: "Asia/Shanghai")

    block = build_device_context(_hello()).prompt_block(datetime(2026, 12, 5, 0, 0, tzinfo=UTC))

    assert "时区: Asia/Shanghai" in block
    assert "现在: 2026-12-05 08:00" in block


def test_tunnel_exit_is_not_mistaken_for_the_room(monkeypatch):
    monkeypatch.delenv("VOICE_HOME_CITY", raising=False)
    monkeypatch.delenv("VOICE_TIMEZONE", raising=False)
    monkeypatch.setattr(
        device_context,
        "_ip_geo",
        lambda: {"country": "美国", "regionName": "Utah", "city": "Provo", "timezone": "America/Denver"},
    )
    monkeypatch.setattr(device_context, "_system_timezone", lambda: "America/New_York")

    block = build_device_context(_hello()).prompt_block(datetime(2026, 12, 5, tzinfo=UTC))

    assert "Provo" not in block
    assert "位置: 未知" in block


def test_unknown_location_is_stated_not_invented(monkeypatch):
    monkeypatch.delenv("VOICE_HOME_CITY", raising=False)
    monkeypatch.delenv("VOICE_TIMEZONE", raising=False)
    monkeypatch.setattr(device_context, "_ip_geo", lambda: {})
    monkeypatch.setattr(device_context, "_system_timezone", lambda: "UTC")

    block = build_device_context(_hello()).prompt_block(datetime(2026, 12, 5, tzinfo=UTC))

    assert "位置: 未知" in block
    assert "默认按上述位置" in block
