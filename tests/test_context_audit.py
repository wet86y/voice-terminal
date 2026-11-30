"""上下文审计后台留档、消费版本隔离及关闭诊断时的工作边界。"""
import logging
import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from voice_terminal.agent import context_audit
from voice_terminal.providers.deepseek import DeepSeekClient
from voice_terminal.session.context_frames import ContextFrame, ContextLane


def test_slow_context_archive_does_not_delay_model_or_capture_later_request(monkeypatch, audit_writer):
    from tests.test_json_schema_shadow import _runtime
    from voice_terminal.logging_setup import flush_audit_logs

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = context_audit.build_context_snapshot

    def blocked(*args, **kwargs):
        entered.set()
        try:
            release.wait(5)
            return original(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(context_audit, "build_context_snapshot", blocked)

    async def scenario():
        calls = []

        class Provider:
            supports_decision_schema = True
            transport = "responses"

            def stream_events(self, messages, **kwargs):
                async def stream():
                    calls.append(messages)
                    yield {"type": "content", "text": '{"speak":{"state":"wait","controls":[],"text":""},"actions":[]}'}
                    yield {"type": "finish", "reason": "completed"}
                return stream()

        runtime = _runtime(Provider())
        for index in range(2):
            turn, request = f"turn-{index}", f"request-{index}"
            runtime.last_turn_id = turn
            runtime.inputs[turn] = {"text": f"本轮正文{index}", "final": True}
            identity = (runtime.episode_id, request)
            runtime._identity_turns[identity] = turn
            assert await runtime._step(identity, {"USER_INPUT_FINALIZED"}) == "completed"
        assert len(calls) == 2
        assert await asyncio.to_thread(entered.wait, 1)
        assert not finished.is_set(), "两次模型请求不应等审计正文处理完成"
        release.set()
        await asyncio.to_thread(flush_audit_logs)
        contexts = [row for row in audit_writer if row["record_type"] == "request_context"]
        outcomes = [row for row in audit_writer if row["record_type"] == "request_outcome"]
        assert [row["request_id"] for row in contexts] == ["request-0", "request-1"]
        assert [row["wire_sha256"] for row in outcomes] == [row["wire_sha256"] for row in contexts]
        assert len({row["request_attempt_id"] for row in contexts}) == 2
        assert [row["request_attempt_id"] for row in outcomes] == [row["request_attempt_id"] for row in contexts]
        assert "本轮正文1" not in json.dumps(contexts[0], ensure_ascii=False)
        assert "本轮正文1" in json.dumps(contexts[1], ensure_ascii=False)

    try:
        asyncio.run(scenario())
    finally:
        release.set()


def test_delayed_multimodal_archive_keeps_consumed_content_model_and_terminal_identity(monkeypatch, audit_writer):
    from voice_terminal import request_audit
    from voice_terminal.logging_setup import enqueue_context_audit, flush_audit_logs
    provider = DeepSeekClient(base_url="https://example.invalid", model="deepseek-v4-flash",
                              api_key="never-archive-this-key", transport="responses")
    pixels = "eA==" * (256 * 1024)
    messages = [ContextFrame.make(ContextLane.HISTORY, "user", [
        {"type": "text", "text": "已消费的观察正文"},
        {"type": "image", "mime_type": "image/png", "data": pixels, "observation_cycle": "old-cycle"},
    ])]
    schema = {"type": "object", "properties": {"value": {"type": "string"}}}
    metadata = dict(conversation_id="old-conversation", request_id="old-request", turn_id="old-turn",
        events=["SCREEN_OBSERVATION_READY"], mode="normal", reasoning_effort="none",
        context_compaction={}, context_token_estimate=10)
    original = context_audit.build_context_snapshot
    expected = original(provider, messages, schema, **metadata)["wire_sha256"]
    entered, release = threading.Event(), threading.Event()
    threads = []

    def hold(_write):
        entered.set()
        release.wait(5)

    def record(frozen_provider, frozen_messages, *args, **kwargs):
        threads.append(threading.get_ident())
        assert frozen_messages[0]["content"][1]["data"] is pixels
        assert not hasattr(frozen_provider, "api_key")
        return original(frozen_provider, frozen_messages, *args, **kwargs)

    monkeypatch.setattr(context_audit, "build_context_snapshot", record)
    audit = request_audit.RequestAudit("old-conversation", "old-request", "old-turn", "observation")
    assert enqueue_context_audit(hold)
    try:
        assert entered.wait(1)
        with request_audit.bind(audit):
            capture = context_audit.queue_context_snapshot(provider, messages, schema, **metadata)
            details = {"output_text": "取消前的部分输出", "cancel_reason": "reset"}
            capture.record_outcome("cancelled", details)
        assert capture.queued and capture.wire_sha256 is None
        provider.model = "new-model"
        provider.max_output_tokens = 1
        messages[0]["content"][0]["text"] = "下一轮观察正文"
        messages[0]["content"][1]["data"] = "new-pixels"
        schema["properties"]["value"]["type"] = "integer"
        metadata["events"].append("USER_INPUT_FINALIZED")
        details["output_text"] = "下一轮输出"
        release.set()
        flush_audit_logs()
        context, outcome = audit_writer
        assert len(threads) == 1
        assert threads[0] != threading.get_ident()
        assert context["record_type"] == "request_context" and outcome["record_type"] == "request_outcome"
        assert context["wire_sha256"] == outcome["wire_sha256"] == expected
        assert context["request_attempt_id"] == outcome["request_attempt_id"] == audit.request_attempt_id
        assert context["events"] == ["SCREEN_OBSERVATION_READY"]
        assert context["wire_payload"]["model"] == "deepseek-v4-flash"
        assert outcome["outcome"] == "cancelled"
        assert outcome["details"] == {"output_text": "取消前的部分输出", "cancel_reason": "reset"}
        serialized = json.dumps(audit_writer, ensure_ascii=False)
        assert "下一轮" not in serialized and "never-archive-this-key" not in serialized and pixels not in serialized
    finally:
        release.set()


def test_disabled_runtime_archive_does_not_copy_or_serialize_body(monkeypatch):
    monkeypatch.setattr(context_audit.logger, "disabled", True)
    copy = Mock(side_effect=AssertionError("关闭留档不能复制正文"))
    monkeypatch.setattr(context_audit, "deepcopy", copy)
    capture = context_audit.queue_context_snapshot(SimpleNamespace(model="test"), [], {},
        conversation_id="c", request_id="r", turn_id="t")
    capture.record_outcome("completed", {"output_text": "无需留档"})
    assert capture.queued is False and capture.wire_sha256 is None
    copy.assert_not_called()


@pytest.mark.parametrize("transport", ["responses", "chat_completions"])
def test_disabled_capture_keeps_the_same_digest_without_building_full_diagnostics(monkeypatch, transport):
    provider = (DeepSeekClient(base_url="https://example.invalid", model="deepseek-v4-flash",
                              api_key="test", transport=transport)
                if transport == "responses" else SimpleNamespace(model="test", transport=transport))
    messages = [ContextFrame.make(ContextLane.HISTORY, "user", "关闭诊断后仍保留相同请求身份。")]
    metadata = dict(conversation_id="c", request_id="r", turn_id="t", events=[], mode="normal",
                    reasoning_effort="none", context_compaction={}, context_token_estimate=20)
    expected = context_audit.build_context_snapshot(provider, messages, {}, **metadata)["wire_sha256"]
    full_capture = Mock(side_effect=AssertionError("关闭诊断不能构造完整快照"))
    monkeypatch.setattr(context_audit, "build_context_snapshot", full_capture)
    monkeypatch.setattr(context_audit.logger, "disabled", True)
    assert context_audit.capture_context_snapshot(provider, messages, {}, **metadata) == expected
    full_capture.assert_not_called()


def test_enabled_capture_still_records_the_full_context(monkeypatch, caplog):
    monkeypatch.setattr(context_audit.logger, "disabled", False)
    with caplog.at_level(logging.INFO, logger=context_audit.logger.name):
        digest = context_audit.capture_context_snapshot(
            SimpleNamespace(model="test"), [ContextFrame.make(ContextLane.HISTORY, "user", "需要诊断的正文")], {},
            conversation_id="c", request_id="r", turn_id="t", events=[], mode="normal",
            reasoning_effort="none", context_compaction={}, context_token_estimate=10,
        )
    assert digest
    assert "需要诊断的正文" in caplog.text
    assert '"message_manifest"' in caplog.text


def test_disabled_outcome_does_not_serialize_diagnostics(monkeypatch):
    monkeypatch.setattr(context_audit.logger, "disabled", True)
    serialize = Mock(side_effect=AssertionError("关闭诊断不能序列化完成记录"))
    monkeypatch.setattr(context_audit, "_canonical", serialize)
    context_audit.capture_request_outcome(conversation_id="c", request_id="r", turn_id="t",
                                          wire_sha256="digest", outcome="completed")
    serialize.assert_not_called()
