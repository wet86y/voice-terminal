"""Phased startup（分阶段启动）：轻量入口、原生加载、依赖汇合和代理绑定。"""
import asyncio
from dataclasses import replace
import os
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest

from voice_terminal.config import AppConfig, PersonaConfig, DshConfig, WakeConfig
from voice_terminal.server.websocket import SessionRuntime, create_app
from voice_terminal.server.product import ProductSettingsStore


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICE_APP_PHASED_STARTUP", "1")
    config = AppConfig(model_dir=tmp_path / "models", persona=PersonaConfig(directory=tmp_path / "persona"),
        dsh=replace(DshConfig(), home_dir=tmp_path / "dsh/home"), wake=WakeConfig(enabled=False))
    settings = ProductSettingsStore(path=tmp_path / "config/product-settings.json", config=config)
    return SessionRuntime(config, product_settings=settings, runtime_data_dir=tmp_path / "data")


def test_device_gateway_listener_is_opt_in_and_port_conflict_does_not_abort_core(monkeypatch):
    from voice_terminal.server import device_gateway
    bind = Mock()
    monkeypatch.setattr(device_gateway, "bind_loopback", bind)
    runtime = SimpleNamespace(_device_gateway_enabled=False, _device_gateway_bind_error=None)
    gateway = device_gateway.DeviceGateway(Mock(), runtime)
    bind.assert_not_called()
    assert asyncio.run(gateway.set_enabled(False)) == {"enabled": False, "ready": False, "error": None}
    bind.assert_not_called()


def test_health_payload_reports_device_gateway_readiness(runtime):
    runtime._device_gateway_enabled = True
    runtime._device_gateway_listener_socket = object()
    runtime._device_gateway_bind_error = None
    assert runtime.health_payload()["device_gateway"] == {
        "enabled": True, "ready": True, "error": None,
    }


def test_light_lifespan_restores_credentials_before_early_dsh_without_model_loading(monkeypatch):
    from apps.server import main as server
    events = []
    fake = SimpleNamespace(_application_phased_startup=True, startup_errors=[],
        config=AppConfig(), initialize=AsyncMock(), restore_startup_compute=AsyncMock(),
        restart_model_services=AsyncMock(),
        begin_dsh_start=lambda: events.append("dsh"),
        close=AsyncMock(), close_background_services=AsyncMock(), begin_application_shutdown=Mock(),
        dsh=SimpleNamespace(begin_start=lambda: events.append("dsh"), close=AsyncMock()))
    registry = Mock()
    async def credentials():
        events.append("credentials")
        return {"STARTUP_TEST_KEY": "isolated"}
    registry.runtime_fixed_credentials = credentials
    registry.scan = AsyncMock()
    monkeypatch.setenv("STARTUP_TEST_KEY", "")
    with patch.object(server, "SessionRuntime", return_value=fake), \
         patch.object(server, "ModelRegistryService", return_value=registry), \
         patch.object(server, "ProductSettingsStore", return_value=Mock(effective_config=Mock(return_value=AppConfig()))), \
         patch.object(server, "_runtime_build_info", return_value={}), patch.object(server, "application_report"):
        app, _ = server.build_application()
        async def run():
            async with app.router.lifespan_context(app):
                assert events == ["credentials", "dsh"]
                assert os.environ["STARTUP_TEST_KEY"] == "isolated"
                fake.initialize.assert_not_awaited()
                fake.restore_startup_compute.assert_not_awaited()
        asyncio.run(run())
    fake.begin_application_shutdown.assert_called_once()
    fake.close.assert_awaited_once()
    fake.dsh.close.assert_awaited_once()


def test_local_and_session_controls_are_idempotent_and_require_local_completion(runtime):
    async def run():
        first = await runtime.application_control("initialize-session")
        assert not first["ok"]
        async def local():
            await asyncio.sleep(.01)
            runtime._application_local_ready = True
        async def session():
            runtime._application_session_ready = True
            for key in ("audio", "asr", "llm", "tts"):
                runtime.state.set_service(key, "READY")
        with patch.object(runtime, "initialize_local", new=AsyncMock(side_effect=local)) as load, \
             patch.object(runtime, "initialize_session", new=AsyncMock(side_effect=session)) as join, \
             patch.object(runtime, "restore_startup_compute", new=AsyncMock()):
            assert all(item["ok"] for item in await asyncio.gather(*(
                runtime.application_control("initialize-local") for _ in range(2))))
            assert all(item["ok"] for item in await asyncio.gather(*(
                runtime.application_control("initialize-session") for _ in range(2))))
            load.assert_awaited_once()
            join.assert_awaited_once()
    asyncio.run(run())


def test_early_bridge_does_not_bind_or_report_ready_until_session_exists(runtime):
    runtime.dsh._state = "ready"
    runtime.dsh._process = SimpleNamespace(pid=123, returncode=None)
    reconnect = AsyncMock()
    runtime.shadow_session = SimpleNamespace(reconnect=reconnect)
    async def run():
        pending = await runtime.application_delegated_status()
        assert pending["dsh"]["state"] == "waiting"
        assert "等待语音会话绑定" in pending["dsh"]["phase"]
        reconnect.assert_not_awaited()
        assert getattr(runtime, "_application_bound_dsh_pid", None) is None
        runtime._application_session_ready = True
        assert (await runtime.application_delegated_status())["dsh"]["state"] == "ready"
        await runtime.application_delegated_status()
        reconnect.assert_awaited_once()
    asyncio.run(run())


def test_loading_speaker_reports_startup_phase_without_an_unavailable_error(runtime):
    runtime.state.set_service("speaker", "STARTING")
    speaker = runtime.application_component_status()["speaker"]
    assert speaker["state"] == "starting"
    assert speaker["phase"] == "加载声纹工作进程"
    assert speaker["error"] == ""


def test_binding_failure_is_reported_and_start_does_not_claim_full_readiness(runtime):
    runtime.dsh._state = "ready"
    runtime.dsh._process = SimpleNamespace(pid=123, returncode=None)
    runtime._application_session_ready = True
    runtime.shadow_session = SimpleNamespace(reconnect=AsyncMock(side_effect=RuntimeError("unavailable")))
    async def run():
        with patch.object(runtime.dsh, "begin_start"), patch.object(runtime.dsh, "wait_ready", new=AsyncMock(return_value=True)):
            result = await runtime.application_control("dsh-start")
            assert not result["ok"] and "重新绑定失败" in result["message"]
    asyncio.run(run())


@pytest.mark.parametrize("shutdown", [False, True])
def test_native_load_leaves_event_loop_responsive_and_cleans_late_result_on_cancel(runtime, shutdown):
    entered, release = Event(), Event()
    result = SimpleNamespace(close=Mock())
    def native():
        entered.set()
        assert release.wait(5)
        return result
    async def run():
        task = asyncio.create_task(runtime._load_native(native))
        try:
            while not entered.is_set():
                await asyncio.sleep(.01)
            # 健康与设置请求所在循环仍能响应，取消也不能遗留新建的原生线程。
            await asyncio.wait_for(asyncio.sleep(.01), .2)
            if shutdown:
                runtime.begin_application_shutdown()
            else:
                task.cancel()
            await asyncio.sleep(.01)
            assert not task.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            result.close.assert_called_once()
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
    asyncio.run(run())


def test_wait_for_early_dsh_preserves_failure_without_implicit_second_start(runtime):
    runtime.dsh._state = "unavailable"
    runtime.dsh._message = "模拟首次启动失败"
    async def run():
        with patch.object(runtime.dsh, "begin_start") as start, \
             patch.object(runtime.dsh, "wait_ready", new=AsyncMock(return_value=False)):
            assert not (await runtime.application_control("dsh-wait"))["ok"]
            start.assert_not_called()
    asyncio.run(run())


@pytest.mark.parametrize("percent", [80.0, 94.9, None])
def test_dsh_starts_in_parallel_below_95_even_when_model_resource_budget_would_block(runtime, percent):
    async def run():
        with patch("voice_terminal.application.dsh_startup.startup_memory_percent", return_value=percent), \
             patch("voice_terminal.application.startup_budget.sample_startup_resources", side_effect=AssertionError("代理不受模型资源预算影响")), \
             patch.object(runtime.dsh, "start", new=AsyncMock()) as start:
            runtime.begin_dsh_start()
            await asyncio.wait_for(runtime.dsh._start_task, .5)
            start.assert_awaited_once()
            assert not runtime.dsh._waiting_for_memory
    asyncio.run(run())


def test_dsh_waits_at_95_then_resumes_without_duplicate_start(runtime):
    percent = [95.0]
    async def run():
        with patch("voice_terminal.application.dsh_startup.startup_memory_percent", side_effect=lambda: percent[0]), \
             patch.object(runtime.dsh, "start", new=AsyncMock()) as start:
            runtime.begin_dsh_start()
            original = runtime.dsh._start_task
            await asyncio.sleep(.02)
            assert runtime.dsh._waiting_for_memory
            assert runtime.application_component_status()["dsh"]["state"] == "waiting"
            start.assert_not_awaited()
            runtime.begin_dsh_start()
            assert runtime.dsh._start_task is original
            percent[0] = 94.9
            await asyncio.wait_for(original, 1.5)
            start.assert_awaited_once()
            assert not runtime.dsh._waiting_for_memory
    asyncio.run(run())


def test_exit_during_dsh_memory_wait_never_launches_process(runtime):
    async def run():
        with patch("voice_terminal.application.dsh_startup.startup_memory_percent", return_value=99), \
             patch.object(runtime.dsh, "start", new=AsyncMock()) as start:
            runtime.begin_dsh_start()
            await asyncio.sleep(.02)
            assert runtime.dsh._waiting_for_memory
            runtime.begin_application_shutdown()
            await runtime.dsh.close()
            start.assert_not_awaited()
            assert not runtime.dsh._waiting_for_memory
    asyncio.run(run())


def test_local_loader_does_not_connect_asr_or_create_session(runtime):
    profile = runtime.speaker_profile
    profile.root.mkdir(parents=True, exist_ok=True)
    profile.path.write_bytes(b"invalid JSON")
    fake_vad = SimpleNamespace(backend="onnx", device="cpu", load_error=None)
    fake_audio = Mock(enabled=False, status="DISABLED", error="")
    fake_capture = Mock()
    fake_capture.processor = fake_audio
    async def run():
        with patch("voice_terminal.audio.levels.AudioLevelMeter"), \
             patch("voice_terminal.devices.local.ProcessAudioCapture", return_value=fake_capture) as capture_factory, \
             patch("voice_terminal.server.websocket.FsmnVadDetector", return_value=fake_vad) as vad, \
             patch("voice_terminal.server.websocket.AsrWorkerClient") as asr, \
             patch.object(runtime, "_restore_or_persist_voice_identity"), \
             patch.object(runtime, "_initialize_speaker", new=AsyncMock()):
            await runtime.initialize_local()
            assert runtime._application_local_ready and not runtime._application_session_ready
            assert runtime.controller is None
            capture_factory.assert_called_once()
            assert capture_factory.call_args.kwargs["worker_url"] == runtime.config.asr.worker_url
            assert capture_factory.call_args.kwargs["processor_options"]["timed_reference"] is True
            assert runtime.capture is fake_capture and runtime.audio_processor is fake_audio
            asr.assert_not_called()
            vad.assert_called_once()
            await runtime._speaker_review_task
            assert not runtime.speaker_status()["registered"]
            assert "重新登记" in runtime.snapshot().payload["speaker_profile_notice"]
            assert profile.path.read_bytes() == b"invalid JSON"
    asyncio.run(run())


def test_slow_speaker_review_does_not_block_input_or_republish_superseded_templates(runtime):
    from voice_terminal.speaker.features import CAMPLUS_FRONTEND_VERSION
    profile = runtime.speaker_profile
    fingerprint = {"model_id": profile.model_id, "frontend_version": CAMPLUS_FRONTEND_VERSION}
    profile.replace_templates([("旧", (1., 0.), {})], fingerprint=fingerprint)
    ready, release = Event(), Event()
    prepare = profile.prepare

    def slow_review():
        material = prepare()
        ready.set()
        assert release.wait(3)
        return material

    async def run():
        with patch.object(profile, "prepare", side_effect=slow_review), patch.object(runtime.bus, "publish", new=AsyncMock()):
            runtime._schedule_speaker_profile_review()
            try:
                assert await asyncio.to_thread(ready.wait, 2)
                with patch("numpy.load", side_effect=AssertionError("盘点期间不应读取模板")), \
                     patch.object(Path, "is_file", side_effect=AssertionError("状态查询不应探测文件")), \
                     patch.object(Path, "read_text", side_effect=AssertionError("状态查询不应读取登记索引")):
                    assert runtime.speaker_router.score_embedding((1., 0.)) == 1.
                    assert runtime.speaker_status()["registered"]
                profile.replace_templates([("新", (0., 1.), {})], fingerprint=fingerprint)
                assert runtime.speaker_router.score_embedding((1., 0.)) == 0.
                assert runtime.speaker_status()["registered"]
            finally:
                release.set()
            await runtime._speaker_review_task
            assert runtime.speaker_router.score_embedding((0., 1.)) == 1.
    asyncio.run(run())


def test_switching_speaker_model_releases_old_references_before_background_review(runtime):
    from voice_terminal.speaker.features import CAMPLUS_FRONTEND_VERSION
    old = runtime.speaker_profile
    old.replace_templates([("原主人", (1., 0.), {})],
                          fingerprint={"model_id": old.model_id, "frontend_version": CAMPLUS_FRONTEND_VERSION})
    original = old.path.read_bytes()
    async def run():
        runtime.config = replace(runtime.config, speaker=replace(runtime.config.speaker, model_id="other-model"))
        runtime._schedule_speaker_profile_review()
        assert runtime.speaker_router.score_embedding((1., 0.)) is None
        await runtime._speaker_review_task
        assert not runtime.speaker_status()["registered"]
        assert "重新登记" in runtime.snapshot().payload["speaker_profile_notice"]
        assert old.path.read_bytes() == original
        runtime.config = replace(runtime.config, speaker=replace(runtime.config.speaker, model_id=old.model_id))
        runtime._schedule_speaker_profile_review()
        await runtime._speaker_review_task
        assert runtime.speaker_router.score_embedding((1., 0.)) == 1.
    asyncio.run(run())


def test_loading_api_allows_settings_but_blocks_recording_and_validates_flags_atomically(runtime, monkeypatch):
    monkeypatch.setenv("VOICE_APP_INTERNAL_TOKEN", "startup-test")
    monkeypatch.setenv("VOICE_APP_ASR_AVAILABLE", "0")
    monkeypatch.setenv("VOICE_APP_ANALYSIS_AVAILABLE", "0")
    monkeypatch.setenv("VOICE_APP_ASR_MANAGED", "0")
    monkeypatch.setenv("VOICE_APP_ANALYSIS_MANAGED", "0")
    app = create_app(runtime, product_settings=runtime.product_settings)
    async def run():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            snapshot = await client.get("/api/v1/product/snapshot")
            assert snapshot.status_code == 200
            saved = await client.put("/api/v1/product/settings/speaker", json={"mode": "off", "owner_only_barge_in": False,
                "confirm_threshold": .6, "continuity_threshold": .4})
            assert saved.status_code == 200 and saved.json()["pending"]
            with patch.object(runtime, "capture_speaker_test", new=AsyncMock()) as capture:
                blocked = await client.post("/api/v1/speaker/test/capture", json={"seconds": 1})
                assert blocked.status_code == 503
                capture.assert_not_awaited()
            invalid = await client.post("/internal/application/control", headers={"Authorization": "Bearer startup-test"},
                json={"action": "initialize-session", "asr_available": True, "analysis_available": "invalid",
                      "asr_managed": True, "analysis_managed": True})
            assert invalid.status_code == 422
            assert os.environ["VOICE_APP_ASR_AVAILABLE"] == os.environ["VOICE_APP_ANALYSIS_AVAILABLE"] == "0"
            assert os.environ["VOICE_APP_ASR_MANAGED"] == os.environ["VOICE_APP_ANALYSIS_MANAGED"] == "0"
            denied = await client.post("/internal/application/control", json={"action": "initialize-local"})
            assert denied.status_code == 403
    asyncio.run(run())


def test_loading_api_refreshes_live_worker_ownership_before_session_initialization(runtime, monkeypatch):
    monkeypatch.setenv("VOICE_APP_INTERNAL_TOKEN", "startup-test")
    for name in ("VOICE_APP_ASR_AVAILABLE", "VOICE_APP_ANALYSIS_AVAILABLE",
                 "VOICE_APP_ASR_MANAGED", "VOICE_APP_ANALYSIS_MANAGED"):
        monkeypatch.setenv(name, "0")
    app = create_app(runtime, product_settings=runtime.product_settings)

    async def run():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with patch.object(runtime, "application_control", new=AsyncMock(return_value={"ok": True})):
                response = await client.post("/internal/application/control",
                    headers={"Authorization": "Bearer startup-test"},
                    json={"action": "initialize-session", "asr_available": True,
                          "analysis_available": True, "asr_managed": True,
                          "analysis_managed": False})
            assert response.status_code == 200
            assert os.environ["VOICE_APP_ASR_AVAILABLE"] == "1"
            assert os.environ["VOICE_APP_ANALYSIS_AVAILABLE"] == "1"
            assert os.environ["VOICE_APP_ASR_MANAGED"] == "1"
            assert os.environ["VOICE_APP_ANALYSIS_MANAGED"] == "0"

    asyncio.run(run())


def test_direct_voice_start_and_retries_do_not_bypass_loading_or_shutdown(runtime):
    async def run():
        with patch.object(runtime, "_apply_pending_product_settings", new=AsyncMock()) as apply, \
             patch.object(runtime, "initialize", new=AsyncMock()) as load:
            await runtime.start_listening()
            apply.assert_not_awaited()
            assert not (await runtime.application_control("reinitialize"))["ok"]
            load.assert_not_awaited()
            runtime.begin_application_shutdown()
            assert not (await runtime.application_control("initialize-local"))["ok"]
            with patch.object(runtime, "_connect_speaker_worker", new=AsyncMock()) as connect:
                assert not await runtime.ensure_speaker_worker()
                connect.assert_not_awaited()
            with pytest.raises(RuntimeError, match="退出"):
                await runtime._start_managed_speaker_worker()
    asyncio.run(run())


def test_reinitialize_reports_asr_session_when_other_voice_core_services_are_missing(runtime):
    """本地 ASR 会话可恢复时，不把缺少 LLM/TTS 凭据误作工作进程重连失败。"""
    async def initialize_with_missing_remote_services():
        for name, status in (("audio", "READY"), ("asr", "READY"),
                             ("llm", "ERROR"), ("tts", "ERROR")):
            runtime.state.set_service(name, status)

    async def run():
        runtime._application_local_ready = True
        runtime._application_session_ready = True
        with patch.object(runtime, "close", new=AsyncMock()), \
             patch.object(runtime, "initialize", new=AsyncMock(side_effect=initialize_with_missing_remote_services)):
            response = await runtime.application_control("reinitialize", endpoint_table={})

        assert response["ok"] is False
        assert response["session_initialized"] is True
        assert response["asr_ready"] is True
        assert response["message"]
        services = runtime.health_payload()["services"]
        assert services["llm"] == "ERROR"
        assert services["tts"] == "ERROR"

    asyncio.run(run())


def test_gateway_toggle_keeps_core_and_lifespan_and_closes_its_connections():
    from voice_terminal.server.device_gateway import DeviceGateway
    from voice_terminal.application.ports import bind_loopback
    listener, port = bind_loopback(0)
    listener.close()
    events = []
    runtime = SimpleNamespace(_device_gateway_enabled=False, _device_gateway_bind_error=None)
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            events.append("unexpected-model-lifecycle")
            raise AssertionError("网关不得重新初始化或关闭语音核心")
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"same-core"})
    async def run():
        gateway = DeviceGateway(app, runtime, port=port)
        try:
            assert (await gateway.set_enabled(True))["ready"]
            original_task = gateway.task
            assert (await gateway.set_enabled(True))["ready"]
            assert gateway.task is original_task
            async with httpx.AsyncClient() as client:
                assert (await client.get(f"http://127.0.0.1:{port}/health")).text == "same-core"
            assert (await gateway.set_enabled(False)) == {"enabled": False, "ready": False, "error": None}
            assert original_task.done()
            assert runtime._device_gateway_listener_socket is None
            with pytest.raises(OSError):
                await asyncio.open_connection("127.0.0.1", port)
            assert (await gateway.set_enabled(True))["ready"]
        finally:
            await gateway.set_enabled(False)
        assert not events
    asyncio.run(run())


def test_gateway_reports_worker_exit_before_port_and_can_retry(monkeypatch):
    from voice_terminal.server import gateway_process
    from voice_terminal.server.device_gateway import DeviceGateway

    runtime = SimpleNamespace(_device_gateway_enabled=False, _device_gateway_bind_error=None)
    gateway = DeviceGateway(Mock(), runtime)

    async def run():
        try:
            with monkeypatch.context() as patcher:
                patcher.setattr(gateway_process, "python_command", lambda executable, module: [
                    executable, "-c", "import sys; sys.stdin.buffer.readline(); sys.exit(17)",
                ])
                result = await gateway.set_enabled(True)
            assert result["enabled"] and not result["ready"]
            assert "回报监听端口前关闭了控制管道" in result["error"]
            assert runtime._device_gateway_port is None
            assert (await gateway.set_enabled(True))["ready"]
        finally:
            await gateway.set_enabled(False)

    asyncio.run(run())


def test_repeated_cancellation_during_gateway_launch_keeps_child_owned(monkeypatch):
    from voice_terminal.server import device_gateway

    async def run():
        loop = asyncio.get_running_loop()
        launching = asyncio.Event()
        release = Event()
        child, pipe = Mock(), Mock()
        child.poll.return_value = None

        def launch(*_args):
            loop.call_soon_threadsafe(launching.set)
            release.wait(5)
            return child, pipe

        monkeypatch.setattr(device_gateway, "launch_gateway_process", launch)
        runtime = SimpleNamespace(_device_gateway_enabled=False, _device_gateway_bind_error=None)
        gateway = device_gateway.DeviceGateway(Mock(), runtime)
        request = asyncio.create_task(gateway.set_enabled(True))
        try:
            await asyncio.wait_for(launching.wait(), 5)
            request.cancel()
            await asyncio.sleep(0)
            request.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await request
        pipe.send_bytes.assert_called_once_with(b"stop")
        child.wait.assert_called_once()
        pipe.close.assert_called_once()

    asyncio.run(run())


def test_gateway_port_conflict_uses_a_new_listener_without_restarting_core():
    from voice_terminal.server.device_gateway import DeviceGateway
    from voice_terminal.application.ports import bind_loopback
    occupied, port = bind_loopback(0)
    runtime = SimpleNamespace(_device_gateway_enabled=False, _device_gateway_bind_error=None)
    async def app(scope, receive, send):
        raise AssertionError("冲突失败不应初始化业务")
    async def run():
        gateway = DeviceGateway(app, runtime, port=port)
        result = await gateway.set_enabled(True)
        assert result["ready"] and result["error"] is None
        assert runtime._device_gateway_port != port
        assert gateway.socket.getsockname()[1] == runtime._device_gateway_port
        assert occupied.getsockname()[1] == port
        await gateway.set_enabled(False)
        assert runtime._device_gateway_port is None
        occupied.close()
        assert (await gateway.set_enabled(True))["ready"]
        await gateway.set_enabled(False)
    try:
        asyncio.run(run())
    finally:
        occupied.close()


def test_gateway_control_requires_private_host_token_and_bounded_fields(runtime, monkeypatch):
    runtime._device_gateway = SimpleNamespace(set_enabled=AsyncMock(return_value={"enabled": True, "ready": True, "error": None}))
    monkeypatch.setenv("VOICE_APP_INTERNAL_TOKEN", "isolated-test-token")
    app = create_app(runtime)
    async def run():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
            path = "/internal/application/device-gateway"
            assert (await client.post(path, json={"enabled": True, "host_id": "host-a"})).status_code == 403
            headers = {"authorization": "Bearer isolated-test-token"}
            for value in ({"enabled": "true", "host_id": "host-a"}, {"enabled": True, "host_id": "bad id"}, {"enabled": True}):
                assert (await client.post(path, json=value, headers=headers)).status_code == 422
            result = await client.post(path, json={"enabled": True, "host_id": "host-a"}, headers=headers)
            assert result.status_code == 200 and result.json()["ready"]
            assert runtime.device_host_id == "host-a"
            runtime._device_gateway.set_enabled.assert_awaited_once_with(True)
    asyncio.run(run())
