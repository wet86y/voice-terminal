from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any


OBSERVATION_SEGMENT_MAX_BYTES = 16_000 * 2 * 3  # OBSERVATION_SEGMENT_MAX_BYTES（观察语音每段最多三秒）。
STREAM_AUDIO_MAX_BYTES = 16_000 * 2
STREAM_CHECKPOINT_WINDOWS = 8
STREAM_SOURCE_TYPES = frozenset({"stream.start", "stream.audio"})
STREAM_CONTROL_TYPES = frozenset({"stream.prime", "stream.claim", "stream.finalize", "stream.release"})
STREAM_TYPES = STREAM_SOURCE_TYPES | STREAM_CONTROL_TYPES | {"stream.stop"}


@dataclass(frozen=True)
class AudioChunk:
    turn_id: str
    pcm: bytes
    is_final: bool = False

    sent_at_monotonic_ns: int | None = None  # sent_at_monotonic_ns（本机单调时钟发送时间，纳秒）。

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "type": "audio.chunk",
            "turn_id": self.turn_id,
            "pcm_base64": base64.b64encode(self.pcm).decode("ascii"),
            "is_final": self.is_final,
        }
        if self.sent_at_monotonic_ns is not None:
            payload["sent_at_monotonic_ns"] = self.sent_at_monotonic_ns
        return payload


@dataclass(frozen=True)
class AudioSegment:
    """AudioSegment（VAD 闭合句段），不是业务轮次最终确认。"""
    turn_id: str
    pcm: bytes
    segment_id: str
    start_sample: int
    end_sample: int
    is_final: bool = False
    revision: int = 1  # revision（声学段精修修订号）。
    hotwords: tuple[str, ...] = ()  # hotwords（原输入轮次冻结的原生目标词）。

    def to_dict(self):
        return {**AudioChunk(self.turn_id, self.pcm).to_dict(), "type": "audio.segment",
                "segment_id": self.segment_id, "start_sample": self.start_sample,
                "end_sample": self.end_sample, "revision": self.revision,
                "hotwords": list(self.hotwords),
                "parent_turn_id": self.turn_id.split("/asr/", 1)[0]}  # parent_turn_id（原业务轮次）。


def decode_audio_chunk(payload: dict[str, Any]) -> AudioChunk:
    turn_id = payload.get("turn_id")
    encoded = payload.get("pcm_base64")
    if not isinstance(turn_id, str) or not turn_id:
        raise ValueError("ASR audio.chunk 缺少 turn_id")
    if not isinstance(encoded, str):
        raise ValueError("ASR audio.chunk 缺少 pcm_base64")
    try:
        pcm = base64.b64decode(encoded, validate=True)
    except Exception as exc:
        raise ValueError("ASR audio.chunk 的 pcm_base64 无效") from exc
    sent_at = payload.get("sent_at_monotonic_ns")
    if sent_at is not None and (type(sent_at) is not int or sent_at <= 0):
        raise ValueError("ASR（语音识别）sent_at_monotonic_ns（本机发送时间）必须是正整数")
    return AudioChunk(turn_id=turn_id, pcm=pcm, is_final=payload.get("is_final") is True,
                      sent_at_monotonic_ns=sent_at)


@dataclass(frozen=True)
class StreamMessage:
    kind: str
    stream_id: str
    token: str
    turn_id: str | None = None
    generation: int | None = None
    sample: int | None = None
    pcm: bytes = b""
    padding_samples: int = 0
    sent_at_monotonic_ns: int | None = None


def decode_stream_message(payload: dict[str, Any]) -> StreamMessage:
    kind, stream_id, token = (payload.get(key) for key in ("type", "stream_id", "token"))
    if kind not in STREAM_TYPES:
        raise ValueError("未知连续 ASR 消息")
    if any(not isinstance(value, str) or len(value) != 32
           or any(char not in "0123456789abcdef" for char in value) for value in (stream_id, token)):
        raise ValueError("连续 ASR 来源身份无效")
    turn_id = payload.get("turn_id") if kind in {"stream.claim", "stream.finalize", "stream.release"} else None
    if kind in {"stream.claim", "stream.finalize", "stream.release"} and (
            not isinstance(turn_id, str) or not 0 < len(turn_id) <= 256 or turn_id.startswith("observation/")):
        raise ValueError("连续 ASR 轮次编号无效")
    generation = payload.get("generation") if kind in {"stream.claim", "stream.finalize"} else None
    if kind in {"stream.claim", "stream.finalize"} and (type(generation) is not int or generation < 0):
        raise ValueError("连续 ASR 轮次代次无效")
    field = {"stream.start": "origin_sample", "stream.audio": "start_sample", "stream.prime": "start_sample",
             "stream.claim": "start_sample", "stream.finalize": "end_sample"}.get(kind)
    sample = payload.get(field) if field else None
    if field and (type(sample) is not int or sample < 0):
        raise ValueError(f"连续 ASR {field} 必须是非负采样位置")
    padding = payload.get("padding_samples", 0) if kind == "stream.finalize" else 0
    if type(padding) is not int or not 0 <= padding <= 3200:
        raise ValueError("连续 ASR 解码补零长度无效")
    pcm = b""
    sent_at = payload.get("sent_at_monotonic_ns") if kind == "stream.audio" else None
    if sent_at is not None and (type(sent_at) is not int or sent_at <= 0):
        raise ValueError("连续 ASR 发送时间必须是正整数")
    if kind == "stream.audio":
        encoded = payload.get("pcm_base64")
        if not isinstance(encoded, str) or len(encoded) > (STREAM_AUDIO_MAX_BYTES + 2) // 3 * 4:
            raise ValueError("连续 ASR 的 PCM 数据无效")
        pcm = base64.b64decode(encoded, validate=True)
        if not 0 < len(pcm) <= STREAM_AUDIO_MAX_BYTES or len(pcm) % 2:
            raise ValueError("连续 ASR 每包必须含不超过一秒的完整单声道采样")
    return StreamMessage(kind, stream_id, token, turn_id, generation, sample, pcm, padding, sent_at)


def asr_result(result_type: str, turn_id: str, text: str) -> dict[str, Any]:
    if result_type not in {"asr.partial", "asr.final"}:
        raise ValueError(f"未知 ASR 结果类型：{result_type}")
    return {"type": result_type, "turn_id": turn_id, "text": text}
