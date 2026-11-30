"""Immutable device processing evidence shared by capture and voice decisions."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AudioProcessingStatus:
    """Same-frame AEC/near-end evidence; wire validation belongs to the adapter."""

    state: str
    near_end_voice: bool | None
    protected_interruption_available: bool
    reverse_generation: int
    error: str | None = None

    @classmethod
    def unavailable(cls) -> "AudioProcessingStatus":
        return cls("unavailable", None, False, 0, "设备未提供前处理状态")

    def to_wire(self) -> dict:
        return {
            "state": self.state,
            "near_end_voice": self.near_end_voice,
            "protected_interruption_available": self.protected_interruption_available,
            "reverse_generation": self.reverse_generation,
            "error": self.error,
        }
