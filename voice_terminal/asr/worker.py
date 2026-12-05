from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .continuous import Checkpoint, ContinuousRecognition, ContinuousWindow, StreamError
from .protocol import (OBSERVATION_SEGMENT_MAX_BYTES, STREAM_SOURCE_TYPES, STREAM_TYPES,
                       asr_result, decode_audio_chunk, decode_stream_message)
from ..compute import process_memory_bytes, hardware_status
from ..resources import registry, model_load_footprint
from ..tensor_runtime import cuda_tensor_loaded

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AsrInferenceResult:
    """累计转写以及本次是否输出新增文字或结束标点。"""

    text: str
    emitted: bool
    latency: dict[str, float | int] | None = None  # latency（本次识别分段耗时，毫秒）。
    segments: list[dict] | None = None # 新增识别正文及来源采样范围。


@dataclass(frozen=True)
class ObservationInference:
    """单个后台转写任务及其连接所有权。"""

    connection: Any
    request_id: str
    route: str
    task: asyncio.Task


class AsrWorkerEngine:
    def __init__(
        self,
        *,
        model_dir: Path,
        device: str,
        sample_rate: int = 16000,
        chunk_size: tuple[int, int, int] = (0, 8, 4),  # chunk_size（分块配置）：480 毫秒输入、240 毫秒前瞻。
        encoder_chunk_look_back: int = 4,
        decoder_chunk_look_back: int = 1,
        fallback_device: str = "cpu",
        punctuation_model_dir: Path | None = None,  # punctuation_model_dir（必需标点目录；省略时使用固定同级目录）。
        punctuation_device: str = "cpu",  # punctuation_device（标点推理设备）。
        offline_model_dir: Path | None = None,  # offline_model_dir（固定离线权重目录）。
        dual_pass_enabled: bool = False,  # dual_pass_enabled（双路开关）。
    ) -> None:
        self.model_dir = model_dir
        from .dual_pass import DualPassLane
        self.offline = DualPassLane(offline_model_dir) if offline_model_dir is not None else None
        self.dual_pass_enabled = dual_pass_enabled
        self._configuration_lock = asyncio.Lock()  # configuration_lock（离线及设备切换互斥）。
        self.observation_inference: ObservationInference | None = None
        self.pending_user_refinements = 0  # pending_user_refinements（已派发或排队的用户离线精修数）。
        # device（请求设备）：auto/cpu/cuda；self.device（实际设备）由加载结果决定。
        self.requested_device = device
        self.device = "cpu"
        self.fallback_device = fallback_device
        self.load_error: str | None = None
        self.sample_rate = sample_rate
        self.chunk_size = chunk_size
        self.encoder_chunk_look_back = encoder_chunk_look_back
        self.decoder_chunk_look_back = decoder_chunk_look_back
        self._model: Any = None
        self._model_loading = False  # model_loading（模型子进程正在加载）。
        self._device_switching = False  # device_switching（设备热切换事务进行中）。
        from .punctuation import StreamingPunctuation, TextPunctuationLane, REALTIME_PUNC_MODEL
        punctuation_model_dir = punctuation_model_dir or model_dir.parent / REALTIME_PUNC_MODEL
        self.punctuation = StreamingPunctuation(punctuation_model_dir, punctuation_device)
        self.text_punctuation = TextPunctuationLane(punctuation_model_dir, punctuation_device)
        # paraformer-zh-streaming emits text for the current streaming
        # window, not a complete transcript for the whole turn.  Keep the
        # cumulative transcript separately so later windows cannot replace
        # earlier words with only the last emitted characters.
        self._transcript_by_turn: dict[str, str] = {}
        self._pending_audio_by_turn: dict[str, bytearray] = {}
        self._chunk_count_by_turn: dict[str, int] = {}
        self._byte_count_by_turn: dict[str, int] = {}
        self._model_call_count_by_turn: dict[str, int] = {}
        self._last_log_at_by_turn: dict[str, float] = {}
        # executor（专用执行线程）：模型加载、预热和推理使用同一条原生通道。
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="asr-inference")
        self._inference_lock = asyncio.Lock()  # inference_lock（识别通道锁）：保护共享模型与轮次状态。
        self._load_lock = threading.RLock()
        self._timing = threading.local()  # timing（线程内计时）：不把线程排队算进模型调用。
        self._call_latency: dict[str, float | int] = {}
        self._span_positions: dict[str, int] = {}
        self._span_revisions: dict[str, int] = {}
        self._current_spans: list[dict] = []
        self.model_warmed = False  # model_warmed（已完成真实推理预热）。
        self.resource_footprint = None  # resource_footprint（Paraformer 子进程的加载及预热内存增量）。
        self.startup_timings_ms = {}  # startup_timings_ms（各启动阶段耗时，毫秒）。
        registry.observe(self, "asr_pending_pcm", lambda value: sum(len(p) for p in value._pending_audio_by_turn.values()))
        self.continuous = ContinuousRecognition(self)
        registry.observe(self, "asr_continuous_pcm", lambda value: sum(
            len(audio.pcm) for stream in tuple(value.continuous.streams.values()) if (audio := stream.audio) is not None))

    @property
    def chunk_stride_samples(self) -> int:
        """chunk_stride_samples（模型输入窗口采样数）。

        Paraformer（流式识别模型）在 16 千赫兹时使用 chunk_size[1] * 960
        作为输入步长；默认 [0, 8, 4] 对应 7,680 个采样点，即 480 毫秒。
        """

        middle_chunks = self.chunk_size[1] if len(self.chunk_size) > 1 else 8
        return max(1, int(self.sample_rate * middle_chunks * 60 / 1000))

    @property
    def model_loaded(self) -> bool:
        """Whether the real recognizer has completed loading."""

        return self._model is not None and getattr(self._model, "alive", True)

    @property
    def model_loading(self) -> bool:
        """model_loading（模型加载或设备切换期间的只读状态）。"""

        return self._model_loading or self._device_switching

    @property
    def chunk_stride_bytes(self) -> int:
        # The Worker accepts mono signed 16-bit PCM.
        return self.chunk_stride_samples * 2

    def load(self) -> None:
        with self._load_lock:
            self._load_model()
            if self.punctuation is not None:
                if not getattr(self.punctuation, "_load_attempted", False):
                    with model_load_footprint() as footprint:
                        self.punctuation.load()
                    self.punctuation.resource_footprint = footprint

    def _load_model(self, *, require_cuda: bool = False, ignore_host_fallback: bool = False) -> None:
        # _load_lock（模型生命周期锁）必须覆盖所有加载入口，包括热切换与
        # 惰性推理加载；否则健康检查和切换可能同时启动两个 GPU 子进程。
        with self._load_lock:
            if self.model_loaded:
                return
            self._model_loading = True
            try:
                if self._model is not None:
                    self._model.close()
                    self._model = None
                if not self.model_dir.is_dir():
                    raise FileNotFoundError(f"Paraformer（流式识别）模型目录不存在：{self.model_dir}")
                from ..model_process import ModelProcess
                started = time.perf_counter()
                try:
                    model = ModelProcess(
                        "streaming", self.model_dir, device=self.requested_device,
                        fallback_device=self.fallback_device,
                        require_cuda=require_cuda, ignore_host_fallback=ignore_host_fallback,
                        model_options={"sample_rate": self.sample_rate, "chunk_size": self.chunk_size,
                            "encoder_chunk_look_back": self.encoder_chunk_look_back,
                            "decoder_chunk_look_back": self.decoder_chunk_look_back},
                    )
                    self._model = model
                    self.device = "cuda" if str(model.device).startswith("cuda") else "cpu"
                    self.model_warmed = bool(model.warmed)
                    self.load_error = model.load_error
                    self.resource_footprint = model.resource_footprint
                    self.startup_timings_ms["model_process"] = (time.perf_counter() - started) * 1000
                    logger.info("asr.worker.model_ready model_dir=%s pid=%s requested_device=%s device=%s warmed=%s",
                                self.model_dir, model.pid, self.requested_device, self.device, self.model_warmed)
                except Exception as exc:
                    self._model = None
                    self.model_warmed = False
                    self.resource_footprint = None
                    self.load_error = str(exc)
                    raise
            finally:
                self._model_loading = False

    async def prepare(self) -> None:
        """prepare（准备）：在识别专用线程完成加载和预热。"""
        future = asyncio.get_running_loop().run_in_executor(self._executor, self.load)
        await self._await_native(future)
        if self.offline is not None:
            await self.offline.configure(self.dual_pass_enabled, self.device)

    async def configure_device(self, device: str, *, allow_cuda_fallback: bool = False) -> dict[str, Any]:  # allow_cuda_fallback（仅回滚允许 GPU 偏好恢复到原 CPU 实际设备）。
        async with self._configuration_lock:
            return await self._configure_device(device, allow_cuda_fallback=allow_cuda_fallback)

    async def _configure_fast_mode(self, enabled: bool) -> None:
        """配置锁内调用；调用方已通过设置事务暂停输入，不重载模型权重。"""
        from ..audio_enhancements import asr_chunk_size

        target = asr_chunk_size(enabled)
        if self.chunk_size == target and self.model_warmed:
            return
        async with self._inference_lock:
            self.continuous.reset()
            active_turns = set().union(
                self._transcript_by_turn, self._pending_audio_by_turn, self._chunk_count_by_turn,
                self._byte_count_by_turn, self._model_call_count_by_turn, self._last_log_at_by_turn,
                self._span_positions, self._span_revisions,
            )
            for turn_id in active_turns:
                await self._clear_turn(turn_id)
            self.model_warmed = False

            def configure():
                self.load()
                return self._model.configure_streaming(enabled)

            future = asyncio.get_running_loop().run_in_executor(self._executor, configure)
            status = await self._await_native(future)
            if status.get("chunk_size") != list(target) or status.get("model_warmed") is not True:
                raise RuntimeError("流式识别快速模式未完成参数切换及预热")
            self.chunk_size = target
            self.continuous.stride = self.chunk_stride_samples
            self.model_warmed = True

    async def _configure_device(self, device: str, *, allow_cuda_fallback: bool = False) -> dict[str, Any]:
        """替换 Paraformer 模型子进程；调用方须先暂停输入并处理失败回滚。"""
        if device not in {"auto", "cpu", "cuda"}:
            raise ValueError("device（目标设备模式）必须是 auto、cpu 或 cuda")
        async with self._inference_lock:
            self._device_switching = True
            try:
                self.continuous.reset()
                dual_pass_was_enabled = bool(self.offline is not None and self.dual_pass_enabled)
                previous_actual = self.device
                active_turns = set().union(
                    self._transcript_by_turn, self._pending_audio_by_turn, self._chunk_count_by_turn,
                    self._byte_count_by_turn, self._model_call_count_by_turn, self._last_log_at_by_turn,
                    self._span_positions, self._span_revisions,
                )
                for turn_id in active_turns:
                    await self._clear_turn(turn_id)
                if dual_pass_was_enabled:
                    await self.offline.configure(False, previous_actual)

                def unload_primary():
                    with self._load_lock:
                        model, self._model = self._model, None
                        self.model_warmed = False
                        self.resource_footprint = None
                        self.device = "unknown"
                        close = getattr(model, "close", None)
                        if callable(close):
                            close()

                future = asyncio.get_running_loop().run_in_executor(self._executor, unload_primary)
                await self._await_native(future)
                self.requested_device = device
                future = asyncio.get_running_loop().run_in_executor(
                    self._executor, lambda: self._load_model(require_cuda=device == "cuda" and not allow_cuda_fallback,
                                                              ignore_host_fallback=device == "cuda"))
                await self._await_native(future)
                if device == "cuda" and self.device != "cuda" and not allow_cuda_fallback:
                    raise RuntimeError("显式请求 cuda（图形处理器），但 Paraformer 实际运行于 cpu（中央处理器）。")
                if dual_pass_was_enabled:
                    await self.offline.configure(True, self.device, strict=True,
                                                  ignore_host_fallback=device == "cuda")
                self.fallback_device = self.device
                return {"requested_device": self.requested_device, "device": self.device,
                        "model_warmed": self.model_warmed, "resource_status": self._model.resource_status,
                        "resource_footprint": self.resource_footprint,
                        "offline": self.offline.status() if self.offline is not None else {"status": "DISABLED"}}
            except BaseException:
                # Keep the last requested mode visible while the runtime performs
                # its explicit rollback to the previous preference.
                self.requested_device = device
                raise
            finally:
                self._device_switching = False

    def close(self) -> None:
        """close（关闭）：工作进程结束时回收专用通道。"""
        with self._load_lock:
            model, self._model = self._model, None
            if model is not None:
                model.close()
        self._executor.shutdown(wait=True, cancel_futures=True)
        if self.offline is not None:
            self.offline.close()
        if self.punctuation is not None:
            self.punctuation.close()
        self.text_punctuation.close()

    @staticmethod
    async def _await_native(future: asyncio.Future) -> Any:
        # shield（取消屏障）：缓存和租约只能在原生调用完成之后清理。
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            while not future.done():
                try:
                    await asyncio.shield(future)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if future.done() and not future.cancelled():
                future.exception()
            raise

    def _infer_sync(self, turn_id: str, pcm: bytes, is_final: bool) -> str:
        # 租约在原生线程内持有；异步请求取消不释放正在读取的输入。
        with registry.lease("asr_native_pcm", pcm, release_on="native_complete"):
            return self._infer_owned_sync(turn_id, pcm, is_final)

    def _infer_owned_sync(self, turn_id: str, pcm: bytes, is_final: bool) -> str:
        self.load()
        started = time.perf_counter_ns()
        text = self._model.infer_stream(turn_id, pcm, is_final)
        self._timing.model_ms = (time.perf_counter_ns() - started) / 1_000_000
        # Do not strip each window before concatenating.  A leading space can
        # be meaningful at an English word boundary; trim only when the
        # cumulative transcript is published.
        return text

    async def infer_continuous(self, key: str, pcm: bytes, *, checkpoint_sample: int | None = None,
                               final: bool = False, fork: tuple[str, Checkpoint] | None = None) -> ContinuousWindow:
        """Run one source window using the same model and streaming punctuation lane."""
        from .text import normalize_asr_text

        submitted = time.perf_counter_ns()

        def run(lane_wait_ms: float, queued: int) -> ContinuousWindow:
            started = time.perf_counter_ns()
            self.load()
            with registry.lease("asr_native_pcm", pcm, release_on="native_complete"):
                model_started = time.perf_counter_ns()
                try:
                    if fork is not None:
                        source, checkpoint = fork
                        raw = self._model.finalize_stream_checkpoint(key, pcm, source, checkpoint.sample)
                    elif checkpoint_sample is not None:
                        raw = self._model.infer_stream_checkpoint(key, pcm, checkpoint_sample)
                    else:
                        raw = self._model.infer_stream(key, pcm, final)
                    punctuation_started = time.perf_counter_ns()
                    text = normalize_asr_text(raw)
                    snapshot = None
                    if self.punctuation is not None:
                        if fork is not None:
                            self.punctuation.restore_turn(key, fork[1].punctuation)
                        text = normalize_asr_text(self.punctuation.process(key, text, final=final))
                        if checkpoint_sample is not None:
                            snapshot = self.punctuation.snapshot_turn(key)
                    ended = time.perf_counter_ns()
                    return ContinuousWindow(text, snapshot, {
                        "lane_wait_ms": lane_wait_ms, "executor_wait_ms": (started - queued) / 1_000_000,
                        "native_ms": (ended - started) / 1_000_000,
                        "model_ms": (punctuation_started - model_started) / 1_000_000,
                        "punctuation_ms": (ended - punctuation_started) / 1_000_000, "model_calls": 1,
                    })
                finally:
                    if final and self.punctuation is not None:
                        self.punctuation.clear_turn(key)

        async with self._inference_lock:
            queued = time.perf_counter_ns()
            future = asyncio.get_running_loop().run_in_executor(self._executor, run, (queued - submitted) / 1_000_000, queued)
            try:
                return await self._await_native(future)
            except BaseException:
                await self._clear_turn(key)
                raise

    async def clear_turn(self, turn_id: str) -> None:
        """clear_turn（结束轮次）：与推理及设备切换共用同一生命周期锁。"""
        async with self._inference_lock:
            await self._clear_turn(turn_id)

    async def _clear_turn(self, turn_id: str) -> None:
        """持锁调用；子进程通信及标点清理均在识别专用线程完成。"""
        def release_native():
            if self.punctuation is not None:
                self.punctuation.clear_turn(turn_id)
            if self._model is not None and getattr(self._model, "alive", True):
                try:
                    self._model.clear_turn(turn_id)
                except Exception:
                    logger.debug("asr.worker.turn_cache_clear_failed turn_id=%s", turn_id, exc_info=True)

        future = asyncio.get_running_loop().run_in_executor(self._executor, release_native)
        try:
            await self._await_native(future)
        finally:
            # 轮次字典只在事件循环内变更；取消也要等原生清理完成后再释放。
            self._transcript_by_turn.pop(turn_id, None)
            self._pending_audio_by_turn.pop(turn_id, None)
            self._chunk_count_by_turn.pop(turn_id, None)
            self._byte_count_by_turn.pop(turn_id, None)
            self._model_call_count_by_turn.pop(turn_id, None)
            self._last_log_at_by_turn.pop(turn_id, None)
            self._span_positions.pop(turn_id, None)
            self._span_revisions.pop(turn_id, None)

    async def _infer_window(self, turn_id: str, pcm: bytes, is_final: bool) -> str:
        """在同一专用线程执行识别窗口与实时标点，返回可追加的文本增量。"""

        self._model_call_count_by_turn[turn_id] = self._model_call_count_by_turn.get(turn_id, 0) + 1
        submitted = time.perf_counter_ns()

        def run() -> tuple[str, float, float, float, float]:
            started = time.perf_counter_ns()
            self._timing.model_ms = 0.0
            from .text import normalize_asr_text
            text = normalize_asr_text(self._infer_sync(turn_id, pcm, is_final))
            model_ms = self._timing.model_ms
            punctuation_ms = 0.0  # punctuation_ms（本窗标点处理耗时，独立于识别推理）。
            if self.punctuation is not None:
                punc_started = time.perf_counter_ns()
                text = normalize_asr_text(self.punctuation.process(turn_id, text, final=is_final))
                punctuation_ms = (time.perf_counter_ns() - punc_started) / 1_000_000
            return (text, (started - submitted) / 1_000_000,
                    (time.perf_counter_ns() - started) / 1_000_000, model_ms, punctuation_ms)

        future = asyncio.get_running_loop().run_in_executor(self._executor, run)
        text, executor_wait_ms, native_ms, model_ms, punctuation_ms = await self._await_native(future)
        start_sample = self._span_positions.get(turn_id, 0)
        end_sample = start_sample + len(pcm) // 2
        self._span_positions[turn_id] = end_sample
        if text:
            revision = self._span_revisions.get(turn_id, 0) + 1
            self._span_revisions[turn_id] = revision
            self._current_spans.append({"revision": revision, "text_delta": text,
                "audio_start_sample": start_sample if end_sample > start_sample else max(0, end_sample-self.chunk_stride_samples),
                "audio_end_sample": end_sample})

        for key, value in (("executor_wait_ms", executor_wait_ms), ("native_ms", native_ms),
                           ("model_ms", model_ms), ("punctuation_ms", punctuation_ms)):
            self._call_latency[key] = self._call_latency.get(key, 0.0) + value
        self._call_latency["model_calls"] = self._call_latency.get("model_calls", 0) + 1
        logger.info(
            "asr.worker.window turn_id=%s final=%s audio_ms=%.1f executor_wait_ms=%.1f native_ms=%.1f model_ms=%.1f",
            turn_id, is_final, len(pcm) / (self.sample_rate * 2) * 1000,
            executor_wait_ms, native_ms, model_ms,
        )
        return text

    async def infer(self, turn_id: str, pcm: bytes, is_final: bool) -> AsrInferenceResult:
        submitted = time.perf_counter_ns()
        async with self._inference_lock:
            self._call_latency = {"lane_wait_ms": (time.perf_counter_ns() - submitted) / 1_000_000,
                                  "executor_wait_ms": 0.0, "native_ms": 0.0, "model_ms": 0.0,
                                  "punctuation_ms": 0.0, "model_calls": 0}
            try:
                return await self._infer_serial(turn_id, pcm, is_final)
            except BaseException:
                await self._clear_turn(turn_id)
                raise

    async def _infer_serial(self, turn_id: str, pcm: bytes, is_final: bool) -> AsrInferenceResult:
        started = time.perf_counter()
        self._current_spans = []
        self._chunk_count_by_turn[turn_id] = self._chunk_count_by_turn.get(turn_id, 0) + 1
        self._byte_count_by_turn[turn_id] = self._byte_count_by_turn.get(turn_id, 0) + len(pcm)

        pending = self._pending_audio_by_turn.setdefault(turn_id, bytearray())
        pending.extend(pcm)
        emitted_parts: list[str] = []

        if is_final:
            # Normally the final call contains only the remaining partial
            # window.  If the transport ever batches more than one window,
            # flush complete windows first and mark only the last call final.
            while len(pending) > self.chunk_stride_bytes:
                window = bytes(pending[: self.chunk_stride_bytes])
                del pending[: self.chunk_stride_bytes]
                emitted_parts.append(await self._infer_window(turn_id, window, False))
            # is_final（最终刷新）：整窗音频已消费时，仍用空 PCM（脉冲编码音频）
            # 刷新 Paraformer（流式识别模型）的缓存尾字；从未推理的空轮次不调用模型。
            if pending or self._model_call_count_by_turn.get(turn_id, 0):
                window = bytes(pending)
                pending.clear()
                emitted_parts.append(await self._infer_window(turn_id, window, True))
        else:
            # Microphone callbacks arrive every 20 ms, while FunASR's
            # paraformer streaming API expects a much larger model window
            # chunk_size（分块配置）默认 [0, 8, 4]，对应 480 毫秒输入窗口。
            while len(pending) >= self.chunk_stride_bytes:
                window = bytes(pending[: self.chunk_stride_bytes])
                del pending[: self.chunk_stride_bytes]
                emitted_parts.append(await self._infer_window(turn_id, window, False))

        emitted_text = "".join(emitted_parts)
        if emitted_text:
            self._transcript_by_turn[turn_id] = self._transcript_by_turn.get(turn_id, "") + emitted_text
        text = self._transcript_by_turn.get(turn_id, "").strip()
        elapsed_ms = (time.perf_counter() - started) * 1000
        now = time.monotonic()
        last_log_at = self._last_log_at_by_turn.get(turn_id, 0.0)
        if is_final or emitted_text or not last_log_at or now - last_log_at >= 1.0:
            logger.info(
                "asr.worker.infer turn_id=%s chunk_count=%d bytes=%d final=%s pending_bytes=%d model_calls=%d elapsed_ms=%.1f emitted_len=%d transcript_len=%d text=%r",
                turn_id,
                self._chunk_count_by_turn[turn_id],
                self._byte_count_by_turn[turn_id],
                is_final,
                len(pending),
                self._model_call_count_by_turn.get(turn_id, 0),
                elapsed_ms,
                len(emitted_text),
                len(text),
                text[:120],
            )
            self._last_log_at_by_turn[turn_id] = now
        else:
            logger.debug(
                "asr.worker.infer_chunk turn_id=%s bytes=%d final=%s pending_bytes=%d elapsed_ms=%.1f transcript_len=%d",
                turn_id,
                len(pcm),
                is_final,
                len(pending),
                elapsed_ms,
                len(text),
            )
        if is_final:
            # Return the final cumulative text before releasing per-turn
            # model cache and aggregation state.
            await self._clear_turn(turn_id)
        return AsrInferenceResult(text=text, emitted=bool(emitted_text), segments=list(self._current_spans), latency=dict(self._call_latency))

    async def transcribe_reference(self, turn_id: str, pcm: bytes) -> dict:
        """参考音频绕过所有热词处理；只在最后执行一次整段标点。"""
        fallback = None
        text = ""
        route = "streaming"
        if self.dual_pass_enabled and self.offline is not None:
            try:
                result = await self.offline.infer(pcm, hotwords=[], purpose="reference")
                text = str((result or {}).get("text") or "").strip()
                if not text:
                    raise RuntimeError("离线精修不可用或未返回文字")
                route = "offline"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                fallback = str(exc)
        if not text:
            parts = []
            try:
                # 每窗单独取得主模型锁，允许麦克风窗口穿插；缓存使用独立请求编号。
                for start in range(0, len(pcm), self.chunk_stride_bytes):
                    async with self._inference_lock:
                        future = asyncio.get_running_loop().run_in_executor(
                            self._executor, self._infer_sync, turn_id, pcm[start:start+self.chunk_stride_bytes], False)
                        parts.append(await self._await_native(future))
                    await asyncio.sleep(0)
                async with self._inference_lock:
                    parts.append(await self._await_native(asyncio.get_running_loop().run_in_executor(
                        self._executor, self._infer_sync, turn_id, b"", True)))
                text = "".join(parts).strip()
            finally:
                await self.clear_turn(turn_id)
        if not text:
            raise ValueError("参考音频未识别到有效文字，请手动填写或更换音频")
        result = await self.text_punctuation.process(text, final=True)
        return {**result, "complete": True, "route": route, "fallback_reason": fallback}


    def observation_route(self, *, allow_streaming: bool) -> str | None:
        """用户工作无积压时派发一个程序音段；切换中保留原始音频。"""
        if (self.observation_inference is not None or self.pending_user_refinements
                or self._configuration_lock.locked() or self._inference_lock.locked()
                or not self.model_loaded):
            return None
        if self.dual_pass_enabled:
            return "offline" if self.offline is not None and self.offline.status()["status"] == "READY" else None
        return "streaming" if allow_streaming and not self._pending_audio_by_turn and not self.continuous.claim_pending else None

    async def transcribe_observation(self, turn_id: str, pcm: bytes, route: str) -> dict:
        """同一模型完成程序音闭段，保持程序音身份并跳过用户热词。"""
        if route == "offline":
            result = await self.offline.infer(pcm, purpose="observation")
            if result is None:
                return {"status": "deferred"}
            return {"status": "complete", "text": result["text"], "route": route}
        try:
            for start in range(0, len(pcm), self.chunk_stride_bytes):
                await self.infer(turn_id, pcm[start:start + self.chunk_stride_bytes], False)
                await asyncio.sleep(0)
            result = await self.infer(turn_id, b"", True)
            return {"status": "complete", "text": result.text, "route": route}
        finally:
            if turn_id in self._pending_audio_by_turn:
                await self.clear_turn(turn_id)


async def handle_asr_connection(websocket: Any, engine: AsrWorkerEngine) -> None:
    owned_turns: set[str] = set()
    send_lock = asyncio.Lock()
    refinements: set[asyncio.Task] = set()
    completed_segments: set[tuple[str, str, int, int]] = set()
    continuous = getattr(engine, "continuous", None)

    async def send(payload):
        async with send_lock:
            await websocket.send(json.dumps(payload, ensure_ascii=False))

    async def refine_segment(message, pcm):
        try:
            result = await engine.offline.infer(pcm, hotwords=message.get("hotwords", []), purpose="conversation")
            if result is not None:
                await send({"type": "asr.refined", "turn_id": message["turn_id"],
                    "segment_id": message["segment_id"], "start_sample": message["start_sample"],
                    "parent_turn_id": message.get("parent_turn_id", message["turn_id"]),
                    "revision": message.get("revision", 1),
                    "end_sample": message["end_sample"],
                    "source": "paraformer_offline", **result})
            else:
                await send({"type": "asr.refinement_failed", "turn_id": message["turn_id"],
                            "segment_id": message["segment_id"],
                            "revision": message.get("revision", 1),
                            "error": engine.offline.error or "离线精修不可用或已切换"})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("asr.offline_failed")
            await send({"type": "asr.refinement_failed", "turn_id": message["turn_id"],
                        "segment_id": message["segment_id"], "revision": message.get("revision", 1), "error": str(exc)})

    async def respond(message, operation):
        try:
            result = await operation()
            await send({"type": "health", "request_id": message.get("request_id"), **result})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await send({"type": "error", "request_id": message.get("request_id"), "message": str(exc)})

    async def respond_observation(job: ObservationInference):
        try:
            try:
                result = await job.task
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                result = {"status": "deferred"}
            await send({"type": "health", "request_id": job.request_id, "result": result})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await send({"type": "error", "request_id": job.request_id, "message": str(exc)})
        finally:
            if engine.observation_inference is job:
                engine.observation_inference = None

    def cancel_observation(*, streaming_only=False, owned_request=None):
        job = getattr(engine, "observation_inference", None)
        if (job is not None and (not streaming_only or job.route == "streaming")
                and (owned_request is None or (job.connection is websocket and job.request_id == owned_request))
                and not job.task.done() and not job.task.cancelling()):
            job.task.cancel()

    def background(coroutine):
        task = asyncio.create_task(coroutine)
        refinements.add(task)
        task.add_done_callback(refinements.discard)
        return task

    def user_refinement_done(_task):
        engine.pending_user_refinements -= 1

    async def configure_dual(message):
        async with engine._configuration_lock:
            fields = {key: message[key] for key in ("dual_pass", "asr_fast_mode") if key in message}
            if not fields or any(type(value) is not bool for value in fields.values()):
                raise ValueError("识别设置必须包含有效的布尔开关")
            if "dual_pass" in fields and engine.offline is None:
                raise ValueError("离线模型目录未配置")
            if fields.get("dual_pass") and not engine.model_loaded:
                raise ValueError("主识别模型尚未就绪，无法确定双路实际设备")
            cancel_observation()
            if "asr_fast_mode" in fields:
                await engine._configure_fast_mode(fields["asr_fast_mode"])
            if "dual_pass" in fields:
                await engine.offline.configure(fields["dual_pass"], engine.device, strict=True)
                engine.dual_pass_enabled = fields["dual_pass"]
            return {"status": "READY", "model_loaded": engine.model_loaded,
                    "device": engine.device, "chunk_size": list(engine.chunk_size),
                    "offline": engine.offline.status() if engine.offline is not None else {"status": "DISABLED"}}
    peer = getattr(websocket, "remote_address", None)
    logger.debug("asr.worker.connection_open peer=%s", peer)
    try:
        async for raw in websocket:
            if isinstance(raw, bytes):
                logger.warning("asr.worker.binary_message_ignored bytes=%d", len(raw))
                continue
            message: dict[str, Any] = {}
            try:
                message = json.loads(raw)
                if not isinstance(message, dict):
                    raise ValueError("消息必须是 JSON 对象")
                message_type = message.get("type")
                if isinstance(message_type, str) and message_type in STREAM_TYPES and continuous is not None:
                    try:
                        control = decode_stream_message(message)
                        continuous.handle(control, websocket, send)
                        if message_type in {"stream.prime", "stream.claim"}:
                            cancel_observation(streaming_only=True)
                    except ValueError as exc:
                        error = exc if isinstance(exc, StreamError) else StreamError("ASR_PROTOCOL_ERROR", str(exc))
                        if message_type in STREAM_SOURCE_TYPES and error.code != "ASR_STREAM_OWNER":
                            continuous.source_failed(message.get("stream_id"), message.get("token"), websocket, error)
                        await send({"type": "error", "code": error.code, "message": str(error),
                                    "stream_id": message.get("stream_id"), "turn_id": message.get("turn_id"),
                                    "generation": message.get("generation")})
                    continue
                if message_type == "text.punctuate":
                    text = message.get("text")
                    if not isinstance(text, str) or len(text) > 100000 or type(message.get("final")) is not bool:
                        raise ValueError("整段标点文本或结束标记无效")
                    async def punctuate(message=message):
                        return {"result": await engine.text_punctuation.process(message["text"], final=message["final"])}
                    background(respond(message, punctuate))
                    continue
                if message_type == "reference.transcribe":
                    chunk = decode_audio_chunk(message)
                    if not chunk.pcm or len(chunk.pcm) > 16000*2*62:
                        raise ValueError("参考音频必须为不超过 62 秒的有效音频")
                    async def transcribe(chunk=chunk):
                        async with asyncio.timeout(29):
                            return {"result": await engine.transcribe_reference(chunk.turn_id, chunk.pcm)}
                    background(respond(message, transcribe))
                    continue
                if message_type == "observation.transcribe":
                    request_id = message.get("request_id")
                    allowed = message.get("allow_streaming")
                    if (not isinstance(request_id, str) or len(request_id) != 32
                            or any(char not in "0123456789abcdef" for char in request_id)
                            or type(allowed) is not bool or message.get("turn_id") != f"observation/{request_id}"):
                        raise ValueError("程序音识别请求身份或空闲许可无效")
                    chunk = decode_audio_chunk(message)
                    if not 0 < len(chunk.pcm) <= OBSERVATION_SEGMENT_MAX_BYTES or len(chunk.pcm) % 2:
                        raise ValueError("程序音片段必须为不超过三秒的单声道采样")
                    route = engine.observation_route(allow_streaming=allowed)
                    if route is None:
                        await send({"type": "health", "request_id": request_id, "result": {"status": "deferred"}})
                    else:
                        task = asyncio.create_task(engine.transcribe_observation(chunk.turn_id, chunk.pcm, route))
                        job = ObservationInference(websocket, request_id, route, task)
                        engine.observation_inference = job
                        background(respond_observation(job))
                    continue
                if message_type == "observation.cancel":
                    request_id = message.get("request_id")
                    if isinstance(request_id, str):
                        cancel_observation(owned_request=request_id)
                    continue
                if message_type == "enhancements.configure":
                    background(respond(message, lambda message=message: configure_dual(message)))
                    continue
                if message_type == "compute.configure":
                    request_id = message.get("request_id")
                    try:
                        device = message.get("device")
                        allow_cuda_fallback = message.get("allow_cuda_fallback", False)  # allow_cuda_fallback（回滚 GPU 偏好标记）。
                        if device not in {"auto", "cpu", "cuda"} or type(allow_cuda_fallback) is not bool:
                            raise ValueError("device（目标设备模式）或 allow_cuda_fallback（GPU 回滚标记）无效")
                        cancel_observation()
                        status = await engine.configure_device(device, allow_cuda_fallback=allow_cuda_fallback)
                        await send({"type": "health", "request_id": request_id, "status": "READY",
                                    "model_loaded": engine.model_loaded,  # model_loaded（模型是否已加载）。
                                    "model_warmed": engine.model_warmed,  # model_warmed（是否通过真实推理预热）。
                                    "requested_device": engine.requested_device, "device": engine.device,
                                    "resource_status": status["resource_status"],
                                    "resource_footprint": status["resource_footprint"],
                                    "offline": status["offline"]})
                    except Exception as exc:
                        await send({"type": "error", "request_id": request_id, "message": str(exc)})
                    continue
                if message_type == "audio.segment":
                    chunk = decode_audio_chunk(message)
                    segment_id = message.get("segment_id")
                    start, end = message.get("start_sample"), message.get("end_sample")
                    revision = message.get("revision", 1)
                    if (not isinstance(segment_id, str) or type(start) is not int or type(end) is not int
                            or type(revision) is not int or revision < 1
                            or start < 0 or end <= start or len(chunk.pcm) != (end-start)*2
                            or len(chunk.pcm) > 16000*2*62):
                        raise ValueError("VAD（语音活动检测）句段范围无效")
                    key = (chunk.turn_id, segment_id, revision, getattr(engine.offline, "epoch", 0))
                    if key in completed_segments:
                        continue
                    completed_segments.add(key)
                    if engine.offline is not None and engine.offline.enabled:
                        engine.pending_user_refinements += 1
                        background(refine_segment(message, chunk.pcm)).add_done_callback(user_refinement_done)
                    continue
                if message_type == "health":
                    request_id = message.get("request_id")
                    if request_id is not None and not isinstance(request_id, str):
                        raise ValueError("health request_id 必须是字符串")
                    # health（健康检查）必须是只读且非阻塞的。prepare（启动预热）和
                    # compute.configure（设备切换）负责加载；这里若调用 engine.load()，
                    # 会在切换间隙启动第二个 GPU 子进程，并阻塞整个 WebSocket 事件循环。
                    switching_or_loading = engine.model_loading
                    model_loaded = engine.model_loaded and not switching_or_loading
                    status = "STARTING" if switching_or_loading else "READY" if model_loaded else "ERROR"
                    model = engine._model if status == "READY" else None
                    load_error = getattr(engine, "load_error", None)
                    if status == "ERROR" and not load_error:
                        load_error = getattr(engine._model, "error", None) or "Paraformer 模型当前未加载。"
                    resource_status = getattr(model, "resource_status", None)
                    response = {
                        "type": "health",
                        "status": status,
                        "model_loaded": model_loaded,
                        "tensor_cuda_build": getattr(model, "tensor_cuda_build", False),
                        "parent_tensor_cuda_build": cuda_tensor_loaded(),  # parent_tensor_cuda_build（父进程已加载显卡张量构建）。
                        "model_warmed": bool(getattr(engine, "model_warmed", False)) if model_loaded else False,
                        "resource_footprint": getattr(engine, "resource_footprint", None) if model_loaded else None,
                        "runtime": getattr(model, "runtime", None),  # runtime（实际加载引擎）。
                        "device": getattr(engine, "device", None),
                        "requested_device": getattr(engine, "requested_device", None),
                        "load_error": load_error if status == "ERROR" else getattr(engine, "load_error", None),
                        "offline": engine.offline.status() if getattr(engine, "offline", None) is not None else {"status": "DISABLED"},
                        "punctuation": engine.punctuation.status() if getattr(engine, "punctuation", None) is not None else {"status": "DISABLED"},  # punctuation（标点通道健康状态）。
                        "process_memory_rss_bytes": (resource_status or {}).get("rss_bytes"),
                        "resource_status": resource_status,  # resource_status（模型子进程资源状态）。
                    }
                    if status == "ERROR":
                        response["error"] = load_error
                        response["process_memory_rss_bytes"] = process_memory_bytes()
                    if status == "READY" and os.environ.get("VOICE_RESOURCE_ROLE") == "asr":
                        response["hardware_capabilities"] = hardware_status()  # hardware_capabilities（重型后端能力）。
                    if isinstance(request_id, str):
                        response["request_id"] = request_id
                    if continuous is not None:
                        response["continuous_stream"] = True
                    await send(response)
                    logger.info(
                        "asr.worker.health_reply request_id=%s status=%s model_loaded=%s",
                        request_id,
                        response["status"],
                        response["model_loaded"],
                    )
                    continue
                if message_type == "turn.finish":
                    turn_id = message.get("turn_id")
                    if isinstance(turn_id, str) and not turn_id.startswith(("observation/", "@stream/")):
                        await engine.clear_turn(turn_id)
                        completed_segments.difference_update(tuple(key for key in completed_segments if key[0] == turn_id))
                        owned_turns.discard(turn_id)
                        logger.info("asr.worker.turn_finish turn_id=%s", turn_id)
                    continue
                if message_type != "audio.chunk":
                    raise ValueError(f"不支持的 ASR 消息类型：{message_type}")
                chunk = decode_audio_chunk(message)
                if chunk.turn_id.startswith(("observation/", "@stream/")):
                    raise ValueError("用户语音不能复用程序音识别身份")
                cancel_observation(streaming_only=True)
                received_at = time.monotonic_ns()
                queue_wait_ms = None  # queue_wait_ms（本机传输及此前音频积压耗时，毫秒）。
                if chunk.sent_at_monotonic_ns is not None:
                    delta_ns = received_at - chunk.sent_at_monotonic_ns
                    # 仅本机工作进程共享单调时钟；跨主机或无效时间不参与统计。
                    if 0 <= delta_ns <= 600 * 1_000_000_000:
                        queue_wait_ms = delta_ns / 1_000_000
                owned_turns.add(chunk.turn_id)
                logger.debug(
                    "asr.worker.audio_chunk turn_id=%s bytes=%d final=%s",
                    chunk.turn_id,
                    len(chunk.pcm),
                    chunk.is_final,
                )
                inference = await engine.infer(chunk.turn_id, chunk.pcm, chunk.is_final)
                worker_service_ms = (time.monotonic_ns() - received_at) / 1_000_000
                latency = None
                if inference.latency is not None:
                    latency = {**inference.latency, "queue_wait_ms": queue_wait_ms,
                               "worker_service_ms": worker_service_ms}  # worker_service_ms（取包后的识别处理耗时）。
                    if chunk.is_final or inference.latency.get("model_calls", 0):
                        logger.info("asr.worker.latency turn_id=%s final=%s latency=%s",
                                    chunk.turn_id, chunk.is_final, json.dumps(latency, ensure_ascii=False))
                if chunk.is_final:
                    owned_turns.discard(chunk.turn_id)
                # A final message is a protocol acknowledgement even when the
                # recognizer has no text.  Otherwise the Voice Server waits
                # until its timeout and cannot decide whether to continue.
                if inference.emitted or chunk.is_final:
                    result_type = "asr.final" if chunk.is_final else "asr.partial"
                    response = asr_result(result_type, chunk.turn_id, inference.text)
                    if inference.segments:
                        response["segments"] = inference.segments
                    if latency is not None:
                        response["latency"] = latency  # latency（分段耗时）：旧接收端可以忽略。
                    await send(response)
                    logger.info(
                        "asr.worker.result turn_id=%s type=%s text_len=%d text=%r",
                        chunk.turn_id,
                        result_type,
                        len(inference.text),
                        inference.text[:120],
                    )
            except Exception as exc:
                message_type = message.get("type") if isinstance(message, dict) else None
                turn_id = message.get("turn_id") if isinstance(message, dict) else None
                logger.exception("asr.worker.message_failed turn_id=%s", turn_id)
                code = "ASR_PROTOCOL_ERROR" if not isinstance(message, dict) or message_type in {"health", "audio.chunk", "turn.finish"} else "ASR_INFERENCE_FAILED"
                error_payload = {
                    "type": "error",
                    "code": code,
                    "message": str(exc),
                    "turn_id": turn_id if isinstance(turn_id, str) else None,
                }
                if isinstance(message, dict) and isinstance(message.get("request_id"), str):
                    error_payload["request_id"] = message["request_id"]
                await send(error_payload)
    finally:
        job = getattr(engine, "observation_inference", None)
        if job is not None and job.connection is websocket:
            cancel_observation(owned_request=job.request_id)
        if continuous is not None:
            await continuous.disconnect(websocket)
        remaining = tuple(refinements)
        for task in remaining:
            task.cancel()
        await asyncio.gather(*remaining, return_exceptions=True)
        if job is not None and job.connection is websocket:
            await asyncio.gather(job.task, return_exceptions=True)
            if engine.observation_inference is job:
                engine.observation_inference = None
        for turn_id in owned_turns:
            await engine.clear_turn(turn_id)
        logger.debug("asr.worker.connection_closed peer=%s", peer)
