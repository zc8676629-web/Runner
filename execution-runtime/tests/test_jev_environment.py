import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import launch_queue
from runner_core.jev_environment import (
    PINNED_MODEL,
    JevEnvironmentError,
    launch_environment,
    launch_settings,
    preflight_plan,
    prepare_model,
)
from runner_core.target_judgment import select_target


class Tests(unittest.TestCase):
    def select(self, transport=None):
        self.events = []
        return select_target(
            step={"id": "test", "op": "click", "target": {"name": "生成 PPT"}},
            page={"url": "https://fixture/current"},
            candidates=[{"id": "c0", "label": "生成 PPT"}],
            emit=lambda event, **values: self.events.append((event, values)),
            transport=transport,
        )

    def test_missing_dependency_has_no_request_and_zero_calls(self):
        with patch(
            "runner_core.jev_environment.importlib.import_module",
            side_effect=ModuleNotFoundError("secret dependency context"),
        ):
            result = self.select()
        self.assertEqual(result["model_call_count"], 0)
        self.assertEqual(result["environment_code"], "JEV_DEPENDENCY_NOT_READY")
        self.assertEqual([e[0] for e in self.events], ["jev_target_response"])
        self.assertNotIn("secret", json.dumps(self.events))

    def test_missing_or_unreadable_key_has_zero_transport_calls(self):
        for error in (ValueError("secret token"), PermissionError("secret path")):
            model = SimpleNamespace(typesafe_key=Mock(side_effect=error), post_json=Mock())
            with (
                self.subTest(error=type(error).__name__),
                patch("runner_core.jev_environment.importlib.import_module", return_value=model),
            ):
                result = self.select()
                self.assertEqual(result["model_call_count"], 0)
                self.assertEqual(result["environment_code"], "JEV_CREDENTIAL_NOT_READY")
                model.post_json.assert_not_called()
                self.assertNotIn("secret", json.dumps(self.events))

    def test_real_transport_failure_counts_one_and_redacts_provider_error(self):
        model = SimpleNamespace(
            typesafe_key=Mock(return_value="fixture-private-key"),
            post_json=Mock(side_effect=RuntimeError("Authorization fixture-private-key")),
        )
        with patch("runner_core.jev_environment.importlib.import_module", return_value=model):
            result = self.select()
        self.assertEqual(result["model_call_count"], 1)
        self.assertEqual(result["reason"], "provider_error")
        model.post_json.assert_called_once()
        self.assertNotIn("fixture-private-key", json.dumps(self.events))
        self.assertNotIn("Authorization", json.dumps(self.events))

    def test_preflight_imports_real_package_and_never_requests(self):
        model = SimpleNamespace(typesafe_key=Mock(return_value="fixture"), post_json=Mock())
        with patch(
            "runner_core.jev_environment.importlib.import_module", return_value=model
        ) as load:
            prepare_model()
        load.assert_called_once_with("jev_ultrafast.model")
        model.post_json.assert_not_called()

    def test_preflight_plan_fails_before_route_when_key_missing(self):
        with (
            patch.dict(os.environ, {"TYPESAFE_MODEL": PINNED_MODEL}),
            patch(
                "runner_core.jev_environment.importlib.import_module",
                return_value=SimpleNamespace(typesafe_key=Mock(side_effect=ValueError("private"))),
            ),
            self.assertRaisesRegex(JevEnvironmentError, "JEV_CREDENTIAL_NOT_READY"),
        ):
            preflight_plan({"steps": [{"allow_jev": True}]})

    def test_formal_run_checks_environment_before_browser_or_run_directory(self):
        import run

        for code in ("JEV_DEPENDENCY_NOT_READY", "JEV_CREDENTIAL_NOT_READY"):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                plan = root / "plan.json"
                plan.write_text(json.dumps({"steps": [{"allow_jev": True}]}))
                with (
                    patch.object(
                        sys,
                        "argv",
                        ["run.py", "--plan", str(plan), "--run-dir", str(root / "not-created")],
                    ),
                    patch.object(run, "validate"),
                    patch(
                        "runner_core.jev_environment.preflight_plan",
                        side_effect=JevEnvironmentError(code),
                    ),
                    patch.object(run, "ExistingSession") as browser,
                    self.assertRaisesRegex(JevEnvironmentError, code),
                ):
                    run.main()
                browser.assert_not_called()
                self.assertFalse((root / "not-created").exists())

    def test_unpinned_model_is_rejected_without_import_or_transport(self):
        with (
            patch.dict(os.environ, {"TYPESAFE_MODEL": "jev-latest"}),
            patch("runner_core.jev_environment.prepare_model") as probe,
            self.assertRaisesRegex(JevEnvironmentError, "JEV_MODEL_NOT_PINNED"),
        ):
            preflight_plan({"steps": [{"allow_jev": True}]})
        probe.assert_not_called()

    def test_readonly_plan_without_jev_does_not_need_credentials(self):
        with patch("runner_core.jev_environment.prepare_model") as probe:
            self.assertEqual(
                preflight_plan({"steps": [{"op": "wait"}]}),
                {"status": "NOT_REQUIRED", "model_call_count": 0},
            )
        probe.assert_not_called()

    def test_injected_transport_does_not_read_real_credential(self):
        response = {"answers": {"target": {}}}
        answer = {"choice": "c0", "confidence": 1, "probabilities": {"c0": 1, "none_match": 0}}
        model = SimpleNamespace(
            typesafe_key=Mock(side_effect=AssertionError("not needed")),
            validate_choice=Mock(return_value=answer),
        )
        with patch("runner_core.jev_environment.importlib.import_module", return_value=model):
            result = self.select(transport=lambda body: response)
        self.assertEqual(result["model_call_count"], 1)
        self.assertEqual(result["candidate_id"], "c0")
        model.typesafe_key.assert_not_called()

    def test_launcher_keeps_venv_symlink_and_uses_selected_key_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "jev_ultrafast").mkdir()
            python = root / "venv-python"
            python.symlink_to(sys.executable)
            settings = launch_settings(
                {
                    "jev_runtime": {
                        "python": str(python),
                        "jev_project": str(root),
                        "key_file": str(root / "existing.key"),
                        "model": PINNED_MODEL,
                    }
                }
            )
            self.assertEqual(settings["python"], str(python))
            env = launch_environment(settings, root, {"TYPESAFE_API_KEY": "stale-secret"})
            self.assertNotIn("TYPESAFE_API_KEY", env)
            self.assertEqual(env["TYPESAFE_KEY_FILE"], str(root / "existing.key"))
            self.assertEqual(env["TYPESAFE_MODEL"], PINNED_MODEL)

    def test_check_only_launcher_cannot_start_queue(self):
        settings = {"python": sys.executable, "jev_project": "/fixture", "key_file": "/fixture/key"}
        with (
            patch("launch_queue.load_project", return_value=SimpleNamespace(config={})),
            patch("launch_queue.launch_settings", return_value=settings),
            patch(
                "launch_queue.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=0, stdout='{"status":"READY","model_call_count":0}'
                ),
            ),
            patch("launch_queue.os.execve") as execute,
            patch("builtins.print"),
        ):
            self.assertEqual(launch_queue.main(["--root", "/fixture", "--check-only"]), 0)
        execute.assert_not_called()

    def test_failed_probe_never_starts_queue_or_echoes_stderr(self):
        settings = {"python": sys.executable, "jev_project": "/fixture", "key_file": "/fixture/key"}
        with (
            patch("launch_queue.load_project", return_value=SimpleNamespace(config={})),
            patch("launch_queue.launch_settings", return_value=settings),
            patch(
                "launch_queue.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=1, stdout="secret failure", stderr="Authorization private"
                ),
            ),
            patch("launch_queue.os.execve") as execute,
            patch("builtins.print") as output,
        ):
            self.assertEqual(launch_queue.main(["--root", "/fixture"]), 2)
        execute.assert_not_called()
        self.assertNotIn("secret", str(output.call_args))
        self.assertNotIn("Authorization", str(output.call_args))

    def test_ready_launcher_execs_existing_python_with_inherited_queue_environment(self):
        settings = {"python": sys.executable, "jev_project": "/fixture", "key_file": "/fixture/key"}
        with (
            patch("launch_queue.load_project", return_value=SimpleNamespace(config={})),
            patch("launch_queue.launch_settings", return_value=settings),
            patch(
                "launch_queue.subprocess.run",
                return_value=SimpleNamespace(
                    returncode=0, stdout='{"status":"READY","model_call_count":0}'
                ),
            ),
            patch("launch_queue.os.execve") as execute,
        ):
            launch_queue.main(["--root", "/fixture/queue"])
        executable, argv, env = execute.call_args.args
        self.assertEqual(executable, sys.executable)
        self.assertIn("/fixture/queue", argv)
        self.assertEqual(env["TYPESAFE_KEY_FILE"], "/fixture/key")
        self.assertEqual(env["TYPESAFE_MODEL"], PINNED_MODEL)


if __name__ == "__main__":
    unittest.main()
