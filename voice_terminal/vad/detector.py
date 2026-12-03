from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)


class VadError(RuntimeError):
    pass


@dataclass(frozen=True)
class VadBoundary:
    kind: Literal["start", "end"]
    sample: int


@dataclass(frozen=True)
class VadActivity:
    is_speech: bool
    speech_started: bool
    speech_ended: bool
    speech_end_sample: int | None = None
    speech_start_sample: int | None = None
    boundaries: tuple[VadBoundary, ...] = ()


class FsmnVadDetector:
    """Thin adapter around FunASR's streaming FSMN-VAD model."""

    def __init__(self, *, model_dir: Path, device: str = "cpu", fallback_device: str = "cpu",
                 sample_rate: int = 16000, end_silence_ms: int | None = None) -> None:
        self.model_dir = model_dir
        self.requested_device = device
        self.fallback_device = fallback_device
        self.device = "cpu"
        self.load_error: str | None = None
        self.sample_rate = sample_rate
        self.end_silence_ms = end_silence_ms
        self._cache: dict[str, Any] = {}
        self._active = False
        # AudioCapture emits 20 ms blocks, while the FSMN-VAD frontend needs
        # a larger streaming window to produce aligned feature frames.  Keep
        # the model window independent from the capture block size and let the
        # FunASR cache carry the remainder between calls.
        self._model_chunk_ms = 200
        self._feed_count = 0
        self._samples = 0
        self._last_final_sample = 0
        from ..resources import ResourcePolicy, registry
        policy = ResourcePolicy.load()
        registry.observe(self, "vad_pending_audio", lambda value: int(
            getattr(value._cache.get("onnx_state", {}).get("pending"), "nbytes", 0)))
        from ..compute import device_candidates
        candidates = device_candidates(device, "voice_vad", fallback_device)
        from ..tensor_runtime import activate_tensor_runtime
        activate_tensor_runtime(candidates[0])
        if candidates[0] == "cpu" and policy.vad_backend in {"auto", "onnx"}:
            try:
                import numpy as np
                from .onnx_backend import OnnxStreamingModel
                self._np = np
                self._model = OnnxStreamingModel(model_dir, threads=policy.native_threads.get("voice", 4))
                self.backend = "onnx"
                return
            except Exception as exc:
                logger.warning("轻量语音检测加载失败，保留原后端：%s", exc)
                self.load_error = f"轻量语音检测加载失败：{type(exc).__name__}: {exc}"
        self.backend = "funasr"
        try:
            import numpy as np  # type: ignore
            from ..asr.model_loader import auto_model_class
            AutoModel = auto_model_class(model_dir)
        except ImportError as exc:
            raise VadError("缺少 numpy/funasr，请先运行 scripts\\setup.ps1。") from exc

        self._np = np
        last_error: Exception | None = None
        for candidate in candidates:
            try:
                self._model = AutoModel(
                    model=str(model_dir),
                    device=candidate,
                    disable_update=True,
                    disable_pbar=True,
                )
                self.device = candidate
                self.load_error = self.load_error or (
                    f"CUDA（图形处理器）加载失败，已回退到 {candidate}：{type(last_error).__name__}: {last_error}"
                    if last_error is not None else None
                )
                return
            except Exception as exc:
                last_error = exc
                if candidate == "cuda":
                    try:
                        import torch  # type: ignore
                        torch.cuda.empty_cache()
                    except Exception:
                        pass
        raise VadError(f"FSMN-VAD 模型初始化失败：{last_error}") from last_error

    def reset(self) -> None:
        self._cache = {}
        self._active = False
        self._feed_count = 0
        self._samples = 0
        self._last_final_sample = 0

    @staticmethod
    def _segments(result: Any) -> list[Any]:
        if not isinstance(result, list):
            return []
        segments: list[Any] = []
        for item in result:
            if isinstance(item, dict):
                value = item.get("value")
                if isinstance(value, list):
                    segments.extend(value)
        return segments

    def feed(self, pcm: bytes, *, is_final: bool = False) -> VadActivity:
        if len(pcm) % 2:
            pcm = pcm[:-1]
        audio = self._np.frombuffer(pcm, dtype=self._np.int16).astype(self._np.float32) / 32768.0
        self._feed_count += 1
        self._samples = getattr(self, "_samples", 0) + len(pcm) // 2
        input_rms = float(self._np.sqrt(self._np.mean(audio * audio))) if audio.size else 0.0
        input_peak = float(self._np.max(self._np.abs(audio))) if audio.size else 0.0
        try:
            if (is_final and self.backend == "funasr"
                    and self._samples - self._last_final_sample < self._model.kwargs["frontend"].frame_sample_length):
                # A complete recording shorter than one feature frame has no endpoint evidence.
                # Discard any short non-final prefix too, so it cannot enter the next recording.
                self._cache.clear()
                result = []
            else:
                result = self._model.generate(
                    input=audio,
                    cache=self._cache,
                    is_final=is_final,
                    chunk_size=self._model_chunk_ms,
                    is_streaming_input=True,
                    **({"max_end_silence_time": self.end_silence_ms}
                       if getattr(self, "end_silence_ms", None) is not None else {}),
                )
        except Exception as exc:
            raise VadError(f"FSMN-VAD 推理失败：{exc}") from exc
        if is_final:
            self._last_final_sample = self._samples

        segments = self._segments(result)
        # In FunASR streaming mode an empty ``value`` means "no new VAD
        # event".  A single result can close one segment and open another;
        # preserve that order instead of letting any close clear the final
        # active state.  A close-only event never invents a speech onset.
        boundaries: list[VadBoundary] = []
        sample_rate = getattr(self, "sample_rate", 16000)
        for segment in segments:
            if not isinstance(segment, (list, tuple)) or len(segment) < 2:
                continue
            start, end = segment[:2]
            if isinstance(start, (int, float)) and start >= 0 and not self._active:
                boundaries.append(VadBoundary("start", int(start * sample_rate / 1000)))
                self._active = True
            if isinstance(end, (int, float)) and end >= 0:
                boundaries.append(VadBoundary("end", int(end * sample_rate / 1000)))
                self._active = False
        if is_final and self._active:
            boundaries.append(VadBoundary("end", self._samples))
            self._active = False
        speech_started = any(boundary.kind == "start" for boundary in boundaries)
        speech_ended = any(boundary.kind == "end" for boundary in boundaries)
        open_segment = self._active
        if self._feed_count == 1 or self._feed_count % 50 == 0 or segments or speech_started or speech_ended or is_final:
            logger.info(
                "vad.progress feed=%d pcm_bytes=%d rms=%.5f peak=%.5f final=%s segments=%s open=%s closed=%s started=%s ended=%s cache_keys=%s",
                self._feed_count,
                len(pcm),
                input_rms,
                input_peak,
                is_final,
                segments,
                open_segment,
                speech_ended,
                speech_started,
                speech_ended,
                sorted(self._cache.keys()),
            )
        return VadActivity(
            is_speech=open_segment,
            speech_started=speech_started,
            speech_ended=speech_ended,
            speech_end_sample=max((boundary.sample for boundary in boundaries if boundary.kind == "end"), default=None),
            speech_start_sample=min((boundary.sample for boundary in boundaries if boundary.kind == "start"), default=None),
            boundaries=tuple(boundaries),
        )
