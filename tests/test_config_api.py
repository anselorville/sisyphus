"""Tests for unified runtime/secret configuration helpers and /api/config routes."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.api.config import configure_config_router
from app.env_config import DEFAULT_ENV_PATH, mask_secret, update_env_file
from app.server import app


class EnvConfigUnitTests(unittest.TestCase):
    def test_mask_secret_never_leaks_body(self) -> None:
        self.assertEqual(mask_secret(""), "")
        self.assertEqual(mask_secret("   "), "")
        self.assertEqual(mask_secret("short"), "••••")
        self.assertEqual(mask_secret("sk-1234567890abcd"), "sk-1••••abcd")

    def test_update_env_file_preserves_comments_and_other_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "# Header comment\n"
                "UNRELATED_VAR=keep_me\n"
                "MINIMAX_API_KEY=old_key_123456\n"
                "# Tail comment\n",
                encoding="utf-8",
            )
            update_env_file(
                env_file,
                {
                    "MINIMAX_API_KEY": "new_key_abcdef",
                    "TURN_MODE": "manual",
                    "SISYPHUS_DEVICE_TOKEN": "tok with space",
                },
            )
            text = env_file.read_text(encoding="utf-8")
            self.assertIn("# Header comment", text)
            self.assertIn("UNRELATED_VAR=keep_me", text)
            self.assertIn("MINIMAX_API_KEY=new_key_abcdef", text)
            self.assertIn("TURN_MODE=manual", text)
            self.assertIn('SISYPHUS_DEVICE_TOKEN="tok with space"', text)
            self.assertIn("# Tail comment", text)


class ConfigApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env_file = Path(self._tmp.name) / ".env"
        self._env_file.write_text("TURN_MODE=auto\nMINIMAX_API_KEY=mm-secret-9999\n", encoding="utf-8")
        self._saved_env = {
            k: os.environ.get(k)
            for k in (
                "TURN_MODE",
                "ENGINE",
                "FORCE_OFFLINE",
                "FORCE_ONLINE",
                "MINIMAX_API_KEY",
                "DEEPSEEK_API_KEY",
                "DENOISE_ENABLED",
            )
        }
        os.environ["TURN_MODE"] = "auto"
        os.environ["MINIMAX_API_KEY"] = "mm-secret-9999"
        os.environ.pop("DEEPSEEK_API_KEY", None)
        os.environ.pop("DENOISE_ENABLED", None)
        configure_config_router(app, env_path=self._env_file)
        self.client = TestClient(app)

    def tearDown(self) -> None:
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        configure_config_router(app, env_path=DEFAULT_ENV_PATH)
        self._tmp.cleanup()

    def test_get_config_masks_secrets_and_exposes_lan_urls(self) -> None:
        with (
            patch("app.api.config.fetch_gateway_pool_status", new=AsyncMock(return_value={"warm_minimax_slots": 2})),
            patch("app.api.config.detect_lan_ips", return_value=["192.168.1.65"]),
        ):
            resp = self.client.get("/api/config")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["runtime"]["turn_mode"], "auto")
        self.assertTrue(data["runtime"]["denoise_enabled"])
        self.assertEqual(data["network"]["device_ws_urls"], ["ws://192.168.1.65:7860/ws/device"])
        self.assertTrue(data["services"]["gateway"]["reachable"])
        self.assertEqual(data["services"]["gateway"]["warm_minimax_slots"], 2)

        by_key = {item["key"]: item for item in data["secrets"]}
        self.assertTrue(by_key["MINIMAX_API_KEY"]["configured"])
        self.assertEqual(by_key["MINIMAX_API_KEY"]["masked"], "mm-s••••9999")
        self.assertNotIn("mm-secret-9999", resp.text)
        self.assertFalse(by_key["DEEPSEEK_API_KEY"]["configured"])

    def test_put_config_persists_runtime_and_secrets_and_reloads_gateway(self) -> None:
        with (
            patch("app.api.config.reload_gateway_pool", new=AsyncMock(return_value=True)) as mock_reload,
            patch("app.api.config.fetch_gateway_pool_status", new=AsyncMock(return_value={"warm_minimax_slots": 2})),
            patch("app.api.config.detect_lan_ips", return_value=["192.168.1.65"]),
        ):
            resp = self.client.put(
                "/api/config",
                json={
                    "runtime": {"turn_mode": "manual", "engine": "cloud", "denoise_enabled": False},
                    "secrets": {
                        "DEEPSEEK_API_KEY": "ds-live-key-1234",
                        "MINIMAX_API_KEY": "",
                    },
                },
            )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["runtime"]["turn_mode"], "manual")
        self.assertEqual(data["runtime"]["engine"], "cloud")
        self.assertFalse(data["runtime"]["denoise_enabled"])
        self.assertTrue(data["gateway_reloaded"])
        self.assertTrue(data["sidecar_restart_recommended"])
        mock_reload.assert_awaited_once()

        by_key = {item["key"]: item for item in data["secrets"]}
        self.assertTrue(by_key["DEEPSEEK_API_KEY"]["configured"])
        self.assertEqual(by_key["DEEPSEEK_API_KEY"]["masked"], "ds-l••••1234")
        self.assertFalse(by_key["MINIMAX_API_KEY"]["configured"])

        written = self._env_file.read_text(encoding="utf-8")
        self.assertIn("DEEPSEEK_API_KEY=ds-live-key-1234", written)
        self.assertIn("MINIMAX_API_KEY=", written)
        self.assertIn("TURN_MODE=manual", written)
        self.assertIn("DENOISE_ENABLED=false", written)

    def test_put_config_rejects_unknown_secret_and_invalid_runtime(self) -> None:
        resp_bad_key = self.client.put("/api/config", json={"secrets": {"PATH": "/evil"}})
        self.assertEqual(resp_bad_key.status_code, 400)

        resp_bad_engine = self.client.put("/api/config", json={"runtime": {"engine": "invalid"}})
        self.assertEqual(resp_bad_engine.status_code, 400)


if __name__ == "__main__":
    unittest.main()
