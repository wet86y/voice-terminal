"""Shared speaker errors and cosine scoring; no retired model backend."""
from __future__ import annotations

from enum import Enum

try:
    import numpy as np
except ImportError:  # pragma: no cover - optional speaker support is unavailable
    np = None


class SpeakerModelError(RuntimeError):
    pass


class ReferenceFailure(float, Enum):
    """数值消费者按不匹配处理；全部参考评分失败时不可借助会话质心放行。"""
    NO_MATCH = -1.0


def cosine_similarity(first: tuple[float, ...], second: tuple[float, ...]) -> float:
    score = cosine_score(first, second)
    return -1.0 if score is None else score


def cosine_score(first: tuple[float, ...], second: tuple[float, ...]) -> float | None:
    """合法的负分与无法计算的分数有不同的回退语义。"""
    if np is None or not first or not second or len(first) != len(second):
        return None
    a = np.asarray(first, dtype=np.float32)
    b = np.asarray(second, dtype=np.float32)
    if not np.isfinite(a).all() or not np.isfinite(b).all():
        return None
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denom <= 1e-8 or not np.isfinite(denom):
        return None
    cosine = float(np.dot(a, b) / denom)
    if not np.isfinite(cosine):
        return None
    # Verification thresholds are calibrated against raw cosine
    # similarity itself (identical vectors=1, orthogonal=0, opposite=-1).
    # Do not shift this raw score into [0, 1], which would make the 0.50
    # product baseline equivalent to accepting every non-negative pair.
    return max(-1.0, min(1.0, cosine))
