import asyncio
from types import SimpleNamespace
from unittest.mock import patch
import pytest

from voice_terminal.devices.clock_sync import media_clock
from voice_terminal.devices.registry import DeviceRegistry
from voice_terminal.screen_observation.service import ScreenObservationService
from voice_terminal.session.ledger import SessionLedger
from tests.test_observation_coordinator import Transport as PushTransport


async def control(service, episode, operation, **arguments):
    """消费者测试显式等待后台启动；主链不等待的契约另行直接验证。"""
    await service.control(episode, operation, **arguments)
    if service.task is not None:
        await service.task
    if service.error:
        raise RuntimeError(service.error)
    return service.status()



class Provider:
    def __init__(self, mode="files"):
        self.capabilities = {"images": mode}
        self.started, self.retired = [], []
    def begin_observation_cycle(self, cycle):
        self.started.append(cycle)
    def retire_observation_cycle(self, cycle):
        self.retired.append(cycle)


def owner():
    registry = DeviceRegistry()
    registry.connect("local")
    registry.commit_switch(registry.prepare_switch("local", registry.generation))
    ledger, provider = SessionLedger(), Provider()
    runtime = SimpleNamespace(device_registry=registry, history=ledger, llm=provider,
        config=SimpleNamespace(screen_observation=SimpleNamespace(enabled=True)),
        state=SimpleNamespace(listening=True, input_owner="asr"))
    episode = SimpleNamespace(ledger=ledger, provider=provider, closed=False,
        input_scope_closed=False, episode_id="episode", _wake=lambda event: None)
    return runtime, episode


def test_start_failure_retries_with_backoff_without_new_device_lease(tmp_path):
    async def run():
        runtime, episode = owner()
        service = ScreenObservationService(runtime, tmp_path)
        calls = []
        class Transport(PushTransport):
            async def open(self, cycle):
                calls.append(cycle)
                if len(calls) == 1:
                    raise RuntimeError("合成临时启动错误")
                return {"state": "running", "cycle_id": cycle}
            async def request(self, operation):
                return {"device_time_us": round(media_clock() * 1e6)}
            async def close(self):
                pass
        with patch.dict("os.environ", {"VOICE_PROCESS_HOST": "synthetic-host"}), patch(
                "voice_terminal.screen_observation.service.NativeObservationTransport", side_effect=lambda *args: Transport()):
            with pytest.raises(RuntimeError, match='合成临时启动错误'):
                await control(service, episode, 'start')
            assert service.cycle is None and service.error
            service.tick(episode)
            assert len(calls) == 1
            service._retry_at = 0
            service.tick(episode)
            await service.task
            assert len(calls) == 2 and service.cycle is not None
            # 无关设备上线不影响观察当前交互客户端。
            cycle = service.cycle
            runtime.device_registry.connect("unrelated")
            service.check_target()
            assert service.cycle is cycle and not cycle.closed
            await service.close()
            assert cycle.closed and not cycle.archive.path.exists()
    asyncio.run(run())


def test_supported_provider_switch_clears_failed_start_target(tmp_path):
    async def run():
        runtime, episode = owner()
        service = ScreenObservationService(runtime, tmp_path)
        runtime.llm = episode.provider = Provider("inline")
        with pytest.raises(RuntimeError, match='不支持官方图片附件'):
            await control(service, episode, 'start')
        assert service.cycle is None and service.target is None
        replacement = Provider()
        service.bind_provider(replacement)
        assert service.target is None and service.error is None
        assert not hasattr(replacement, 'observation_resolver')
        assert not service.status()['requested']
        await service.close()
    asyncio.run(run())


def test_permission_alone_never_starts_and_disabled_permission_cannot_be_bypassed(tmp_path):
    async def run():
        runtime, episode = owner()
        service = ScreenObservationService(runtime, tmp_path)
        with patch('voice_terminal.screen_observation.service.NativeObservationTransport') as transport:
            for _ in range(3): service.tick(episode)
            assert service.status()['state'] == 'idle' and not service.status()['requested']
            assert service.task is None and service.cycle is None
            transport.assert_not_called()
            runtime.config.screen_observation.enabled = False
            with pytest.raises(RuntimeError, match='不能自行授权'):
                await control(service, episode, 'start')
            assert service.status()['state'] == 'disabled'
            assert await control(service, episode, 'stop') == service.status()
            transport.assert_not_called()
        await service.close()
    asyncio.run(run())


def test_model_starts_idempotently_stops_and_permission_does_not_restart_after_boundaries(tmp_path):
    async def run():
        runtime, episode = owner()
        service = ScreenObservationService(runtime, tmp_path)
        class Transport(PushTransport):
            async def open(self, identity): return {'state': 'running', 'cycle_id': identity}
            async def request(self, operation, **arguments):
                return {'device_time_us': round(media_clock() * 1e6), 'sequence': 0, 'major_through': 0}
            async def close(self): pass
        with patch.dict('os.environ', {'VOICE_PROCESS_HOST': 'synthetic-host'}), patch(
                'voice_terminal.screen_observation.service.NativeObservationTransport', side_effect=lambda *args: Transport()) as factory:
            first = await control(service, episode, 'start')
            cycle = service.cycle
            assert first['state'] == 'running' and first['requested'] and first['enabled']
            assert (await control(service, episode, 'start'))['cycle_id'] == cycle.archive.cycle_id
            assert first['capture_cycle_id'] == cycle.cycle_id
            assert factory.call_count == 1
            from tests.test_observation_coordinator import material
            row, pixels = material(1); row['cycle_id'] = cycle.archive.cycle_id
            cycle.archive.add(row, pixels)
            stopped = await control(service, episode, 'stop')
            assert stopped['state'] == 'idle' and stopped['enabled'] and not stopped['requested']
            assert cycle.capture_stopped and not cycle.closed
            assert cycle.archive.path.exists()
            assert service.query_observation(voice_session_id=episode.episode_id,
                at="1970-01-01T00:00:01+00:00")['assets'][0]['asset_id'] == row['asset_id']
            point = service.record_point(at="1970-01-01T00:00:01+00:00", focus="停止后保留")
            assert point['attention_points'][0]['reference']['asset_id'] == row['asset_id']
            service.tick(episode)
            assert service.cycle is None and factory.call_count == 1
            await control(service, episode, 'start')
            runtime.config.screen_observation.enabled = False
            service.tick(episode)
            assert service.cycle is None and not service.status()['requested']
            runtime.config.screen_observation.enabled = True
            service.tick(episode)
            assert service.cycle is None and service.status()['state'] == 'idle'
            await control(service, episode, 'start')
            episode.input_scope_closed = True
            service.tick(episode)
            episode.input_scope_closed = False
            episode.episode_id = 'next-episode'
            service.tick(episode)
            assert service.cycle is None and not service.status()['requested']
        await service.close()
    asyncio.run(run())


def test_checkpoint_selects_ready_prefix_without_waiting_for_later_capture(tmp_path):
    async def run():
        from tests.test_observation_coordinator import Transport
        from voice_terminal.screen_observation.coordinator import ObservationCycle
        runtime, _ = owner(); service = ScreenObservationService(runtime, tmp_path)
        transport = Transport(); cycle = ObservationCycle(tmp_path, transport, runtime.history.secondary_mailbox, device_id='local', cycle_id='cycle')
        service.cycle = cycle
        await cycle.start(); await transport.push()
        mailbox = runtime.history.secondary_mailbox; frozen = mailbox.snapshot()
        transport.sequence = 5; transport.gate = asyncio.Event()
        incoming = asyncio.create_task(transport.push()); await asyncio.sleep(0)
        batches = service.freeze('first', frozen)
        assert len(batches) == 1 and cycle.received_through == 1
        assert service.preparation_pending and not incoming.done()
        mailbox.consume(frozen); service.consume(batches)
        transport.gate.set(); await incoming
        pending = mailbox.snapshot()
        assert next(iter(pending.values()))['payload']['through_seq'] == 5
        assert cycle.consumed_through == 1
        calls = list(transport.calls)
        assert service.freeze('later', frozen) == []
        assert transport.calls == calls and mailbox.snapshot() == pending
        await service.close()
    asyncio.run(run())


def test_ready_batch_requires_matching_snapshot_and_is_never_resealed(tmp_path):
    async def run():
        from copy import deepcopy
        from tests.test_observation_coordinator import Transport
        from voice_terminal.screen_observation.coordinator import ObservationCycle
        runtime, _ = owner(); service = ScreenObservationService(runtime, tmp_path)
        transport = Transport(); transport.sequence = 64
        cycle = ObservationCycle(tmp_path, transport, runtime.history.secondary_mailbox, device_id='local', cycle_id='cycle'); service.cycle = cycle
        await cycle.start(); await transport.push()
        mailbox = runtime.history.secondary_mailbox; current = mailbox.snapshot(); older = deepcopy(current)
        next(iter(older.values()))['payload']['through_seq'] = 50
        assert service.freeze('older', older) == []
        assert not runtime.history.entries and cycle.consumed_through == 0
        batches = service.freeze('fits', current)
        assert len(batches) == 1 and cycle.received_through == 64
        assert transport.calls == [], '接收与主请求都不再执行冻结请求'
        assert len(runtime.history.entries) == 1
        mailbox.consume(current); service.consume(batches)
        assert cycle.consumed_through == 64
        assert not mailbox.snapshot()
        await cycle.close()
    asyncio.run(run())


def test_archive_full_keeps_material_without_blocking_voice_or_empty_wakes(tmp_path):
    async def run():
        from tests.test_observation_coordinator import Transport
        from voice_terminal.screen_observation.coordinator import ObservationCycle
        runtime, _ = owner(); service = ScreenObservationService(runtime, tmp_path)
        transport = Transport(); cycle = ObservationCycle(tmp_path, transport, runtime.history.secondary_mailbox,
            device_id='local', cycle_id='cycle', capacity_bytes=1); service.cycle = cycle
        await cycle.start()
        with pytest.raises(BufferError): await transport.push()
        assert cycle.received_through == cycle.consumed_through == 0
        assert cycle.archive.status()['assets'] == 0
        calls = list(transport.calls)
        assert service.freeze('first', {}) == []
        assert transport.calls == calls and not runtime.history.secondary_mailbox.snapshot()
        assert not any(call[0] == 'acknowledge' for call in calls)
        await service.close()
    asyncio.run(run())


@pytest.mark.parametrize("entry", ["status", "query", "point", "resume"])
def test_switched_client_stops_capture_but_keeps_same_voice_archive_before_next_heartbeat(tmp_path, entry):
    async def run():
        from tests.test_observation_coordinator import Transport, material
        from voice_terminal.screen_observation.coordinator import ObservationCycle
        runtime, episode = owner()
        service = ScreenObservationService(runtime, tmp_path)
        transport = Transport()
        cycle = ObservationCycle(tmp_path, transport, runtime.history.secondary_mailbox,
                                 device_id="local", cycle_id="cycle")
        cycle.voice_session_id = episode.episode_id
        service.cycle = cycle
        service._requested_episode_id = episode.episode_id
        _, lease = runtime.device_registry.interaction_snapshot()
        service.target = (lease, runtime.device_registry.connection(lease.device_id))
        cycle.on_ready = service._capture_ready
        await cycle.start()
        await transport.push()
        await service._reference_task
        assert service._baseline['asset']['asset_id'] == '1'
        service.record_point(at="1970-01-01T00:00:01+00:00", focus="只观察原客户端")
        runtime.device_registry.connect("replacement")
        runtime.device_registry.commit_switch(runtime.device_registry.prepare_switch(
            "replacement", runtime.device_registry.generation))
        try:
            if entry == "status":
                assert service.status()["state"] == "idle"
            elif entry == 'query':
                result = service.query_observation(voice_session_id=episode.episode_id,
                    at="1970-01-01T00:00:01+00:00")
                assert result['assets'][0]['asset_id'] == '1'
            elif entry == 'point':
                service.record_point(at="1970-01-01T00:00:01+00:00", focus="只观察原客户端")
            else:
                with pytest.raises((ValueError, RuntimeError), match="周期"):
                    if entry == "query":
                        service.query_observation(voice_session_id=episode.episode_id,
                            at="1970-01-01T00:00:01+00:00")
                    elif entry == "point":
                        service.record_point(at="", focus="不能修改旧周期")
                    else:
                        await service.control_capture("resume")
            assert cycle.capture_stopped and not cycle.closed and service.cycle is None
            assert service._baseline is None
            await service._reference_task
            assert '__segment_start__' not in str(service._retained_history)
            assert not service.status()["requested"]
            assert service.status()['attention_points'][0]['focus'] == '只观察原客户端'
            assert cycle.archive.path.exists()
            assert not any(operation == "resume" for operation, _ in transport.calls)
        finally:
            await service.close()
    asyncio.run(run())


@pytest.mark.parametrize("operation", ["start", "stop", "status"])
def test_stale_voice_control_cannot_replace_stop_or_read_new_session_cycle(tmp_path, operation):
    async def run():
        from tests.test_observation_coordinator import Transport
        from voice_terminal.screen_observation.coordinator import ObservationCycle
        runtime, old_episode = owner()
        runtime.conversation = SimpleNamespace(conversation_id="current-episode")
        service = ScreenObservationService(runtime, tmp_path)
        cycle = ObservationCycle(tmp_path, Transport(), runtime.history.secondary_mailbox,
                                 device_id="local", cycle_id="current-cycle")
        cycle.voice_session_id = "current-episode"
        service.cycle = cycle
        service._requested_episode_id = "current-episode"
        try:
            with pytest.raises(RuntimeError, match="语音会话"):
                await service.control(old_episode, operation)
            assert service.cycle is cycle and not cycle.closed
            assert service._requested_episode_id == "current-episode"
        finally:
            await service.close()
    asyncio.run(run())


def test_tool_readiness_retires_previous_voice_session_without_waiting_for_heartbeat(tmp_path):
    async def run():
        from tests.test_observation_coordinator import Transport
        from voice_terminal.agent.shadow_registry import VoiceShadowRegistry
        from voice_terminal.screen_observation.coordinator import ObservationCycle
        runtime, episode = owner()
        runtime.conversation = SimpleNamespace(conversation_id=episode.episode_id)
        service = ScreenObservationService(runtime, tmp_path)
        cycle = ObservationCycle(tmp_path, Transport(), runtime.history.secondary_mailbox,
                                 device_id="local", cycle_id="previous-cycle")
        cycle.voice_session_id = episode.episode_id
        service.cycle = cycle
        service._requested_episode_id = episode.episode_id
        registry = VoiceShadowRegistry(available=False, supports_images=True, observation_service=service)
        try:
            assert registry.service_status("record_observation_point") == "READY"
            runtime.conversation.conversation_id = "next-episode"
            assert registry.service_status("recall_observation") == "DISABLED"
            assert registry.service_status("record_observation_point") == "DISABLED"
            assert cycle.closed and service.cycle is None
            assert service.status()["state"] == "idle"
            assert not service.status()["requested"]
        finally:
            await service.close()
    asyncio.run(run())

def test_window_companion_binds_observed_device_and_shares_one_cycle(tmp_path):
    async def run():
        runtime, episode = owner()
        service = ScreenObservationService(runtime, tmp_path)
        window = {"window_id": 100, "process_id": 200, "class_name": "Fixture"}
        conn = runtime.device_registry.connection("local")
        route = {"device_id": "local", "connection_generation": conn.connection_generation,
                 "executor_generation": conn.executor_generation}
        class Transport(PushTransport):
            async def open(self, cycle):
                return {"state": "running", "cycle_id": cycle}
            async def request(self, operation, **_):
                return {"device_time_us": round(media_clock() * 1e6)}
            async def close(self):
                pass
        with patch.dict("os.environ", {"VOICE_PROCESS_HOST": "fixture"}), patch(
                "voice_terminal.screen_observation.service.NativeObservationTransport", return_value=Transport()) as factory:
            with pytest.raises(RuntimeError, match="连接已变化"):
                await control(service, episode, "start", window=window, route={**route, "executor_generation": 0})
            factory.assert_not_called()
            state = await control(service, episode, "start", window=window, route=route)
            assert state["window"] == window and factory.call_args.kwargs == {"window": window}
            cycle = service.cycle
            await control(service, episode, "start")
            await control(service, episode, "start", window=window, route=route)
            assert service.cycle is cycle and factory.call_count == 1
            assert (await control(service, episode, "status"))["window"] == window
            from unittest.mock import AsyncMock
            row = {"windowId": 100, "processId": 200, "className": "Fixture", "title": "编译结果"}
            runtime.execute_device_task = AsyncMock(return_value=SimpleNamespace(status="succeeded", result=[row]))
            await control(service, episode, "start", target="编译结果")
            assert service.cycle is cycle and factory.call_count == 1
            assert runtime.execute_device_task.await_args.kwargs["expected_connection"] == conn
            runtime.execute_device_task.return_value.result = [row, row]
            with pytest.raises(ValueError, match="唯一"):
                await control(service, episode, "start", target="编译结果")
            assert service.cycle is cycle
            desktop = await control(service, episode, "start", target="desktop")
            assert cycle.capture_stopped and not cycle.closed and service.cycle is not cycle and "window" not in desktop
            assert service.cycle.archive is cycle.archive
            assert factory.call_count == 2 and factory.call_args.kwargs == {}
            lookup = asyncio.get_running_loop().create_future()
            async def pending_lookup(**_):
                return await lookup
            runtime.execute_device_task = pending_lookup
            earlier = asyncio.create_task(control(service, episode, "start", target="编译结果"))
            await asyncio.sleep(0)
            await control(service, episode, "start", target="desktop")
            lookup.set_result(SimpleNamespace(status="succeeded", result=[row]))
            with pytest.raises(RuntimeError, match="已变化"):
                await earlier
            assert factory.call_count == 2
            desktop_cycle = service.cycle
            state = await control(service, episode, "start", window=window, route=route)
            assert desktop_cycle.capture_stopped and not desktop_cycle.closed and state["window"] == window
            assert service.cycle.archive is desktop_cycle.archive
            assert factory.call_count == 3 and factory.call_args.kwargs == {"window": window}
            region = dict(x=7, y=10, width=80, height=30, reference_width=100, reference_height=50)
            with pytest.raises(ValueError, match="选区"):
                await control(service, episode, "start", window=window, route=route, region={**region, "width": 94})
            state = await control(service, episode, "start", window=window, route=route, region=region)
            assert state["region"] == region and factory.call_args.kwargs == {"region":region, "window":window}
            same = service.cycle
            await control(service, episode, "start", window=window, route=route, region=region)
            assert service.cycle is same
            await control(service, episode, "start", target="desktop", region=region, monitor_id="fixture-screen")
            assert same.capture_stopped and not same.closed and factory.call_args.kwargs == {"region":region, "monitor_id":"fixture-screen"}
            await control(service, episode, "stop")
            assert cycle.capture_stopped and not cycle.closed and "window" not in service.status()
            await service.close()
    asyncio.run(run())

def test_remote_window_uses_explicit_open_and_never_downgrades_to_desktop(tmp_path):
    from unittest.mock import AsyncMock

    async def run():
        runtime, episode = owner()
        registry = runtime.device_registry
        conn = registry.connect("fixture", capabilities=("screen_capture", "file_transfer"))
        registry.commit_switch(registry.prepare_switch("fixture", registry.generation))
        calls = []
        async def execute(**request):
            assert request["device_id"] == "fixture" and request["expected_connection"] == conn
            args = request["arguments"]
            calls.append(args)
            if args["operation"] == "open_window":
                return SimpleNamespace(status="failed", result={"error": "旧客户端不支持窗口观察"})
            assert args["operation"] == "stop"
            return SimpleNamespace(status="succeeded", result={})
        runtime.device_router = SimpleNamespace(execute=AsyncMock(side_effect=execute))
        runtime.device_file_transfer_store = object()
        service = ScreenObservationService(runtime, tmp_path)
        route = {"device_id": conn.device_id, "connection_generation": conn.connection_generation,
                 "executor_generation": conn.executor_generation}
        window = {"window_id": 315, "process_id": 222, "class_name": "Fixture"}
        with pytest.raises(RuntimeError, match="远端观察启动失败"):
            await control(service, episode, "start", route=route, window=window)
        assert calls[0]["window"] == window and calls[0]["operation"] == "open_window"
        assert {call["operation"] for call in calls} <= {"open_window", "stop"}
        assert service.cycle is None
        await service.close()
    asyncio.run(run())


def test_failed_target_restart_keeps_archive_and_provider_until_voice_end(tmp_path):
    async def run():
        from tests.test_observation_coordinator import material
        runtime, episode = owner()
        service = ScreenObservationService(runtime, tmp_path)
        class Transport(PushTransport):
            def __init__(self, fail=False): super().__init__(); self.fail=fail
            async def open(self, identity):
                if self.fail: raise RuntimeError('合成新目标启动失败')
                return {'state':'running','cycle_id':identity}
            async def request(self, operation, **_):
                return {'device_time_us':round(media_clock()*1e6),'sequence':0,'major_through':0}
            async def close(self): pass
        transports=iter([Transport(),Transport(True),Transport()])
        window={'window_id':100,'process_id':200,'class_name':'Fixture'}
        conn=runtime.device_registry.connection('local')
        route={'device_id':'local','connection_generation':conn.connection_generation,
               'executor_generation':conn.executor_generation}
        try:
            with patch.dict('os.environ',{'VOICE_PROCESS_HOST':'fixture'}), patch(
                    'voice_terminal.screen_observation.service.NativeObservationTransport',side_effect=lambda *a,**k:next(transports)):
                await control(service, episode,'start',target='desktop')
                archive=service.cycle.archive
                row,data=material(1);row['cycle_id']=archive.cycle_id
                archive.add(row,data)
                with pytest.raises(RuntimeError,match='启动失败'):
                    await control(service, episode,'start',window=window,route=route)
                assert service.bound_archive(episode.episode_id) is archive
                assert archive.query(at=1)['assets'][0]['asset_id']=='1'
                assert runtime.llm.retired==[]
                await control(service, episode,'start',window=window,route=route)
                assert service.cycle.archive is archive
                assert runtime.llm.retired==[]
        finally:
            await service.close()
        assert runtime.llm.retired==[archive.cycle_id]
        assert not archive.path.exists()
    asyncio.run(run())


def test_start_returns_starting_without_waiting_on_observation_handshake(tmp_path):
    async def run():
        runtime,episode=owner();service=ScreenObservationService(runtime,tmp_path);entered=asyncio.Event();release=asyncio.Event()
        class Slow(PushTransport):
            async def open(self,identity):
                entered.set();await release.wait();return await super().open(identity)
        try:
            with patch.dict("os.environ",{"VOICE_PROCESS_HOST":"fixture"}),patch(
                "voice_terminal.screen_observation.service.NativeObservationTransport",side_effect=lambda *a:Slow()):
                result=await service.control(episode,"start")
                assert result["state"]=="starting" and service.cycle is None
                await entered.wait();assert not service.task.done()
                release.set();await service.task
                assert service.status()["state"]=="running"
        finally:release.set();await service.close()
    asyncio.run(run())
