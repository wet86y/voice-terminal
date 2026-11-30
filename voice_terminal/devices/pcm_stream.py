"""Inbound PCM stream（上行原始音频流）：校验租约、采样连续性和时钟。"""
from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable

from ..controller.turn_workspace import AudioFrame
from .media_protocol import AudioProcessingStatus, MediaFrame, MediaProtocolError
from .opus_codec import OpusDecoder
from .registry import DeviceRegistry, InteractionLease

_ZERO_PCM_FRAME = bytes(640)  # 只恢复源端已确证的全零采样，不按幅度或 VAD 阈值过滤。


class PcmInputStream:
    """PcmInputStream（原始音频输入流）：标记采样缺口，由识别链路重新建立连续性。"""

    def __init__(self, *, stream_id: str, core_session_id: str, lease: InteractionLease, registry: DeviceRegistry,
                 map_device_time: Callable[[int], float | tuple[float, float]],
                 audio_codec: str = "pcm", encoder_pre_skip_samples: int = 0) -> None:
        if not isinstance(stream_id, str) or not stream_id or len(stream_id) > 128:
            raise ValueError("音频流编号无效。")
        self.stream_id = stream_id
        if (not isinstance(core_session_id, str) or not core_session_id or len(core_session_id) > 128
                or core_session_id != core_session_id.strip()):
            raise ValueError("核心运行编号无效。")
        self.core_session_id = core_session_id
        self.lease = lease
        self._registry = registry
        self._map_device_time = map_device_time
        if audio_codec not in {"pcm", "opus"}:
            raise ValueError("上行音频编解码模式无效。")
        if (type(encoder_pre_skip_samples) is not int or not 0 <= encoder_pre_skip_samples <= 320
                or (audio_codec == "pcm" and encoder_pre_skip_samples != 0)):
            raise ValueError("编码预延迟样本数无效。")
        self.audio_codec = audio_codec  # audio_codec（已在签名媒体握手中协商的上行编码）。
        self.encoder_pre_skip_samples = encoder_pre_skip_samples  # encoder_pre_skip_samples（Opus 编码器预延迟）。
        self._opus_decoder = OpusDecoder(16_000) if audio_codec == "opus" else None
        self._opus_pre_skip_remaining = encoder_pre_skip_samples
        self._opus_buffer = bytearray()
        self._opus_processing_chunks: deque[tuple[AudioProcessingStatus, int, bool]] = deque()
        self._opus_stream_start_sample: int | None = None
        self._opus_stream_start_host_time: float | None = None
        self._opus_output_samples = 0
        self._opus_discontinuity_pending = False
        self._opus_uncertainty: float | None = None
        self._last_reverse_generation: int | None = None  # _last_reverse_generation（拒绝旧设备播放参考状态回退）。
        self._next_sequence = 0
        self._next_sample: int | None = None
        self._last_device_time: int | None = None
        self._last_host_time: float | None = None
        self.clock_uncertainty_seconds: float | None = None  # clock_uncertainty_seconds（最近采集帧的时钟误差）。
        self.closed = False

    def close(self) -> None:
        """close（关闭流）：之后不能继续接纳帧。"""
        self.closed = True
        if self._opus_decoder is not None:
            self._opus_decoder.close()
            self._opus_decoder = None
        self._opus_buffer.clear()
        self._opus_processing_chunks.clear()

    def matches_current_lease(self, frame: MediaFrame) -> bool:
        """matches_current_lease（迟到帧所属身份）：只供结束输入的丢弃判断，不替代正常帧校验。"""
        return (self._registry.accepts(self.lease) and frame.device_id == self.lease.device_id
                and frame.core_session_id == self.core_session_id
                and type(frame.connection_generation) is int
                and frame.connection_generation == self.lease.connection_generation
                and type(frame.executor_generation) is int
                and frame.executor_generation == self.lease.executor_generation
                and type(frame.interaction_generation) is int
                and frame.interaction_generation == self.lease.interaction_generation)

    def accept(self, frame: MediaFrame) -> AudioFrame | None:
        """accept（接纳帧）：PCM 即时返回；Opus 先剔除编码预延迟并累计有效样本。"""
        if self.closed:
            raise MediaProtocolError("音频流已经关闭。")
        try:
            if not self._registry.accepts(self.lease):
                raise MediaProtocolError("交互设备租约已失效。")
            if (frame.device_id != self.lease.device_id or frame.core_session_id != self.core_session_id
                    or type(frame.connection_generation) is not int
                    or frame.connection_generation != self.lease.connection_generation
                    or type(frame.executor_generation) is not int
                    or frame.executor_generation != self.lease.executor_generation
                    or type(frame.interaction_generation) is not int
                    or frame.interaction_generation != self.lease.interaction_generation):
                raise MediaProtocolError("音频帧设备、核心或交互代次不匹配。")
            if frame.stream_id != self.stream_id:
                raise MediaProtocolError("音频流编号不匹配。")
            if frame.sequence < self._next_sequence:
                return None
            if frame.audio_codec != self.audio_codec:
                raise MediaProtocolError("音频帧编解码模式与签名媒体握手不一致。")
            processing = frame.audio_processing
            if (self._last_reverse_generation is not None
                    and processing.reverse_generation < self._last_reverse_generation):
                return None
            if (type(frame.start_sample) is not int or frame.start_sample < 0
                    or type(frame.sample_count) is not int or not 0 < frame.sample_count <= 320
                    or type(frame.device_time_us) is not int or frame.device_time_us < 0
                    or type(frame.discontinuity_before) is not bool
                    or not isinstance(frame.payload, bytes)):
                raise MediaProtocolError("原始音频采样格式或长度无效。")
            if self.audio_codec == "pcm" and len(frame.payload) != frame.sample_count * 2:
                raise MediaProtocolError("PCM 音频负载长度与有效采样数不一致。")
            if self.audio_codec == "opus" and (frame.sample_count != 320
                    or not 0 < len(frame.payload) <= 1275):
                raise MediaProtocolError("Opus 帧必须包含一个有效的 20 ms 单声道包。")
            gap = (frame.discontinuity_before or frame.sequence != self._next_sequence
                   or self._next_sample is not None and frame.start_sample != self._next_sample)
            if frame.device_time_us == 0 or self._next_sample is not None and frame.start_sample < self._next_sample:
                return None
            if self._last_device_time is not None and frame.device_time_us <= self._last_device_time:
                return None
            try:
                mapped = self._map_device_time(frame.device_time_us)
            except ValueError:
                return None  # 等待时钟续测，保留媒体及下行播放。
            uncertainty = None
            if isinstance(mapped, tuple):
                if len(mapped) != 2:
                    raise MediaProtocolError("设备时钟映射结果无效。")
                host_time, uncertainty = mapped
                if (isinstance(uncertainty, bool) or not isinstance(uncertainty, (float, int))
                        or not math.isfinite(uncertainty) or uncertainty < 0):
                    raise MediaProtocolError("设备时钟误差无效。")
            else:
                host_time = mapped
            if isinstance(host_time, bool) or not isinstance(host_time, (float, int)) or not math.isfinite(host_time):
                raise MediaProtocolError("设备时钟无法映射到可信的主机时间。")
            if self._last_host_time is not None and host_time <= self._last_host_time:
                return None
            self._next_sequence = frame.sequence + 1
            self._next_sample = frame.start_sample + frame.sample_count
            self._last_device_time = frame.device_time_us
            self._last_host_time = float(host_time)
            self.clock_uncertainty_seconds = float(uncertainty) if uncertainty is not None else None
            self._last_reverse_generation = processing.reverse_generation
            processing_identity = (
                self.lease.device_id,
                self.lease.connection_generation,
                self.lease.executor_generation,
                self.lease.interaction_generation,
                self.stream_id,
            )
            if self._opus_decoder is None:
                return AudioFrame(
                    frame.payload, frame.start_sample, float(host_time), self.clock_uncertainty_seconds,
                    processing, processing_identity, gap,
                )
            if gap and frame.sequence:
                self._opus_decoder.close()
                self._opus_decoder = OpusDecoder(16_000)
                self._opus_pre_skip_remaining = self.encoder_pre_skip_samples
                self._opus_buffer.clear()
                self._opus_processing_chunks.clear()
                self._opus_stream_start_sample = None
                self._opus_output_samples = 0
            self._opus_discontinuity_pending |= gap
            decoded = self._opus_decoder.decode(frame.payload)
            if not isinstance(decoded, bytes) or len(decoded) % 2:
                raise MediaProtocolError("Opus 解码器返回了不完整的 PCM 采样。")
            if self._opus_stream_start_sample is None:
                self._opus_stream_start_sample = frame.start_sample
                self._opus_stream_start_host_time = float(host_time)
            if self._opus_pre_skip_remaining:
                skipped = min(self._opus_pre_skip_remaining, len(decoded) // 2)
                decoded = decoded[skipped * 2:]
                self._opus_pre_skip_remaining -= skipped
            self._opus_buffer.extend(decoded)
            # Header facts describe original source samples. The first decoded
            # packet contributes only 320-L samples, but its source facts own all
            # 320 positions, including the L samples decoded from the next packet.
            self._opus_processing_chunks.append((processing, frame.sample_count, frame.source_pcm_all_zero))
            self._opus_uncertainty = float(uncertainty) if uncertainty is not None else self._opus_uncertainty
            output_bytes = 320 * 2
            if len(self._opus_buffer) < output_bytes:
                return None
            output_processing = self._consume_opus_processing(320)
            pcm = bytes(self._opus_buffer[:output_bytes])
            del self._opus_buffer[:output_bytes]
            start_sample = self._opus_stream_start_sample + self._opus_output_samples
            captured_at = self._opus_stream_start_host_time + self._opus_output_samples / 16_000
            self._opus_output_samples += 320
            output_gap = self._opus_discontinuity_pending
            self._opus_discontinuity_pending = False
            return AudioFrame(
                pcm, start_sample, captured_at, self._opus_uncertainty,
                output_processing, processing_identity, output_gap,
            )
        except Exception:
            self.close()
            raise

    def _consume_opus_processing(self, sample_count: int) -> AudioProcessingStatus:
        """沿去除 pre-skip 后的原 source 范围消费同帧事实，并恢复已确证数字静音。"""
        remaining = sample_count
        statuses: list[AudioProcessingStatus] = []
        while remaining > 0 and self._opus_processing_chunks:
            status, available, all_zero = self._opus_processing_chunks[0]
            consumed = min(remaining, available)
            statuses.append(status)
            if all_zero:
                offset = sample_count - remaining
                self._opus_buffer[offset * 2:(offset + consumed) * 2] = _ZERO_PCM_FRAME[:consumed * 2]
            remaining -= consumed
            if consumed == available:
                self._opus_processing_chunks.popleft()
            else:
                self._opus_processing_chunks[0] = (status, available - consumed, all_zero)
        if remaining or not statuses:
            raise MediaProtocolError("Opus 解码输出没有对应的前处理状态。")

        severity = {"ready": 0, "degraded": 1, "error": 2, "unavailable": 3}
        state = max((item.state for item in statuses), key=lambda value: severity[value])
        if any(item.near_end_voice is True for item in statuses):
            near_end_voice: bool | None = True
        elif all(item.near_end_voice is False for item in statuses):
            near_end_voice = False
        else:
            near_end_voice = None
        reverse_generation = statuses[-1].reverse_generation
        same_reference = all(item.reverse_generation == reverse_generation for item in statuses)
        protected = (state == "ready" and same_reference
                     and all(item.protected_interruption_available for item in statuses))
        error = next((item.error for item in statuses if item.error is not None), None)
        if state == "ready" and (near_end_voice is None or error is not None):
            state = "degraded"
            protected = False
        if state != "ready":
            near_end_voice = None
            protected = False
        return AudioProcessingStatus(state, near_end_voice, protected, reverse_generation, error)
