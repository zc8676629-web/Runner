"""离线验证逐叶前端资格、受控路径、部署版本与旧schema兼容边界。"""

import copy
import hashlib
import json

import pytest

from runner_core.engine import Blocked, digest
from runner_core.frontend_gate import require_ready, validate_scoped_readiness


@pytest.fixture
def scoped(tmp_path):
    def artifact(name, content):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = content if isinstance(content, bytes) else json.dumps(content).encode()
        path.write_bytes(data)
        return {"path": name, "sha256": hashlib.sha256(data).hexdigest()}

    scripts = ["/assets/main-build123.js"]
    version = digest(sorted(scripts))
    observed_at = "2026-10-29T12:00:00Z"
    environment = "https://neutral.example.test"
    version_proof = artifact(
        "proof/version.json",
        {
            "version": version,
            "observed_at": observed_at,
            "environment": environment,
            "source": "same-origin module entry asset",
            "entry_scripts": scripts,
        },
    )
    sources = {
        "observer": artifact("qualification/observer.py", b"stable product observer"),
        "core": artifact("qualification/core-manifest.json", {"core": "stable core inputs"}),
    }
    pin = {"version": "release-1", "registry_hash": "a" * 64, "release_manifest_hash": "b" * 64}
    plan = {
        "project_id": "neutral",
        "environment": environment,
        "inputs": {"platform": "platform-one"},
        "case_ids": ["CASE-1"],
        "action_pin": copy.deepcopy(pin),
        "frontend_qualification_sources": {key: ref["sha256"] for key, ref in sources.items()},
        "steps": [
            {"id": "preview", "action_ref": "neutral.preview", "action_variant_sha256": "c" * 64}
        ],
        "frontend_readiness_file": str(tmp_path / "gate.json"),
    }
    readiness = {
        "schema_version": 2,
        "product_id": "neutral",
        "platform": "platform-one",
        "environment": environment,
        "action_pin": pin,
        "qualification_sources": sources,
        "frontend_version": {"value": version, "observed_at": observed_at, "proof": version_proof},
        "verified_leaves": [
            {
                "action_ref": "neutral.preview",
                "platform": "platform-one",
                "variant_sha256": "c" * 64,
                "proof": artifact(
                    "proof/preview.json",
                    {
                        "schema": 2,
                        "kind": "runner_live_qualification",
                        "product_id": "neutral",
                        "environment": environment,
                        "platform": "platform-one",
                        "frontend_version": version,
                        "qualification_sources": {
                            key: ref["sha256"] for key, ref in sources.items()
                        },
                        "status": "completed",
                        "actions": [
                            {
                                "action_ref": "neutral.preview",
                                "variant_sha256": "c" * 64,
                                "status": "verified",
                            }
                        ],
                    },
                ),
            }
        ],
    }
    return plan, readiness, tmp_path, artifact


def check(scoped):
    plan, readiness, root, _ = scoped
    return validate_scoped_readiness(plan, readiness, root / "gate.json")


def test_listed_leaf_returns_local_scope_never_whole_product_ready(scoped):
    before = copy.deepcopy(scoped[:2])
    result = check(scoped)
    assert result["scope"] == "listed_leaf_variants_only"
    assert result["action_refs"] == ["neutral.preview"]
    assert result["full_product_ready"] is False
    assert scoped[:2] == before


@pytest.mark.parametrize(
    "field,value",
    [("product_id", "other"), ("platform", "other"), ("environment", "https://other.test")],
)
def test_scope_mismatch_rejected(scoped, field, value):
    scoped[1][field] = value
    with pytest.raises(Blocked, match="SCOPE_MISMATCH"):
        check(scoped)


@pytest.mark.parametrize("field", ["version", "registry_hash", "release_manifest_hash"])
def test_release_pin_must_match_every_field(scoped, field):
    scoped[1]["action_pin"][field] = "wrong"
    with pytest.raises(Blocked, match="ACTION_PIN_MISMATCH"):
        check(scoped)


@pytest.mark.parametrize("change", ["unknown", "variant", "missing_hash", "composite"])
def test_leaf_qualification_cannot_expand_or_follow_action_name_only(scoped, change):
    step = scoped[0]["steps"][0]
    if change == "unknown":
        step["action_ref"] = "neutral.unlisted"
    elif change == "variant":
        step["action_variant_sha256"] = "d" * 64
    elif change == "missing_hash":
        step.pop("action_variant_sha256")
    else:
        step["members"] = []
    with pytest.raises(Blocked):
        check(scoped)


@pytest.mark.parametrize("name", ["observer", "core"])
def test_stable_qualification_sources_are_bound_and_actual(scoped, name):
    scoped[0]["frontend_qualification_sources"][name] = "d" * 64
    with pytest.raises(Blocked, match="QUALIFICATION_SOURCE_MISMATCH"):
        check(scoped)


@pytest.mark.parametrize("kind", ["proof", "source", "version"])
def test_missing_or_changed_actual_file_rejected(scoped, kind):
    _, gate, root, _ = scoped
    ref = {
        "proof": gate["verified_leaves"][0]["proof"],
        "source": gate["qualification_sources"]["observer"],
        "version": gate["frontend_version"]["proof"],
    }[kind]
    (root / ref["path"]).write_bytes(b"changed bytes")
    with pytest.raises(Blocked, match="HASH_MISMATCH"):
        check(scoped)


@pytest.mark.parametrize(
    "path",
    [
        "../private.json",
        "/tmp/private.json",
        "C:/Users/private.json",
        "a/../../private.json",
        "\\\\host\\secret",
    ],
)
def test_private_absolute_or_parent_paths_rejected(scoped, path):
    scoped[1]["verified_leaves"][0]["proof"]["path"] = path
    with pytest.raises(Blocked, match="UNSAFE_EVIDENCE_PATH"):
        check(scoped)


def test_symlink_cannot_escape_evidence_root(scoped, tmp_path_factory):
    _, gate, root, _ = scoped
    external = tmp_path_factory.mktemp("outside") / "secret.json"
    external.write_bytes(b"outside")
    (root / "outside-link").symlink_to(external)
    gate["verified_leaves"][0]["proof"] = {
        "path": "outside-link",
        "sha256": hashlib.sha256(b"outside").hexdigest(),
    }
    with pytest.raises(Blocked, match="OUTSIDE_BASE"):
        check(scoped)


def test_explicit_workspace_base_is_required_and_bounded(scoped, tmp_path_factory):
    plan, gate, root, _ = scoped
    workspace = tmp_path_factory.mktemp("workspace")
    proof_data = (root / gate["verified_leaves"][0]["proof"]["path"]).read_bytes()
    (workspace / "proof.json").write_bytes(proof_data)
    gate["verified_leaves"][0]["proof"] = {
        "base": "workspace",
        "path": "proof.json",
        "sha256": hashlib.sha256(proof_data).hexdigest(),
    }
    with pytest.raises(Blocked, match="CONTROLLED_BASE_REQUIRED"):
        check(scoped)
    result = validate_scoped_readiness(plan, gate, root / "gate.json", workspace_root=workspace)
    assert result["full_product_ready"] is False


@pytest.mark.parametrize("value", [True, "dev", "test", "ready", ""])
def test_boolean_or_environment_label_is_not_frontend_version(scoped, value):
    scoped[1]["frontend_version"]["value"] = value
    with pytest.raises(Blocked, match="FRONTEND_VERSION_EVIDENCE_REQUIRED"):
        check(scoped)


def test_plan_version_evidence_can_supply_structured_proof(scoped):
    plan, gate, _, _ = scoped
    version = gate.pop("frontend_version")
    plan["version_evidence"] = {
        "version": version["value"],
        "observed_at": version["observed_at"],
        "source": version["proof"],
    }
    assert check(scoped)["frontend_version"] == version["value"]


def test_plan_and_gate_version_mismatch_rejected(scoped):
    scoped[0]["version_evidence"] = {
        "version": "other-build",
        "source": "actual deploy record",
        "observed_at": "now",
    }
    with pytest.raises(Blocked, match="PLAN_FRONTEND_VERSION_MISMATCH"):
        check(scoped)


@pytest.mark.parametrize(
    "scripts",
    [
        ["chrome-extension://addon/private.js"],
        ["https://foreign.test/main.js"],
        ["//foreign.test/main.js"],
        [],
        [False],
    ],
)
def test_version_proof_rejects_foreign_or_missing_entry_assets(scoped, scripts):
    _, gate, _, artifact = scoped
    version = gate["frontend_version"]
    version["proof"] = artifact(
        "proof/version.json",
        {
            "version": version["value"],
            "observed_at": version["observed_at"],
            "environment": gate["environment"],
            "source": "same-origin module entry asset",
            "entry_scripts": scripts,
        },
    )
    with pytest.raises(Blocked, match="FRONTEND_ENTRY_ASSETS"):
        check(scoped)


def test_asset_version_is_computed_from_observed_entries(scoped):
    _, gate, _, artifact = scoped
    version = gate["frontend_version"]
    version["proof"] = artifact(
        "proof/version.json",
        {
            "version": version["value"],
            "observed_at": version["observed_at"],
            "environment": gate["environment"],
            "source": "same-origin module entry asset",
            "entry_scripts": ["/assets/different-build.js"],
        },
    )
    with pytest.raises(Blocked, match="ENTRY_ASSET_VERSION_MISMATCH"):
        check(scoped)


def test_explicit_schema2_gate_applies_to_technical_plans_without_case_ids(scoped):
    plan, gate, root, _ = scoped
    plan["case_ids"] = []
    plan["steps"][0]["action_ref"] = "neutral.unlisted"
    (root / "gate.json").write_text(json.dumps(gate))
    with pytest.raises(Blocked, match="ACTION_NOT_VALIDATED"):
        require_ready(plan)


def test_relative_gate_and_evidence_do_not_use_current_directory(
    scoped, monkeypatch, tmp_path_factory
):
    plan, gate, root, _ = scoped
    (root / "gate.json").write_text(json.dumps(gate))
    plan["frontend_readiness_file"] = "gate.json"
    monkeypatch.chdir(tmp_path_factory.mktemp("unrelated-cwd"))
    with pytest.raises(Blocked, match="CONTROLLED_BASE_REQUIRED"):
        require_ready(plan)
    assert require_ready(plan, readiness_base=root)["action_refs"] == ["neutral.preview"]


def test_no_gate_for_technical_plan_is_no_readiness_claim():
    assert require_ready({"case_ids": []}) is None


def test_schema_one_keeps_legacy_file_contract(scoped):
    plan, _, root, artifact = scoped
    evidence = {}
    for name in ("frontend_version", "element_collection", "minimal_validation"):
        artifact(name, b"legacy evidence")
        evidence[name] = {"path": str(root / name), "observed_at": "legacy-time"}
    (root / "gate.json").write_text(
        json.dumps(
            {
                "status": "ready",
                "action_version": plan["action_pin"]["version"],
                "evidence": evidence,
                "verified_actions": ["neutral.preview"],
            }
        )
    )
    assert require_ready(plan) is None


def test_caller_cannot_supply_cwd_dependent_controlled_bases(scoped):
    plan, gate, root, _ = scoped
    with pytest.raises(Blocked, match="DOCUMENT_PATH_MUST_BE_ABSOLUTE"):
        validate_scoped_readiness(plan, gate, "gate.json")
    (root / "gate.json").write_text(json.dumps(gate))
    plan["frontend_readiness_file"] = "gate.json"
    with pytest.raises(Blocked, match="BASE_MUST_BE_ABSOLUTE"):
        require_ready(plan, readiness_base="relative-workspace")


def test_duplicate_qualification_leaf_is_not_last_write_wins(scoped):
    scoped[1]["verified_leaves"].append(copy.deepcopy(scoped[1]["verified_leaves"][0]))
    with pytest.raises(Blocked, match="DUPLICATE_VERIFIED_LEAF"):
        check(scoped)


def test_module_entry_source_used_by_observer_has_same_strict_verification(scoped):
    _, gate, _, artifact = scoped
    version = gate["frontend_version"]
    version["proof"] = artifact(
        "proof/version.json",
        {
            "version": version["value"],
            "observed_at": version["observed_at"],
            "environment": gate["environment"],
            "source": "same_origin_module_entry_scripts",
            "entry_scripts": ["chrome-extension://addon/main.js"],
        },
    )
    with pytest.raises(Blocked, match="FRONTEND_ENTRY_ASSETS_INVALID"):
        check(scoped)


@pytest.mark.parametrize(
    "change,reason",
    [
        ("unrelated_json", "LEAF_PROOF_INVALID"),
        ("legacy_report", "LEAF_PROOF_INVALID"),
        ("schema_boolean", "LEAF_PROOF_INVALID"),
        ("wrong_kind", "LEAF_PROOF_INVALID"),
        ("incomplete_run", "LEAF_PROOF_INVALID"),
        ("other_product", "LEAF_PROOF_SCOPE_MISMATCH"),
        ("other_environment", "LEAF_PROOF_SCOPE_MISMATCH"),
        ("other_platform", "LEAF_PROOF_SCOPE_MISMATCH"),
        ("old_frontend", "LEAF_PROOF_VERSION_MISMATCH"),
        ("old_observer", "LEAF_PROOF_SOURCE_MISMATCH"),
        ("old_core", "LEAF_PROOF_SOURCE_MISMATCH"),
        ("missing_sources", "LEAF_PROOF_SOURCE_MISMATCH"),
        ("other_action", "LEAF_PROOF_ACTION_MISMATCH"),
        ("other_variant", "LEAF_PROOF_ACTION_MISMATCH"),
        ("missing_actions", "LEAF_PROOF_ACTIONS_REQUIRED"),
        ("failed_action", "LEAF_PROOF_ACTION_INVALID"),
        ("duplicate_action", "LEAF_PROOF_DUPLICATE_ACTION"),
    ],
)
def test_leaf_proof_content_must_qualify_exact_leaf_not_just_have_valid_file_hash(
    scoped, change, reason
):
    _, gate, root, artifact = scoped
    reference = gate["verified_leaves"][0]["proof"]
    proof = json.loads((root / reference["path"]).read_bytes())
    if change == "unrelated_json":
        proof = {"unrelated": True}
    elif change == "legacy_report":
        proof = {"status": "completed", "verified_actions": ["neutral.preview"]}
    elif change == "schema_boolean":
        proof["schema"] = True
    elif change == "wrong_kind":
        proof["kind"] = "static_test"
    elif change == "incomplete_run":
        proof["status"] = "pending"
    elif change.startswith("other_") and change[6:] in {"product", "environment", "platform"}:
        key = "product_id" if change == "other_product" else change[6:]
        proof[key] = "other"
    elif change == "old_frontend":
        proof["frontend_version"] = "old-build"
    elif change in {"old_observer", "old_core"}:
        proof["qualification_sources"][change[4:]] = "d" * 64
    elif change == "missing_sources":
        proof.pop("qualification_sources")
    elif change == "other_action":
        proof["actions"][0]["action_ref"] = "neutral.other"
    elif change == "other_variant":
        proof["actions"][0]["variant_sha256"] = "d" * 64
    elif change == "missing_actions":
        proof.pop("actions")
    elif change == "failed_action":
        proof["actions"][0]["status"] = "failed"
    elif change == "duplicate_action":
        proof["actions"].append(copy.deepcopy(proof["actions"][0]))
    gate["verified_leaves"][0]["proof"] = artifact(reference["path"], proof)
    # 文件sha同步更新，确保拒绝来自内容校验，而非仅文件摘要不一致。
    with pytest.raises(Blocked, match=reason):
        check(scoped)


def test_batch_live_qualification_can_cover_multiple_distinct_verified_leaves(scoped):
    plan, gate, root, artifact = scoped
    reference = gate["verified_leaves"][0]["proof"]
    proof = json.loads((root / reference["path"]).read_bytes())
    proof["actions"].append(
        {"action_ref": "neutral.close", "variant_sha256": "d" * 64, "status": "verified"}
    )
    shared_reference = artifact(reference["path"], proof)
    gate["verified_leaves"][0]["proof"] = shared_reference
    gate["verified_leaves"].append(
        {
            "action_ref": "neutral.close",
            "platform": gate["platform"],
            "variant_sha256": "d" * 64,
            "proof": shared_reference,
        }
    )
    plan["steps"].append(
        {"id": "close", "action_ref": "neutral.close", "action_variant_sha256": "d" * 64}
    )
    result = check(scoped)
    assert result["action_refs"] == ["neutral.preview", "neutral.close"]
    assert result["full_product_ready"] is False
