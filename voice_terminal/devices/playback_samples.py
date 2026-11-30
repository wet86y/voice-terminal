"""Native device output facts, decoded once at each external receipt boundary."""
from __future__ import annotations

from dataclasses import asdict, dataclass

from .media_protocol import MediaProtocolError


@dataclass(frozen=True)
class PlaybackSampleFact:
    playback_key: str
    source_sample_rate: int
    accepted_samples: int
    played_samples: int
    rendered_frames: int
    output_frames: int
    output_sample_rate: int
    output_generation: int
    input_finished: bool
    output_complete: bool
    device_time_us: int
    terminal_reason: str | None

    @property
    def buffered_samples(self):
        return 0 if self.terminal_reason is not None else self.accepted_samples - self.played_samples

    def progress(self) -> dict:
        rate = self.source_sample_rate
        played = self.played_samples * 1000 // rate
        return {
            "playback_key": self.playback_key, "source_sample_rate": rate,
            "accepted_samples": self.accepted_samples, "played_samples": self.played_samples,
            "enqueued_ms": self.accepted_samples * 1000 // rate, "played_ms": played,
            "output_estimated_ms": played, "buffered_ms": self.buffered_samples * 1000 // rate,
            "started": self.played_samples > 0, "precision": "device_time", "device_time_us": self.device_time_us,
            "input_finished": self.input_finished, "output_complete": self.output_complete,
            "samples": asdict(self),
        }

    def snapshot(self):
        from ..audio.player import PlaybackSnapshot
        value = self.progress()
        return PlaybackSnapshot(key=self.playback_key, enqueued_ms=value["enqueued_ms"],
            played_ms=value["played_ms"], buffered_ms=value["buffered_ms"], output_estimated_ms=value["output_estimated_ms"],
            started=value["started"], captured_at=self.device_time_us / 1_000_000,
            precision="device_time", device_output_time=None, device_time_us=self.device_time_us)


_NUMBERS = ("source_sample_rate", "accepted_samples", "played_samples", "rendered_frames",
            "output_frames", "output_sample_rate", "output_generation", "device_time_us")
_FIELDS = frozenset({"playback_key", "input_finished", "output_complete", "terminal_reason", *_NUMBERS})


def decode_playback_samples(value: dict, playback_key: str) -> PlaybackSampleFact:
    """Validate native scalar bounds and the actual output-complete proof once."""
    if not isinstance(value, dict) or set(value) != _FIELDS or value["playback_key"] != playback_key:
        raise MediaProtocolError("设备采样终态字段或原播放键无效。")
    if any(type(value[name]) is not int or not 0 <= value[name] <= (1 << 53) - 1 for name in _NUMBERS):
        raise MediaProtocolError("设备采样进度不是有效安全整数。")
    if (not value["source_sample_rate"] or not value["output_sample_rate"]
            or value["played_samples"] > value["accepted_samples"]
            or value["output_frames"] > value["rendered_frames"]
            or type(value["input_finished"]) is not bool or type(value["output_complete"]) is not bool
            or value["terminal_reason"] is not None and (not isinstance(value["terminal_reason"], str)
                or not value["terminal_reason"] or len(value["terminal_reason"]) > 128 or "\0" in value["terminal_reason"])):
        raise MediaProtocolError("设备采样输出关系无效。")
    if value["output_complete"] and (not value["input_finished"]
            or value["played_samples"] != value["accepted_samples"]
            or value["output_frames"] != value["rendered_frames"]):
        raise MediaProtocolError("设备输出完成缺少实际采样终界。")
    return PlaybackSampleFact(**value)
