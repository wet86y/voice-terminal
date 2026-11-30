from __future__ import annotations

import asyncio
import hashlib
import json
import struct
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from voice_terminal.asr.client import AsrWorkerClient
from voice_terminal.asr.protocol import AudioChunk, AudioSegment
from voice_terminal.asr.worker import AsrWorkerEngine, handle_asr_connection
from voice_terminal.controller.realtime_controller import RealtimeController
from voice_terminal.screen_observation.coordinator import ObservationCycle
from voice_terminal.screen_observation.stream import MaterialDecoder
from tests.test_observation_coordinator import Transport
from voice_terminal.session.secondary_mailbox import SecondaryMailbox


def audio_metadata(sequence=1):
    return {"cycle_id": "cycle", "sequence": sequence, "endpoint": {"kind": "process_tree", "id": "123"},
            "device_from_us": 1_000_000, "device_to_us": 1_020_000,
            "discontinuity_before": False}


def test_program_audio_stream_binds_source_cycle_and_cursor():
    pcm=b"\x01\x00"*320
    header={"kind":"audio","sequence":1,"offset":0,"total":len(pcm),"metadata":audio_metadata()}
    decoder=MaterialDecoder("cycle",window={"process_id":123})
    assert decoder.accept(header,pcm)==("audio",1,audio_metadata(),pcm)
    assert decoder.accept(header,pcm) is None
    for identity,window,metadata in (("stale",{"process_id":123},audio_metadata()),
        ("cycle",{"process_id":124},audio_metadata()),("cycle",None,audio_metadata()),
        ("cycle",{"process_id":123},{**audio_metadata(),"device_to_us":1_000_000})):
        with pytest.raises(ValueError):
            MaterialDecoder(identity,window=window).accept({**header,"metadata":metadata},pcm)


def test_single_route_requires_settled_user_turn_and_no_lingering_speech():
    controller = SimpleNamespace(state=SimpleNamespace(listening=True, input_owner="asr"),
        _asr_queue=asyncio.Queue(), _asr_queue_overflow=False, _observation_idle=False,
        _active_input=False, _speech_start_sample=None, _observation_speech_until=0.)
    permit = lambda: RealtimeController.observation_audio_admission(controller)
    assert permit() is False  # 单独的静音状态尚未获得用户轮次收尾许可。
    controller._observation_idle = True
    controller._observation_speech_until = time.monotonic() + 1
    assert permit() is False  # 最长轮次结束时仍然讲话，保留用户优先。
    controller._observation_speech_until = 0.
    assert permit() is True
    controller._asr_queue.put_nowait(object())
    assert permit() is None  # 有待发送用户音频时，离线路也暂缓派发环境片段。


@pytest.mark.asyncio
async def test_program_audio_queue_retains_raw_on_failure_and_releases_empty_success(tmp_path,monkeypatch):
    cycle=ObservationCycle(tmp_path,Transport(),SecondaryMailbox(),device_id="remote",cycle_id="cycle",
        clock=SimpleNamespace(project_span=lambda *_:(1.,1.02,.001)),audio_admission=lambda:None)
    audio=cycle.audio
    class Recognizer:
        url="fixture"
        async def connect(self):pass
        async def close(self):pass
        async def transcribe_observation(self,*_,**__):return {"status":"complete","text":"","route":"offline"}
    audio._asr=Recognizer()
    try:
        await audio.receive(audio_metadata(),b"\x01\x00"*320)
        key=audio._pending[0][1]
        await audio._recognize("fixture",False)  # 用户准入撤销时保留原件。
        assert cycle.archive.storage.get_audio(key) and audio.processed_through==0
        audio.admission=lambda:("fixture",False)
        await audio._recognize("fixture",False)
        assert audio.processed_through==1 and not audio._pending
        assert cycle.archive.storage.status()["audio_pending_bytes"]==0
        assert cycle.archive.transcripts(0,3)==[]
    finally:await cycle.close()


@asynccontextmanager
async def recognition_clients(engine):
    import websockets

    finals = asyncio.Queue()

    async def on_user_result(message):
        if message["type"] != "asr.partial":
            finals.put_nowait(message)

    async def handle(socket):
        await handle_asr_connection(socket, engine)

    async with websockets.serve(handle, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/asr"
        program = AsrWorkerClient(url)
        user = AsrWorkerClient(url, on_result=on_user_result)
        await user.connect()
        try:
            yield program, user, finals
        finally:
            await program.close()
            await user.close()


@pytest.mark.asyncio
async def test_single_model_discards_active_program_result_for_mic_and_retries(tmp_path):
    engine = AsrWorkerEngine(model_dir=tmp_path, device="cpu")
    engine._model = SimpleNamespace(alive=True, clear_turn=lambda _: None, close=lambda: None)
    engine.punctuation = None
    started, release = threading.Event(), threading.Event()
    called = []

    def infer(turn, pcm, final):
        called.append((turn, final))
        if turn.startswith("observation/") and not final:
            started.set()
            assert release.wait(3)
        return ("节目" if turn.startswith("observation/") else "用户") if pcm else ""

    engine._infer_sync = infer
    samples = b"\x01\x00" * engine.chunk_stride_samples
    try:
        async with recognition_clients(engine) as (program, user, finals):
            assert await program.transcribe_observation(samples, allow_streaming=False) == {"status": "deferred"}
            pending = asyncio.create_task(program.transcribe_observation(samples, allow_streaming=True))
            assert await asyncio.to_thread(started.wait, 2)
            job = engine.observation_inference
            await user.send_audio(AudioChunk("user", samples))
            await user.send_audio(AudioChunk("user", b"", is_final=True))
            async with asyncio.timeout(2):
                while not job.task.cancelling():
                    await asyncio.sleep(0)
            assert not pending.done()
            release.set()
            assert await asyncio.wait_for(pending, 2) == {"status": "deferred"}
            assert (await asyncio.wait_for(finals.get(), 2))["text"] == "用户"
            assert [final for turn, final in called if turn == f"observation/{job.request_id}"] == [False]
            assert f"observation/{job.request_id}" not in engine._pending_audio_by_turn
            assert await program.transcribe_observation(samples, allow_streaming=True) == {
                "status": "complete", "route": "streaming", "text": "节目"}
    finally:
        release.set()
        engine.close()


@pytest.mark.asyncio
async def test_offline_program_submits_only_one_segment_until_user_refinement_finishes(tmp_path):
    engine = AsrWorkerEngine(model_dir=tmp_path, device="cpu", offline_model_dir=tmp_path, dual_pass_enabled=True)
    engine._model = SimpleNamespace(alive=True, clear_turn=lambda _: None, close=lambda: None)
    program_active, user_active = threading.Event(), threading.Event()
    release_program, release_user = threading.Event(), threading.Event()
    order = []
    called_hotwords = []

    class OfflineModel:
        alive = warmed = True
        device = "cpu"

        def __call__(self, pcm, *, hotwords, purpose):
            order.append((pcm, purpose))
            called_hotwords.append(hotwords)
            if pcm == b"\x01\x00":
                program_active.set()
                assert release_program.wait(3)
            if purpose == "conversation":
                user_active.set()
                assert release_user.wait(3)
            return {"text": "用户精修" if purpose == "conversation" else "节目", "complete": True}

    engine.offline.model = OfflineModel()
    try:
        async with recognition_clients(engine) as (program, user, finals):
            assert await program.transcribe_observation(b"\x01\x00", allow_streaming=True) == {"status": "deferred"}
            engine.offline.enabled = True
            pending = asyncio.create_task(program.transcribe_observation(b"\x01\x00", allow_streaming=False))
            assert await asyncio.to_thread(program_active.wait, 2)
            await user.send_audio(AudioSegment("user", b"\x02\x00", "segment", 0, 1, hotwords=("用户词",)))
            assert await program.transcribe_observation(b"\x03\x00", allow_streaming=False) == {"status": "deferred"}
            release_program.set()
            assert (await asyncio.wait_for(pending, 2))["route"] == "offline"
            assert await asyncio.to_thread(user_active.wait, 2)
            assert await program.transcribe_observation(b"\x03\x00", allow_streaming=False) == {"status": "deferred"}
            release_user.set()
            reply = await asyncio.wait_for(finals.get(), 2)
            assert (reply["type"], reply["text"]) == ("asr.refined", "用户精修")
            assert await program.transcribe_observation(b"\x03\x00", allow_streaming=False) == {
                "status": "complete", "text": "节目", "route": "offline"}
            assert order == [(b"\x01\x00", "observation"), (b"\x02\x00", "conversation"),
                             (b"\x03\x00", "observation")]
            assert called_hotwords == [None, ["用户词"], None]
    finally:
        release_program.set()
        release_user.set()
        engine.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_other_notice", [False, True])
async def test_observation_recalls_text_without_publishing_secondary_items(tmp_path, monkeypatch, has_other_notice):
    class ProgramRecognizer:
        def __init__(self, url):
            self.url = url
            self.inputs = []

        async def connect(self):
            pass

        async def transcribe_observation(self, pcm, *, allow_streaming):
            self.inputs.append(pcm)
            assert allow_streaming
            if len(self.inputs) == 1:
                return {"status": "deferred"}
            assert self.inputs[1] == self.inputs[0]
            return {"status": "complete", "text": "节目台词", "route": "streaming"}

        async def close(self):
            pass

    monkeypatch.setattr("voice_terminal.screen_observation.audio.AsrWorkerClient", ProgramRecognizer)
    clock = SimpleNamespace(due=lambda: False, project_span=lambda *_: (1.0, 1.02, 0.001))
    permit = None
    mailbox = SecondaryMailbox()
    if has_other_notice:
        mailbox.publish(source="test", kind="runtime_state", payload={"state": "unchanged"})
    original_mail = mailbox.snapshot()
    cycle = ObservationCycle(tmp_path, Transport(), mailbox, device_id="remote", cycle_id="cycle",
                             clock=clock, audio_admission=lambda: permit)
    try:
        await cycle.audio.receive(audio_metadata(), b"\x01\x00" * 320)
        assert cycle.audio.received_through == 1
        assert cycle.audio._recognition is None
        permit = ("ws://local", True)
        await cycle._poll_and_preserve()
        await cycle.audio._recognition
        assert cycle.audio.processed_through == 0
        assert mailbox.snapshot() == original_mail
        await cycle._poll_and_preserve()
        await cycle.audio._recognition
        assert cycle.audio.processed_through == 1
        assert mailbox.snapshot() == original_mail
        assert cycle.query(start=1, end=2)["audio_transcripts"][0]["endpoint"] == {"kind": "process_tree", "id": "123"}
        mailbox.consume(mailbox.snapshot())
        assert cycle.query(start=1, end=2)["audio_transcripts"][0]["text"] == "节目台词"
    finally:
        await cycle.close()
    assert not mailbox.snapshot()
    assert cycle.audio.query(start=1, end=2)["audio_transcripts"] == []
