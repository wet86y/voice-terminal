import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from tests import test_product_api as product_support
from tests.test_observation_coordinator import material, Transport
from voice_terminal.screen_observation.coordinator import ObservationCycle
from voice_terminal.agent.decision_envelope import Action
from tests.test_observation_main_voice_requests import main_voice


@pytest.fixture
def harness():
    instance = product_support.ProductApiTests()
    instance.setUp()
    try:
        yield instance
    finally:
        instance.tearDown()


def test_dsh_queries_share_archive_and_originals_then_reject_retired_cycle(harness):
    async def run():
        runtime = harness.runtime
        identity = runtime.conversation.conversation_id
        cycle = ObservationCycle(harness.root, Transport(), runtime.history.secondary_mailbox,
                                 device_id="local", cycle_id="cycle")
        cycle.voice_session_id = identity
        cycle.archive.add_batch([material(1)])
        service = runtime.history.screen_observation
        service.cycle = cycle
        runtime.history.commit_input("turn", "完整交互原文")
        session = SimpleNamespace(voice_session_id=identity, dsh_session_id="dsh-fixture", epoch=1, activation_id="fixture-active",
                                  prepare_callback_binding=AsyncMock())
        base = {"protocol_version": "2.0", "request_id": "fixture-request", "voice_session_id": identity,
                "dsh_session_id": "dsh-fixture", "epoch": 1, "activation_id": "fixture-active"}
        with patch.object(runtime.dsh.bridge_hub, "authorize", return_value=True), patch.object(
                runtime.dsh.bridge_hub, "resolve", return_value=session):
            state = await harness._request("POST", "/api/internal/dsh-bridge/observation.state", json=base)
            assert state.status_code == 200 and state.json()["cycle_id"] == "cycle"
            service.record_point(at="1970-01-01T00:00:01+00:00", focus="留意构建结果")
            shared_point = await harness._request("POST", "/api/internal/dsh-bridge/observation.query", json={**base,
                "query": "observation_point", "parameters": {"operation": "set", "point_key": "default",
                    "at": "1970-01-01T00:00:01+00:00", "focus": "留意构建结果"}})
            assert shared_point.status_code == 200
            stale_point = await harness._request("POST", "/api/internal/dsh-bridge/observation.query", json={**base,
                "activation_id": "ended-activation", "query": "observation_point",
                "parameters": {"operation": "clear", "point_key": "", "at": "", "focus": ""}})
            assert stale_point.status_code == 409
            assert service.status()['attention_points'][0]['focus'] == '留意构建结果'
            assert shared_point.json()['query_result']['changed'] is False
            point = await harness._request("POST", "/api/internal/dsh-bridge/observation.state", json=base)
            assert point.json()["attention_points"][0]["focus"] == "留意构建结果"
            assert point.json()["attention_points"][0]["reference"]["asset_id"] == "1"
            query = await harness._request("POST", "/api/internal/dsh-bridge/observation.query", json={**base,
                "query": "observation", "parameters": {"at": "1970-01-01T00:00:20+00:00"}})
            assert query.status_code == 200
            assert query.json()["query_result"]["assets"][0]["asset_id"] == "1"
            image = await harness._request("POST", "/api/internal/dsh-bridge/observation.asset", json={**base,
                "cycle_id": "cycle", "asset_id": "1"})
            assert image.status_code == 200 and image.content == material(1)[1]
            original = await harness._request("POST", "/api/internal/dsh-bridge/observation.query", json={**base,
                "query": "interaction", "parameters": {}})
            assert original.status_code == 200
            assert original.json()["query_result"]["items"][0]["text"] == "完整交互原文"
            assert cycle.consumed_through == 0 and cycle.received_through == 0
            pin_body = {**base, "cycle_id": "cycle", "asset_ids": ["1"], 'budget_owner': 'a' * 32}
            pinned = await harness._request("POST", "/api/internal/dsh-bridge/observation.pin", json=pin_body)
            assert pinned.status_code == 200
            token = pinned.json()["lease_id"]
            assert pinned.json()['dsh_budget_bytes'] > len(material(1)[1])
            duplicate = await harness._request("POST", "/api/internal/dsh-bridge/observation.pin", json=pin_body)
            assert duplicate.json()["lease_id"] == token
            cycle.invalidate()
            expired = await harness._request("POST", "/api/internal/dsh-bridge/observation.asset", json={**base,
                "cycle_id": "cycle", "asset_id": "1"})
            assert expired.status_code == 409
            retained = await harness._request("POST", "/api/internal/dsh-bridge/observation.asset", json={**base,
                "cycle_id": "cycle", "asset_id": "1", "lease_id": token})
            assert retained.status_code == 200 and retained.content == material(1)[1]
            late_pin = await harness._request("POST", "/api/internal/dsh-bridge/observation.pin", json={**pin_body,
                "request_id": "after-cycle"})
            assert late_pin.status_code == 409
            released = await harness._request("POST", "/api/internal/dsh-bridge/observation.release", json={**base,
                "lease_id": token})
            assert released.status_code == 200
            gone = await harness._request("POST", "/api/internal/dsh-bridge/observation.asset", json={**base,
                "asset_id": "1", "lease_id": token})
            assert gone.status_code == 409
            state = await harness._request("POST", "/api/internal/dsh-bridge/observation.state", json=base)
            assert state.json()["cycle_id"] is None
            assert "attention_points" not in state.json()
        await service.close()
    asyncio.run(run())


def test_observation_internal_query_requires_authenticated_binding(harness):
    async def run():
        response = await harness._request("POST", "/api/internal/dsh-bridge/observation.query",
            json={"query": "observation", "parameters": {"at": "2026-11-22T10:00:00+08:00"}})
        assert response.status_code == 401
    asyncio.run(run())


@pytest.mark.parametrize("operation", ["state", "control", "query", "pin", "release", "asset"])
def test_every_observation_callback_enforces_transport_and_binding_before_business(harness, operation):
    async def run():
        hub = harness.runtime.dsh.bridge_hub
        identity = harness.runtime.conversation.conversation_id
        session = SimpleNamespace(voice_session_id=identity, dsh_session_id="binding-a", epoch=1,
                                  prepare_callback_binding=AsyncMock())
        hub.register(session)
        path = "/api/internal/dsh-bridge/observation." + operation
        base = {"protocol_version": "2.0", "request_id": "boundary-test",
                "voice_session_id": identity, "dsh_session_id": "binding-a", "epoch": 1}
        auth = {"authorization": "Bearer " + hub._token}
        unauthorized = await harness._request("POST", path, json=base)
        assert unauthorized.status_code == 401
        wrong_type = await harness._request("POST", path, content="{}", headers=auth)
        assert wrong_type.status_code == 415
        malformed = await harness._request("POST", path, content="{", headers={**auth, "content-type": "application/json"})
        assert malformed.status_code == 400
        for patch_body, status in (({"protocol_version": "1.0"}, 409),
                                   ({"voice_session_id": "missing"}, 404),
                                   ({"dsh_session_id": "other-binding"}, 409),
                                   ({"epoch": 2}, 409)):
            response = await harness._request("POST", path, json={**base, **patch_body}, headers=auth)
            assert response.status_code == status, (operation, patch_body, response.text)
        assert harness.runtime.history.screen_observation.cycle is None
        hub.unregister(session)
    asyncio.run(run())


def test_full_archive_resume_returns_explained_conflict_and_preserves_cycle(harness):
    async def run():
        service = harness.runtime.history.screen_observation
        cycle = ObservationCycle(harness.root, Transport(), harness.runtime.history.secondary_mailbox,
                                 device_id='local', cycle_id='cycle')
        cycle.voice_session_id = harness.runtime.conversation.conversation_id
        service.cycle = cycle
        cycle.archive.add_batch([material(1)])
        cycle.storage_full = True
        response = await harness._request('POST', '/api/v1/product/screen-observation/control',
                                          json={'operation': 'resume'})
        assert response.status_code == 409
        assert '预算已满' in response.json()['detail']
        assert not cycle.closed and cycle.query(at=1)['assets'][0]['asset_id'] == '1'
        await service.close()
    asyncio.run(run())


@pytest.mark.parametrize("operation", [[], {}, None, True, "start"])
def test_capture_controls_reject_invalid_operations_without_server_error(harness, operation):
    async def run():
        response = await harness._request("POST", "/api/v1/product/screen-observation/control",
                                          json={"operation": operation})
        assert response.status_code == 422
        assert harness.runtime.history.screen_observation.cycle is None
    asyncio.run(run())


def test_observation_settings_are_fixed_and_legacy_write_api_is_removed(harness):
    from voice_terminal.server.product import ProductSettingsStore, apply_settings_to_config
    from voice_terminal.config import AppConfig
    import json

    fixed = {'enabled': True, 'memory_window_seconds': 600,
             'memory_limit_mib': 50, 'archive_limit_mib': 1024}
    legacy = {'screen_observation': {'enabled': False, 'memory_window_seconds': 300,
                                   'memory_limit_mib': 32, 'archive_limit_mib': 2048}}
    path = harness.root / 'legacy-observation-settings.json'
    path.write_text(json.dumps(legacy), encoding='utf-8')
    store = ProductSettingsStore(path=path, config=harness.runtime.config)
    assert store.settings_only()['screen_observation'] == fixed
    assert vars(store.effective_config().screen_observation) == fixed
    assert vars(apply_settings_to_config(harness.runtime.config, legacy).screen_observation) == fixed
    assert vars(AppConfig.from_mapping(legacy).screen_observation) == fixed

    async def run():
        response = await harness._request('PUT', '/api/v1/product/settings/screen-observation',
                                          json={'enabled': False})
        assert response.status_code == 404
        current = await harness._request('GET', '/api/v1/product/snapshot')
        assert current.json()['settings']['screen_observation'] == fixed
    asyncio.run(run())


def test_voice_dsh_and_settings_share_one_cycle_and_query_contract(harness):
    async def run():
        runtime = harness.runtime
        identity = runtime.conversation.conversation_id
        service = runtime.history.screen_observation
        transport = Transport()
        cycle = ObservationCycle(harness.root, transport, runtime.history.secondary_mailbox,
                                 device_id="local", cycle_id="shared-cycle")
        cycle.voice_session_id = identity
        service.cycle = cycle
        row, pixels = material(1)
        row["cycle_id"] = cycle.cycle_id
        cycle.archive.add(row, pixels)
        session = SimpleNamespace(voice_session_id=identity, dsh_session_id="dsh-fixture", epoch=1,
                                  prepare_callback_binding=AsyncMock())
        base = {"protocol_version": "2.0", "request_id": "shared-request", "voice_session_id": identity,
                "dsh_session_id": "dsh-fixture", "epoch": 1}
        voice, _ = main_voice(runtime.llm, runtime.history)
        voice.episode_id = identity
        voice._wake = Mock()
        parameters = {"at": "1970-01-01T00:00:01+00:00", "start": "", "end": "", "offset": 0, "limit": 8}
        try:
            await cycle.start()
            with patch.object(runtime.dsh.bridge_hub, "authorize", return_value=True), patch.object(
                    runtime.dsh.bridge_hub, "resolve", return_value=session):
                response = await harness._request("POST", "/api/internal/dsh-bridge/observation.query",
                    json={**base, "query": "observation", "parameters": parameters})
                assert response.status_code == 200
                assert not service._recalls
                await voice._execute_observation_query((identity, "voice-query"), Action("recall_observation", parameters))
                event = next(entry for entry in runtime.history.entries
                    if entry.kind == "event" and entry.content.get("tool") == "recall_observation")
                queried = response.json()["query_result"]
                assert event.content["result"] == {"cycle_id": queried["cycle_id"],
                    "next_offset": queried["next_offset"], "assets": [
                        {"asset_id": asset['asset_id'], **{key: __import__('voice_terminal.screen_observation.attention', fromlist=['full_time']).full_time(asset[key])
                            for key in ('from', 'to')}} for asset in queried["assets"]]}
                assert "audio_transcripts" not in event.content["result"]
                assert len(service._recalls) == 1
                assert cycle.consumed_through == cycle.received_through == 0

                # 暂停和恢复均由共享服务处理，不重新创建周期，也不消费图片。
                for operation in ("pause", "resume"):
                    response = await harness._request("POST", "/api/v1/product/screen-observation/control",
                                                      json={"operation": operation})
                    assert response.status_code == 200
                    assert response.json()["screen_observation"] == service.status()
                    assert response.json()["screen_observation"]["cycle_id"] == cycle.cycle_id
                assert [operation for operation, _ in transport.calls] == ["pause", "resume"]

                # 旧会话绑定不能读取新周期；拒绝后当前周期仍保持有效。
                cycle.voice_session_id = "next-voice-session"
                runtime.conversation.conversation_id = "next-voice-session"
                response = await harness._request("POST", "/api/internal/dsh-bridge/observation.query",
                    json={**base, "query": "observation", "parameters": parameters})
                assert response.status_code == 422 and not cycle.closed
                await voice._execute_observation_query((identity, "old-voice-query"), Action("recall_observation", parameters))
                assert "error" in runtime.history.entries[-1].content["result"]
                await voice._execute_observation_query((identity, "old-point"), Action("record_observation_point",
                    {"operation": "set", "point_key": "旧会话", "at": "", "focus": "不能写入新周期"}))
                assert "error" in runtime.history.entries[-1].content["result"]
                assert not service._attention_points
                assert service.active_cycle("next-voice-session") is cycle
        finally:
            await service.close()
    asyncio.run(run())

def test_window_companion_callback_requires_current_activation_and_explicit_target(harness):
    async def run():
        runtime = harness.runtime
        identity = runtime.conversation.conversation_id
        episode = SimpleNamespace(episode_id=identity)
        session = SimpleNamespace(voice_session_id=identity, dsh_session_id="fixture", epoch=1,
                                  activation_id="active", prepare_callback_binding=AsyncMock())
        base = {"protocol_version": "2.0", "voice_session_id": identity, "dsh_session_id": "fixture",
                "epoch": 1, "activation_id": "active", "operation": "start"}
        route = {"device_id": "local", "connection_generation": 1, "executor_generation": 1}
        window = {"window_id": 12, "process_id": 22, "class_name": "Fixture"}
        path = "/api/internal/dsh-bridge/observation.control"
        control = AsyncMock(return_value={"state": "running", "requested": True, "window": window})
        with patch.object(runtime, "controller", SimpleNamespace(episode=episode)), patch.object(
                runtime.dsh.bridge_hub, "authorize", return_value=True), patch.object(
                runtime.dsh.bridge_hub, "resolve", return_value=session), patch.object(
                runtime.history.screen_observation, "control", control):
            assert (await harness._request("POST", path, json=base)).status_code == 422
            assert (await harness._request("POST", path, json={**base, "activation_id": "old"})).status_code == 409
            result = await harness._request("POST", path, json={**base, "window": window, "route": route})
            assert result.status_code == 200 and result.json()["companion"]["scope"] == "指定窗口"
            control.assert_awaited_once_with(episode, "start", window=window, route=route)
            control.return_value = {"state": "running", "requested": True}
            result = await harness._request("POST", path, json={**base, "target": "desktop"})
            assert result.status_code == 200 and result.json()["companion"]["scope"] == "桌面"
            control.assert_awaited_with(episode, "start", target="desktop")
            assert (await harness._request("POST", path, json={**base, "target": "desktop", "window": window})).status_code == 422
    asyncio.run(run())
