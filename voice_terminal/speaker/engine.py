"""Shared speaker errors and cosine scoring; no retired model backend."""
from __future__ import annotations

try:
    import numpy as np
except ImportError:  # pragma: no cover - optional speaker support is unavailable
    np = None


class SpeakerModelError(RuntimeError):
    pass


def cosine_similarity(first: tuple[float, ...], second: tuple[float, ...]) -> float:
    if np is None or not first or not second or len(first) != len(second):
        return -1.0
    a = np.asarray(first, dtype=np.float32)
    b = np.asarray(second, dtype=np.float32)
    if not np.isfinite(a).all() or not np.isfinite(b).all():
        return -1.0
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denom <= 1e-8:
        return -1.0
    cosine = float(np.dot(a, b) / denom)
    # Verification thresholds are calibrated against raw cosine
    # similarity itself (identical vectors=1, orthogonal=0, opposite=-1).
    # Do not shift this raw score into [0, 1], which would make the 0.50
    # product baseline equivalent to accepting every non-negative pair.
    return max(-1.0, min(1.0, cosine))
