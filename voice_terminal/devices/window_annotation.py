"""Window annotation（窗口图标注）：在同一帧副本上绘制参考坐标，不改变屏幕像素摘要。"""
from __future__ import annotations

import base64
import hashlib
import io
from dataclasses import dataclass


@dataclass(frozen=True)
class WindowAnnotationStyle:
    """WindowAnnotationStyle（集中标注配置）：单位均为参考图片像素。"""

    grid_interval: int = 100  # grid_interval（网格间距）。
    left_margin: int = 64  # left_margin（左侧标尺留白）。
    top_margin: int = 40  # top_margin（上方标尺留白）。
    font_size: int = 14  # font_size（刻度字号）。
    grid_alpha: int = 44  # grid_alpha（网格透明度，0 至 255）。


DEFAULT_STYLE = WindowAnnotationStyle()  # DEFAULT_STYLE（统一默认样式）。
MAX_ANNOTATED_BYTES = 1024 * 1024  # MAX_ANNOTATED_BYTES（标注图字节上限，不占设备任务回执）。


def annotate_window_image(value: dict, style: WindowAnnotationStyle = DEFAULT_STYLE) -> dict:
    """annotate_window_image（生成标注副本）：原图已由窗口观察入口核验，禁止再次裁剪或缩放。"""
    from PIL import Image, ImageDraw, ImageFont
    if (type(style.grid_interval) is not int or not 20 <= style.grid_interval <= 1000
            or type(style.left_margin) is not int or not 48 <= style.left_margin <= 128
            or type(style.top_margin) is not int or not 32 <= style.top_margin <= 128
            or type(style.font_size) is not int or not 10 <= style.font_size <= 20
            or type(style.grid_alpha) is not int or not 0 <= style.grid_alpha <= 80):
        raise ValueError("窗口标注配置无效。")
    with Image.open(io.BytesIO(base64.b64decode(value["data_base64"], validate=True))) as source:
        content = source.convert("RGB")
    width, height = content.size
    if not 0 < width <= 1600 or not 0 < height <= 1600:
        raise ValueError("窗口标注源图尺寸无效。")
    overlay = Image.new("RGBA", content.size)
    grid = ImageDraw.Draw(overlay)
    colour = (70, 120, 190, style.grid_alpha)
    for x in range(style.grid_interval, width, style.grid_interval):
        grid.line((x, 0, x, height - 1), fill=colour, width=1)
    for y in range(style.grid_interval, height, style.grid_interval):
        grid.line((0, y, width - 1, y), fill=colour, width=1)
    marked = Image.alpha_composite(content.convert("RGBA"), overlay).convert("RGB")
    left, top = style.left_margin, style.top_margin
    canvas = Image.new("RGB", (left + width, top + height), (246, 248, 251))
    canvas.paste(marked, (left, top))
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default(size=style.font_size)
    if draw.textlength(str((height - 1) // style.grid_interval * style.grid_interval), font=font) + 14 > left:
        raise ValueError("左侧标尺留白不足以完整绘制当前字号。")
    ink = (36, 49, 66)
    for x in range(0, width, style.grid_interval):
        # 数字全部在外侧；靠右数字向内移动，避免被画布边界截断。
        text_width = draw.textlength(str(x), font=font)
        label_x = min(left + x, canvas.width - text_width / 2 - 2)
        draw.text((label_x, top / 2 - 3), str(x), fill=ink, font=font, anchor="mm")
        draw.line((left + x, top - 6, left + x, top - 1), fill=ink)
    for y in range(0, height, style.grid_interval):
        label_y = min(top + y, canvas.height - style.font_size / 2 - 2)
        draw.text((left - 12, label_y), str(y), fill=ink, font=font, anchor="rm")
        draw.line((left - 6, top + y, left - 1, top + y), fill=ink)
    stream = io.BytesIO()
    canvas.save(stream, format="PNG")
    raw, media_type = stream.getvalue(), "image/png"
    if len(raw) > MAX_ANNOTATED_BYTES:
        for quality in (92, 85, 75, 65):
            stream = io.BytesIO()
            canvas.save(stream, format="JPEG", quality=quality, subsampling=0)
            raw, media_type = stream.getvalue(), "image/jpeg"
            if len(raw) <= MAX_ANNOTATED_BYTES:
                break
    if len(raw) > MAX_ANNOTATED_BYTES:
        raise ValueError("标注图片超过预算，未缩小或改变参考坐标。")
    return {**value, "annotation": {
        "data_base64": base64.b64encode(raw).decode("ascii"), "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(), "media_type": media_type,
        "width": canvas.width, "height": canvas.height,
        "content_rect": {"x": left, "y": top, "width": width, "height": height},
        "grid_interval": style.grid_interval,
        "fields": {"data_base64": "内部标注图编码，不进入模型文本", "bytes": "标注图字节数",
                   "sha256": "标注图内容摘要，与原窗口像素复核摘要独立", "media_type": "图片媒体类型",
                   "width": "含留白参考画布宽度", "height": "含留白参考画布高度",
                   "content_rect": "原截图在参考画布中的位置和尺寸", "grid_interval": "参考内容坐标中的网格间距"},
    }}
