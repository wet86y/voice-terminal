"""Auxiliary contract tests（设备辅助契约测试）：允许的参数与跨层入口边界。"""
import pytest

from voice_terminal.devices.auxiliary import NOTIFICATION_APP_ID, validate_auxiliary_arguments


@pytest.mark.parametrize(("operation", "arguments"), [
    ("apps", {"offset": 0, "limit": 100}), ("displays", {}), ("cursorPosition", {}),
    ("readText", {"windowId": 10, "elementId": "1.2", "maxLength": 20000}),
    ("readTable", {"windowId": 10, "elementId": "1.2", "maxCells": 2000}),
    ("clipboard", {"action": "get"}), ("clipboard", {"action": "set", "text": ""}),
    ("audio", {"action": "set_volume", "percent": 0}), ("audio", {"action": "set_volume", "percent": 100}),
    ("audio", {"action": "adjust_volume", "endpoint_id": "speaker-B", "delta_percent": -10}),
    ("audio", {"action": "set_mute", "muted": False}), ("audio", {"action": "open_sound_settings"}),
    ("process", {"action": "list", "offset": 0, "limit": 100}), ("process", {"action": "kill", "pid": 42, "force": False}),
    ("notify", {"title": "完成", "message": "任务完成", "appId": NOTIFICATION_APP_ID}),
])
def test_auxiliary_accepts_fixed_operations_and_copies_arguments(operation, arguments):
    result = validate_auxiliary_arguments(operation, arguments)
    assert result == arguments
    assert result is not arguments


@pytest.mark.parametrize(("operation", "arguments"), [
    ("shot", {}), ("powershell", {"script": "Get-Process"}), ("launch", {"name": "app"}),
    ("apps", {"script": "Get-Process"}), (None, {}), ("apps", []),
    ("readText", {"windowId": True, "elementId": "1.2", "maxLength": 10}),
    ("readText", {"windowId": 10, "elementId": "1.2", "maxLength": 20001}),
    ("readTable", {"windowId": 10, "elementId": "1.2", "maxCells": 2001}),
    ("clipboard", {"action": "get", "text": "额外内容"}),
    ("clipboard", {"action": "set", "text": "a" * 20001}),
    ("clipboard", {"action": "set", "text": "正文\0尾部"}),
    ("process", {"action": "kill", "name": "*"}),
    ("audio", {"action": "set_volume", "percent": True}), ("audio", {"action": "set_volume", "percent": 101}),
    ("audio", {"action": "adjust_volume", "delta_percent": -101}), ("audio", {"action": "adjust_volume"}),
    ("audio", {"action": "open_sound_settings", "url": "other"}), ("audio", {"action": "set_mute", "muted": 1}),
    ("audio", {"action": "set_volume", "percent": 50, "endpoint_id": ""}),
    ("process", {"action": "kill", "pid": 42, "force": "true"}),
    ("process", {"action": "list", "pid": 42}),
    ("notify", {"title": "完成", "message": "正文", "appId": "other"}),
    ("apps", {"offset": -1, "limit": 100}), ("apps", {"offset": 0, "limit": 201}),
    ("process", {"action": "list", "offset": True, "limit": 100}),
])
def test_auxiliary_rejects_script_entry_unknown_fields_and_unbounded_requests(operation, arguments):
    with pytest.raises(ValueError):
        validate_auxiliary_arguments(operation, arguments)
