"""连续语音交接：使用真实播放器队列，控制音频消费与历史结算边界。"""

import asyncio
import time
from types import SimpleNamespace

import pytest

from voice_terminal.agent.decision_envelope import DecisionEnvelope, SpeechDecision
from voice_terminal.agent.episode import AgentEpisodeRuntime
from voice_terminal.agent.streamed_speech import StreamedSpeechAdmissionState, queue_streamed_speech
from voice_terminal.audio.player import PcmPlayer
from voice_terminal.controller.episode_output import EpisodeSpeechOutput
from voice_terminal.devices.contracts import PlaybackOutcomeUnknown
from voice_terminal.session.ledger import SessionLedger
from voice_terminal.session.runtime import ConversationRuntime


READY_TIMEOUT_SECONDS = 2.0  # READY_TIMEOUT_SECONDS（测试准备阶段超时秒数）。
HANDOFF_TIMEOUT_SECONDS = 0.5  # HANDOFF_TIMEOUT_SECONDS（播放交接最大允许秒数）。
FIRST_TEXT = "第一句。"
SUFFIX_TEXT = "第二句。"


class ContinuationHarness:
    """隔离外部语音服务，保留完整输出流程及 PCM（原始音频采样）队列。"""

    def __init__(self, *, device_latency_ms=0):
        self.identity = ("conversation", "request")
        self.turn_id = "turn"
        self.events = []
        self.records = []
        self.background = []
        self.settlement_gate = None
        self.settlement_started = asyncio.Event()

        harness = self

        class Session:
            bidi = True
            completed_segments = 0

            def __init__(self, index):
                self.index = index
                self.received_bytes = 0
                self.sent = []
                self.audio = asyncio.Queue()
                self.closed = False
                self.generation_finished = False

            @property
            def reusable(self):
                return not self.closed and not self.generation_finished

            async def start(self):
                harness.events.append(("provider_started", self.index))

            async def send_text(self, text):
                self.sent.append(text)
                pcm = bytes((self.index, 0)) * 80
                self.received_bytes += len(pcm)
                await self.audio.put(pcm)

            async def audio_chunks(self):
                while True:
                    pcm = await self.audio.get()
                    if pcm is None:
                        return
                    yield pcm

            async def finish(self):
                self.generation_finished = True
                await self.audio.put(None)

            async def flush(self):
                await self.finish()

            async def cancel(self, **_kwargs):
                await self.audio.put(None)

            async def close(self):
                self.closed = True

        class Tts:
            transport = "websocket_bidi"
            effective_scheduling = "direct"

            def __init__(self):
                self.sessions = []

            def session(self, **_kwargs):
                session = Session(len(self.sessions) + 1)
                self.sessions.append(session)
                return session

        class Player(PcmPlayer):
            def __init__(self):
                super().__init__(
                    sample_rate=1000, channels=1, output_device=None,
                    device_latency_ms=device_latency_ms,
                )
                self.drain_started = asyncio.Queue()

            def allow(self, key):
                harness.events.append(("player_allowed", key))
                super().allow(key)

            async def wait_until_output_complete(self, timeout_seconds=10):
                await self.drain_started.put(self._active_turn)
                await super().wait_until_output_complete(timeout_seconds)

        async def emit(kind, payload):
            harness.events.append((kind, payload))

        async def log(kind, **payload):
            harness.events.append((kind, payload))

        async def output_completed(record):
            harness.records.append(record)
            harness.events.append(("history_started", record["speech_id"]))
            harness.settlement_started.set()
            if harness.settlement_gate is not None and len(harness.records) == 1:
                await harness.settlement_gate.wait()
            harness.events.append(("history_finished", record["speech_id"]))

        async def output_transaction_settled(record):
            harness.events.append(("transaction_settled", record["speech_id"]))

        def track(task):
            harness.background.append(task)
            return task

        self.tts = Tts()
        self.player = Player()
        self.runtime = SimpleNamespace(
            gate=lambda _identity: None, emit=emit, log=log,
            output_completed=output_completed,
            output_transaction_settled=output_transaction_settled,
            user_speaking=False, closed=False, request_started_at=None,
            input_finished_at={},
        )
        controller = SimpleNamespace(
            tts=self.tts, player=self.player,
            options=SimpleNamespace(tts_pacing=False, tts_lead_ms=1, tts_local_buffer_ms=1000),
            bridge_options={}, _turn_timings={}, _track=track,
            state=SimpleNamespace(current={}, latency={}),
            _add_playback_delivery_fields=lambda _delivery, _snapshot: None,
        )
        self.output = EpisodeSpeechOutput(controller)
        self.output.runtime = self.runtime
        self.player.on_playback_started = self.output.playback_started

    async def first(self):
        handle = await self.output.begin(self.identity, self.turn_id)
        await handle.feed(FIRST_TEXT)
        await handle.finish()
        await self.wait_for_drain(handle)
        return handle

    async def wait_for_drain(self, handle=None, timeout=READY_TIMEOUT_SECONDS):
        key = await asyncio.wait_for(self.player.drain_started.get(), timeout)
        handle = handle or self.output.handle
        assert key == handle.workspace.playback_key
        return handle

    def render(self, frames=80):
        pcm = bytearray(frames * 2)
        self.player._callback(pcm, frames, None, None)
        return bytes(pcm)

    async def close(self):
        if self.settlement_gate is not None:
            self.settlement_gate.set()
        await self.output.close()
        if self.background:
            await asyncio.gather(*self.background, return_exceptions=True)


def _agent(harness):
    conversation = ConversationRuntime()
    conversation.begin_turn(harness.turn_id)
    harness.identity = (conversation.conversation_id, "request")
    registry = SimpleNamespace(begin_turn=lambda _turn: None, action_definitions=lambda: [])
    runtime = AgentEpisodeRuntime(None, registry, harness.output, harness.runtime.emit,
                                  conversation=conversation, ledger=SessionLedger())
    runtime.episode_id = conversation.conversation_id
    runtime.last_turn_id = harness.turn_id
    return runtime


def test_new_speak_is_rejected_until_actual_pcm_playback_completes():
    async def scenario():
        harness = ContinuationHarness()
        runtime = _agent(harness)
        try:
            first = await harness.first()
            decision = DecisionEnvelope(SpeechDecision("speak", "calm", SUFFIX_TEXT), ())
            await runtime._apply_decision_v06(harness.identity, harness.turn_id, decision)
            assert await harness.output.begin(harness.identity, harness.turn_id) is None
            assert harness.output.handle is first
            assert len(harness.tts.sessions) == 1
            assert harness.render() == b"\x01\x00" * 80
            await asyncio.wait_for(asyncio.shield(first.task), HANDOFF_TIMEOUT_SECONDS)
            assert not harness.output.busy
            # 播放完成后的一秒仍使用 revision（尾巴修订），只提交新增正文。
            decision = DecisionEnvelope(SpeechDecision("revision", "calm", SUFFIX_TEXT), ())
            await runtime._apply_decision_v06(harness.identity, harness.turn_id, decision)
            second = await harness.wait_for_drain()
            assert harness.tts.sessions[1].sent == [SUFFIX_TEXT]
            harness.render()
            await asyncio.wait_for(asyncio.shield(second.task), HANDOFF_TIMEOUT_SECONDS)
        finally:
            await harness.close()
    asyncio.run(scenario())


def test_unconfirmed_remote_stop_does_not_rewrite_immediate_business_delivery():
    async def scenario():
        harness = ContinuationHarness()

        async def stop_without_receipt(_key=None):
            raise PlaybackOutcomeUnknown("设备停止回执超时")

        try:
            handle = await harness.first()
            harness.render(20)
            harness.player.request_stop_and_snapshot = lambda key, **_kwargs: asyncio.create_task(stop_without_receipt(key))
            assert await harness.output.cancel_confirmed(handle.speech_id, "interrupted")
            await asyncio.gather(handle.task, return_exceptions=True)
            delivery = harness.records[-1]["delivery"]
            assert delivery["status"] == "unknown"
            assert delivery["heard_text"] == ""
            assert delivery["uncertain_text"] == FIRST_TEXT
            assert "reason" not in delivery  # Unknown text alignment is not an unconfirmed device stop.
            assert handle.playback_outcome_unknown
            state = AgentEpisodeRuntime._model_speak_state(harness.output.speak_snapshot)
            assert state["delivery"]["status"] == "unknown"
            assert state["delivery"]["heard_text"] == ""
            assert state["delivery"]["uncertain_text"] == FIRST_TEXT
        finally:
            await harness.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("aligned", [False, True])
def test_local_interruption_commits_v1_facts_before_stop_acknowledgement(aligned):
    async def scenario():
        from unittest.mock import AsyncMock, Mock
        from voice_terminal.controller.episode_controller import EpisodeController
        from voice_terminal.session.contracts import DeliveryReport

        harness = ContinuationHarness()
        runtime = _agent(harness)
        ledger = runtime.ledger
        controller = harness.output.controller
        controller.history, controller.episode = ledger, runtime
        controller._settle_committed_turn = AsyncMock()
        controller.on_silence_anchor = Mock()
        controller._publish = AsyncMock()

        async def completed(record):
            harness.records.append(record)
            await EpisodeController._agent_event(controller, "speech.completed", record)

        harness.runtime.output_completed = completed
        try:
            old = await harness.first()
            old.text += SUFFIX_TEXT  # 已接受的完整计划；后半段尚未提交给供应商。
            if aligned:
                harness.output._delivery_resolvers[old.speech_id].add_provider_alignment([
                    {"word": FIRST_TEXT[:2], "start_ms": 0, "end_ms": 10},
                    {"word": FIRST_TEXT[2:], "start_ms": 40, "end_ms": 80},
                ])
            harness.render(20)
            old.overlap_start_ms = 15
            await harness.output.cancel_confirmed(old.speech_id, "interrupted")
            await old.task
            report = harness.records[-1]["delivery"]
            assert report["termination"] == "interrupted"
            assert SUFFIX_TEXT in report["unheard_text"]
            assert SUFFIX_TEXT not in report["uncertain_text"]
            before = ledger.model_context_messages()
            if aligned:
                assert f"<heard>{FIRST_TEXT[:2]}</heard>" in before[-1]["content"]
            else:
                assert "上一段语音被打断" in before[-1]["content"]
                assert FIRST_TEXT in before[-1]["content"]
            ledger.commit_delivery("stop-ack", "好，停了。", DeliveryReport(
                status="full", termination="completed", heard_text="好，停了。"))
            for turn, text in (("where", "刚刚念到哪儿了？"), ("continue", "继续念。")):
                ledger.commit_input(turn, text)
                runtime.inputs[turn] = {"text": text, "final": True}
                runtime.last_turn_id = turn
                messages = runtime.messages({"USER_INPUT_FINALIZED"})
                history = [frame for frame in messages if frame.get("context_lane") == "history"]
                assert history[:len(before)] == before
            assert "pending_deliveries" not in harness.output.speak_snapshot
            assert len([frame for frame in ledger.shadow_context_snapshot().frames
                        if frame.kind == "delivery_interruption"]) == 1
        finally:
            await harness.close()

    asyncio.run(scenario())


def test_interruption_commits_history_and_next_speech_before_fade_and_provider_close(monkeypatch):
    async def scenario():
        from unittest.mock import AsyncMock, Mock
        from voice_terminal.controller.episode_controller import EpisodeController

        harness = ContinuationHarness()
        runtime = _agent(harness)
        ledger = runtime.ledger
        controller = harness.output.controller
        controller.history, controller.episode = ledger, runtime
        controller._settle_committed_turn = AsyncMock()
        controller.on_silence_anchor = Mock()
        controller._publish = AsyncMock()
        fade_release, close_release, close_started = asyncio.Event(), asyncio.Event(), asyncio.Event()
        physical = []

        async def completed(record):
            harness.records.append(record)
            await EpisodeController._agent_event(controller, "speech.completed", record)

        harness.runtime.output_completed = completed
        try:
            old = await harness.first()
            harness.output._delivery_resolvers[old.speech_id].add_provider_alignment([
                {"word": FIRST_TEXT[:2], "start_ms": 0, "end_ms": 10},
                {"word": FIRST_TEXT[2:], "start_ms": 70, "end_ms": 80},
            ])
            harness.render(20)
            original_close = old.tts_session.close

            async def close_old():
                close_started.set()
                await close_release.wait()
                await original_close()

            monkeypatch.setattr(old.tts_session, "close", close_old)
            original_stop = harness.player.request_stop_and_snapshot

            def delayed_stop(key, *, fade_ms=0):
                if key != old.workspace.playback_key:
                    return original_stop(key, fade_ms=fade_ms)
                snapshot = harness.player.stop_and_snapshot(key)
                async def receipt():
                    await fade_release.wait()
                    return snapshot
                task = asyncio.create_task(receipt())
                physical.append(task)
                return task

            monkeypatch.setattr(harness.player, "request_stop_and_snapshot", delayed_stop)
            await asyncio.wait_for(harness.output.cancel_confirmed(old.speech_id, "interrupted"), .5)
            await asyncio.wait_for(close_started.wait(), .5)
            assert not old.task.done() and not physical[0].done()
            assert len(ledger.delivery_records) == 1
            assert ledger.delivery_records[0]["delivery"]["heard_text"] == FIRST_TEXT[:2]
            before = ledger.model_context_messages()
            assert f"<heard>{FIRST_TEXT[:2]}</heard>" in before[-1]["content"]
            assert "pending_deliveries" not in harness.output.speak_snapshot

            successor = await harness.output.begin(harness.identity, "next-turn")
            await successor.feed(SUFFIX_TEXT)
            await successor.finish()
            await harness.wait_for_drain(successor)
            assert len(harness.tts.sessions) == 2
            assert successor.tts_session is not old.tts_session
            assert not close_release.is_set() and not physical[0].done()
            harness.render()
            await asyncio.wait_for(asyncio.shield(successor.task), .5)
            after_successor = ledger.model_context_messages()
            assert after_successor[:len(before)] == before
            frozen_delivery = dict(ledger.delivery_records[0]["delivery"])

            fade_release.set()
            close_release.set()
            await asyncio.wait_for(asyncio.shield(old.task), .5)
            assert ledger.model_context_messages() == after_successor
            assert ledger.delivery_records[0]["delivery"] == frozen_delivery
            assert len([r for r in ledger.delivery_records if r["speech_id"] == old.speech_id]) == 1
            assert not any(r.get("late_delivery") for r in harness.records)
        finally:
            fade_release.set()
            close_release.set()
            await harness.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("unknown_reply", [False, True])
@pytest.mark.parametrize("explicit_reset", [False, True])
def test_media_receipt_after_interruption_only_retires_device_resources(unknown_reply, explicit_reset):
    async def scenario():
        from unittest.mock import AsyncMock, Mock
        from voice_terminal.controller.episode_controller import EpisodeController
        from voice_terminal.core.event_bus import EventBus
        from voice_terminal.devices.media_playback import MediaPlaybackControl
        from voice_terminal.server.http_api import _forward_events
        from voice_terminal.server.snapshot import ProtocolSequencer
        from voice_terminal.server.websocket import SessionRuntime
        from tests.test_media_playback_control import stopped

        harness = ContinuationHarness()
        ledger = SessionLedger()
        controller = harness.output.controller
        controller.history = ledger
        controller.episode = SimpleNamespace(log=AsyncMock(), episode_id="conversation", last_turn_id="turn")
        controller._settle_committed_turn = AsyncMock()
        controller.on_silence_anchor = Mock()
        server = object.__new__(SessionRuntime)
        server.history = ledger
        server.device_state_waiters = []
        server._conversation_tasks = set()
        server.bus = controller.bus = EventBus(observe=server._observe_device_state)
        controller._publish = EpisodeController._publish.__get__(controller)
        ledger.conversation.set_sink(server._publish_conversation_entry)
        forwarded = []
        class Socket:
            async def send_json(self, value):
                import json
                forwarded.append(json.loads(json.dumps(value)))
            async def close(self, **_kwargs):
                pass
        forwarding = asyncio.create_task(_forward_events(Socket(), server.bus.subscribe(), ProtocolSequencer("conversation")))
        await asyncio.sleep(0)
        async def emit(kind, payload):
            await EpisodeController._agent_event(controller, kind, payload)
        harness.runtime.emit = emit
        async def completed(record):
            harness.records.append(record)
            await emit("speech.completed", record)
        harness.runtime.output_completed = completed
        cached_runtime = AgentEpisodeRuntime(None, SimpleNamespace(action_definitions=lambda:[]),
            harness.output, emit, conversation=ConversationRuntime(), ledger=ledger)
        cached_runtime.episode_id = "conversation"
        cached_runtime.outputs = harness.runtime.outputs = harness.records
        cached_runtime._wake = Mock()
        cached_runtime._notify_research = AsyncMock()
        controller.episode = cached_runtime
        controls = MediaPlaybackControl({"device_id":"device-a", "core_session_id":"core-a",
            "connection_generation":1,"executor_generation":1,"interaction_generation":1,"stream_id":"stream-a"},
            revoke_source=lambda *_args: None)
        controls.timeout_seconds = .01
        try:
            old = await harness.first()
            harness.output._delivery_resolvers[old.speech_id].add_provider_alignment([
                {"word": FIRST_TEXT[:2], "start_ms":0, "end_ms":10},
                {"word": FIRST_TEXT[2:], "start_ms":70, "end_ms":80},
            ])
            harness.render(20)
            await asyncio.sleep(0)
            old.playback_occurred_at = "2026-11-28T20:00:01+08:00"
            key = old.workspace.playback_key
            harness.player.configure_remote_output(enqueue=lambda *_args:None, is_bound=lambda value:value==key,
                progress=lambda _key:{"enqueued_ms":80,"played_ms":20,"buffered_ms":60,
                    "output_estimated_ms":20,"started":True,"precision":"device_time"},
                buffered_ms=lambda _key:60, wait_until_complete=lambda *_args:None,
                finish_stream=lambda *_args:None, transactions=lambda _key:controls)
            harness.player._remote_active_key = key
            requested = harness.output.request_cancel_all("interrupted")
            command = controls.queue.get_nowait()
            if unknown_reply:
                unknown = stopped(command)
                unknown.pop("snapshot")
                unknown.pop("samples")
                unknown["outcome"] = "unknown"
                assert controls.accept_result(unknown)
            await requested
            await old.task
            assert command["operation"] == "stop" and command["fade_ms"] == 120
            assert controls.queue.empty(), "observer timeout must never enqueue a retry stop"
            assert old.playback_outcome_unknown and old.snapshot is None
            assert ledger.delivery_records[0]["delivery"]["status"] == "partial"
            unknown_history = ledger.model_context_messages()
            assert len(unknown_history) == 1
            assert "[2026-11-28T20:00:01.000+08:00]" in unknown_history[0]["content"]
            assert unknown_history[-1]["role"] == "assistant"
            assert "voice_delivery" in unknown_history[-1]["content"]
            assert FIRST_TEXT[:2] in unknown_history[-1]["content"]
            assert old.speech_id in harness.output._unresolved_stops
            ledger.commit_input("successor-turn", "后继用户正文")
            before = ledger.model_context_messages()
            settled_before = controller._settle_committed_turn.await_count
            silence_before = controller.on_silence_anchor.call_count
            successor_prefix = harness.output.delivered = {"turn_id":"successor-turn","text":"后继固定前缀"}
            harness.output.generation += 1
            settle_command = command
            reset = None
            if explicit_reset:
                reset = harness.output.request_cancel_all("reset")
                settle_command = controls.queue.get_nowait()
                assert settle_command["playback_key"] == key and settle_command["fade_ms"] == 0
                assert settle_command["stream_id"] == command["stream_id"]
            reply = stopped(settle_command)
            reply["samples"].update(source_sample_rate=1000,accepted_samples=80,played_samples=80,
                rendered_frames=80,output_frames=80,output_sample_rate=1000)
            assert controls.accept_result(reply) is (explicit_reset or not unknown_reply)
            assert not controls.accept_result(reply)
            if reset is not None:
                await reset
                late_original = {**reply, **{name:command[name] for name in ("command_id",)}}
                controls.accept_result(late_original)
            await asyncio.sleep(0)
            observed = await asyncio.gather(*harness.background, return_exceptions=True)
            assert any(isinstance(value, PlaybackOutcomeUnknown) for value in observed)
            after = ledger.model_context_messages()
            assert after == before
            speech = next(frame for frame in after if frame["role"] == "assistant")
            assert FIRST_TEXT[:2] in speech["content"]
            assert "[2026-11-28T20:00:01.000+08:00]" in speech["content"]
            original_entry = next(entry for entry in ledger.entries if entry.kind == "speech")
            assert original_entry.metadata["occurred_at"] == "2026-11-28T20:00:01+08:00"
            assert len(ledger.delivery_records) == 1
            assert len([line for line in ledger.conversation.entries if line.get("speech_id") == old.speech_id]) == 1
            assert old.speech_id not in harness.output._unresolved_stops
            assert ledger.delivery_records[0]["delivery"]["status"] == "partial"
            assert harness.output.delivered is successor_prefix
            assert controller._settle_committed_turn.await_count == settled_before
            assert controller.on_silence_anchor.call_count == silence_before
            assert len(harness.tts.sessions) == 1
            cached = cached_runtime.snapshot(include_history=True)["outputs"]
            assert len(cached) == 1 and cached[0]["delivery"]["heard_text"] == FIRST_TEXT[:2]
            assert cached[0]["occurred_at"] == "2026-11-28T20:00:01+08:00"
            assert not cached[0].get("late_delivery")
            cached_runtime._wake.assert_not_called()
            cached_runtime._notify_research.assert_not_awaited()
            await asyncio.gather(*server._conversation_tasks)
            await asyncio.sleep(0)
            public = [item for item in forwarded if item["type"] == "speech.completed"
                      and item["payload"].get("late_delivery") is True]
            assert public == []
        finally:
            controls.close()
            await harness.close()
            forwarding.cancel()
            await asyncio.gather(forwarding, return_exceptions=True)
    asyncio.run(scenario())


def test_empty_local_audio_queue_does_not_open_device_output_boundary():
    async def scenario():
        harness = ContinuationHarness(device_latency_ms=40)
        try:
            first = await harness.first()
            harness.render()
            progress = harness.player.progress(first.workspace.playback_key)
            assert progress["buffered_ms"] == 0
            assert progress["output_estimated_ms"] < progress["enqueued_ms"]
            assert await harness.output.begin(harness.identity, harness.turn_id) is None
            assert len(harness.tts.sessions) == 1
            await asyncio.wait_for(asyncio.shield(first.task), HANDOFF_TIMEOUT_SECONDS)
            assert first.snapshot.output_estimated_ms == first.snapshot.enqueued_ms
            assert not harness.output.busy
        finally:
            await harness.close()
    asyncio.run(scenario())


def test_settlement_stays_busy_and_rejected_request_is_never_replayed():
    async def scenario():
        harness = ContinuationHarness()
        runtime = _agent(harness)
        try:
            first = await harness.first()
            harness.settlement_gate = asyncio.Event()
            harness.render()
            await asyncio.wait_for(harness.settlement_started.wait(), HANDOFF_TIMEOUT_SECONDS)
            assert harness.output.busy
            assert harness.output.speak_snapshot["queue_status"] == "continuation"
            state = StreamedSpeechAdmissionState(
                harness.identity, harness.turn_id, dict(harness.output.speak_snapshot),
                0, None, False, None)
            decision = SpeechDecision("speak", "calm", SUFFIX_TEXT)
            await queue_streamed_speech(runtime, state, decision, SUFFIX_TEXT[:1])
            assert state.rejected
            assert await harness.output.begin(harness.identity, harness.turn_id) is None
            harness.settlement_gate.set()
            await asyncio.wait_for(asyncio.shield(first.task), HANDOFF_TIMEOUT_SECONDS)
            await queue_streamed_speech(runtime, state, decision, SUFFIX_TEXT, final=True)
            assert state.speech_handle is None
            assert len(harness.tts.sessions) == 1
            # 新请求可以空闲创建，但仍遵守用户讲话的播放保持。
            harness.runtime.user_speaking = True
            fresh = await harness.output.begin(harness.identity, harness.turn_id)
            await fresh.feed(SUFFIX_TEXT)
            await fresh.finish()
            assert not fresh.playback_ready.is_set()
            assert await harness.output.begin(harness.identity, harness.turn_id) is None
            harness.runtime.user_speaking = False
            harness.output.release_held()
            await harness.wait_for_drain(fresh)
            harness.render()
            await asyncio.wait_for(asyncio.shield(fresh.task), HANDOFF_TIMEOUT_SECONDS)
        finally:
            await harness.close()
    asyncio.run(scenario())


def test_cancel_with_text_replaces_busy_output_and_rejects_old_audio(monkeypatch):
    # 固定播放器时钟，避免机器负载决定本例是提前衔接还是旧音已自然到期。
    player_clock = [100.0]
    monkeypatch.setattr("voice_terminal.audio.player.time", SimpleNamespace(
        monotonic=lambda: player_clock[0], perf_counter=lambda: player_clock[0]))
    async def scenario():
        harness = ContinuationHarness()
        runtime = _agent(harness)
        try:
            first = await harness.first()
            assert harness.render(20) == b"\x01\x00" * 20
            decision = DecisionEnvelope(SpeechDecision("cancel", "calm", "我刚才听错了，改口。"), ())
            await runtime._apply_decision_v06(harness.identity, harness.turn_id, decision)
            replacement = harness.output.handle
            await harness.wait_for_drain(replacement)
            harness.player.enqueue(first.workspace.playback_key, b"\x09\x00" * 80)
            # 替换现在保留有限旧音淡出，再淡入后继；迟到的旧0x09采样仍必须拒收。
            rendered = harness.render() + harness.render()
            samples = [int.from_bytes(rendered[i:i + 2], "little", signed=True)
                       for i in range(0, len(rendered), 2)]
            assert set(samples) <= {0, 1, 2}
            assert samples[60:110] == [2] * 50
            assert samples[110:] == [0] * 50
            assert harness.player.progress(replacement.workspace.playback_key)["played_ms"] == 80
            # 回调提交的采样仍占据输出时间；推进设备尾部时钟后才等待真实结算。
            player_clock[0] += .16
            await asyncio.wait_for(asyncio.shield(replacement.task), HANDOFF_TIMEOUT_SECONDS)
            assert first.reason == "replaced"
            assert harness.records[-1]["text"] == "我刚才听错了，改口。"
        finally:
            await harness.close()
    asyncio.run(scenario())


def test_late_same_turn_decision_uses_settled_prefix_without_replaying_it():
    async def scenario():
        harness = ContinuationHarness()
        try:
            conversation = ConversationRuntime()
            conversation.begin_turn(harness.turn_id)
            harness.identity = (conversation.conversation_id, "request")
            registry = SimpleNamespace(begin_turn=lambda _turn: None, action_definitions=lambda: [])
            runtime = AgentEpisodeRuntime(
                None, registry, harness.output, harness.runtime.emit,
                conversation=conversation, ledger=SessionLedger(),
            )
            runtime.episode_id = conversation.conversation_id
            runtime.last_turn_id = harness.turn_id

            first = await harness.first()
            harness.render()
            await asyncio.wait_for(asyncio.shield(first.task), HANDOFF_TIMEOUT_SECONDS)
            # 窗口结束后才恢复普通新播报；缩短截止时间避免测试真实等待一秒。
            first.continuation_deadline = time.monotonic() - 1
            first.continuation_signal.set()
            assert harness.output.speak_snapshot["queue_status"] == "empty"
            assert harness.output.speak_snapshot["delivered_text"] == FIRST_TEXT

            decision = DecisionEnvelope(SpeechDecision("speak", "calm", FIRST_TEXT + SUFFIX_TEXT), ())
            await runtime._apply_decision_v06(harness.identity, harness.turn_id, decision)
            successor = harness.output.handle
            await harness.wait_for_drain(successor, HANDOFF_TIMEOUT_SECONDS)
            assert harness.tts.sessions[1].sent == [SUFFIX_TEXT]
            harness.render()
            await asyncio.wait_for(asyncio.shield(successor.task), HANDOFF_TIMEOUT_SECONDS)
            assert harness.output.delivered["text"] == FIRST_TEXT + SUFFIX_TEXT
        finally:
            await harness.close()

    asyncio.run(scenario())


def test_request_created_while_busy_cannot_start_after_playback_finishes():
    async def scenario():
        harness = ContinuationHarness()
        runtime = _agent(harness)
        try:
            first = await harness.first()
            state = StreamedSpeechAdmissionState(
                harness.identity, harness.turn_id, dict(harness.output.speak_snapshot),
                len(FIRST_TEXT), None, True, None)
            # 模型尚未返回文本，旧播报已播放并结算；仍按请求时的忙碌边界拒绝。
            harness.render()
            await asyncio.wait_for(asyncio.shield(first.task), HANDOFF_TIMEOUT_SECONDS)
            decision = SpeechDecision("speak", "calm", FIRST_TEXT + SUFFIX_TEXT)
            await queue_streamed_speech(runtime, state, decision, decision.text, final=True)
            assert state.rejected and state.speech_handle is None
            assert len(harness.tts.sessions) == 1
        finally:
            await harness.close()
    asyncio.run(scenario())


def test_concurrent_begin_confirms_idle_after_async_preparation():
    async def scenario():
        harness = ContinuationHarness()
        entered = 0
        both_entered = asyncio.Event()
        release = asyncio.Event()
        async def prepare():
            nonlocal entered
            entered += 1
            if entered == 2:
                both_entered.set()
            await release.wait()
        harness.output.controller._on_model_speech_accepted = prepare
        try:
            tasks = [asyncio.create_task(harness.output.begin(harness.identity, harness.turn_id))
                     for _ in range(2)]
            await asyncio.wait_for(both_entered.wait(), READY_TIMEOUT_SECONDS)
            release.set()
            handles = await asyncio.gather(*tasks)
            assert sum(handle is not None for handle in handles) == 1
            accepted = next(handle for handle in handles if handle is not None)
            await accepted.feed(FIRST_TEXT)
            await accepted.finish()
            await harness.wait_for_drain(accepted)
            harness.render()
            await asyncio.wait_for(asyncio.shield(accepted.task), HANDOFF_TIMEOUT_SECONDS)
            assert len(harness.tts.sessions) == 1
        finally:
            await harness.close()
    asyncio.run(scenario())
