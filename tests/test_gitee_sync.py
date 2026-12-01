"""Gitee 接入的离线协议测试：所有 HTTP 都使用注入传输，不请求真实服务。"""

import copy
import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import gitee_sync as api  # noqa: E402


class GiteeSyncTests(unittest.TestCase):
    """覆盖显式契约、完整分页、审批绑定、单次提交及未知结果不重放。"""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.key = self.root / "fake-token"
        self.key.write_text("offline-token-never-real")
        self.key.chmod(0o600)
        self.config = {
            "schema": 1,
            "status": "READY",
            "base_url": "https://api.example.invalid/v1",
            "allowed_origins": ["https://api.example.invalid"],
            "token_file": str(self.key),
            "token_header": "Authorization",
            "token_prefix": "Bearer ",
            "operations": {
                "list": {"method": "GET", "path": "/issues", "query": {}},
                "detail": {
                    "method": "GET",
                    "path": "/issues/{number}",
                    "path_params": {"number": {"$binding": "number"}},
                },
                "create": {
                    "method": "POST",
                    "path": "/issues",
                    "required_payload_fields": [["title"], ["description"]],
                    "ownership_fields": {"assignee": ["assignee_id"], "priority": ["priority"]},
                    "readback": {
                        "operation": "detail",
                        "bindings": {"number": {"response_path": ["number"]}},
                        "matches": [
                            {"response_path": [key], "payload_path": [key]}
                            for key in ("title", "description", "assignee_id", "priority")
                        ],
                    },
                },
            },
        }
        self.payload = {
            "title": "原始缺陷标题",
            "description": "**【前置条件】**\n正文逐字保留\n",
            "assignee_id": "receiver-selected",
            "priority": 2,
        }
        self.payload_file = self.root / "payload.json"
        self.payload_file.write_text(json.dumps(self.payload, ensure_ascii=False, indent=4) + "\n")
        self.approval_file = self.root / "approval.json"
        self.journal = self.root / "submission.json"
        self.output = self.root / "context.json"
        self.requests = []
        self.responses = []
        self.approve()

    def tearDown(self):
        self.temporary.cleanup()

    def approve(self):
        raw = self.payload_file.read_bytes()
        body = api.post_body(self.config["operations"]["create"], json.loads(raw), raw)
        self.approval = {
            "confirmed": True,
            "approval_id": "current-user-approval-fixture",
            "operation": "create",
            "method": "POST",
            "target": api.target_url(self.config, self.config["operations"]["create"]),
            "payload_sha256": hashlib.sha256(raw).hexdigest(),
            "body_sha256": hashlib.sha256(body).hexdigest(),
            "journal": str(self.journal.resolve()),
        }
        self.approval_file.write_text(json.dumps(self.approval))

    def transport(self, request, timeout):
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        status, value = response
        return status, json.dumps(value).encode()

    def submit(self):
        return api.submit(
            self.config,
            "create",
            self.payload_file,
            self.approval_file,
            self.journal,
            transport=self.transport,
        )

    def test_check_reads_no_token_and_sends_no_network(self):
        config_file = self.root / "config.json"
        config_file.write_text(json.dumps(self.config))
        with (
            patch.object(Path, "read_text", side_effect=AssertionError("Token must not be read")),
            patch("gitee_sync.http_transport", side_effect=AssertionError("No HTTP in check")),
            redirect_stdout(io.StringIO()) as output,
        ):
            code = api.main(["--config", str(config_file), "--check"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output.getvalue())["requests"], 0)

    def test_template_status_cannot_be_used_for_requests(self):
        self.config["status"] = "NEEDS_CONFIGURATION"
        with self.assertRaisesRegex(api.SyncError, "NEEDS_CONFIGURATION"):
            api.read_context(self.config, "list", self.output, transport=self.transport)
        self.assertEqual(self.requests, [])

    def test_https_and_explicit_origin_are_required(self):
        self.config["base_url"] = "http://api.example.invalid"
        with self.assertRaises(api.SyncError):
            api.validate_config(self.config)
        self.config["base_url"] = "https://other.example.invalid"
        with self.assertRaisesRegex(api.SyncError, "BASE_ORIGIN_NOT_ALLOWED"):
            api.validate_config(self.config)

    def test_credentials_in_url_are_rejected(self):
        self.config["base_url"] = "https://fixture-user:fixture-pass@api.example.invalid"
        with self.assertRaises(api.SyncError):
            api.validate_config(self.config)
        self.config["base_url"] = "https://api.example.invalid"
        self.config["operations"]["list"]["query"] = {"access_token": "bad"}
        with self.assertRaisesRegex(api.SyncError, "CREDENTIAL_QUERY_FORBIDDEN"):
            api.validate_config(self.config)

    def test_token_must_be_private_regular_file(self):
        self.key.chmod(0o644)
        with self.assertRaisesRegex(api.SyncError, "TOKEN_FILE_NOT_PRIVATE"):
            api.validate_config(self.config)
        self.key.chmod(0o600)
        link = self.root / "link"
        link.symlink_to(self.key)
        self.config["token_file"] = str(link)
        with self.assertRaisesRegex(api.SyncError, "TOKEN_NOT_REGULAR_FILE"):
            api.validate_config(self.config)

    def paginate(self, *, limit=5):
        self.config["operations"]["list"]["pagination"] = {
            "items_path": ["data", "items"],
            "page_param": "page",
            "page_start": 1,
            "page_size_param": "per_page",
            "page_size": 2,
            "next_path": ["data", "next"],
            "limit": limit,
        }

    def test_complete_pagination_is_published_atomically(self):
        self.paginate()
        self.responses = [
            (200, {"data": {"items": [{"id": 1}, {"id": 2}], "next": 2}}),
            (200, {"data": {"items": [{"id": 3}], "next": None}}),
        ]
        result = api.read_context(self.config, "list", self.output, transport=self.transport)
        saved = json.loads(self.output.read_text())
        self.assertEqual(result["requests"], 2)
        self.assertEqual([row["id"] for row in saved["items"]], [1, 2, 3])
        self.assertEqual(len(saved["pages"]), 2)
        self.assertIn("page=2", self.requests[1].full_url)
        self.assertEqual(self.output.stat().st_mode & 0o777, 0o600)

    def test_failed_read_preserves_prior_complete_output(self):
        self.paginate()
        self.output.write_text("prior-complete-output")
        self.responses = [
            (200, {"data": {"items": [{"id": 1}], "next": 2}}),
            (403, {"error": "private token details"}),
        ]
        with self.assertRaisesRegex(api.SyncError, "HTTP_REQUEST_REJECTED"):
            api.read_context(self.config, "list", self.output, transport=self.transport)
        self.assertEqual(self.output.read_text(), "prior-complete-output")

    def test_pagination_limit_does_not_publish_partial_result(self):
        self.paginate(limit=1)
        self.responses = [(200, {"data": {"items": [1], "next": 2}})]
        with self.assertRaisesRegex(api.SyncError, "INCOMPLETE"):
            api.read_context(self.config, "list", self.output, transport=self.transport)
        self.assertFalse(self.output.exists())

    def test_external_next_url_is_never_followed(self):
        self.paginate()
        self.responses = [(200, {"data": {"items": [1], "next": "https://other.invalid/leak"}})]
        with self.assertRaisesRegex(api.SyncError, "NEXT_MUST_BE_PAGE_NOT_URL"):
            api.read_context(self.config, "list", self.output, transport=self.transport)
        self.assertEqual(len(self.requests), 1)

    def test_read_operation_cannot_execute_post(self):
        with self.assertRaisesRegex(api.SyncError, "OPERATION_METHOD_MISMATCH"):
            api.read_context(self.config, "create", self.output, transport=self.transport)
        self.assertEqual(self.requests, [])

    def test_submit_preserves_raw_payload_and_confirms_only_after_get(self):
        self.responses = [(201, {"number": 7}), (200, self.payload)]
        result = self.submit()
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual([req.method for req in self.requests], ["POST", "GET"])
        self.assertEqual(self.requests[0].data, self.payload_file.read_bytes())
        self.assertEqual(self.requests[1].full_url, "https://api.example.invalid/v1/issues/7")
        self.assertNotIn(self.key.read_text(), json.dumps(result))

    def test_approval_binds_operation_target_and_exact_raw_body(self):
        for field in ("operation", "target", "body_sha256", "payload_sha256"):
            value = copy.deepcopy(self.approval)
            value[field] = "wrong"
            self.approval_file.write_text(json.dumps(value))
            with self.assertRaisesRegex(api.SyncError, "APPROVAL_TARGET_OR_BODY_MISMATCH"):
                self.submit()
        self.assertEqual(self.requests, [])
        self.assertFalse(self.journal.exists())

    def test_posted_owner_and_priority_are_explicit(self):
        raw = self.payload_file.read_bytes()
        payload = json.loads(raw)
        del payload["priority"]
        with self.assertRaisesRegex(api.SyncError, "MAPPED_FIELD_MISSING"):
            api.post_body(self.config["operations"]["create"], payload, raw)

    def test_mapping_preserves_text_and_cannot_drop_owner_fields(self):
        operation = self.config["operations"]["create"]
        operation["body_mapping"] = {
            "summary": ["title"],
            "body": ["description"],
            "owner": ["assignee_id"],
            "importance": ["priority"],
        }
        mapped = json.loads(api.post_body(operation, self.payload, self.payload_file.read_bytes()))
        self.assertEqual(mapped["body"], self.payload["description"])
        del operation["body_mapping"]["importance"]
        with self.assertRaisesRegex(api.SyncError, "OWNERSHIP_FIELDS_OMITTED"):
            api.post_body(operation, self.payload, self.payload_file.read_bytes())

    def test_unknown_post_is_persisted_and_never_replayed(self):
        self.responses = [TimeoutError("Bearer private error")]
        result = self.submit()
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(json.loads(self.journal.read_text())["requests"], 1)
        with self.assertRaisesRegex(api.SyncError, "NEVER_REPLAY"):
            self.submit()
        self.assertEqual(len(self.requests), 1)
        self.assertNotIn("Bearer", self.journal.read_text())

    def test_arm_is_written_before_the_post(self):
        def transport(request, timeout):
            self.assertEqual(json.loads(self.journal.read_text())["status"], "armed")
            return 201, json.dumps({"number": 7}).encode()

        self.config["operations"]["create"].pop("readback")
        result = api.submit(
            self.config,
            "create",
            self.payload_file,
            self.approval_file,
            self.journal,
            transport=transport,
        )
        self.assertEqual(result["status"], "submitted_unverified")

    def test_missing_readback_is_submitted_unverified(self):
        self.config["operations"]["create"].pop("readback")
        self.responses = [(201, {"number": 7})]
        self.assertEqual(self.submit()["status"], "submitted_unverified")
        self.assertEqual(len(self.requests), 1)

    def test_different_readback_text_is_not_confirmed(self):
        actual = {**self.payload, "description": "server changed the body"}
        self.responses = [(201, {"number": 7}), (200, actual)]
        result = self.submit()
        self.assertEqual(result["status"], "submitted_unverified")
        self.assertEqual(result["readback"], "READBACK_FIELDS_DIFFER")

    def test_failed_readback_never_repeats_post(self):
        self.responses = [(201, {"number": 7}), (500, {"error": "private"})]
        self.assertEqual(self.submit()["status"], "submitted_unverified")
        self.assertEqual([req.method for req in self.requests], ["POST", "GET"])

    def test_reconcile_is_read_only_and_uses_original_payload(self):
        self.responses = [(201, {"number": 7}), (500, {})]
        self.submit()
        self.responses = [(200, self.payload)]
        result = api.reconcile(self.config, "create", self.journal, transport=self.transport)
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual([req.method for req in self.requests], ["POST", "GET", "GET"])

    def test_reconcile_does_not_accept_changed_payload_or_config(self):
        self.responses = [TimeoutError()]
        self.submit()
        self.payload_file.write_text("{}")
        with self.assertRaisesRegex(api.SyncError, "PAYLOAD_CHANGED"):
            api.reconcile(self.config, "create", self.journal, transport=self.transport)
        self.assertEqual(len(self.requests), 1)

    def test_explicit_human_confirmation_is_required(self):
        self.approval["confirmed"] = False
        self.approval_file.write_text(json.dumps(self.approval))
        with self.assertRaisesRegex(api.SyncError, "CURRENT_HUMAN_APPROVAL_REQUIRED"):
            self.submit()
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.requests, [])

    def test_path_traversal_and_header_injection_are_rejected(self):
        self.config["operations"]["list"]["path"] = "/%2e%2e/admin"
        with self.assertRaisesRegex(api.SyncError, "UNSAFE_API_PATH"):
            api.validate_config(self.config)
        self.config["operations"]["list"]["path"] = "/issues"
        self.config["token_prefix"] = "Bearer \r\nX-Leak: "
        with self.assertRaisesRegex(api.SyncError, "INVALID_TOKEN_PREFIX"):
            api.validate_config(self.config)

    def test_pagination_cycle_does_not_replace_prior_output(self):
        self.paginate()
        self.output.write_text("prior")
        self.responses = [(200, {"data": {"items": [1], "next": 1}})]
        with self.assertRaisesRegex(api.SyncError, "PAGINATION_CYCLE"):
            api.read_context(self.config, "list", self.output, transport=self.transport)
        self.assertEqual(self.output.read_text(), "prior")

    def test_unknown_can_only_be_confirmed_by_unique_readback(self):
        back = self.config["operations"]["create"]["readback"]
        back["bindings"] = {"title": {"payload_path": ["title"]}}
        back["unique_items_path"] = ["items"]
        self.config["operations"]["detail"] = {
            "method": "GET",
            "path": "/search",
            "query": {"title": {"$binding": "title"}},
        }
        self.responses = [TimeoutError()]
        self.assertEqual(self.submit()["status"], "unknown")
        self.responses = [(200, {"items": [self.payload]})]
        result = api.reconcile(self.config, "create", self.journal, transport=self.transport)
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual([request.method for request in self.requests], ["POST", "GET"])

    def test_approval_cannot_be_reused_with_another_submission_journal(self):
        with self.assertRaisesRegex(api.SyncError, "APPROVAL_TARGET_OR_BODY_MISMATCH"):
            api.submit(
                self.config,
                "create",
                self.payload_file,
                self.approval_file,
                self.root / "another-journal.json",
                transport=self.transport,
            )
        self.assertEqual(self.requests, [])

    def test_read_output_cannot_overwrite_the_token(self):
        with self.assertRaisesRegex(api.SyncError, "OUTPUT_CANNOT_REPLACE_TOKEN_FILE"):
            api.read_context(self.config, "list", self.key, transport=self.transport)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.key.read_text(), "offline-token-never-real")

    def test_redirects_are_disabled_in_real_transport(self):
        handler = api.NoRedirect()
        self.assertIsNone(
            handler.redirect_request(None, None, 302, "fixture", {}, "https://other.invalid")
        )

    def test_path_bindings_are_encoded_and_cannot_change_origin(self):
        operation = self.config["operations"]["detail"]
        url = api.target_url(self.config, operation, bindings={"number": "//evil.invalid/a"})
        self.assertIn("%2F%2Fevil.invalid%2Fa", url)
        self.assertTrue(url.startswith(self.config["base_url"]))

    def test_duplicate_search_results_are_not_confirmed(self):
        back = self.config["operations"]["create"]["readback"]
        back["unique_items_path"] = ["items"]
        self.responses = [(201, {"number": 7}), (200, {"items": [self.payload, self.payload]})]
        result = self.submit()
        self.assertEqual(result["status"], "submitted_unverified")
        self.assertEqual(result["readback"], "READBACK_NOT_UNIQUE")


if __name__ == "__main__":
    unittest.main()
