from __future__ import annotations

from dataclasses import dataclass
from collections import deque
import time
from typing import Any


@dataclass(frozen=True)
class BargeInDecision:
    candidate: bool
    confirmed: bool
    duration_ms: int
    reason: str
    speech_started_at: float | None = None
    speech_ended_at: float | None = None
    discarded_duration_ms: int = 0
    evidence_runs_ms: tuple[tuple[int, int, bool], ...] = ()


class BargeInGate:
    """Confirm sustained near-end speech before interrupting playback."""

    def __init__(self, *, min_speech_ms: int = 500, enabled: bool = True) -> None:
        if min_speech_ms <= 0:
            raise ValueError("min_speech_ms must be positive")
        self.min_speech_ms = min_speech_ms  # min_speech_ms（播放打断最短有效人声毫秒数）：独立于普通输入门槛。
        self.enabled = enabled
        self._started_at: float | None = None
        self._last_at: float | None = None
        self._last_was_speech = False
        self._valid_speech_us = 0
        self._confirmed = False
        # FSMN onset events arrive after the corresponding capture samples.
        # Retain only processed per-frame evidence, never infer voice from
        # elapsed notification time or credit an unprotected interval.
        self._voice_history: deque[tuple[float, bool]] = deque(maxlen=128)
        self._evidence_identity: Any = None

    @property
    def confirmed(self) -> bool:
        return self._confirmed

    @property
    def candidate_started_at(self) -> float | None:
        return self._started_at

    def reset(self) -> None:
        self._reset_candidate()
        self._voice_history.clear()
        self._evidence_identity = None

    def _reset_candidate(self) -> None:
        # A speech boundary retires only its candidate. Delayed events for a
        # following segment can still refer to protected frames already seen.
        # Identity/protection loss must use reset(), which also retires evidence.
        self._started_at = None
        self._last_at = None
        self._last_was_speech = False
        self._valid_speech_us = 0
        self._confirmed = False

    def prime(self, started_at: float) -> None:
        """Seed a candidate from a sample-indexed VAD onset."""

        self._started_at = started_at
        self._last_at = started_at
        self._last_was_speech = True
        self._valid_speech_us = 0
        self._confirmed = False

    def _ended_decision(self, current: float, ended_at: float | None) -> BargeInDecision:
        started_at = self._started_at
        end = min(current, ended_at) if ended_at is not None else current
        runs: list[tuple[int, int, bool]] = []
        if started_at is not None:
            for (previous_at, previous_voice), (at, voice) in zip(self._voice_history, list(self._voice_history)[1:]):
                lower, upper = max(previous_at, started_at), min(at, end)
                if upper <= lower:
                    continue
                begin_ms = round((lower - started_at) * 1000)
                end_ms = round((upper - started_at) * 1000)
                valid = previous_voice and voice
                if runs and runs[-1][1] == begin_ms and runs[-1][2] == valid:
                    runs[-1] = (runs[-1][0], end_ms, valid)
                else:
                    runs.append((begin_ms, end_ms, valid))
        duration = round(self._valid_speech_us / 1000)
        self._reset_candidate()
        return BargeInDecision(False, False, 0, "speech_ended", started_at, end,
                               duration, tuple(runs))

    def feed(
        self,
        activity: Any,
        *,
        now: float | None = None,
        near_voice: bool | None = None,
        protected_available: bool = True,
        speech_started_at: float | None = None,
        speech_ended_at: float | None = None,
        evidence_identity: Any = None,
        speech_boundaries: tuple[tuple[str, float], ...] = (),
    ) -> BargeInDecision:
        current = time.monotonic() if now is None else now
        is_speech = bool(getattr(activity, "is_speech", False))
        started = bool(getattr(activity, "speech_started", False))
        ended = bool(getattr(activity, "speech_ended", False))
        if not self.enabled:
            return BargeInDecision(False, False, 0, "disabled")
        if evidence_identity != self._evidence_identity:
            self.reset()
            self._evidence_identity = evidence_identity
        if not protected_available:
            self.reset()
            return BargeInDecision(False, False, 0, "protected_audio_unavailable")
        if near_voice is None:
            # Missing processed evidence cannot fall back to raw microphone
            # VAD, or retain credit across an unavailable protection path.
            self.reset()
            return BargeInDecision(False, False, 0, "near_voice_unknown")
        self._voice_history.append((current, near_voice is True))
        while self._voice_history and self._voice_history[0][0] < current - 2.0:
            self._voice_history.popleft()
        if speech_boundaries:
            confirmed = None
            decision = BargeInDecision(False, False, 0, "silence")
            index = 0
            while index < len(speech_boundaries):
                kind, at = speech_boundaries[index]
                index += 1
                if kind == "end":
                    decision = self._ended_decision(current, at)
                    continue
                self._reset_candidate()
                end = None
                if index < len(speech_boundaries) and speech_boundaries[index][0] == "end":
                    end = speech_boundaries[index][1]
                    index += 1
                decision = self._feed_window(
                    is_speech=end is None, started=True, ended=end is not None,
                    current=current, near_voice=near_voice,
                    speech_started_at=at, speech_ended_at=end,
                )
                if decision.confirmed:
                    confirmed = decision
                if end is not None:
                    self._reset_candidate()
            return confirmed or decision
        return self._feed_window(
            is_speech=is_speech, started=started, ended=ended,
            current=current, near_voice=near_voice,
            speech_started_at=speech_started_at, speech_ended_at=speech_ended_at,
        )

    def _feed_window(self, *, is_speech, started, ended, current, near_voice,
                     speech_started_at, speech_ended_at) -> BargeInDecision:
        if started and speech_started_at is not None and self._started_at is None:
            lower = min(current, speech_started_at)
            upper = min(current, speech_ended_at) if speech_ended_at is not None else current
            observations = list(self._voice_history)
            credit = sum(
                max(0.0, min(at, upper) - max(previous_at, lower))
                for (previous_at, previous_voice), (at, voice) in zip(observations, observations[1:])
                if previous_voice and voice
            )
            self._started_at = max(lower, observations[0][0])
            self._last_at = current
            self._last_was_speech = is_speech and near_voice is True
            self._valid_speech_us = round(credit * 1_000_000)
            if self._valid_speech_us >= self.min_speech_ms * 1000:
                self._confirmed = True
                return BargeInDecision(True, True, round(self._valid_speech_us / 1000), "confirmed",
                                       self._started_at, speech_ended_at)
        if ended and not is_speech:
            return self._ended_decision(current, speech_ended_at)
        if near_voice is not True:
            # Healthy near-end VAD also reports the unvoiced gaps between
            # words.  Pause credit until voice returns; only the utterance's
            # end (or loss of protection above) discards the candidate.
            # Neither this interval nor the next transition earns voice time.
            self._last_at = current
            self._last_was_speech = False
            return BargeInDecision(self._started_at is not None, False,
                                   round(self._valid_speech_us / 1000),
                                   "candidate" if self._started_at is not None else "not_near_voice",
                                   self._started_at)
        if started and self._started_at is None:
            self._started_at = current
            self._last_at = current
            self._last_was_speech = False
        if not is_speech and self._started_at is None:
            return BargeInDecision(False, False, 0, "silence")
        if self._started_at is None and is_speech:
            self._started_at = current
            self._last_at = current
            self._last_was_speech = False
        # ``now`` is supplied by the capture loop, so elapsed wall time can
        # include a short VAD gap.  Count only intervals for which both the
        # current sample and the preceding observation were still speech;
        # otherwise a noise pulse plus silence could satisfy the wall-clock
        # threshold without enough valid near-end voice.
        if self._last_at is None:
            self._last_at = current
        elif is_speech and self._last_was_speech:
            self._valid_speech_us += max(0, round((current - self._last_at) * 1_000_000))
        self._last_at = current
        self._last_was_speech = is_speech
        duration = round(self._valid_speech_us / 1000)
        if not is_speech:
            return BargeInDecision(self._started_at is not None, False, duration, "candidate", self._started_at)
        if not self._confirmed and self._valid_speech_us >= self.min_speech_ms * 1000:
            self._confirmed = True
            return BargeInDecision(True, True, duration, "confirmed", self._started_at)
        return BargeInDecision(True, self._confirmed, duration,
                               "confirmed" if self._confirmed else "candidate", self._started_at)
