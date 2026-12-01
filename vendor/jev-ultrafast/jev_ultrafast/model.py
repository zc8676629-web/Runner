"""构造 Jev 动作/目标问题，并提供按需文字填写接口。

候选只来自本次观察；操作和对应目标共用一次结构化模型请求。"""

import json
import math
import os
import time
from pathlib import Path

import httpx

from .questions import NEXT_ACTION, TARGET, TEXT_VALUE

CLIENT = httpx.Client(http2=True, timeout=25)


def typesafe_key():
    """从环境或配置文件读取既有 Jev 凭据；缺失时在发请求前失败。"""
    key = os.environ.get("TYPESAFE_API_KEY", "").strip()
    if not key and os.environ.get("TYPESAFE_KEY_FILE"):
        key = Path(os.environ["TYPESAFE_KEY_FILE"]).expanduser().read_text().strip()
    if not key:
        raise ValueError("Jev needs an existing TypeSafe credential; no action executed.")
    return key


def post_json(url, key, body):
    """请求结构化模型结果；仅按现有提供方暂态错误策略重试。"""
    for attempt in range(3):
        try:
            response = CLIENT.post(url, json=body, headers={"Authorization": f"Bearer {key}"})
        except httpx.HTTPError:
            raise RuntimeError("Model connection failed; no action executed.") from None
        if response.status_code in {429, 529, 503} and attempt < 2:
            time.sleep(0.5 * 2**attempt)
            continue
        if response.is_error:
            raise RuntimeError(
                f"Model provider returned HTTP {response.status_code}; no action executed."
            )
        return response.json()
    raise RuntimeError("Model unavailable")


def validate_choice(answer, ids):
    """核对返回 ID、概率集合和置信度，拒绝无效或不一致的选择。"""
    try:
        probabilities = answer["probabilities"]
        numbers = [*probabilities.values(), answer["confidence"]]
        valid = (
            answer["choice"] in ids
            and set(probabilities) == set(ids)
            and all(type(n) in (int, float) and math.isfinite(n) and 0 <= n <= 1 for n in numbers)
            and abs(sum(probabilities.values()) - 1) < 0.02
            and probabilities[answer["choice"]] >= max(probabilities.values()) - 1e-6
        )
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError("Invalid TypeSafe response; no action executed.")
    return answer


def action_space(actions):
    """把当前观察节点转换为各操作可用的目标编号，不复用旧页面编号。"""
    elements, indices, targets, controls = [], {}, {}, {}
    operations = {"click": "CLICK", "fill": "TYPE_TEXT", "select": "SELECT"}
    for action in actions:
        kind = action["kind"]
        if kind not in operations:
            controls[action["id"].upper()] = action
            continue
        node = action["node"]
        if node not in indices:
            index = str(len(elements) + 1)
            indices[node] = index
            element = {
                k: action[k]
                for k in ("role", "value", "checked", "selected", "expanded")
                if k in action
            }
            element.update(index=index, label=action["label"].split(" → ")[0], operations=[])
            if kind == "select":
                element["value"] = action.get("current_value", "")
                element["options"] = []
            elements.append(element)
        index = indices[node]
        operation = operations[kind]
        group = targets.setdefault(operation, {})
        element = elements[int(index) - 1]
        if operation not in element["operations"]:
            element["operations"].append(operation)
        target = index
        if kind == "select":
            target = f"{index}:{len(element['options']) + 1}"
            element["options"].append(
                {"index": target, "label": action["label"], "value": action["value"]}
            )
        group[target] = action
    return elements, targets, controls


def choose(state, goal, history):
    """以当前页面和最近动作构造一次 Jev 请求，只使用选中操作对应的目标。"""
    elements, targets, controls = action_space(state["actions"])
    labels = {
        "CLICK": "Submit a populated search when the page says it is unapplied; "
        "otherwise click a relevant button, checkbox, suggestion, link, or calendar day.",
        "TYPE_TEXT": "Enter or replace text in an editable field. A small LLM will supply the value from the goal.",
        "SELECT": "Apply a requested dropdown filter that is not yet set, "
        "even if the desired result is not visible yet.",
    }
    operations = {key: labels[key] for key in targets}
    operations.update({key: value["label"] for key, value in controls.items()})
    operations.update(
        DONE="All requirements are visibly satisfied, including an applied search when requested. "
        "Unsubmitted search text or matching results without the requested search are incomplete.",
        BLOCKED="No supported operation can progress: no useful unset requested filter, search, navigation, "
        "or further scrolling remains. An unseen result alone is not a blocker.",
    )
    questions = {
        "operation": {
            "type": "choice",
            "criteria": operations,
            "instructions": {"goal": goal, "rules": NEXT_ACTION},
        }
    }
    for operation, candidates in targets.items():
        questions[operation.lower() + "_target"] = {
            "type": "choice",
            "criteria": {
                index: {
                    "element": f"[{index}] {a['label']}",
                    "current_value": a.get("current_value", a.get("value", "")),
                    **{k: a[k] for k in ("role", "checked", "selected", "expanded") if k in a},
                }
                for index, a in candidates.items()
            },
            "instructions": {"goal": goal, "operation": operation, "rules": [NEXT_ACTION, TARGET]},
        }
    body = {
        "model": os.environ.get("TYPESAFE_MODEL", "jev-latest"),
        "state": {
            "page": {k: state[k] for k in ("url", "title", "text", "scroll") if k in state},
            "elements": elements,
            "recent_actions": [
                {k: h.get(k) for k in ("action", "kind", "text", "page_changed")}
                for h in history[-10:]
            ],
        },
        "questions": questions,
    }
    started = time.perf_counter()
    result = post_json("https://api.typesafe.ai/v1/systemone", typesafe_key(), body)
    operation_answer = validate_choice(result["answers"].get("operation", {}), operations)
    operation = operation_answer["choice"]
    target = None
    target_answer = None
    probabilities = {}
    if operation in targets:
        # Unused target heads cannot cause an action. Validate the head selected by the operation.
        target_answer = validate_choice(
            result["answers"].get(operation.lower() + "_target", {}), targets[operation]
        )
        target = target_answer["choice"]
        choice = targets[operation][target]["id"]
        probabilities = {
            a["id"]: target_answer["probabilities"][index]
            for index, a in targets[operation].items()
        }
    else:
        choice = controls[operation]["id"] if operation in controls else operation
        probabilities[choice] = operation_answer["probabilities"][operation]
    return {
        "choice": choice,
        "operation": operation,
        "target": target,
        "confidence": operation_answer["confidence"],
        "probabilities": probabilities,
        "operation_probabilities": operation_answer["probabilities"],
        "target_probabilities": target_answer["probabilities"] if target_answer else {},
        "target_confidence": target_answer["confidence"] if target_answer else None,
        "raw_answers": result["answers"],
        "model": result["model"],
        "usage": result.get("usage", {}),
        "latency_ms": round((time.perf_counter() - started) * 1000),
        "request": body,
    }


def field_context(goal, action, page, history):
    """从当前填写目标和目标任务整理文字辅助模型的输入。"""
    return {
        "goal": goal,
        "field": {k: action.get(k) for k in ("label", "role", "value")},
        "page": {"title": page["title"], "text": page["text"][:6000]},
        "recent_actions": [{k: h.get(k) for k in ("action", "text")} for h in history[-6:]],
    }


def parse_field_value(content):
    """将辅助模型响应解析为受限填写值，拒绝多余结构或无效内容。"""
    try:
        output = json.loads(content)
        value = output["text"]
        if (
            set(output) != {"text"}
            or not isinstance(value, str)
            or not value.strip()
            or len(value) > 2000
        ):
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        raise ValueError("Text helper returned no valid field value; nothing typed.") from None
    return value


def field_text(context):
    """仅在需要填写文字时调用已配置的辅助模型，返回可核对的字面值。"""
    if os.environ.get("TEXT_MODEL_PROVIDER") == "codex-subscription":
        from .codex_text import CLIENT as codex_client

        content, metadata = codex_client.generate(context, TEXT_VALUE)
        return parse_field_value(content), metadata
    if os.environ.get("TEXT_MODEL_PROVIDER") == "anthropic-compatible":
        from .anthropic_text import generate

        content, metadata = generate(context, TEXT_VALUE)
        return parse_field_value(content), metadata
    key = os.environ.get("TEXT_MODEL_API_KEY")
    if not key:
        raise ValueError(
            "TYPE_TEXT needs TEXT_MODEL_API_KEY; no text is hardcoded or guessed by the executor."
        )
    base = os.environ.get("TEXT_MODEL_BASE_URL", "https://api.deepseek.com/v1").rstrip("/")
    model = os.environ.get("TEXT_MODEL", "deepseek-chat")
    if httpx.URL(base).host == "api.deepseek.com":
        reasoning = {"thinking": {"type": "disabled"}}
    elif os.environ.get("TEXT_MODEL_REASONING") == "none":
        reasoning = {"reasoning": {"enabled": False}}
    else:
        reasoning = {"reasoning": {"effort": "low"}}
    started = time.perf_counter()
    result = post_json(
        base + "/chat/completions",
        key,
        {
            "model": model,
            "max_tokens": 1024,
            "response_format": {"type": "json_object"},
            **reasoning,
            "messages": [
                {"role": "system", "content": TEXT_VALUE},
                {
                    "role": "user",
                    "content": json.dumps(context),
                },
            ],
        },
    )
    message = result["choices"][0]["message"]
    if httpx.URL(base).host == "api.deepseek.com" and message.get("reasoning_content"):
        raise RuntimeError("Text helper returned reasoning output; nothing typed.")
    value = parse_field_value(message["content"])
    return value, {
        "model": model,
        "latency_ms": round((time.perf_counter() - started) * 1000),
        "usage": result.get("usage", {}),
    }
