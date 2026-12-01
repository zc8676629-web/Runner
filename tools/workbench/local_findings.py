"""导入 Runner 已生成的本地 Bug 草稿，复用项目和图片存储。"""

import json
import os
from pathlib import Path

from dashboard_data import SKIP_DIRS, signature
from runner_core.bug_reference import describe_input_actions, plain_draft_body, plain_words

from . import gitee_bug as gitee
from .image_marks import marked_picture
from .screenshot_marks import ScreenshotMarks
from .store import WorkspaceError


def finding_diagnostics(finding):
    """保留供排查使用的事实，提交正文只取复现信息。"""
    identity = finding.get("object") or finding.get("scheme") or {}
    return {
        "object_name": identity.get("name") or identity.get("id"),
        "object_url": identity.get("url"),
        "observed_at": finding.get("observed_at"),
        "expected_source": finding.get("expected_source"),
        "evidence_source": finding.get("evidence_source"),
    }


def screenshot_asset(store, project, image, saved=None, regions=None):
    """只为同一份已校验的截图绘制上游核对过的区域。"""
    content = image.read_bytes()
    if regions and saved and saved.get("sha256") == gitee.sha(content):
        try:
            return store.save_asset(project, marked_picture(content, regions))
        except (WorkspaceError, gitee.BugError):
            pass  # 无法绘制时保留真实原图，仍可在工作台里框选。
    return store.save_asset(project, content)


def picture_reference(store, project, root, path, description, saved=None, regions=None):
    """只引用所关联目录内的图片，无法读取的附件仍可从原记录核对。"""
    image = (root / path).resolve()
    try:
        if not image.is_relative_to(root) or image.stat().st_size > gitee.MAX_BYTES:
            return ""
        digest = screenshot_asset(store, project, image, saved, regions)
    except (OSError, gitee.BugError):
        return ""
    label = str(description or "现场截图").replace("[", "（").replace("]", "）")
    return f"![{' '.join(label.splitlines())}](runner-asset:{digest})"


def finding_body(finding, render_image, template=""):
    """把已有步骤和结果填入草稿，截图跟随相应步骤。"""
    detail = (finding.get("reference") or {}).get("include_input_text") is True

    def describe(text):
        return text if detail else describe_input_actions(plain_words(text))

    steps = []
    for index, step in enumerate(finding.get("steps", []), 1):
        marker = f"{index}. "
        indent = " " * len(marker)
        text = describe(step["text"].strip()).replace("\n", "\n" + indent)
        steps.append(marker + text)
        for image in step.get("images", []):
            if reference := render_image(image):
                steps.append(f"\n{indent}{reference}\n")
    sections = {
        "前置条件": describe(finding.get("preconditions") or ""),
        "复现步骤": "\n".join(steps).strip(),
        "预期结果": finding.get("expected") or "",
        "实际结果": describe(finding.get("actual") or ""),
    }
    # 普通草稿模板包含手写提示，只有明确支持插值的规范才用于成品。
    if all("{{" + name + "}}" in template for name in ("复现步骤", "预期结果", "实际结果")):
        for name, value in sections.items():
            template = template.replace("{{" + name + "}}", value)
        return template.strip()
    return "\n\n".join(f"**【{name}】**\n\n{value}" for name, value in sections.items() if value)


def draft_records(root):
    """查找固定格式的 Bug 草稿索引，跳过发布包、任务产物和软链接。"""
    excluded = SKIP_DIRS | {"images", "archive", "downloads", "node_modules"}
    for folder, dirs, _ in os.walk(root):
        base = Path(folder)
        records = base / ".records"
        if ".records" in dirs and not records.is_symlink():
            yield from sorted(records.glob("*.json"))
            dirs.clear()
            continue
        dirs[:] = [
            name for name in dirs if name not in excluded and not name.startswith((".", "release-"))
        ]


class LocalFindings:
    """将已确认的结构化记录导入一次，后续保留工作台里的修改。"""

    def __init__(self, store):
        self.store = store
        self.seen = {}
        self.screenshot_marks = ScreenshotMarks(store.directory)

    def scan(self, sources):
        """定期导入新的本地缺陷，普通阻塞或失败的运行状态不会变成缺陷。"""
        current = set()
        for source in sources:
            for path in draft_records(Path(source["path"])):
                if path.is_symlink():
                    continue
                key = (source["project"], path)
                current.add(key)
                version = signature(path)
                if version == self.seen.get(key):
                    continue
                try:
                    deferred = self.import_record(source, path)
                except (OSError, ValueError, TypeError, KeyError, gitee.BugError):
                    continue
                if not deferred:
                    self.seen[key] = version
        self.seen = {key: stamp for key, stamp in self.seen.items() if key in current}

    def import_record(self, source, path):
        """从已确认的事实生成正式正文，将原稿保留为排查依据。"""
        record = json.loads(path.read_text(encoding="utf-8"))
        finding = record.get("finding", {})
        if (
            finding.get("project_id", "example") != source["product"]
            or finding.get("category") != "product"
            or finding.get("review_status") != "confirmed"
            or finding.get("conclusion") != "FAIL"
            or str(finding.get("disposition", "")).startswith("WITHDRAWN")
            or finding.get("acceptance_review", {}).get("status")
            in {"withdrawn", "exempt", "pending"}
        ):
            return
        identity = finding.get("object") or finding.get("scheme") or {}
        origin = gitee.sha(
            json.dumps([source["product"], finding["id"], identity.get("url")]).encode()
        )
        reference = {"finding": finding["id"], "runner_record": origin}
        project = source["project"]
        root = path.parent.parent.resolve()
        draft = (root / record["revisions"][-1]["file"]).resolve()
        if not draft.is_relative_to(root) or draft.suffix != ".md" or not draft.is_file():
            return
        diagnostics = {**finding_diagnostics(finding), "record_path": str(draft), "draft_format": 3}
        fields = record.get("reference_fields") or finding.get("reference") or {}
        detail = fields.get("include_input_text") is True
        if detail:
            diagnostics["include_input_text"] = True
        requirements = fields.get("requirement_evidence", [])
        if requirements:
            diagnostics["requirement_evidence"] = requirements
        source_images = [
            image for step in finding.get("steps", []) for image in step.get("images", [])
        ]
        saved_images = record.get("images", [])

        auto_regions = {}
        deferred = False
        pairs = list(zip(source_images, saved_images))
        if not any(saved.get("marked_regions", image.get("marked_regions")) for image, saved in pairs):
            candidates = sorted(reversed(pairs), key=lambda pair: bool(
                pair[0].get("mark_text") or pair[0].get("mark_empty_fields")
            ), reverse=True)
            for image, saved in candidates:
                if saved.get("status") != "saved":
                    continue
                image_path = (root / saved["path"]).resolve()
                if not image_path.is_relative_to(root / "images") or not image_path.is_file():
                    continue
                regions, deferred = self.screenshot_marks.resolve(
                    (project, path), finding, record["revisions"][0].get("at"),
                    image_path, saved, image.get("description"),
                    hints={key: image[key] for key in ("mark_text", "mark_empty_fields") if key in image},
                )
                if regions:
                    auto_regions[saved["path"]] = regions
                break

        def regions_for(saved, image):
            return (
                saved.get("marked_regions", image.get("marked_regions"))
                or auto_regions.get(saved.get("path"))
            )

        marks = [
            (saved.get("sha256"), regions_for(saved, image))
            for image, saved in zip(source_images, saved_images)
            if saved.get("status") == "saved" and regions_for(saved, image)
        ]
        if marks:
            diagnostics["image_marks_version"] = gitee.sha(
                json.dumps(marks, sort_keys=True).encode()
            )
        published = record.get("reference")
        title = finding["title"] if detail else plain_words(finding["title"])
        if published:
            readable = (root / published["file"]).resolve()
            if (
                not readable.is_relative_to(root / "参考稿")
                or readable.suffix != ".md"
                or not readable.is_file()
            ):
                return
            title = (
                published["title"]
                if detail or "title" in fields
                else plain_words(published["title"])
            )
        title = describe_input_actions(title, include_input_text=detail)
        if published:
            diagnostics["reference_file"] = str(readable)
            diagnostics["reference_version"] = gitee.sha(
                json.dumps(
                    [published["sha256"], title, diagnostics["draft_format"], detail, marks]
                ).encode()
            )
        if self.store.has_runner_diagnostics(project, reference, diagnostics):
            return deferred
        attachments = iter(saved_images)
        images = root / "images"
        marked = {
            (root / saved["path"]).resolve(): (saved, regions_for(saved, image))
            for image, saved in zip(source_images, saved_images)
            if saved.get("status") == "saved" and regions_for(saved, image)
        }

        def render_image(image):
            saved = next(attachments, {})
            if saved.get("status") != "saved":
                return ""
            path = (root / saved["path"]).resolve()
            return picture_reference(
                self.store,
                project,
                images,
                path,
                image.get("description"),
                saved,
                regions_for(saved, image),
            )

        if published:
            body = self.import_markdown(
                project,
                root,
                readable.read_text(encoding="utf-8"),
                directory=readable.parent,
                marked=marked,
            )
            body = plain_draft_body(
                body,
                include_input_text=detail,
                use_plain_words=not fields.keys() & {"steps", "actual", "preconditions"},
            )
        elif finding.get("steps") and finding.get("expected") and finding.get("actual"):
            body = finding_body(
                {**finding, "reference": fields},
                render_image,
                self.store.project(project)["template"],
            )
        else:
            # 旧记录可能只有 Markdown，没有逐步结果可供映射。
            legacy = self.import_markdown(project, root, draft.read_text(encoding="utf-8"))
            body = plain_draft_body(legacy, include_input_text=detail, use_plain_words=False)
        self.store.new_bug(
            project,
            source=reference,
            title=title,
            body=body,
            diagnostics=diagnostics,
        )
        return deferred

    def import_markdown(self, project, root, body, directory=None, marked=None):
        """把已发布的稿件及其相对图片引用导入工作台。"""
        converted = []
        for span in reversed(gitee.image_spans(body)):
            original = span["token"]
            image = ((directory or root) / original).resolve()
            if not image.is_relative_to(root / "images") or not image.is_file():
                continue
            if image.stat().st_size > gitee.MAX_BYTES:
                continue
            args = (marked or {}).get(image, ())
            digest = screenshot_asset(self.store, project, image, *args)
            body = body[: span["start"]] + "runner-asset:" + digest + body[span["end"] :]
            converted.append(original)
        for original in converted:
            body = body.replace(f"截图图片地址：`{original}`\n", "")
            body = body.replace(f"[查看原图](<{original}>)\n", "")
        return body
