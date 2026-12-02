"""Auxiliary operations（设备辅助操作）：固定参数契约，不接受截图、脚本或应用启动。"""
from __future__ import annotations

import json
from typing import Any

# NOTIFICATION_APP_ID（系统通知来源）：与固定上游及模型工具使用同一系统应用标识。
NOTIFICATION_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"


def validate_auxiliary_arguments(operation: Any, arguments: Any) -> dict[str, Any]:
    """validate_auxiliary_arguments（校验辅助参数）：返回独立副本，拒绝未知字段及隐式类型转换。"""
    if not isinstance(arguments, dict) or not isinstance(operation, str):
        raise ValueError("设备辅助操作及参数无效。")
    row = dict(arguments)

    def fields(allowed: set[str], required: set[str]) -> None:
        if set(row) - allowed or not required.issubset(row):
            raise ValueError("设备辅助参数缺失或包含未知字段。")

    def integer(key: str, maximum: int, minimum: int = 1) -> None:
        if type(row.get(key)) is not int or not minimum <= row[key] <= maximum:
            raise ValueError(f"{key}（数值参数）超出允许范围。")

    def text(key: str, maximum: int, *, empty: bool = False) -> None:
        value = row.get(key)
        if not isinstance(value, str) or not empty and not value or len(value) > maximum or "\0" in value:
            raise ValueError(f"{key}（文本参数）无效或超过长度限制。")

    def page() -> None:
        integer("limit", 200)
        if type(row.get("offset")) is not int or not 0 <= row["offset"] <= 2**31 - 2:
            raise ValueError("offset（起始条目）超出允许范围。")

    if operation in {"displays", "cursorPosition"}:
        fields(set(), set())
    elif operation == "apps":
        fields({"offset", "limit"}, {"offset", "limit"})
        page()
    elif operation in {"readText", "readTable"}:
        limit = "maxLength" if operation == "readText" else "maxCells"
        fields({"windowId", "elementId", limit}, {"windowId", "elementId", limit})
        integer("windowId", 2**53 - 1)
        text("elementId", 1024)
        integer(limit, 20000 if operation == "readText" else 2000)
    elif operation == "clipboard":
        if row.get("action") == "get":
            fields({"action"}, {"action"})
        elif row.get("action") == "set":
            fields({"action", "text"}, {"action", "text"})
            text("text", 20000, empty=True)
        else:
            raise ValueError("剪贴板操作只允许读取或替换。")
    elif operation == "process":
        if row.get("action") == "list":
            fields({"action", "offset", "limit"}, {"action", "offset", "limit"})
            page()
        elif row.get("action") == "kill":
            fields({"action", "pid", "force"}, {"action", "pid", "force"})
            integer("pid", 2**31 - 1)
            if type(row["force"]) is not bool:
                raise ValueError("force（强制终止）必须为布尔值。")
        else:
            raise ValueError("进程操作只允许查询或按编号终止。")
    elif operation == "audio":
        action = row.get("action")
        if action == "open_sound_settings":
            fields({"action"}, {"action"})
        elif action in ("set_volume", "adjust_volume", "set_mute"):
            field = {"set_volume": "percent", "adjust_volume": "delta_percent", "set_mute": "muted"}[action]
            fields({"action", "endpoint_id", field}, {"action", field})
            if "endpoint_id" in row:
                text("endpoint_id", 1024)
            if action == "set_mute":
                if type(row["muted"]) is not bool:
                    raise ValueError("muted 必须是布尔值。")
            else:
                integer(field, 100, 0 if action == "set_volume" else -100)
        else:
            raise ValueError("未知的设备音频操作。")
    elif operation == "notify":
        fields({"title", "message", "appId"}, {"title", "message", "appId"})
        text("title", 120)
        text("message", 2000)
        if row["appId"] != NOTIFICATION_APP_ID:
            raise ValueError("appId（通知应用标识）必须使用固定系统来源。")
    else:
        raise ValueError("设备辅助操作不在固定白名单中。")
    if len(json.dumps(row, ensure_ascii=True, allow_nan=False).encode("utf-8")) > 250 * 1024:
        raise ValueError("设备辅助参数超过管道消息限制。")
    return row
