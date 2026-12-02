"""Sample-indexed microphone uplink owned by the audio source process."""
from __future__ import annotations

import asyncio
import base64
import inspect
import json
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import replace

import websockets

from ..controller.turn_workspace import AudioFrame

logger = logging.getLogger(__name__)
_CONNECT_OPTIONS = inspect.signature(websockets.connect).parameters


def connect_direct(url: str, *, headers=None, **options):
    """Connect directly across the supported websockets runtime versions."""
    if headers is not None:
        name = "additional_headers" if "additional_headers" in _CONNECT_OPTIONS else "extra_headers"
        options[name] = headers
    if "proxy" in _CONNECT_OPTIONS:
        options["proxy"] = None
    return websockets.connect(url, **options)


class AsyncAsrSource:
    """Feed a bounded source backlog and publish an explicitly owned stream."""

    def __init__(
        self, worker_url: str, *, replay_frames: int = 400,
        on_error: Callable[[str, str], None] | None = None,
    ) -> None:
        self.worker_url = worker_url
        self._replay: deque[AudioFrame] = deque(maxlen=replay_frames)
        self._on_error = on_error
        self._owner: tuple[str, str, int | None] | None = None
        self._pending: asyncio.Queue[AudioFrame] | None = None
        self._task: asyncio.Task | None = None
        self._closing: set[asyncio.Task] = set()
        self.frames_sent = 0
        self.dropped_frames = 0
        self.source_error: str | None = None
        self.last_sent_at_ns: int | None = None

    @property
    def diagnostics(self) -> dict:
        return {
            "frames_sent": self.frames_sent,
            "dropped_frames": self.dropped_frames,
            "source_error": self.source_error,
            "last_sent_at_ns": self.last_sent_at_ns,
        }

    def clear_buffer(self) -> None:
        self._replay.clear()

    def set_owner(self, stream_id: str | None, token: str | None, start_sample: int | None = None) -> None:
        owner = (stream_id, token, start_sample) if stream_id and token else None
        if owner == self._owner:
            return
        if self._task is not None:
            self._task.cancel()
            self._closing.add(self._task)
            self._task.add_done_callback(self._closing.discard)
        self._owner = owner
        self._task = None
        self._pending = None
        if owner is None:
            return
        self.frames_sent = 0
        self.dropped_frames = 0
        self.source_error = None
        self.last_sent_at_ns = None
        pending: asyncio.Queue[AudioFrame] = asyncio.Queue(maxsize=64)
        replay = (
            deque(frame for frame in self._replay if frame.end_sample > start_sample)
            if start_sample is not None else deque()
        )
        self._pending = pending
        self._task = asyncio.create_task(self._run(owner, replay, pending))

    def feed(self, frame: AudioFrame) -> None:
        if frame.discontinuity_before:
            self._replay.clear()
        self._replay.append(frame)
        pending = self._pending
        if pending is None:
            return
        if pending.full():
            pending.get_nowait()
            self.dropped_frames += 1
        pending.put_nowait(frame)

    async def close(self) -> None:
        self.set_owner(None, None)
        if self._closing:
            await asyncio.gather(*self._closing, return_exceptions=True)
        self.clear_buffer()

    async def _run(
        self, owner: tuple[str, str, int | None], replay: deque[AudioFrame], pending: asyncio.Queue[AudioFrame],
    ) -> None:
        stream_id, token, requested_start = owner
        identity = {"stream_id": stream_id, "token": token}
        try:
            frame = replay.popleft() if replay else await pending.get()
            while requested_start is not None and frame.end_sample <= requested_start:
                frame = await pending.get()
            origin_sample = frame.start_sample if requested_start is None else requested_start
            if frame.start_sample < origin_sample:
                skip = origin_sample - frame.start_sample
                frame = replace(frame, pcm=frame.pcm[skip * 2:], start_sample=origin_sample)
            async with connect_direct(
                self.worker_url, open_timeout=3, close_timeout=0.1, compression=None,
            ) as socket:
                await socket.send(json.dumps({"type": "stream.start", **identity, "origin_sample": origin_sample}))

                async def send_frames() -> None:
                    current = frame
                    fresh = True
                    while True:
                        if not fresh and current.discontinuity_before:
                            raise RuntimeError("音频源采样连续性中断。")
                        sent_at = time.monotonic_ns()
                        await socket.send(json.dumps({
                            "type": "stream.audio", **identity, "start_sample": current.start_sample,
                            "pcm_base64": base64.b64encode(current.pcm).decode("ascii"),
                            "sent_at_monotonic_ns": sent_at,
                        }, separators=(",", ":")))
                        if self._owner is owner:
                            self.frames_sent += 1
                            self.last_sent_at_ns = sent_at
                        fresh = False
                        if replay or not pending.empty():
                            # Allow the worker's failure and the microphone to run during catch-up.
                            await asyncio.sleep(0)
                        current = replay.popleft() if replay else await pending.get()

                async def receive_error() -> None:
                    async for message in socket:
                        result = json.loads(message)
                        if result.get("type") == "error":
                            raise RuntimeError(str(result.get("message") or result.get("code") or "识别音频源错误"))
                    raise RuntimeError("识别音频源连接已关闭。")

                sending = asyncio.create_task(send_frames())
                receiving = asyncio.create_task(receive_error())
                tasks = (sending, receiving)
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                    try:
                        async with asyncio.timeout(0.1):
                            await socket.send(json.dumps({"type": "stream.stop", **identity}))
                    except (TimeoutError, websockets.ConnectionClosed):
                        pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._owner is owner:
                self.source_error = str(exc)[:240]
                self._pending = None
                logger.warning("asr.source_closed error=%s", self.source_error)
                if self._on_error is not None:
                    self._on_error(stream_id, self.source_error)
