"""Volatile first-response measurements for one continuous listening session."""
from __future__ import annotations

from dataclasses import dataclass, field
from weakref import WeakValueDictionary

from ..request_audit import interval


MIN_SAMPLES = 5
INPUT_EVENTS = frozenset({"USER_SEGMENT_UPDATED", "USER_INPUT_FINALIZED", "USER_INPUT_REFINED"})
STAGES = ("recognition", "inference", "synthesis", "playback")


@dataclass
class _Stage:
    count: int = 0
    total: float = 0
    maximum: float = 0
    latest: float | None = None

    def sample(self, value: float, latest: bool) -> None:
        self.count += 1
        self.total += value
        self.maximum = max(self.maximum, value)
        if latest:
            self.latest = value

    def snapshot(self) -> dict:
        return {"count": self.count, "latest_ms": self.latest,
                "average_ms": round(self.total / self.count, 1) if self.count >= MIN_SAMPLES else None,
                "max_ms": self.maximum if self.count >= MIN_SAMPLES else None}


@dataclass
class ResponseTurn:
    turn_id: str
    ready: dict[str, float] = field(default_factory=dict)
    measured: set[str] = field(default_factory=set)
    speech_id: str | None = None


@dataclass(frozen=True)
class ResponseTrigger:
    """Keep the input association alive while its request or output is in flight."""
    turn: ResponseTurn
    ready_at: float | None


class ResponseLatency:
    def __init__(self):
        self.clear()

    def clear(self) -> None:
        self._turns: WeakValueDictionary[str, ResponseTurn] = WeakValueDictionary()
        self._latest = None
        self._number = 0
        self._hold_ms = None
        self._stages = {name: _Stage() for name in STAGES}
        self.snapshot: dict | None = None
        self._unpublished = False

    def _refresh(self) -> None:
        # Replace the entire small projection. Queued events retain their original values.
        self.snapshot = {"turn": self._number, "hold_ms": self._hold_ms,
                         "stages": {name: stage.snapshot() for name, stage in self._stages.items()}}
        self._unpublished = True

    def take_update(self) -> dict:
        if not self._unpublished:
            return {}
        self._unpublished = False
        return {"response_latency": self.snapshot}

    def begin(self, turn_id: str) -> ResponseTurn:
        turn = ResponseTurn(turn_id)
        self._turns[turn_id] = turn
        self._latest = turn_id
        self._number += 1
        self._hold_ms = None
        for stage in self._stages.values():
            stage.latest = None
        self._refresh()
        return turn

    def input_ready(self, turn_id: str, kind: str, at: float) -> None:
        turn = self._turns.get(turn_id)
        if turn is not None:
            turn.ready[kind] = max(at, turn.ready.get(kind, at))

    def trigger(self, turn_id: str, events) -> ResponseTrigger | None:
        turn = self._turns.get(turn_id)
        if turn is None:
            return None
        # A coalesced request depends on the latest of its admitted input revisions.
        at = max((at for kind, at in turn.ready.items() if kind in events), default=None)
        return ResponseTrigger(turn, at)

    def _sample(self, turn_id: str, turn: ResponseTurn, name: str, value: float | None) -> bool:
        if value is None or name in turn.measured:
            return False
        turn.measured.add(name)
        self._stages[name].sample(value, turn_id == self._latest)
        return True

    def recognized(self, turn_id: str, timings: dict) -> bool:
        turn = self._turns.get(turn_id)
        if turn is None or "recognition" in turn.measured:
            return False
        value = interval(timings.get("turn_started"), timings.get("asr_first_text"))
        if not self._sample(turn_id, turn, "recognition", value):
            return False
        self._refresh()
        return True

    def played(self, speech_id: str, trigger: ResponseTrigger | None, timings: dict,
               *, speech_text: float | None = None, first_audio: float | None = None, settled: bool = False) -> bool:
        if trigger is None:
            return False
        turn = trigger.turn
        turn_id = turn.turn_id
        playback = timings.get("playback")
        if self._turns.get(turn_id) is not turn:
            return False
        if playback is None or turn.speech_id not in (None, speech_id):
            return False
        turn.speech_id = speech_id
        text = speech_text if speech_text is not None else timings.get("first_speech_text", timings.get("first_llm_text"))
        audio = timings.get("first_audio", first_audio)
        # A later device completion cannot stand in for an unknown first-audio receipt.
        wait = interval(audio, playback)
        if interval(text, playback) is None:
            text = None
        samples = {"inference": interval(trigger.ready_at, text),
                   "synthesis": interval(text, audio) if wait is not None else None, "playback": wait}
        changed = False
        for name, value in samples.items():
            if self._sample(turn_id, turn, name, value):
                changed = True
                if name == "playback" and turn_id == self._latest:
                    start, end = timings.get("playback_hold_started"), timings.get("playback_hold_released")
                    if start is not None and end is not None:
                        self._hold_ms = interval(max(audio, start), min(playback, end))
        if len(turn.measured) == len(STAGES) or (settled and "recognition" in turn.measured):
            self._turns.pop(turn_id)
        if changed:
            self._refresh()
        return changed
