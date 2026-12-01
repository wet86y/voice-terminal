"""屏幕输入回归：验证坐标、同帧裁剪、恢复归档和请求附件生命周期。"""
import asyncio
import base64
import io
import json
from types import SimpleNamespace

import pytest
from PIL import Image

from voice_terminal.screen_capture import ScreenCaptureConfig, ScreenCaptureService, choose_center, encode_pair, capture_message
from voice_terminal.session.ledger import SessionLedger
from voice_terminal.session.context_frames import ContextFrame, ContextLane
from voice_terminal.session.context import consolidate_request_tail
from voice_terminal.providers.deepseek import DeepSeekClient
from voice_terminal.agent.context_audit import build_context_snapshot
from voice_terminal.agent.screen_input import ScreenInputMixin
from voice_terminal.handoff import PairedArchiveStore


def state(**values):
    return {"monitor_bounds": (-1600, 0, 0, 900), "client_bounds": (-1500, 100, -100, 800),
            "cursor": (-1400, 200), "cursor_visible": True, "executable": "GAME.EXE", "notification_state": 0, **values}


def packet():
    return encode_pair(Image.new("RGB", (1600, 900), (120, 40, 210)), state(), ScreenCaptureConfig())


@pytest.mark.parametrize("values,source,center", [
    ({}, "cursor", (-1400, 200)),
    ({"cursor": (200, 200)}, "window_center", (-800, 450)),
    ({"cursor_visible": False}, "cursor", (-1400, 200)),
    ({"client_bounds": (-1600, 0, 0, 900), "cursor": None}, "screen_center", (-800, 450)),
    ({"client_bounds": (-1600, 0, 0, 900)}, "cursor", (-1400, 200)),
    ({"cursor": None}, "window_center", (-800, 450)),
])
def test_system_selected_screen_center_rules(values, source, center):
    selected, facts = choose_center(state(**values), ScreenCaptureConfig())
    assert selected == center and facts["center_source"] == source


def test_cursor_priority_with_legacy_override_and_unconfirmed_exclusive():
    cfg = ScreenCaptureConfig(app_overrides=({"executable": "game.exe", "mode": "center"},))
    center, facts = choose_center(state(), cfg)
    assert center == (-1400, 200) and facts["exclusive"] is None
    assert choose_center(state(client_bounds=(-1600, 0, 0, 900), notification_state=3), cfg)[1]["exclusive"] is True


@pytest.mark.parametrize("values", [{"enabled": 1}, {"crop_width": 255}, {"crop_height": 2049}, {"global_max_edge": 900},
    {"app_overrides": [{"executable": "a.exe", "mode": "invalid"}]},
    {"app_overrides": [{"executable": "a.exe", "mode": "auto"}, {"executable": "A.EXE", "mode": "center"}]}])
def test_settings_reject_invalid_combinations(values):
    with pytest.raises(ValueError):
        ScreenCaptureConfig(**values)


def test_same_frame_crop_at_edge_without_padding_or_upscale():
    result = packet()
    full, local = [Image.open(io.BytesIO(base64.b64decode(a["base64"]))) for a in result["attachments"]]
    assert full.size == (1600, 900) and local.size == (960, 640)
    assert local.getpixel((0, 0)) == (120, 40, 210)
    assert local.getpixel((480, 320)) == (120, 40, 210)
    assert result["crop_rect"] == (-1600, 0, -640, 640)
    assert result["valid_region"] == (-1600, 0, -640, 640)


@pytest.mark.parametrize("stable_retry", [True, False])
def test_layout_change_reenumerates_outputs_and_never_returns_stale_frame(monkeypatch, stable_retry):
    import sys
    import numpy as np
    import voice_terminal.screen_capture as capture
    class DpiCall:
        def __call__(self, value): return 0
    monkeypatch.setattr(capture.ctypes, "WinDLL", lambda _: SimpleNamespace(SetThreadDpiAwarenessContext=DpiCall()), raising=False)
    baseline = {**state(), "hwnd": 10, "monitor_handle": 20, "device": "display",
                "monitor_layout": ((20, -1600, 0, 0, 900),)}
    changed = {**baseline, "monitor_layout": ((20, -1600, 0, 0, 900), (30, 0, 0, 1920, 1080))}
    final = changed if stable_retry else baseline
    states = iter((baseline, changed, changed, final))
    monkeypatch.setattr(capture, "windows_state", lambda: next(states))
    class Factory:
        def __init__(self):
            self.refreshes = getattr(self, "refreshes", 0) + 1
            self.outputs = [[SimpleNamespace(desc=SimpleNamespace(Monitor=20))]]
    factory = Factory(); factory.refreshes = 0
    releases = []
    def create(**kwargs):
        assert kwargs["processor_backend"] == "numpy" and kwargs["output_color"] == "BGRA"
        return SimpleNamespace(grab=lambda **_: np.zeros((900, 1600, 4), dtype=np.uint8), release=lambda: releases.append(True))
    monkeypatch.setitem(sys.modules, "dxcam", SimpleNamespace(__factory=factory, create=create))
    if stable_retry:
        assert len(capture.capture_windows(ScreenCaptureConfig())["attachments"]) == 2
    else:
        with pytest.raises(RuntimeError, match="发生变化"):
            capture.capture_windows(ScreenCaptureConfig())
    assert factory.refreshes == 2 and len(releases) == 2


def test_real_provider_payload_and_audit_never_stringify_image_blocks():
    p = packet()
    frames = [ContextFrame.make(ContextLane.STATIC_INSTRUCTIONS, "system", "固定指令"), capture_message(p)]
    frames = consolidate_request_tail(frames)
    wire = DeepSeekClient._responses_payload(frames, model="deepseek-flash", schema={}, schema_name="test", reasoning_effort="off", max_output_tokens=100)
    images = [m for m in wire["input"] if isinstance(m["content"], list) and len(m["content"]) == 3]
    assert len(images) == 1 and images[0]["role"] == "user"
    assert images[0]["content"][1]["type"] == "input_image"
    client = DeepSeekClient(base_url="https://api.deepseek.com", model="deepseek-flash", api_key="fixture", transport="responses")
    audit = build_context_snapshot(client, frames, {}, conversation_id="c", request_id="r", turn_id="t", events=[], mode="normal",
                                  reasoning_effort="off", context_compaction={}, context_token_estimate=2048)
    assert p["attachments"][0]["base64"] not in json.dumps(audit)
    assert "图片编码" in json.dumps(audit, ensure_ascii=False)
    assert DeepSeekClient._chat_content(capture_message(p)["content"])[1]["type"] == "image_url"


def test_restart_preserves_single_encoded_record_and_descriptive_snapshot(tmp_path):
    ledger = SessionLedger(); ledger.attach_storage(tmp_path, resume=True)
    p = ledger.store_screen_capture(packet(), "conversation", "turn")
    assert not ledger.image_cache_dir.exists(), "捕获就绪不应提前解码并写入界面临时缓存"
    assert ledger.commit_screen_capture(p)
    assert not ledger.commit_screen_capture(p)
    aid = p["attachments"][0]["attachment_id"]
    ledger.update_screen_status(p, "已发送")
    assert len(ledger.conversation.entries) == 1
    from datetime import datetime
    assert datetime.fromisoformat(ledger.conversation.entries[0]["at"]).timestamp() == pytest.approx(p["captured_at"], abs=1e-6, rel=0)
    assert "base64" not in json.dumps(ledger.conversation.snapshot())
    assert ledger.journal.flush() and ledger.close_storage()
    restored = SessionLedger(); restored.attach_storage(tmp_path, resume=True)
    try:
        assert len(restored.image_records) == 1
        assert restored.conversation.snapshot()["entries"][0]["attachments"][0]["conversation_id"] == "conversation"
        assert restored.screen_attachment("conversation", aid)["base64"] == p["attachments"][0]["base64"]
        assert restored.screen_attachment("other", aid) is None
        images = restored.context_messages("")
        assert len(images) == 1 and images[0]["context_lane"] == "history"
        assert len([part for part in images[0]["content"] if part["type"] == "image"]) == 2
        assert restored.shadow_context_snapshot().frames[0].kind == "observation"
        assert (tmp_path / "screen-images" / aid).is_file()
    finally:
        restored.close_storage()


@pytest.mark.parametrize("projection", ["model_context_messages", "context_messages"])
def test_model_attachment_loading_never_materializes_ui_image_cache(tmp_path, projection):
    ledger = SessionLedger()
    ledger.attach_storage(tmp_path, resume=True)
    stored = ledger.store_screen_capture(packet(), "conversation", "turn")
    assert ledger.commit_screen_capture(stored)
    directory = ledger.image_cache_dir

    class NoModelDiskAccess:
        def mkdir(self, *args, **kwargs):
            raise AssertionError("模型读取不能顺带解码并写出界面缓存")

    try:
        ledger.image_cache_dir = NoModelDiskAccess()
        project = getattr(ledger, projection)
        before = project() if projection == "model_context_messages" else project("")
        images = [part for frame in before if isinstance(frame["content"], list)
                  for part in frame["content"] if part["type"] == "image"]
        assert [part["data"] for part in images] == [row["base64"] for row in stored["attachments"]]
        ledger.image_cache_dir = directory
        assert not directory.exists()
        attachment_id = stored["attachments"][0]["attachment_id"]
        assert ledger.screen_attachment("conversation", attachment_id)["base64"] == images[0]["data"]
        assert (directory / attachment_id).read_bytes() == base64.b64decode(images[0]["data"])
        assert (project() if projection == "model_context_messages" else project("")) == before
    finally:
        ledger.image_cache_dir = directory
        ledger.close_storage()


def test_archive_contains_encoding_once_but_readable_and_organizer_material_do_not(tmp_path):
    p = packet()
    store = PairedArchiveStore(tmp_path, streaming=False)
    archive = store.save(voice_session_id="c", dsh_session_id="", cwd=".", voice_records=[{"kind": "screen_capture", **p}], dsh_records=[], captures=[])
    encoded = p["attachments"][0]["base64"]
    assert (archive.directory / "source.json").read_text(encoding="utf-8").count(encoded) == 1
    assert encoded not in (archive.directory / "voice.md").read_text(encoding="utf-8")
    assert encoded not in json.dumps(store.organizer_records(archive))


def test_request_claim_preserves_original_images_when_new_capture_arrives():
    ledger = SessionLedger()
    class Runtime(ScreenInputMixin):
        pass
    r = Runtime(); r.ledger = ledger; r.input_scope_closed = False; r.pending = {"SCREEN_CAPTURE_READY"}
    r._screen_requests = {}; r._screen_context_packet = None
    first = ledger.store_screen_capture(packet(), "c", "t")
    r._screen_pending = first
    r._prepare_screen_context("t", {"SCREEN_CAPTURE_READY"}, False); r._claim_screen_context("t")
    second = ledger.store_screen_capture(packet(), "c", "t")
    r._screen_pending = second
    r._prepare_screen_context("t", {"LLM_RETRY"}, False)
    assert r._screen_context_packet is first and r._screen_pending is second
    r._screen_accepted()
    assert ledger.conversation.entries[0]["status"] == "已发送"
    r._settle_screen_context("t", "completed")
    assert not r._screen_requests and r._screen_pending is second
    r.invalidate_screen_capture()
    assert r._screen_pending is None and ledger.conversation.entries[-1]["status"] == "未发送"


def test_native_worker_is_serial_and_config_is_frozen():
    import threading
    release = threading.Event(); entered = threading.Event()
    observed = []
    def fake(config):
        entered.set(); release.wait(2); observed.append(config.crop_width); return {}
    service = ScreenCaptureService(capture=fake)
    async def scenario():
        task = asyncio.create_task(service.grab())
        await asyncio.to_thread(entered.wait, 1)
        service.configure(ScreenCaptureConfig(crop_width=1200))
        with pytest.raises(RuntimeError, match="尚未结束"):
            await service.grab()
        release.set(); await task
    try:
        asyncio.run(scenario())
        assert observed == [960]
    finally:
        release.set(); service.close()


def test_disable_during_inflight_request_removes_images_from_subsequent_retry():
    class Runtime(ScreenInputMixin):
        pass
    r = Runtime(); r.ledger = SessionLedger(); r.pending = set(); r.input_scope_closed = False
    r._screen_pending = r.ledger.store_screen_capture(packet(), "c", "t")
    r._screen_requests = {}; r._screen_context_packet = None
    r._prepare_screen_context("t", {"SCREEN_CAPTURE_READY"}, False); r._claim_screen_context("t")
    frozen = r._screen_context_packet
    r.active_request = object()
    r.ledger.screen_capture.configure(ScreenCaptureConfig(enabled=False)); r.invalidate_screen_capture()
    assert r._screen_context_packet is frozen and not r._screen_requests
    r._prepare_screen_context("t", {"LLM_RETRY"}, False)
    assert r._screen_context_packet is None
    assert len(r.ledger.context_messages("")) == 1  # 已冻结观察仍留在稳定历史。
    r.ledger.screen_capture.close()


def test_multimodal_history_interleaves_text_and_images_and_serializes_both_protocols():
    ledger = SessionLedger()
    ledger.commit_input("first", "查看图片")
    first = ledger.store_screen_capture(packet(), "c", "first")
    ledger.commit_screen_capture(first)
    ledger.commit_input("second", "继续依据刚才的图片解释")
    second = ledger.store_screen_capture(packet(), "c", "second")
    ledger.commit_screen_capture(second)
    messages = ledger.context_messages("")
    assert [m["context_kind"] if "context_kind" in m else "text" for m in messages] == ["text", "observation", "text", "observation"]
    wire = DeepSeekClient._responses_payload(messages, model="deepseek-flash", schema={}, schema_name="test", reasoning_effort="off", max_output_tokens=100)
    assert sum(p["type"] == "input_image" for m in wire["input"] for p in m["content"]) == 4
    assert DeepSeekClient._chat_content(messages[1]["content"])[1]["type"] == "image_url"
    from voice_terminal.screen_capture import image_summary
    assert first["attachments"][0]["base64"] not in json.dumps(image_summary(messages))
    ledger.screen_capture.close()


def test_provider_acceptance_survives_response_failure_without_mutating_image_history():
    ledger = SessionLedger()
    class Runtime(ScreenInputMixin): pass
    r = Runtime(); r.ledger = ledger; r.input_scope_closed = False; r.pending = set()
    r._screen_requests = {}; r._screen_context_packet = None
    r._screen_pending = ledger.store_screen_capture(packet(), "c", "t")
    r._prepare_screen_context("t", set(), False); r._claim_screen_context("t")
    before = ledger.context_messages("")
    r._screen_accepted(); r._settle_screen_context("t", "failed")
    assert ledger.conversation.entries[0]["status"] == "已发送"  # 响应失败不能倒改图片受理事实。
    assert ledger.context_messages("") == before
    assert len(ledger.shadow_context_snapshot().frames) == 1
    ledger.screen_capture.close()


def test_captured_images_dispatch_on_next_heartbeat_and_remain_in_stable_history():
    from tests.test_scheduler_staircase import _BlockingProvider, _speaking_runtime, _finish_blocking_request
    class Provider(_BlockingProvider):
        def __init__(self):
            super().__init__(); self.messages = []
        def stream_events(self, messages, **kwargs):
            self.messages.append(messages)
            return super().stream_events(messages, **kwargs)
    async def scenario():
        provider = Provider(); r = _speaking_runtime(provider)
        service = ScreenCaptureService(capture=lambda config: packet())
        r.ledger.screen_capture = service
        r.scheduler.start_heartbeat(0)
        r.ledger.commit_input("turn-a", "看看当前画面")
        await r._capture_screen_action(r.identity(), "turn-a")
        assert "SCREEN_CAPTURE_READY" in r.pending and provider.calls == 0
        await r._on_heartbeat(.4)
        for _ in range(30):
            if provider.calls: break
            await asyncio.sleep(0)
        assert provider.calls == 1
        first = [f for f in provider.messages[0] if f.get("context_lane") == "history" and isinstance(f.get("content"), list)]
        assert len(first) == 1 and first[0]["context_lane"] == "history"
        assert first[0].get("context_kind") != "observation"
        assert r.max_request_concurrency == 1
        await _finish_blocking_request(r, provider)
        assert r._screen_pending is None and not r._screen_requests
        later = [f for f in r.messages({"USER_SEGMENT_UPDATED"}) if f.get("context_lane") == "history" and isinstance(f.get("content"), list)]
        assert later == first
        assert len([e for e in r.ledger.entries if e.kind == "observation"]) == 1
        await r.end("test"); service.close()
    asyncio.run(scenario())


def test_live_screenshot_dispatch_and_file_replacement_do_not_wait_for_archive(tmp_path, monkeypatch):
    import threading
    import httpx
    from tests.test_scheduler_staircase import _BlockingProvider, _speaking_runtime, _finish_blocking_request
    from voice_terminal.providers.request_encoding import PreparedImage

    async def scenario():
        file_gate = asyncio.Event()
        files_started = asyncio.Event()
        requests = []
        archive_entered, archive_release = threading.Event(), threading.Event()
        images = DeepSeekClient(base_url="https://api.deepseek.com", model="deepseek-flash",
                                api_key="fixture", transport="responses")

        async def reply(request):
            requests.append(request)
            files_started.set()
            await file_gate.wait()
            return httpx.Response(200, json={"id": f"file-api-{len(requests)}"})

        images._client = httpx.AsyncClient(transport=httpx.MockTransport(reply))

        class Provider(_BlockingProvider):
            def __init__(self):
                super().__init__()
                self.messages = []
                self.started = asyncio.Event()
            upload_images = staticmethod(images.upload_images)
            prepare_messages = staticmethod(images.prepare_messages)

            def stream_events(self, messages, **kwargs):
                self.messages.append(messages)
                self.started.set()
                return super().stream_events(messages, **kwargs)

        provider = Provider()
        runtime = _speaking_runtime(provider)
        ledger = runtime.ledger
        ledger.attach_storage(tmp_path, cache_bytes=0, resume=True)
        ledger.commit_input("turn-a", "看看当前画面")
        await ledger.prepare_model_context()
        assert await asyncio.to_thread(ledger.journal.flush)
        encode = ledger.journal._encode_image
        read = ledger.journal.read

        def delayed(value):
            if isinstance(value, dict) and "attachments" in value:
                archive_entered.set()
                assert archive_release.wait(5)
            return encode(value)

        def no_cold_image_read(key, decode):
            if key[0].startswith("screen_images-"):
                raise AssertionError(f"当前图片派发不能回读图片日志：{key}")
            return read(key, decode)

        monkeypatch.setattr(ledger.journal, "_encode_image", delayed)
        monkeypatch.setattr(ledger.journal, "read", no_cold_image_read)
        source = packet()
        ledger.screen_capture = ScreenCaptureService(capture=lambda _: source)
        runtime.scheduler.start_heartbeat(0)
        try:
            await runtime._capture_screen_action(runtime.identity(), "turn-a")
            assert "SCREEN_CAPTURE_READY" in runtime.pending
            assert await asyncio.to_thread(archive_entered.wait, 2)
            stored = runtime._screen_pending
            assert all(isinstance(row["base64"], PreparedImage) for row in stored["attachments"])
            # 再次领取同一未消费截图，不能扫描/重写历史或启动重复上传。
            await runtime._capture_screen_action(runtime.identity(), "turn-a")
            assert len(ledger.image_records) == 1
            assert stored is runtime._screen_pending or any(item is stored for item in runtime._screen_requests.values())
            await runtime._on_heartbeat(.4)
            await asyncio.wait_for(provider.started.wait(), 2)
            await asyncio.wait_for(files_started.wait(), 2)
            assert provider.calls == 1
            assert not archive_release.is_set() and not file_gate.is_set()
            first = provider.messages[0]
            parts = [part for frame in first if isinstance(frame["content"], list)
                     for part in frame["content"] if part["type"] == "image"]
            assert len(parts) == 2 and all("data" in part and "file_id" not in part for part in parts)
            assert all(part["data"] is row["base64"] for part, row in zip(parts, stored["attachments"]))
            file_gate.set()
            await asyncio.gather(*tuple(images._image_upload_tasks.values()))
            later = images.prepare_messages(ledger.model_context_messages())
            later_parts = [part for frame in later if isinstance(frame["content"], list)
                           for part in frame["content"] if part["type"] == "image"]
            assert len(requests) == 2 and all("file_id" in part and "data" not in part for part in later_parts)
            assert all("data" in part and "file_id" not in part for part in parts)
            frozen = runtime._retry_model_context["prepared_messages"]
            assert all("data" in part for frame in frozen if isinstance(frame["content"], list)
                       for part in frame["content"] if part["type"] == "image")
            assert not archive_release.is_set(), "后续 file_id 可在本地归档完成前使用"
            await _finish_blocking_request(runtime, provider)
        finally:
            archive_release.set()
            file_gate.set()
            provider.release.set()
            await runtime.end("test")
            await images.close()
            monkeypatch.undo()
            assert await asyncio.to_thread(ledger.close_storage)

    asyncio.run(scenario())


def test_voice_window_screenshot_uses_title_and_delivers_one_unmarked_image():
    from unittest.mock import AsyncMock, Mock
    from voice_terminal.agent.decision_envelope import Action, DecisionEnvelope, SpeechDecision
    from voice_terminal.agent.episode import AgentEpisodeRuntime
    from voice_terminal.agent.shadow_registry import VoiceShadowRegistry
    from voice_terminal.devices.registry import DeviceRegistry
    from voice_terminal.devices.screen import ScreenCaptureRouter
    from voice_terminal.session.runtime import ConversationRuntime

    async def scenario():
        devices = DeviceRegistry()
        connection = devices.connect("local")
        devices.commit_switch(devices.prepare_switch("local", devices.generation))
        source = packet()["attachments"][0]
        rect = dict(x=-1600, y=0, width=1600, height=900)
        window = dict(windowId=12, processId=91, className="Fixture", title="测试窗口", rect=rect)
        image = dict(data_base64=source["base64"], bytes=source["bytes"], sha256=source["sha256"],
                     media_type="image/jpeg", width=1600, height=900, source_width=1600, source_height=900,
                     capture_method="windows_graphics_capture", capture_rect=rect)
        execute = AsyncMock(side_effect=[SimpleNamespace(status="succeeded", result=[window]),
            SimpleNamespace(status="succeeded", result={"snapshot": window, "image": image})])
        ledger = SessionLedger()
        router = ScreenCaptureRouter(ledger.screen_capture, devices, execute=execute)
        ledger.screen_capture = router
        registry = VoiceShadowRegistry(available=False, supports_images=True, capture_service=router)
        runtime = AgentEpisodeRuntime(None, registry, SimpleNamespace(status="IDLE"), AsyncMock(),
                                      conversation=ConversationRuntime(), ledger=ledger)
        runtime.episode_id = "fixture"; runtime.closed = False; runtime.input_scope_closed = False
        runtime._wake = Mock()
        try:
            decision = DecisionEnvelope(SpeechDecision("wait"), (
                Action("capture_screen", {"request":True, "target":window["title"]}),))
            await runtime._dispatch_actions_v06(("fixture", "request"), "turn", decision)
            await runtime._screen_task
            assert [call.kwargs["operation"] for call in execute.await_args_list] == ["windows", "window.capture"]
            assert all(call.kwargs["expected_connection"] == connection for call in execute.await_args_list)
            stored = runtime._screen_pending
            assert stored["capture_scope"] == "window" and stored["screen_rect"] == rect
            assert [a["role"] for a in stored["attachments"]] == ["window"]
            assert stored["attachments"][0]["sha256"] == source["sha256"]
            from voice_terminal.session.multimodal import observation
            assert "无标注原图" in observation(stored)["parts"][0]["text"]
        finally:
            router.close()
    asyncio.run(scenario())
