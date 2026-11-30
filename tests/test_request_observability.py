"""请求用量与时钟必须在重试、摘要和主动播报之间保持独立。"""
import asyncio
from contextlib import aclosing
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest

from voice_terminal import request_audit
from voice_terminal.providers.deepseek import DeepSeekClient, DeepSeekHttpError, DeepSeekResponseTerminalError
from voice_terminal.agent.context_audit import capture_context_snapshot
from voice_terminal.session.context_frames import ContextFrame, ContextLane


def records(caplog, kind):
    return [value for row in caplog.records if row.name == request_audit.logger.name
            and (value := json.loads(row.getMessage()))["record_type"] == kind]


def test_phase_measures_sub_tick_work_with_high_resolution_clock(monkeypatch):
    monkeypatch.setattr(request_audit.time, "monotonic", lambda: 100.)
    ticks = iter((200., 200.0009))
    monkeypatch.setattr(request_audit.time, "perf_counter", lambda: next(ticks))
    audit = request_audit.RequestAudit("c", "r", None, "background")
    with audit.phase("context_build"):
        pass
    phase = audit.phases["context_build"]
    assert phase["started"] == phase["finished"] == 100.
    assert phase["elapsed_ms"] == phase["max_ms"] == .9


def client(transport="responses"):
    return DeepSeekClient(base_url="https://api.deepseek.com", model="deepseek-flash",
        api_key="never-log-this-credential", transport=transport, thinking="disabled")


def stream(events):
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
        text="\n\n".join("data: " + json.dumps(row) for row in events) + "\n\n")


def completed(text="private-model-output", usage=None):
    return stream([
        {"type": "response.output_text.delta", "sequence_number": 1, "delta": text},
        {"type": "response.completed", "sequence_number": 2,
         "response": {"status": "completed", **({"usage": usage} if usage is not None else {})}},
    ])


async def consume(provider, messages=None):
    return [event async for event in provider.stream_events(
        messages or [ContextFrame.make(ContextLane.HISTORY, "user", "private-user-input")],
        schema={"type": "object", "properties": {}, "additionalProperties": False})]


@pytest.mark.parametrize("transport", ["responses", "chat_completions"])
def test_actual_provider_records_official_usage_once_without_content(caplog, transport):
    caplog.set_level(logging.INFO, logger=request_audit.logger.name)
    async def run():
        provider = client(transport)
        official = {"input_tokens": 250, "input_tokens_details": {"cached_tokens": 200},
            "output_tokens": 30, "output_tokens_details": {"reasoning_tokens": 5},
            "secret_extension": "never-log-extension"}
        def reply(_):
            if transport == "responses":
                return completed(usage=official)
            return stream([{"choices": [{"delta": {"content": "private-model-output"}, "finish_reason": "stop"}]},
                           {"usage": official, "choices": []}])
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        audit = request_audit.RequestAudit("conversation", "request", "turn", "user")
        with request_audit.bind(audit):
            await consume(provider)
        await provider.close()
        assert request_audit.current() is None and request_audit.current_attempt() is None
        row, = records(caplog, "request_usage")
        started, = records(caplog, "request_started")
        assert started["provider_attempt_id"] == row["provider_attempt_id"]
        assert row["request_id"] == "request" and row["request_attempt_id"] == audit.request_attempt_id
        assert row["request_sent"] is True and row["http_status"] == 200 and row["status"] == "completed"
        assert row["usage"] == {"input_tokens": 250, "cached_tokens": 200, "cache_miss_tokens": 50,
            "output_tokens": 30, "reasoning_tokens": 5, "total_tokens": 280,
            "derived_fields": ["cache_miss_tokens", "total_tokens"]}
        assert row["usage_status"] == "complete" and row["first_token_ms"] >= 0
        serialized = json.dumps(row)
        assert not any(secret in serialized for secret in
                       ["never-log-this-credential", "never-log-extension", "private-user-input", "private-model-output"])
    asyncio.run(run())


def test_failed_attempt_and_retry_have_distinct_accounting_ids(caplog):
    caplog.set_level(logging.INFO, logger=request_audit.logger.name)
    async def run():
        provider = client()
        count = 0
        def reply(_):
            nonlocal count
            count += 1
            return httpx.Response(503, text="temporary failure") if count == 1 else completed(
                usage={"input_tokens": 10, "output_tokens": 0, "input_tokens_details": {"cached_tokens": 0}})
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        with request_audit.bind(request_audit.RequestAudit("c", "same-logical-request", "t", "user")):
            with pytest.raises(DeepSeekHttpError):
                await consume(provider)
            await consume(provider)
        await provider.close()
        first, second = records(caplog, "request_usage")
        assert first["request_id"] == second["request_id"]
        assert first["provider_attempt_id"] != second["provider_attempt_id"]
        assert first["usage_status"] == "missing" and first["usage"]["input_tokens"] is None
        assert first["status"] == "failed" and first["http_status"] == 503
        assert second["usage_status"] == "complete" and second["usage"]["output_tokens"] == 0
    asyncio.run(run())


def test_incomplete_response_preserves_partial_official_usage(caplog):
    caplog.set_level(logging.INFO, logger=request_audit.logger.name)
    async def run():
        provider = client()
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: stream([
            {"type": "response.incomplete", "sequence_number": 1,
             "response": {"status": "incomplete", "usage": {"output_tokens": 7},
                          "incomplete_details": {"reason": "max_output_tokens"}}}])))
        with request_audit.bind(request_audit.RequestAudit("c", "r", "t", "user")):
            with pytest.raises(DeepSeekResponseTerminalError):
                await consume(provider)
        await provider.close()
        row, = records(caplog, "request_usage")
        assert row["usage"]["output_tokens"] == 7 and row["usage"]["input_tokens"] is None
        assert row["usage_status"] == "partial" and row["status"] == "failed"
    asyncio.run(run())


def test_cancelled_stream_records_unknown_usage_and_releases_context(caplog):
    caplog.set_level(logging.INFO, logger=request_audit.logger.name)
    async def run():
        opened = asyncio.Event()
        class WaitingStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"type":"response.output_text.delta","sequence_number":1,"delta":"x"}\n\n'
                opened.set()
                await asyncio.Future()
        provider = client()
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, stream=WaitingStream())))
        async def request():
            with request_audit.bind(request_audit.RequestAudit("c", "cancelled", "t", "user")):
                await consume(provider)
        task = asyncio.create_task(request())
        await opened.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await provider.close()
        row, = records(caplog, "request_usage")
        assert row["status"] == "cancelled" and row["usage_status"] == "missing"
        started, = records(caplog, "request_started")
        assert started["provider_attempt_id"] == row["provider_attempt_id"]
        assert row["usage"]["output_tokens"] is None
        assert request_audit.current() is None and request_audit.current_attempt() is None
    asyncio.run(run())


def test_summary_and_main_requests_keep_independent_usage_scopes(caplog):
    caplog.set_level(logging.INFO, logger=request_audit.logger.name)
    async def run():
        provider = client()
        ready = asyncio.Event()
        async def reply(request):
            body = json.loads(request.content)
            if body["text"]["format"]["name"] == "context_summary":
                ready.set()
                return completed('{"interaction_summary":"交互摘要","observation_summary":"观察摘要"}',
                    {"input_tokens": 1000, "output_tokens": 40})
            await ready.wait()
            return completed(usage={"input_tokens": 10, "output_tokens": 2})
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        parent = request_audit.RequestAudit("c", "main", "t", "user")
        messages = [ContextFrame.make(ContextLane.HISTORY, "user", "private-user-input")]
        with request_audit.bind(parent):
            main = asyncio.create_task(consume(provider, messages))
            summary = asyncio.create_task(provider.summarize_context(messages))
            await asyncio.gather(main, summary)
            assert request_audit.current() is parent and parent.counters["model_attempts"] == 1
        await provider.close()
        usages = records(caplog, "request_usage")
        assert len(usages) == 2
        main_row = next(row for row in usages if row["response_scope"] == "user")
        summary_row = next(row for row in usages if row["response_scope"] == "compaction")
        assert main_row["request_id"] == "main" and main_row["usage"]["input_tokens"] == 10
        assert summary_row["source_request_id"] == "main" and summary_row["request_id"] != "main"
        assert summary_row["usage"]["input_tokens"] == 1000
    asyncio.run(run())


def test_closing_a_partially_consumed_generator_records_one_attempt_in_the_same_context(caplog):
    caplog.set_level(logging.INFO, logger=request_audit.logger.name)
    async def run():
        provider = client()
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: completed(
            usage={"input_tokens": 20, "output_tokens": 3})))
        with request_audit.bind(request_audit.RequestAudit("c", "early-close", "t", "user")):
            async with aclosing(provider.stream_events(
                    [ContextFrame.make(ContextLane.HISTORY, "user", "private-user-input")], schema={})) as events:
                async for event in events:
                    if event["type"] == "content":
                        break
            assert request_audit.current_attempt() is None
        await provider.close()
        row, = records(caplog, "request_usage")
        assert row["status"] == "cancelled" and row["usage_status"] == "missing"
    asyncio.run(run())


@pytest.mark.parametrize("origin", ["user", "observation", "system_check"])
def test_recovery_inherits_original_scope_even_with_a_new_identity(origin):
    from tests.test_observation_main_voice_requests import main_voice
    from voice_terminal.session.ledger import SessionLedger
    from voice_terminal.agent.runtime_events import RecoverySignal
    runtime, _ = main_voice(client(), SessionLedger())
    old_identity = (runtime.episode_id, "old-request")
    runtime._request_audits[old_identity] = request_audit.RequestAudit(*old_identity, "turn", origin)
    signal = RecoverySignal("protocol", "synthetic failure", source_request_id="old-request",
        source_turn_id="turn", response_scope=origin)
    # 即使有界旧索引被移除，信号也仍携带原请求的诊断归属。
    runtime._request_audits.clear()
    identity = (runtime.episode_id, "new-request")
    runtime._identity_turns[identity] = "turn"
    audit = runtime._new_request_audit(identity, {"EXCEPTION_RECOVERY", "protocol"},
        recovery=True, recovery_signal=signal)
    assert audit.response_scope == origin and audit.source_request_id == "old-request"
    assert audit.metadata()["user_response"] is (origin == "user")


@pytest.mark.parametrize("origin", ["user", "observation"])
def test_playback_uses_its_own_request_clock_and_never_borrows_old_output_times(origin):
    from voice_terminal.controller.episode_output import EpisodeSpeechOutput, SpeechHandle, _refresh_input_timings
    from voice_terminal.audio.player import PlaybackSnapshot
    from voice_terminal.core.state import RuntimeState
    async def run():
        captured = {}
        class Player:
            async def stop_and_snapshot_confirmed(self, key):
                return PlaybackSnapshot(key, 500, 500, 0, 500, True, 1.0)
        async def emit(*_):
            pass
        async def log(*_, **__):
            pass
        controller = SimpleNamespace(tts=SimpleNamespace(), player=Player(), options=SimpleNamespace(),
            bridge_options={}, _turn_timings={"turn": {"turn_started": 100, "last_speech": 101,
                "commit": 102, "llm_request": 1, "first_token": 2, "first_audio": 3, "playback": 4}},
            state=RuntimeState(), workspace=None, _add_playback_delivery_fields=lambda d, _: d)
        output = EpisodeSpeechOutput(controller)
        async def complete(record):
            captured["record"] = record
        output.runtime = SimpleNamespace(gate=lambda _: None, emit=emit, log=log, closed=False,
            request_started_at=900, input_finished_at={"turn": 102}, output_completed=complete,
            request_timing_snapshot=lambda _: {"request_attempt_id": "owned", "response_scope": origin,
                "user_response": origin == "user", "timings": {"llm_request": 110, "first_token": 111}})
        handle = SpeechHandle(output, ("conversation", "request"), "turn", 0, "calm")
        handle.workspace.timings.update(handle.request_timings)
        _refresh_input_timings(handle, controller._turn_timings["turn"])
        handle.text = "实际交付"
        handle.task = asyncio.current_task()
        handle.queued_at = 111.5
        output.handle = handle
        output._handles_by_token[handle.workspace.token] = handle
        output._delivery_resolver_for(handle.workspace, speech_id=handle.speech_id)
        async def play(ws, *_args, **_kwargs):
            # 新模型请求已开始，晚到的旧播报不得借用它的起点。
            output.runtime.request_started_at = 999
            ws.playback_started = True
            ws.timings.update(first_audio=112, playback=112.1, first_pcm_submitted=112.1,
                tts_text_sent=1, tts_audio_bytes=32000, playback_output_complete=True)
            output.state.current["tts_status"] = "FINISHED"
            output.handle = None
        output._play_stream = play
        await output._run(handle)
        record = captured["record"]
        assert record["latency"]["llm_first_token_ms"] == 1000
        assert record["latency"]["first_audio_to_playback_ms"] == 100
        assert record["latency"]["queue_to_playback_ms"] == 600
        assert record["user_response"] is (origin == "user")
        assert record["latency"]["input_end_to_playback_ms"] == (10100 if origin == "user" else None)
        if origin == "observation":
            assert record["latency"]["speech_end_confirmation_ms"] is None
            assert controller._turn_timings["turn"]["playback"] == 4
    asyncio.run(run())


def test_observation_metrics_do_not_replace_user_latency_or_settle_user_input():
    from unittest.mock import AsyncMock, Mock
    from voice_terminal.controller.episode_controller import EpisodeController
    from voice_terminal.core.state import RuntimeState
    async def run():
        controller = object.__new__(EpisodeController)
        controller.state = RuntimeState()
        controller.state.latency = {"complete": True, "values": {"llm_first_token_ms": 800}}
        controller.history = SimpleNamespace(update_turn_latency=Mock())
        controller.episode = SimpleNamespace(last_turn_id="turn")
        controller._publish = AsyncMock()
        controller._settle_committed_turn = AsyncMock()
        payload = {"turn_id": "turn", "request_id": "observation", "user_response": False,
                   "response_scope": "observation", "latency": {"llm_first_token_ms": 35000}}
        await controller._agent_event("turn.latency", payload)
        await controller._agent_event("agent.turn_settled", {**payload, "outcome": "wait"})
        assert controller.state.latency["values"]["llm_first_token_ms"] == 800
        controller.history.update_turn_latency.assert_not_called()
        controller._settle_committed_turn.assert_not_called()
    asyncio.run(run())


def test_control_only_user_request_does_not_reuse_prior_model_or_audio_times():
    from unittest.mock import AsyncMock, Mock
    from voice_terminal.controller.episode_controller import EpisodeController
    from voice_terminal.core.state import RuntimeState
    async def run():
        controller = object.__new__(EpisodeController)
        workspace = SimpleNamespace(turn_id="turn", settled=False, started_at=100, final_text="用户输入",
            episode_id="c", timings={"turn_started": 100, "asr_first_text": 101, "commit": 102,
                "llm_request": 1, "first_token": 2, "first_audio": 3, "playback": 4})
        controller._committed_workspaces = {"turn": workspace}
        controller.state = RuntimeState()
        controller.history = SimpleNamespace(records=[])
        controller.conversation = SimpleNamespace(current_turn_id=None)
        controller._publish = AsyncMock()
        controller._record_user_turn = Mock()
        controller._cancel_tts_prewarm = AsyncMock()
        await controller._settle_committed_turn("turn", outcome="wait", request_timing={
            "request_id": "current", "request_attempt_id": "owned", "user_response": True,
            "response_scope": "user", "timings": {"llm_request": 110, "first_token": 110.5}})
        event = next(call.args[0] for call in controller._publish.call_args_list if call.args[0].type == "turn.latency")
        assert event.payload["request_id"] == "current"
        assert event.payload["latency"]["llm_first_token_ms"] == 500
        assert event.payload["latency"]["first_audio_to_playback_ms"] is None
        assert event.payload["latency"]["tts_text_to_first_audio_ms"] is None
    asyncio.run(run())


def test_main_voice_keeps_prepare_phases_and_official_usage_distinct_from_estimates(tmp_path, caplog):
    from tests.test_observation_main_voice_requests import test_main_voice_uses_ready_images_across_followup_requests
    caplog.set_level(logging.INFO, logger=request_audit.logger.name)
    test_main_voice_uses_ready_images_across_followup_requests(tmp_path, failed_reference_upload=False, include_display=False)
    metrics = records(caplog, "request_metrics")
    usages = records(caplog, "request_usage")
    assert len(metrics) == len(usages) == 2
    first, second = metrics
    assert first["response_scope"] == second["response_scope"] == "user"
    assert first["counters"].get("image_upload_attempts", 0) == 0
    assert second["counters"].get("image_upload_attempts", 0) == 0
    assert "image_prepare" not in first["phases"] and "image_upload" not in first["phases"]
    assert first["phases"]["observation_freeze"]["finished"] <= first["milestones"]["context_ready"]
    assert first["milestones"]["context_ready"] <= usages[0]["milestones"]["model_started"]
    assert first["request_attempt_id"] == usages[0]["request_attempt_id"]
    assert first["context"]["image_count"] == 1
    assert first["context"]["context_token_estimate"] != usages[0]["usage"]["input_tokens"]
    assert second["context"]["context_token_estimate"] == usages[0]["usage"]["input_tokens"]
    assert all("context_budget" not in record["phases"] for record in metrics)
    assert all("context_capture" not in record["phases"] for record in metrics)
    assert all("context_audit_enqueue" in record["phases"] for record in metrics)


def test_context_metrics_are_pure_text_and_work_with_full_body_logging_disabled(monkeypatch):
    from voice_terminal.agent import context_audit
    audit = request_audit.RequestAudit("c", "r", "t", "user")
    messages = [ContextFrame.make(ContextLane.HISTORY, "user", [
        {"type": "text", "text": "交互正文"},
        {"type": "image", "mime_type": "image/png", "file_id": "file-api-private-reference",
         "observation_cycle": "cycle", "bytes": 2000}], context_kind="observation")]
    monkeypatch.setattr(context_audit.logger, "disabled", True)
    with request_audit.bind(audit):
        digest = capture_context_snapshot(SimpleNamespace(model="test"), messages, {},
            conversation_id="c", request_id="r", turn_id="t", events=[], mode="normal",
            reasoning_effort="none", context_compaction={}, context_token_estimate=123)
    assert digest and audit.context["history_text_chars"] == {"interaction": 0, "observation": 4, "system": 0}
    assert audit.context["lane_text_chars"]["history"] == 4 and audit.context["image_count"] == 1
    assert "file-api-private-reference" not in json.dumps(audit.context)


def test_request_audit_file_is_flushed_even_when_conversation_capture_is_disabled(tmp_path):
    script = '''
import json,sys
from pathlib import Path
from voice_terminal.logging_setup import configure_logging, flush_audit_logs, _stop_context_audit
from voice_terminal.request_audit import write_record
root=Path(sys.argv[1])
configure_logging(root/'voice-server.log')
write_record('request_usage', request_id='r', usage={'input_tokens':10,'output_tokens':2})
flush_audit_logs()
rows=[json.loads(line) for line in (root/'voice-server-request-audit.jsonl').read_text(encoding='utf-8').splitlines()]
assert len(rows)==1 and rows[0]['usage']['input_tokens']==10
assert rows[0]['contains_conversation_content'] is False
assert not (root/'voice-server-llm-context.jsonl').exists()
_stop_context_audit()
'''
    env = {**os.environ, "VOICE_LLM_CONTEXT_AUDIT": "0"}
    result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", script, str(tmp_path)],
        capture_output=True, text=True, encoding="utf-8", timeout=20, env=env)
    assert result.returncode == 0, result.stdout + result.stderr


def test_actual_tts_submission_records_counts_without_saving_the_text(caplog):
    from tests.test_v06_contracts import test_tts_session_started_before_first_pcm_waits_for_user_release
    caplog.set_level(logging.INFO, logger=request_audit.logger.name)
    # 使用真实语音管线与独立的内存音频夹具，不连接在线服务或播放声音。
    test_tts_session_started_before_first_pcm_waits_for_user_release()
    row, = records(caplog, "tts_submission")
    assert row["status"] == "submitted" and row["provider"] == "minimax"
    assert row["unicode_chars"] == row["han_chars"] == 2
    assert row["billing_characters_estimate"] == 4
    assert row["contains_conversation_content"] is False
    assert "测试" not in json.dumps(row, ensure_ascii=False)
