"""Source-clock recognition and independently authorized business turns."""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .protocol import STREAM_CHECKPOINT_WINDOWS, STREAM_SOURCE_TYPES, StreamMessage, asr_result

if TYPE_CHECKING:
    from .worker import AsrWorkerEngine

logger = logging.getLogger(__name__)
_NONZERO = re.compile(rb"[^\x00]")
_MAX_STREAMS = 8
_MAX_CLAIMS = 8


class StreamError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class AudioHistory:
    def __init__(self, origin: int, max_samples: int, trim_samples: int) -> None:
        self.start = self.end = origin
        self.max_samples = max_samples
        self.trim_samples = trim_samples
        self.pcm = bytearray()

    def append(self, start: int, pcm: bytes) -> None:
        if start != self.end:
            raise StreamError("ASR_STREAM_DISCONTINUITY", f"连续 ASR 预期位置 {self.end}，收到 {start}")
        self.end += len(pcm) // 2
        self.pcm.extend(pcm)
        excess = self.end - self.start - self.max_samples
        if excess >= self.trim_samples:
            del self.pcm[:excess * 2]
            self.start += excess

    def read(self, start: int, end: int) -> bytes:
        if not self.start <= start <= end <= self.end:
            raise StreamError("ASR_STREAM_RANGE_LOST", "连续 ASR 所需的采样范围已不可用")
        return bytes(memoryview(self.pcm)[(start - self.start) * 2:(end - self.start) * 2])

    def silent(self, start: int, end: int) -> bool:
        return (self.start <= start <= end <= self.end
                and _NONZERO.search(self.pcm, (start - self.start) * 2, (end - self.start) * 2) is None)


@dataclass(frozen=True)
class ContinuousWindow:
    text: str
    punctuation: Any
    latency: dict[str, float | int]


@dataclass(frozen=True)
class Checkpoint:
    sample: int
    punctuation: Any
    span_count: int


@dataclass
class DecoderLane:
    start: int
    key: str = field(default_factory=lambda: f"@stream/{uuid.uuid4().hex}")
    cursor: int = field(init=False)
    spans: list[tuple[int, int, str]] = field(default_factory=list)
    checkpoints: deque[Checkpoint] = field(default_factory=lambda: deque(maxlen=STREAM_CHECKPOINT_WINDOWS))

    def __post_init__(self) -> None:
        self.cursor = self.start


@dataclass
class Finalization:
    end: int
    padding: int
    received_ns: int = field(default_factory=time.monotonic_ns)
    replay: DecoderLane | None = None
    done: bool = False
    catchup_windows: int = 0


@dataclass
class Claim:
    turn_id: str
    generation: int
    start: int
    lane: DecoderLane | None = None
    published_spans: int = 0
    final: Finalization | None = None
    failed: bool = False


class SourceStream:
    def __init__(self, stream_id: str, token: str) -> None:
        self.stream_id = stream_id
        self.token = token
        self.source = None
        self.core = None
        self.send = None
        self.audio: AudioHistory | None = None
        self.origin: int | None = None
        self.base: DecoderLane | None = None
        self.scopes: dict[int, DecoderLane] = {}
        self.other_lanes: dict[str, DecoderLane] = {}
        self.prime_start: int | None = None
        self.prime_lane: DecoderLane | None = None
        self.claims: dict[str, Claim] = {}
        self.last_lane: DecoderLane | None = None
        self.ingress_ms: float | None = None
        self.ready = asyncio.Event()
        self.outgoing = asyncio.Event()
        self.outbox: OrderedDict[tuple[str, str], tuple[Claim | None, dict]] = OrderedDict()
        self.retired = False
        self.driver: asyncio.Task | None = None
        self.sender: asyncio.Task | None = None

    @property
    def claim_pending(self) -> bool:
        return any(not claim.failed and not (claim.final and claim.final.done) for claim in self.claims.values())


class ContinuousRecognition:
    """WebSocket handlers receive audio independently of native inference and result sends."""

    def __init__(self, engine: AsrWorkerEngine) -> None:
        self.engine = engine
        self.stride = engine.chunk_stride_samples
        self.max_turn = engine.sample_rate * 62
        self.retention = self.max_turn + engine.sample_rate * 3
        self.silence_rotation = engine.sample_rate * 8
        self.streams: dict[str, SourceStream] = {}
        self.retired: deque[str] = deque(maxlen=64)
        self.drivers: dict[asyncio.Task, SourceStream] = {}
        self.senders: dict[asyncio.Task, SourceStream] = {}

    @property
    def claim_pending(self) -> bool:
        return any(stream.claim_pending for stream in self.streams.values())

    def handle(self, message: StreamMessage, socket, send) -> None:
        kind, stream_id, token = message.kind, message.stream_id, message.token
        stream = self.streams.get(stream_id)
        if kind == "stream.stop":
            if stream is None:
                if stream_id not in self.retired:
                    self.retired.append(stream_id)
            elif (stream.token != token or (stream.core is not None
                                            and socket is not stream.source and socket is not stream.core)):
                raise StreamError("ASR_STREAM_OWNER", "连续 ASR 停止请求与来源归属不匹配")
            else:
                error = (StreamError("ASR_STREAM_STOPPED", "连续 ASR 来源已停止")
                         if socket is stream.source and stream.claim_pending else None)
                self._retire(stream, error)
            return
        if stream is None:
            if kind == "stream.release":
                return
            if stream_id in self.retired or kind == "stream.audio":
                raise StreamError("ASR_STREAM_EXPIRED", "连续 ASR 来源已结束")
            if len(self.streams) >= _MAX_STREAMS:
                raise StreamError("ASR_STREAM_CAPACITY", "连续 ASR 来源暂存已满")
            stream = self.streams[stream_id] = SourceStream(stream_id, token)
            stream.driver = asyncio.create_task(self._drive(stream), name="asr-continuous-inference")
            self.drivers[stream.driver] = stream
            stream.driver.add_done_callback(self.drivers.pop)
        if token != stream.token:
            raise StreamError("ASR_STREAM_OWNER", "连续 ASR 来源凭据不匹配")

        if kind in STREAM_SOURCE_TYPES:
            self._source(stream, message, socket)
        else:
            if stream.source is socket or (stream.core is not None and stream.core is not socket):
                raise StreamError("ASR_STREAM_OWNER", "连续 ASR 控制连接不匹配")
            if stream.core is None:
                stream.core, stream.send = socket, send
                stream.sender = asyncio.create_task(self._send_results(stream), name="asr-continuous-results")
                self.senders[stream.sender] = stream
                stream.sender.add_done_callback(self.senders.pop)
            self._control(stream, message)
        stream.ready.set()

    def _source(self, stream: SourceStream, message: StreamMessage, socket) -> None:
        kind = message.kind
        if kind == "stream.start" and stream.source is None and stream.core is not socket:
            stream.source, stream.origin = socket, message.sample
            stream.audio = AudioHistory(message.sample, self.retention, self.stride)
            stream.base = DecoderLane(message.sample)
            return
        if stream.source is not socket:
            raise StreamError("ASR_STREAM_OWNER", "连续 ASR 音频连接不匹配")
        if kind == "stream.start":
            if stream.origin != message.sample:
                raise StreamError("ASR_STREAM_DISCONTINUITY", "连续 ASR 起始位置已改变")
        else:
            stream.audio.append(message.sample, message.pcm)
            if message.sent_at_monotonic_ns is not None:
                elapsed = time.monotonic_ns() - message.sent_at_monotonic_ns
                stream.ingress_ms = elapsed / 1_000_000 if 0 <= elapsed <= 600_000_000_000 else None

    def _control(self, stream: SourceStream, message: StreamMessage) -> None:
        kind, turn_id = message.kind, message.turn_id
        if kind == "stream.prime":
            stream.prime_start, stream.prime_lane = message.sample, None
        elif kind == "stream.claim":
            existing = stream.claims.get(turn_id)
            if existing is not None:
                if (existing.generation, existing.start) != (message.generation, message.sample):
                    raise StreamError("ASR_STREAM_OWNER", "连续 ASR 轮次归属已建立")
                return
            if len(stream.claims) >= _MAX_CLAIMS:
                raise StreamError("ASR_STREAM_CAPACITY", "连续 ASR 轮次暂存已满")
            stream.claims[turn_id] = Claim(turn_id, message.generation, message.sample)
        elif kind == "stream.release":
            claim = stream.claims.pop(turn_id, None)
            if claim is not None and stream.prime_start == claim.start:
                stream.prime_start = stream.prime_lane = None
            for key in tuple(stream.outbox):
                if key[0] == turn_id:
                    stream.outbox.pop(key, None)
        else:
            claim = stream.claims.get(turn_id)
            if claim is None or claim.generation != message.generation:
                raise StreamError("ASR_STREAM_OWNER", "连续 ASR 收尾与认领代次不匹配")
            if not claim.start <= message.sample <= claim.start + self.max_turn:
                raise StreamError("ASR_STREAM_RANGE_LOST", "连续 ASR 结束位置超出轮次范围")
            if claim.final is None or (claim.final.end, claim.final.padding) != (message.sample, message.padding_samples):
                claim.final = Finalization(message.sample, message.padding_samples)
                stream.outbox.pop((turn_id, "asr.final"), None)

    def source_failed(self, stream_id: str, token: str, socket, error: StreamError) -> None:
        stream = self.streams.get(stream_id) if isinstance(stream_id, str) else None
        if stream is not None and stream.source is socket and stream.token == token:
            self._retire(stream, error)

    def reset(self) -> None:
        for stream in tuple(self.streams.values()):
            self._retire(stream, StreamError("ASR_STREAM_RESET", "连续 ASR 模型已切换"))

    async def disconnect(self, socket) -> None:
        for stream in tuple(self.streams.values()):
            if socket is stream.core or socket is stream.source:
                self._retire(stream, StreamError("ASR_STREAM_DISCONNECTED", "连续 ASR 来源连接已断开")
                             if socket is stream.source else None)
        senders = [task for task, stream in self.senders.items() if socket is stream.core]
        for task in senders:
            task.cancel()
        drivers = [task for task, stream in self.drivers.items() if socket is stream.core or socket is stream.source]
        await asyncio.gather(*senders, *drivers, return_exceptions=True)

    def _retire(self, stream: SourceStream, error: StreamError | None) -> None:
        self.streams.pop(stream.stream_id, None)
        self.retired.append(stream.stream_id)
        stream.retired = True
        stream.outbox.clear()
        if error is not None and stream.sender is not None:
            self._error(stream, error)
        if stream.driver is not None and stream.driver is not asyncio.current_task():
            stream.driver.cancel()
        stream.ready.set()
        stream.outgoing.set()

    def _error(self, stream: SourceStream, exc: StreamError, claim: Claim | None = None) -> None:
        payload = {"type": "error", "stream_id": stream.stream_id, "code": exc.code, "message": str(exc)}
        if claim is not None:
            claim.failed = True
            payload.update(turn_id=claim.turn_id, generation=claim.generation)
        self._enqueue(stream, claim, payload)

    def _enqueue(self, stream: SourceStream, claim: Claim | None, payload: dict) -> None:
        key = (claim.turn_id if claim is not None else "", payload["type"])
        previous = stream.outbox.get(key)
        if previous is not None and payload["type"] == "asr.partial":
            payload["segments"] = previous[1]["segments"] + payload["segments"]
        stream.outbox[key] = (claim, payload)
        stream.outgoing.set()

    async def _send_results(self, stream: SourceStream) -> None:
        try:
            while not stream.retired or stream.outbox:
                stream.outgoing.clear()
                while stream.outbox:
                    _, (claim, payload) = stream.outbox.popitem(last=False)
                    if claim is None or stream.claims.get(claim.turn_id) is claim:
                        await stream.send(payload)
                if not stream.retired:
                    await stream.outgoing.wait()
        except asyncio.CancelledError:
            raise
        except Exception:
            if not stream.retired:
                self._retire(stream, None)

    def _lane(self, stream: SourceStream, start: int) -> DecoderLane:
        base, audio = stream.base, stream.audio
        if start == base.start or (base.start < start <= base.cursor and audio.silent(base.start, start)
                                  and (not base.spans or base.spans[0][1] > start)):
            return base
        if start not in stream.scopes:
            stream.scopes[start] = DecoderLane(start)
        return stream.scopes[start]

    async def _maintain(self, stream: SourceStream) -> None:
        audio, base = stream.audio, stream.base
        if stream.prime_start is not None and stream.prime_start <= audio.end:
            primed = stream.prime_lane
            private_end = primed.spans[-1][1] if primed is not None and primed.spans else stream.prime_start
            if (stream.prime_start < max(stream.origin, audio.start, audio.end - self.max_turn)
                    or audio.end - private_end > self.silence_rotation):
                stream.prime_start = stream.prime_lane = None
            elif stream.prime_lane is None:
                stream.prime_lane = self._lane(stream, stream.prime_start)
        for claim in stream.claims.values():
            if not claim.failed and claim.lane is None and claim.start <= audio.end:
                if claim.start < max(stream.origin, audio.start):
                    self._error(stream, StreamError("ASR_STREAM_RANGE_LOST", "连续 ASR 认领起点已不可用"), claim)
                else:
                    claim.lane = self._lane(stream, claim.start)
                    if claim.final is None and claim.lane.spans:
                        self._partial(stream, claim, {})

        active_keys = {claim.lane.key for claim in stream.claims.values() if claim.lane is not None and not claim.failed}
        active_keys.update(claim.final.replay.key for claim in stream.claims.values()
                           if not claim.failed and claim.final is not None and claim.final.replay is not None)
        if stream.prime_lane is not None:
            active_keys.add(stream.prime_lane.key)
        last_text = base.spans[-1][1] if base.spans else base.start
        rotate = (base.cursor - base.start >= self.max_turn
                  or (base.key not in active_keys and base.cursor - last_text >= self.silence_rotation))
        if rotate:
            stream.base = DecoderLane(base.cursor)
            stream.other_lanes[base.key] = base
        for start, lane in tuple(stream.scopes.items()):
            if lane.key not in active_keys:
                await self._clear(lane)
                stream.scopes.pop(start, None)
        for key, lane in tuple(stream.other_lanes.items()):
            if key not in active_keys:
                await self._clear(lane)
                stream.other_lanes.pop(key, None)

    async def _advance(self, stream: SourceStream, lane: DecoderLane) -> ContinuousWindow:
        start, end = lane.cursor, lane.cursor + self.stride
        pcm = stream.audio.read(start, end)
        result = await self.engine.infer_continuous(lane.key, pcm, checkpoint_sample=end)
        lane.cursor = end
        if result.text:
            lane.spans.append((start, end, result.text))
        lane.checkpoints.append(Checkpoint(end, result.punctuation, len(lane.spans)))
        return result

    @staticmethod
    def _segments(spans: list[tuple[int, int, str]], start: int, since: int = 0) -> list[dict]:
        return [{"revision": index, "text_delta": text, "audio_start_sample": max(0, left - start),
                 "audio_end_sample": right - start}
                for index, (left, right, text) in enumerate(spans, 1) if index > since and right > start]

    def _result(self, stream: SourceStream, claim: Claim, kind: str, end: int, spans, latency, since=0) -> None:
        text = "".join(text for _, right, text in spans if right > claim.start).strip()
        payload = asr_result(kind, claim.turn_id, text)
        payload.update(stream_id=stream.stream_id, generation=claim.generation, end_sample=end,
                       segments=self._segments(spans, claim.start, since), latency=latency)
        self._enqueue(stream, claim, payload)

    def _partial(self, stream: SourceStream, claim: Claim, latency: dict) -> None:
        lane, since = claim.lane, claim.published_spans
        claim.published_spans = len(lane.spans)
        if any(right > claim.start for _, right, _ in lane.spans[since:]):
            self._result(stream, claim, "asr.partial", lane.cursor, lane.spans, latency, since)

    async def _finalize(self, stream: SourceStream, claim: Claim, final: Finalization) -> None:
        lane = final.replay or claim.lane
        audio, end = stream.audio, final.end
        checkpoint = next((point for point in reversed(lane.checkpoints) if point.sample <= end), None)
        if checkpoint is None and lane.cursor > end:
            lane = final.replay = DecoderLane(claim.start)
            stream.other_lanes[lane.key] = lane
        if lane.cursor + self.stride <= end:
            await self._advance(stream, lane)
            final.catchup_windows += 1
            return
        cursor = checkpoint.sample if checkpoint is not None else claim.start
        spans = list(lane.spans[:checkpoint.span_count]) if checkpoint is not None else []
        pcm = audio.read(cursor, end)
        latency: dict[str, float | int] = {"model_calls": 0, "redecoded_samples": len(pcm) // 2,
                                           "catchup_windows": final.catchup_windows}
        if checkpoint is not None or pcm:
            result = await self.engine.infer_continuous(f"@stream/{uuid.uuid4().hex}", pcm + bytes(final.padding * 2),
                                                        final=True, fork=(lane.key, checkpoint) if checkpoint else None)
            latency.update(result.latency)
            if result.text:
                spans.append((cursor if cursor < end else max(claim.start, end - self.stride), end, result.text))
        if final.replay is not None:
            await self._clear(final.replay)
            stream.other_lanes.pop(final.replay.key, None)
            final.replay = None
        if checkpoint is not None:
            latency["reused_checkpoint_sample"] = checkpoint.sample
        latency["worker_service_ms"] = (time.monotonic_ns() - final.received_ns) / 1_000_000
        final.done = True
        if not stream.retired and stream.claims.get(claim.turn_id) is claim and claim.final is final:
            self._result(stream, claim, "asr.final", end, spans, latency)

    def _next_lane(self, stream: SourceStream) -> DecoderLane | None:
        lanes = [stream.base]
        for claim in stream.claims.values():
            if claim.failed or claim.lane is None or (claim.final is not None and claim.final.done):
                continue
            limit = claim.final.end if claim.final is not None else claim.start + self.max_turn
            if claim.lane.cursor + self.stride <= limit:
                lanes.append(claim.lane)
        if stream.prime_lane is not None:
            lanes.append(stream.prime_lane)
        available = list({lane.key: lane for lane in lanes if lane.cursor + self.stride <= stream.audio.end}.values())
        if not available:
            return None
        for index, lane in enumerate(available):
            if lane is stream.last_lane:
                return available[(index + 1) % len(available)]
        return available[0]

    async def _drive(self, stream: SourceStream) -> None:
        try:
            while not stream.retired:
                stream.ready.clear()
                if stream.audio is not None:
                    await self._maintain(stream)
                    if stream.retired:
                        break
                    claim = next((claim for claim in stream.claims.values() if not claim.failed
                                  and claim.lane is not None and claim.final is not None and not claim.final.done
                                  and claim.final.end <= stream.audio.end), None)
                    if claim is not None:
                        try:
                            await self._finalize(stream, claim, claim.final)
                        except StreamError as exc:
                            self._error(stream, exc, claim)
                        continue
                    lane = self._next_lane(stream)
                    if lane is not None:
                        window = await self._advance(stream, lane)
                        stream.last_lane = lane
                        if not stream.retired and window.text:
                            latency = dict(window.latency)
                            if stream.ingress_ms is not None:
                                latency["source_queue_wait_ms"] = stream.ingress_ms
                            for claim in stream.claims.values():
                                if claim.lane is lane and claim.final is None and not claim.failed:
                                    self._partial(stream, claim, latency)
                        continue
                await stream.ready.wait()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("asr.worker.continuous_failed stream_id=%s", stream.stream_id)
            if not stream.retired:
                self._retire(stream, exc if isinstance(exc, StreamError) else StreamError("ASR_INFERENCE_FAILED", str(exc)))
        finally:
            lanes = list(stream.scopes.values()) + list(stream.other_lanes.values())
            if stream.base is not None:
                lanes.append(stream.base)
            stream.audio = None
            for lane in lanes:
                await self._clear(lane)

    async def _clear(self, lane: DecoderLane) -> None:
        if lane.cursor > lane.start:
            await self.engine.clear_turn(lane.key)
