"""Collect one fixed-device reference sample over the normal desktop and attachment transports."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import math
import re
from uuid import uuid4

from .file_transfer import device_file_transfer_id

_CREDENTIALS = re.compile(r"(?i)(bearer\s+|(?:api[_-]?key|token|password)\s*[:=]\s*)[^\s;,]+")


def _label(s, n=240):
    return _CREDENTIALS.sub(r"\1[已隐去]", "".join(c for c in str(s or "") if c.isprintable()))[:n]


def _prepare(section, raw, facts, request_id):
    value = facts if section == "cursor" else raw if isinstance(raw, dict) else json.loads(raw)
    at = value["captured_at"]
    if type(at) not in (float, int) or not math.isfinite(at) or at <= 0:
        raise ValueError("设备采集时间无效")
    if section == "cursor":
        from PIL import Image
        with Image.open(io.BytesIO(raw), formats=["JPEG"]) as image:
            if image.size != (1280, 720):
                raise ValueError("设备光标图尺寸无效")
            image.verify()
        from ..providers.request_encoding import prepare_image
        attachment = {"attachment_id": request_id + "-cursor", "role": "cursor", "mime_type": "image/jpeg",
                      "width": 1280, "height": 720, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
                      "base64": prepare_image(raw, "image/jpeg")}
        packet = {**facts, "capture_id": request_id, "capture_scope": "cursor", "attachments": [attachment]}
        return {"captured_at": at, "facts": facts, "packet": packet, "bytes": raw}
    if section == "overview":
        windows = []
        groups = {}
        for w in value["windows"]:
            if type(w.get("windowId")) is not int or type(w.get("processId")) is not int:
                continue
            win = {**w, "title": _label(w.get("title")), "executablePath": _label(w.get("executablePath")) or None,
                   "className": w["className"]}
            windows.append(win)
            name = (win["executablePath"] or str(w["processId"])).replace("\\", "/").rsplit("/", 1)[-1]
            groups.setdefault(name, []).append(win)
        windows.sort(key=lambda w: not w.get("foreground"))
        return {"captured_at": at, "windows": windows, "displays": value["displays"],
                "apps": [{"name": name, "windows": wins} for name, wins in groups.items()]}
    if section == "audio_outputs":
        return {"captured_at": at, "items": [{**item, "name": _label(item["name"])} for item in value["items"]]}
    if section == "processes":
        result = {"captured_at": at, "items": [{**item, "name": _label(item.get("name")),
                "mainWindowTitle": _label(item.get("mainWindowTitle")), "executablePath": _label(item.get("executablePath"))}
                for item in value["items"]]}
        result["updates"] = {key: _prepare(key, sub, None, request_id)
                             for key, sub in value.get("updates", {}).items() if key in ("overview", "clipboard")}
        return result
    return {"captured_at": at, "items": value["items"]}


async def sample(runtime, connection, section, scope, *, passive=False, watch=False):
    device = connection.device_id
    if section == "cursor" and not runtime.history.screen_capture.config.enabled:
        raise ValueError("屏幕图像已关闭")
    request_id = uuid4().hex
    args = {"section": section, "scope": scope, "passive": passive, "watch": watch}
    if device == "local":
        response = await runtime.request_local_desktop_operation(
            "material-" + request_id, "material.cursor" if section == "cursor" else "material.metadata",
            args, 15000, connection.connection_generation, connection.executor_generation)
        if not response.get("ok"):
            raise RuntimeError(str(response.get("error", "设备采集失败"))[:240])
        result = response["result"]
        if section == "stop":
            return
        def decode():
            if section == "cursor":
                return _prepare(section, base64.b64decode(result["jpeg"], validate=True), result["facts"], request_id)
            return _prepare(section, result, None, request_id)
        return await asyncio.to_thread(decode)
    files = runtime.device_file_transfer_store
    ticket = dict(transfer_id=device_file_transfer_id(connection, request_id), device_id=device,
                  connection_generation=connection.connection_generation, executor_generation=connection.executor_generation)
    files.prepare_screen_upload(**ticket)
    try:
        receipt = await runtime.device_router.read_material(connection, request_id, {**args, "transfer_id": ticket["transfer_id"]})
        if receipt.get("transfer_id") != ticket["transfer_id"]:
            raise ValueError("资料回执不属于原设备传输")
    except BaseException:
        files.close(**ticket)
        raise
    # The consumer owns the ticket and closes it exactly once, even if the reader retires.
    consume = asyncio.create_task(files.consume_screen_material(**ticket, expected_bytes=receipt["bytes"],
                                                                expected_sha256=receipt["sha256"]))
    consume.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
    raw = await asyncio.shield(consume)
    if section != "stop":
        return await asyncio.to_thread(_prepare, section, raw, receipt.get("facts"), request_id)
