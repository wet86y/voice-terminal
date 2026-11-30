"""Continuous input survives slow output receipts and resource cleanup."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from voice_terminal.agent.options import AgentOptions
from voice_terminal.audio.player import PcmPlayer
from voice_terminal.controller.episode_controller import EpisodeController
from voice_terminal.controller.episode_output import SpeechHandle
from voice_terminal.controller.input_ownership import InputOwnershipMixin
from voice_terminal.controller.options import InputOptions
from voice_terminal.core.event_bus import EventBus
from voice_terminal.core.state import RuntimeState
from voice_terminal.devices.media_protocol import AudioProcessingStatus, MediaFrame
from voice_terminal.devices.pcm_stream import PcmInputStream
from voice_terminal.devices.media_playback import MediaPlaybackControl
from voice_terminal.devices.registry import DeviceRegistry
from voice_terminal.devices.remote_capture import RemoteAudioCapture
from voice_terminal.devices.remote_session import RemoteDeviceSessionHub
from voice_terminal.devices.router import DeviceRouter
from voice_terminal.devices.task_journal import DeviceTaskJournal
from voice_terminal.kws.service import KwsDetection
from voice_terminal.providers.minimax_tts import MiniMaxTtsClient, MiniMaxTtsSession
from voice_terminal.session.ledger import SessionLedger
from voice_terminal.session.runtime import ConversationRuntime


class _Vad:
    def __init__(self):
        self.reset()

    def reset(self):
        self.frames = 0

    def feed(self, _pcm):
        self.frames += 1
        return SimpleNamespace(is_speech=True, speech_started=self.frames == 1,
                               speech_ended=False, speech_start_sample=0, speech_end_sample=None)


class _Kws:
    running = True
    error = None

    def __init__(self):
        self.frames = []

    def submit(self, frame):
        self.frames.append(frame)

    def poll(self):
        if len(self.frames) == 3:
            return KwsDetection("test-wake", 0, 160, self.frames[-1].captured_at)

    def reset(self):
        pass


async def _controller(*, player=None, tts=None, wake=False, registry=None, lease=None):
    origin = asyncio.get_running_loop().time()
    if registry is None:
        registry = DeviceRegistry()
        registry.connect("input-device", capabilities=("audio_stream",))
        lease = registry.prepare_switch("input-device", registry.generation)
        assert registry.commit_switch(lease)
    stream = PcmInputStream(stream_id="continuous-input", core_session_id="input-core",
        lease=lease, registry=registry, map_device_time=lambda value: (origin + value / 1e6, .001))
    capture = RemoteAudioCapture(stream)
    # Keep the original small budget: these tests must not pass merely because
    # a larger buffer hides a synchronous wait.
    capture.queue = asyncio.Queue(maxsize=6)
    await capture.start()
    events = []
    async def ready():
        return {}
    async def send(*_args):
        pass
    controller = EpisodeController(options=InputOptions(), agent_options=AgentOptions(),
        state=RuntimeState(), bus=EventBus(observe=events.append), history=SessionLedger(),
        conversation=ConversationRuntime(), capture=capture, kws=_Kws() if wake else None,
        vad=_Vad(), asr=SimpleNamespace(connected=True, health=ready, send_audio=send, send_finish=send), llm=None,
        tts=tts, player=player, wake_enabled=wake, wake_keyword="test-wake", wake_preroll_ms=0,
        vad_min_speech_ms=100, vad_end_silence_ms=200, max_turn_ms=60000,
        bridge_min_chars=6, bridge_max_chars=20, bridge_max_wait_ms=500, bridge_breaks="。！？")
    controller.state.listening = True
    controller.state.input_owner = "kws" if wake else "asr"
    controller.episode.episode_id = "test-conversation"
    controller._on_kws_activated = InputOwnershipMixin._on_kws_activated.__get__(controller)

    def frame(index):
        return MediaFrame(stream_id=stream.stream_id, sequence=index, start_sample=index * 320,
            sample_count=320, device_time_us=(index + 1) * 20000, payload=(index + 1).to_bytes(2, "little") * 320,
            device_id=lease.device_id, core_session_id="input-core",
            connection_generation=lease.connection_generation, executor_generation=lease.executor_generation,
            interaction_generation=lease.interaction_generation,
            audio_processing=AudioProcessingStatus("ready", True, True, 1, None))

    return controller, capture, events, frame


async def _stop(controller, *tasks):
    controller.state.listening = False
    pending = set(tasks) | set(controller._background)
    if controller._asr_sender is not None:
        pending.add(controller._asr_sender)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    if getattr(controller, "_wake_preparation", None) is not None:
        await controller._cancel_wake_preparation()
    await controller.capture.close()


async def _feed(controller, capture, frame, count):
    # A per-frame barrier makes a blocked consumer fail deterministically.
    # Source sample/time positions still advance at the normal 20 ms cadence.
    handled = asyncio.Queue()
    controller._handled_frames = handled
    handle = controller.handle_frame
    async def observe(value, **options):
        await handle(value, **options)
        if not options.get("_wake_replay"):
            handled.put_nowait(value.start_sample)
    controller.handle_frame = observe
    listener = asyncio.create_task(controller._listen_loop())
    try:
        for index in range(count):
            capture.accept_frame(frame(index))
            # Wake replay may recursively drain live frames; match the outer frame.
            while await asyncio.wait_for(handled.get(), 1) != index * 320:
                pass
        return listener
    except BaseException:
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
        raise


@pytest.mark.parametrize("mode,owner_only,paused_near_voice", [
    ("off", False, False), ("observe", False, False), ("filter", False, False),
    ("off", True, False), ("off", False, True),
])
def test_barge_in_keeps_complete_input_while_real_device_receipt_is_pending(tmp_path, mode, owner_only, paused_near_voice):
    async def run():
        registry = DeviceRegistry()
        journal = DeviceTaskJournal(tmp_path / "tasks.sqlite3")
        router = DeviceRouter(registry, journal, run_id="input-core")
        hub = RemoteDeviceSessionHub(router)
        connection = await hub.open("input-device", ["audio_stream"])
        lease = registry.prepare_switch("input-device", registry.generation)
        assert registry.commit_switch(lease)
        player = PcmPlayer(sample_rate=16000, channels=1, output_device=None)
        controller, capture, events, frame = await _controller(player=player, registry=registry, lease=lease)
        controller.speaker_mode = mode
        controller.owner_only_barge_in = owner_only
        # Owner-only mode uses the existing explicit wake grace, not a fake owner proof.
        controller.speaker_policy.activate("kws")
        output = controller.output
        h = SpeechHandle(output, ("test-conversation", "old-request"), "old-input", 0, "calm")
        h.task = asyncio.get_running_loop().create_future()
        h.workspace.playback_started = True
        h.state = "PLAYING"
        output.handle = h
        key = h.workspace.playback_key
        progress = dict(enqueued_ms=10000, played_ms=1000, buffered_ms=9000,
                        output_estimated_ms=1000, started=True, precision="device_time")
        player.allow(key)
        remote = MediaPlaybackControl({"device_id": "input-device", "core_session_id": "input-core",
            "connection_generation": connection.connection_generation,
            "executor_generation": connection.executor_generation,
            "interaction_generation": lease.interaction_generation, "stream_id": capture.stream_id},
            revoke_source=lambda *_args: None)
        remote.journal, remote.run_id = journal, "input-core"
        player.configure_remote_output(enqueue=lambda *args: None, is_bound=lambda value: value == key,
            progress=lambda _key: progress, buffered_ms=lambda _key: 9000,
            wait_until_complete=lambda *args: None, finish_stream=lambda *args: None,
            transactions=lambda _key: remote)
        player._remote_active_key = key
        polled, release = asyncio.Event(), asyncio.Event()
        receipts = []

        async def device():
            command = await asyncio.wait_for(remote.queue.get(), 1)
            assert command["operation"] == "stop"
            assert command["playback_key"] == key and command["fade_ms"] == 120
            assert command["stream_id"] == capture.stream_id
            polled.set()
            await release.wait()
            finished_at = round(asyncio.get_running_loop().time() * 1e6)
            result = {**{name: value for name, value in command.items()
                         if name not in {"successor_playback_key", "fade_ms"}},
                "type": "media.playback.result", "outcome": "applied",
                "snapshot": {**progress, "playback_key": key, "played_ms": 1120,
                    "output_estimated_ms": 1120, "buffered_ms": 0, "device_time_us": finished_at},
                "samples": {"playback_key": key, "source_sample_rate": 16000,
                    "accepted_samples": 160000, "played_samples": 17920, "rendered_frames": 160000,
                    "output_frames": 17920, "output_sample_rate": 16000, "output_generation": 1,
                    "input_finished": False, "output_complete": False,
                    "device_time_us": finished_at, "terminal_reason": "stopped"}}
            receipts.append(remote.accept_result(result))
            assert not remote.accept_result(result), "duplicate real terminal cannot re-settle the old owner"
            await asyncio.gather(*remote._persistence)
            assert journal.get(command["command_id"]).status == "succeeded"

        device_task = asyncio.create_task(device())
        listener = None
        try:
            source_frame = frame
            def near_frame(index):
                value = source_frame(index)
                return replace(value, audio_processing=AudioProcessingStatus("ready", False, True, 1, None)) \
                    if paused_near_voice and 10 <= index < 70 else value
            count = 100 if paused_near_voice else 75
            listener = await _feed(controller, capture, near_frame, count)
            await asyncio.wait_for(polled.wait(), 1)
            assert not device_task.done() and not h.playback_settlement_task.done()
            assert h.reason == "interrupted"
            assert "local_playback_revoked" in h.workspace.timings
            assert "local_playback_stopped" not in h.workspace.timings
            assert output.playback_hold_active
            assert capture.diagnostics["dropped_chunks"] == 0
            assert not [event for event in events if event.type == "error"]
            assert not controller.history.records
            assert controller.workspace.audio.start_sample == 0
            assert bytes(controller.workspace.audio.pcm) == b"".join(frame(i).payload for i in range(count))
            chunks = list(controller._asr_queue._queue)
            assert b"".join(chunk.pcm for chunk in chunks if hasattr(chunk, "pcm")) == bytes(controller.workspace.audio.pcm)
            release.set()
            await asyncio.wait_for(controller.episode._await_pending_output_cancellations(), 1)
            await device_task
            assert receipts == [True]
            assert h.snapshot.key == key
            assert not h.playback_outcome_unknown
            assert "local_playback_stopped" in h.workspace.timings
        finally:
            release.set()
            await _stop(controller, *([listener] if listener is not None else []), device_task)
            await hub.close("input-device", connection.connection_generation)
    asyncio.run(run())


def test_delayed_remote_wake_replay_preserves_live_stream_identity():
    async def run():
        controller, capture, events, frame = await _controller(wake=True)
        listener = None
        try:
            listener = await _feed(controller, capture, frame, 30)
            context = controller._wake_preparation
            assert context.drained.is_set()
            assert not controller._remote_audio_retired_identities
            assert controller._remote_audio_processing_identity[-1] == "continuous-input"
            assert not [event for event in events if event.type == "error" and event.payload["code"] != "WAKE_CUE_FAILED"]
            assert capture.diagnostics["dropped_chunks"] == 0
            assert controller.workspace.audio.start_sample == 160
            assert bytes(controller.workspace.audio.pcm) == frame(0).payload[320:] + b"".join(frame(i).payload for i in range(1, 30))
        finally:
            await _stop(controller, *([listener] if listener is not None else []))
    asyncio.run(run())


def test_context_preparation_during_kws_activation_keeps_asr_frames_moving():
    async def run():
        controller, capture, events, frame = await _controller(wake=True)
        controller._on_kws_activated = EpisodeController._on_kws_activated.__get__(controller)
        preparing, release, dispatched = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def prepare():
            preparing.set()
            await release.wait()

        async def schedule(*_args, **_kwargs):
            assert release.is_set()
            dispatched.set()

        controller.episode.prepare_context = prepare
        controller.episode.schedule_system_check = schedule
        listener = None
        try:
            listener = await _feed(controller, capture, frame, 30)
            await asyncio.wait_for(preparing.wait(), 1)
            assert not dispatched.is_set()
            assert controller._wake_preparation.drained.is_set()
            assert controller.workspace.audio.start_sample == 160
            assert bytes(controller.workspace.audio.pcm) == frame(0).payload[320:] + b"".join(frame(i).payload for i in range(1, 30))
            assert capture.diagnostics["dropped_chunks"] == 0
            assert not [event for event in events if event.type == "error" and event.payload["code"] != "WAKE_CUE_FAILED"]
            release.set()
            await asyncio.wait_for(dispatched.wait(), 1)
        finally:
            release.set()
            await _stop(controller, *([listener] if listener is not None else []))

    asyncio.run(run())


def test_cancelled_prewarm_detaches_before_slow_close_and_does_not_close_successor():
    async def run():
        tts = MiniMaxTtsClient(base_url="https://invalid.example", websocket_path="/tts", model="test", api_key="", transport="websocket")
        controller, capture, events, frame = await _controller(tts=tts)
        listener = await _feed(controller, capture, frame, 1)
        closing, release = asyncio.Event(), asyncio.Event()
        class Socket:
            async def close(self):
                closing.set()
                await release.wait()
        old = MiniMaxTtsSession(tts)
        old._socket = Socket()
        old._prewarmed = True
        tts._prewarm_session = old
        tts._prewarm_turn_id = controller.workspace.turn_id
        try:
            await asyncio.wait_for(controller._cancel_turn(reason="capture_gap"), 1)
            assert tts._prewarm_session is None
            await asyncio.wait_for(closing.wait(), 1)
            successor = MiniMaxTtsSession(tts)
            tts._prewarm_session = successor
            tts._prewarm_turn_id = "successor"
            # The listener continues with an intact new input while old close is pending.
            for index in range(1, 5):
                capture.accept_frame(frame(index))
                assert await asyncio.wait_for(controller._handled_frames.get(), 1) == index * 320
            assert controller.workspace is not None
            assert not controller.history.records
            assert not release.is_set()
            release.set()
            await asyncio.gather(*tuple(controller._tts_prewarm_cleanup))
            assert tts._prewarm_session is successor and not successor.closed
        finally:
            release.set()
            await _stop(controller, listener)
            await tts.close()
    asyncio.run(run())


@pytest.mark.parametrize("text", ["", "请等一下"])
def test_frame_error_is_not_a_capture_gap_or_an_empty_user_utterance(text):
    async def run():
        controller, capture, events, frame = await _controller()
        listener = await _feed(controller, capture, frame, 1)
        listener.cancel()
        await asyncio.gather(listener, return_exceptions=True)
        controller.workspace.raw_partial = text
        try:
            await controller._recover_input_continuity(controller._last_frame, reason="frame_processing_error",
                expected_start_sample=320, error=RuntimeError("controlled processing failure"))
            assert len(controller.history.records) == bool(text)
            if text:
                assert controller.history.records[-1].transcript == text
                assert controller.history.records[-1].delivery["termination"] == "frame_processing_error"
            errors = [event.payload for event in events if event.type == "error"]
            assert [error["code"] for error in errors] == ["AUDIO_INPUT_FRAME_FAILED"]
        finally:
            await _stop(controller)
    asyncio.run(run())


def test_unadmitted_input_does_not_probe_a_stale_unavailable_output():
    async def run():
        player = PcmPlayer(sample_rate=16000, channels=1, output_device=None)
        player.configure_remote_output(enqueue=lambda *args: None, is_bound=lambda key: key == "stale-output",
            progress=lambda _key: None, buffered_ms=lambda _key: 0, wait_until_complete=lambda *args: None,
            finish_stream=lambda *args: None, transactions=lambda _key: None)
        player._remote_active_key = "stale-output"
        controller, capture, events, frame = await _controller(player=player)
        controller.speaker_mode = "filter"
        listener = None
        try:
            listener = await _feed(controller, capture, frame, 15)
            assert not [event for event in events if event.type == "error"]
            assert not controller.history.records
            assert controller.workspace.audio.end_sample == 15 * 320
        finally:
            await _stop(controller, *([listener] if listener is not None else []))
    asyncio.run(run())


def test_unknown_barge_in_stop_remains_unknown_without_cancelling_user_input():
    async def run():
        player = PcmPlayer(sample_rate=16000, channels=1, output_device=None)
        controller, capture, events, frame = await _controller(player=player)
        output = controller.output
        handle = SpeechHandle(output, ("test-conversation", "old-request"), "old-input", 0, "calm")
        handle.task = asyncio.get_running_loop().create_future()
        handle.workspace.playback_started = True
        output.handle = handle
        key = handle.workspace.playback_key
        player.configure_remote_output(enqueue=lambda *args: None, is_bound=lambda value: value == key,
            progress=lambda _key: dict(enqueued_ms=10000, output_estimated_ms=1000, started=True),
            buffered_ms=lambda _key: 9000, wait_until_complete=lambda *args: None,
            finish_stream=lambda *args: None, transactions=lambda _key: None)
        player._remote_active_key = key
        listener = None
        try:
            listener = await _feed(controller, capture, frame, 50)
            await controller.episode._await_pending_output_cancellations()
            assert handle.playback_outcome_unknown
            assert handle.snapshot is None
            assert "原媒体连接不可用" in handle.playback_error
            assert "local_playback_stopped" not in handle.workspace.timings
            assert capture.diagnostics["dropped_chunks"] == 0
            assert not [event for event in events if event.type == "error"]
            assert not controller.history.records
            assert bytes(controller.workspace.audio.pcm) == b"".join(frame(i).payload for i in range(50))
        finally:
            await _stop(controller, *([listener] if listener is not None else []))
    asyncio.run(run())
