from __future__ import annotations

from dataclasses import replace
import logging
from typing import Any

from .contracts import SpeakerDecision, SpeakerObservation
from .engine import ReferenceFailure, cosine_score
from .registry import SpeakerProfileStore
from .state import SpeakerStateConfig, SpeakerStateMachine, TurnAggregate


class SpeakerRouter:
    """Turn-aware matcher that translates embeddings into stable decisions.

    The enrolled centroid is the primary reference. Only a scoring error
    selects the next enrolled reference included in that centroid.
    """

    def __init__(self, profile: SpeakerProfileStore, *, confirm_threshold: float = 0.60,
                 continuity_threshold: float = 0.50, min_speech_ms: int = 45,
                 min_turn_speech_ms: int = 45) -> None:
        self.profile = profile
        self.state_config = SpeakerStateConfig(
            confirm_threshold=confirm_threshold,
            continuity_threshold=continuity_threshold,
            min_speech_ms=min_speech_ms,
            min_turn_speech_ms=min_turn_speech_ms,
        )
        self.machine = SpeakerStateMachine(
            config=self.state_config, user_id="owner", scorer=self.score_aggregate,
        )
        self.last_decision: SpeakerDecision | None = None
        self._score_failed = False

    def configure(self, *, confirm_threshold: float, continuity_threshold: float) -> None:
        self.state_config = SpeakerStateConfig(
            confirm_threshold=confirm_threshold,
            continuity_threshold=continuity_threshold,
            min_speech_ms=self.state_config.min_speech_ms,
            min_turn_speech_ms=self.state_config.min_turn_speech_ms,
        )
        # Threshold edits apply to subsequent windows immediately, but must
        # not erase evidence already collected for the active turn.  Keep the
        # same state machine (turn/generation, observations and the continuity
        # record) and only swap its immutable configuration object.
        self.machine.config = self.state_config

    def reset(self, *, turn_id: str, generation: int) -> None:
        self.machine.reset(turn_id=turn_id, generation=generation)
        self.last_decision = None

    def mark_unavailable(self, reason: str) -> None:
        self.machine.mark_unavailable(reason)

    def centroid(self) -> tuple[float, ...] | None:
        if not self.profile.available:
            return None
        return next((vector for key, vector in self.profile.vectors(scoring=True) if key == "centroid"), None)

    def _match(self, embedding: tuple[float, ...]) -> tuple[str | None, float | None]:
        if not embedding or not self.profile.available:
            return None, None
        references = self.profile.vectors(include_centroid=True, scoring=True)
        for template_id, vector in references:
            try:
                score = cosine_score(embedding, vector)
            except Exception:
                score = None
            if score is not None:
                if template_id == "centroid":
                    self._score_failed = False
                return template_id, score
            if not self._score_failed:
                logging.getLogger(__name__).warning("speaker.scoring_failed 评分失败 template=%s", template_id)
                self._score_failed = True
        return None, ReferenceFailure.NO_MATCH if references else None

    def score_aggregate(self, aggregate: TurnAggregate) -> float | None:
        """Cosine between the turn's aggregated embedding and the centroid."""
        return self.score_embedding(aggregate.embedding)

    def score_embedding(self, embedding: tuple[float, ...]) -> float | None:
        return self._match(embedding)[1]

    def observe(self, observation: SpeakerObservation) -> SpeakerObservation:
        if not self.profile.available:
            self.machine.mark_unavailable("profile_unregistered")
            return observation
        if observation.embedding:
            template_id, score = self._match(observation.embedding)
            observation = replace(observation, similarity=score,
                                  matched_template_id=template_id)
        self.machine.observe(observation)
        return observation

    def decision(self, *, route: str | None = None, degraded: bool = False,
                 reason: str | None = None) -> SpeakerDecision:
        self.last_decision = self.machine.decision(route=route, degraded=degraded, reason=reason)
        return self.last_decision

    def snapshot(self) -> dict[str, Any]:
        decision = self.last_decision or self.machine.decision()
        return {
            "decision": decision.to_payload(),
            "observations": [item.to_payload() for item in self.machine.observations[-8:]],
            "profile_available": self.profile.available,
        }
