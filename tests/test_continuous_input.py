"""Continuous recognition retains the established turn and publication boundaries."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from voice_terminal.agent.options import AgentOptions
from voice_terminal.controller.episode_controller import EpisodeController
from voice_terminal.controller.options import InputOptions
from voice_terminal.controller.turn_workspace import AudioFrame
from voice_terminal.core.event_bus import EventBus
from voice_terminal.core.state import RuntimeState
from voice_terminal.session.ledger import SessionLedger
from voice_terminal.session.runtime import ConversationRuntime


class Capture:
    continuous_asr = True
    processed = True
    diagnostics = {}

    def __init__(self):
        self.owners = []

    def set_asr_owner(self, stream_id, token, start_sample=None):
        self.owners.append((stream_id, token, start_sample))


class Vad:
    end_silence_ms = 200

    def reset(self):
        pass

    def feed(self, _pcm):
        return SimpleNamespace(is_speech=True, speech_started=False, speech_ended=False,
                               speech_start_sample=None, speech_end_sample=None)


def controller():
    events = []
    capture = Capture()
    asr = SimpleNamespace(connected=True, send_stream=AsyncMock(), send_audio=AsyncMock(),
                          send_finish=AsyncMock())
    value = EpisodeController(
        options=InputOptions(), agent_options=AgentOptions(), state=RuntimeState(),
        bus=EventBus(observe=events.append), history=SessionLedger(),
        conversation=ConversationRuntime(), capture=capture, kws=None, vad=Vad(), asr=asr,
        llm=None, tts=None, player=None, wake_enabled=False, wake_keyword="", wake_preroll_ms=0,
        vad_min_speech_ms=100, vad_end_silence_ms=200, max_turn_ms=60000,
        bridge_min_chars=6, bridge_max_chars=20, bridge_max_wait_ms=500, bridge_breaks="。！？",
    )
    value.state.listening = True
    value.state.input_owner = "asr"
    value.episode._ensure_runner = lambda: None
    value._grant_asr_stream()
    return value, capture, events


def frame(index):
    return AudioFrame(b"\x01\x00" * 320, index * 320, index * .02)


def result(value, text, end_sample, kind="partial", **identity):
    sub = value._sub_id
    start = value._sub_origins[sub]
    return {"type": f"asr.{kind}", "turn_id": sub, "text": text, "end_sample": end_sample,
            "stream_id": value._asr_stream["stream_id"], "generation": value.workspace.generation,
            "segments": [{"revision": 1, "text_delta": text, "audio_start_sample": 0,
                          "audio_end_sample": end_sample - start}], **identity}


async def flush_results(value):
    task = getattr(value, "_asr_results_task", None)
    if task is not None:
        await task


@pytest.mark.asyncio
async def test_open_claims_previously_received_audio_without_resending_preroll():
    value, capture, events = controller()
    value._observe_activity = AsyncMock(return_value=None)
    try:
        for i in range(85):
            await value.handle_frame(frame(i))
        assert value.workspace is None and value._asr_queue.empty()
        assert len(capture.owners) == 1
        value._speech_start_sample = 320
        await value._new_turn(frame(84))
        commands = list(value._asr_queue._queue)
        assert len(commands) == 1 and commands[0]["type"] == "stream.claim"
        assert commands[0]["start_sample"] == 320
        assert not any("pcm_base64" in row for row in commands)
        text = "请告诉我天气情况。"
        await value._on_asr_result(result(value, text, frame(84).end_sample))
        await flush_results(value)
        assert any(e.type == "transcript.segment" and e.payload["text"] == text for e in events)
        assert value.workspace.raw_partial == text
    finally:
        await value.episode.stop()


@pytest.mark.asyncio
async def test_ahead_result_waits_for_its_business_frame_then_streams_before_endpoint():
    value, _, events = controller()
    try:
        await value.handle_frame(frame(0))
        text = "请告诉我天气情况。"
        await value._on_asr_result(result(value, text, frame(2).end_sample))
        assert value.workspace.raw_partial == ""
        assert value.state.response_latency.snapshot["stages"]["recognition"]["count"] == 0
        await value.handle_frame(frame(1))
        assert value.workspace.raw_partial == ""
        await value.handle_frame(frame(2))
        await flush_results(value)
        assert value.workspace.raw_partial == text
        assert any(e.type == "transcript.segment" for e in events)
        sample, = [e.payload["response_latency"] for e in events
                   if e.type == "latency.snapshot" and "response_latency" in e.payload]
        assert sample["stages"]["recognition"]["count"] == 1
        assert sample["stages"]["inference"]["latest_ms"] is None
        assert value.state.snapshot()["response_latency"] == sample
        assert value._active_input is True
    finally:
        await value.episode.stop()


@pytest.mark.asyncio
async def test_frozen_turn_accepts_true_final_and_retires_claim_without_revoking_source():
    value, capture, events = controller()
    try:
        for i in range(12):
            await value.handle_frame(frame(i))
        value._speech_samples = 3840
        partial = result(value, "请告诉我天气情况。", frame(11).end_sample)
        await value._on_asr_result(partial)
        await flush_results(value)
        await value._freeze("hard_silence", frame(11))
        completion = value._completion_task
        await value._on_asr_result({**partial, "text": "迟到的普通草稿"})
        assert value.workspace.raw_partial == partial["text"]
        final = {**partial, "type": "asr.final"}
        await value._on_asr_result(final)
        await flush_results(value)
        await completion
        assert value.workspace is None
        commands = list(value._asr_queue._queue)
        assert [row["type"] for row in commands] == ["stream.claim", "stream.finalize", "stream.release"]
        assert commands[1]["end_sample"] == frame(11).end_sample
        assert len(capture.owners) == 1
        assert [e.payload["text"] for e in events if e.type == "transcript.final"] == [partial["text"]]
        await value._on_asr_result(final)
        assert len([e for e in events if e.type == "transcript.final"]) == 1
    finally:
        await value.episode.stop()


@pytest.mark.asyncio
async def test_final_timeout_keeps_streamed_text_without_fabricating_final(monkeypatch):
    value, capture, events = controller()
    try:
        await value.handle_frame(frame(0))
        await value._on_asr_result(result(value, "请告诉我天气情况。", frame(0).end_sample))
        await flush_results(value)
        late = result(value, "请告诉我天气情况。", frame(0).end_sample, kind="final")
        original_wait = asyncio.wait_for
        final_wait_timeouts = []

        async def timeout_final(awaitable, timeout):
            if timeout == 1.6:
                final_wait_timeouts.append(timeout)
                awaitable.close()
                raise asyncio.TimeoutError
            return await original_wait(awaitable, timeout)

        monkeypatch.setattr(asyncio, "wait_for", timeout_final)
        await value._freeze("hard_silence", frame(0))
        completion = value._completion_task
        await completion
        assert final_wait_timeouts == [1.6]
        assert value.workspace is None and len(capture.owners) == 1
        await value._on_asr_result(late)
        assert not [e for e in events if e.type == "transcript.final"]
        assert any(e.type == "error" and e.payload["code"] == "ASR_FINAL_TIMEOUT" for e in events)
        assert any(e.type == "transcript.segment" for e in events)
    finally:
        await value.episode.stop()


@pytest.mark.asyncio
async def test_old_stream_or_generation_never_updates_current_turn():
    value, _, events = controller()
    try:
        await value.handle_frame(frame(0))
        await value._on_asr_result(result(value, "旧代次正文", frame(0).end_sample, generation=1))
        await value._on_asr_result(result(value, "旧输入源正文", frame(0).end_sample, stream_id="old"))
        await value._on_asr_result({
            **result(value, "", frame(0).end_sample, generation=1),
            "type": "error", "code": "ASR_STREAM_RANGE_LOST", "message": "旧代次失败",
        })
        assert value.workspace.raw_partial == "" and not value._asr_result_backlog
        assert not [e for e in events if e.type.startswith("transcript.")]
        assert value.state.response_latency.snapshot["stages"]["recognition"]["count"] == 0
    finally:
        await value.episode.stop()


@pytest.mark.asyncio
async def test_first_playback_publishes_four_live_stages_and_stopping_drops_late_output(monkeypatch):
    from voice_terminal.controller.episode_output import SpeechHandle

    value, capture, events = controller()
    capture.stop = AsyncMock()
    value.asr.close = AsyncMock()
    try:
        await value.handle_frame(frame(0))
        await value._on_asr_result(result(value, "这段输入可以派发。", frame(0).end_sample))
        await flush_results(value)
        turn_id = value.workspace.turn_id
        runtime, output = value.episode, value.output
        identity = (runtime.episode_id, "actual-reply")
        runtime._identity_turns[identity] = turn_id
        audit = runtime._new_request_audit(identity, {"USER_SEGMENT_UPDATED"})
        trigger = audit.response_trigger.ready_at
        h = SpeechHandle(output, identity, turn_id, 0, "calm")
        output.handle = h
        output.loop = asyncio.get_running_loop()
        h.workspace.timings.update(first_speech_text=trigger + .4, first_audio=trigger + .6)
        monkeypatch.setattr("voice_terminal.controller.episode_output.time",
                            SimpleNamespace(monotonic=lambda: trigger + .65))
        runtime.log = AsyncMock()
        started = asyncio.Event()
        async def emit(kind, payload):
            await value._agent_event(kind, payload)
            if kind == "speech.started":
                started.set()
        runtime.emit = emit
        output.playback_started(h.workspace.playback_key)
        await asyncio.wait_for(started.wait(), 1)
        first = next(e.payload["response_latency"] for e in events if e.type == "speech.started")
        assert {k: first["stages"][k]["latest_ms"] for k in ("inference", "synthesis", "playback")} == {
            "inference": 400, "synthesis": 200, "playback": 50}
        assert first["stages"]["recognition"]["count"] == 1
        assert value.state.snapshot()["response_latency"] == first
        output.handle = None
        await value.stop_listening()
        output._measure_first_playback(h, settled=True)
        assert value.state.snapshot()["response_latency"] is None
        assert value.state.response_latency.snapshot is None
    finally:
        value.output.handle = None
        await value.episode.stop()


@pytest.mark.asyncio
async def test_retired_source_error_uses_existing_transport_recovery():
    value, _, _ = controller()
    try:
        await value.handle_frame(frame(0))
        value._handle_asr_disconnect = AsyncMock()
        await value._on_asr_result({
            "type": "error", "stream_id": value._asr_stream["stream_id"],
            "code": "ASR_STREAM_RESET", "message": "识别来源已结束",
        })
        assert value.workspace is None
        value._handle_asr_disconnect.assert_awaited_once()
    finally:
        await value.episode.stop()


@pytest.mark.asyncio
async def test_slow_result_publication_does_not_block_following_audio_frame():
    value, _, _ = controller()
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_publish(_workspace):
        entered.set()
        await release.wait()

    value._publish_partial_transcript = slow_publish
    try:
        await value.handle_frame(frame(0))
        await value._on_asr_result(result(value, "请告诉我天气情况。", frame(0).end_sample))
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(value.handle_frame(frame(1)), .2)
        assert value._last_frame.end_sample == frame(1).end_sample
        assert not value._asr_results_task.done()
    finally:
        release.set()
        await flush_results(value)
        await value.episode.stop()


@pytest.mark.asyncio
async def test_rejected_provisional_transcript_is_absent_from_history_details():
    value, _, _ = controller()
    try:
        await value.handle_frame(frame(0))
        workspace = value.workspace
        workspace.speaker_mode = "filter"
        workspace.final_text = ""
        workspace.paraformer_final = "未准入的识别原文"
        workspace.raw_refined_text = "未准入的精修原文"
        await value._commit_input_workspace(workspace)
        details = value.history.records[-1].details
        assert details["provisional_transcript"] == ""
        assert details["raw_refined_text"] == ""
        assert "未准入" not in str(value.history.records[-1].to_payload())
    finally:
        await value.episode.stop()


@pytest.mark.asyncio
async def test_legacy_worker_capability_retains_original_audio_entry():
    value, capture, _ = controller()
    try:
        value._revoke_asr_stream()
        value.asr.continuous_stream = False
        value._grant_asr_stream()
        assert value._asr_stream is None and capture.owners[-1] == (None, None, None)
        await value.handle_frame(frame(0))
        commands = list(value._asr_queue._queue)
        assert commands[0]["type"] == "stream.stop"
        assert len(commands) == 2 and commands[1].pcm == frame(0).pcm
    finally:
        await value.episode.stop()


@pytest.mark.asyncio
async def test_turn_replacement_during_speaker_flush_preserves_successor():
    value, _, events = controller()
    entered, release = asyncio.Event(), asyncio.Event()

    async def speaker_flush():
        entered.set()
        await release.wait()

    value._flush_speaker_admissions = speaker_flush
    try:
        await value.handle_frame(frame(0))
        original = value.workspace
        await value._on_asr_result(result(value, "前一轮的已准入文字。", frame(0).end_sample))
        await asyncio.wait_for(entered.wait(), 1)
        await value._cancel_turn(reason="stopped", record=False)
        await value.handle_frame(frame(1))
        successor = value.workspace
        assert successor is not None and successor is not original
        release.set()
        await flush_results(value)
        assert value.workspace is successor and successor.raw_partial == ""
        assert not [e for e in events if e.type == "error"]
    finally:
        release.set()
        await value.episode.stop()


@pytest.mark.asyncio
async def test_filter_exception_fallback_does_not_save_unadmitted_final():
    value, _, events = controller()
    try:
        await value.handle_frame(frame(0))
        workspace = value.workspace
        workspace.speaker_mode = "filter"
        workspace.final_text = workspace.paraformer_final = "未准入的异常路径原文"
        await value._finish_v2(workspace, "")
        assert value.workspace is None
        assert not value.history.records
        assert not [e for e in events if "未准入" in str(e.payload)]
    finally:
        await value.episode.stop()


@pytest.mark.asyncio
async def test_repeated_same_turn_resumes_release_old_recognition_claims():
    value, capture, _ = controller()
    try:
        await value.handle_frame(frame(0))
        workspace = value.workspace
        for index in range(12):
            workspace.freeze()
            value._active_input = False
            value._last_frame = frame(index + 1)
            await value._resume(value._last_frame)
            assert value.workspace is workspace and len(value._asr_claims) == 1
        assert len(value._sub_parts) == 13
        assert len(capture.owners) == 1
        assert sum(row["type"] == "stream.release" for row in value._asr_queue._queue) == 12
    finally:
        await value.episode.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("text,onset,activation,allowed", [
    ("嗯。", 9.9, 0, False), ("嗯。", 10.0, 0, True), ("啊！", 11.9, 0, True),
    ("嗯 嗯。", 12.0, 0, True), ("嗯、嗯。", 12.01, 0, False),
    ("哦。", 11.0, -1, False), ("停", 20.0, 0, True), ("不", 20.0, 0, True),
    ("好", 20.0, 0, True), ("嗯，不知道呢。", 20.0, 0, True),
])
async def test_short_reply_uses_capture_onset_for_all_transcript_events(text, onset, activation, allowed):
    value, _, events = controller()
    try:
        value.output.short_reply_anchor = (activation, 10.0)
        await value._new_turn(AudioFrame(bytes(640), 0, onset + .02))
        ws = value.workspace
        value.output.short_reply_anchor = None  # The final and refinement can arrive after another playback.
        ws.segments = [{"text": text}]
        ws.final_text = ws.paraformer_final = text
        value.episode.pending.add("SCREEN_OBSERVATION_READY")
        await value._detail("transcript.segment", text=text)
        await value._refinement_completed(ws, {"text": text})
        await value._input_committed(ws, ws.token)
        assert value.workspace is None
        assert value.history.has_input(ws.turn_id) is allowed
        assert "SCREEN_OBSERVATION_READY" in value.episode.pending
        transcript_events = {"USER_SEGMENT_UPDATED", "USER_INPUT_FINALIZED", "USER_INPUT_REFINED"}
        assert value.episode.pending & transcript_events == (transcript_events if allowed else set())
        if not allowed:
            await asyncio.gather(*tuple(value._background))
            assert ws.turn_id not in value.episode.inputs
            assert any(e.type == "turn.completed" and e.payload["output_status"] == "filler_filtered"
                       for e in events)
    finally:
        await value.episode.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("refine_first", [True, False])
async def test_meaningful_refinement_of_filtered_filler_reaches_original_turn(refine_first):
    value, _, _ = controller()
    try:
        await value.handle_frame(frame(0))
        ws = value.workspace
        stream = value._enhancement_streams[value._sub_id]
        stream["segments"]["pending"] = {"text": None}
        if refine_first:
            await value._refinement_completed(ws, {"text": "没有。"})
        ws.final_text = ws.paraformer_final = "嗯。"
        ws.timings["commit"] = 42.0
        await value._input_committed(ws, ws.token)
        if not refine_first:
            assert value.workspace is None and not value.history.has_input(ws.turn_id)
            assert not value.episode.pending
            await value._refinement_completed(ws, {"text": "没有。"})
        assert value.episode.pending == {"USER_INPUT_REFINED"}
        assert value.episode.inputs[ws.turn_id]["refined_text"] == "没有。"
        assert value.episode.inputs[ws.turn_id]["final"]
        assert value.episode.input_finished_at[ws.turn_id] == 42.0
        assert value.history.input_refinement(ws.turn_id) == "没有。"
        assert not ws.filler_commit_deferred
    finally:
        await value.episode.stop()


@pytest.mark.asyncio
async def test_delayed_speaker_release_filters_each_turn_before_batch_wake():
    value, _, _ = controller()
    try:
        value.speaker_mode = "filter"
        candidates = [{"turn_id": "outside", "text": "嗯。"}]
        value.speaker_policy.admitted_turns = lambda: candidates
        value._turn_timings["inside"] = {"short_reply_in_window": True}
        await value._flush_speaker_admissions()
        assert not value.episode.pending
        candidates.extend([{"turn_id": "inside", "text": "嗯。"}, {"turn_id": "normal", "text": "停"}])
        await value._flush_speaker_admissions()
        assert value.episode.pending == {"USER_SEGMENT_UPDATED"}
        assert list(value.episode.inputs) == ["inside", "normal"]
    finally:
        await value.episode.stop()
