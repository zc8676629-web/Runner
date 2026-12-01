"""复核同一页面的停顿，记录现场并限制模型可影响的执行范围。"""

from urllib.parse import urlsplit

from .evidence import _evidence_value

PAGE_REASONS = {
    "NO_ACTIONABLE_TARGET",
    "GUARD_BLOCKED",
    "TIMEOUT",
    "SAVED_CHOICE_NOT_UNIQUE_IN_CURRENT_PAGE",
    "JEV_UNRESOLVED",
    "PRODUCT_VALIDATION_BLOCK",
    "OBSERVATION_CONTRACT",
    "PAGE_ERROR",
    "WAIT_PATH_MISMATCH",
    "DATA_GAP",
    "UNSUPPORTED_INTERACTIVE_BRANCH",
}


def page_evidence(step, snapshot, action):
    """提取同一页面上的只读信息和安全参数，供 Jev 复核及本地回放。"""
    page = snapshot.get("page") or {}
    url = urlsplit(str(snapshot.get("url") or page.get("url") or ""))
    return _evidence_value(
        {
            "url": f"{url.scheme}://{url.hostname}{url.path}" if url.hostname else "",
            "title": str(page.get("title") or "")[:200],
            "visible_text": str(page.get("text") or "")[:4500],
            "ready": snapshot.get("ready"),
            "after": snapshot.get("after"),
            "observed_identity": snapshot.get("observed_identity"),
            "facts": snapshot.get("facts", {}),
            "diagnostic": snapshot.get("wait_diagnostic") or snapshot.get("wait_path_mismatch"),
            "product_check": snapshot.get("product_validation_block"),
            "observation_issue": snapshot.get("contract_error") or snapshot.get("error"),
            "candidates": [
                {key: item[key] for key in ("id", "label", "role", "kind") if key in item}
                for item in snapshot.get("candidates", [])[:25]
            ],
            "step": {
                key: step[key]
                for key in (
                    "id",
                    "action_ref",
                    "op",
                    "region",
                    "target",
                    "after",
                    "timeout_ms",
                    "no_candidate_timeout_ms",
                    "allow_jev",
                    "preconditions_checks",
                    "expect",
                )
                if key in step
            },
            "dispatch": {
                "state": action.get("status"),
                "delivery": action.get("delivery"),
                "dispatched": (action.get("receipt") or {}).get("dispatched"),
                "receipt_reason": (action.get("receipt") or {}).get("reason"),
                "guard_retries": action.get("guard_retries"),
                "decision_attempts": action.get("decision_attempts"),
            },
        }
    )
