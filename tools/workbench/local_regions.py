"""在原截图上离线读取文字；只在能够唯一定位时返回归一化矩形。"""

import json
import re
import shutil
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unicodedata import normalize

from PIL import Image

from .image_marks import MAX_REGIONS

OBSERVED_TEXT = re.compile(
    r'(?:实际显示(?:为)?|页面提示|报错(?:信息)?(?:为)?|'
    r'\b(?:shows?|displays?|reads?|error(?: message)?))'
    r'\s*[:：]?\s*[“「"]([^”」"\n]+)[”」"]',
    re.IGNORECASE,
)
# macOS Vision 会把无语言纠正的多词行打成 0.5。仅在与已知整行证据一致时接受该档。
EXACT_MATCH_CONFIDENCE = 0.5


def read_lines(content):
    """macOS 自带 Vision 读取图片，其他环境交给配置的视觉后备路径。"""
    if sys.platform != "darwin" or not (swift := shutil.which("swift")):
        return []
    with TemporaryDirectory(prefix="runner-local-ocr-") as directory:
        path = Path(directory) / "screenshot"
        path.write_bytes(content)
        result = subprocess.run(
            [swift, str(Path(__file__).with_name("ocr_lines.swift")), str(path)],
            capture_output=True,
            check=True,
            timeout=12,
        )
    return json.loads(result.stdout)


def rect(left, top, right, bottom):
    return {"x": left, "y": top, "width": right - left, "height": bottom - top}


def empty_table_fields(content, lines, rule):
    """按列头、行标识和字段标签配对，用空白像素复核缺值；不跨截图推断。"""
    header = [line for line in lines if line["text"] == rule["column"]]
    if len(header) != 1 or header[0]["confidence"] < EXACT_MATCH_CONFIDENCE:
        return []
    head = header[0]
    x0, y0 = head["x"], head["y"]
    following = [
        line["x"]
        for line in lines
        if line["x"] > x0 + head["width"] and abs(line["y"] - y0) < head["height"] / 2
    ]
    if not following:
        return []
    x1 = min(following)
    rows = sorted(
        (
            line
            for line in lines
            if line["x"] < x0 and line["y"] > y0 and line["text"].startswith(rule["row_key"])
        ),
        key=lambda line: line["y"],
    )
    if not rows:
        return []
    with Image.open(BytesIO(content)) as picture:
        gray = picture.convert("L")
    w, h = gray.size
    hits = []
    for index, row in enumerate(rows):
        center = row["y"] + row["height"] / 2
        row_height = (
            rows[index + 1]["y"] - row["y"]
            if index + 1 < len(rows)
            else row["y"] - rows[index - 1]["y"]
            if index
            else row["height"] * 6
        )
        labels = [
            line
            for line in lines
            if abs(line["x"] - x0) < head["height"] * h / w
            and abs(line["y"] + line["height"] / 2 - center) < row_height / 2
        ]
        missing = []
        incomplete = False
        for field in rule["fields"]:
            field_label = re.escape(field) + r"\s*[:：]"
            matches = [
                line
                for line in labels
                if re.match(field_label, line["text"].strip())
            ]
            if len(matches) != 1 or matches[0]["confidence"] < EXACT_MATCH_CONFIDENCE:
                incomplete = True
                break
            line = matches[0]
            if not re.fullmatch(field_label, line["text"].strip()):
                continue
            right = x1 - head["height"] * h / w / 2
            left = line["x"] + line["width"]
            if (right - left) * w < 8:
                incomplete = True
                break
            crop = gray.crop(
                (
                    round(left * w),
                    round(line["y"] * h),
                    round(right * w),
                    round((line["y"] + line["height"]) * h),
                )
            )
            # 普通浅色表格才判空；值未被 OCR 识别但仍留下笔画时也不圈。
            low, high = crop.getextrema()
            if low < 220 or high - low > 12:
                incomplete = True
                break
            missing.append((field, rect(left, line["y"], right, line["y"] + line["height"])))
        if incomplete:
            return []
        if not missing:
            continue
        names = [
            line
            for line in lines
            if abs(line["x"] - row["x"]) * w < 6
            and center - row_height / 2 <= line["y"] < row["y"] - line["height"] / 2
        ]
        if not names:
            return []
        name = min(names, key=lambda line: line["y"])
        if name["confidence"] < EXACT_MATCH_CONFIDENCE:
            return []
        if rule.get("identity_first_token") and name.get("firstTokenWidth"):
            name = {**name, "text": name["text"].split()[0], "width": name["firstTokenWidth"]}
        # 给昵称笔画留边；字段只圈冒号后的空值区，保留原标签。
        pad_x, pad_y = 6 / w, 5 / h
        name = {
            **name,
            **rect(
                max(0, name["x"] - pad_x),
                max(0, name["y"] - pad_y),
                min(1, name["x"] + name["width"] + pad_x),
                min(1, name["y"] + name["height"] + pad_y),
            ),
        }
        hits.append((name, missing))
    return hits


def observed_phrase(facts):
    """只取明确指出的现场文字，不把期望出现的文字当成证据。"""
    explicit = facts.get("mark_text")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    actual = facts.get("actual", "")
    matches = list(OBSERVED_TEXT.finditer(actual))
    if len(matches) == 1:
        match = matches[0]
        prefix = actual[:match.start()]
        suffix = actual[match.end():]
        negated = re.search(r"(?:未|没有|没|不|\bnot|\bnever)\s*$", prefix, re.I)
        if not negated and not suffix.strip(" \n\t。.!！；;"):
            return match[1].strip()
    return None


def comparable_text(text):
    """匹配 OCR 的全半角、空白和大小写差异。"""
    return " ".join(normalize("NFKC", text).split()).casefold()


def local_regions(content, facts):
    """优先处理结构化空字段检查，以及实际显示的唯一完整文字。"""
    table = facts.get("mark_empty_fields")
    phrase = observed_phrase(facts)
    if not table and not phrase:
        return []
    try:
        lines = read_lines(content)
        if table:
            hits = empty_table_fields(content, lines, table)
            regions = []
            for name, fields in hits:
                regions.append({k: name[k] for k in ("x", "y", "width", "height")})
                regions.extend(box for _, box in fields)
            return regions if len(regions) <= MAX_REGIONS else []
        target = comparable_text(phrase)
        matches = [line for line in lines if comparable_text(line["text"]) == target]
        minimum = EXACT_MATCH_CONFIDENCE if len(target) >= 4 else 0.8
        if len(matches) == 1 and matches[0]["confidence"] >= minimum:
            return [{k: matches[0][k] for k in ("x", "y", "width", "height")}]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        pass
    return []
