"""Independent v7 microphone receive, device clock and ASR transport."""
from __future__ import annotations

import asyncio
import json
import logging
import struct
import time
from collections import deque
from collections.abc import Callable

import websockets
from starlette.websockets import WebSocket, WebSocketDisconnect

from ..asr.source_stream import AsyncAsrSource, connect_direct
from ..audio.processing_status import AudioProcessingStatus
from ..controller.turn_workspace import AudioFrame
from ..devices.clock_sync import DeviceClockMapper, MediaClockSync
from ..devices.media_protocol import MediaFrame, MediaProtocolError, PROTOCOL_VERSION, decode_uplink
from ..devices.pcm_stream import PcmInputStream
from ..devices.registry import InteractionLease
from ..devices.remote_playback import MAX_PLAYBACK_QUEUE_FRAMES

logger = logging.getLogger(__name__)

BRIDGE_HEADER = b"x-voice-media-bridge"
BRIDGE_SCOPE = "voice_terminal.media_source"
SOURCE_OPEN = "media.source.open"
SOURCE_CLOCK = "media.source.clock"
SOURCE_CAPTURE = "media.source.capture"
SOURCE_OWNER = "media.source.owner"
SOURCE_SETTLED = "media.source.settled"
SOURCE_ERROR = "media.source.error"
SOURCE_WRITTEN = "media.source.written"
SOURCE_PCM = b"MSP7"
MEDIA_MESSAGE_LIMIT = 270_336
_PCM_HEADER = struct.Struct("!IH")


def pack_source_pcm(audio: AudioFrame) -> bytes:
    header = json.dumps([
        audio.start_sample, audio.captured_at, audio.clock_uncertainty_seconds,
        audio.audio_processing.to_wire(), audio.processing_identity[-1], audio.discontinuity_before,
    ], separators=(",", ":")).encode()
    return _PCM_HEADER.pack(int.from_bytes(SOURCE_PCM, "big"), len(header)) + header + audio.pcm


def unpack_source_pcm(message: bytes, lease: InteractionLease) -> AudioFrame:
    header_size = _PCM_HEADER.unpack_from(message)[1]
    offset = _PCM_HEADER.size + header_size
    start, captured, uncertainty, processing, stream_id, discontinuity = json.loads(
        message[_PCM_HEADER.size:offset],
    )
    return AudioFrame(
        message[offset:], start, captured, uncertainty, AudioProcessingStatus(**processing),
        (lease.device_id, lease.connection_generation, lease.executor_generation,
         lease.interaction_generation, stream_id), discontinuity,
    )


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"JSON 字段重复：{key}")
        result[key] = value
    return result


def parse_clock_response(text: str, *, sync_id: str, parsed: dict | None = None) -> tuple[int, int]:
    if not 0 < len(text.encode("utf-8")) <= 1024:
        raise ValueError("设备时钟同步响应大小无效。")
    reply = parsed if parsed is not None else json.loads(text, object_pairs_hook=unique_fields)
    if (not isinstance(reply, dict)
            or set(reply) != {"type", "protocol_version", "sync_id", "device_receive_us", "device_send_us"}
            or reply.get("type") != "clock.sync.response"
            or type(reply.get("protocol_version")) is not int or reply["protocol_version"] != PROTOCOL_VERSION
            or reply.get("sync_id") != sync_id
            or type(reply.get("device_receive_us")) is not int or type(reply.get("device_send_us")) is not int
            or reply["device_receive_us"] < 0 or reply["device_send_us"] < 0):
        raise ValueError("设备时钟同步响应字段无效。")
    return reply["device_receive_us"], reply["device_send_us"]


def clock_request(sync_id: str, settled: list[str]) -> dict:
    request = {
        "type": "clock.sync.request", "protocol_version": PROTOCOL_VERSION,
        "sync_id": sync_id,
        "fields": {"type": "控制消息类型", "protocol_version": "设备媒体协议版本",
                   "sync_id": "本次往返时钟测量编号"},
    }
    if settled:
        request["settled_playback_commands"] = settled
    return request


def ping_reply(message: dict) -> dict | None:
    if (set(message) == {"type", "protocol_version", "sequence"}
            and message.get("type") == "media.ping"
            and type(message.get("protocol_version")) is int and message["protocol_version"] == PROTOCOL_VERSION
            and type(message.get("sequence")) is int and message["sequence"] >= 0):
        return {
            "type": "media.pong", "protocol_version": PROTOCOL_VERSION,
            "sequence": message["sequence"],
            "fields": {"type": "控制消息类型", "protocol_version": "设备媒体协议版本",
                       "sequence": "与请求对应的保活序号"},
        }
    return None


class _CoreMediaMessages:
    """Preserve device receipt order while a stalled core uses its bounded PCM allowance."""

    def __init__(self) -> None:
        self.pending = deque()
        self.changed = asyncio.Event()
        self.audio_count = 0
        self.control_count = 0

    def put(self, value: str | bytes, *, audio: bool = False) -> None:
        if audio:
            self.audio_count += 1
            if self.audio_count > 64:
                for index, (is_audio, _) in enumerate(self.pending):
                    if is_audio:
                        del self.pending[index]
                        self.audio_count -= 1
                        break
        else:
            if self.control_count == 64:
                raise MediaProtocolError("媒体控制回执积压超过上限。")
            self.control_count += 1
        self.pending.append((audio, value))
        self.changed.set()

    async def write(self, core) -> None:
        while True:
            await self.changed.wait()
            self.changed.clear()
            while self.pending:
                audio, value = self.pending.popleft()
                if audio:
                    self.audio_count -= 1
                else:
                    self.control_count -= 1
                await core.send(value)


class _MediaInput:
    """Apply the core's authenticated lease and capture generation at the microphone owner."""

    def __init__(
        self, options: dict, clock: Callable[[int], tuple[float, float]],
        on_asr_error: Callable[[str, str], None],
    ) -> None:
        self.lease = InteractionLease(
            options["device_id"], options["interaction_generation"],
            options["connection_generation"], options["executor_generation"],
        )
        self.options = options
        self.clock = clock
        self.asr = AsyncAsrSource(options["worker_url"], replay_frames=300, on_error=on_asr_error)
        self.active_lease = False
        self.running = False
        self.started = False
        self.stream = self._input_stream(options["stream_id"])
        self.retired: deque[str] = deque(maxlen=4)

    def accepts(self, lease: InteractionLease) -> bool:
        return self.active_lease and lease == self.lease

    def _input_stream(self, stream_id: str) -> PcmInputStream:
        return PcmInputStream(
            stream_id=stream_id, core_session_id=self.options["core_session_id"], lease=self.lease,
            registry=self, map_device_time=self.clock, audio_codec=self.options["uplink_codec"],
            encoder_pre_skip_samples=self.options["encoder_pre_skip_samples"],
        )

    def set_state(self, running: bool, stream_id: str) -> None:
        self.active_lease = True
        if stream_id != self.stream.stream_id:
            self.retired.append(self.stream.stream_id)
            self.stream.close()
            self.asr.set_owner(None, None)
            self.asr.clear_buffer()
            self.stream = self._input_stream(stream_id)
        if not running and self.started:
            self.stream.close()
            self.asr.set_owner(None, None)
            self.asr.clear_buffer()
        self.running = running
        self.started |= running

    def receive(self, frame: MediaFrame) -> AudioFrame | None:
        if (frame.stream_id in self.retired
                or (not self.running and self.started and frame.stream_id == self.stream.stream_id)):
            if self.stream.matches_current_lease(frame):
                return None
        if not self.running:
            raise MediaProtocolError("远端音频采集尚未启动或已停止。")
        audio = self.stream.accept(frame)
        if audio is not None:
            self.asr.feed(audio)
        return audio

    async def close(self) -> None:
        self.active_lease = False
        self.stream.close()
        await self.asr.close()


class MediaSourceBridge:
    """Keep v7 capture and clock I/O in the gateway process after core authentication."""

    def __init__(self, core_port: int, bridge_token: str, clock_origin: float) -> None:
        self.core_url = f"ws://127.0.0.1:{core_port}/v1/media"
        self.bridge_token = bridge_token
        self.clock_origin = clock_origin

    def now(self) -> float:
        # On Windows, processes can anchor QPC to different GetTickCount64 ticks.
        # Use the core's anchor so captured_at compares on the original timeline.
        return self.clock_origin + time.perf_counter()

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "websocket" or scope["path"] != "/v1/media":
            await send({"type": "http.response.start", "status": 404, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        device = WebSocket(scope, receive=receive, send=send)
        headers = [
            (key.decode("ascii"), value.decode("latin-1"))
            for key, value in scope["headers"] if key.startswith(b"x-voice-terminal-")
        ]
        headers.append((BRIDGE_HEADER.decode("ascii"), self.bridge_token))
        try:
            query = scope["query_string"].decode("ascii")
            async with connect_direct(
                f"{self.core_url}?{query}", headers=headers, open_timeout=5,
                close_timeout=0.2, ping_interval=None, compression=None, max_size=MEDIA_MESSAGE_LIMIT,
            ) as core:
                options = json.loads(await core.recv())
                if options["type"] != SOURCE_OPEN:
                    raise MediaProtocolError("媒体源交接消息无效。")
                await device.accept()
                await self._exchange(device, core, options)
        except WebSocketDisconnect:
            return
        except (websockets.InvalidHandshake, UnicodeError):
            await device.close(code=1008)
        except websockets.ConnectionClosed as exc:
            code = exc.rcvd.code if exc.rcvd else 1011
            if code not in (1000, 1001, 1002, 1008, 1011, 1012):
                code = 1011
            await device.close(code=code)
        except (OSError, TimeoutError, MediaProtocolError, ValueError) as exc:
            logger.info("device.media_source_closed reason=%s", str(exc)[:160])
            await device.close(code=1002 if isinstance(exc, (MediaProtocolError, ValueError)) else 1011)

    async def _exchange(self, device: WebSocket, core, options: dict) -> None:
        mapper = DeviceClockMapper()
        clock = MediaClockSync(mapper)
        observed = asyncio.Event()
        to_core = _CoreMediaMessages()

        def note_asr_error(stream_id: str, message: str) -> None:
            to_core.put(json.dumps({"type": SOURCE_ERROR, "stream_id": stream_id, "message": message}))

        media_input = _MediaInput(
            options, lambda timestamp: mapper.map_time(timestamp, now=self.now()), note_asr_error,
        )
        device_writer = asyncio.Lock()
        pongs: asyncio.Queue[str] = asyncio.Queue(maxsize=64)
        downlink: asyncio.Queue[tuple[str | bytes, str | None]] = asyncio.Queue(MAX_PLAYBACK_QUEUE_FRAMES)
        settled: deque[str] = deque(maxlen=64)

        async def write_device(value: str | bytes, command_id: str | None = None) -> None:
            async with asyncio.timeout(1.5):
                async with device_writer:
                    started = time.monotonic_ns() if command_id is not None else None
                    if isinstance(value, bytes):
                        await device.send_bytes(value)
                    else:
                        await device.send_text(value)
                    if command_id is not None:
                        to_core.put(json.dumps({
                            "type": SOURCE_WRITTEN, "command_id": command_id,
                            "started_ns": started, "finished_ns": time.monotonic_ns(),
                        }))

        async def measure_clock(force: bool, timeout: float) -> bool:
            observed.clear()
            # Timestamp after acquiring the writer, immediately before the device send.
            async with asyncio.timeout(1.5):
                async with device_writer:
                    sync_id = clock.request(self.now(), force=force)
                    if sync_id is None:
                        return False
                    acknowledgements = list(settled)
                    settled.clear()
                    await device.send_json(clock_request(sync_id, acknowledgements))
            try:
                await asyncio.wait_for(observed.wait(), timeout)
                return True
            except TimeoutError:
                clock.pending.pop(sync_id, None)
                logger.debug("device.media_clock_timeout stream_id=%s", options["stream_id"])
                return False

        async def run_clock() -> None:
            for _ in range(3):
                if await measure_clock(True, 0.75):
                    break
            else:
                raise MediaProtocolError("设备时钟尚未同步。")
            while True:
                await asyncio.sleep(max(0.0, clock.next_request_at - self.now()))
                if not await measure_clock(False, clock.TIMEOUT_SECONDS):
                    clock.next_request_at = self.now() + 1.0

        async def write_pongs() -> None:
            while True:
                await write_device(await pongs.get())

        async def write_downlink() -> None:
            while True:
                data, command_id = await downlink.get()
                await write_device(data, command_id)

        async def read_device() -> None:
            while True:
                message = await device.receive()
                received_at = self.now()
                if message["type"] == "websocket.disconnect":
                    raise WebSocketDisconnect(message.get("code", 1000))
                data = message.get("bytes")
                if data is not None:
                    frame = decode_uplink(data)
                    if isinstance(frame, MediaFrame):
                        audio = media_input.receive(frame)
                        if audio is not None:
                            to_core.put(pack_source_pcm(audio), audio=True)
                    else:
                        to_core.put(data)
                    continue
                data = message["text"]
                if len(data.encode("utf-8")) > 16 * 1024:
                    raise MediaProtocolError("设备媒体控制消息超过大小上限。")
                control = json.loads(data, object_pairs_hook=unique_fields)
                control_type = control.get("type") if isinstance(control, dict) else None
                if control_type == "clock.sync.response":
                    sync_id = control.get("sync_id")
                    if not isinstance(sync_id, str) or not 0 < len(sync_id) <= 128:
                        raise MediaProtocolError("设备时钟响应缺少有效测量编号。")
                    device_receive, device_send = parse_clock_response(data, sync_id=sync_id, parsed=control)
                    host_send = clock.pending.get(sync_id)
                    try:
                        usable = clock.observe(sync_id, device_receive_us=device_receive,
                                               device_send_us=device_send, host_receive=received_at)
                    except ValueError as exc:
                        logger.debug("device.media_clock_sample_rejected reason=%s", exc)
                        continue
                    if usable:
                        to_core.put(json.dumps({
                            "type": SOURCE_CLOCK, "host_send": host_send, "host_receive": received_at,
                            "device_receive_us": device_receive, "device_send_us": device_send,
                        }))
                        observed.set()
                    continue
                if control_type == "media.ping":
                    reply = ping_reply(control)
                    if reply is None:
                        raise MediaProtocolError("设备媒体保活消息无效。")
                    try:
                        pongs.put_nowait(json.dumps(reply, ensure_ascii=False))
                    except asyncio.QueueFull as exc:
                        raise MediaProtocolError("设备媒体保活回复积压超过上限。") from exc
                    continue
                # Private source controls are accepted exclusively from the core.
                if isinstance(control_type, str) and control_type.startswith("media.source."):
                    raise MediaProtocolError("媒体源控制不属于设备媒体协议。")
                to_core.put(data)

        async def read_core() -> None:
            while True:
                data = await core.recv()
                command_id = None
                if isinstance(data, str):
                    control = json.loads(data)
                    control_type = control.get("type")
                    if control_type == SOURCE_OWNER:
                        media_input.asr.worker_url = control["worker_url"]
                        media_input.asr.set_owner(control["stream_id"], control["token"], control["start_sample"])
                        continue
                    if control_type == SOURCE_SETTLED:
                        settled.extend(control["command_ids"])
                        continue
                    if control_type == SOURCE_CAPTURE:
                        state = control["control"]
                        media_input.set_state(
                            state["capture_active"], state.get("capture_stream_id", state["stream_id"]),
                        )
                        media_input.asr.worker_url = control["worker_url"]
                        media_input.asr.set_owner(*(control["owner"] or (None, None, None)))
                        data = json.dumps(state, ensure_ascii=False)
                    elif control_type == "media.playback.command":
                        command_id = control["command_id"]
                # Read source grants and revocations independently of device writes.
                try:
                    downlink.put_nowait((data, command_id))
                except asyncio.QueueFull as exc:
                    raise MediaProtocolError("下行设备媒体积压超过上限。") from exc

        tasks = [asyncio.create_task(run()) for run in (
            run_clock, read_device, read_core, write_downlink, write_pongs,
            lambda: to_core.write(core),
        )]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await media_input.close()
