"""本轮协议修订的正式入口组合回归；复用隔离产品实例及原鉴权。"""
import asyncio

import pytest

from tests.test_device_business_channels import context
from tests.test_dsh_bridge import FakeClient, FakeContext
from voice_terminal.dsh.bridge import DshMappingStore, DshShadowAgentSession


def scheduled(context):
    events = []

    async def publish(values):
        events.extend(values)

    client = FakeClient()
    session = DshShadowAgentSession(client=client, mapping_store=DshMappingStore(context.root / "http-map.json"),
        context_source=FakeContext(), voice_session_id="voice-http", workspace=context.root, production_sink=publish)
    session.dsh_session_id = "dsh-http"
    session.last_applied_revision = 2
    hub = context.runtime.dsh.bridge_hub
    hub.register(session)
    headers = {"authorization": f"Bearer {hub._token}"}
    body = {"protocol_version": "2.0", "voice_session_id": session.voice_session_id,
        "dsh_session_id": session.dsh_session_id, "epoch": session.epoch, "context_revision": 2,
        "activation_id": "schedule-http", "run_origin": "schedule", "request_id": "http-result",
        "event_id": "http-final", "event": {"type": "result", "text": "正式 HTTP 定时结果"}}
    return session, client, events, headers, body


def test_scheduled_result_authentication_binding_and_strict_dispatch_through_http(context):
    async def run():
        session, client, events, headers, body = scheduled(context)
        try:
            path = "/api/internal/dsh-bridge/shadow.event"
            denied = await context._request("POST", path, json=body)
            assert denied.status_code == 401 and events == [] and session.activation_id is None
            accepted = await context._request("POST", path, json=body, headers=headers)
            assert accepted.status_code == 200 and accepted.json()["result"] == "accepted", accepted.text
            assert len(events) == 1 and events[0].text == body["event"]["text"]
            assert session.activation_id is None and session._run_seq == 1
            duplicate = await context._request("POST", path, json=body, headers=headers)
            assert duplicate.status_code == 200 and duplicate.json()["result"] == "duplicate"
            assert len(events) == 1
            late = {key: value for key, value in body.items() if key not in {"event_id", "event"}}
            late.update(request_id="late-start", action_seq=1, state="running")
            response = await context._request("POST", "/api/internal/dsh-bridge/shadow.activity", json=late, headers=headers)
            assert response.status_code == 409 and session.activation_id is None and session._run_seq == 1
            assert client.calls == []  # 正式结果不反查同一插件的状态。
        finally:
            context.runtime.dsh.bridge_hub.unregister(session)
            await session.close()
    asyncio.run(run())


@pytest.mark.parametrize("change", [
    {"protocol_version": "1.0"}, {"voice_session_id": "other"}, {"dsh_session_id": "other"},
    {"epoch": 0}, {"context_revision": 1}, {"run_origin": "voice"}, {"extra": "unknown"},
    {"event": {"type": "result", "text": "invalid", "extra": True}},
])
def test_scheduled_http_callback_rejects_foreign_or_malformed_envelopes(context, change):
    async def run():
        session, _, events, headers, body = scheduled(context)
        try:
            response = await context._request("POST", "/api/internal/dsh-bridge/shadow.event",
                                              json={**body, **change}, headers=headers)
            assert response.status_code >= 400, response.text
            assert events == []
        finally:
            context.runtime.dsh.bridge_hub.unregister(session)
            await session.close()
    asyncio.run(run())


@pytest.mark.parametrize("state", ["retired", "active"])
def test_scheduled_http_callback_cannot_take_over_a_retired_or_active_binding(context, state):
    async def run():
        session, _, events, headers, body = scheduled(context)
        try:
            if state == "retired":
                session._retired = True
            else:
                session.activation_id = "another-active-run"
            previous = session.activation_id
            response = await context._request("POST", "/api/internal/dsh-bridge/shadow.event", json=body, headers=headers)
            assert response.status_code == 409 and events == [] and session.activation_id == previous
        finally:
            context.runtime.dsh.bridge_hub.unregister(session)
            await session.close()
    asyncio.run(run())


def test_formal_approval_http_is_independent_of_the_display_watermark(context):
    async def run():
        session, client, _, headers, body = scheduled(context)
        base = {key: value for key, value in body.items() if key not in {"event_id", "event"}}
        path = "/api/internal/dsh-bridge/shadow.activity"
        try:
            display = await context._request("POST", path, json={**base, "action_seq": 90, "state": "running"}, headers=headers)
            assert display.status_code == 200, display.text
            approval = {**base, "request_id": "http-approval", "action_seq": 1, "activity": {
                "stream": "approval", "phase": "started", "item_id": "approval-http", "approval_id": "http-request",
                "tool_name": "device_file", "text": "读取本次隔离测试文件", "voice_eligible": False}}
            response = await context._request("POST", path, json=approval, headers=headers)
            assert response.status_code == 200, response.text
            assert session.snapshot()["pending_approval_ids"] == ["http-request"]
            await session.decide_approval("http-request", "rejected", session._run_seq)
            assert session.snapshot()["pending_approval_ids"] == []
            repeat = await context._request("POST", path, json=approval, headers=headers)
            assert repeat.status_code == 409 and repeat.json()["result"] == "stale", repeat.text
            assert session.snapshot()["pending_approval_ids"] == []
            assert not any(operation == "session.state" for operation, _ in client.calls)
        finally:
            context.runtime.dsh.bridge_hub.unregister(session)
            await session.close()
    asyncio.run(run())
