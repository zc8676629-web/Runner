import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from runner_core.auxiliary_hook import start_review
from runner_core.execution_report import summarize


class AuxiliaryHookTests(unittest.TestCase):
    def test_actual_bound_export_is_submitted_once_without_waiting(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "runs" / "case"
            out.mkdir(parents=True)
            identity = {"object_id": "own", "url": "https://fixture/own"}
            state = {
                "identity": identity,
                "actions": {
                    "export": {
                        "status": "verified",
                        "facts": {"export": {"url": identity["url"], "text": "# 本方案\n正文"}},
                    }
                },
            }
            plan = {
                "auxiliary_review": {"kind": "manuscript_consistency", "timeout_s": 45},
                "inputs": {"product": "固定输入"},
                "action_pin": {"version": "test"},
            }
            with patch("runner_core.auxiliary_jobs.AuxiliaryJobs") as jobs:
                jobs.return_value.submit.return_value = {"status": "queued", "model_calls": 0}
                receipt = start_review(plan, state, out)
                self.assertEqual(receipt["status"], "queued")
                self.assertEqual(start_review(plan, state, out), receipt)
                jobs.return_value.submit.assert_called_once()
                call = jobs.return_value.submit.call_args.kwargs
                self.assertEqual(call["identity"], identity)
                self.assertEqual(
                    call["artifact_sha256"],
                    hashlib.sha256(Path(call["artifact_path"]).read_bytes()).hexdigest(),
                )
                jobs.return_value.poll.assert_not_called()

    def test_optional_io_failure_does_not_change_completed_route(self):
        with tempfile.TemporaryDirectory() as temp:
            state = {"status": "completed", "identity": {"url": "own"}, "actions": {}}
            with patch("runner_core.auxiliary_hook.atomic_json", side_effect=OSError("disk")):
                result = start_review(
                    {"auxiliary_review": {"kind": "manuscript_consistency"}}, state, temp
                )
            self.assertEqual(result["reason"], "AUXILIARY_START_FAILED")
            self.assertEqual(state["status"], "completed")

    def test_changed_artifact_creates_new_bound_review_and_preserves_old(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "runs" / "case"
            out.mkdir(parents=True)
            state = {
                "identity": {"object_id": "own", "url": "own"},
                "actions": {
                    "export": {
                        "status": "verified",
                        "facts": {"export": {"url": "own", "text": "first"}},
                    }
                },
            }
            plan = {"auxiliary_review": {"kind": "manuscript_consistency"}}
            with patch("runner_core.auxiliary_jobs.AuxiliaryJobs") as jobs:
                jobs.return_value.submit.side_effect = lambda *a, **kw: {
                    "status": "queued",
                    "model_calls": 0,
                }
                first = start_review(plan, state, out)
                state["actions"]["export"]["facts"]["export"]["text"] = "second"
                second = start_review(plan, state, out)
            self.assertNotEqual(first["job_id"], second["job_id"])
            self.assertEqual(Path(first["artifact_path"]).read_text(), "first")
            self.assertEqual(Path(second["artifact_path"]).read_text(), "second")

    def test_changed_fixed_context_does_not_reuse_old_receipt(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "runs" / "case"
            out.mkdir(parents=True)
            state = {
                "identity": {"object_id": "own", "url": "own"},
                "actions": {
                    "export": {
                        "status": "verified",
                        "facts": {"export": {"url": "own", "text": "same"}},
                    }
                },
            }
            plan = {
                "auxiliary_review": {"kind": "manuscript_consistency"},
                "inputs": {"product": "A"},
            }
            with patch("runner_core.auxiliary_jobs.AuxiliaryJobs") as jobs:
                jobs.return_value.submit.side_effect = lambda *a, **kw: {
                    "status": "queued",
                    "model_calls": 0,
                }
                first = start_review(plan, state, out)
                plan["inputs"]["product"] = "B"
                second = start_review(plan, state, out)
            self.assertNotEqual(first["job_id"], second["job_id"])
            self.assertEqual(first["artifact_path"], second["artifact_path"])

    def test_other_scheme_export_cannot_start_model_job(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp)
            result = start_review(
                {"auxiliary_review": {"kind": "manuscript_consistency"}},
                {
                    "identity": {"url": "https://fixture/own"},
                    "actions": {
                        "x": {
                            "status": "verified",
                            "facts": {"export": {"url": "https://fixture/other", "text": "other"}},
                        }
                    },
                },
                out,
            )
            self.assertEqual(result["model_calls"], 0)
            self.assertEqual(result["reason"], "NO_BOUND_ACTUAL_MANUSCRIPT")
            self.assertEqual(json.loads((out / "auxiliary-receipt.json").read_text()), result)

    def test_report_counts_real_requests_including_failed_not_queued(self):
        report = summarize(
            {"steps": []},
            {},
            "fixture",
            auxiliary_jobs=[
                {"status": "queued", "model_calls": 0},
                {"status": "failed", "model_calls": 1},
                {"status": "completed", "model_calls": 1},
            ],
        )
        self.assertEqual(report["text_helper_model_calls"], 2)
        self.assertEqual(report["cases"], [])
        self.assertEqual(report["confirmed_product_findings"], [])


if __name__ == "__main__":
    unittest.main()
