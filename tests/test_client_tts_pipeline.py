"""Client TTS direct playback（客户端直放流水线）回归：等待真实设备输出证据。"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest

from tests.test_sentence_scheduling import _sentence_output_harness
from voice_terminal.devices.client_tts import RemoteClientTtsOutbox, RemoteClientTtsSession
from voice_terminal.devices.media_protocol import create_tts_control
from voice_terminal.devices.registry import InteractionLease
from voice_terminal.providers.client_tts import ClientAwareMiniMaxTtsClient
from voice_terminal.tts.controls import SpeechControls


class _DirectSession:
    direct_playback = True
    bidi = True
    reusable = False
    sample_rate = 32_000

    def __init__(self, *, enough_output: bool = True) -> None:
        self.enough_output = enough_output
        self.sent: list[str] = []
        self.accepted = asyncio.Event()
        self.finished = asyncio.Event()
        self.closed = False
        self.first_audio_ready_at = None
        self.progress = {
            "accepted_samples": 0, "played_samples": 0, "buffered_samples": 0,
            "output_complete": False, "device_time_us": 0,
        }

    async def start(self) -> None:
        return None

    async def send_text(self, text: str) -> None:
        self.sent.append(text)
        self.accepted.set()

    async def wait_for_segment(self, index: int) -> dict[str, int]:
        await self.finished.wait()
        samples = 3_200 if self.enough_output else 100
        self.first_audio_ready_at = time.monotonic()
        return {
            "index": index, "text_chars": len(self.sent[index]),
            "end_received_bytes": samples * 2, "start_sample": 0, "end_sample": samples,
        }

    async def audio_chunks(self):
        raise AssertionError("direct playback must not request PCM from the server pipeline")
        yield b""

    def playback_progress(self):
        return dict(self.progress)

    async def flush(self) -> None:
        await self.finished.wait()

    async def wait_until_output_complete(self, *, timeout_seconds: float = 120.0):
        await asyncio.wait_for(self.finished.wait(), timeout=timeout_seconds)
        return dict(self.progress)

    async def close(self) -> None:
        self.closed = True


class _DirectClient:
    transport = "websocket_bidi"
    scheduling = "direct"
    effective_scheduling = "direct"
    direct_playback = True
    sample_rate = 32_000
    playback_startup_buffer_ms = 0
    playback_resume_buffer_ms = 0
    sentence_prefetch_ms = 3_000
    sentence_tick_ms = 50
    sentence_min_effective_chars = 10

    def __init__(self, session: _DirectSession) -> None:
        self.instance = session

    def session(self, **_kwargs) -> _DirectSession:
        return self.instance


def _pipe(*, enough_output: bool = True):
    output, handle, _old_session, player = _sentence_output_harness(min_effective_chars=1)
    player.diagnostics = {}
    output.controller.state = type("State", (), {"current": {}})()
    session = _DirectSession(enough_output=enough_output)
    client = _DirectClient(session)
    output.tts = client
    handle.tts_client = client
    handle.tts_backend = "minimax"
    handle.text = "客户端直放必须等待设备回执。"
    return output, handle, session, player


def test_direct_pipeline_does_not_read_pcm_or_finish_before_device_receipt() -> None:
    async def scenario():
        output, handle, session, player = _pipe()
        handle.input_activation = 7

        async def deltas():
            yield handle.text
            yield None

        running = asyncio.create_task(output._play_stream(
            handle.workspace, handle.workspace.token, deltas(), speech_id=handle.speech_id, handle=handle,
        ))
        try:
            await asyncio.wait_for(session.accepted.wait(), 2)
            await asyncio.sleep(0.02)
            assert not running.done()
            assert player.buffered_ms == 0
            assert output.short_reply_anchor is None
            assert session.closed is False
            session.progress.update({
                "accepted_samples": 3_200, "played_samples": 3_200,
                "buffered_samples": 0, "output_complete": True, "device_time_us": 12_000,
            })
            session.finished.set()
            await asyncio.wait_for(running, 2)
            assert session.sent == [handle.text]
            assert session.closed is True
            assert handle.workspace.timings["tts_audio_bytes"] == 0
            assert handle.workspace.timings["tts_client_output_samples"] == 3_200
            assert handle.workspace.timings["playback_output_complete"] is True
            assert output.short_reply_anchor == (7, handle.workspace.timings["playback_output_completed_at"])
            assert handle.workspace.playback_started is True
            assert handle.snapshot["precision"] == "device_time"
            assert output.state.current["tts_status"] == "FINISHED"
        finally:
            if not running.done():
                running.cancel()
            await asyncio.gather(running, return_exceptions=True)

    asyncio.run(scenario())


def test_direct_pipeline_rejects_short_device_output() -> None:
    async def scenario():
        output, handle, session, _player = _pipe(enough_output=False)
        handle.input_activation = 7

        async def deltas():
            yield handle.text
            yield None

        running = asyncio.create_task(output._play_stream(
            handle.workspace, handle.workspace.token, deltas(), speech_id=handle.speech_id, handle=handle,
        ))
        try:
            await asyncio.wait_for(session.accepted.wait(), 2)
            session.progress.update({
                "accepted_samples": 100, "played_samples": 100,
                "buffered_samples": 0, "output_complete": True, "device_time_us": 12_000,
            })
            session.finished.set()
            await asyncio.wait_for(running, 2)
            assert handle.workspace.timings["tts_audio_bytes"] == 0
            assert handle.workspace.timings["playback_output_complete"] is False
            assert output.short_reply_anchor is None
            assert output.state.current["tts_status"] == "DEGRADED"
        finally:
            if not running.done():
                running.cancel()
            await asyncio.gather(running, return_exceptions=True)

    asyncio.run(scenario())


def test_real_bound_provider_keeps_direct_receipts_and_one_authorization_across_control_changes():
    async def scenario():
        output, handle, _session, player = _sentence_output_harness(min_effective_chars=1)
        player.diagnostics = {}
        output.controller.state = SimpleNamespace(current={})
        lease = InteractionLease(device_id="client-a", interaction_generation=4,
            connection_generation=2, executor_generation=3)
        outbox = RemoteClientTtsOutbox(lease=lease, core_session_id="core-a", stream_id="media-a")

        async def bind(key, candidate):
            return key == handle.workspace.playback_key and candidate == lease

        runtime = SimpleNamespace(active_remote_client_tts_outbox=lambda: (lease, outbox),
            bind_remote_playback_target=bind, _api_key=lambda _env: "test-service-key")
        config = SimpleNamespace(online_sample_rate=32_000, sample_rate=32_000,
            model="speech-2.8-hd", voice_id="voice-a", default_emotion="calm",
            api_key_env="MINIMAX_API_KEY")
        handle.tts_client = ClientAwareMiniMaxTtsClient(runtime=runtime, fallback=None, config=config).bind_speech_client()
        handle.tts_backend = "minimax"
        first, second = "一" * 128 + "。", "二" * 128 + "。"
        handle.text = first + second
        first_complete = asyncio.Event()
        requests = []
        identity = dict(device_id=lease.device_id, core_session_id="core-a",
            connection_generation=2, executor_generation=3, interaction_generation=4, stream_id="media-a")

        def receipt(kind, **values):
            outbox.accept_control(create_tts_control(kind, identity, **values))

        async def native_client():
            grant = await outbox.next_control()
            assert grant["type"] == "media.tts.authorize"
            common = dict(authorization_id=grant["authorization_id"], playback_key=grant["playback_key"])
            receipt("media.tts.authorization_accepted", **common)
            for index in range(2):
                request = await outbox.next_control()
                assert request["type"] == "media.tts.request", "Controls must not rebuild the authorization"
                requests.append(request)
                bound = dict(**common, request_id=request["request_id"], segment_index=index)
                assert request["segment_index"] == index
                assert request["playback_start_sample"] == index * 3200
                receipt("media.tts.accepted", **bound, accepted=True)
                receipt("media.tts.started", **bound)
                end = (index + 1) * 3200
                receipt("media.tts.segment_finished", **bound, text_chars=len(request["text"]),
                    start_sample=index * 3200, end_sample=end)
                receipt("media.tts.output_progress", **bound, progress_sequence=1,
                    generated_samples=3200, accepted_samples=end, played_samples=end,
                    buffered_samples=0, output_complete=True, device_time_us=1000 + index * 100)
                receipt("media.tts.completed", **bound, total_samples=3200, playback_end_sample=end,
                    accepted_samples=end, played_samples=end, buffered_samples=0,
                    output_complete=True, device_time_us=1001 + index * 100)
                if index == 0:
                    first_complete.set()
            eof = await outbox.next_control()
            assert eof["type"] == "media.tts.finish"
            assert eof["segment_count"] == 2 and eof["end_sample"] == 6400
            receipt("media.tts.finished", **common, success=True, end_sample=6400,
                accepted_samples=6400, played_samples=6400, buffered_samples=0,
                output_complete=True, device_time_us=1200)
            revoked = await outbox.next_control()
            assert revoked["type"] == "media.tts.authorization_revoked"

        async def deltas():
            yield first
            await first_complete.wait()
            handle.speech_controls = SpeechControls(guidance="happy", speed=1.2, volume=.8)
            yield second
            yield None

        native = asyncio.create_task(native_client())
        try:
            await asyncio.wait_for(output._play_stream(handle.workspace, handle.workspace.token,
                deltas(), speech_id=handle.speech_id, handle=handle), 3)
            await asyncio.wait_for(native, 1)
            assert isinstance(handle.tts_session, RemoteClientTtsSession)
            assert [r["text"] for r in requests] == [first, second]
            assert [(r["speed"], r["volume"], r["emotion"]) for r in requests] == [
                (1., 1., "calm"), (1.2, .8, "happy")]
            assert handle.workspace.timings["tts_audio_bytes"] == 0
            assert handle.workspace.timings["tts_client_output_samples"] == 6400
            assert handle.workspace.timings["playback_output_complete"] is True
            assert output.state.current["tts_status"] == "FINISHED"
        finally:
            native.cancel()
            await asyncio.gather(native, return_exceptions=True)
            await outbox.close()

    asyncio.run(scenario())


def test_real_pipeline_prefetches_before_drain_and_keeps_only_one_successor():
    async def scenario():
        output, handle, _old, player = _sentence_output_harness(min_effective_chars=1)
        player.diagnostics = {}
        output.controller.state = SimpleNamespace(current={})
        lease = InteractionLease(device_id="client-a", interaction_generation=4,
                                 connection_generation=2, executor_generation=3)
        outbox = RemoteClientTtsOutbox(lease=lease, core_session_id="core-a", stream_id="media-a")

        async def bind(_key, candidate):
            return candidate == lease

        runtime = SimpleNamespace(active_remote_client_tts_outbox=lambda: (lease, outbox),
            bind_remote_playback_target=bind, _api_key=lambda _env: "fixture-service-key")
        config = SimpleNamespace(online_sample_rate=32000, sample_rate=32000,
            model="speech-2.8-hd", voice_id="voice-a", default_emotion="calm", api_key_env="MINIMAX_API_KEY",
            sentence_prefetch_ms=3000, sentence_tick_ms=1, sentence_min_effective_chars=1,
            first_clause_timeout_ms=400)
        handle.tts_client = ClientAwareMiniMaxTtsClient(runtime=runtime, fallback=None, config=config).bind_speech_client()
        handle.tts_backend = "minimax"
        handle.text = "第一句。第二句。第三句。"
        identity = dict(device_id=lease.device_id, core_session_id="core-a", connection_generation=2,
                        executor_generation=3, interaction_generation=4, stream_id="media-a")

        def receipt(kind, **values):
            outbox.accept_control(create_tts_control(kind, identity, **values))

        async def deltas():
            yield handle.text
            yield None

        running = asyncio.create_task(output._play_stream(handle.workspace, handle.workspace.token,
            deltas(), speech_id=handle.speech_id, handle=handle))
        try:
            grant = await asyncio.wait_for(outbox.next_control(), 1)
            common = dict(authorization_id=grant["authorization_id"], playback_key=grant["playback_key"])
            receipt("media.tts.authorization_accepted", **common)

            async def next_request(index):
                request = await asyncio.wait_for(outbox.next_control(), .5)
                assert request["type"] == "media.tts.request"
                assert request["segment_index"] == index
                assert request["playback_start_sample"] == index * 320000
                bound = dict(**common, request_id=request["request_id"], segment_index=index)
                receipt("media.tts.accepted", **bound, accepted=True)
                receipt("media.tts.started", **bound)
                receipt("media.tts.segment_finished", **bound, text_chars=len(request["text"]),
                        start_sample=index * 320000, end_sample=(index + 1) * 320000)
                return request, bound

            first, first_id = await next_request(0)
            receipt("media.tts.output_progress", **first_id, progress_sequence=1, generated_samples=320000,
                accepted_samples=12800, played_samples=0, buffered_samples=12800,
                output_complete=False, device_time_us=100)
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(outbox.next_control(), .02)
            # Only 400ms may be in the device; generation has a full 10s block ready.
            receipt("media.tts.output_progress", **first_id, progress_sequence=2, generated_samples=320000,
                accepted_samples=236800, played_samples=224000, buffered_samples=12800,
                output_complete=False, device_time_us=200)
            second, second_id = await next_request(1)
            assert not outbox.request(first["request_id"]).finished.is_set()
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(outbox.next_control(), .02)
            assert len(handle.admission.submitted_clauses) == 2
            receipt("media.tts.output_progress", **second_id, progress_sequence=1, generated_samples=320000,
                accepted_samples=556800, played_samples=544000, buffered_samples=12800,
                output_complete=False, device_time_us=400)
            # Device progress can prove the old audio played before its request
            # task retires. Do not race a third request into the two-task limit.
            await asyncio.sleep(.01)
            assert outbox._controls.empty() and len(handle.tts_session._requests) == 2
            receipt("media.tts.completed", **first_id, total_samples=320000, playback_end_sample=320000,
                accepted_samples=320000, played_samples=320000, buffered_samples=0,
                output_complete=True, device_time_us=300)
            third, third_id = await next_request(2)
            assert [first["text"], second["text"], third["text"]] == ["第一句。", "第二句。", "第三句。"]
            eof = await asyncio.wait_for(outbox.next_control(), .5)
            assert eof["type"] == "media.tts.finish" and eof["segment_count"] == 3
            assert eof["end_sample"] == 960000
            assert not running.done(), "EOF交接可早于设备排空，整轮成功必须继续等真实输出"
            for index, bound in ((1, second_id), (2, third_id)):
                end = (index + 1) * 320000
                receipt("media.tts.completed", **bound, total_samples=320000, playback_end_sample=end,
                    accepted_samples=end, played_samples=end, buffered_samples=0,
                    output_complete=True, device_time_us=500 + index * 100)
            receipt("media.tts.finished", **common, success=True, end_sample=960000,
                accepted_samples=960000, played_samples=960000, buffered_samples=0,
                output_complete=True, device_time_us=800)
            await asyncio.wait_for(running, 1)
            assert output.state.current["tts_status"] == "FINISHED"
            assert handle.workspace.timings["tts_client_output_samples"] == 960000
        finally:
            if not running.done():
                running.cancel()
            await asyncio.gather(running, return_exceptions=True)
            await outbox.close()

    asyncio.run(scenario())
