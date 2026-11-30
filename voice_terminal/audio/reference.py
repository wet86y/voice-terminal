"""Match submitted playback samples to microphone samples on the local device clock."""
from __future__ import annotations

import array
import math
import threading
from collections import deque


class CallbackClock:
    """Map a PortAudio stream clock to perf_counter, preserving contiguous sample positions."""

    def __init__(self) -> None:
        self.offset: float | None = None
        self.next_at: float | None = None

    def start_of_block(self, clock, field: str, now: float, duration: float,
                       fallback_offset: float, discontinuity: bool = False) -> float:
        current = getattr(clock, "currentTime", 0.0)
        device = getattr(clock, field, 0.0)
        valid = (isinstance(current, (float, int)) and isinstance(device, (float, int))
                 and math.isfinite(current) and math.isfinite(device) and current > 0 and device > 0)
        if valid:
            if self.offset is None or discontinuity:
                self.offset = now - current
            measured = self.offset + device
        else:
            measured = now + fallback_offset
        # Some Windows hosts dispatch several adjacent blocks together. Their
        # sample positions still advance by exactly the length of each block.
        start = self.next_at
        if start is None or discontinuity or (valid and abs(measured - start) > duration):
            start = measured
        self.next_at = start + duration
        return start


class RenderReference:
    """Bounded single-device history of the PCM supplied to the output stream."""

    def __init__(self, rate: int, channels: int = 1) -> None:
        self.rate = rate
        self.channels = channels
        self._blocks: deque[tuple[int, bytes]] = deque(maxlen=128)
        self._lock = threading.Lock()

    def submit(self, pcm: bytes, at: float) -> None:
        start = round(at * self.rate)
        with self._lock:
            if self._blocks and start < self._blocks[-1][0]:
                self._blocks.clear()
            self._blocks.append((start, pcm))

    def read(self, at: float, samples: int, target_rate: int) -> bytes | None:
        """Return the reference for this exact interval, or None if any part is missing."""
        start = round(at * self.rate)
        count = max(1, round(samples * self.rate / target_rate))
        width = 2 * self.channels
        end = start + count
        parts = []
        cursor = start
        with self._lock:
            while self._blocks and self._blocks[0][0] + len(self._blocks[0][1]) // width <= start:
                self._blocks.popleft()
            for first, pcm in self._blocks:
                if first > cursor:
                    return None
                last = min(end, first + len(pcm) // width)
                if last > cursor:
                    parts.append(pcm[(cursor - first) * width:(last - first) * width])
                    cursor = last
                if cursor == end:
                    break
        if cursor < end:
            return None
        block = b"".join(parts)
        if self.rate == target_rate:
            return block
        source = memoryview(block).cast("h")
        if self.channels == 1 and self.rate % target_rate == 0:
            return source[::self.rate // target_rate].tobytes()
        # Fractional rates (e.g. 24 kHz to 16 kHz) sample the whole
        # interval. Rounding a single stride would steadily lose reference time.
        return array.array("h", (
            source[min(i * self.rate // target_rate, count - 1) * self.channels + channel]
            for i in range(samples) for channel in range(self.channels)
        )).tobytes()
