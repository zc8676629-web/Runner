"""从已核实的发现生成供人阅读的 Bug 参考稿，沿用原预期和已保存截图。"""

import hashlib
import json
import os
import re
import string
from pathlib import Path
from urllib.parse import urlsplit

QUOTES = str.maketrans("「」", "“”")
CHAPTER = re.compile(r"^第([1-9][0-9]*|[一二三四五六七八九十])章")
PRECONDITIONS = re.compile(r"(?m)^(?:\*\*【前置条件】\*\*|#{1,6}[ \t]+前置条件)[ \t]*$")
MARKDOWN_TEXT = str.maketrans({char: "\\" + char for char in string.punctuation})
PLAIN_WORDS = {
    "未成功渲染": "没有显示",
    "未正常渲染": "没有正常显示",
    "未渲染": "没有显示",
    "未回显": "没有显示",
    "回显": "显示",
    "未出现": "没有出现",
    "未显示": "没有显示",
    "未生成": "没有生成",
    "未触发": "没有触发",
    "无法进入": "进不去",
    "无法点击": "点不了",
    "执行点击操作": "点击",
    "执行上传操作": "上传",
    "进行查看": "查看",
}
PLAIN_PATTERN = re.compile("|".join(map(re.escape, PLAIN_WORDS)))
QUOTED_OR_MARKDOWN = re.compile(
    r"(`+[^`\n]+`+|「[^」\n]*」|“[^”\n]*”|\[[^\]\n]*\]\([^\n]*?\)|https?://\S+)"
)
PUBLIC_HEADING = re.compile(r"(?m)^(?:\*\*【([^】]+)】\*\*|#{1,6}[ \t]+【?([^】\n]+)】?)[ \t]*$")
INPUT_EXPRESSION = re.compile(
    r"(?P<chat>在(?:聊天|对话|消息)(?:输入)?框(?:里|中)?\s*)?"
    r"(?P<verb>输入|键入|填入|填写|粘贴|发送(?:消息)?|回复)"
    r"(?:以下内容|以下文字|这段话|如下内容|文本|文案)?[ \t]*"
    r"(?:[：:，,]?[ \t]*(?:“(?P<curly>[^”]*)”|「(?P<cjk>[^」]*)」|"
    r"\"(?P<ascii>[^\"]*)\"|`(?P<code>[^`]*)`)|"
    r"(?:[：:]\s*|[，,]?[ \t]*(?=(?:请|帮我|麻烦)))"
    r"(?P<bare>[^\n]+?)(?=[，,](?:(?:再|并)?(?:点击|按下|查看|观察)|"
    r"然后|接着|随后|结果|实际|但|却|页面)|"
    r"[。；;]|\n|$))"
)
REQUEST_PURPOSE = re.compile(
    r"(?:请(?:帮我)?|帮我|麻烦(?:你)?)\s*"
    r"(?P<action>生成|修改|创建|查询|查找|删除|重新生成|重做|优化|调整|补充)\s*"
    r"(?P<object>[^，,。！？；;\n]{1,20})[。！!]?"
)


def plain_words(value):
    """简化明确等义的书面表达，保留按钮原文、引用、链接及代码。"""
    parts = QUOTED_OR_MARKDOWN.split(value)
    for index in range(0, len(parts), 2):
        parts[index] = PLAIN_PATTERN.sub(lambda match: PLAIN_WORDS[match[0]], parts[index])
    return "".join(parts)


def describe_input_actions(text, *, include_input_text=False):
    """将可识别的输入原句换成操作目的，现成的行为概括直接沿用。"""
    if include_input_text:
        return text

    def summarize(match):
        typed = next(
            match[key]
            for key in ("curly", "cjk", "ascii", "code", "bare")
            if match[key] is not None
        ).strip()
        verb = match["verb"]
        chat = match["chat"] or verb.startswith(("发送", "回复"))
        if chat:
            if typed in {"跳过", "继续", "取消", "确认", "拒绝", "同意"}:
                return "发送消息表示" + typed
            if purpose := REQUEST_PURPOSE.fullmatch(typed):
                return "在对话中请求" + purpose["action"] + purpose["object"]
            return "在对话中提出本次要验证的要求"
        if not typed:
            return "将该项留空"
        if typed.isdecimal():
            return "输入纯数字"
        return ("粘贴" if verb == "粘贴" else "输入") + "本次测试所需的内容"

    return INPUT_EXPRESSION.sub(summarize, text)


def plain_draft_body(body, *, include_input_text=False, use_plain_words=True):
    """只整理自动参考稿中描述操作和现象的栏目。"""
    headings = list(PUBLIC_HEADING.finditer(body))
    for index in range(len(headings) - 1, -1, -1):
        heading = headings[index]
        if (heading[1] or heading[2]).strip() in {"前置条件", "复现步骤", "实际结果"}:
            end = headings[index + 1].start() if index + 1 < len(headings) else len(body)
            section = body[heading.end() : end]
            if use_plain_words and not include_input_text:
                section = plain_words(section)
            section = describe_input_actions(section, include_input_text=include_input_text)
            body = body[: heading.end()] + section + body[end:]
    return body


def with_requirement_evidence(body, entries):
    """将核对过的需求原文写入正文，保留已有栏目和原标点。"""
    if not entries or re.search(r"(?m)^(?:\*\*【需求依据】\*\*|#{1,6}[ \t]+【?需求依据)", body):
        return body
    blocks = ["**【需求依据】**"]
    for entry in entries:
        quote = "\n".join(
            f"> {line.translate(MARKDOWN_TEXT)}" for line in entry["text"].split("\n")
        )
        blocks.append(quote)
    section = "\n\n".join(blocks)
    if actual := re.search(r"(?m)^(?:\*\*【实际结果】\*\*|#{1,6}[ \t]+【?实际结果)", body):
        before = body[: actual.start()].rstrip("\n")
        return f"{before}\n\n{section}\n\n{body[actual.start() :]}"
    before = body.rstrip("\n")
    return f"{before}\n\n{section}\n"


def with_reproduction_link(body, identity):
    """把已经核对过的方案或页面地址挂到前置条件，兼容已有链接。"""
    url = identity.get("url") or ""
    if not isinstance(url, str) or not url.startswith("https://") or re.search(r"[\s<>]", url):
        return body
    parsed = urlsplit(url)
    if not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment:
        return body
    name = identity.get("name") or ""
    label = "页面链接" if name.endswith(("首页", "入口")) else "方案链接"
    link = f"{label}：<{url}>"
    labelled = rf"(?m)^(?:方案链接|页面链接|链接)[：:][ \t]*<?{re.escape(url)}>?[ \t]*$"
    if re.search(labelled, body):
        return re.sub(labelled, lambda _: link, body, count=1)
    if re.search(rf"{re.escape(url)}(?=$|[\s>)），。；])", body):
        return body
    if heading := PRECONDITIONS.search(body):
        rest = body[heading.end() :].lstrip("\n")
        return f"{body[: heading.end()]}\n\n{link}\n\n{rest}"
    return f"**【前置条件】**\n\n{link}\n\n{body}"


def format_title(title, chapters=None):
    """用确切章节列表生成标题，并兼容旧稿已有的单章前缀。"""
    if chapters is not None:
        if (
            not isinstance(chapters, list)
            or not chapters
            or any(type(number) is not int or number < 1 for number in chapters)
        ):
            raise ValueError("INVALID_REFERENCE_CHAPTERS")
        scope = "、".join(f"第{number}章" for number in dict.fromkeys(chapters))
        return f"{scope} | {title}"
    title = re.sub(r"\s*[|｜]\s*", " | ", title, count=1)
    if match := CHAPTER.match(title):
        remainder = title[match.end() :].lstrip(" |:：")
        if remainder and remainder[0] not in "、和及":
            number = match[1]
            if not number.isascii():
                number = "〇一二三四五六七八九十".index(number)
            return f"第{number}章 | {remainder}"
    return title


def reference_fields(finding, fields=None):
    """允许用通俗表述覆盖标题、条件、步骤和实际结果，预期直接使用原文。"""
    fields = {} if fields is None else fields
    if not isinstance(fields, dict) or fields.keys() - {
        "title",
        "preconditions",
        "steps",
        "actual",
        "chapters",
        "requirement_evidence",
        "include_input_text",
    }:
        raise ValueError("INVALID_REFERENCE_FIELDS")
    include_input_text = fields.get("include_input_text", False)
    if type(include_input_text) is not bool:
        raise ValueError("INVALID_REFERENCE_INPUT_DETAIL")
    title = fields.get("title", finding["title"])
    preconditions = fields.get("preconditions", finding.get("preconditions", ""))
    steps = fields.get("steps", [step["text"] for step in finding["steps"]])
    actual = fields.get("actual", finding["actual"])
    if not isinstance(title, str) or not title.strip() or len(title.splitlines()) != 1:
        raise ValueError("INVALID_REFERENCE_TITLE")
    if not isinstance(preconditions, str):
        raise ValueError("INVALID_REFERENCE_PRECONDITIONS")
    if (
        not isinstance(steps, list)
        or not steps
        or any(not isinstance(step, str) or not step.strip() for step in steps)
    ):
        raise ValueError("INVALID_REFERENCE_STEPS")
    if not isinstance(actual, str) or not actual.strip():
        raise ValueError("INVALID_REFERENCE_ACTUAL")
    evidence = fields.get("requirement_evidence", [])
    if not isinstance(evidence, list) or any(
        not isinstance(item, dict)
        or any(
            not isinstance(item.get(key), str) or not item[key].strip()
            for key in ("document", "section", "text")
        )
        for item in evidence
    ):
        raise ValueError("INVALID_REQUIREMENT_EVIDENCE")
    if not include_input_text:
        if "title" not in fields:
            title = plain_words(title)
        if "preconditions" not in fields:
            preconditions = plain_words(preconditions)
        if "steps" not in fields:
            steps = [plain_words(step) for step in steps]
        if "actual" not in fields:
            actual = plain_words(actual)
    title = format_title(title.strip(), fields.get("chapters"))
    return (
        describe_input_actions(title, include_input_text=include_input_text),
        describe_input_actions(preconditions.strip(), include_input_text=include_input_text),
        [describe_input_actions(step, include_input_text=include_input_text) for step in steps],
        describe_input_actions(actual.strip(), include_input_text=include_input_text),
    )


def publish_reference(record_path, record, fields=None):
    """发布独立的参考稿。记录仍指向完整的底层技术稿和证据。"""
    finding = record["finding"]
    title, preconditions, steps, actual = reference_fields(finding, fields)
    detail = (fields or {}).get("include_input_text", False)
    original_images = (image for step in finding["steps"] for image in step.get("images", []))
    pictures = []
    for image, saved in zip(original_images, record.get("images", [])):
        if saved.get("status") != "saved":
            continue
        name = str(image.get("description") or "现场截图")
        name = " ".join(name.splitlines()).replace("[", "（").replace("]", "）").translate(QUOTES)
        pictures.append(f"![{name}](<../{saved['path']}>)")
    sections = [
        ("前置条件", preconditions),
        (
            "复现步骤",
            "\n".join(f"{number}. {step.strip()}" for number, step in enumerate(steps, 1)),
        ),
        ("预期结果", finding["expected"]),
        ("实际结果", "\n\n".join([actual, *pictures])),
    ]
    body = (
        "\n\n".join(
            f"**【{label}】**\n\n{value if detail or label == '预期结果' else value.translate(QUOTES)}"
            for label, value in sections
            if value
        )
        + "\n"
    )
    identity = finding.get("object") or finding.get("scheme") or {}
    body = with_reproduction_link(body, identity)
    body = with_requirement_evidence(body, (fields or {}).get("requirement_evidence", []))
    digest = hashlib.sha256(body.encode()).hexdigest()
    root = record_path.parent.parent
    path = root / "参考稿" / f"{record_path.stem}-{digest[:12]}.md"
    path.parent.mkdir(exist_ok=True)
    if not path.exists():
        temporary = path.with_suffix(".md.tmp")
        temporary.write_text(body, encoding="utf-8")
        os.replace(temporary, path)
    result = {
        "file": path.relative_to(root).as_posix(),
        "sha256": digest,
        "title": title.translate(QUOTES),
    }
    record["reference"] = result
    record["reference_fields"] = fields or {}
    return path


def update_reference(record_path, fields=None):
    """仅更新已登记技术稿引用的参考稿，便于维护旧清单。"""
    import fcntl

    from .engine import atomic_json

    record_path = Path(record_path).resolve()
    if record_path.parent.name != ".records" or record_path.suffix != ".json":
        raise ValueError("INVALID_BUG_RECORD_PATH")
    root = record_path.parent.parent
    with (root / ".draft.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        record = json.loads(record_path.read_text(encoding="utf-8"))
        path = publish_reference(
            record_path, record, record.get("reference_fields") if fields is None else fields
        )
        atomic_json(record_path, record)
    return path
