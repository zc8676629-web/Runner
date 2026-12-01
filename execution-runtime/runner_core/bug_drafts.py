"""将已审核发现转成独立 Bug 草稿，并保存稳定图片副本。

先校验原预期、方案和证据；不覆盖用户修改，不提交远端问题。"""

import argparse
import fcntl
import hashlib
import json
import os
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from .bug_reference import publish_reference, reference_fields
from .engine import atomic_json, digest

MAX_IMAGE_BYTES = 1024 * 1024


def validate_finding(finding):
    """核对发现已获审核、原预期一致且对象身份完整，再允许落 Bug 草稿。"""
    if not isinstance(finding, dict):
        raise ValueError("INVALID_FINDING")
    if (
        finding.get("category") != "product"
        or finding.get("review_status") != "confirmed"
        or finding.get("conclusion") != "FAIL"
        or finding.get("evidence_kind") not in {"current_page", "user_confirmed"}
    ):
        raise ValueError("NOT_A_CONFIRMED_PRODUCT_BUG")
    for key in (
        "id",
        "title",
        "expected",
        "actual",
        "expected_source",
        "evidence_source",
        "observed_at",
    ):
        if not isinstance(finding.get(key), str) or not finding[key].strip():
            raise ValueError("MISSING_BUG_FACT: " + key)
    if str(finding.get("disposition", "")).startswith("WITHDRAWN") or finding.get(
        "acceptance_review", {}
    ).get("status") in {"withdrawn", "exempt", "pending"}:
        raise ValueError("ACCEPTANCE_NOT_ACTIVE: do not reissue withdrawn or unconfirmed findings")
    from .projects import finding_identity, load_project

    url = finding_identity(finding).get("url", "")
    parsed = urlsplit(url)

    project = load_project(finding.get("project_id", "example"))
    if (
        parsed.scheme != "https"
        or not project.accepts_url(url)
        or parsed.query
        or parsed.fragment
        or parsed.username
    ):
        raise ValueError("MISSING_OR_UNSAFE_SCHEME_LINK")
    steps = finding.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("MISSING_ACTUAL_REPRODUCTION")
    for step in steps:
        if (
            not isinstance(step, dict)
            or not isinstance(step.get("text"), str)
            or not step["text"].strip()
        ):
            raise ValueError("MISSING_ACTUAL_REPRODUCTION")
        if not isinstance(step.get("images", []), list):
            raise ValueError("INVALID_IMAGE_GROUP")
        if any(not isinstance(image, dict) for image in step.get("images", [])):
            raise ValueError("INVALID_IMAGE_GROUP")
    if sum(len(step.get("images", [])) for step in steps) > 8:
        raise ValueError("TOO_MANY_IMAGES_FOR_BOUNDED_DRAFT")
    if "\n" in finding["title"]:
        raise ValueError("MULTILINE_TITLE")
    return finding


def filename(title):
    """把简短问题标题转换为安全本地文件名。"""
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "-", title).strip(" .")[:90]
    if not name:
        raise ValueError("EMPTY_BUG_FILENAME")
    return name


def captured_regions(capture, key, image_sha):
    """按本次截图的像素坐标换算指定锚点；摘要、取景或对象不匹配时跳过。"""
    if not isinstance(key, str) or not key or capture.get("sha256") != image_sha:
        return []
    frame = capture.get("framing") or {}
    mode = frame.get("mode")
    if mode not in {"uncropped_viewport", "bounded_full_page"} or frame.get("scale") != "css":
        return []
    visible = "inViewport" if mode == "uncropped_viewport" else "inDocument"
    try:
        targets = [a for a in frame["anchors"] if a["key"] == key]
        if len(targets) != 1:
            return []
        anchor = targets[0]
        if not anchor["present"] or not anchor[visible] or anchor["clippedByScroller"]:
            return []
        box = anchor["rect"]
        size = frame["dimensions"]
        offset = frame["scroll"] if mode == "uncropped_viewport" else {"x": 0, "y": 0}
        x, y = (box["x"] - offset["x"]) / size["width"], (box["y"] - offset["y"]) / size["height"]
        w, h = box["width"] / size["width"], box["height"] / size["height"]
        if w > 0 and h > 0 and x >= 0 and y >= 0 and x + w <= 1 and y + h <= 1:
            return [{"x": x, "y": y, "width": w, "height": h}]
    except (KeyError, TypeError, ZeroDivisionError):
        pass
    return []


def image_markdown(image, root, image_dir, number, scheme_url):
    # No image search, resizing, scroll, network fetch, or wait here.
    """生成稳定截图引用与缺图说明，不等待异步截图补齐。"""
    description = str(image.get("description", "问题截图")).replace("\n", " ")
    description = description.replace("[", "（").replace("]", "）")
    source = Path(image.get("path", ""))
    capture = {}
    metadata = image.get("capture_metadata")
    if metadata:
        try:
            capture = json.loads(Path(metadata).read_text())
        except (OSError, ValueError):
            capture = {}
        if capture.get("status") != "captured" or capture.get("expectedUrl") != scheme_url:
            return f"[截图{number}占位：{description}，截图未保存]", {"status": "missing"}
        if capture.get("framing", {}).get("contextComplete") is False:
            description += "（部分取景）"
    if (
        source.suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp"}
        or not source.is_file()
        or source.is_symlink()
    ):
        return f"[截图{number}占位：{description}，截图缺失或尚未完成]", {"status": "missing"}
    # Bound copying; historical source is never changed. The generated folder
    # contains only image bytes and fact sidecars, no browser credentials.
    with source.open("rb") as handle:
        data = handle.read(MAX_IMAGE_BYTES + 1)
    if not data or len(data) > MAX_IMAGE_BYTES:
        return f"[截图{number}占位：{description}，图片超过大小上限或为空]", {"status": "missing"}
    sha = hashlib.sha256(data).hexdigest()
    image_dir.mkdir(parents=True, exist_ok=True)
    destination = image_dir / (sha[:16] + source.suffix.lower())
    if not destination.exists():
        temporary = destination.with_suffix(destination.suffix + ".tmp")
        temporary.write_bytes(data)
        os.replace(temporary, destination)
    relative = destination.relative_to(root).as_posix()
    markings = {"marked_regions": image["marked_regions"]} if "marked_regions" in image else {}
    if not markings and (regions := captured_regions(capture, image.get("mark_anchor"), sha)):
        markings = {"marked_regions": regions}
    return (
        f'截图图片地址：`{destination.resolve()}`\n\n[查看原图](<{destination.resolve()}>)\n\n![{description}](<{destination.resolve()}> "截图{number}")',
        {
            "status": "saved",
            "path": relative,
            "sha256": sha,
            **markings,
        },
    )


def write_draft(finding, output):
    """在独立锁内发布本地草稿新版本，保留原稿与用户修改，不上传远端。"""
    validate_finding(finding)
    fields = finding.get("reference")
    reference_fields(finding, fields)
    from .projects import finding_identity

    finding = {**finding, "scheme": finding_identity(finding)}
    root = Path(output)
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".draft.lock").open("a") as lock:
        # Draft contention must not pause a running route/report indefinitely.
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        bug_key = digest(
            {
                "project_id": finding.get("project_id", "example"),
                "id": finding["id"],
                "url": finding["scheme"]["url"],
            }
        )[:20]
        metadata_dir = root / ".records"
        metadata_dir.mkdir(exist_ok=True)
        record_file = metadata_dir / (bug_key + ".json")
        record = json.loads(record_file.read_text()) if record_file.exists() else {"revisions": []}
        from .projects import load_project

        images = []

        def render_image(image):
            md, evidence = image_markdown(
                image,
                root,
                root / "images" / bug_key,
                len(images) + 1,
                finding["scheme"]["url"],
            )
            images.append(evidence)
            return md

        product = load_project(finding.get("project_id", "example"))
        content = product.adapter.render_bug(finding, render_image)
        if not images:
            images.append({"status": "missing"})
        sha = hashlib.sha256(content.encode()).hexdigest()
        for revision in record["revisions"]:
            path = root / revision["file"]
            if (
                revision["sha256"] == sha
                and path.is_file()
                and hashlib.sha256(path.read_bytes()).hexdigest() == sha
            ):
                if revision == record["revisions"][-1]:
                    previous = (
                        record.get("reference"),
                        record.get("reference_fields"),
                        record.get("images"),
                    )
                    if record.get("images") and len(record["images"]) == len(images):
                        record["images"] = [
                            {**prior, "marked_regions": current["marked_regions"]}
                            if "marked_regions" in current
                            and current["sha256"] == prior.get("sha256")
                            else prior
                            for prior, current in zip(record["images"], images)
                        ]
                    current_fields = fields if fields is not None else previous[1]
                    publish_reference(record_file, record, current_fields)
                    if previous != (
                        record["reference"],
                        record["reference_fields"],
                        record.get("images"),
                    ):
                        atomic_json(record_file, record)
                reference = record.get("reference", {}).get("file")
                return {
                    "path": str(path.resolve()),
                    "reference_path": str((root / reference).resolve()) if reference else None,
                    "status": "existing",
                    "images": images,
                }
        base = filename(finding["title"])
        candidate = root / (base + ".md")
        suffix = 1
        while candidate.exists():
            suffix += 1
            candidate = root / f"{base}-v{suffix}.md"
        temporary = candidate.with_suffix(".md.tmp")
        temporary.write_text(content, encoding="utf-8")
        os.replace(temporary, candidate)
        record["revisions"].append(
            {
                "file": candidate.name,
                "sha256": sha,
                "at": datetime.now().astimezone().isoformat(),
            }
        )
        record.update(
            finding=finding,
            images=images,
            review="local_unapproved_draft",
            pending=finding.get("pending", []),
        )
        reference = publish_reference(record_file, record, fields)
        atomic_json(record_file, record)
        return {
            "path": str(candidate.resolve()),
            "reference_path": str(reference.resolve()),
            "status": "created",
            "images": images,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--finding", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    print(
        json.dumps(
            write_draft(json.loads(Path(args.finding).read_text()), args.output),
            ensure_ascii=False,
        )
    )
