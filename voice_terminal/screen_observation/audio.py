"""观察周期内的程序音暂存、独立转写及时间召回。"""
from __future__ import annotations

import asyncio
from collections import deque
from copy import deepcopy
import time

from ..asr.client import AsrWorkerClient
from .archive import timestamp

MAX_GAPS = 512  # MAX_GAPS（近期采集缺口诊断数量，不限制字幕留存）。


class ObservationAudio:
    def __init__(self, cycle, admission):
        self.cycle = cycle
        self.admission = admission
        self.received_through = self.processed_through = 0
        self._pending = deque()
        self._gaps = deque(maxlen=MAX_GAPS)
        self._recognition = None
        self._cleanup = None
        self._commit = None  # 已完成识别的存储事务不随采集切换中断。
        self._committing_sequence = None
        self._asr = None
        self._retry_at = 0.
        self._last_received_to = None
        self._transfer_error = self._recognition_error = None
        self._route = None
        self._processed_to = None
        self.closed = False

    def schedule(self, status=None, *, paused=False):
        """只按既有空闲准入调度识别；捕获暂停不冻结已接收的积压。"""
        if self.closed:
            return
        if (self._pending and time.monotonic() >= self._retry_at
                and (self._recognition is None or self._recognition.done())):
            route = self.admission()
            if route is not None:
                self._recognition = asyncio.create_task(self._recognize(*route))

    async def receive(self, metadata, pcm):
        """长期音频流直接接管原件；确认接收不等待ASR空闲。"""
        if self.closed:
            raise RuntimeError("程序音周期已结束")
        seq = metadata["sequence"]
        if seq <= self.received_through:
            return
        start, end, uncertainty = self.cycle.clock.project_span(
            metadata["device_from_us"], metadata["device_to_us"])
        key = f"audio:{self.cycle.cycle_id}:{seq}"
        await asyncio.to_thread(self.cycle.archive.storage.put_audio, key, pcm)
        if self.closed:
            await asyncio.to_thread(self.cycle.archive.storage.release_audio, key)
            return
        if seq > self.received_through + 1 or metadata["discontinuity_before"]:
            self._gaps.append({"after_sequence": self.received_through, "before_sequence": seq,
                "from": self._last_received_to, "to": start,
                "reason": "backlog_capacity" if seq > self.received_through + 1 else "capture_discontinuity"})
        row = {**metadata, "from": start, "to": end, "clock_uncertainty_seconds": uncertainty,
               "device_id": self.cycle.device_id}
        self._pending.append((row, key))
        self.received_through = seq
        self._last_received_to = end
        self._transfer_error = None
        self.schedule()

    async def _recognize(self, url: str, allow_streaming: bool):
        try:
            if self._asr is None or self._asr.url != url:
                if self._asr is not None:
                    await self._asr.close()
                self._asr = AsrWorkerClient(url)
            await self._asr.connect()
            row, key = self._pending[0]
            pcm = await asyncio.to_thread(self.cycle.archive.storage.get_audio, key)
            permit = self.admission()
            if self.closed or permit is None or permit[0] != url:
                return
            allow_streaming = allow_streaming and permit[1]
            result = await self._asr.transcribe_observation(pcm, allow_streaming=allow_streaming)
            if self.closed:
                return
            if result.get("status") == "deferred":
                return  # 等下一个可用空闲点，保留同一个原始片段及设备时间。
            text, route = result.get("text"), result.get("route")
            if result.get("status") != "complete" or not isinstance(text, str) or route not in {"offline", "streaming"}:
                raise ValueError("程序音识别回执无效")
            if text.strip():
                transcript = {**row, "text": text.strip(), "route": route}
                self._committing_sequence = row["sequence"]
                self._commit = asyncio.create_task(self._store_transcript(transcript, key))
                await asyncio.shield(self._commit)
                if self.closed:
                    return
            else:
                await asyncio.to_thread(self.cycle.archive.storage.release_audio, key)
            self.cycle.capacity_available.set()
            self._pending.popleft()
            self.processed_through = row["sequence"]
            self._processed_to = row["to"]
            self._route = route
            self._recognition_error = None
            if not self.closed:
                try:
                    await self.cycle.prepare_subtitles(span=(row["from"], row["to"]))
                except (OSError, RuntimeError) as error:
                    self.cycle.state["subtitle_error"] = str(error)[:240]
        except BufferError as error:
            self.cycle.storage_full = True
            self.cycle.state.update(state="paused", pause_reason="archive_capacity", error=str(error))
            self._recognition_error = str(error)
        except Exception as error:
            self._recognition_error = str(error)[:240]
            self._retry_at = time.monotonic() + 1.0

    async def _store_transcript(self, transcript, key):
        try:
            await asyncio.to_thread(self.cycle.archive.add_transcript, transcript, replacing_audio=key)
            if not self.cycle.closed:
                try:
                    await self.cycle.prepare_subtitles(span=(transcript["from"], transcript["to"]))
                    callback = getattr(self.cycle, "on_transcript", None)
                    if callable(callback):
                        callback(transcript)
                except (OSError, RuntimeError) as error:
                    self.cycle.state["subtitle_error"] = str(error)[:240]
        finally:
            self._committing_sequence = None

    def query(self, *, at=None, start=None, end=None, offset=0, limit=8, **_):
        if at is not None:
            first = last = timestamp(at)
        else:
            first = timestamp(start) if start is not None else float("-inf")
            last = timestamp(end) if end is not None else float("inf")
        transcripts = self.cycle.archive.transcripts(first, last) if not self.cycle.closed else []
        gaps = [row for row in self._gaps if (row["from"] is None or row["from"] <= last) and row["to"] >= first]
        next_offset = offset + limit
        return {"audio_transcripts": deepcopy(transcripts[offset:offset + limit]),
                "audio_transcript_total": len(transcripts),
                "audio_next_offset": next_offset if next_offset < len(transcripts) else None,
                "audio_gaps": deepcopy(gaps[-limit:])}

    def snapshot_state(self, first, last):
        """snapshot（本次字幕快照）：状态与正文一起冻结，空字幕不等于静音。"""
        pending = [dict(from_time=row["from"], to_time=row["to"])
                   for row, _ in self._pending if row["from"] <= last and row["to"] >= first]
        native = self.cycle.state.get("audio")
        native = native if isinstance(native, dict) else {}
        latest = native.get("sequence")
        active_from = native.get("pending_from_us")
        if type(active_from) is int and self.cycle.clock is not None:
            start, _, _ = self.cycle.clock.project_span(active_from, active_from)
            if start <= last:
                pending.append({"from_time": start, "to_time": last})
        state = ("ended" if self.closed else "pending" if pending or
                 (type(latest) is int and latest > self.processed_through) else
                 "complete" if type(latest) is int else "unknown")
        return {"audio_gaps": [deepcopy(row) for row in self._gaps
                    if (row["from"] is None or row["from"] <= last) and row["to"] >= first],
                "audio_status": {"state": state, "capture_state": native.get("state", "unsupported"),
                    "pending_ranges": pending, "recognized_through": self._processed_to}}

    def snapshot(self, first, last):
        return {**self.snapshot_state(first, last),
                "audio_transcripts": self.cycle.archive.transcripts(first, last)}

    def status(self, native):
        native = native if isinstance(native, dict) else {"state": "unsupported"}
        return {**deepcopy(native), "received_through": self.received_through,
                "processed_through": self.processed_through, "pending_recognition": len(self._pending),
                "last_route": self._route, "transfer_error": self._transfer_error,
                "recognition_error": self._recognition_error}

    def invalidate(self):
        if self.closed:
            return
        self.closed = True
        for task in (self._recognition,):
            if task is not None and not task.done():
                task.cancel()
        if not self.cycle.closed:
            for row, _ in self._pending:
                if row["sequence"] == self._committing_sequence:
                    continue
                self._gaps.append({"from": row["from"], "to": row["to"],
                                   "reason": "capture_ended_before_recognition"})
        keys = [key for row, key in self._pending if row["sequence"] != self._committing_sequence]
        self._pending.clear()
        if keys:
            def release():
                for key in keys:
                    self.cycle.archive.storage.release_audio(key)
            self._cleanup = asyncio.create_task(asyncio.to_thread(release))
        if self.cycle.closed:
            self._gaps.clear()

    async def close(self):
        self.invalidate()
        await asyncio.gather(*(task for task in (self._recognition, self._commit, self._cleanup) if task is not None),
                             return_exceptions=True)
        if self._asr is not None:
            await self._asr.close()
            self._asr = None
