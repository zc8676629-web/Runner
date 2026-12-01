"""可选辅助模型的检查/费用开关测试，所有 live 调用均注入离线传输。"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import probe_models  # noqa: E402


class AuxiliaryProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.key = self.root / "fixture.key"
        self.key.write_text("offline-only-key")
        self.key.chmod(0o600)
        self.config = {
            "enabled": True,
            "provider": "openai-compatible",
            "base_url": "https://fixture.invalid/v1",
            "endpoint_bound_to": "https://fixture.invalid/v1",
            "model": "receiver-model",
            "key_file": str(self.key),
            "reasoning": {"mode": "none", "request": {"enable_thinking": False}},
        }
        self.path = self.root / "auxiliary.json"
        self.save()

    def save(self):
        self.path.write_text(json.dumps(self.config))
        self.path.chmod(0o600)

    def test_unconfigured_auxiliary_is_disabled_not_an_account_fallback(self):
        with patch.dict(os.environ, {}, clear=True):
            report = probe_models.probe_auxiliary()
        self.assertEqual(report["error_type"], "AUXILIARY_NOT_CONFIGURED")
        self.assertEqual(report["model_calls"], 0)

    def test_check_does_not_read_key_or_call_transport(self):
        with patch.object(Path, "read_text", side_effect=AssertionError("No Key read")):
            report = probe_models.probe_auxiliary(
                config_file=self.path, transport=lambda *_: self.fail("No request")
            )
        self.assertTrue(report["success"])
        self.assertEqual(report["model_calls"], 0)
        self.assertFalse(report["credential_content_read"])

    def test_explicit_live_is_one_small_json_request(self):
        calls = []

        def transport(*args):
            calls.append(args)
            return {
                "model": self.config["model"],
                "choices": [{"message": {"content": '{"text":"ready"}'}}],
                "usage": {},
            }

        result = probe_models.probe_auxiliary(live=True, config_file=self.path, transport=transport)
        self.assertTrue(result["success"])
        self.assertEqual(result["model_calls"], 1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["reasoning_verification"], "configured_rule_usage_unreported")

    def test_missing_rule_is_not_guessed(self):
        self.config["reasoning"] = {"mode": "none"}
        self.save()
        result = probe_models.probe_auxiliary(
            live=True, config_file=self.path, transport=lambda *_: self.fail("No request")
        )
        self.assertEqual(result["error_type"], "NEEDS_PROVIDER_RULE")
        self.assertEqual(result["model_calls"], 0)


if __name__ == "__main__":
    unittest.main()
