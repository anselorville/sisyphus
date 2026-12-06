"""Tests for voice-agent-lab capability manifest contract & import endpoint."""

from __future__ import annotations

import json
import tempfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app import model_providers as model_providers_module
from app import model_settings as model_settings_module
from app.capability_import import CapabilityImportError, import_capability_manifest
from app.config import load_settings
from app.server import app

REPO = Path(__file__).resolve().parent.parent


def test_import_real_minimax_tts_manifest_promotes_priority_and_params() -> None:
    manifest = json.loads((REPO / "docs/minimax/voice-capability-1784391256/manifest.json").read_text())
    base = load_settings()
    settings = replace(base, minimax_api_key="mm-test-key", mimo_api_key="mi-test-key")

    with tempfile.TemporaryDirectory() as tmp:
        providers_path = Path(tmp) / "model_providers.json"
        settings_path = Path(tmp) / "model_settings.json"
        providers_path.write_text(
            json.dumps(
                {
                    "mode": "cloud",
                    "cloud": {
                        "speech": {
                            "provider": "mimo",
                            "model": "mimo-v2.5-tts",
                            "priority": ["mimo", "minimax", "cartesia"],
                        }
                    },
                }
            )
        )

        with (
            patch.object(model_providers_module, "_DEFAULT_PATH", providers_path),
            patch.object(model_settings_module, "_DEFAULT_PATH", settings_path),
        ):
            res = import_capability_manifest(manifest, settings)
            assert res["ok"] is True
            assert res["capability"] == "speech"
            assert res["provider"] == "minimax"
            assert res["model"] == "speech-2.8-hd"
            assert res["api_key_configured"] is True
            assert res["applied_parameters"] == {
                "voice": "male-qn-badao-jingpin",
                "speed": 1.0,
            }

            saved_providers = json.loads(providers_path.read_text())
            assert saved_providers["cloud"]["speech"]["provider"] == "minimax"
            assert saved_providers["cloud"]["speech"]["priority"][0] == "minimax"
            assert "mimo" in saved_providers["cloud"]["speech"]["priority"]
            assert "cartesia" in saved_providers["cloud"]["speech"]["priority"]

            saved_settings = json.loads(settings_path.read_text())
            assert saved_settings["cloud:speech"]["voice"] == "male-qn-badao-jingpin"
            assert saved_settings["cloud:speech"]["speed"] == 1.0


def test_import_real_zhipu_asr_manifest() -> None:
    manifest = json.loads((REPO / "docs/zhipu/voice-capability-1784645068/manifest.json").read_text())
    base = load_settings()
    settings = replace(base, zhipu_api_key="")

    with tempfile.TemporaryDirectory() as tmp:
        providers_path = Path(tmp) / "model_providers.json"
        settings_path = Path(tmp) / "model_settings.json"
        with (
            patch.object(model_providers_module, "_DEFAULT_PATH", providers_path),
            patch.object(model_settings_module, "_DEFAULT_PATH", settings_path),
        ):
            res = import_capability_manifest(manifest, settings)
            assert res["capability"] == "transcription"
            assert res["provider"] == "zhipu"
            assert res["model"] == "glm-asr-2512"
            assert res["api_key_env"] == "GLM_API_KEY"
            saved_providers = json.loads(providers_path.read_text())
            assert saved_providers["cloud"]["transcription"]["provider"] == "zhipu"
            assert saved_providers["cloud"]["transcription"]["priority"][0] == "zhipu"


def test_import_capability_rejects_invalid_manifests() -> None:
    settings = load_settings()
    bad_cases = [
        {"schema_version": 2, "kind": "tts", "provider": "minimax", "model": "speech-2.8-hd"},
        {"schema_version": 1, "kind": "llm", "provider": "deepseek", "model": "deepseek-flash"},
        {"schema_version": 1, "kind": "tts", "provider": "edge_tts", "model": "auto"},
        {"schema_version": 1, "kind": "asr", "provider": "zhipu", "model": ""},
    ]
    for case in bad_cases:
        try:
            import_capability_manifest(case, settings)
            raise AssertionError(f"Expected CapabilityImportError for {case}")
        except CapabilityImportError:
            pass


def test_import_capability_http_endpoint() -> None:
    manifest = json.loads((REPO / "docs/minimax/voice-capability-1784391256/manifest.json").read_text())
    with tempfile.TemporaryDirectory() as tmp:
        providers_path = Path(tmp) / "model_providers.json"
        settings_path = Path(tmp) / "model_settings.json"
        with (
            patch.object(model_providers_module, "_DEFAULT_PATH", providers_path),
            patch.object(model_settings_module, "_DEFAULT_PATH", settings_path),
            patch("app.api.providers.reload_gateway_pool", new=AsyncMock(return_value=True)),
        ):
            client = TestClient(app)
            ok = client.post("/api/model-providers/import-capability", json=manifest)
            assert ok.status_code == 200
            body = ok.json()
            assert body["ok"] is True
            assert body["provider"] == "minimax"

            bad = client.post(
                "/api/model-providers/import-capability",
                json={"schema_version": 99, "kind": "tts", "provider": "minimax", "model": "x"},
            )
            assert bad.status_code == 400
