import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from runner_core.auxiliary_jobs import (
    AuxiliaryJobs,
    _redact,
    read_job_records,
    validate_result,
)

FAKE_HELPER = """
import json
import time
class CodexTextClient:
    def send(self, message):
        pass
    def request(self, method, params, deadline):
        self.send({"method": method, "params": params})
        return {}
    def close(self):
        pass
    def generate(self, context, instructions):
        self.request("thread/start", {}, 0)
        self.request("turn/start", {}, 0)
        mode = context["fixed_context"].get("fixture", "ok")
        if mode == "slow":
            time.sleep(30)
        if mode == "failed":
            raise RuntimeError("fixture provider failed Bearer secret-value")
        result = {"artifact_sha256": context["artifact_sha256"], "findings": []}
        if mode == "bad_hash":
            result["artifact_sha256"] = "wrong"
        usage = {"inputTokens": 10, "outputTokens": 8, "reasoningOutputTokens": 1 if mode == "reasoning" else 0}
        return json.dumps(result), {"model": "fixture-model", "provider": "fixture-not-live", "reasoning_effort": "none", "latency_ms": 4, "usage": usage}
"""


class AuxiliaryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.aux_config = self.root / "auxiliary.json"
        self.aux_config.write_text(
            json.dumps(
                {
                    "enabled": True,
                    "provider": "codex-subscription",
                    "model": "fixture-model",
                    "reasoning": {"mode": "none"},
                    "codex_binary": sys.executable,
                }
            )
        )
        self.aux_config.chmod(0o600)
        environment = patch.dict(os.environ, {"RUNNER_AUX_CONFIG": str(self.aux_config)})
        environment.start()
        self.addCleanup(environment.stop)
        self.helper = self.root / "fake_helper.py"
        self.helper.write_text(FAKE_HELPER)
        self.artifact = self.root / "manuscript.md"
        self.artifact.write_text("# 第一章\n当前品牌为蒙牛。\n")
        self.sha = hashlib.sha256(self.artifact.read_bytes()).hexdigest()
        self.jobs = AuxiliaryJobs(self.root / "auxiliary", helper_module_path=self.helper)
        self.inputs = {
            "identity": {"object_id": "scheme-1", "url": "https://example.test/scheme-1"},
            "artifact_path": self.artifact,
            "artifact_sha256": self.sha,
            "runtime_version": "fixture-v1",
        }

    def wait_for(self, predicate, job_id="job-1"):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            state = self.jobs.poll(job_id)
            if predicate(state):
                return state
            time.sleep(0.01)
        self.fail("Fixture worker did not finish")

    def test_background_complete_real_request_count_and_idempotent_receipt(self):
        started = time.monotonic()
        receipt = self.jobs.submit("job-1", **self.inputs)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(receipt["model_calls"], 0)
        state = self.wait_for(lambda value: value["status"] == "completed")
        self.assertEqual(state["model_calls"], 1)
        self.assertEqual(state["accepted_turns"], 1)
        self.assertEqual(state["usage"]["reasoningOutputTokens"], 0)
        self.assertIsNone(state["case_verdict"])
        self.assertTrue(state["artifact_current"])
        self.assertEqual(self.jobs.submit("job-1", **self.inputs)["model_calls"], 1)
        self.assertEqual(len(read_job_records(self.jobs.root)), 1)
        self.assertTrue((self.jobs.root / "job-1" / "response.json").exists())

    def test_single_slot_across_managers_does_not_start_second_job(self):
        self.jobs.submit("job-1", **self.inputs, context={"fixture": "slow"})
        self.wait_for(lambda value: value["model_calls"] == 1)
        other = AuxiliaryJobs(self.jobs.root, helper_module_path=self.helper)
        self.assertEqual(other.submit("job-2", **self.inputs)["status"], "busy")
        self.assertFalse((self.jobs.root / "job-2").exists())
        self.assertEqual(self.jobs.finish("job-1", cancel=True)["status"], "cancelled")

    def test_failure_after_dispatch_is_counted_without_retry_and_redacted(self):
        self.jobs.submit("job-1", **self.inputs, context={"fixture": "failed"})
        state = self.wait_for(lambda value: value["status"] == "failed")
        self.assertEqual(state["model_calls"], 1)
        self.assertEqual(state["review_status"], "unreviewed")
        self.assertNotIn("secret-value", state["error"])
        self.assertEqual(
            self.jobs.submit("job-1", **self.inputs, context={"fixture": "failed"})["model_calls"],
            1,
        )

    def test_deadline_poll_is_bounded_and_does_not_replay(self):
        self.jobs.submit("job-1", **self.inputs, context={"fixture": "slow"})
        self.wait_for(lambda value: value["model_calls"] == 1)
        process_path = self.jobs.root / "job-1" / "process.json"
        process = json.loads(process_path.read_text())
        process["deadline_epoch"] = time.time() - 1
        process_path.write_text(json.dumps(process))
        started = time.monotonic()
        state = self.jobs.poll("job-1")
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(state["status"], "timeout")
        self.assertEqual(state["model_calls"], 1)
        self.jobs.finish("job-1")

    def test_existing_job_rejects_changed_review_inputs(self):
        self.jobs.submit("job-1", **self.inputs)
        self.wait_for(lambda value: value["status"] == "completed")
        with self.assertRaisesRegex(ValueError, "idempotency"):
            self.jobs.submit("job-1", **self.inputs, context={"new": "data"})

    def test_hash_mismatch_before_submit_does_not_claim_job_or_call(self):
        with self.assertRaisesRegex(ValueError, "hash"):
            self.jobs.submit("job-1", **dict(self.inputs, artifact_sha256="wrong"))
        self.assertEqual(read_job_records(self.jobs.root), [])

    def test_returned_hash_and_nonzero_reasoning_rejected(self):
        for mode in ("bad_hash", "reasoning"):
            with self.subTest(mode=mode):
                job_id = "job-" + mode
                self.jobs.submit(job_id, **self.inputs, context={"fixture": mode})
                state = self.wait_for(lambda value: value["status"] == "failed", job_id)
                self.assertEqual(state["model_calls"], 1)
                self.assertEqual(state["review_status"], "unreviewed")
                self.jobs.finish(job_id)

    def test_changed_artifact_cannot_be_current_review(self):
        self.jobs.submit("job-1", **self.inputs)
        self.wait_for(lambda value: value["status"] == "completed")
        self.artifact.write_text("new artifact")
        self.assertEqual(self.jobs.poll("job-1")["review_status"], "stale")

    def test_quote_must_exist_and_envelope_cannot_smuggle_verdict(self):
        request = {"artifact_sha256": self.sha, "artifact_text": self.artifact.read_text()}
        result = {
            "artifact_sha256": self.sha,
            "findings": [
                {
                    "id": "F1",
                    "chapter": "第一章",
                    "quote": "当前品牌为蒙牛。",
                    "reason": "fixture",
                    "evidence_gap": "需复核",
                }
            ],
        }
        self.assertEqual(validate_result(result, request), result)
        result["findings"][0]["quote"] = "imagined text"
        with self.assertRaisesRegex(ValueError, "absent"):
            validate_result(result, request)
        with self.assertRaises(ValueError):
            validate_result({"artifact_sha256": self.sha, "findings": [], "PASS": True}, request)

    def test_diagnostic_redaction_and_empty_report(self):
        self.assertNotIn(
            "secret", _redact('authorization="secret" refresh_token:secret Bearer secret')
        )
        self.assertEqual(read_job_records(self.root / "missing"), [])


if __name__ == "__main__":
    unittest.main()
