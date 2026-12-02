"""Bind continuous microphone sources to the existing per-turn ASR callbacks."""
from __future__ import annotations

import asyncio
from collections import deque
from uuid import uuid4

from ..asr.protocol import AudioChunk


class ContinuousInputMixin:
    def _continuous_capture_available(self) -> bool:
        return bool(getattr(getattr(self, "capture", None), "continuous_asr", False)
                    and callable(getattr(getattr(self, "asr", None), "send_stream", None))
                    and getattr(self.asr, "continuous_stream", True) is not False)

    def _grant_asr_stream(self, start_sample: int | None = None) -> None:
        if not self._continuous_capture_available() or getattr(self, "_asr_stream", None):
            return
        stream = {"stream_id": uuid4().hex, "token": uuid4().hex}
        self._asr_stream = stream
        self._asr_prime_start = None
        self._asr_barge_start = None
        self._asr_result_backlog = deque()
        self._asr_results_task = None
        self._asr_observed_through = -1
        update_url = getattr(self.capture, "set_asr_worker_url", None)
        worker_url = getattr(self.asr, "url", None)
        if callable(update_url) and isinstance(worker_url, str):
            update_url(worker_url)
        self.capture.set_asr_owner(stream["stream_id"], stream["token"], start_sample)

    def _revoke_asr_stream(self) -> None:
        stream, self._asr_stream = getattr(self, "_asr_stream", None), None
        self._asr_prime_start = None
        self._asr_barge_start = None
        self._asr_result_backlog = deque()
        task, self._asr_results_task = getattr(self, "_asr_results_task", None), None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        if stream is not None:
            self._queue_asr({"type": "stream.stop", **stream})
            self.capture.set_asr_owner(None, None)

    def _prime_asr_stream(self, start_sample: int) -> None:
        stream = getattr(self, "_asr_stream", None)
        if stream is None or start_sample == getattr(self, "_asr_prime_start", None):
            return
        self._asr_prime_start = start_sample
        self._queue_asr({"type": "stream.prime", **stream, "start_sample": start_sample})

    def _claim_asr_stream(self, sub_id: str, start_sample: int) -> bool:
        stream = getattr(self, "_asr_stream", None)
        if stream is None:
            return False
        protected_start = getattr(self, "_asr_barge_start", None)
        if protected_start is not None:
            start_sample = max(start_sample, protected_start)
            self._asr_barge_start = None
        claims = getattr(self, "_asr_claims", None)
        if claims is None:
            claims = self._asr_claims = {}
        claims[sub_id] = {**stream, "generation": self.workspace.generation,
                          "start_sample": start_sample}
        self._sub_origins[sub_id] = start_sample
        self._queue_asr({"type": "stream.claim", **claims[sub_id], "turn_id": sub_id})
        return True

    def _prime_barge_asr(self, decision, frame) -> None:
        if getattr(self, "_asr_stream", None) is None:
            return
        if not decision.candidate:
            self._asr_barge_start = None
            return
        if getattr(self, "_asr_barge_start", None) is not None:
            return
        start = frame.start_sample
        evidence = frame.audio_processing
        if evidence is not None:
            for previous in reversed(self._recent):
                status = previous.audio_processing
                if (status is None or status.state.lower() not in {"ready", "recovered"}
                        or status.near_end_voice is not True
                        or not status.protected_interruption_available
                        or status.reverse_generation != evidence.reverse_generation
                        or previous.processing_identity != frame.processing_identity):
                    break
                start = previous.start_sample
        vad_start = self._speech_start_sample
        self._asr_barge_start = max(start, vad_start if vad_start is not None else start)
        self._prime_asr_stream(self._asr_barge_start)

    def _continuous_asr_command(self, item):
        """Translate legacy final/release calls without sending captured audio twice."""
        sub_id = getattr(item, "turn_id", item if isinstance(item, str) else None)
        claims = getattr(self, "_asr_claims", {})
        claim = claims.get(sub_id)
        if claim is None:
            return item
        identity = {"stream_id": claim["stream_id"], "token": claim["token"],
                    "turn_id": sub_id}
        if isinstance(item, str):
            claims.pop(sub_id)
            return {"type": "stream.release", **identity}
        if isinstance(item, AudioChunk):
            if not item.is_final:
                return None
            frame = self._last_frame
            end = frame.end_sample if frame is not None else claim["start_sample"]
            # The final source frame already includes the normal VAD trailing silence.
            # A hard closure during speech belongs at its current capture edge.
            return {"type": "stream.finalize", **identity,
                    "generation": claim["generation"], "end_sample": end}
        return item

    def _continuous_result_matches(self, message) -> bool:
        if "stream_id" not in message:
            return True
        claim = getattr(self, "_asr_claims", {}).get(message.get("turn_id"))
        return bool(claim is not None and claim["stream_id"] == message["stream_id"]
                    and claim["generation"] == message.get("generation"))

    def _release_observed_asr_results(self, frame) -> None:
        self._asr_observed_through = max(getattr(self, "_asr_observed_through", -1), frame.end_sample)
        self._schedule_asr_results()

    def _schedule_asr_results(self) -> None:
        task = getattr(self, "_asr_results_task", None)
        if not self._asr_result_backlog or (task is not None and not task.done()):
            return
        first = self._asr_result_backlog[0]
        if (self._continuous_result_matches(first)
                and (first["type"] != "asr.partial" or self._active_input)
                and first["end_sample"] > self._asr_observed_through):
            return
        self._asr_results_task = asyncio.create_task(self._deliver_asr_results(), name="continuous-asr-results")
        self._track(self._asr_results_task)

    async def _deliver_asr_results(self) -> None:
        workspace = None
        token = None
        try:
            while self._asr_result_backlog:
                message = self._asr_result_backlog[0]
                if (not self._continuous_result_matches(message)
                        or (message["type"] == "asr.partial" and not self._active_input)):
                    self._asr_result_backlog.popleft()
                    continue
                if message["end_sample"] > self._asr_observed_through:
                    return
                self._asr_result_backlog.popleft()
                workspace = self.workspace
                token = workspace.token if workspace is not None else None
                await self._apply_asr_result(message)
        except Exception as exc:
            if workspace is not None and self.workspace is workspace and workspace.token == token:
                await self._cancel_turn(reason="failed", record=False)
            await self._error("ASR_RESULT_FAILED", str(exc), recoverable=True,
                              turn_id=workspace.turn_id if workspace is not None else None)
        finally:
            if self._asr_results_task is asyncio.current_task():
                self._asr_results_task = None
