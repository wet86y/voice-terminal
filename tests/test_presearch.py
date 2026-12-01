"""独立研究模块的语音接入契约，不调用在线模型。"""
from types import SimpleNamespace
import asyncio
import json

import pytest

from voice_terminal.agent.episode import AgentEpisodeRuntime
from voice_terminal.agent.shadow_registry import VoiceShadowRegistry
from voice_terminal.session.contracts import ToolExchange
from voice_terminal.shadow_agent.context import ShadowContextProjector
from voice_terminal.shadow_agent.contracts import ShadowContextFrame, ShadowContextSnapshot
from voice_terminal.dsh.bridge import DshBridgeClient, DshBridgeError
from voice_terminal.session.reference_materials import ReferenceMaterials
from voice_terminal.session.context import LLMContextProjector, CurrentInput


class ResearchPort:
    def __init__(self):
        from voice_terminal.session.reference_materials import ReferenceMaterials
        self.reference_materials = ReferenceMaterials()
        self.research_catalog = {"enabled": False, "cards": []}

    async def start_reference_materials(self):
        from voice_terminal.dsh.bridge import DshShadowAgentSession
        DshShadowAgentSession.accept_research_catalog(self, await self.research("catalog"))


@pytest.mark.asyncio
async def test_research_producer_opens_existing_binding_once_without_health_or_catalog_queries(tmp_path):
    from voice_terminal.dsh.bridge import DshShadowAgentSession, DshMappingStore
    from tests.test_dsh_bridge import FakeClient, FakeContext
    client = FakeClient()
    port = DshShadowAgentSession(client=client, mapping_store=DshMappingStore(tmp_path / 'binding.json'),
        context_source=FakeContext(), voice_session_id='voice', workspace=tmp_path)
    registry = VoiceShadowRegistry(available=True, research_port=port)
    registry.begin_turn('first')
    task = registry._research_task
    await task
    registry.begin_turn('second')
    assert registry._research_task is task and port._opened
    assert [operation for operation, _ in client.calls] == ['session.open']
    assert registry.reference_materials is port.reference_materials
    registry.close()


@pytest.mark.asyncio
async def test_frozen_read_action_and_dynamic_disabled_catalog():
    class Port(ResearchPort):
        async def research(self, operation, **values):
            return {"enabled": True, "cards": [{"id": "card", "title": "资料", "summary": "自包含结论", "revision": 1, "has_body": True}]}

    registry = VoiceShadowRegistry(available=True, research_port=Port())
    frozen = registry.action_definitions()
    assert registry.service_status("read_research_card") == "DISABLED"
    await registry.research_port.start_reference_materials()
    assert registry.service_status("read_research_card") == "READY"
    assert registry.action_definitions() == frozen
    definition = next(row for row in frozen if row["name"] == "read_research_card")
    assert definition["parameters"]["properties"]["limit"]["maximum"] == 2500
    assert not any(row["name"].startswith("research_tasks") for row in frozen)


def test_reference_materials_require_summary_without_budget_or_consumption():
    slot = ReferenceMaterials()
    card = {"id": "card", "title": "资料", "summary": "完整摘要" * 3000, "revision": 1, "has_body": True}
    assert slot.replace("research_card", [card], read_action="read_research_card")
    frozen = slot.snapshot()
    assert frozen["items"][0]["summary"] == card["summary"]
    with pytest.raises(ValueError, match="摘要"):
        slot.replace("research_card", [{**card, "summary": " "}], read_action="read_research_card")
    assert slot.snapshot() == frozen, "无效发布不能清空或部分覆盖已有资料"
    frozen["items"].clear()
    assert len(slot.snapshot()["items"]) == 1, "读取消费不移除资料"
    assert not slot.replace("research_card", [card], read_action="read_research_card")
    assert slot.replace("research_card", [{**card, "summary": "更新结论", "revision": 2}], read_action="read_research_card")
    assert slot.snapshot()["items"][0]["summary"] == "更新结论", "数量相同也要更新内容"
    assert slot.replace("research_card", [{**card, "id": "replacement"}], read_action="read_research_card")
    assert slot.snapshot()["items"][0]["id"] == "replacement"


@pytest.mark.asyncio
async def test_reference_projection_repeats_full_snapshot_and_preserves_it_on_transport_failure():
    class Port(ResearchPort):
        fail = False

        async def research(self, operation, **values):
            if self.fail:
                raise OSError("连接暂不可用")
            return {"enabled": True, "cards": [
                {"id": str(i), "title": "资料", "summary": f"结论{i}", "revision": 1, "has_body": i != 0}
                for i in range(9)
            ]}

    port = Port()
    registry = VoiceShadowRegistry(available=True, research_port=port)
    await registry.research_port.start_reference_materials()
    snapshot = registry.reference_materials.snapshot()
    assert len(snapshot["items"]) == 9, "资料槽不另设数量或可见性限制"
    for _ in range(2):
        rendered = LLMContextProjector.runtime_tail(current=CurrentInput(), speak_state={},
                                                   reference_materials=registry.reference_materials.snapshot())
        packet = json.loads(rendered.removeprefix("当前轮运行状态："))
        assert packet["reference_materials"] == snapshot
    port.fail = True
    with pytest.raises(OSError):
        await registry.research_port.start_reference_materials()
    assert registry.service_status("read_research_card") == "READY"
    assert registry.reference_materials.snapshot() == snapshot


@pytest.mark.asyncio
async def test_read_result_committed_once_and_only_original_turn_wakes():
    committed, wakes = [], []

    async def read(arguments, request_id):
        return {"id": arguments["id"], "body": "已核查资料", "revision": 1, "next_offset": None}

    runtime = SimpleNamespace(closed=False, input_scope_closed=False, episode_id="voice", last_turn_id="turn",
        registry=SimpleNamespace(read_research=read), ledger=SimpleNamespace(commit_tool=committed.append),
        _wake=lambda kind, **values: wakes.append((kind, values)))
    arguments = {"id": "card", "revision": 1, "offset": 0, "limit": 2000}
    await AgentEpisodeRuntime._read_research_card(runtime, ("voice", "request"), "turn", arguments)
    await AgentEpisodeRuntime._read_research_card(runtime, ("voice", "request"), "turn", arguments)
    assert len(committed) == len(wakes) == 1
    assert isinstance(committed[0], ToolExchange)
    assert committed[0].request_id == "request"
    assert committed[0].source == "external_untrusted"
    runtime.last_turn_id = "newer"
    await AgentEpisodeRuntime._read_research_card(runtime, ("voice", "request2"), "turn", {**arguments, "offset": 2})
    assert len(committed) == 2
    assert len(wakes) == 1


@pytest.mark.asyncio
async def test_late_read_cannot_enter_reset_context():
    committed = []
    runtime = SimpleNamespace(closed=False, input_scope_closed=False, episode_id="voice", last_turn_id="turn",
        ledger=SimpleNamespace(commit_tool=committed.append), _wake=lambda *_args, **_values: pytest.fail("迟到结果不能唤醒"))

    async def read(_arguments, _request_id):
        runtime.episode_id = "new-voice"
        return {"body": "旧资料"}

    runtime.registry = SimpleNamespace(read_research=read)
    await AgentEpisodeRuntime._read_research_card(runtime, ("voice", "request"), "turn",
        {"id": "card", "revision": 1, "offset": 0, "limit": 2000})
    assert committed == []


@pytest.mark.asyncio
async def test_read_waits_for_result_and_failed_logical_read_can_be_retried():
    committed, wakes = [], []
    ready, started = asyncio.Event(), asyncio.Event()
    attempts = 0

    async def read(_arguments, _request_id):
        nonlocal attempts
        attempts += 1
        started.set()
        await ready.wait()
        if attempts == 1:
            raise OSError("临时读取失败")
        return {"body": "正文", "revision": 1}

    runtime = SimpleNamespace(closed=False, input_scope_closed=False, episode_id="voice", last_turn_id="turn",
        registry=SimpleNamespace(read_research=read), ledger=SimpleNamespace(commit_tool=committed.append),
        _wake=lambda kind, **values: wakes.append((kind, values)))
    arguments = {"id": "card", "revision": 1, "offset": 0, "limit": 2000}
    first = asyncio.create_task(AgentEpisodeRuntime._read_research_card(runtime, ("voice", "request"), "turn", arguments))
    await started.wait()
    assert committed == wakes == []
    ready.set()
    await first
    assert committed[0].result == {"error": "临时读取失败"}
    await AgentEpisodeRuntime._read_research_card(runtime, ("voice", "request"), "turn", arguments)
    assert len(committed) == len(wakes) == attempts == 1
    await AgentEpisodeRuntime._read_research_card(runtime, ("voice", "retry-request"), "turn", arguments)
    assert len(committed) == len(wakes) == attempts == 2
    assert committed[-1].result["body"] == "正文"


@pytest.mark.asyncio
async def test_read_from_secondary_assessment_wakes_original_user_but_stopped_scope_does_not():
    committed, wakes = [], []
    listening = SimpleNamespace(scope="scope-a")
    runtime = SimpleNamespace(closed=False, input_scope_closed=False, episode_id="voice", last_turn_id="user-turn",
        _system_check_turn_ids={"system-check"}, listening=listening,
        ledger=SimpleNamespace(commit_tool=committed.append), _wake=lambda kind, **values: wakes.append((kind, values)))

    async def read(_arguments, request_id):
        if request_id.endswith("stopped"):
            listening.scope = "scope-after-reopen"
        return {"body": "正文"}

    runtime.registry = SimpleNamespace(read_research=read)
    arguments = {"id": "card", "revision": 1, "offset": 0, "limit": 2000}
    await AgentEpisodeRuntime._read_research_card(runtime, ("voice", "secondary"), "system-check", arguments)
    assert wakes == [("RESEARCH_CARD_READY", {"turn_id": "user-turn"})]
    await AgentEpisodeRuntime._read_research_card(runtime, ("voice", "stopped"), "user-turn", arguments)
    assert len(committed) == len(wakes) == 1
    await AgentEpisodeRuntime._read_research_card(runtime, ("voice", "late-start"), "user-turn", arguments,
                                                input_scope="scope-a")
    assert len(committed) == len(wakes) == 1, "异步阅读尚未开始时也要核对发起请求冻结的作用域"


def test_monitor_snapshot_bypasses_root_visibility_gate():
    class Ledger:
        shadow_input_revision = 1
        shadow_context_epoch = 1

        def shadow_context_snapshot(self):
            return ShadowContextSnapshot(epoch=1, revision=self.shadow_input_revision,
                frames=tuple(ShadowContextFrame(i, "user", "transcript", f"事实{i}")
                             for i in range(1, self.shadow_input_revision + 1)))

    ledger = Ledger()
    projector = ShadowContextProjector(ledger)
    projector.set_gate_enabled(True)
    ledger.shadow_input_revision = 3
    assert projector.shadow_context_snapshot().revision == 1
    fresh = projector.research_context_snapshot()
    assert fresh.revision == 3
    assert [frame.content for frame in fresh.frames[1:]] == ["事实1", "事实2", "事实3"]


def test_monitor_and_root_share_committed_semantic_source_and_current_environment():
    from voice_terminal.dsh.bridge import DshShadowAgentSession
    from voice_terminal.session.ledger import SessionLedger

    ledger = SessionLedger()
    ledger.commit_input('turn-first', '核查官方接口')
    projector = ShadowContextProjector(ledger, user_profile='旧资料')
    projector.set_gate_enabled(True)
    visible = projector.shadow_context_snapshot()
    ledger.update_input_refinement('turn-first', '核查官方接口是否支持联网')
    ledger.commit_input('turn-second', '保留新的限定条件')
    projector.set_product_context('', [])
    committed = ledger.shadow_context_snapshot()
    monitor = projector.research_context_snapshot()
    assert projector.shadow_context_snapshot().revision == visible.revision
    assert monitor.frames[1:] == committed.frames, '监控复用根代理的同一事实生产者，保留尚未侧载的精修及新条件'
    assert monitor.frames[0].content['user_profile'] == ''
    assert any(frame.kind == 'asr_refinement' for frame in monitor.frames)
    port = SimpleNamespace(context_source=projector)
    response = DshShadowAgentSession.research_context(port)
    assert response['epoch'] == monitor.epoch and response['revision'] == committed.revision
    assert [frame['kind'] for frame in response['frames']] == [frame.kind for frame in monitor.frames]


def test_research_transport_uses_independent_formal_route(monkeypatch):
    received = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _limit):
            return b'{"protocol_version":"2.0","result":"accepted"}'

    def open_request(request, **_kwargs):
        received.append(request)
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", open_request)
    client = DshBridgeClient(origin="http://127.0.0.1:12345", token="x" * 32)
    client._request_sync("POST", "presearch.operation", {"input": {"action": "read", "id": "card"}})
    client._request_sync("POST", "session.state", {})
    assert received[0].full_url.endswith("/api/voice-terminal-presearch/v1/operation")
    assert received[1].full_url.endswith("/api/voice-terminal-shadow/v1/session.state")
    assert received[0].get_header("Authorization") == "Bearer " + "x" * 32


def test_research_transport_keeps_http_rejection_status(monkeypatch):
    import io
    from urllib.error import HTTPError

    def reject(request, **_kwargs):
        raise HTTPError(request.full_url, 422, "Unprocessable Entity", {},
                        io.BytesIO('{"protocol_version":"2.0","result":"conflict","message":"卡片修订冲突"}'.encode()))

    monkeypatch.setattr("urllib.request.urlopen", reject)
    client = DshBridgeClient(origin="http://127.0.0.1:12345", token="x" * 32)
    with pytest.raises(DshBridgeError, match="卡片修订冲突") as failure:
        client._request_sync("POST", "presearch.operation", {"input": {"action": "update"}})
    assert failure.value.status_code == 422


@pytest.mark.asyncio
async def test_research_public_route_does_not_turn_rejections_into_success(tmp_path):
    import httpx
    from voice_terminal.config import AppConfig
    from voice_terminal.server.websocket import SessionRuntime, create_app

    runtime = SessionRuntime(AppConfig(), runtime_data_dir=tmp_path / "data")
    result = "accepted"

    async def call(_operation, _payload):
        if result == "conflict":
            error = DshBridgeError("卡片修订冲突，请重新读取。")
            error.status_code = 422
            raise error
        if result == "unavailable":
            raise DshBridgeError("内部传输断开", transport=True)
        return {"protocol_version": "2.0", "result": "accepted", "value": {"cards": []}}

    runtime.dsh.bridge.call = call
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(runtime)), base_url="http://test") as client:
            route = "/api/v1/research/operation"
            assert (await client.post(route, json={})).status_code == 200
            result = "conflict"
            rejected = await client.post(route, json={})
            assert rejected.status_code == 422
            assert "修订冲突" in rejected.json()["detail"]
            result = "unavailable"
            assert (await client.post(route, json={})).status_code == 503
    finally:
        await runtime.close_background_services()
        await runtime.dsh.close()


@pytest.mark.asyncio
async def test_research_catalog_callback_is_passive_atomic_and_bound_to_current_session(tmp_path):
    import httpx
    from types import MethodType
    from unittest.mock import AsyncMock
    from voice_terminal.config import AppConfig
    from voice_terminal.dsh.bridge import DshShadowAgentSession
    from voice_terminal.server.websocket import SessionRuntime, create_app
    runtime = SessionRuntime(AppConfig(), runtime_data_dir=tmp_path / 'data')
    port = ResearchPort()
    port.voice_session_id, port.dsh_session_id, port.epoch = 'voice', 'root', 1
    port.prepare_callback_binding = AsyncMock()
    port.accept_research_catalog = MethodType(DshShadowAgentSession.accept_research_catalog, port)
    hub = runtime.dsh.bridge_hub
    hub.register(port)
    registry = VoiceShadowRegistry(available=True, research_port=port)
    body = {'protocol_version': '2.0', 'request_id': 'publish', 'voice_session_id': 'voice', 'dsh_session_id': 'root', 'epoch': 1,
            'catalog': {'enabled': True, 'cards': [{'id': 'card', 'title': '资料', 'summary': '结论', 'revision': 1, 'has_body': True}]}}
    route = '/api/internal/dsh-bridge/research.catalog.publish'
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(runtime)), base_url='http://test') as client:
            assert (await client.post(route, json=body)).status_code == 401
            headers = {'authorization': 'Bearer ' + hub._token}
            assert (await client.post(route, json=body, headers=headers)).status_code == 200
            before = registry.reference_materials.snapshot()
            assert before['items'][0]['summary'] == '结论' and registry.service_status('read_research_card') == 'READY'
            assert not runtime.history.entries and not runtime.history.secondary_mailbox.snapshot()
            invalid = {**body, 'catalog': {'enabled': True, 'cards': [{**body['catalog']['cards'][0], 'summary': ''}]}}
            assert (await client.post(route, json=invalid, headers=headers)).status_code == 422
            assert registry.reference_materials.snapshot() == before
            assert (await client.post(route, json={**body, 'epoch': 0}, headers=headers)).status_code == 409
            assert registry.reference_materials.snapshot() == before
            disabled = {**body, 'catalog': {'enabled': False, 'cards': []}}
            assert (await client.post(route, json=disabled, headers=headers)).status_code == 200
            assert registry.reference_materials.snapshot() == {'items': []}
            assert registry.service_status('read_research_card') == 'DISABLED'
    finally:
        hub.unregister(port)
        await runtime.close_background_services()
        await runtime.dsh.close()
