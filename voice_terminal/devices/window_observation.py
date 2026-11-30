"""Window observation（窗口观察）：结构与目标窗口图像合并，结构失败时保留视觉观察。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
from typing import Any

from .router import DeviceTargetChanged, DeviceUnavailable
from .window_annotation import annotate_window_image


def _validate_image(value: Any, snapshot: dict) -> dict:
    """_validate_image（核验窗口图）：只接受有界的目标窗口 JPEG（图像格式）。"""
    from PIL import Image
    if (not isinstance(value, dict) or value.get("media_type") != "image/jpeg"
            or value.get("capture_method") not in {"print_window", "windows_graphics_capture"}
            or not isinstance(value.get("data_base64"), str)
            or len(value["data_base64"]) > 205000 or type(value.get("bytes")) is not int
            or not 0 < value["bytes"] <= 150 * 1024):
        raise ValueError("窗口图像格式、来源或长度无效。")
    raw = base64.b64decode(value["data_base64"], validate=True)
    if len(raw) != value["bytes"] or hashlib.sha256(raw).hexdigest() != value.get("sha256"):
        raise ValueError("窗口图像长度或摘要不匹配。")
    with Image.open(io.BytesIO(raw), formats=["JPEG"]) as image:
        if (image.size != (value.get("width"), value.get("height"))
                or not 0 < image.width <= 1600 or not 0 < image.height <= 1600):
            raise ValueError("窗口图像尺寸无效。")
        image.verify()
    outer = snapshot.get("rect")
    rect = value.get("capture_rect", outer if value["capture_method"] == "print_window" else None)
    if (not isinstance(outer, dict) or not isinstance(rect, dict)
            or set(rect) != {"x", "y", "width", "height"}
            or any(type(rect.get(key)) is not int for key in ("x", "y", "width", "height"))
            or rect["width"] <= 0 or rect["height"] <= 0
            or value.get("source_width") != rect["width"] or value.get("source_height") != rect["height"]
            or rect["x"] < outer["x"] or rect["y"] < outer["y"]
            or rect["x"] + rect["width"] > outer["x"] + outer["width"]
            or rect["y"] + rect["height"] > outer["y"] + outer["height"]):
        raise ValueError("窗口图像原始尺寸与目标窗口不匹配。")
    return {**value, "screen_rect": rect, "captured_at": value.get("captured_at"),
            "fields": {"data_base64": "内部图像编码，入库后不进入模型文本", "bytes": "图像字节数",
                       "sha256": "原始图像内容摘要", "width": "图片宽度", "height": "图片高度",
                       "source_width": "捕获区域原始宽度", "source_height": "捕获区域原始高度",
                       "screen_rect": "图片对应的屏幕区域，可能不包含窗口不可见边框",
                       "media_type": "图像媒体类型", "capture_method": "目标窗口图形捕获或窗口绘制回退",
                       "capture_rect": "图像覆盖的窗口区域", "capture_fallback_reason": "窗口绘制回退原因",
                       "jpeg_quality": "JPEG 编码质量", "captured_at": "图像捕获时间"}}


async def capture_window_packet(execute, connection, window):
    """一次性原图；执行器只读取窗口像素，交付前核对选定的身份。"""
    from time import time
    from uuid import uuid4
    if (not isinstance(window, dict) or set(window) != {"window_id", "process_id", "class_name"}
            or any(type(window[key]) is not int or window[key] <= 0 for key in ("window_id", "process_id"))
            or not isinstance(window["class_name"], str) or not window["class_name"]):
        raise ValueError("窗口截图身份无效")
    capture_id = uuid4().hex
    task = await execute(request_id=capture_id, device_id=connection.device_id, operation="window.capture",
        arguments={"window_id": window["window_id"], "include_image": True}, timeout_seconds=30.,
        expected_connection=connection)
    result = task.result if task.status == "succeeded" and isinstance(task.result, dict) else {}
    snapshot = result.get("snapshot") or {}
    if (snapshot.get("windowId"), snapshot.get("processId"), snapshot.get("className")) != (
            window["window_id"], window["process_id"], window["class_name"]):
        raise RuntimeError("未取得所选窗口的截图或窗口身份已变化")
    image = await asyncio.to_thread(_validate_image, result.get("image"), snapshot)
    return {"capture_id": capture_id, "captured_at": time(), "capture_scope": "window",
            "screen_rect": image["screen_rect"], "execution_device_id": connection.device_id,
            "attachments": [{"role": "window", "attachment_id": capture_id + "-window",
                "mime_type": image["media_type"], "data": base64.b64decode(image["data_base64"]),
                **{key: image[key] for key in ("width", "height", "bytes", "sha256")}}]}


async def resolve_window_title(execute, connection, title):
    from uuid import uuid4
    record = await execute(request_id=uuid4().hex, device_id=connection.device_id, operation="windows",
                           arguments={}, timeout_seconds=15., expected_connection=connection)
    if record.status != "succeeded" or not isinstance(record.result, list):
        raise RuntimeError("执行层未能取得窗口清单")
    matches = [row for row in record.result if isinstance(row, dict) and row.get("title") == title
               and row.get("visible") is not False and not row.get("minimized")]
    if len(matches) != 1:
        raise ValueError("没有唯一匹配的可见窗口，请通过后台执行层的窗口清单选择目标")
    row = matches[0]
    return {"window_id": row.get("windowId"), "process_id": row.get("processId"), "class_name": row.get("className")}


def _same_window(left: dict, right: dict) -> bool:
    return all(left.get(key) == right.get(key) for key in
               ("windowId", "processId", "executablePath", "title", "className", "rect"))


def _step_id(request_id: str, phase: str) -> str:
    return f"{request_id[:95]}:{phase}:{hashlib.sha256(request_id.encode('utf-8')).hexdigest()[:8]}"


async def observe_window(runtime: Any, connection: Any, payload: dict, *, include_image: bool,
                         visual_only: bool) -> tuple[Any, dict]:
    """observe_window（执行窗口观察）：所有阶段固定设备，拒绝混合不同窗口或连接。"""
    window_id = payload["window_id"]
    limits = {"maxElements": payload["max_elements"], "maxDepth": payload["max_depth"]}
    request_id = payload["request_id"]
    data = None
    structure_error = ""
    if not visual_only:
        try:
            record = await runtime.execute_device_task(request_id=request_id, device_id=connection.device_id,
                operation="tree", arguments={"target": {"windowId": window_id}, **limits,
                                             "includePixels": payload["include_pixels"]},
                timeout_seconds=20.0, expected_connection=connection)
            if record.status != "succeeded" or not isinstance(record.result, dict):
                raise RuntimeError("结构读取未取得成功回执。")
            data = record.result
        except DeviceTargetChanged:
            raise
        except Exception:
            structure_error = "界面自动化读取失败或超时，已改为目标窗口视觉观察。"
            current = runtime.device_registry.connection(connection.device_id)
            if current is None or not current.connected:
                raise DeviceUnavailable("目标设备已断开，未改投本机。")
            if current != connection:
                if (current.connection_generation != connection.connection_generation
                        or "connection_generation" in payload):
                    raise DeviceTargetChanged("动作复核期间设备代次变化。")
                connection = current
    image = None
    image_error = ""
    visual_snapshot = None
    if include_image or visual_only or "include_image" in payload:
        try:
            record = await runtime.execute_device_task(request_id=_step_id(request_id, "window-image"),
                device_id=connection.device_id, operation="window.capture",
                arguments={"window_id": window_id, "include_image": include_image},
                timeout_seconds=30.0, expected_connection=connection)
            if record.status != "succeeded" or not isinstance(record.result, dict):
                reason = record.result.get("error") if isinstance(record.result, dict) else None
                raise RuntimeError(reason[:160] if isinstance(reason, str) else "目标窗口截图未取得成功回执。")
            visual_snapshot = record.result.get("snapshot")
            if not isinstance(visual_snapshot, dict) or visual_snapshot.get("windowId") != window_id:
                raise ValueError("目标窗口截图身份无效。")
            if include_image:
                image = await asyncio.to_thread(_validate_image, record.result.get("image"), visual_snapshot)
                try:
                    image = await asyncio.to_thread(annotate_window_image, image)
                except Exception:
                    image = {**image, "annotation_error": "坐标标注生成失败，已保留同帧未标注窗口图片。"}
        except DeviceTargetChanged:
            raise
        except Exception as exc:
            image_error = f"目标窗口截图不可用：{str(exc)[:160]}；没有改用全局截图。"
            visual_snapshot = None
    if data is None and visual_snapshot is None:
        raise RuntimeError(image_error or "结构和目标窗口视觉观察均不可用。")
    if data is not None and visual_snapshot is not None:
        if not isinstance(data.get("snapshot"), dict) or not _same_window(data["snapshot"], visual_snapshot):
            raise DeviceTargetChanged("读取结构与窗口图片期间目标窗口身份或位置发生变化，请重新观察。")
        # 同一次工具请求中的连续采集，不声称结构与图像是原子快照。
        data = {**data, "snapshot": {**visual_snapshot, "treeHash": data["snapshot"]["treeHash"],
                                    "elementCount": data["snapshot"]["elementCount"]}}
    if data is None:
        data = {"snapshot": visual_snapshot, "elements": [], "pixels": [], "structure_status": "unavailable"}
    if data.get("structure_status") in {"empty", "unavailable"}:
        data = {**data, "snapshot": {**data["snapshot"], "treeHash": ""}}
    return connection, {**data, "structure_status": data.get("structure_status", "available"),
                        "structure_error": structure_error or data.get("structure_error", ""),
                        "window_image": image, "image_error": image_error}
