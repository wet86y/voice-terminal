"""Remote PCM capture port（远端原始音频采集接口）。"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable
from uuid import uuid4

from ..audio.ring_buffer import PcmRingBuffer
from ..controller.turn_workspace import AudioFrame
from .media_protocol import MediaFrame, MediaProtocolError
from .pcm_stream import PcmInputStream
from .registry import InteractionLease

logger = logging.getLogger(__name__)


class RemoteAudioCaptureError(RuntimeError):
    """远端音频采集接口状态错误。"""


class RemoteAsrInputSourceError(RuntimeError):
    code = "ASR_INPUT_SOURCE_FAILED"

    def __init__(self, stream_id: str, message: str) -> None:
        super().__init__(message)
        self.stream_id = stream_id


class RemoteAudioCapture:
    """RemoteAudioCapture（远端采集端口）：与本机采集保持相同的有界调度余量。

    The media handler owns framing, SSH authentication, and stream creation. This
    port only admits frames already bound to the current PcmInputStream lease.
    The queue drops its oldest frame on overflow so the controller observes the
    sample gap and performs its existing continuity recovery.
    """

    SAMPLE_RATE = 16_000  # SAMPLE_RATE（固定上行采样率，每秒采样数）。
    CHANNELS = 1  # CHANNELS（固定声道数）。
    FRAME_SAMPLES = 320  # FRAME_SAMPLES（20 毫秒帧的最大采样数）。
    INITIAL_AUDIO_GRACE = 3.0
    AUDIO_GAP_GRACE = 1.5
    QUEUE_FRAMES = 64  # 20 毫秒一帧，保留与本机相同的 1.28 秒瞬时调度余量。
    processed = True  # 前处理由设备完成，同帧健康事实随 PCM 到达。

    def __init__(
        self,
        stream: PcmInputStream,
        *,
        ring_buffer_ms: int = 6_000,
        on_audio_frame: Callable[[bytes], None] | None = None,
        restart_stream: Callable[[str], PcmInputStream] | None = None,
        offloaded: bool = False,
    ) -> None:
        if not isinstance(stream, PcmInputStream):
            raise TypeError("远端采集端口必须绑定已验证的 PCM 输入流。")
        if type(ring_buffer_ms) is not int or not 20 <= ring_buffer_ms <= 60_000:
            raise ValueError("远端预录缓冲时长必须为 20 至 60000 毫秒。")
        if on_audio_frame is not None and not callable(on_audio_frame):
            raise TypeError("音频帧观察回调无效。")
        self._stream = stream
        self._restart_stream = restart_stream  # _restart_stream（显式恢复时为新编号建立输入流）。
        self._retired_streams: deque[str] = deque(maxlen=4)  # _retired_streams（只丢弃本连接近期已结束的输入）。
        self._closed = False  # _closed（媒体连接销毁或输入错误后不可恢复）。
        self._on_audio_frame = on_audio_frame
        self.continuous_asr = offloaded
        self.asr_owner: tuple[str, str, int | None] | None = None
        self._asr_error: RemoteAsrInputSourceError | None = None
        self._asr_failed = asyncio.Event()
        self._source_clock_uncertainty: float | None = None
        self.queue: asyncio.Queue[AudioFrame] = asyncio.Queue(maxsize=self.QUEUE_FRAMES)
        self.ring_buffer = PcmRingBuffer(
            self.SAMPLE_RATE * self.CHANNELS * 2 * ring_buffer_ms // 1000
        )
        self.changed = asyncio.Event()  # changed（采集指令或录制阶段变更，可合并）。
        self._started_at = 0.0
        self._last_audio_at: float | None = None
        self._running = False
        self._started = False
        self._stopped = asyncio.Event()
        self._stopped.set()
        self._frames_received = 0
        self._bytes_received = 0
        self._dropped_chunks = 0
        self._last_drop_at: float | None = None
        self._last_error: str | None = None

    @property
    def running(self) -> bool:
        """running（是否接收帧）：只在流启动后接受当前代次帧。"""
        return self._running

    @property
    def device_id(self) -> str:
        """device_id（该采集流固定绑定的设备编号）。"""
        return self._stream.lease.device_id

    @property
    def lease(self) -> InteractionLease:
        """lease（该采集流固定绑定的交互租约）。"""
        return self._stream.lease

    @property
    def stream_id(self) -> str:
        """stream_id（当前输入流编号）：暂停后重新开始使用新编号。"""
        return self._stream.stream_id

    @property
    def closed(self) -> bool:
        """closed（媒体输入已销毁）：监听暂停本身不销毁媒体连接。"""
        return self._closed

    @property
    def recording_phase(self) -> str:
        """recording_phase（录制阶段）：首帧确认，短暂丢帧不改变界面。"""
        if not self._running:
            return "idle"
        now = time.monotonic()
        if self._last_audio_at is None:
            return "starting" if now - self._started_at < self.INITIAL_AUDIO_GRACE else "interrupted"
        return "recording" if now - self._last_audio_at < self.AUDIO_GAP_GRACE else "interrupted"

    @property
    def diagnostics(self) -> dict[str, int | float | str | None]:
        """diagnostics（有界诊断快照）：不包含音频内容、设备凭据或主机地址。"""
        return {
            "blocks": self._frames_received,
            "bytes": self._bytes_received,
            "queue_depth": self.queue.qsize(),
            "dropped_chunks": self._dropped_chunks,
            "last_drop_at": self._last_drop_at,
            "last_error": self._last_error,
            "clock_uncertainty_seconds": (self._source_clock_uncertainty if self.continuous_asr
                                          else self._stream.clock_uncertainty_seconds),
        }

    async def start(self) -> None:
        """start（开始接收）：每条连续流只启动一次，旧队列不会跨流保留。"""
        if self._running:
            return
        if self._closed:
            raise RemoteAudioCaptureError("远端 PCM 流已关闭，必须为新连接建立新流。")
        if self._started or self._stream.closed:
            if self._restart_stream is None:
                raise RemoteAudioCaptureError("远端 PCM 流已关闭，必须为新连接建立新流。")
            self._retired_streams.append(self.stream_id)
            self._stream.close()
            self._stream = self._restart_stream(uuid4().hex)
        self._clear_pending_frames()
        self.ring_buffer.clear()
        self._frames_received = 0
        self._bytes_received = 0
        self._dropped_chunks = 0
        self._last_drop_at = None
        self._last_error = None
        self._stopped.clear()
        self._running = True
        self._started = True
        self._started_at = time.monotonic()
        self._last_audio_at = None
        self._source_clock_uncertainty = None
        self.changed.set()

    async def stop(self) -> None:
        """stop（停止接收）：关闭租约绑定的流并清空尚未处理的旧帧。"""
        self._running = False
        self.set_asr_owner(None, None)
        self._stream.close()
        self._clear_pending_frames()
        self._stopped.set()
        self.changed.set()

    async def close(self) -> None:
        """close（销毁媒体输入）：与可恢复的监听停止分开，旧连接永不重新启用。"""
        self._closed = True
        await self.stop()

    def set_asr_owner(self, stream_id: str | None, token: str | None, start_sample: int | None = None) -> None:
        """Publish the latest controller grant for this media connection's writer."""
        owner = (stream_id, token, start_sample) if stream_id and token and self.continuous_asr else None
        if owner != self.asr_owner:
            self.asr_owner = owner
            self._asr_error = None
            self._asr_failed.clear()
            self.changed.set()

    def note_asr_failure(self, stream_id: str, message: str) -> None:
        if self.asr_owner is not None and self.asr_owner[0] == stream_id:
            self._asr_error = RemoteAsrInputSourceError(stream_id, message)
            self._asr_failed.set()

    def accept_processed_frame(self, audio: AudioFrame) -> None:
        """Enqueue an authenticated source-process frame still on the current capture generation."""
        if not self._running or audio.processing_identity != (
            self.lease.device_id, self.lease.connection_generation, self.lease.executor_generation,
            self.lease.interaction_generation, self.stream_id,
        ):
            return
        self._source_clock_uncertainty = audio.clock_uncertainty_seconds
        self._publish_frame(audio)

    def accept_frame(self, frame: MediaFrame) -> AudioFrame | None:
        """accept_frame（接纳帧）：先核验核心租约与设备时钟，再入队。"""
        if (self._restart_stream is not None and not self._closed
                and (frame.stream_id in self._retired_streams or (not self._running and self._started
                                                                 and frame.stream_id == self.stream_id))):
            if self._same_lease(frame):
                return None  # 已结束输入的在途帧只能丢弃，不送入新一轮识别，也不误杀新流。
        if not self._running:
            raise RemoteAudioCaptureError("远端音频采集尚未启动或已停止。")
        try:
            audio = self._stream.accept(frame)
            if audio is None:
                return None
            self._publish_frame(audio)
            return audio
        except Exception as error:
            self._last_error = str(error)[:300]
            self._closed = True
            self._running = False
            self._stream.close()
            self._clear_pending_frames()
            self.ring_buffer.clear()
            self._stopped.set()
            self.changed.set()
            raise

    def _publish_frame(self, audio: AudioFrame) -> None:
        if audio.discontinuity_before:
            self._clear_pending_frames()
            self.ring_buffer.clear()
        self.ring_buffer.append(audio.pcm)
        now = time.monotonic()
        if self._last_audio_at is None or now - self._last_audio_at >= self.AUDIO_GAP_GRACE:
            self.changed.set()
        self._last_audio_at = now
        self._frames_received += 1
        self._bytes_received += len(audio.pcm)
        if self._on_audio_frame is not None:
            try:
                self._on_audio_frame(audio.pcm)
            except Exception as error:
                logger.warning("device.remote_audio_observer_failed error=%s", error)
        if self.queue.full():
            self.queue.get_nowait()
            self._dropped_chunks += 1
            self._last_drop_at = now
        self.queue.put_nowait(audio)

    def _same_lease(self, frame: MediaFrame) -> bool:
        """_same_lease（迟到帧身份）：丢弃例外仍要求原设备、核心和全部代次一致。"""
        return self._stream.matches_current_lease(frame)

    def _clear_pending_frames(self) -> None:
        while True:
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                return

    async def read(self) -> bytes:
        """read（读取采样）：兼容仅读取 PCM 字节的旧采集调用面。"""
        return (await self.read_frame()).pcm

    async def read_frame(self) -> AudioFrame:
        """read_frame（读取采集帧）：保留采样位置与主机单调时钟映射。"""
        if not self._running and self.queue.empty():
            raise RemoteAudioCaptureError("远端音频流已停止。")
        frame_task = asyncio.create_task(self.queue.get())
        stopped_task = asyncio.create_task(self._stopped.wait())
        tasks = [frame_task, stopped_task]
        if self.continuous_asr:
            tasks.append(asyncio.create_task(self._asr_failed.wait()))
        try:
            done, _ = await asyncio.wait(
                tasks, return_when=asyncio.FIRST_COMPLETED,
            )
            if stopped_task in done or not self._running:
                raise RemoteAudioCaptureError("远端音频流已停止。")
            if self._asr_error is not None:
                error, self._asr_error = self._asr_error, None
                self._asr_failed.clear()
                raise error
            frame = await frame_task
            if not self._running:
                raise RemoteAudioCaptureError("远端音频流已停止。")
            return frame
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def pending_frame_count(self) -> int:
        """pending_frame_count（待处理帧数）：与本机采集端口保持同一语义。"""
        return self.queue.qsize()

    def read_pending_frame(self) -> AudioFrame:
        """read_pending_frame（读取预录帧）：队列为空时抛出 asyncio.QueueEmpty。"""
        return self.queue.get_nowait()

    def preroll(self, milliseconds: int) -> bytes:
        """preroll（读取预录采样）：以 16 kHz 单声道 int16 计算字节数。"""
        if type(milliseconds) is not int or milliseconds < 0:
            raise ValueError("远端预录时长必须为非负整数。")
        byte_count = self.SAMPLE_RATE * self.CHANNELS * 2 * milliseconds // 1000
        return self.ring_buffer.read(byte_count)
