"""Reference navigation fixtures: URL/identity can precede real action DOM."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from runner_core.browser import ExistingSession, navigation_entry_ready
from runner_core.engine import Blocked


class NavigationEntryReadiness(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.clock = 0
        self.identity = {"url": "https://example.test/dashboard/target"}
        self.step = {
            "id": "switch-section",
            "op": "click",
            "after": "section_ready",
            "allow_preexisting": True,
        }
        self.session = ExistingSession.__new__(ExistingSession)
        self.session.plan = {
            "environment": "https://example.test/",
            "initial_identity": self.identity,
            "steps": [self.step],
        }
        self.session.project = SimpleNamespace(
            adapter=SimpleNamespace(allows_readonly_navigation=lambda _step: True)
        )
        self.session.state_file = Path(self.temp.name) / "unused-session"
        self.session.preflight = Mock(return_value={"page_url": self.identity["url"]})

    def sleep(self, seconds):
        self.clock += seconds

    def navigate(self, snapshots):
        sequence = iter(snapshots)
        last = snapshots[-1]

        def observe(*_args):
            return next(sequence, last)

        def switched(*_args):
            self.session.last_navigation = {"same_document": True}
            self.session.reference_navigation_attempt = {"receipt": {"dispatched": True}}

        self.session.request = Mock(side_effect=observe)
        switch = Mock(side_effect=switched)
        self.session.project.adapter.switch_existing_reference = switch
        with (
            patch("runner_core.browser.time.monotonic", side_effect=lambda: self.clock),
            patch("runner_core.browser.time.sleep", side_effect=self.sleep),
        ):
            self.session.ensure_bound_page("https://example.test/dashboard/source")
        self.assertEqual(switch.call_count, 1)

    def test_delayed_section_render_does_not_return_identity_only(self):
        pending = {
            "identity_ok": True,
            "ready": True,
            "after": False,
            "candidates": [],
            "wait_diagnostic": {"view": None, "actionable_count": 0},
        }
        target = {**pending, "candidates": [{"id": "fresh-tab"}]}
        self.navigate([pending] * 31 + [target])
        self.assertGreater(self.clock, 5)
        self.assertLess(self.clock, 7)
        self.assertEqual(self.session.request.call_count, 32)
        self.assertEqual(
            self.session.last_navigation["entry_readiness"]["condition"],
            "fresh_actionable_candidates",
        )

    def test_already_active_mode_postcondition_needs_no_click(self):
        self.navigate([{"identity_ok": True, "after": True, "candidates": []}])
        self.assertEqual(self.clock, 0)
        self.assertEqual(
            self.session.last_navigation["entry_readiness"]["condition"],
            "postcondition_observed",
        )

    def test_disabled_or_guard_unready_candidate_does_not_release_navigation(self):
        waiting = {"identity_ok": True, "ready": False, "candidates": [{"id": "x"}]}
        self.navigate([waiting, {**waiting, "ready": True}])
        self.assertEqual(self.session.request.call_count, 2)

    def test_wait_action_retains_its_engine_budget(self):
        self.session.plan["steps"] = [{"id": "wait", "op": "wait"}]
        self.navigate([{"identity_ok": True, "ready": False, "after": False}])
        self.assertEqual(self.clock, 0)
        self.assertEqual(
            self.session.last_navigation["entry_readiness"]["condition"],
            "engine_owned_wait",
        )

    def test_missing_target_remains_bounded_without_navigation_replay(self):
        with self.assertRaisesRegex(Blocked, "BOUND_PAGE_ACTION_NOT_READY"):
            self.navigate([{"identity_ok": True, "ready": True, "candidates": []}])
        self.assertGreaterEqual(self.clock, 30)
        self.assertLess(self.clock, 30.3)
        self.assertEqual(
            self.session.reference_navigation_attempt["entry_readiness"]["candidate_count"],
            0,
        )

    def test_wrong_object_cannot_pass_even_when_target_and_after_are_present(self):
        with self.assertRaisesRegex(Blocked, "BOUND_PAGE_NAVIGATION_TIMEOUT"):
            self.navigate(
                [
                    {
                        "identity_ok": False,
                        "ready": True,
                        "after": True,
                        "candidates": [{"id": "wrong-object"}],
                    }
                ]
            )

    def test_resume_waits_current_unverified_action_not_first_completed_step(self):
        self.session.navigation_entry_step = {"id": "remaining", "op": "click"}
        self.navigate([{"identity_ok": True, "ready": True, "candidates": [{"id": "c"}]}])
        observed_step = self.session.request.call_args.args[1]
        self.assertEqual(observed_step["id"], "remaining")

    def test_completed_route_only_checks_identity(self):
        self.session.navigation_entry_step = None
        self.navigate([{"identity_ok": True, "ready": False, "candidates": []}])
        self.assertEqual(self.clock, 0)

    def test_error_is_not_hidden_by_render_wait(self):
        self.navigate([{"identity_ok": True, "ready": False, "error": "AUTH_REQUIRED"}])
        self.assertEqual(self.clock, 0)
        self.assertEqual(
            self.session.last_navigation["entry_readiness"]["condition"],
            "explicit_diagnostic",
        )

    def test_explicit_diagnostics_do_not_override_identity(self):
        self.assertIsNone(
            navigation_entry_ready(
                self.step,
                {
                    "identity_ok": False,
                    "error": "AUTH_REQUIRED",
                    "after": True,
                },
            )
        )


if __name__ == "__main__":
    unittest.main()
