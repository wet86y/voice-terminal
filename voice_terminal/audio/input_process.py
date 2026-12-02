"""Independent local microphone and AEC with a bounded tap for the voice core."""
from __future__ import annotations

import asyncio
import base64
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace
import json
import logging
import os
import subprocess
import sys
import threading
import time
from typing import Any

from ..controller.turn_workspace import AudioFrame
from ..paths import python_command
from .capture import AudioCapture, AudioCaptureError
from .processing import AudioPreprocessor
from .processing_status import AudioProcessingStatus
from .ring_buffer import PcmRingBuffer


logger = logging.getLogger(__name__)
_PREFIX = b"VOICE_INPUT "
_TAP_FRAMES = 64
_WAKE_REPLAY_MS = 8000  # Same bound as the controller's wake preparation window.
_START_TIMEOUT = 10.0
_STOP_TIMEOUT = 2.0


class AsrInputSourceError(AudioCaptureError):
    code = "ASR_INPUT_SOURCE_FAILED"

    def __init__(self, stream_id: str, message: str) -> None:
        super().__init__(message)
        self.stream_id = stream_id


@dataclass(frozen=True)
class _LocalProcessingStatus(AudioProcessingStatus):
    available: bool = False
    reference_window_missing: bool = False


def _snapshot(processor: AudioPreprocessor) -> _LocalProcessingStatus:
    protected = processor.protected_interruption_available
    return _LocalProcessingStatus(
        processor.status, processor.last_voice_activity, protected,
        processor.reference_generation or 0, processor.error,
        processor.available, processor.reference_window_missing,
    )


def _messages(fd: int) -> Iterator[dict]:
    pending = b""
    while data := os.read(fd, 16384):
        *lines, pending = (pending + data).split(b"\n")
        for line in lines:
            if line.startswith(_PREFIX):
                yield json.loads(line[len(_PREFIX):])


class _PipeMailbox:
    """A blocked consumer can shed audio while retaining lifecycle messages."""

    def __init__(self, capacity: int, wake: Callable[[], None] | None = None) -> None:
        self._capacity = capacity
        self._wake = wake
        self._queue: deque[tuple[bool, dict]] = deque()
        self._condition = threading.Condition()
        self._closed = False
        self.dropped = 0

    def submit(self, message: dict, *, audio: bool = False) -> bool:
        with self._condition:
            if self._closed:
                return False
            if len(self._queue) >= self._capacity:
                for index, item in enumerate(self._queue):
                    if item[0]:
                        del self._queue[index]
                        self.dropped += 1
                        break
                else:
                    self.dropped += int(audio)
                    return False
            was_empty = not self._queue
            self._queue.append((audio, message))
            self._condition.notify()
        if was_empty and self._wake is not None:
            self._wake()
        return True

    def take_pending(self) -> deque[tuple[bool, dict]]:
        with self._condition:
            pending, self._queue = self._queue, deque()
            return pending

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._condition.notify()

    def run(self, fd: int) -> None:
        try:
            while True:
                with self._condition:
                    self._condition.wait_for(lambda: self._queue or self._closed)
                    if not self._queue:
                        return
                    _, message = self._queue.popleft()
                for field in ("pcm", "raw"):
                    if isinstance(message.get(field), bytes):
                        message[field] = base64.b64encode(message[field]).decode("ascii")
                data = _PREFIX + json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n"
                remaining = memoryview(data)
                while remaining:
                    remaining = remaining[os.write(fd, remaining):]
        except OSError:
            self.close()


class _CaptureSession:
    """One pipe pair and one capture generation, retired together."""

    def __init__(self, loop: asyncio.AbstractEventLoop, wake: asyncio.Event,
                 on_audio_frame: Callable[[bytes], None] | None, ring: PcmRingBuffer) -> None:
        self.loop, self.wake = loop, wake
        self.on_audio_frame, self.ring = on_audio_frame, ring
        self.commands = _PipeMailbox(_TAP_FRAMES)
        self.process: subprocess.Popen | None = None
        self.reader: threading.Thread | None = None
        self.writer: threading.Thread | None = None
        self.frames: deque[AudioFrame] = deque(maxlen=_TAP_FRAMES)
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self.done = threading.Event()
        self.recovered = threading.Event()
        self.started = False
        self.error: str | None = None
        self.source_error: AsrInputSourceError | None = None
        self.blocks = 0
        self.bytes = 0
        self.dropped = 0
        self.last_drop_at: float | None = None
        self.last_received_at: float | None = None
        self.next_sample: int | None = None
        self.child_diagnostics: dict = {}
        self.initial_status: _LocalProcessingStatus | None = None
        self.recovery: dict = {}
        self.recovery_request = 0

    def notify(self) -> None:
        try:
            self.loop.call_soon_threadsafe(self.wake.set)
        except RuntimeError:
            pass  # Core loop is already closed during application teardown.

    def read(self, fd: int) -> None:
        try:
            for message in _messages(fd):
                kind = message["type"]
                if kind == "ready":
                    self.initial_status = _LocalProcessingStatus(**message["processing"])
                    self.started = True
                    self.ready.set()
                elif kind == "error":
                    self.error = message["message"]
                    self.ready.set()
                    self.notify()
                elif kind == "source_error":
                    with self.lock:
                        self.source_error = AsrInputSourceError(message["stream_id"], message["message"])
                    self.notify()
                elif kind == "recovered":
                    if message["request"] == self.recovery_request:
                        self.recovery = message
                        self.recovered.set()
                elif kind == "diagnostics":
                    self.child_diagnostics = message["data"]
                elif kind == "frame":
                    self.receive_frame(message)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            if self.error is None:
                self.error = f"独立麦克风采集通信失败：{exc}"
        finally:
            self.done.set()
            self.ready.set()
            self.recovered.set()
            self.notify()

    def receive_frame(self, message: dict) -> None:
        pcm = base64.b64decode(message["pcm"])
        frame = AudioFrame(
            pcm, message["sample"], message["captured_at"],
            audio_processing=_LocalProcessingStatus(**message["processing"]),
            discontinuity_before=message["discontinuity_before"], adc_at=message["adc_at"],
        )
        self.ring.append(pcm)
        with self.lock:
            was_empty = not self.frames
            if len(self.frames) == _TAP_FRAMES:
                self.dropped += 1
                self.last_drop_at = time.monotonic()
            self.frames.append(frame)
            self.blocks += 1
            self.bytes += len(pcm)
            self.last_received_at = time.monotonic()
            self.next_sample = frame.end_sample
        if was_empty:
            self.notify()
        if self.on_audio_frame is not None:
            raw = message.get("raw")
            try:
                self.on_audio_frame(base64.b64decode(raw) if raw is not None else pcm)
            except Exception:
                logger.exception("audio.input_meter_failed")

    def launch(self, command: Callable[[], list[str]]) -> None:
        self.process = subprocess.Popen(
            command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            bufsize=0, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env={**os.environ, "VOICE_RESOURCE_ROLE": "voice"},
        )
        assert self.process.stdin is not None and self.process.stdout is not None
        self.reader = threading.Thread(target=self.read, args=(self.process.stdout.fileno(),),
                                       name="audio-input-tap", daemon=True)
        self.writer = threading.Thread(target=self.commands.run, args=(self.process.stdin.fileno(),),
                                       name="audio-input-control", daemon=True)
        self.reader.start()
        self.writer.start()
        if not self.ready.wait(_START_TIMEOUT):
            raise AudioCaptureError("独立麦克风采集启动超时。")
        if not self.started or self.error is not None:
            raise AudioCaptureError(self.error or "独立麦克风采集进程在启动期间退出。")

    def close(self) -> None:
        process = self.process
        self.commands.close()
        if process is None:
            return
        try:
            process.wait(timeout=_STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=_STOP_TIMEOUT)
        for thread, stream in ((self.writer, process.stdin), (self.reader, process.stdout)):
            if thread is not None:
                thread.join(timeout=_STOP_TIMEOUT)
            if stream is not None:
                stream.close()


class ProcessAudioProcessor:
    """Control and frame snapshots for the AEC owned by the capture process."""

    def __init__(self, capture: "ProcessAudioCapture") -> None:
        self._capture = capture
        self._status = _LocalProcessingStatus("STOPPED", None, False, 0)
        self.recovery_count = 0
        self.last_recovery_ms: int | None = None
        self._recover_lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return bool(self._capture._processor_options.get("enabled"))

    @property
    def status(self) -> str:
        return self._status.state if self.enabled else "DISABLED"

    @property
    def error(self) -> str | None:
        return self._status.error

    @property
    def available(self) -> bool:
        return self._status.available

    @property
    def reference_generation(self) -> int:
        return self._status.reverse_generation

    @property
    def last_voice_activity(self) -> bool | None:
        return self._status.near_end_voice

    @property
    def protected_interruption_available(self) -> bool:
        return self._status.protected_interruption_available

    @property
    def reference_window_missing(self) -> bool:
        return self._status.reference_window_missing

    def snapshot(self, status: AudioProcessingStatus | None) -> None:
        if isinstance(status, _LocalProcessingStatus):
            self._status = status

    def process(self, pcm: bytes, *, adc_at: float | None = None) -> bytes:
        return pcm  # The microphone frame has already been processed once.

    def push_reverse(self, pcm: bytes) -> None:
        self._push_reference("reverse", pcm)

    def push_rendered(self, pcm: bytes, dac_at: float) -> None:
        self._push_reference("rendered", pcm, dac_at=dac_at)

    def _push_reference(self, kind: str, pcm: bytes, **fields) -> None:
        if self.enabled and pcm and not self._capture._processor_options.get("system_reference"):
            self._capture._submit({"type": kind, "pcm": bytes(pcm), **fields}, audio=True)

    def reclock_reverse(self, sample_rate: int) -> None:
        if sample_rate <= 0:
            raise ValueError("回声参考采样率必须大于零。")
        self._capture._processor_options["reverse_sample_rate"] = sample_rate
        self._capture._submit({"type": "reclock", "sample_rate": sample_rate})

    def reset(self) -> None:
        self._status = replace(self._status, near_end_voice=None, protected_interruption_available=False,
                               reference_window_missing=False)
        self._capture._submit({"type": "reset"})

    def recover(self) -> bool:
        # Existing AEC playback recovery calls this in its own background thread.
        with self._recover_lock:
            session = self._capture._session
            if session is None or not self.enabled or session.done.is_set():
                return False
            session.recovered.clear()
            session.recovery_request += 1
            session.recovery = {}
            self._status = _LocalProcessingStatus("RECOVERING", None, False, 0)
            if (not session.commands.submit({"type": "recover", "request": session.recovery_request})
                    or not session.recovered.wait(_STOP_TIMEOUT)):
                self._status = _LocalProcessingStatus("FAILED", None, False, 0, "独立音频前处理恢复超时。")
                return False
            result = session.recovery
            if self._capture._session is not session or session.done.is_set() or not result:
                return False
            self.recovery_count = result["count"]
            self.last_recovery_ms = result["elapsed_ms"]
            self.snapshot(_LocalProcessingStatus(**result["processing"]))
            return bool(result["ok"])

    def close(self) -> None:
        self._status = _LocalProcessingStatus("STOPPED", None, False, 0)


class ProcessAudioCapture:
    """CapturePort whose PCM reaches ASR without waiting for the voice core."""

    processed = True
    continuous_asr = True

    def __init__(self, *, loop: asyncio.AbstractEventLoop, sample_rate: int, channels: int,
                 block_ms: int, input_device: str | int | None, ring_buffer_ms: int,
                 worker_url: str, processor_options: dict[str, Any],
                 on_audio_frame: Callable[[bytes], None] | None = None) -> None:
        self.loop = loop
        self.sample_rate, self.channels = sample_rate, channels
        self.on_audio_frame = on_audio_frame
        self.ring_buffer = PcmRingBuffer(sample_rate * channels * 2 * ring_buffer_ms // 1000)
        self.processor = ProcessAudioProcessor(self)
        self._capture_options = dict(sample_rate=sample_rate, channels=channels, block_ms=block_ms,
                                     input_device=input_device, ring_buffer_ms=ring_buffer_ms)
        self._worker_url = worker_url
        self._processor_options = dict(processor_options)
        self._owner: tuple[str | None, str | None, int | None] = (None, None, None)
        self._session: _CaptureSession | None = None
        self._wake = asyncio.Event()
        self._lifecycle = asyncio.Lock()
        self._last_delivered_end: int | None = None

    def configure_source(self, worker_url: str, processor_options: dict[str, Any]) -> None:
        if self._session is not None:
            raise RuntimeError("独立麦克风采集只能在停止时重新配置。")
        self._worker_url = worker_url
        self._processor_options = dict(processor_options)

    @property
    def running(self) -> bool:
        session = self._session
        return bool(session is not None and session.started and not session.done.is_set())

    @property
    def diagnostics(self) -> dict:
        session = self._session
        if session is None:
            return {"running": False, "process_pid": None}
        with session.lock:
            return {
                "running": self.running,
                "process_pid": session.process.pid if session.process is not None else None,
                "blocks": session.blocks, "bytes": session.bytes, "queue_depth": len(session.frames),
                "dropped_chunks": session.dropped + session.child_diagnostics.get("tap_dropped_chunks", 0),
                "last_drop_at": session.last_drop_at, "last_error": session.error,
                "last_received_at": session.last_received_at, "next_sample": session.next_sample,
                **session.child_diagnostics,
            }

    def _submit(self, message: dict, *, audio: bool = False) -> bool:
        session = self._session
        return session is not None and session.commands.submit(message, audio=audio)

    def set_asr_worker_url(self, worker_url: str) -> None:
        # The next grant carries the endpoint in the same command as its identity.
        self._worker_url = worker_url

    def set_asr_owner(self, stream_id: str | None, token: str | None, start_sample: int | None = None) -> None:
        owner = (stream_id, token, start_sample)
        if self._owner != owner:
            self._owner = owner
            command = {"type": "owner", "owner": owner, "worker_url": self._worker_url}
            if self._session is not None and not self._submit(command):
                self._session.error = "独立麦克风采集无法更新识别所有权。"
                self._session.notify()

    def _command(self) -> list[str]:
        return python_command(sys.executable, "voice_terminal.audio.input_process")

    async def start(self) -> None:
        async with self._lifecycle:
            if self.running:
                return
            await self._stop_session()
            self.ring_buffer.clear()
            self._last_delivered_end = None
            session = _CaptureSession(self.loop, self._wake, self.on_audio_frame, self.ring_buffer)
            session.commands.submit({
                "type": "configure", "worker_url": self._worker_url, "capture": self._capture_options,
                "processor": dict(self._processor_options), "owner": self._owner,
                "raw_meter": self.on_audio_frame is not None,
            })
            self._session = session
            startup = asyncio.create_task(asyncio.to_thread(session.launch, self._command))
            try:
                await asyncio.shield(startup)
                self.processor.snapshot(session.initial_status)
            except BaseException:
                session.commands.submit({"type": "stop"})
                await asyncio.gather(startup, return_exceptions=True)
                await self._stop_session()
                raise

    async def _stop_session(self) -> None:
        session, self._session = self._session, None
        if session is not None:
            session.commands.submit({"type": "stop"})
            self._wake.set()
            await asyncio.to_thread(session.close)
        self.processor.close()

    async def stop(self) -> None:
        async with self._lifecycle:
            self._owner = (None, None, None)
            await self._stop_session()

    async def read_frame(self) -> AudioFrame:
        session = self._session
        while session is not None and self._session is session:
            self._wake.clear()
            if session.error is not None:
                raise AudioCaptureError(session.error)
            with session.lock:
                source_error, session.source_error = session.source_error, None
            if source_error is not None:
                raise source_error
            try:
                return self.read_pending_frame()
            except asyncio.QueueEmpty:
                if session.done.is_set():
                    raise AudioCaptureError("独立麦克风采集进程已退出。") from None
            await self._wake.wait()
        raise AudioCaptureError("独立麦克风采集尚未启动。")

    def pending_frame_count(self) -> int:
        session = self._session
        if session is None:
            return 0
        with session.lock:
            return len(session.frames)

    def read_pending_frame(self) -> AudioFrame:
        session = self._session
        if session is None:
            raise asyncio.QueueEmpty
        with session.lock:
            if not session.frames:
                raise asyncio.QueueEmpty
            frame = session.frames.popleft()
        if self._last_delivered_end is not None and frame.start_sample != self._last_delivered_end:
            frame = replace(frame, discontinuity_before=True)
        self._last_delivered_end = frame.end_sample
        self.processor.snapshot(frame.audio_processing)
        return frame

    def preroll(self, milliseconds: int) -> bytes:
        return self.ring_buffer.read(self.sample_rate * self.channels * 2 * milliseconds // 1000)


async def _run_input(config: dict, commands: Iterator[dict], output: _PipeMailbox,
                     capture_factory=AudioCapture, processor_factory=AudioPreprocessor) -> None:
    from ..asr.source_stream import AsyncAsrSource

    loop = asyncio.get_running_loop()
    stopped = asyncio.Event()
    capture = capture_factory(loop=loop, **config["capture"])
    processor = processor_factory(**config["processor"])

    def report_source_error(stream_id: str, message: str) -> None:
        output.submit({"type": "source_error", "stream_id": stream_id, "message": message})

    source = AsyncAsrSource(
        config["worker_url"], replay_frames=max(1, _WAKE_REPLAY_MS // config["capture"]["block_ms"]),
        on_error=report_source_error,
    )
    recovery: asyncio.Task | None = None

    async def recover_processor(request: int) -> None:
        try:
            ok = await asyncio.to_thread(processor.recover)
            status = _snapshot(processor)
        except Exception as exc:
            ok = False
            status = _LocalProcessingStatus("FAILED", None, False, 0, str(exc))
        output.submit({"type": "recovered", "ok": ok, "request": request,
                       "count": processor.recovery_count, "elapsed_ms": processor.last_recovery_ms,
                       "processing": asdict(status)})

    def handle(message: dict) -> None:
        nonlocal recovery
        kind = message["type"]
        try:
            if kind == "owner":
                source.worker_url = message["worker_url"]
                source.set_owner(*message["owner"])
            elif kind == "stop":
                stopped.set()
            elif kind == "rendered":
                processor.push_rendered(base64.b64decode(message["pcm"]), message["dac_at"])
            elif kind == "reverse":
                processor.push_reverse(base64.b64decode(message["pcm"]))
            elif kind == "reclock":
                processor.reclock_reverse(message["sample_rate"])
            elif kind == "reset":
                processor.reset()
            elif kind == "recover" and (recovery is None or recovery.done()):
                recovery = asyncio.create_task(recover_processor(message["request"]))
        except Exception as exc:
            output.submit({"type": "error", "message": str(exc)})
            stopped.set()

    def drain_control() -> None:
        for _, message in inbound.take_pending():
            if stopped.is_set():
                return
            handle(message)

    inbound = _PipeMailbox(_TAP_FRAMES, wake=lambda: loop.call_soon_threadsafe(drain_control))

    def read_control() -> None:
        try:
            for message in commands:
                audio = message["type"] in {"rendered", "reverse"}
                if not inbound.submit(message, audio=audio) and not audio:
                    raise RuntimeError("独立麦克风控制队列已满。")
        except (OSError, ValueError, RuntimeError):
            pass
        finally:
            try:
                loop.call_soon_threadsafe(stopped.set)
            except RuntimeError:
                pass

    async def capture_frames() -> None:
        next_report = 0.0
        while not stopped.is_set():
            frame = await capture.read_frame()
            pcm = processor.process(frame.pcm, adc_at=frame.adc_at)
            snapshot = _snapshot(processor)
            processed = replace(frame, pcm=pcm, audio_processing=snapshot)
            source.feed(processed)
            wire = {"type": "frame", "pcm": pcm,
                    "sample": frame.start_sample, "captured_at": frame.captured_at, "adc_at": frame.adc_at,
                    "discontinuity_before": frame.discontinuity_before, "processing": asdict(snapshot)}
            if config["raw_meter"] and frame.pcm != pcm:
                wire["raw"] = frame.pcm
            output.submit(wire, audio=True)
            now = time.monotonic()
            if now >= next_report:
                next_report = now + 1.0
                output.submit({"type": "diagnostics", "data": {
                    "device_capture": capture.diagnostics, "tap_dropped_chunks": output.dropped,
                    "render_reference_dropped_chunks": inbound.dropped, "asr_source": source.diagnostics,
                }}, audio=True)

    tasks: tuple[asyncio.Task, ...] = ()
    try:
        await capture.start()
        source.set_owner(*config["owner"])
        output.submit({"type": "ready", "processing": asdict(_snapshot(processor))})
        threading.Thread(target=read_control, name="audio-input-commands", daemon=True).start()
        frames = asyncio.create_task(capture_frames(), name="local-mic-frames")
        tasks = (frames, asyncio.create_task(stopped.wait(), name="local-mic-stop"))
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if frames in done:
            frames.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        try:
            await capture.stop()
        finally:
            try:
                await source.close()
            finally:
                if recovery is not None:
                    await recovery
                processor.close()


def main(capture_factory=AudioCapture, processor_factory=AudioPreprocessor) -> None:
    commands = _messages(sys.stdin.fileno())
    config = next(commands, None)
    if config is None:
        return
    output = _PipeMailbox(_TAP_FRAMES)
    writer = threading.Thread(target=output.run, args=(sys.stdout.fileno(),), name="audio-input-core-tap", daemon=True)
    writer.start()
    try:
        asyncio.run(_run_input(config, commands, output, capture_factory, processor_factory))
    except Exception as exc:
        output.submit({"type": "error", "message": f"独立麦克风采集失败：{exc}"})
        logger.exception("audio.input_process_failed")
    finally:
        output.close()
        writer.join(timeout=0.2)


if __name__ == "__main__":
    main()
