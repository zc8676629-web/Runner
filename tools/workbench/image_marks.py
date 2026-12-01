"""把已核对的截图区域绘制为可随草稿提交的图片副本。"""

from io import BytesIO
from math import hypot

from PIL import Image, ImageDraw, ImageOps, UnidentifiedImageError

from .store import WorkspaceError

MAX_REGIONS = 12
SHAPES = ("rectangle", "ellipse", "arrow", "line")


def region_bounds(regions):
    """验证相对坐标并换算为左上和右下角。"""
    if not isinstance(regions, list) or not 1 <= len(regions) <= MAX_REGIONS:
        raise WorkspaceError("请框选 1 至 12 个位置")
    bounds = []
    for region in regions:
        if not isinstance(region, dict):
            raise WorkspaceError("截图标记位置无效")
        x, y, w, h = (region.get(key) for key in ("x", "y", "width", "height"))
        shape = region.get("shape", "rectangle")
        stroke = region.get("stroke")
        if shape not in SHAPES or (
            "stroke" in region and (type(stroke) is not int or stroke not in (2, 4, 8))
        ):
            raise WorkspaceError("截图标记样式无效")
        if not all(type(v) in (int, float) and -1 <= v <= 1 for v in (x, y, w, h)) or not (
            x >= 0 and y >= 0 and 0 <= x + w <= 1.000001 and 0 <= y + h <= 1.000001
        ):
            raise WorkspaceError("截图标记超出图片范围")
        directed = shape in ("arrow", "line")
        if (directed and not (w or h)) or (not directed and (w <= 0 or h <= 0)):
            raise WorkspaceError("截图标记大小无效")
        bounds.append((x, y, x + w, y + h))
    return bounds


def marked_picture(content, regions):
    """按照相对于原图的矩形位置画框，原始图片字节仍由调用方保留。"""
    bounds = region_bounds(regions)
    try:
        with Image.open(BytesIO(content)) as source:
            if getattr(source, "n_frames", 1) != 1:
                raise WorkspaceError("请使用静态截图进行标记")
            original_format = source.format
            image = ImageOps.exif_transpose(source).convert("RGBA")
    except (OSError, UnidentifiedImageError, Image.DecompressionBombError) as error:
        raise WorkspaceError("这张截图无法读取") from error
    width, height = image.size
    line = max(2, min(10, round(min(width, height) / 180)))
    draw = ImageDraw.Draw(image)
    for region, (x, y, right, bottom) in zip(regions, bounds):
        frame = (
            round(x * (width - 1)),
            round(y * (height - 1)),
            round(right * (width - 1)),
            round(bottom * (height - 1)),
        )
        shape = region.get("shape", "rectangle")
        stroke = region.get("stroke", line)
        if shape in ("rectangle", "ellipse"):
            outline = draw.rectangle if shape == "rectangle" else draw.ellipse
            outline(frame, outline="#fff5ee", width=stroke + 2)
            outline(frame, outline="#ec2824", width=stroke)
            continue

        x0, y0, x1, y1 = frame
        dx, dy = x1 - x0, y1 - y0
        length = hypot(dx, dy)
        for color, weight in (("#fff5ee", stroke + 2), ("#ec2824", stroke)):
            draw.line(frame, fill=color, width=weight)
            if shape == "arrow" and length:
                # 箭头沿拖动方向，短箭头的头部随长度收缩。
                k = min(stroke * 4 + 4, length * 0.55) / length
                for side in (-0.5, 0.5):
                    wing = (x1 - k * (dx + side * dy), y1 - k * (dy - side * dx))
                    draw.line(((x1, y1), wing), fill=color, width=weight)
    output = BytesIO()
    if original_format == "JPEG":
        image.convert("RGB").save(output, "JPEG", quality=92)
    else:
        image.save(output, "PNG", optimize=True)
    return output.getvalue()
