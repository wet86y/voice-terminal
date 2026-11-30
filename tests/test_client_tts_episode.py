"""Full speech-owner settlement: direct output never uses host empty-PCM retry."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from tests.test_speech_continuation import ContinuationHarness
from voice_terminal.devices.client_tts import RemoteClientTtsOutbox
from voice_terminal.devices.media_protocol import create_tts_control
from voice_terminal.devices.registry import InteractionLease
from voice_terminal.providers.client_tts import ClientAwareMiniMaxTtsClient
from voice_terminal.tts.router import TtsBackendRouter


def _install_backend(harness, client):
    router = TtsBackendRouter(remote=client, backend="minimax")
    harness.tts = router
    harness.output.tts = router
    harness.output.controller.tts = router


@pytest.mark.parametrize("provider_failed", [False, True])
def test_real_direct_episode_settles_once_without_host_empty_pcm_retry(provider_failed):
    async def scenario():
        harness = ContinuationHarness()
        lease = InteractionLease(device_id="client-a", interaction_generation=4,
                                 connection_generation=2, executor_generation=3)
        outbox = RemoteClientTtsOutbox(lease=lease, core_session_id="core-a", stream_id="media-a")
        identity = dict(device_id=lease.device_id, core_session_id="core-a", stream_id="media-a",
                        connection_generation=2, executor_generation=3, interaction_generation=4)
        grants, requests, whole_eofs = [], [], []

        async def bind(_key, candidate):
            return candidate == lease

        provider_runtime = SimpleNamespace(active_remote_client_tts_outbox=lambda: (lease, outbox),
            bind_remote_playback_target=bind, _api_key=lambda _env: "fixture-service-key")
        config = SimpleNamespace(online_sample_rate=32000, sample_rate=32000, model="speech-2.8-hd",
            voice_id="voice-a", default_emotion="calm", api_key_env="MINIMAX_API_KEY",
            sentence_min_effective_chars=1)
        _install_backend(harness, ClientAwareMiniMaxTtsClient(runtime=provider_runtime, fallback=None, config=config))
        handle = await harness.output.begin(harness.identity, harness.turn_id)

        def receipt(kind, **values):
            outbox.accept_control(create_tts_control(kind, identity, **values))

        async def native_peer():
            while True:
                control = await outbox.next_control()
                if control is None:
                    return
                common = {name: control[name] for name in ("authorization_id", "playback_key")}
                if control["type"] == "media.tts.authorize":
                    grants.append(control)
                    receipt("media.tts.authorization_accepted", **common)
                elif control["type"] == "media.tts.request":
                    requests.append(control)
                    bound = dict(**common, request_id=control["request_id"], segment_index=control["segment_index"])
                    receipt("media.tts.accepted", **bound, accepted=True)
                    receipt("media.tts.started", **bound)

                    async def wait_committed():
                        # The text is locked before send_text awaits its native
                        # receipts. This scenario fails after that send returns.
                        while handle.sent_chars == 0 or handle.admission.sending:
                            await asyncio.sleep(0)

                    await asyncio.wait_for(wait_committed(), .5)
                    receipt("media.tts.output_progress", **bound, progress_sequence=1, generated_samples=3200,
                        accepted_samples=3200, played_samples=1600, buffered_samples=1600,
                        output_complete=False, device_time_us=100)
                    if provider_failed:
                        receipt("media.tts.failed", **bound, error="MiniMax 在线合成失败（错误码 1001）。",
                            accepted_samples=3200, played_samples=1600, buffered_samples=0,
                            output_complete=False, device_time_us=200)
                    else:
                        receipt("media.tts.segment_finished", **bound, text_chars=len(control["text"]),
                            start_sample=0, end_sample=3200)
                        receipt("media.tts.completed", **bound, total_samples=3200, playback_end_sample=3200,
                            accepted_samples=3200, played_samples=3200, buffered_samples=0,
                            output_complete=True, device_time_us=200)
                elif control["type"] == "media.tts.finish":
                    whole_eofs.append(control)
                    receipt("media.tts.finished", **common, success=True, end_sample=3200,
                        accepted_samples=3200, played_samples=3200, buffered_samples=0,
                        output_complete=True, device_time_us=300)

        peer = asyncio.create_task(native_peer())
        try:
            await handle.feed("客户端完整输出验收。")
            await handle.finish()
            await asyncio.wait_for(asyncio.shield(handle.task), 2)
            assert len(grants) == len(requests) == 1, "空的主机PCM计数不能重开已完成或失败的直放事务"
            assert len(harness.records) == 1
            assert not any(kind in {"TTS_EMPTY_AUDIO", "TTS_EMPTY_AUDIO_RETRY_FAILED"}
                           for kind, _payload in harness.events)
            assert handle.workspace.timings["tts_audio_bytes"] == 0
            assert handle.workspace.timings["tts_text_sent"] == 1
            record = harness.records[0]
            if provider_failed:
                assert record["status"] == "failed" and not whole_eofs
                assert handle.workspace.timings["playback_output_complete"] is False
                assert record["delivery"]["termination"] == "failed"
            else:
                assert record["status"] == "completed" and len(whole_eofs) == 1
                assert handle.reason is None
                assert handle.workspace.timings["tts_client_output_samples"] == 3200
                assert handle.workspace.timings["playback_output_complete"] is True
                assert record["delivery"]["status"] == "full"
                assert record["delivery"]["heard_text"] == handle.text
                assert harness.output.last_completed_speech["status"] == "completed"
        finally:
            await outbox.close()
            await asyncio.gather(peer, return_exceptions=True)
            await harness.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("source_turn_id", [None, "same-source-turn"])
def test_new_output_owner_does_not_reuse_retained_native_playback_facts(source_turn_id):
    """A core restart keeps client facts but creates a new output owner."""
    async def scenario():
        native_facts, keys = {}, []
        for index, samples in enumerate((3200, 6400)):
            harness = ContinuationHarness()
            if source_turn_id is None:
                harness.runtime.request_timing_snapshot = lambda _identity: {
                    "response_scope": "background", "user_response": False,
                    "events": ["DURABLE_VOICE_EVENT"],
                }
            lease = InteractionLease(device_id="client-a", interaction_generation=4,
                                     connection_generation=2, executor_generation=3)
            identity = dict(device_id="client-a", core_session_id=f"core-{index}",
                            stream_id=f"media-{index}", connection_generation=2,
                            executor_generation=3, interaction_generation=4)
            outbox = RemoteClientTtsOutbox(lease=lease, core_session_id=identity["core_session_id"],
                                          stream_id=identity["stream_id"])

            async def bind(_key, candidate):
                return candidate == lease

            runtime = SimpleNamespace(active_remote_client_tts_outbox=lambda: (lease, outbox),
                bind_remote_playback_target=bind, _api_key=lambda _env: "fixture-service-key")
            config = SimpleNamespace(online_sample_rate=32000, sample_rate=32000, model="speech-2.8-hd",
                voice_id="voice-a", default_emotion="calm", api_key_env="MINIMAX_API_KEY",
                sentence_min_effective_chars=1)
            _install_backend(harness, ClientAwareMiniMaxTtsClient(runtime=runtime, fallback=None, config=config))
            handle = await harness.output.begin(harness.identity, source_turn_id)
            keys.append(handle.workspace.playback_key)
            assert handle.turn_id == handle.workspace.turn_id == source_turn_id
            assert handle.output_generation == 1

            def receipt(kind, **values):
                return outbox.accept_control(create_tts_control(kind, identity, **values))

            async def native_peer():
                while (control := await outbox.next_control()) is not None:
                    common = {name: control[name] for name in ("authorization_id", "playback_key")}
                    if control["type"] == "media.tts.authorize":
                        receipt("media.tts.authorization_accepted", **common)
                    elif control["type"] == "media.tts.request":
                        bound = dict(**common, request_id=control["request_id"], segment_index=control["segment_index"])
                        receipt("media.tts.accepted", **bound, accepted=True)
                        receipt("media.tts.started", **bound)
                        while handle.sent_chars == 0:
                            await asyncio.sleep(0)
                        if control["playback_key"] in native_facts:
                            old = native_facts[control["playback_key"]]
                            receipt("media.tts.failed", **bound, error="播放键已结束，不能复用。",
                                    accepted_samples=old, played_samples=old, buffered_samples=0,
                                    output_complete=True, device_time_us=200)
                            continue
                        receipt("media.tts.output_progress", **bound, progress_sequence=1,
                                generated_samples=samples, accepted_samples=samples, played_samples=0,
                                buffered_samples=samples, output_complete=False, device_time_us=100)
                        receipt("media.tts.segment_finished", **bound, text_chars=len(control["text"]),
                                start_sample=0, end_sample=samples)
                        receipt("media.tts.completed", **bound, total_samples=samples,
                                playback_end_sample=samples, accepted_samples=samples, played_samples=samples,
                                buffered_samples=0, output_complete=True, device_time_us=200)
                    elif control["type"] == "media.tts.finish":
                        native_facts[control["playback_key"]] = samples
                        receipt("media.tts.finished", **common, success=True, end_sample=samples,
                                accepted_samples=samples, played_samples=samples,
                                buffered_samples=0, output_complete=True, device_time_us=300)

            peer = asyncio.create_task(native_peer())
            try:
                await handle.feed("重启后的独立后台播报。")
                await handle.finish()
                await asyncio.wait_for(asyncio.shield(handle.task), 2)
                assert len(harness.records) == 1
                assert harness.records[0]["status"] == "completed"
                assert harness.records[0]["delivery"]["status"] == "full"
                assert handle.workspace.timings["tts_client_output_samples"] == samples
                assert len(native_facts) == index + 1
            finally:
                await outbox.close()
                await asyncio.gather(peer, return_exceptions=True)
                await harness.close()
        assert keys[0] != keys[1]

    asyncio.run(scenario())


@pytest.mark.parametrize("retry_has_pcm", [False, True])
def test_host_minimax_empty_pcm_still_gets_exactly_one_real_retry(retry_has_pcm):
    async def scenario():
        harness = ContinuationHarness()

        class Session:
            bidi = True
            completed_segments = 0

            def __init__(self, emit_audio):
                self.emit_audio = emit_audio
                self.received_bytes = 0
                self.sent = []
                self.audio = asyncio.Queue()
                self.closed = False
                self.generation_finished = False

            @property
            def reusable(self):
                return not self.closed and not self.generation_finished

            async def start(self):
                pass

            async def send_text(self, text):
                self.sent.append(text)
                if self.emit_audio:
                    pcm = b"\x01\x00" * 80
                    self.received_bytes += len(pcm)
                    await self.audio.put(pcm)

            async def audio_chunks(self):
                while True:
                    pcm = await self.audio.get()
                    if pcm is None:
                        return
                    yield pcm

            async def flush(self):
                self.generation_finished = True
                await self.audio.put(None)

            async def close(self):
                self.closed = True

        class Client:
            transport = "websocket_bidi"
            effective_scheduling = "direct"

            def __init__(self):
                self.sessions = []

            def session(self, **_kwargs):
                session = Session(retry_has_pcm and len(self.sessions) == 1)
                self.sessions.append(session)
                return session

        client = Client()
        _install_backend(harness, client)
        handle = await harness.output.begin(harness.identity, harness.turn_id)

        async def drain_player():
            while True:
                await harness.player.drain_started.get()
                harness.render()

        drain = asyncio.create_task(drain_player())
        try:
            await handle.feed("主机合成空音频重试。")
            await handle.finish()
            await asyncio.wait_for(asyncio.shield(handle.task), 2)
            assert len(client.sessions) == 2
            assert [session.sent for session in client.sessions] == [[handle.text], [handle.text]]
            retry_events = [kind for kind, _payload in harness.events if kind.startswith("TTS_EMPTY_AUDIO")]
            assert retry_events == (["TTS_EMPTY_AUDIO"] if retry_has_pcm else
                                    ["TTS_EMPTY_AUDIO", "TTS_EMPTY_AUDIO_RETRY_FAILED"])
            assert harness.records[0]["status"] == ("completed" if retry_has_pcm else "failed")
            assert handle.workspace.timings["tts_audio_bytes"] == (160 if retry_has_pcm else 0)
        finally:
            drain.cancel()
            await asyncio.gather(drain, return_exceptions=True)
            await harness.close()

    asyncio.run(scenario())
