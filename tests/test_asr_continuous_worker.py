from __future__ import annotations

import asyncio
import base64
import json
import threading
import uuid
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
import websockets

from voice_terminal.asr.client import AsrWorkerClient
from voice_terminal.asr.worker import AsrWorkerEngine, handle_asr_connection


class StreamingModel:
    alive = True

    def __init__(self):
        self.windows = defaultdict(list)
        self.checkpoints = {}
        self.entered = threading.Event()
        self.release = threading.Event()
        self.release.set()

    def infer_stream_checkpoint(self, key, pcm, sample):
        self.entered.set()
        assert self.release.wait(3)
        self.windows[key].append(pcm)
        self.checkpoints[key, sample] = list(self.windows[key])
        return self.decode(pcm)

    def finalize_stream_checkpoint(self, key, pcm, source, sample):
        assert (source, sample) in self.checkpoints
        return self.decode(pcm)

    def infer_stream(self, key, pcm, final):
        assert final
        return self.decode(pcm)

    def clear_turn(self, key):
        self.windows.pop(key, None)
        for checkpoint in tuple(self.checkpoints):
            if checkpoint[0] == key:
                del self.checkpoints[checkpoint]

    def close(self):
        self.alive = False

    @staticmethod
    def decode(pcm):
        return "甲乙丙丁"[pcm[0] - 1] if pcm and pcm[0] else ""


class FakePunctuation:
    def generate(self, *, input, cache, data_type):
        cache.setdefault("windows", []).append(input)
        return [{"text": input}]


async def wait_until(predicate):
    async with asyncio.timeout(2):
        while not predicate():
            await asyncio.sleep(0)


@asynccontextmanager
async def recognizer():
    engine = AsrWorkerEngine(model_dir=Path("."), device="cpu", chunk_size=(0, 1, 0))
    engine._model = model = StreamingModel()
    engine.punctuation._load_attempted = True
    engine.punctuation.model = FakePunctuation()
    events = asyncio.Queue()
    identity = {"stream_id": uuid.uuid4().hex, "token": uuid.uuid4().hex}

    async def handler(socket):
        await handle_asr_connection(socket, engine)

    async with websockets.serve(handler, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        core = AsrWorkerClient(url, on_result=events.put)
        await core.connect()
        try:
            async with websockets.connect(url) as source:
                async def send(kind, **fields):
                    await source.send(json.dumps({"type": kind, **identity, **fields}))

                async def control(kind, **fields):
                    await core.send_stream({"type": kind, **identity, **fields})

                async def audio(start, marker, samples=None):
                    samples = engine.chunk_stride_samples if samples is None else samples
                    await send("stream.audio", start_sample=start,
                               pcm_base64=base64.b64encode(bytes([marker, 0]) * samples).decode())

                yield engine, model, events, identity, send, control, audio, source
        finally:
            model.release.set()
            await core.close()
    engine.close()


@pytest.mark.asyncio
async def test_source_receives_while_native_is_blocked_and_claim_excludes_prior_audio():
    async with recognizer() as (engine, model, events, identity, send, control, audio, source):
        stride, origin = engine.chunk_stride_samples, 100
        model.release.clear()
        await send("stream.start", origin_sample=origin)
        await audio(origin, 1)
        await wait_until(model.entered.is_set)
        await audio(origin + stride, 2)
        await source.send(json.dumps({"type": "health", "request_id": "source-barrier"}))
        reply = json.loads(await asyncio.wait_for(source.recv(), 1))
        assert reply["continuous_stream"] is True
        state = engine.continuous.streams[identity["stream_id"]]
        assert state.audio.end == origin + 2 * stride
        assert events.empty()

        model.release.set()
        await wait_until(lambda: state.base.cursor == origin + 2 * stride)
        assert engine.observation_route(allow_streaming=True) == "streaming"
        await control("stream.prime", start_sample=origin + stride)
        await wait_until(lambda: state.prime_lane is not None and bool(state.prime_lane.spans))
        assert events.empty()
        await control("stream.claim", turn_id="turn", generation=3, start_sample=origin + stride)
        partial = await asyncio.wait_for(events.get(), 1)
        assert (partial["type"], partial["text"], partial["generation"]) == ("asr.partial", "乙", 3)
        assert partial["segments"][0]["audio_start_sample"] == 0
        assert engine.observation_route(allow_streaming=True) is None

        await audio(origin + 2 * stride, 3)
        assert (await asyncio.wait_for(events.get(), 1))["text"] == "乙丙"
        await control("stream.finalize", turn_id="turn", generation=3, end_sample=origin + 2 * stride)
        final = await asyncio.wait_for(events.get(), 1)
        assert (final["type"], final["text"]) == ("asr.final", "乙。")
        assert final["end_sample"] == origin + 2 * stride
        assert final["latency"]["reused_checkpoint_sample"] == origin + 2 * stride
        assert final["latency"]["redecoded_samples"] == 0
        assert all(span["audio_end_sample"] <= stride for span in final["segments"])

        source_key = state.base.key
        await control("stream.release", turn_id="turn")
        await audio(origin + 3 * stride, 4)
        await wait_until(lambda: state.base.cursor == origin + 4 * stride)
        assert state.base.key == source_key
        assert len(model.windows[source_key]) == 4
        assert events.empty()


@pytest.mark.asyncio
async def test_claim_and_final_can_precede_source_and_wait_only_for_the_named_end():
    async with recognizer() as (engine, model, events, identity, send, control, audio, source):
        stride, origin = engine.chunk_stride_samples, 800
        await control("stream.claim", turn_id="turn", generation=7, start_sample=origin)
        await control("stream.finalize", turn_id="turn", generation=7, end_sample=origin + stride + 200)
        await wait_until(lambda: engine.continuous.claim_pending)
        await send("stream.start", origin_sample=origin)
        await audio(origin, 1)
        state = engine.continuous.streams[identity["stream_id"]]
        await wait_until(lambda: state.base is not None and state.base.cursor == origin + stride)
        assert events.empty()
        await audio(origin + stride, 2, samples=200)
        final = await asyncio.wait_for(events.get(), 1)
        assert final["text"] == "甲乙。"
        assert final["latency"]["redecoded_samples"] == 200
        await control("stream.release", turn_id="turn")
        await send("stream.stop")
        await wait_until(lambda: identity["stream_id"] not in engine.continuous.streams)
        assert events.empty()


@pytest.mark.asyncio
async def test_gap_revokes_source_and_reports_to_controller_and_source():
    async with recognizer() as (engine, model, events, identity, send, control, audio, source):
        await control("stream.claim", turn_id="turn", generation=4, start_sample=200)
        await wait_until(lambda: engine.continuous.claim_pending)
        await send("stream.start", origin_sample=200)
        await audio(201, 1)
        source_error = json.loads(await asyncio.wait_for(source.recv(), 1))
        core_error = await asyncio.wait_for(events.get(), 1)
        for error in (source_error, core_error):
            assert error["code"] == "ASR_STREAM_DISCONTINUITY"
            assert error["stream_id"] == identity["stream_id"]
        assert identity["stream_id"] not in engine.continuous.streams
        assert not model.windows


@pytest.mark.asyncio
async def test_release_during_native_recognition_prevents_late_result_and_stop_reclaims_caches():
    async with recognizer() as (engine, model, events, identity, send, control, audio, source):
        origin = 300
        await control("stream.claim", turn_id="turn", generation=11, start_sample=origin)
        await wait_until(lambda: engine.continuous.claim_pending)
        model.release.clear()
        await send("stream.start", origin_sample=origin)
        await audio(origin, 1)
        await wait_until(model.entered.is_set)
        await control("stream.release", turn_id="turn")
        await wait_until(lambda: not engine.continuous.claim_pending)
        await send("stream.stop")
        await wait_until(lambda: identity["stream_id"] not in engine.continuous.streams)
        model.release.set()
        await wait_until(lambda: not engine.continuous.drivers)
        assert events.empty()
        assert not model.windows
        assert not model.checkpoints


@pytest.mark.asyncio
@pytest.mark.parametrize("registered_by", [None, "core", "source"])
async def test_core_stop_fences_a_late_source_start(registered_by):
    async with recognizer() as (engine, model, events, identity, send, control, audio, source):
        stream_id = identity["stream_id"]
        if registered_by == "core":
            await control("stream.prime", start_sample=200)
        elif registered_by == "source":
            await send("stream.start", origin_sample=200)
        if registered_by is not None:
            await wait_until(lambda: stream_id in engine.continuous.streams)
        await control("stream.stop")
        await wait_until(lambda: stream_id in engine.continuous.retired)
        await wait_until(lambda: not engine.continuous.drivers)
        assert stream_id not in engine.continuous.streams

        await send("stream.stop")  # A second stop from the other socket is harmless.
        await send("stream.start", origin_sample=200)
        response = json.loads(await asyncio.wait_for(source.recv(), 1))
        assert response["code"] == "ASR_STREAM_EXPIRED"
        assert response["stream_id"] == stream_id
        assert events.empty()
