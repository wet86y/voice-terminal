"""Window annotation tests（窗口图标注验证）：独立内存图，不访问用户桌面。"""
import base64
import hashlib
import io

import pytest
from PIL import Image

from voice_terminal.devices.window_annotation import WindowAnnotationStyle, annotate_window_image


def picture(width=431, height=257):
    stream = io.BytesIO()
    Image.new("RGB", (width, height), (80, 90, 100)).save(stream, format="JPEG")
    raw = stream.getvalue()
    return {"data_base64": base64.b64encode(raw).decode(), "width": width, "height": height,
            "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(), "shotHash": "unchanged-source-pixels"}


def decode(row):
    return Image.open(io.BytesIO(base64.b64decode(row["data_base64"]))).convert("RGB")


def test_rulers_are_outside_content_and_grid_uses_content_origin():
    original = picture()
    result = annotate_window_image(original)
    annotation = result["annotation"]
    source, marked = decode(original), decode(annotation)
    assert marked.size == (495, 297)
    assert annotation["content_rect"] == {"x": 64, "y": 40, "width": 431, "height": 257}
    assert annotation["grid_interval"] == 100
    assert result["data_base64"] == original["data_base64"]
    assert result["sha256"] == original["sha256"] and result["shotHash"] == original["shotHash"]
    # 非网格交点及边缘像素保持原样；网格恰好位于内容坐标 100，而不是画布坐标 100。
    for point in [(0, 0), (1, 1), (99, 70), (101, 70), (430, 256)]:
        assert marked.getpixel((64 + point[0], 40 + point[1])) == source.getpixel(point)
    assert marked.getpixel((164, 110)) != source.getpixel((100, 70))
    assert marked.getpixel((134, 140)) != source.getpixel((70, 100))
    assert marked.getpixel((100, 110)) == source.getpixel((36, 70))
    # 每个刻度数字都在上方或左方留白中产生墨迹。
    ink = lambda area: any(max(marked.getpixel((x, y))) < 150
                           for x in range(area[0], area[2]) for y in range(area[1], area[3]))
    assert ink((55, 5, 76, 28))
    assert ink((150, 5, 182, 28))
    assert ink((5, 132, 54, 149))


@pytest.mark.parametrize("dimensions", [(1, 1), (99, 73), (1600, 900), (600, 1600)])
def test_aspect_ratio_and_last_pixel_are_preserved(dimensions):
    original = picture(*dimensions)
    annotation = annotate_window_image(original)["annotation"]
    width, height = dimensions
    assert (annotation["width"], annotation["height"]) == (width + 64, height + 40)
    assert annotation["content_rect"]["width"] == width
    assert annotation["content_rect"]["height"] == height
    raw = base64.b64decode(annotation["data_base64"])
    assert hashlib.sha256(raw).hexdigest() == annotation["sha256"]
    assert len(raw) == annotation["bytes"] <= 1024 * 1024


def test_style_configuration_changes_grid_without_resizing_content():
    source = picture()
    annotation = annotate_window_image(source, WindowAnnotationStyle(grid_interval=80, left_margin=80, top_margin=48))["annotation"]
    marked = decode(annotation)
    original = decode(source)
    assert annotation["content_rect"] == {"x": 80, "y": 48, "width": 431, "height": 257}
    assert marked.getpixel((160, 65)) != original.getpixel((80, 17))
    assert marked.getpixel((180, 65)) == original.getpixel((100, 17))
    with pytest.raises(ValueError, match="配置无效"):
        annotate_window_image(source, WindowAnnotationStyle(grid_interval=0))
