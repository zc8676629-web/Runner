"""从产品、用例、测试目的和 Action 索引生成看板的可读名称。"""

import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from actions import DiscoveryError, read_index, registered_products

CHINESE = re.compile(r"[\u3400-\u9fff]")
VARIANTS = {"text": "纯文字场景", "word": "Word 附件场景", "pdf": "PDF 附件场景"}
OPERATION_NAMES = {
    "click": "点击页面控件",
    "hover": "将鼠标移到页面控件上",
    "wait": "等待页面返回结果",
    "fill": "填写表单",
    "upload": "上传文件",
    "download": "下载文件",
    "key": "使用键盘操作",
    "drag": "拖动页面内容",
}
COMMON_STEPS = {
    "click-delete-icon": "点击删除图标",
    "hover-section": "将鼠标移到小节上",
    "confirm-delete": "确认删除",
    "confirm-base": "确认基础信息",
}


@lru_cache(maxsize=1)
def products():
    """列出已注册产品及其显示名称。"""
    try:
        return {key: item["name"] for key, item in registered_products().items()}
    except (OSError, ValueError):
        return {}


def human_text(value):
    """只展示原本面向人的文字，技术标识作为单独的数据保留。"""
    if not isinstance(value, str) or not CHINESE.search(value):
        return None
    return " ".join(value.split())


@lru_cache(maxsize=16)
def action_titles(product):
    """复用各产品 Action 索引中的中文名称，索引缺失时保留通用动作说明。"""
    try:
        return {key: item["name"] for key, item in read_index(product=product).items()}
    except (OSError, DiscoveryError, ValueError):
        return {}


def action_title(product, action=None, step=None, operation=None, explicit=None):
    """优先使用已登记名称，其次使用明确的通用动作语义。"""
    for value in (explicit, action_titles(product).get(action), human_text(step)):
        if title := human_text(value):
            return title
    for value in (action, step):
        if isinstance(value, str) and value.rsplit(".", 1)[-1] in COMMON_STEPS:
            return COMMON_STEPS[value.rsplit(".", 1)[-1]]
    return OPERATION_NAMES.get(operation)


def shorten(value, length=32):
    """为筛选项和任务标题保留最有辨识度的开头。"""
    if len(value) <= length:
        return value
    head = re.split(r"[，。；（]", value, maxsplit=1)[0].strip()
    return head if 9 <= len(head) <= length else value[:length].rstrip() + "…"


def task_title(product, task, plan, ordinal):
    """用已写的任务说明或用例名称命名旧任务，缺少业务信息时按顺序编号。"""
    spec = task.get("spec") or {}
    purpose = human_text(spec.get("purpose") or plan.get("purpose"))
    cases = [human_text(item.get("title")) for item in plan.get("case_requirements", [])]
    for value in (task.get("display_name"), spec.get("display_name"), spec.get("title")):
        if title := human_text(value):
            return shorten(title, 64), purpose or next((item for item in cases if item), None)
    if purpose:
        return shorten(purpose, 64), purpose
    if known := next((item for item in cases if item), None):
        return shorten(known, 64), "、".join(item for item in cases if item)
    actions = spec.get("actions") or []
    known = [
        action_title(product, item.get("action")) for item in actions if isinstance(item, dict)
    ]
    labels = list(dict.fromkeys(item for item in known if item))
    if labels:
        title = "、".join(labels[:2])
        return shorten("验证" + title, 64), "、".join(labels)
    return f"测试任务 {ordinal}", None


def batch_title(name, declared, tasks, modified):
    """使用任务说明和可识别的日期、轮次命名历史批次。"""
    base = human_text(declared)
    if not base:
        base = next(
            (row["title"] for row in tasks if not re.fullmatch(r"测试任务 \d+", row["title"])), None
        )
    base = shorten(base or "测试批次", 25)
    stamp = datetime.fromtimestamp(modified, timezone(timedelta(hours=8))) if modified else None
    when = f"{stamp.month}月{stamp.day}日" if stamp else ""
    attempt = re.search(r"(?:[-_/]r)(\d+)$", name)
    if attempt:
        when = f"{when} 第 {int(attempt[1])} 轮".strip()
    elif stamp and (stamp.hour or stamp.minute):
        when = f"{when} {stamp:%H:%M}".strip()
    return f"{base} · {when}" if when else base
