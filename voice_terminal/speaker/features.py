"""Current CAM++ frontend identity and deterministic embedding probe."""
from __future__ import annotations

import numpy as np

# Native FunASR uses the official 3D-Speaker Kaldi FBank frontend.  This
# identity and the probe must stay stable for existing CAM++ profiles.
CAMPLUS_FRONTEND_VERSION = "3d-speaker-kaldi-fbank-povey-cmn-v1"


class InsufficientAudioError(ValueError):
    """Audio is too short for the current speaker model."""


def probe_pcm(sample_rate: int = 16000, seconds: float = 2.0) -> bytes:
    """A deterministic, speaker-independent probe signal.

    Used to fingerprint the frontend + model pair.  It is generated in code
    (no data file) and deliberately rich in spectral content so that any change
    to framing, windowing, the mel bank, CMN or the model weights moves the
    resulting embedding well outside floating point noise.
    """
    count = max(1, int(sample_rate * seconds))
    t = np.arange(count, dtype=np.float64) / float(sample_rate)
    sweep = 200.0 + 1500.0 * (t / max(t[-1], 1e-9))
    signal = 0.25 * np.sin(2.0 * np.pi * sweep * t)
    signal += 0.15 * np.sin(2.0 * np.pi * 440.0 * t)
    signal += 0.10 * np.sin(2.0 * np.pi * 1750.0 * t)
    rng = np.random.default_rng(0x5EED)
    signal += 0.02 * rng.standard_normal(count)
    peak = float(np.abs(signal).max())
    if peak > 0:
        signal = signal * (0.5 / peak)
    return np.clip(signal * 32767.0, -32768.0, 32767.0).astype("<i2").tobytes()
