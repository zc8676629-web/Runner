#!/usr/bin/env python3
"""Render the locked report theme from complete, read-only Gitee exports."""

import argparse
import base64
import hashlib
import html
import io
import json
import os
import re
import tempfile
from collections import Counter
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

SKILL = Path(__file__).resolve().parents[1]
ASSETS = SKILL / "assets"
URI = re.compile(r"data:image/[^;,]+;base64,[A-Za-z0-9+/=]+")


def H(x):
    return html.escape(str(x), quote=True)


PRIORITY_CLASSES = {"严重": "severe", "主要": "major", "次要": "minor", "不重要": "trivial"}


def fill(template, values):
    missing = set(re.findall(r"\{\{(\w+)\}\}", template)) - values.keys()
    if missing:
        raise ValueError("Missing template fields: " + ", ".join(sorted(missing)))
    return re.sub(r"\{\{(\w+)\}\}", lambda m: str(values[m.group(1)]), template)


def data_script(source, ident):
    match = re.search(
        r'<script[^>]*id="' + re.escape(ident) + r'"[^>]*>(.*?)</script>', source, re.S
    )
    return json.loads(match.group(1)) if match else None


def badge(label, status=False):
    cls = (
        ("accepted" if label in ["已验收", "已完成", "已关闭", "已修复"] else "todo")
        if status
        else PRIORITY_CLASSES.get(label, "minor")
    )
    return f'<span class="badge {cls}">{H(label)}</span>'


def select_logo(parent_title, explicit=None, baseline=""):
    logos = json.loads((ASSETS / "logos/registry.json").read_text())["logos"]
    if explicit:
        matches = [
            x
            for x in logos
            if explicit.casefold()
            in [x["projectId"].casefold()] + [a.casefold() for a in x["aliases"]]
        ]
    else:
        matches = [
            x
            for x in logos
            if any(a.casefold() in parent_title.casefold() for a in x["parentTitleHints"])
        ]
        if len(matches) != 1 and baseline:
            meta = data_script(baseline, "report-data") or {}
            title = re.search(r"<title>(.*?)</title>", baseline, re.S)
            context = (title.group(1) if title else baseline[:500]).casefold()
            contextual = [
                x
                for x in logos
                if meta.get("projectId") == x["projectId"]
                or any(a.casefold() in context for a in x["aliases"])
            ]
            candidates = [x for x in contextual if not matches or x in matches]
            if len(candidates) == 1:
                matches = candidates
    if not matches and not explicit:
        return None
    if len(matches) != 1:
        raise ValueError("Logo is ambiguous. Use the confirmed key or --no-logo.")
    return matches[0]


def logo_markup(logo):
    if logo is None:
        return ""
    raw = (SKILL / logo["logoFile"]).read_bytes()
    if hashlib.sha256(raw).hexdigest() != logo["sha256"]:
        raise ValueError("Logo asset changed")
    uri = "data:" + logo.get("mimeType", "image/png") + ";base64," + base64.b64encode(raw).decode()
    x0, y0, x1, y1 = logo["visibleBounds"]
    width = logo.get("displayWidth", 48)
    if [x0, y0, x1, y1] == [0, 0, logo["width"], logo["height"]]:
        return f'<img class="brand-mark" src="{uri}" width="{logo["width"]}" height="{logo["height"]}" alt="{H(logo["aliases"][0])} Logo" decoding="async">'
    return f'<svg class="brand-mark logo-cropped" role="img" aria-label="{H(logo["aliases"][0])} Logo" viewBox="{x0} {y0} {x1 - x0} {y1 - y0}" style="width:{width}px;aspect-ratio:{x1 - x0}/{y1 - y0}"><image href="{uri}" x="0" y="0" width="{logo["width"]}" height="{logo["height"]}"/></svg>'


def validate_source(data, collection="bugs"):
    """Validate each parent export separately, retaining original body text.

    Optimization parents contain requirement-pool work items, not necessarily
    items whose type is ``bug``.  Their complete ``issues`` collection is the
    input; no project/type name is guessed here.
    """
    if data.get("metadata", {}).get("complete") is not True:
        raise ValueError("Incomplete Gitee export; preserve the existing report")
    if collection not in {"bugs", "optimizations"}:
        raise ValueError("Unknown collection")
    key = "issues" if collection == "optimizations" else "bugs"
    if key not in data or "parent" not in data:
        raise ValueError("Missing Gitee export schema: " + key)
    if not isinstance(data[key], list):
        raise ValueError("Invalid Gitee collection")
    parent = data["parent"]
    if not parent.get("id") or not parent.get("ident"):
        raise ValueError("Missing parent identity")
    source_url = (
        data.get("sourceUrl") or data.get("metadata", {}).get("sourceUrl") or parent.get("url", "")
    )
    parsed = urlparse(source_url)
    local = data.get("sourceType") == "workbench"
    if local:
        if collection != "bugs" or source_url:
            raise ValueError("Invalid local report source")
    else:
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or not (parsed.hostname == "gitee.com" or parsed.hostname.endswith(".gitee.com"))
            or parsed.username
            or parsed.password
            or parse_qs(parsed.query).get("issue") != [parent["ident"]]
        ):
            raise ValueError("Gitee parent URL does not match parent identity")
    page = data.get("pagination", data.get("metadata", {}).get("pagination", {}))
    total = page.get("totalChildren", page.get("totalCount"))
    listed = page.get("listedChildren", page.get("uniqueChildCount"))
    if total is None or listed != total or type(total) is not int or total < 0:
        raise ValueError("Pagination mismatch")
    if "pagesRead" in page:
        per_page = page.get("perPage")
        if (
            type(per_page) is not int
            or per_page <= 0
            or page["pagesRead"] != max(1, (total + per_page - 1) // per_page)
        ):
            raise ValueError("Pagination page count mismatch")
    audit = data.get("readAudit", {})
    if audit.get("methods") != ([] if local else ["GET"]):
        raise ValueError("Export is not GET-only")
    if audit.get("cancelledDetailRequests", 0):
        raise ValueError("Cancelled details were requested")
    # Collector v2 preserves all children in issues; older exports may only
    # provide bugs, in which case all returned rows must match the page count.
    all_rows = data.get("issues", data[key])
    if not isinstance(all_rows, list) or len(all_rows) != total:
        raise ValueError("Incomplete child collection")

    def validate_rows(rows):
        identifiers = set()
        ids = set()
        for item in rows:
            ident = item.get("ident")
            internal_id = item.get("id")
            if (
                not isinstance(ident, str)
                or not re.fullmatch(r"[A-Za-z0-9]+", ident)
                or ident in identifiers
                or not internal_id
                or internal_id in ids
            ):
                raise ValueError("Missing or duplicate work item identity")
            identifiers.add(ident)
            ids.add(internal_id)
            if item.get("parent_id") != parent["id"]:
                raise ValueError("Work item belongs to a different parent")
            if (
                not isinstance(item.get("title"), str)
                or not isinstance(item.get("issue_state"), dict)
                or not item["issue_state"].get("title")
                or not isinstance(item.get("description"), (str, type(None)))
            ):
                raise ValueError("Incomplete work item detail")
            if not isinstance(item.get("issue_type"), dict) or not item["issue_type"].get("title"):
                raise ValueError("Unknown work item type")
        return ids

    all_ids = validate_rows(all_rows)
    selected_ids = validate_rows(data[key])
    if not selected_ids.issubset(all_ids):
        raise ValueError("Selected items absent from complete export")
    if collection == "bugs" and any(
        b["issue_type"].get("category") != "bug"
        and b["issue_type"]["title"] not in {"缺陷", "Bug", "bug"}
        for b in data[key]
    ):
        raise ValueError("Non-Bug item in Bug collection")
    return [b for b in data[key] if b.get("issue_state", {}).get("title") != "已取消"]


def baseline_images(source):
    cache = {}
    for m in re.finditer(r"<img\b[^>]*>", source, re.I):
        attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', m.group()))
        if attrs.get("data-source-url") and attrs.get("src", "").startswith("data:image/"):
            cache[html.unescape(attrs["data-source-url"])] = attrs["src"]
    old = data_script(source, "report-data") or {}
    for bug in old.get("bugs", []) + old.get("optimizations", []):
        match = re.search(
            r'<article\b[^>]*id="' + re.escape(bug.get("id", "")) + r'"[^>]*>(.*?)</article>',
            source,
            re.S,
        )
        if not match:
            continue
        urls = bug.get("imageUrls") or re.findall(
            r"!\[[^\]]*\]\((https?://[^\s)]+)", bug.get("search", "")
        )
        payloads = URI.findall(match.group(1))
        if len(urls) == len(payloads):
            cache.update(zip(urls, payloads))
    return cache


class ImageStore:
    def __init__(self, cache, image_map, allow_network):
        self.cache = dict(cache)
        self.paths = image_map
        self.allow_network = allow_network
        self.info = {}
        self.converted = 0

    def load(self, url):
        if url in self.cache:
            return self.cache[url]
        if url.startswith("data:image/"):
            raw = base64.b64decode(url.split(",", 1)[1])
            mime = url.split(";", 1)[0][5:]
        elif url in self.paths:
            entry = self.paths[url]
            raw = Path(entry["path"] if isinstance(entry, dict) else entry).read_bytes()
            mime = None
        else:
            if not self.allow_network:
                raise ValueError("Missing image cache: " + url)
            parsed = urlparse(url)
            if parsed.scheme != "https" or parsed.username or parsed.password:
                raise ValueError("Unsafe image URL")
            # Image reads are unauthenticated; no cookies/tokens are supplied or retained.
            with urlopen(
                Request(url, headers={"User-Agent": "TestReportImageReader/1.0"}), timeout=25
            ) as response:
                raw = response.read(30 * 1024 * 1024 + 1)
            if len(raw) > 30 * 1024 * 1024:
                raise ValueError("Image exceeds 30 MiB")
            mime = None
        try:
            from PIL import Image
        except ImportError as exc:
            raise RuntimeError("Pillow is required for pixel-verified lossless images") from exc
        im = Image.open(io.BytesIO(raw))
        im.load()
        mime = Image.MIME.get(im.format, mime)
        if mime not in ["image/png", "image/jpeg", "image/webp", "image/gif"]:
            raise ValueError("Unsupported image content")
        payload = raw
        if not getattr(im, "is_animated", False) and len(raw) > 20000:
            target = io.BytesIO()
            params = {
                "format": "WEBP",
                "lossless": True,
                "quality": 100,
                "method": 4,
                "exact": True,
            }
            if im.info.get("icc_profile"):
                params["icc_profile"] = im.info["icc_profile"]
            im.save(target, **params)
            candidate = target.getvalue()
            check = Image.open(io.BytesIO(candidate))
            check.load()
            if (
                check.size != im.size
                or check.convert("RGBA").tobytes() != im.convert("RGBA").tobytes()
            ):
                raise ValueError("Lossless pixel check failed")
            if len(candidate) < len(raw):
                payload = candidate
                mime = "image/webp"
                self.converted += 1
        uri = "data:" + mime + ";base64," + base64.b64encode(payload).decode()
        self.cache[url] = uri
        self.info[url] = {"width": im.width, "height": im.height}
        return uri


def markdown_fallback(text, *, local=False):
    out = []
    in_list = False

    def inline(line):
        parts = []
        last = 0
        image_source = r"runner-asset:[a-f0-9]{64}" if local else r"https?://[^\s)]+"
        for m in re.finditer(r'!\[([^\]]*)\]\((' + image_source + r')(?:\s+"[^"]*")?\)', line):
            parts.append(H(line[last : m.start()]))
            parts.append('<img src="' + H(m.group(2)) + '" alt="' + H(m.group(1)) + '">')
            last = m.end()
        parts.append(H(line[last:]))
        return re.sub(r"\*\*(.*?)\*\*", r"<strong>\1</strong>", "".join(parts))

    for line in (text or "").splitlines():
        m = re.match(r"^\s*(\d+)\.\s+(.*)$", line)
        if m:
            if not in_list:
                out.append('<ol start="' + m.group(1) + '">')
                in_list = True
            out.append("<li>" + inline(m.group(2)) + "</li>")
            continue
        if in_list:
            out.append("</ol>")
            in_list = False
        if line.strip():
            out.append("<p>" + inline(line) + "</p>")
    if in_list:
        out.append("</ol>")
    return "".join(out)


class ElementAttrs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.attrs = {}

    def handle_starttag(self, tag, attrs):
        self.attrs = dict(attrs)


class BodySafety(HTMLParser):
    ALLOWED = {
        "p",
        "strong",
        "em",
        "b",
        "i",
        "u",
        "br",
        "a",
        "ul",
        "ol",
        "li",
        "blockquote",
        "pre",
        "code",
        "hr",
        "div",
        "span",
        "table",
        "thead",
        "tbody",
        "tfoot",
        "tr",
        "td",
        "th",
        "img",
        "sup",
        "sub",
        "del",
        "s",
        "strike",
        "kbd",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
    }

    def handle_starttag(self, tag, attrs):
        if tag not in self.ALLOWED:
            raise ValueError("Active/unsupported source HTML tag: " + tag)
        for key, value in attrs:
            if key.lower().startswith("on") or key.lower() in {"srcdoc", "contenteditable"}:
                raise ValueError("Active source HTML attribute")
            if value and re.search(
                r"javascript\s*:|vbscript\s*:|@import|expression\s*\(|url\s*\(", value, re.I
            ):
                raise ValueError("External/active source HTML attribute")


def group_evidence(body):
    """将连续的纯截图段落放进同一容器，保留图片之间的正文。"""
    image = r'<span class="evidence"><button\b[^>]*><img\b[^>]*></button></span>'
    spacing = r"\s*(?:<br\s*/?>\s*)*"
    paragraph = rf"<p>{spacing}{image}(?:{spacing}{image})*{spacing}</p>"

    def group(match):
        images = re.findall(image, match[0], flags=re.I)
        if len(images) < 2:
            return match[0]
        return '<div class="evidence-group">' + "".join(images) + "</div>"

    return re.sub(rf"{paragraph}(?:\s*{paragraph})*", group, body, flags=re.I)


def render_body(bug, store, *, local=False):
    body = bug.get("description_html")
    if body is None:
        body = markdown_fallback(bug.get("description"), local=local)
    if re.search(
        r"<(?:script|style|link|iframe|object|embed|form|input|button|base|meta)\b|\son\w+\s*=|javascript\s*:",
        body,
        re.I,
    ):
        raise ValueError("Active HTML found; retain original export and stop: " + bug["ident"])
    safety = BodySafety()
    safety.feed(body)

    def image(m):
        parsed = ElementAttrs()
        parsed.feed(m.group())
        attrs = parsed.attrs
        url = html.unescape(attrs.get("src") or "")
        if url and not url.startswith("data:image/"):
            url = urljoin(bug.get("url", ""), url)
        if not url:
            raise ValueError("Image has no source")
        uri = store.load(url)
        meta = store.info.get(url, {})
        size = f' width="{meta["width"]}" height="{meta["height"]}"' if meta else ""
        return f'<span class="evidence"><button type="button" class="image-button" aria-label="放大截图"><img src="{uri}" data-source-url="{H(url)}" alt="{H(html.unescape(attrs.get("alt", "截图")))}" loading="lazy" decoding="async"{size}></button></span>'

    body = re.sub(r"<img\b[^>]*>", image, body, flags=re.I)
    body = group_evidence(body)
    marker = re.compile(
        r"<p>\s*<strong>\s*【?(前置条件|复现步骤|操作步骤|预期结果|实际结果)】?\s*</strong>\s*</p>",
        re.I,
    )
    matches = list(marker.finditer(body))
    if matches:
        chunks = []
        if body[: matches[0].start()].strip():
            chunks.append(
                '<div class="report-source-content">' + body[: matches[0].start()] + "</div>"
            )
        for i, m in enumerate(matches):
            end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
            label = "操作步骤" if m.group(1) == "复现步骤" else m.group(1)
            chunks.append(
                '<section class="bug-section"><h3>【'
                + label
                + "】</h3>"
                + body[m.end() : end]
                + "</section>"
            )
        return "".join(chunks)
    return '<section class="bug-section report-source-content">' + body + "</section>"


def bug_summary(bugs):
    statuses = Counter(b["issue_state"]["title"] for b in bugs)
    return f"{len(bugs)} 条记录" + "".join(f" · {s} {n} 条" for s, n in statuses.items())


def unknown_overview(bugs, date):
    values = {
        "reportDate": date,
        "coverageSummary": "测试用例统计未提供",
        "coverageRows": '<tr><td colspan="6"><p class="feature-summary">尚未关联测试用例统计</p></td></tr>',
        "coverageTotals": "",
        "casePriorityRows": "",
    }
    metrics = [
        ("用例总数", "—", "未提供"),
        ("覆盖功能", "—", "未提供"),
        ("冒烟用例", "—", "未提供"),
        ("Bug 记录", str(len(bugs)), bug_summary(bugs).split(" · ", 1)[-1]),
    ]
    values["summaryBand"] = (
        '<div class="summary-band glass">'
        + "".join(
            f'<div class="metric"><p class="metric-label">{a}</p><p class="metric-value">{b}</p><p class="metric-note">{H(c)}</p></div>'
            for a, b, c in metrics
        )
        + "</div>"
    )
    for p in ["P0", "P1", "P2", "P3"]:
        values["casePriorityRows"] += (
            f'<div class="priority-item {p.lower()}"><div class="priority-line"><span class="priority-label"><i class="dot" aria-hidden="true"></i>{p}</span><strong>—</strong></div><div class="bar-track" aria-hidden="true"></div></div>'
        )
    values["bugPriorityBadges"] = bug_priority_distribution(bugs)
    return (
        fill((ASSETS / "overview.html").read_text(), values),
        {"total": None, "groupCount": None, "priorities": {}, "groups": []},
        "用例统计依据：未提供",
    )


def priority_row(label, count, total, tone):
    """共用一条比例尺，用例和缺陷各以本组总数为分母。"""
    percent = 100 * count / total if total else 0
    return (
        f'<span class="priority-item {tone}"><span class="priority-line">'
        f'<span class="priority-label"><i class="dot" aria-hidden="true"></i>{H(label)}</span>'
        f'<strong>{count} 条 · {percent:.1f}%</strong></span>'
        f'<span class="bar-track" aria-hidden="true">'
        f'<span class="bar-fill" style="width:{percent:.4f}%"></span></span></span>'
    )


def case_overview(bugs, date, groups):
    """按已确认的功能范围展示当前项目用例的可核验统计。"""
    priorities = ("P0", "P1", "P2", "P3")
    totals = {key: sum(group["priorities"][key] for group in groups) for key in priorities}
    total = sum(group["total"] for group in groups)
    smoke = sum(group["smoke"] for group in groups)
    metrics = (
        ("用例总数", total, "所选功能范围"),
        ("覆盖功能", len(groups), "已确认的用例功能"),
        ("冒烟用例", smoke, "包含在用例总数内"),
        ("Bug 记录", len(bugs), bug_summary(bugs).split(" · ", 1)[-1]),
    )
    values = {
        "reportDate": date,
        "coverageSummary": "来源于当前项目的测试用例",
        "coverageRows": "".join(
            '<tr><th scope="row">'
            + H(group["title"])
            + '</th><td data-label="用例数">'
            + str(group["total"])
            + "</td>"
            + "".join(f'<td data-label="{key}">{group["priorities"][key]}</td>' for key in priorities)
            + "</tr>"
            for group in groups
        ),
        "coverageTotals": '<tr><th scope="row">合计</th><td data-label="用例数">'
        + str(total)
        + "</td>"
        + "".join(f'<td data-label="{key}">{totals[key]}</td>' for key in priorities)
        + "</tr>",
        "summaryBand": '<div class="summary-band glass">'
        + "".join(
            f'<div class="metric"><p class="metric-label">{label}</p><p class="metric-value">{value}'
            f'</p><p class="metric-note">{H(note)}</p></div>'
            for label, value, note in metrics
        )
        + "</div>",
        "casePriorityRows": "".join(
            priority_row(key, totals[key], total, key.lower())
            for key in priorities
        ),
        "bugPriorityBadges": bug_priority_distribution(bugs),
    }
    coverage = {
        "total": total,
        "groupCount": len(groups),
        "smokeTotal": smoke,
        "smokeIsSubset": True,
        "priorities": totals,
        "groups": groups,
    }
    return (
        fill((ASSETS / "overview.html").read_text(), values),
        coverage,
        "用例统计依据：当前项目测试用例",
    )


def execution_distribution(execution):
    """用报告中的已判定用例展示总量、数量和占比。"""
    passed, failed = execution.get("passed"), execution.get("failed")
    if passed is None or failed is None or passed + failed == 0:
        return ""
    total = passed + failed
    pass_percent = 100 * passed / total
    legend = "".join(
        f'<div class="result-row result-{tone}"><dt>{label}</dt>'
        f'<dd>{count} 条</dd><dd>{100 * count / total:.1f}%</dd></div>'
        for tone, label, count in (("passed", "通过", passed), ("failed", "未通过", failed))
    )
    return (
        '<figure class="result-chart" aria-label="已判定用例占比">'
        '<div class="result-ring"><svg viewBox="0 0 100 100" aria-hidden="true" focusable="false">'
        '<circle class="result-failed" cx="50" cy="50" r="44"/>'
        '<circle class="result-passed" cx="50" cy="50" r="44" pathLength="100" '
        f'stroke-dasharray="{pass_percent:.6f} {100 - pass_percent:.6f}" '
        'transform="rotate(-90 50 50)"/></svg>'
        f'<span class="result-center"><b>{total}</b><small>已判定</small></span></div>'
        f'<figcaption><h3>用例执行结果</h3><dl>{legend}</dl></figcaption></figure>'
    )


def test_context_panel(context):
    if not context or context.get("confirmed") is not True:
        raise ValueError("Confirm test features and period with the user before rendering")
    features = context.get("features")
    if (
        not isinstance(features, list)
        or not features
        or any(not isinstance(x, str) or not x.strip() for x in features)
    ):
        raise ValueError("Confirmed test features are required")
    period = context.get("period", {})
    start = datetime.fromisoformat(period.get("start", "").replace("Z", "+00:00"))
    end = datetime.fromisoformat(period.get("end", "").replace("Z", "+00:00"))
    if not start.tzinfo or not end.tzinfo or start > end:
        raise ValueError("Test period requires ordered timezone-aware timestamps")
    execution = context.get("execution") or {}
    counts = []
    keys = [("passed", "通过"), ("failed", "未通过")]
    keys.extend(
        (key, name)
        for key, name in (("blocked", "阻塞"), ("incomplete", "待核验"), ("notTested", "未测"))
        if key in execution
    )
    for key, name in keys:
        count = execution.get(key)
        if count is not None and (type(count) is not int or count < 0):
            raise ValueError("Execution counts must be non-negative integers or null")
        counts.append(name + "：" + ("未提供" if count is None else str(count) + " 条"))
    if any(execution.get(k) is not None for k in ("passed", "failed")) and not execution.get(
        "source"
    ):
        raise ValueError("Execution counts require a confirmed source")
    batch_source = (
        f'<span class="context-source">{H(execution["source"])}</span>' if execution.get("batch") else ""
    )
    precision = context.get("datePrecision", period.get("datePrecision", "minute"))
    if precision not in {"day", "minute"}:
        raise ValueError("Unsupported test period datePrecision")
    label = (
        (start.strftime("%Y-%m-%d") + " 至 " + end.strftime("%Y-%m-%d"))
        if precision == "day"
        else start.isoformat(sep=" ", timespec="minutes")
        + " 至 "
        + end.isoformat(sep=" ", timespec="minutes")
    )
    chart = execution_distribution(execution)
    other_results = "；".join(counts[2:] if chart else counts)
    return (
        '<section id="test-context" aria-label="本次测试信息">'
        + '<div class="context-details">'
        + f'<p>测试周期：{H(label)}</p>'
        + (f'<p aria-label="用例执行结果">{other_results}</p>' if other_results else "")
        + batch_source
        + f'<details class="feature-list"><summary>本次测试功能点（{len(features)} 项）</summary><ul>'
        + "".join("<li>" + H(x) + "</li>" for x in features)
        + "</ul></details></div>"
        + chart
        + "</section>"
    )


def overview_with_context(overview, context):
    """将范围、周期和覆盖数据排在同一个概览中，也支持刷新旧版报告。"""
    overview = re.sub(r'<section id="test-context".*?</section>', "", overview, flags=re.S)
    panel = test_context_panel(context)
    heading = '<div class="page-intro">'
    layout = '<div class="overview-layout">'
    band = '<div class="summary-band glass">'
    if any(marker not in overview for marker in (heading, layout, band)):
        # 自定义旧版概览保留原有排版，仍展示本次范围与执行结果。
        start = overview.index(">") + 1
        return overview[:start] + panel + overview[start:]
    if '<div class="overview-summary glass">' not in overview:
        overview = overview.replace(heading, '<div class="overview-summary glass">' + heading, 1)
        overview = overview.replace(layout, "</div>" + layout, 1)
    return overview.replace(band, panel + band, 1)



def bug_priority_distribution(bugs):
    counts = Counter(b.get("priority_human") or "未提供" for b in bugs)
    ordered = dict.fromkeys([*PRIORITY_CLASSES, *counts])
    return "".join(
        priority_row(label, counts[label], len(bugs), PRIORITY_CLASSES.get(label, "unknown"))
        for label in ordered if counts[label]
    ) or '<p class="source-note">本报告没有 Bug</p>'



def parent_identity(url):
    parsed = urlparse(url)
    return parsed.scheme, parsed.netloc, parsed.path, tuple(parse_qs(parsed.query).get("issue", []))


def preserved_overview(baseline, bugs, date, parent_url):
    old = data_script(baseline, "report-data")
    start = baseline.find('<section id="panel-overview"')
    end = baseline.find('<section id="panel-bugs"')
    if not old or start < 0 or end < 0:
        return unknown_overview(bugs, date)
    source = data_script(baseline, "gitee-source") or old
    # Ignore transient UI query tabs, while keeping the enterprise path and
    # parent identity distinct for both data sources.
    if source.get("sourceUrl") and parent_identity(source["sourceUrl"]) != parent_identity(
        parent_url
    ):
        raise ValueError("Baseline belongs to a different Bug parent")
    panel = baseline[start:end].strip()
    # 早期报告的比例已写入宽度，刷新时补回显示色条所需的类。
    panel = panel.replace(
        '<div class="bar-track" aria-hidden="true"><span style="width:',
        '<div class="bar-track" aria-hidden="true"><span class="bar-fill" style="width:',
    )
    panel = re.sub(
        r'<span class="date-stamp">报告整理日期.*?</span>',
        f'<span class="date-stamp">报告整理日期 · {date}</span>',
        panel,
    )
    panel = re.sub(
        r'(<p class="metric-label">Bug 记录</p><p class="metric-value">).*?(</div>)',
        lambda m: (
            m.group(1)
            + str(len(bugs))
            + '<span>条</span></p><p class="metric-note">'
            + H(bug_summary(bugs).split(" · ", 1)[-1])
            + "</p>"
            + m.group(2)
        ),
        panel,
        flags=re.S,
    )
    panel = re.sub(
        r'<div class="bug-mini-stats">.*?</div>',
        '<div class="bug-mini-stats">' + bug_priority_distribution(bugs) + "</div>",
        panel,
        flags=re.S,
    )
    footer = re.search(r'<footer class="report-footer"><span>(.*?)</span>', baseline, re.S)
    dynamic = {
        "testContext",
        "bugs",
        "optimizations",
        "bugCount",
        "bugStatuses",
        "optimizationCount",
        "imageCount",
        "bugImageCount",
        "optimizationImageCount",
        "projectId",
        "sourceUrl",
        "parentIdent",
        "optimizationSourceUrl",
        "optimizationParentIdent",
    }
    return (
        panel,
        {k: v for k, v in old.items() if k not in dynamic},
        footer.group(1) if footer else "用例统计依据：已有报告",
    )


class HTMLAudit(HTMLParser):
    VOID = {
        "meta",
        "link",
        "img",
        "input",
        "br",
        "hr",
        "col",
        "source",
        "wbr",
        "area",
        "base",
        "embed",
        "param",
        "track",
    }

    def __init__(self):
        super().__init__()
        self.stack = []
        self.ids = []
        self.errors = []
        self.imgs = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids.append(attrs["id"])
        if tag == "img":
            self.imgs += bool(attrs.get("src", "").startswith("data:image/"))
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        if self.stack and self.stack[-1] == tag:
            self.stack.pop()
        else:
            self.errors.append(tag)


def render_collection(data, items, store, prefix):
    """Build both workbenches with identical content/layout conventions."""
    options = []
    articles = []
    index = []
    expected_urls = []
    parent_url = urlparse(data["sourceUrl"])
    local = data.get("sourceType") == "workbench"
    for n, b in enumerate(items, 1):
        key = prefix + "-" + b["ident"]
        status = b["issue_state"]["title"]
        priority = b.get("priority_human") or "未提供"
        chips = badge(priority) + badge(status, True)
        options.append(
            f'<button type="button" class="bug-option" data-id="{H(key)}" aria-current="{str(n == 1).lower()}" aria-controls="{H(key)}"><span class="bug-option-meta"><span class="bug-id">#{H(b["ident"])}</span>{chips}</span><span class="bug-option-title">{H(b["title"])}</span></button>'
        )
        url = b.get("url", "")
        link = ""
        if not local:
            if not url:
                raise ValueError("Missing Gitee detail URL")
            parsed = urlparse(url)
            if (
                parsed.scheme != "https"
                or parsed.hostname != parent_url.hostname
                or parsed.path != parent_url.path
                or parsed.username
                or parsed.password
                or parse_qs(parsed.query).get("issue") != [b["ident"]]
            ):
                raise ValueError(
                    "Gitee detail URL does not match its parent origin/path and work item identifier"
                )
            link = f'<a class="bug-id" href="{H(url)}" target="_blank" rel="noopener noreferrer" title="查看 Gitee 原工作项 #{H(b["ident"])}">Gitee ↗</a>'
        hidden = " hidden" if n > 1 else ""
        body = render_body(b, store, local=local)
        rendered_urls = list(
            dict.fromkeys(html.unescape(x) for x in re.findall(r'data-source-url="([^"]+)"', body))
        )
        if any(u not in rendered_urls for u in b.get("image_urls", [])):
            raise ValueError("A necessary image was not rendered: " + b["ident"])
        articles.append(
            f'<article class="bug-article" id="{H(key)}" data-gitee-ident="{H(b["ident"])}"{hidden}><header class="detail-heading"><div class="detail-meta"><span class="bug-id">#{H(b["ident"])}</span>{chips}{link}</div><h2 tabindex="-1">{H(b["title"])}</h2></header>'
            + body
            + "</article>"
        )
        expected_urls.extend(rendered_urls)
        index.append(
            {
                "id": key,
                "ident": b["ident"],
                "title": b["title"],
                "priority": priority,
                "status": status,
                "url": url,
                "imageUrls": rendered_urls,
                "search": b["title"] + " " + b["ident"] + " " + (b.get("description") or ""),
            }
        )
    return {
        "options": "".join(options),
        "articles": "".join(articles),
        "index": index,
        "imageCount": len(expected_urls),
        "states": list(dict.fromkeys(b["issue_state"]["title"] for b in items)),
        "priorities": list(dict.fromkeys((b.get("priority_human") or "未提供") for b in items)),
    }


def filtered_source(data, items, collection):
    # Full issue collections and cancelled records stay in the local collector
    # output, never in the shareable HTML or its hidden source scripts.
    raw = {
        k: v
        for k, v in data.items()
        if k not in {"issues", "bugs", "optimizations", "imageMap", "testContext"}
    }
    raw["issues" if collection == "optimizations" else collection] = [
        {k: v for k, v in b.items() if k not in {"images"}} for b in items
    ]
    raw["bugCount" if collection == "bugs" else "optimizationCount"] = len(items)
    return raw


def select_options(values, caption):
    return (
        '<option value="">'
        + H(caption)
        + "</option>"
        + "".join(f'<option value="{H(v)}">{H(v)}</option>' for v in values)
    )


def render(args):
    data = json.loads(Path(args.data).read_text())
    data.setdefault(
        "sourceUrl",
        data.get("metadata", {}).get("sourceUrl", data.get("parent", {}).get("url", "")),
    )
    bugs = validate_source(data)
    selected_statuses = getattr(args, "bug_statuses", None)
    if selected_statuses is not None:
        bugs = [row for row in bugs if row["issue_state"]["title"] in selected_statuses]
    optimization_path = getattr(args, "optimization_data", None)
    optimization_data = {"sourceUrl": ""}
    optimizations = []
    if optimization_path:
        optimization_data = json.loads(Path(optimization_path).read_text())
        optimization_data.setdefault(
            "sourceUrl",
            optimization_data.get("metadata", {}).get(
                "sourceUrl", optimization_data.get("parent", {}).get("url", "")
            ),
        )
        optimizations = validate_source(optimization_data, "optimizations")
        if optimization_data["parent"]["id"] == data["parent"]["id"]:
            raise ValueError("Bug and optimization exports must have separate parents")
    baseline_path = Path(args.baseline) if args.baseline else None
    before = baseline_path.read_bytes() if baseline_path else None
    baseline = before.decode() if before else ""
    old_optimization_source = data_script(baseline, "optimization-source") if baseline else None
    baseline_url = (old_optimization_source or {}).get("sourceUrl")
    if (
        optimization_path and baseline_url
        and parent_identity(baseline_url) != parent_identity(optimization_data["sourceUrl"])
    ):
        raise ValueError("Baseline belongs to a different optimization parent")
    logo = (
        None
        if getattr(args, "no_logo", False)
        else select_logo(data["parent"]["title"], args.logo, baseline)
    )
    brand = logo["projectId"] if logo else None
    prefix = data["parent"]["title"].split("｜")[0].split("|")[0].strip()
    prefix = re.sub(r"\s*[vV]\s*(\d+(?:\.\d+)*)", r"V\1", prefix)
    title = prefix + "测试报告"
    if baseline:
        old_title = re.search(r"<title>(.*?)</title>", baseline, re.S)
        if old_title:
            title = html.unescape(old_title.group(1))
    now = datetime.now(ZoneInfo(args.timezone)) if args.timezone else datetime.now().astimezone()
    date = now.strftime("%Y.%m.%d")
    image_map = json.loads(Path(args.image_map).read_text()) if args.image_map else {}
    store = ImageStore(baseline_images(baseline), image_map, args.allow_image_download)
    overview, coverage, source_note = (
        preserved_overview(baseline, bugs, date, data.get("sourceUrl", ""))
        if baseline
        else unknown_overview(bugs, date)
    )
    if getattr(args, "new_round", False):
        groups = args.case_groups
        overview, coverage, source_note = (
            case_overview(bugs, date, groups) if groups else unknown_overview(bugs, date)
        )
    context_path = getattr(args, "test_context", None)
    context = (
        json.loads(Path(context_path).read_text())
        if context_path
        else data.get("testContext")
        or (data_script(baseline, "report-data") or {}).get("testContext")
    )
    overview = overview_with_context(overview, context)
    bug_view = render_collection(data, bugs, store, "bug")
    optimization_view = render_collection(optimization_data, optimizations, store, "optimization")
    image_count = bug_view["imageCount"] + optimization_view["imageCount"]
    raw = filtered_source(data, bugs, "bugs")
    optimization_raw = filtered_source(optimization_data, optimizations, "optimizations")
    report = {
        **coverage,
        "testContext": context,
        "bugs": bug_view["index"],
        "optimizations": optimization_view["index"],
        "bugCount": len(bugs),
        "optimizationCount": len(optimizations),
        "imageCount": image_count,
        "bugImageCount": bug_view["imageCount"],
        "optimizationImageCount": optimization_view["imageCount"],
        "projectId": brand,
        "sourceUrl": data.get("sourceUrl"),
        "parentIdent": data["parent"]["ident"],
        "optimizationSourceUrl": optimization_data["sourceUrl"],
        "optimizationParentIdent": optimization_data.get("parent", {}).get("ident", ""),
    }

    if selected_statuses is not None:
        report["bugStatuses"] = sorted(selected_statuses)

    def json_html(x):
        return json.dumps(x, ensure_ascii=False).replace("<", "\\u003c")

    optimization_values = {
        "optimizationCount": len(optimizations),
        "optimizationSummary": H(bug_summary(optimizations)),
        "optimizationSourceCaption": (
            "来源：Gitee · " + date if optimization_path else "未配置待优化项来源"
        ),
        "optimizationPriorityOptions": select_options(
            optimization_view["priorities"], "全部优先级"
        ),
        "optimizationStatusOptions": select_options(optimization_view["states"], "全部状态"),
        "optimizationOptions": optimization_view["options"],
        "optimizationArticles": optimization_view["articles"],
        "optimizationDetailHidden": "" if optimizations else " hidden",
        "optimizationEmptyHidden": " hidden" if optimizations else "",
        "optimizationDetailPosition": f"1 / {len(optimizations)}" if optimizations else "0 / 0",
        "optimizationNextDisabled": " disabled" if len(optimizations) < 2 else "",
    }
    values = {
        "reportTitle": H(title),
        "logoMarkup": logo_markup(logo),
        "overviewPanel": overview,
        "bugCount": len(bugs),
        "bugSummary": H(bug_summary(bugs)),
        "bugSourceCaption": (
            "来源：本地工作台 · " if data.get("sourceType") == "workbench" else "来源：Gitee · "
        ) + date,
        "priorityOptions": select_options(bug_view["priorities"], "全部优先级"),
        "statusOptions": select_options(bug_view["states"], "全部状态"),
        "bugOptions": bug_view["options"],
        "bugArticles": bug_view["articles"],
        "detailHidden": "" if bugs else " hidden",
        "emptyHidden": " hidden" if bugs else "",
        "detailPosition": f"1 / {len(bugs)}" if bugs else "0 / 0",
        "nextDisabled": " disabled" if len(bugs) < 2 else "",
        "coverageSourceNote": source_note,
        "parentTitle": H(data["parent"]["title"]),
        "optimizationCount": len(optimizations),
        "optimizationPanel": fill((ASSETS / "optimizations.html").read_text(), optimization_values),
        "reportData": json_html(report),
        "rawSource": json_html(raw),
        "optimizationRawSource": json_html(optimization_raw),
        "appJs": (ASSETS / "report-ui.js").read_text(),
    }
    output = fill((ASSETS / "report.html").read_text(), values)
    audit = HTMLAudit()
    audit.feed(output)
    if audit.errors or audit.stack or len(audit.ids) != len(set(audit.ids)):
        raise ValueError("HTML structure/IDs failed validation")
    if baseline_path and baseline_path.read_bytes() != before:
        raise ValueError("Baseline changed during rendering")
    target = Path(args.output)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and not args.replace:
        raise ValueError("Output exists; generate a new file or explicitly allow replacement")
    old = target.read_bytes() if target.exists() else None
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=target.parent, delete=False, suffix=".tmp"
    ) as f:
        f.write(output)
        f.flush()
        os.fsync(f.fileno())
        tmp = Path(f.name)
    try:
        if (target.read_bytes() if target.exists() else None) != old:
            raise ValueError("Output changed concurrently")
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()
    if target.read_text() != output:
        raise ValueError("Readback mismatch")
    return {
        "output": str(target),
        "project": brand,
        "bugs": len(bugs),
        "optimizations": len(optimizations),
        "imageCount": image_count,
        "bugImageCount": bug_view["imageCount"],
        "optimizationImageCount": optimization_view["imageCount"],
        "compressedImages": store.converted,
        "bytes": target.stat().st_size,
        "unknownCoverage": coverage.get("total") is None,
        "theme": "liquid-glass",
        "validation": "code-only",
        "rawBodyPreserved": True,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--data", required=True)
    parser.add_argument("--optimization-data")
    parser.add_argument("--output", required=True)
    parser.add_argument("--test-context")
    parser.add_argument("--baseline")
    parser.add_argument("--logo")
    parser.add_argument("--no-logo", action="store_true")
    parser.add_argument("--image-map")
    parser.add_argument("--timezone")
    parser.add_argument("--allow-image-download", action="store_true")
    parser.add_argument("--replace", action="store_true")
    args = parser.parse_args()
    print(json.dumps(render(args), ensure_ascii=False))
