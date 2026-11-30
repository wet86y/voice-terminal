"""实屏专项：正式宿主分别采集完全遮挡的静态窗口和同位置的可见桌面。"""
import asyncio
import ctypes
import io
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from PIL import Image

from voice_terminal.screen_observation.transport import NativeObservationTransport


@pytest.mark.skipif(os.name != "nt" or os.environ.get("VOXLOCK_TEST_NATIVE_SCOPE") not in {"1", "installed", "product"},
                    reason="需显式选择本仓库的构建、快捷方式或独立安装版宿主，使用临时窗口执行实屏专项")
def test_native_companion_observes_static_covered_window_and_visible_desktop(tmp_path):
    from ctypes import wintypes as w
    user = ctypes.WinDLL("user32", use_last_error=True)
    gdi = ctypes.WinDLL("gdi32", use_last_error=True)
    user.CreateWindowExW.argtypes = [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, ctypes.c_int, ctypes.c_int,
                                    ctypes.c_int, ctypes.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID]
    user.CreateWindowExW.restype = w.HWND
    user.GetDC.restype = w.HDC
    gdi.GetPixel.argtypes = [w.HDC, ctypes.c_int, ctypes.c_int]
    user.SetThreadDpiAwarenessContext.restype = w.HANDLE
    class WindowClass(ctypes.Structure):
        _fields_ = [("style", w.UINT), ("proc", ctypes.c_void_p), ("class_extra", ctypes.c_int),
                    ("window_extra", ctypes.c_int), ("instance", w.HINSTANCE), ("icon", w.HANDLE),
                    ("cursor", w.HANDLE), ("background", w.HBRUSH), ("menu", w.LPCWSTR), ("name", w.LPCWSTR)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetModuleHandleW.restype = w.HMODULE
    instance = w.HINSTANCE(kernel.GetModuleHandleW(None))
    gdi.GetStockObject.restype = w.HGDIOBJ
    class Paint(ctypes.Structure):
        _fields_ = [("dc", w.HDC), ("erase", w.BOOL), ("rect", w.RECT), ("restore", w.BOOL),
                    ("update", w.BOOL), ("reserved", ctypes.c_byte * 32)]

    window_proc = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
    user.DefWindowProcW.argtypes = window_proc._argtypes_
    user.DefWindowProcW.restype = ctypes.c_ssize_t
    user.BeginPaint.argtypes = [w.HWND, ctypes.POINTER(Paint)]
    user.BeginPaint.restype = w.HDC
    user.EndPaint.argtypes = [w.HWND, ctypes.POINTER(Paint)]
    user.FillRect.argtypes = [w.HDC, ctypes.POINTER(w.RECT), w.HBRUSH]
    registered = []
    previous = user.SetThreadDpiAwarenessContext(w.HANDLE(-4))
    local = Path(__file__).resolve().parents[1] / ".local"
    host_dir = {"1": local / "build/desktop/product/release", "installed": local,
                "product": local / "app"}[os.environ["VOXLOCK_TEST_NATIVE_SCOPE"]]
    host = host_dir / "VoiceTerminalDesktop.exe"
    windows = []
    center = (user.GetSystemMetrics(0) // 2, user.GetSystemMetrics(1) // 2)

    def pump():
        msg = w.MSG()
        while user.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
            user.TranslateMessage(ctypes.byref(msg))
            user.DispatchMessageW(ctypes.byref(msg))

    def box(white):
        # 系统主题的深色控件可能实际呈现灰色；使用固定黑白画刷保持同一像素断言。
        name = "VoxLockTest-" + uuid4().hex
        brush = gdi.GetStockObject(0 if white else 4)

        @window_proc
        def paint(hwnd, message, wp, lp):
            if message == 0x000F:  # WM_PAINT（系统重绘请求），包括遮挡时宿主请求的局部失效。
                update = Paint()
                dc = user.BeginPaint(hwnd, ctypes.byref(update))
                user.FillRect(dc, ctypes.byref(update.rect), brush)
                user.EndPaint(hwnd, ctypes.byref(update))
                return 0
            return user.DefWindowProcW(hwnd, message, wp, lp)

        cls = WindowClass(proc=ctypes.cast(paint, ctypes.c_void_p), instance=instance, background=brush, name=name)
        assert user.RegisterClassW(ctypes.byref(cls)), ctypes.get_last_error()
        registered.append((name, paint))  # 系统持有回调地址直到窗口类注销。
        hwnd = user.CreateWindowExW(8, name, "观察验收", 0x10CF0000,
                                    center[0] - 180, center[1] - 120, 360, 240, None, None, instance, None)
        assert hwnd, ctypes.get_last_error()
        windows.append(w.HWND(hwnd))
        user.UpdateWindow(windows[-1])
        # 等待桌面真正呈现参照色；刚从省电恢复时首个桌面帧可能仍是黑色。
        deadline = time.monotonic() + 6
        while True:
            pump()
            dc = user.GetDC(None)
            try:
                color = gdi.GetPixel(dc, *center)
                assert color != -1
            finally:
                user.ReleaseDC(None, w.HDC(dc))
            channels = tuple((color >> shift) & 255 for shift in (0, 8, 16))
            # 只接受本轮固定画刷的参照色；此前桌面中的浅灰像素不能当作白窗已呈现。
            expected_channel = 255 if white else 0
            if max(abs(value - expected_channel) for value in channels) < 5:
                break
            assert time.monotonic() < deadline, ("隔离窗口未在交互桌面呈现预期参照色", white, channels)
            time.sleep(.025)
        return hwnd, channels

    async def check(window, expected, region=None):
        transport = NativeObservationTransport(host, tmp_path, window=window, region=region)
        try:
            await transport.open(uuid4().hex)
            deadline = time.monotonic() + 8
            while True:
                state = await transport.request("poll")
                assert not state.get("error"), state.get("error")
                if state.get("sequence", 0) > 0:
                    break
                assert time.monotonic() < deadline, "等待首帧超时"
                await asyncio.sleep(.05)
            if window is not None:
                # 持续静止时间超过合成帧等待上限，也要保持同一个有效采集段。
                await asyncio.sleep(2.5)
                state = await transport.request("poll")
                assert not state.get("error") and state.get("gaps") == 0, state.get("error")
            if region is not None:
                # 测试操作来自异步工作线程，必须与建窗线程使用相同的物理像素口径。
                dpi = user.SetThreadDpiAwarenessContext(w.HANDLE(-4))
                try:
                    assert user.SetWindowPos(windows[1], None, center[0]-320, center[1]-230, 640, 460, 0x14)
                    assert user.SetWindowPos(w.HWND(window["window_id"]), None, center[0]-220,
                                             center[1]-140, 480, 300, 0x14)
                    physical = w.RECT()
                    assert user.GetWindowRect(w.HWND(window["window_id"]), ctypes.byref(physical))
                    expected_x = physical.left + (physical.right - physical.left) // 4
                    expected_y = physical.top + (physical.bottom - physical.top) // 4
                finally:
                    user.SetThreadDpiAwarenessContext(w.HANDLE(dpi))
                # 移动且分别改变宽高，要求原周期恢复并且输出新映射后的选区。
                old = state["monitor_bounds"]
                cycle = state["cycle_id"]
                deadline = time.monotonic() + 6
                while True:
                    state = await transport.request("poll")
                    rect = state["monitor_bounds"]
                    if rect[2] - rect[0] > old[2] - old[0] + 40:
                        break
                    assert time.monotonic() < deadline, (old, rect, state.get("error"))
                    await asyncio.sleep(.05)
                assert abs(rect[0] - expected_x) <= 8 and abs(rect[1] - expected_y) <= 8, (rect, expected_x, expected_y)
                assert abs((rect[2] - rect[0]) - 240) <= 8 and abs((rect[3] - rect[1]) - 150) <= 8
                assert rect != old and state["gaps"] == 0
                assert state["cycle_id"] == cycle and not state.get("error"), state
            await transport.request("pause")
            request = uuid4().hex
            frames = await transport.freeze(request, 1)
            assert len(frames) == 1
            _, png = frames[0]
            with Image.open(io.BytesIO(png)) as image:
                x, y = image.width // 2, image.height // 2
                if window is None:
                    left, top, right, bottom = state["monitor_bounds"]
                    scale = min(image.width / (right-left), image.height / (bottom-top))
                    x = round(x + (center[0] - (left+right)/2) * scale)
                    y = round(y + (center[1] - (top+bottom)/2) * scale)
                actual = image.getpixel((x, y))
                assert max(abs(a-b) for a, b in zip(actual, expected)) < 5, (state["capture_engine"], actual, expected)
            await transport.request("acknowledge", request_id=request)
        finally:
            await transport.close()

    kernel.SetThreadExecutionState.argtypes = [w.DWORD]
    kernel.SetThreadExecutionState.restype = w.DWORD
    previous_power = kernel.SetThreadExecutionState(0x80000002)  # 仅测试期间请求保持显示器活动。
    try:
        target, white = box(True)
        _, dark = box(False)
        assert min(white) - max(dark) > 60, f"测试桌面无法区分两块参照色（{white}、{dark}），尚未启动待测宿主"
        # 一次性截图通过正式桌面宿主取帧。同帧全局与鼠标局部图只在本用例内解码。
        from unittest.mock import patch
        from voice_terminal.screen_capture import ScreenCaptureConfig, capture_native
        with patch.dict(os.environ, {"VOICE_PROCESS_HOST": str(host)}):
            packet = capture_native(ScreenCaptureConfig())
        assert [item["role"] for item in packet["attachments"]] == ["global", "local"]
        assert packet["monitor_id"] and packet["center_source"] == "cursor"
        assert isinstance(packet["notification_state"], int) and len(packet["clip_bounds"]) == 4
        left, top, right, bottom = packet["monitor_bounds"]
        point = w.POINT()
        assert user.GetPhysicalCursorPos(ctypes.byref(point))
        assert left <= packet["center_point"][0] < right and top <= packet["center_point"][1] < bottom
        if left <= center[0] < right and top <= center[1] < bottom:
            with Image.open(io.BytesIO(packet["attachments"][0]["data"])) as image:
                sample = image.getpixel(((center[0]-left)*image.width//(right-left), (center[1]-top)*image.height//(bottom-top)))
                assert max(abs(a-b) for a, b in zip(sample, dark)) < 8
        name = ctypes.create_unicode_buffer(256)
        assert user.GetClassNameW(w.HWND(target), name, len(name))
        identity = {"window_id": target, "process_id": os.getpid(), "class_name": name.value}
        with ThreadPoolExecutor(max_workers=1) as executor:
            region = dict(x=25, y=25, width=50, height=50, reference_width=100, reference_height=100)
            for window, expected, area in ((None, dark, None), (identity, white, None), (identity, white, region)):
                task = executor.submit(asyncio.run, check(window, expected, area))
                while not task.done():
                    pump()
                    time.sleep(.01)
                task.result()
    finally:
        if previous_power:
            kernel.SetThreadExecutionState(previous_power)
        for hwnd in reversed(windows):
            user.DestroyWindow(hwnd)
        for name, _ in registered:
            user.UnregisterClassW(name, instance)
        if previous:
            user.SetThreadDpiAwarenessContext(w.HANDLE(previous))
