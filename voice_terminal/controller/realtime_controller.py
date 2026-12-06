from __future__ import annotations

import asyncio
from collections import deque
import json
import logging
import time
from dataclasses import replace

from .turn_controller import InputController
from .input_ownership import InputOwnershipMixin
from .speech_pipeline import SpeechPipeline
from .turn_workspace import AudioFrame, CurrentTurnAudioBuffer, TurnWorkspace
from .transcript_segmenter import TranscriptSegmenter
from .options import InputOptions
from .enhancements import AudioEnhancementsMixin
from ..audio_enhancements import AudioEnhancements
from ..analysis.client import AnalysisClient
from ..agent.shadow_registry import VoiceShadowRegistry
from ..asr.protocol import AudioChunk
from ..core.events import event, utc_now_iso
from ..core.state import TerminalState
from ..kws.keywords import strip_wake_prefix
from ..kws.service import KwsAudioFrame
from ..speaker.client import SpeakerWorkerClient
from ..speaker.contracts import SpeakerDecision, SpeakerObservation, SpeakerMode, SpeakerState
from ..speaker.router import SpeakerRouter
from ..speaker.session import SessionSpeakerPolicy
from ..speaker.audit import audit as speaker_audit, transcript_audit
from ..config import SpeakerConfig
from ..tts.call_options import call_tts_hook
from ..speaker.rolling import RollingSpeakerIdentity, RollingSpeakerSensor, RollingSpeakerSnapshot

logger = logging.getLogger(__name__)


class RealtimeController(AudioEnhancementsMixin, InputOwnershipMixin, SpeechPipeline, InputController):
    """Realtime input orchestration used by the session runtime."""

    def __init__(self, *, options: InputOptions, analysis=None,
                 shadow_waker=None, shadow_available: bool = False, research_port=None, device_materials=None, **kwargs) -> None:
        self.conversation = kwargs.pop("conversation")
        self._init_enhancements(kwargs.pop("audio_enhancements", AudioEnhancements(False, False, False)))
        self.hotwords = kwargs.pop("hotwords", None)  # hotwords（原文旁路的短句纠正服务）。
        self.speaker_client: SpeakerWorkerClient | None = kwargs.pop("speaker_client", None)
        self.speaker_router: SpeakerRouter | None = kwargs.pop("speaker_router", None)
        self.review_speaker_profile = kwargs.pop("review_speaker_profile", None)
        self.speaker_mode = str(kwargs.pop("speaker_mode", "off"))
        self.speaker_config = kwargs.pop("speaker_config", SpeakerConfig())
        self.speaker_policy = SessionSpeakerPolicy(self.speaker_config, lambda vector: self.speaker_router.score_embedding(vector) if self.speaker_router else None)
        self._speaker_published: dict[str, str] = {}
        self._speaker_pending_audio: dict[tuple[str, int], tuple] = {}
        self._sub_origins: dict[str, int] = {}
        self._sub_sequences: dict[str, int] = {}
        self._sub_generations: dict[str,int] = {} # 识别流所属输入代次。
        self.owner_only_barge_in = bool(kwargs.pop("owner_only_barge_in", False))
        # 旧调用方参数只作兼容消费；实际设置统一由speaker_config（声纹配置）提供。
        for legacy_key in ("speaker_wait_ms", "speaker_window_ms", "speaker_min_speech_ms",
                           "speaker_min_turn_speech_ms", "speaker_min_window_speech_ratio"):
            kwargs.pop(legacy_key, None)
        super().__init__(**kwargs)
        self.options = options
        self.analysis = analysis or AnalysisClient(options.analysis_url)
        self.analysis_health: dict = {}
        self.shadow_waker = shadow_waker
        self.registry = VoiceShadowRegistry(available=shadow_available,
            research_port=research_port, device_materials=device_materials,
            capture_service=self.history.screen_capture, supports_images=bool(getattr(self.llm, "supports_images", False)),
            observation_service=getattr(self.history, "screen_observation", None))
        self.workspace: TurnWorkspace | None = None
        self.segmenter = TranscriptSegmenter(options.min_segment_chars, options.max_segment_chars)
        self._endpoint_task: asyncio.Task | None = None
        self._tts_hold_fallback_task: asyncio.Task | None = None  # 待播 TTS 的 VAD 静默兜底计时任务。
        self._tts_hold_fallback_generation = 0  # 兜底计时代次，避免过期任务释放新队列。
        self._refine_task: asyncio.Task | None = None
        self._tts_prewarm_tasks: dict[str, asyncio.Task] = {}
        self._tts_prewarm_cleanup: set[asyncio.Task] = set()
        # Keep input timing dictionaries after the audio workspace is retired;
        # EpisodeSpeechOutput settles the independently owned response later.
        self._turn_timings: dict[str, dict] = {}
        self._background: set[asyncio.Task] = set()
        self._recent: deque[AudioFrame] = deque()
        self._vad_origin: int | None = None
        self._speech_end_sample: int | None = None
        self._speech_start_sample: int | None = None
        self._speech_samples = 0
        self._sub_sequence = 0
        self._sub_id: str | None = None
        self._sub_parts: dict[str, str] = {}
        self._sub_finals: dict[str, asyncio.Event] = {}
        self._observation_boundary: str | None = None  # 等待正式收尾的用户识别流。
        self._observation_idle = False
        self._observation_speech_until = 0.  # 收尾导致检测重置时，保留刚检测到的连续讲话。
        self._asr_queue: asyncio.Queue = asyncio.Queue(maxsize=256)
        self._asr_sender: asyncio.Task | None = None
        self._asr_recovery_task: asyncio.Task | None = None
        self._asr_queue_overflow = False
        self._asr_queue_overflow_at: float | None = None
        self._last_frame: AudioFrame | None = None
        self._resume_started: int | None = None
        self._vad_generation = 0
        self._reset_vad_pending = False
        self._activation_generation = 0
        self.speaker_sensor: RollingSpeakerSensor | None = None
        self._speaker_snapshot: RollingSpeakerSnapshot | None = None
        self._speaker_snapshot_turn_id: str | None = None
        self._speaker_snapshot_generation: int | None = None
        self._speaker_snapshot_barge_id: str | None = None
        self._speaker_turn_start_sample: int | None = None
        self._speaker_analysis_task: asyncio.Task | None = None
        self._speaker_timer_handle: asyncio.TimerHandle | None = None
        self.configure_speaker_runtime()

    def _ensure_speaker_policy(self):
        """兼容恢复时分阶段构造的控制器，不重建已有激活会话。"""
        for name in ("_sub_origins", "_sub_sequences", "_sub_generations", "_speaker_pending_audio"):
            if not hasattr(self, name):
                setattr(self, name, {})
        if not hasattr(self, "speaker_config"):
            thresholds = getattr(getattr(self, "speaker_router", None), "state_config", None)
            self.speaker_config = SpeakerConfig(
                confirm_threshold=getattr(thresholds, "confirm_threshold", 0.60),
                continuity_threshold=getattr(thresholds, "continuity_threshold", 0.50))
        if not hasattr(self, "speaker_policy"):
            self.speaker_policy = SessionSpeakerPolicy(self.speaker_config,
                lambda v: self.speaker_router.score_embedding(v) if getattr(self, "speaker_router", None) else None)
        if not hasattr(self, "_speaker_published"):
            self._speaker_published = {}
        return self.speaker_policy

    def invalidate_speaker_reference(self) -> None:
        """已核验参考变更后，旧窗口、在途推理及临时质心不能继续证明新身份。"""
        policy = self._ensure_speaker_policy()
        policy.tune(self.speaker_config, reference_changed=True)
        self.speaker_sensor = None
        self._speaker_snapshot = self._speaker_late_result = None
        self._speaker_snapshot_barge_id = None

    def configure_speaker_runtime(self) -> None:
        """Apply mode and worker changes without another periodic scheduler."""
        self._ensure_speaker_policy()
        enabled = self.speaker_mode != "off" or self.owner_only_barge_in
        client = self.speaker_client
        router = getattr(self, "speaker_router", None)
        if not enabled or client is None or router is None:
            self.speaker_sensor = None
            self._speaker_snapshot = None
            return
        thresholds = router.state_config
        config = self.speaker_config
        if config.confirm_threshold != thresholds.confirm_threshold or config.continuity_threshold != thresholds.continuity_threshold:
            self.speaker_config = replace(config, confirm_threshold=thresholds.confirm_threshold,
                continuity_threshold=thresholds.continuity_threshold, continuity_relaxation=None)
            self.speaker_policy.tune(self.speaker_config)
        current = self.speaker_sensor
        if current is not None and current.embed_pcm == client.embed_pcm:
            if current.confirm_threshold != self.speaker_config.confirm_threshold:
                self._speaker_snapshot = None
                self._speaker_snapshot_turn_id = None
                self._speaker_snapshot_generation = None
                self._speaker_snapshot_barge_id = None
            current.confirm_threshold = self.speaker_config.confirm_threshold
            current.window_samples = self.speaker_config.context_max_ms * 16
            current.buffer_samples = max(4000, self.speaker_config.context_max_ms) * 16
            return
        self.speaker_sensor = RollingSpeakerSensor(
            client.embed_pcm, router.score_embedding,
            window_ms=self.speaker_config.context_max_ms,
            buffer_ms=max(4000, self.speaker_config.context_max_ms),
            min_voiced_ms=45, min_decision_voiced_ms=45,
            confirm_threshold=self.speaker_config.confirm_threshold,
        )
        self._speaker_snapshot = None
        self._speaker_snapshot_turn_id = None
        self._speaker_snapshot_generation = None
        self._speaker_snapshot_barge_id = None

    def speaker_vetoes_turn(self, turn_id: str) -> bool:
        ws = self.workspace
        mode = getattr(ws, "speaker_mode", getattr(self, "speaker_mode", "off"))
        if mode != "filter":
            return False
        self._ensure_speaker_policy()
        turn = self.speaker_policy.turns.get(turn_id)
        if turn is not None:
            return not turn.admitted  # 校准宽限不能绕过新轮次的首段准入。
        if self.speaker_policy.grace():
            return False
        ws = self.workspace
        return bool(ws and ws.turn_id == turn_id and not self.speaker_policy.admitted_text(turn_id)
                    and self.speaker_policy.state(turn_id, ws.generation) == SpeakerState.NON_OWNER_CONFIRMED)

    async def _stop_speaker_sensor(self) -> None:
        timer = getattr(self, "_speaker_timer_handle", None)
        if timer is not None:
            timer.cancel()
            self._speaker_timer_handle = None
        task = getattr(self, "_speaker_analysis_task", None)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._speaker_analysis_task = None
        sensor = getattr(self, "speaker_sensor", None)
        if sensor is not None:
            sensor.clear()
        self._speaker_snapshot = None
        self._speaker_snapshot_turn_id = None
        self._speaker_snapshot_generation = None
        self._speaker_snapshot_barge_id = None

    async def on_speaker_observation(self, observation: SpeakerObservation) -> None:
        if getattr(self, "speaker_mode", "off") == SpeakerMode.OFF:
            return
        router = getattr(self, "speaker_router", None)
        if router is None:
            return
        previous_state = router.machine.state
        enriched = router.observe(observation)
        ws = self.workspace
        if ws is None or ws.turn_id != enriched.turn_id or ws.generation != enriched.generation:
            return
        if ws.turn_id in getattr(getattr(self, "speaker_policy", None), "turns", {}):
            speaker_audit("legacy_observation（旧回调仅供诊断）", turn_id=ws.turn_id,
                          generation=ws.generation, quality=enriched.quality,
                          reason="unified_turn_policy")
            return  # 正式轮次的准入及阈值只有会话策略一个消费者。
        ws.speaker_observations.append(enriched.to_payload(include_embedding=False))
        if len(ws.speaker_observations) > 16:
            del ws.speaker_observations[:-8]
        decision = router.decision()
        # Window scores stay inside the sidecar.  Publish only a meaningful
        # state transition; the final per-turn decision is emitted below at
        # the semantic commit boundary.
        if decision.state != previous_state:
            ws.speaker_decision = decision.to_payload()
            ws.speaker_state = decision.state.value
            ws.speaker_degraded_reason = decision.reason if decision.degraded else ""
            self.state.current.update(speaker_decision=decision.to_payload())
            await self._publish(event("speaker.state", ws.turn_id,
                                      output_generation=ws.generation,
                                      state=decision.to_payload(),
                                      observation=enriched.to_payload(include_embedding=False)))

    async def _speaker_decision(self, ws: TurnWorkspace) -> SpeakerDecision | None:
        mode = str(getattr(ws, "speaker_mode", self.speaker_mode))
        if mode == "off":
            return None
        state = self.speaker_policy.state(ws.turn_id, ws.generation)
        admitted = self.speaker_policy.admitted_text(ws.turn_id)
        turn = self.speaker_policy.turns.get(ws.turn_id)
        scores = turn.scores if turn is not None else self.speaker_policy.last_scores
        decision = SpeakerDecision(turn_id=ws.turn_id, generation=ws.generation,
            user_id="owner" if state in {SpeakerState.OWNER_CONFIRMED, SpeakerState.OWNER_CONTINUITY} else None,
            state=state, similarity=scores.get("combined_score"), threshold_used=scores.get("threshold_used"),
            speech_ms=turn.speech_ms if turn is not None else 0,
            observation_count=turn.observation_count if turn is not None else len(self.speaker_policy.evidence),
            continuity_source=turn.continuity_grant.get("source_turn_id") if turn is not None else None,
            route="main" if mode != "filter" or (turn.admitted if turn else admitted) else "pending",
            reason="streaming_admission" if admitted else "awaiting_speaker_evidence")
        ws.speaker_decision = decision.to_payload()
        if turn:
            ws.speaker_summary = turn.summary()
            ws.admission_phase = turn.phase
            ws.speaker_decision.update(admission_phase=turn.phase, speaker_summary=turn.summary())
        ws.speaker_state = state.value
        self.state.current.update(speaker_decision=dict(ws.speaker_decision), speaker_session=self.speaker_policy.snapshot())
        await self._publish(event("speaker.decision", ws.turn_id, decision=dict(ws.speaker_decision)))
        return decision

    def _track(self, task: asyncio.Task | None) -> None:
        if task is None:
            return
        self._background.add(task)
        def done(t):
            self._background.discard(t)
            if not t.cancelled():
                t.exception()
        task.add_done_callback(done)

    def _cancel_tts_hold_fallback(self) -> int:
        """Invalidate any VAD-silence fallback task and return its new generation."""
        self._tts_hold_fallback_generation = getattr(self, "_tts_hold_fallback_generation", 0) + 1
        task = getattr(self, "_tts_hold_fallback_task", None)
        self._tts_hold_fallback_task = None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
        return self._tts_hold_fallback_generation

    def _start_tts_hold_fallback(self) -> None:
        """Start the configured hard-release timer for the currently held TTS queue."""
        generation = self._cancel_tts_hold_fallback()
        output = getattr(self, "output", None)
        if not bool(getattr(output, "playback_hold_active", False)):
            return
        episode = getattr(self, "episode", None)
        timeout_ms = int(getattr(self.options, "tts_hold_fallback_ms", 2000))

        async def release_after_silence() -> None:
            try:
                await asyncio.sleep(timeout_ms / 1000)
                if (generation != getattr(self, "_tts_hold_fallback_generation", None)
                        or getattr(self, "episode", None) is not episode
                        or getattr(self, "output", None) is not output
                        or not bool(getattr(output, "playback_hold_active", False))
                        or getattr(episode, "user_speaking", None) is True):
                    return
                self._release_tts_hold("vad_silence_timeout")
            except asyncio.CancelledError:
                return
            finally:
                if self._tts_hold_fallback_task is asyncio.current_task():
                    self._tts_hold_fallback_task = None

        task = asyncio.create_task(release_after_silence(), name="tts-hold-silence-fallback")
        self._tts_hold_fallback_task = task
        self._track(task)

    def _release_tts_hold(self, reason: str):
        """Release a held output once; reason（放行原因）is recorded in TTS_RELEASED（待播语音放行事件）。"""
        self._cancel_tts_hold_fallback()
        output = getattr(self, "output", None)
        if not bool(getattr(output, "playback_hold_active", False)):
            return None
        release = getattr(output, "release_held", None)
        if callable(release):
            return release(reason=reason)
        return None

    def _restore_tts_hold_after_vad_reset(self):
        """Restore one lost end deadline after a committed input resets VAD."""
        generation = getattr(self, "_tts_hold_vad_reset_generation", None)
        if generation is None or generation != self._vad_generation:
            return
        if (getattr(self, "_vad_speech_active", True)
                or getattr(getattr(self, "episode", None), "user_speaking", None) is not False):
            return
        self._tts_hold_vad_reset_generation = None
        task = getattr(self, "_tts_hold_fallback_task", None)
        if task is None or task.done():
            self._start_tts_hold_fallback()

    def _consume_vad_boundaries(self, activity):
        """Apply sample boundaries in model order; retain the final open segment."""
        boundaries = getattr(activity, "boundaries", ())
        if boundaries:
            events = [(boundary.kind, boundary.sample) for boundary in boundaries]
        else:
            # Legacy adapters expose one start/end pair. A mixed close/open
            # ends in speech; a complete closed segment ends in silence.
            start = (("start", getattr(activity, "speech_start_sample", None) or 0)
                     if activity.speech_started else None)
            end_sample = getattr(activity, "speech_end_sample", None)
            end = (("end", end_sample) if end_sample is not None else None)
            events = ([end, start] if start and end and activity.is_speech else [start, end])
            events = [event for event in events if event is not None]
        closed = []
        first_start = None
        for kind, sample in events:
            absolute = self._vad_origin + sample
            if kind == "start":
                if first_start is None:
                    first_start = absolute
                self._speech_start_sample = absolute
                self._enhancement_start = absolute
                self._speech_end_sample = None
                if self.workspace is not None and self._active_input:
                    self._speaker_turn_start_sample = absolute
            else:
                start = self._speech_start_sample
                enhancement_start = getattr(self, "_enhancement_start", start)
                if start is not None:
                    self._speech_samples += max(0, absolute - start)
                closed.append((enhancement_start, absolute))
                self._speech_start_sample = None
                self._enhancement_start = None
                self._speech_end_sample = absolute
        self._vad_batch_start_sample = first_start
        self._vad_speech_active = bool(activity.is_speech)
        if activity.is_speech:
            # A prior closed interval cannot become a silence deadline for
            # the newly opened interval in this same model result.
            self._speech_end_sample = None
        return closed, any(kind == "start" for kind, _ in events), bool(closed)

    def _close_vad_spans(self, ws, spans):
        """Publish each closed acoustic span without clearing a newer onset."""
        final_start = getattr(self, "_enhancement_start", None)
        final_end = self._speech_end_sample
        try:
            for start, end in spans:
                self._enhancement_start, self._speech_end_sample = start, end
                self._close_acoustic_segment(ws)
        finally:
            self._enhancement_start, self._speech_end_sample = final_start, final_end

    def _valid(self, token: tuple[str, int]) -> bool:
        # Token validity is now an explicit workspace cancellation boundary.
        # ASR finalization and SenseVoice refinement do not invalidate the
        # active turn; resume/stop replaces the workspace generation.
        return self.workspace is not None and self.workspace.token == token

    async def _refinement_completed(self, ws: TurnWorkspace, result: dict) -> None:
        """Hook for the Episode controller's late semantic refinement path."""

    async def _publish_tts_prewarm(self, ws: TurnWorkspace, status: str, **payload) -> None:
        logger.info(
            "controller.tts_prewarm turn_id=%s status=%s requested_at=%s ready_at=%s",
            ws.turn_id,
            status,
            ws.timings.get("tts_prewarm_requested"),
            ws.timings.get("tts_prewarm_ready"),
        )
        if self.workspace is ws:
            await self._detail("tts.prewarm", event="tts.prewarm", status=status, **payload)
        else:
            await self._publish(event("tts.prewarm", ws.turn_id, output_generation=ws.generation,
                                       event="tts.prewarm", status=status,
                                       workspace=ws.snapshot(), **payload))

    async def _run_tts_prewarm(self, ws: TurnWorkspace) -> None:
        try:
            await self._publish_tts_prewarm(ws, "REQUESTED")
            prewarm = getattr(self.tts, "prewarm", None) if self.tts is not None else None
            if not callable(prewarm):
                ws.tts_prewarm_status = "DISABLED"
                ws.timings["tts_prewarm_status"] = ws.tts_prewarm_status
                await self._publish_tts_prewarm(ws, ws.tts_prewarm_status, reason="unsupported")
                return
            result = await call_tts_hook(prewarm, turn_id=ws.turn_id)
            if isinstance(result, dict) and result.get("status") == "READY":
                ws.timings["tts_prewarm_ready"] = time.monotonic()
                ws.tts_prewarm_status = "READY"
                ws.timings["tts_prewarm_status"] = ws.tts_prewarm_status
                await self._publish_tts_prewarm(ws, "READY")
            else:
                ws.tts_prewarm_status = "FALLBACK"
                ws.timings["tts_prewarm_status"] = ws.tts_prewarm_status
                ws.timings["tts_prewarm_fallback"] = True
                await self._publish_tts_prewarm(ws, "FALLBACK", reason=(result or {}).get("reason") if isinstance(result, dict) else None)
        except asyncio.CancelledError:
            ws.tts_prewarm_status = "CANCELLED"
            ws.timings["tts_prewarm_status"] = ws.tts_prewarm_status
            raise
        except Exception as exc:
            ws.tts_prewarm_status = "FAILED"
            ws.timings["tts_prewarm_status"] = ws.tts_prewarm_status
            ws.timings["tts_prewarm_fallback"] = True
            logger.info("controller.tts_prewarm_failed turn_id=%s error=%s", ws.turn_id, str(exc)[:300])
            await self._publish_tts_prewarm(ws, "FAILED", error=str(exc)[:300])
        finally:
            current = self._tts_prewarm_tasks.get(ws.turn_id)
            if current is asyncio.current_task():
                self._tts_prewarm_tasks.pop(ws.turn_id, None)

    def _start_tts_prewarm(self, ws: TurnWorkspace) -> None:
        if ws.tts_prewarm_started:
            return
        ws.tts_prewarm_started = True
        ws.timings.setdefault("tts_prewarm_requested", time.monotonic())
        supports_prewarm = getattr(self.tts, "supports_prewarm", None) if self.tts is not None else False
        if supports_prewarm is None:
            supports_prewarm = getattr(self.tts, "transport", None) in {"websocket", "websocket_bidi"}
        if self.tts is None or not supports_prewarm:
            ws.tts_prewarm_status = "DISABLED"
            ws.timings["tts_prewarm_status"] = ws.tts_prewarm_status
            return
        ws.tts_prewarm_status = "REQUESTED"
        task = asyncio.create_task(self._run_tts_prewarm(ws), name=f"tts-prewarm-{ws.turn_id}")
        self._tts_prewarm_tasks[ws.turn_id] = task
        self._track(task)

    def _refresh_vad_tts_prewarm(self, ws: TurnWorkspace, *, trigger: str) -> None:
        """合并正在执行的事件预热，完成后允许下一次人声边沿刷新。"""
        if not bool(getattr(getattr(self, "tts", None), "vad_prewarm", False)):
            return
        task = self._tts_prewarm_tasks.get(ws.turn_id)
        if task is not None and not task.done():
            return
        ws.tts_prewarm_started = False
        ws.timings["tts_prewarm_vad_trigger"] = trigger
        ws.timings["tts_prewarm_requested"] = time.monotonic()
        ws.timings.pop("tts_prewarm_ready", None)
        self._start_tts_prewarm(ws)

    async def _cancel_tts_prewarm(self, turn_id: str | None = None) -> None:
        tasks = []
        for key, task in list(self._tts_prewarm_tasks.items()):
            if turn_id is not None and key != turn_id:
                continue
            self._tts_prewarm_tasks.pop(key, None)
            if not task.done():
                task.cancel()
            tasks.append(task)
        # A ready warm session is no longer represented by a running task.
        # Detach it before yielding; the returned cleanup owns only that old
        # session and must not close a successor created while its socket drains.
        cleanup = None
        if self.tts is not None:
            discard = getattr(self.tts, "discard_prewarm", None)
            if callable(discard):
                cleanup = asyncio.ensure_future(call_tts_hook(discard, turn_id=turn_id))
        if not tasks and cleanup is None:
            return

        async def finish_cleanup():
            try:
                results = await asyncio.gather(*tasks, *([cleanup] if cleanup is not None else []),
                                               return_exceptions=True)
                for result in results:
                    if isinstance(result, Exception):
                        logger.warning("controller.tts_prewarm_cleanup_failed turn_id=%s error=%s", turn_id, result)
            except Exception:
                logger.warning("controller.tts_prewarm_cleanup_failed turn_id=%s", turn_id, exc_info=True)

        task = asyncio.create_task(finish_cleanup(), name=f"tts-prewarm-cleanup-{turn_id or 'all'}")
        self._tts_prewarm_cleanup.add(task)
        task.add_done_callback(self._tts_prewarm_cleanup.discard)
        self._track(task)

    def _tts_session_for_controller(self):
        """Return an output-owned session without assuming the controller type."""

        output = getattr(self, "output", None)
        return getattr(output, "_tts_session", None) if output is not None else getattr(self, "_tts_session", None)

    async def _detail(self, type_: str, **payload) -> None:
        ws = self.workspace
        if ws is None:
            return
        if type_.startswith("transcript.") and isinstance(payload.get("text"), str):
            previous = getattr(ws, "_speaker_audit_texts", {})
            text = payload["text"]
            if previous.get(type_) != text:
                revision = getattr(ws, "_speaker_audit_revision", 0)+1
                transcript_audit(ws.turn_id, type_, text, previous.get(type_, ""), revision,
                                 generation=ws.generation, settings_revision=self.speaker_policy.settings_revision,
                                 speaker_summary=dict(ws.speaker_summary))
                previous[type_] = text
                ws._speaker_audit_texts, ws._speaker_audit_revision = previous, revision
        elif type_ in {"turn.started", "turn.endpoint_candidate", "turn.committed", "turn.completed"}:
            speaker_audit(type_+"（输入时间线）", turn_id=ws.turn_id, generation=ws.generation,
                          timings=dict(ws.timings), speaker_summary=dict(ws.speaker_summary))
        if type_.startswith("transcript.") and ws.speaker_mode == "filter":
            if not self._speaker_text_visible(ws) or not str(payload.get("text") or "").strip():
                return
            published = (payload.get("text"), payload.get("source"), payload.get("revision"))
            # 两种内部流式事件映射为同一界面更新，正文相同时只发一次。
            publish_key = "transcript.live" if type_ in {"transcript.partial", "transcript.segment"} else type_
            if ws.published_transcripts.get(publish_key) == published:
                return
            ws.published_transcripts[publish_key] = published
        self.state.current.update(ws.snapshot(), turn_id=ws.turn_id, input_runtime=True)
        await self._publish(event(type_, ws.turn_id, output_generation=ws.generation,
                                  workspace=ws.snapshot(), **payload))

    def _speaker_text_visible(self, ws: TurnWorkspace) -> bool:
        """普通显示与对话提交共用准入；仅观察、关闭模式不等待声纹。"""
        if ws.speaker_mode != "filter":
            return True
        turn = self.speaker_policy.turns.get(ws.turn_id)
        if turn is not None:
            return turn.admitted
        return ws.transcript_visible or self.speaker_policy.fully_admitted(ws.turn_id)

    async def _publish_partial_transcript(self, ws: TurnWorkspace) -> None:
        """待判原文只缓存；通过后一次补齐句首，后续只发布变化后的正文。"""
        if self.workspace is not ws or not getattr(self, "_active_input", False) or not self._speaker_text_visible(ws):
            return
        if ws.speaker_mode == "filter":
            text = self.speaker_policy.admitted_text(ws.turn_id)
            if text.strip() and text != ws.published_partial_text:
                ws.published_partial_text = text
                display = self.hotwords.live_text(text, ws.token) if self.hotwords else text
                self.state.current["partial_text"] = display
                await self._detail("transcript.partial", text=display)
                await self._segment(text)
        else:
            hotwords = getattr(self, "hotwords", None)
            display = hotwords.live_text(ws.raw_partial, ws.token) if hotwords else ws.raw_partial
            self.state.current["partial_text"] = display
            await self._detail("transcript.partial", text=display)
            await self._segment(ws.raw_partial)

    async def initialize(self) -> None:
        await super().initialize()
        if self.options.smart_turn or self.audio_enhancements.emotion or self.audio_enhancements.acoustic_events:
            try:
                health = await self.analysis.health()
                self.analysis_health = health if isinstance(health, dict) else {}
                status = "READY" if all(health.get(k, {}).get("status") == "READY" for k, enabled in
                                        (("endpoint", self.options.smart_turn),) if enabled) else "DEGRADED"
            except Exception as exc:
                self.analysis_health = {
                    "endpoint": {"status": "DEGRADED", "error": str(exc) or "health unavailable"},
                    "refine": {"status": "DEGRADED", "error": str(exc) or "health unavailable"},
                }
                status = "DEGRADED"
        else:
            self.analysis_health = {}
            status = "DISABLED"
        self.state.services["analysis"] = status
        await self._state_event(TerminalState.IDLE, listening=False)

    def _analysis_meta(self, name: str, *, status: str) -> dict:
        """Return safe model metadata for the current-turn diagnostics."""

        value = self.analysis_health.get(name, {})
        meta = {"status": status}
        if isinstance(value, dict):
            for key in ("model", "model_loaded"):
                if key in value and value[key] is not None:
                    meta[key] = value[key]
            if status != "READY" and value.get("error"):
                meta["error"] = str(value["error"])
        return meta


    async def handle_frame(self, frame: AudioFrame, *, _wake_replay: bool = False) -> None:
        await self._handle_input_frame(frame, _wake_replay=_wake_replay)
        # Independent recognition can run ahead while the business loop is delayed.
        # Release its events only after the corresponding VAD/business frame has run.
        if getattr(self, "_asr_stream", None) is not None:
            self._release_observed_asr_results(frame)

    async def _handle_input_frame(self, frame: AudioFrame, *, _wake_replay: bool = False) -> None:
        if getattr(self, "_input_resetting", False):
            return
        if not hasattr(self, "_vad_generation"):
            self._vad_generation = 0
        if frame.processing_identity is not None:
            # RemoteAudioCapture receives PCM already processed on the device
            # beside its microphone and speaker.  Preserve its frame health
            # snapshot and never apply the core host's unrelated AEC again.
            processed = self._process_audio(
                frame.pcm,
                audio_processing=frame.audio_processing,
                processing_identity=frame.processing_identity,
            )
        elif getattr(getattr(self, "capture", None), "processed", False):
            self._clear_remote_audio_processing()
            snapshot = getattr(self.audio_processor, "snapshot", None)
            if callable(snapshot) and frame.audio_processing is not None:
                snapshot(frame.audio_processing)
                if self.audio_processor.enabled:
                    self.state.current.update(
                        audio_processing_status=frame.audio_processing.state,
                        audio_processing_error=frame.audio_processing.error or "",
                    )
            processed = frame.pcm
        else:
            self._clear_remote_audio_processing()
            processed = (
                await asyncio.to_thread(self._process_audio, frame.pcm, adc_at=frame.adc_at)
                if not _wake_replay and self.audio_processor is not None and self.audio_processor.enabled
                else frame.pcm
            )
        if processed != frame.pcm:
            frame = AudioFrame(
                processed, frame.start_sample, frame.captured_at, frame.clock_uncertainty_seconds,
                frame.audio_processing, frame.processing_identity, frame.discontinuity_before,
                frame.adc_at,
            )
        if getattr(self, "_input_resetting", False):
            return  # 原生音频处理等待期间可能开始重置。
        if not _wake_replay and not frame.discontinuity_before and await self._buffer_wake_frame(frame):
            return
        expected_start_sample = self._last_frame.end_sample if self._last_frame else None
        if self._asr_queue_overflow:
            await self._recover_input_continuity(
                frame,
                reason="asr_queue_overflow",
                expected_start_sample=expected_start_sample,
            )
            return
        if frame.discontinuity_before or (expected_start_sample is not None and frame.start_sample != expected_start_sample):
            await self._recover_input_continuity(
                frame,
                reason="capture_gap",
                expected_start_sample=expected_start_sample,
            )
            return
        always_on = bool(getattr(self, "wake_always_on", False))
        if always_on:
            if self.state.input_owner == "kws":
                recent = getattr(self, "_kws_recent", None)
                if recent is None:
                    recent = self._kws_recent = deque()  # 保留检测线程落后期间的连续音频。
                if recent and recent[-1].end_sample != frame.start_sample:
                    self.kws.reset()
                    recent.clear()
                    logger.warning("controller.kws_capture_gap start_sample=%s", frame.start_sample)
                recent.append(frame)
                while recent and frame.end_sample - recent[0].start_sample > 16000 * 8:
                    recent.popleft()
                if getattr(self, "speaker_sensor", None) is not None:
                    self.speaker_sensor.submit_frame(
                        frame.pcm, start_sample=frame.start_sample, speech=None,
                    )
                if self.kws is None or self.kws.error is not None or not self.kws.running:
                    await self._fail_kws_closed(
                        self.kws.error if self.kws is not None and self.kws.error else "KWS worker unavailable"
                    )
                    return
                self.kws.submit(KwsAudioFrame(
                    pcm=frame.pcm,
                    start_sample=frame.start_sample,
                    end_sample=frame.end_sample,
                    captured_at=frame.captured_at,
                ))
                detection = self.kws.poll()
                if detection is not None:
                    await self._activate_kws_detection(detection)
                return
            if self.state.input_owner != "asr":
                return
        self._last_frame = frame
        self._recent.append(frame)
        recent_ms = max(4000 if getattr(self, "owner_only_barge_in", False) else 1200, self.wake_preroll_ms)
        if self.barge_in_gate.candidate_started_at is not None:
            # Paused near-voice accumulation may last longer than the ordinary
            # pre-roll.  Retain that candidate's beginning within the existing
            # maximum-turn budget, rather than silently trimming its first words.
            recent_ms = max(recent_ms, min(62000, self.options.max_turn_ms + 1200))
        while self._recent and frame.end_sample - self._recent[0].start_sample > recent_ms * 16:
            self._recent.popleft()
        # KWS has its own native decoder thread.  The controller only hands it
        # PCM while there is no active user turn; decoder work cannot stall
        # VAD, ASR queueing, or the asyncio event loop.
        if (self.workspace is None and self.wake_enabled and not always_on
                and self.kws is not None):
            self.kws.submit(KwsAudioFrame(
                pcm=frame.pcm,
                start_sample=frame.start_sample,
                end_sample=frame.end_sample,
                captured_at=frame.captured_at,
            ))
        if self._vad_origin is None:
            self._vad_origin = frame.start_sample
        if self._reset_vad_pending:
            await asyncio.to_thread(self.vad.reset)
            self._reset_vad_pending = False
        generation = self._vad_generation
        activity = await asyncio.to_thread(self.vad.feed, frame.pcm)
        if generation != self._vad_generation or getattr(self, "_input_resetting", False) or not getattr(getattr(self, "state", None), "listening", True):
            return  # Turn was cancelled while native VAD was running.
        closed_spans, had_start, had_end = self._consume_vad_boundaries(activity)
        if getattr(activity, "is_speech", activity.speech_started):
            quiet_ms = max(200, getattr(self.vad, "end_silence_ms", None) or 0)
            self._observation_speech_until = time.monotonic() + quiet_ms / 1000
        elif activity.speech_ended:
            self._observation_speech_until = 0.
        if had_start:
            if not self._active_input:
                self._prime_asr_stream(self._speech_start_sample
                                       if self._speech_start_sample is not None else self._vad_batch_start_sample)
            self._tts_hold_vad_reset_generation = None
            self._observation_boundary = None
            self._observation_idle = False
            # A resumed VAD speech interval invalidates both the pending
            # playback fallback and any endpoint result for the prior pause.
            self._cancel_tts_hold_fallback()
            stale_task = self._endpoint_task
            self._endpoint_task = None
            if stale_task is not None:
                stale_task.cancel()
        if had_end and not activity.is_speech:
            # VAD（语音活动检测）已包含自身的静默判定窗口；2 秒从此事件开始。
            self._start_tts_hold_fallback()
        if getattr(self, "speaker_sensor", None) is not None:
            output = getattr(self,"output",None)
            handle = getattr(output,"handle",None)
            playing = bool(getattr(getattr(handle,"workspace",None),"playback_started",False)
                           and getattr(output,"active",False))
            speech = bool(activity.is_speech)
            if playing:
                speech = speech and self._barge_in_protected_available() and self._near_voice_activity() is True
            self.speaker_sensor.submit_frame(
                frame.pcm, start_sample=frame.start_sample, speech=speech,
            )
        if self.workspace is not None and self._active_input and (had_start or had_end):
            self._refresh_vad_tts_prewarm(self.workspace, trigger="vad_start" if activity.is_speech else "vad_end")

        # Preserve contiguous PCM for an existing turn *before* protected
        # barge-in may deliberately return ``None`` below.  Previously, a
        # speaker/AEC-rejected frame was omitted from ``ws.audio`` while
        # ``_last_frame`` correctly advanced.  When TTS completed and the
        # next frame was accepted, CurrentTurnAudioBuffer quite rightly saw
        # a one-block hole and raised ``audio capture gap``.  The rejected
        # frame remains excluded from user-turn semantics; this only keeps
        # the bounded source buffer sample-contiguous.
        workspace_before_activity = self.workspace
        if workspace_before_activity is not None:
            workspace_before_activity.audio.append(frame)
            if self._active_input:
                self._queue_asr(AudioChunk(self._sub_id, frame.pcm))

        activity = await self._observe_activity(activity, frame)
        self._restore_tts_hold_after_vad_reset()
        if activity is None or getattr(self, "_input_resetting", False):
            return
        self._perception_frame(frame, activity)
        ws = self.workspace
        if ws is None:
            if self.wake_enabled and not always_on:
                if self.kws is None or self.kws.error is not None:
                    self.state.set_service("kws", "ERROR")
                    await self._error("KWS_WORKER_FAILED", self.kws.error if self.kws else "KWS worker unavailable", recoverable=True)
                    return
                detected = self.kws.poll()
                if detected is None:
                    return
                # A detection is a hard boundary: no queued suffix from the
                # wake phrase may trigger a second turn after this one ends.
                self.kws.reset()
            elif not (activity.speech_started or activity.is_speech):
                return
            await self._new_turn(frame)
            ws = self.workspace
        elif ws is not workspace_before_activity:
            # ``_observe_activity`` can await Agent work which finalizes an
            # old turn or resumes/replaces it.  A replacement workspace did
            # not exist at the continuity append above, so give it the frame
            # exactly once after returning from that await boundary.
            ws.audio.append(frame)
            if self._active_input:
                self._queue_asr(AudioChunk(self._sub_id, frame.pcm))


        if not self._active_input:
            if had_start:
                self._resume_started = (self._speech_start_sample if activity.is_speech
                                        else self._vad_batch_start_sample)
            near_voice = self._near_voice_activity()
            protected_available = self._barge_in_protected_available()
            decision = self._feed_barge_in_gate(
                activity,
                frame,
                near_voice=near_voice,
                protected_available=protected_available,
            )
            if activity.speech_started or decision.confirmed:
                logger.info(
                    "controller.barge_in_gate turn_id=%s vad_speech=%s near_voice=%s protected=%s "
                    "candidate=%s confirmed=%s duration_ms=%d reason=%s",
                    ws.turn_id,
                    bool(activity.is_speech),
                    near_voice,
                    protected_available,
                    decision.candidate,
                    decision.confirmed,
                    decision.duration_ms,
                    decision.reason,
                )
            valid_resume = self._resume_started is not None and (
                (frame.end_sample if activity.is_speech else self._speech_end_sample or self._resume_started) - self._resume_started
            ) >= self.vad_min_speech_ms * 16
            if valid_resume:
                # A user continuation before the first output sample is the
                # existing same-turn revision path.  It must remain usable
                # when AEC is degraded because there is no assistant audio to
                # confuse the microphone.  Once output has started, only the
                # protected gate may interrupt it; a hard-closed turn is the
                # one deterministic exception used to start the next turn.
                has_started = ws.playback_started or bool(
                    self.player is not None
                    and getattr(self.player, "has_started", lambda _key: False)(ws.playback_key)
                )
                hard_boundary = ws.hard_closed or frame.captured_at - ws.started_at >= self.options.max_turn_ms / 1000
                if not has_started and not hard_boundary:
                    await self._resume(frame)
                    if had_end:
                        self._close_vad_spans(ws, closed_spans)
                elif decision.confirmed or hard_boundary:
                    if hard_boundary:
                        ws.hard_closed = True  # 冻结等待期间越过最长时限，也属于不可撤销的轮次边界。
                    # Invalidate the old generation before publishing the
                    # interruption state so a concurrent LLM delta cannot
                    # enqueue stale TTS between the snapshot and cancellation.
                    self.turns.invalidate()
                    output = getattr(self, "output", None)
                    if output is not None:
                        output.request_cancel_all("interrupted")
                        snapshot = None  # The output owner settles its own captured device receipt.
                    else:
                        snapshot = await self._confirmed_stop_snapshot(ws.playback_key)
                    split = self._resume_started if ws.hard_closed else None
                    await self._state_event(TerminalState.INTERRUPTING, listening=True, turn_id=ws.turn_id)
                    await self._record_interruption(
                        ws.turn_id,
                        snapshot,
                        speech_onset_at=self.barge_in_gate.candidate_started_at,
                        interrupt_confirmed_at=frame.captured_at,
                    )
                    await self._cancel_turn(reason="interrupted", snapshot=snapshot)
                    if split is not None:
                        self._recent = deque(replace(f, pcm=f.pcm[max(0, split - f.start_sample) * 2:], start_sample=max(split, f.start_sample))
                                             for f in self._recent if f.end_sample > split)
                    await self._new_turn(frame)
                self._resume_started = None
            elif had_end and not activity.is_speech:
                self._resume_started = None
            return

        if had_end:
            self._close_vad_spans(ws, closed_spans)
            await self._segment(ws.raw_partial, pause=True)
        elapsed_ms = (frame.captured_at - ws.started_at) * 1000
        if elapsed_ms >= self.options.max_turn_ms:
            ws.hard_closed = True
            await self._freeze("max_duration", frame)
            return
        if activity.is_speech or self._speech_start_sample is not None or self._speech_end_sample is None:
            return
        silence_ms = max(0, (frame.end_sample - self._speech_end_sample) / 16)
        if had_end:
            ws.timings["last_speech"] = frame.captured_at - silence_ms / 1000
        if not self.options.smart_turn:
            if had_end:
                await self._freeze("vad_end", frame)
        elif silence_ms >= self.options.hard_silence_ms:
            await self._freeze("hard_silence", frame)
        elif had_end:
            self._endpoint_task = asyncio.create_task(self._endpoint(ws, frame, ws.audio.tail()))
            self._track(self._endpoint_task)

    async def _new_turn(self, frame: AudioFrame) -> None:
        self._ensure_speaker_policy()
        if not self.speaker_policy.activation_id:
            self.speaker_policy.activate("system") # 恢复或重置后的输入不重新授予初始放行。
        turn_id = self.turns.begin()
        self._speaker_turn_start_sample = (
            self._speech_start_sample if self._speech_start_sample is not None else
            getattr(self, "_vad_batch_start_sample", None)
        )
        if self._speaker_turn_start_sample is None:
            self._speaker_turn_start_sample = frame.start_sample
        self.state.clear_current()
        self.conversation.begin_turn(turn_id)
        self.workspace = ws = TurnWorkspace(
            turn_id,
            started_at=frame.captured_at - max(0, frame.end_sample-self._speaker_turn_start_sample)/16000,
            speaker_mode=self.speaker_mode,
        )
        if self.speaker_router is not None:
            self.speaker_router.reset(turn_id=turn_id, generation=ws.generation)
        self._prime_speaker_turn_audio(ws, frame)
        ws.timings["turn_started"] = ws.started_at
        ws.response_turn = self.state.response_latency.begin(turn_id)
        self._turn_timings[turn_id] = ws.timings
        if len(self._turn_timings) > 64:
            self._turn_timings.pop(next(iter(self._turn_timings)), None)
        self._begin_tool_scope(turn_id)
        ws.audio = CurrentTurnAudioBuffer(min(62000, self.options.max_turn_ms + max(1200, self.wake_preroll_ms)) * 16)
        for previous in self._recent:
            ws.audio.append(previous)
        if self._speech_start_sample is not None:
            ws.started_at = frame.captured_at - max(0, frame.end_sample - self._speech_start_sample) / 16000
        self.segmenter = TranscriptSegmenter(self.options.min_segment_chars, self.options.max_segment_chars)
        if getattr(self, "hotwords", None) is not None:
            self.hotwords._turn(ws.token)  # 发言开始固定词表，不受中途保存影响。
            self.segmenter.store.boundary_adjuster = lambda text, limit: self.hotwords.protect_boundary(text, limit, ws.token, self.options.min_segment_chars)
        self._active_input = True
        if bool(getattr(self.tts, "vad_prewarm", False)):
            self._start_tts_prewarm(ws)
        self.barge_in_gate.reset()
        self._turn_cancel = asyncio.Event()
        self._sub_parts.clear()
        self._sub_origins.clear()
        self._sub_sequences.clear()
        self._sub_generations.clear()
        self._sub_finals.clear()
        self._new_sub(bytes(ws.audio.pcm))
        for name, details in self.analysis_health.items():
            if isinstance(details, dict):
                ws.analysis[name] = dict(details)
        # busy（有效输出事务忙碌）或 playback_hold_active（播放前被动暂停）
        # 均表示输出仍拥有许可与音频队列；只有明确取消或打断才停止该输出。
        output = getattr(self, "output", None)
        owns_playback = bool(getattr(output, "busy", False) or getattr(output, "playback_hold_active", False))
        wake = getattr(self, "_wake_preparation", None)
        owns_playback = owns_playback or bool(wake is not None and not wake.cue_done.is_set())
        # Episode output owns its device keys and their stop receipts.  Starting
        # input must neither stop that scope nor probe an unrelated stale key.
        if self.player and output is None and not owns_playback:
            stop = getattr(self.player, "stop_and_snapshot_confirmed", None)
            if callable(stop):
                await stop(None)
            else:
                self.player.block()
        await self._detail("turn.started")
        await self._state_event(TerminalState.LISTENING, listening=True, turn_id=turn_id)

    def _prime_speaker_turn_audio(self, ws: TurnWorkspace, frame: AudioFrame) -> None:
        """只登记逻辑轮次；首段音频由既有采集工作区保留。"""
        if ws.speaker_mode != "off" or getattr(self, "owner_only_barge_in", False):
            self._ensure_speaker_policy()
            turn = self.speaker_policy.begin_turn(ws.turn_id,
                start_sample=self._speaker_turn_start_sample if self._speaker_turn_start_sample is not None else frame.start_sample,
                generation=ws.generation, started_at=ws.started_at, filtering=ws.speaker_mode == "filter")
            ws.admission_phase = turn.phase

    def observation_audio_admission(self) -> bool | None:
        """返回是否可使用空闲主路；None（当前也暂缓派发离线程序音）。"""
        if (not self.state.listening or self.state.input_owner != "asr"
                or not self._asr_queue.empty() or self._asr_queue_overflow
                or getattr(self, "_input_resetting", False)):
            return None
        return bool(self._observation_idle and not self._active_input and self._speech_start_sample is None
                    and time.monotonic() >= self._observation_speech_until)

    def _new_sub(self, pcm: bytes) -> None:
        self._observation_boundary = None
        self._observation_idle = False
        self._ensure_speaker_policy()
        self._sub_sequence += 1
        self._sub_id = f"{self.workspace.turn_id}/asr/{self._sub_sequence}"
        self._sub_parts[self._sub_id] = ""
        self._sub_finals[self._sub_id] = asyncio.Event()
        end = self._last_frame.end_sample if self._last_frame else len(pcm) // 2
        self._sub_origins[self._sub_id] = max(0, end - len(pcm) // 2)
        self._sub_sequences[self._sub_id] = self._sub_sequence
        self._sub_generations[self._sub_id] = self.workspace.generation
        start = self._speaker_turn_start_sample
        if start is None:
            start = self._sub_origins[self._sub_id]
        claimed = self._claim_asr_stream(self._sub_id, start)
        self._register_enhancement_stream()
        if not claimed:
            self._queue_asr(AudioChunk(self._sub_id, pcm))
        self._refresh_vad_tts_prewarm(self.workspace, trigger="asr_start")

    def _stop_generation(self) -> list[asyncio.Task]:
        stopped: list[asyncio.Task] = []
        for task in (self._completion_task, self._refine_task, self._endpoint_task):
            if task and task is not asyncio.current_task() and not task.done():
                task.cancel()
                stopped.append(task)
                self._track(task)
        self._completion_task = self._refine_task = self._endpoint_task = None
        if self._turn_cancel:
            self._turn_cancel.set()
        return stopped

    async def _resume(self, frame: AudioFrame) -> None:
        ws = self.workspace
        self._ensure_speaker_policy()
        self.speaker_policy.resume_turn(ws.turn_id)
        self._speaker_turn_start_sample = (
            self._speech_start_sample if self._speech_start_sample is not None else frame.start_sample
        )
        # A same-turn continuation used to clear the frozen answer here even
        # when the Episode output had already atomically held it before the
        # first real PCM callback. That discarded a valid text/TTS candidate
        # and left its provider stream behind a closed player gate. Preserve
        # the held queue; explicit barge-in/lifecycle cancellation still uses
        # the stop-and-snapshot path when no passive hold is active.
        output = getattr(self, "output", None)
        if output is None:
            await self._confirmed_stop_snapshot(ws.playback_key)
        self._capture_refinement_admission(ws)
        ws.resume()
        # A resumed same-turn segment is a new semantic speech segment.  Pick
        # up a mode change made while the previous segment was finalizing, but
        # keep the old segment's captured mode for its already-running gate.
        ws.speaker_mode = self.speaker_mode
        if self.speaker_router is not None:
            # A resumed turn keeps its public turn_id but starts a new
            # speaker generation.  Any late embedding from the previous
            # generation must therefore be rejected just like a stale ASR or
            # refinement callback.
            self.speaker_router.reset(turn_id=ws.turn_id, generation=ws.generation)
        self._prime_speaker_turn_audio(ws, frame)
        self._stop_generation()
        # A continuation is a new generation of the same turn.  Tool cache
        # entries and visible tool states from the interrupted generation must
        # not be reused or reported as if they belonged to the new input.
        for sub_id in tuple(getattr(self, "_asr_claims", {})):
            if self._sub_generations.get(sub_id) != ws.generation:
                self._queue_asr(sub_id)
        self._reset_tool_scope(ws.turn_id)
        ws.tools.clear()
        ws.paraformer_final = ""
        ws._refinement_input_finished = False
        ws.analysis = {
            name: dict(details)
            for name, details in self.analysis_health.items()
            if isinstance(details, dict)
        }
        self._turn_cancel = asyncio.Event()
        self._active_input = True
        keep_timings = {"turn_started", "short_reply_in_window", "first_segment", "asr_first_text"}
        keep_timings.update(k for k in ws.timings if k.startswith("speaker_"))
        keep_timings.update(k for k in ws.timings if k.startswith("tts_prewarm"))
        ws.timings = {k: v for k, v in ws.timings.items() if k in keep_timings}
        self._turn_timings[ws.turn_id] = ws.timings
        self.state.current.update(
            final_text="", assistant_text="", tts_text="", tts_status="IDLE",
            audio_buffer_ms=0, tts_returned_ms=0, tts_played_ms=0,
            tts_output_estimated_ms=0, tts_remaining_ms=0,
            delivery={},
        )
        self.barge_in_gate.reset()
        # New ASR cache for the resumed subsegment; earlier final callbacks still
        # update their own part and cannot overwrite the resumed part.
        seed = b"".join(f.pcm for f in self._recent if f.end_sample > (self._resume_started or frame.start_sample))
        self._new_sub(seed)
        await self._detail("turn.resumed")
        await self._state_event(TerminalState.LISTENING, listening=True, turn_id=ws.turn_id)

    async def _endpoint(self, ws: TurnWorkspace, frame: AudioFrame, audio: bytes) -> None:
        token = ws.token
        task = asyncio.current_task()
        # Start native inference before publishing the candidate event; Agent
        # scheduling must not delay the endpoint check.
        analysis_task = asyncio.create_task(self.analysis.analyze(
            "endpoint", audio, *token, self.options.smart_timeout_ms,
        ))
        try:
            await self._detail("turn.endpoint_candidate", audio_end_sample=frame.end_sample)
            reply = await analysis_task
            if task is not self._endpoint_task or not self._valid(token) or not self._active_input:
                return
            result = reply["result"]
            ws.analysis["endpoint"] = {**result, "status": "READY"}
            ws.timings["smart_turn_ms"] = reply["elapsed_ms"]
            await self._detail("turn.semantic_state", **result)
            if result["probability"] >= self.options.threshold and task is self._endpoint_task:
                self._release_tts_hold("smart_turn")
                await self._freeze("smart_turn", self._last_frame)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if task is self._endpoint_task and self._valid(token):
                ws.analysis["endpoint"] = {"status": "DEGRADED", "error": str(exc) or "timeout"}
                await self._detail("turn.semantic_state", **ws.analysis["endpoint"])
        finally:
            if not analysis_task.done():
                analysis_task.cancel()
            await asyncio.gather(analysis_task, return_exceptions=True)

    async def _freeze(self, reason: str, frame: AudioFrame) -> None:
        if not self._active_input:
            return
        ws = self.workspace
        if (reason in {"vad_end", "hard_silence", "smart_turn"}
                and self._speech_start_sample is None
                and self._speech_end_sample is not None
                and not getattr(self, "_vad_speech_active", False)):
            # Finalization on known silence is an explicit playback release
            # boundary even if an earlier VAD edge did not arm the timer.
            self._release_tts_hold(reason)
        self._active_input = False
        ws._refinement_input_finished = True
        self._schedule_segment_refinements(ws)
        token = ws.freeze()
        if ws.hard_closed and self._speech_start_sample is not None:
            self._resume_started = frame.end_sample
        # 原有正式收尾包括语义判定、最长轮次及现有停顿兜底；单独的声学闭段不开放主路。
        self._observation_boundary = self._sub_id
        self._queue_asr(AudioChunk(self._sub_id, b"", is_final=True))
        ws.timings["endpoint_accepted"] = time.monotonic()
        if "last_speech" not in ws.timings or (reason == "max_duration" and self._speech_start_sample is not None):
            ws.timings["last_speech"] = frame.captured_at
        self._ensure_speaker_policy()
        self.speaker_policy.boundary(ws.turn_id, at=ws.timings["last_speech"], reason=reason)
        await self._detail("turn.finalizing", reason=reason)
        await self._state_event(TerminalState.FINALIZING, listening=True, turn_id=ws.turn_id)
        self._completion_task = asyncio.create_task(self._complete(ws, token, self._sub_id, self._refine_task))
        self._track(self._completion_task)

    async def _complete(self, ws, token, sub_id, refinement) -> None:
        try:
            try:
                await asyncio.wait_for(self._sub_finals[sub_id].wait(), 1.6)
            except asyncio.TimeoutError:
                await self._error("ASR_FINAL_TIMEOUT", "ASR final 超时，已结束本轮输入。", recoverable=True, turn_id=ws.turn_id)
                if self._valid(token):
                    await self._cancel_turn(reason="stopped", record=True)
                return
            if not self._valid(token):
                return
            ws.paraformer_final = "".join(self._sub_parts.values()).strip()
            # Paraformer is the first-class finalized input.  SenseVoice may
            # still be running and must not delay the Agent decision.
            ws.final_text = ws.paraformer_final
            if self.wake_enabled:
                ws.final_text = strip_wake_prefix(ws.final_text, self.wake_keywords)
            if getattr(self, "hotwords", None) is not None and ws.speaker_mode != "filter":
                ws.raw_final_text = ws.final_text
                final_sentences = self.segmenter.store.feed(ws.paraformer_final, final=True)
                raw_rows = final_sentences["sentences"] if final_sentences else [row.snapshot() for row in self.segmenter.store.sentences]
                correction = await self.hotwords.finalized(ws.final_text, ws.token)
                if not self._valid(token):
                    return
                ws.segments = self.hotwords.final_sentences(raw_rows, ws.paraformer_final, correction, ws.token)
                ws.final_text = correction["text"]
                ws.hotword_final = correction
            # 已完成的片段精修保留在原工作区；最终确认只提交主识别原稿。
            if not ws.refinement_available:
                ws.refined_text = ""
            valid_samples = self._speech_samples + (max(0, self._last_frame.end_sample - self._speech_start_sample) if self._speech_start_sample is not None else 0)
            if valid_samples < self.vad_min_speech_ms * 16:
                ws.final_text = ""
            ws.committed = True
            ws.timings["commit"] = time.monotonic()
            if "asr_final" in ws.timings:
                ws.timings["asr_final_to_commit_ms"] = round((ws.timings["commit"] - ws.timings["asr_final"]) * 1000)
            self.state.current.update(final_text=ws.final_text if self._speaker_text_visible(ws) else "", partial_text="")
            await self._detail("transcript.final", text=ws.final_text, source="paraformer")
            await self._detail("turn.committed")
            # EpisodeController retires the audio workspace as soon as the
            # primary input is committed.  Detach the refinement task first
            # so that normal turn cleanup does not cancel this late result.
            if self._refine_task is refinement:
                self._refine_task = None
            if await self._input_committed(ws, token):
                return
            if not ws.final_text:
                await self._finish_v2(ws, "")
                return
            raise RuntimeError("识别输入未由会话控制器接管，无法完成本轮输入。")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._valid(token):
                await self._error("TURN_FAILED", str(exc), recoverable=True, turn_id=ws.turn_id)
                await self._finish_v2(ws, ws.staged_response)

    async def _on_asr_result(self, message: dict) -> None:
        if "stream_id" in message and message.get("type") in {"asr.partial", "asr.final"}:
            current = getattr(self, "_asr_stream", None)
            if (current is not None and current["stream_id"] == message["stream_id"]
                    and self._continuous_result_matches(message)):
                self._asr_result_backlog.append(message)
                self._schedule_asr_results()
            return
        await self._apply_asr_result(message)

    async def _apply_asr_result(self, message: dict) -> None:
        if await self._enhancement_result(message):
            return
        sub_id, text = message.get("turn_id"), message.get("text")
        if "stream_id" in message:
            current = getattr(self, "_asr_stream", None)
            if current is None or current["stream_id"] != message["stream_id"]:
                return
            if message.get("type") == "error" and sub_id is not None:
                if (not self._continuous_result_matches(message) or self.workspace is None
                        or self._sub_generations.get(sub_id) != self.workspace.generation):
                    return
            elif message.get("type") != "error":
                if not self._continuous_result_matches(message):
                    return
                if message.get("type") == "asr.partial" and not self._active_input:
                    return
        if message.get("type") == "error":
            if sub_id is None or sub_id in self._sub_parts:
                await self._cancel_turn(reason="failed", record=False)
                code = str(message.get("code") or "ASR_WORKER_ERROR")
                if (code in {"ASR_WORKER_DISCONNECTED", "ASR_STREAM_DISCONNECTED",
                             "ASR_STREAM_DISCONTINUITY"}
                        or ("stream_id" in message and sub_id is None)):
                    await self._handle_asr_disconnect()
                await self._error(code, str(message.get("message")), recoverable=True)
                await self._state_event(TerminalState.IDLE, listening=self.state.listening)
            return
        if sub_id not in self._sub_parts or not isinstance(text, str) or self.workspace is None:
            return
        ws = self.workspace
        token = ws.token
        spans = message.get("segments")
        self._ensure_speaker_policy()
        if self._sub_generations.get(sub_id,ws.generation) != ws.generation:
            if message.get("type") == "asr.final":
                self._sub_finals[sub_id].set()
            return  # 跨输入代次的迟到正文不能增加当前身份证据或文本授权。
        if not isinstance(spans, list):
            old = self._sub_parts[sub_id]
            delta = text[len(old):] if text.startswith(old) else ""
            spans = [{"revision": len(text), "text_delta": delta, "audio_start_sample": 0,
                      "audio_end_sample": max(0, (self._last_frame.end_sample if self._last_frame else 0)-self._sub_origins.get(sub_id, 0))}]
        origin = self._sub_origins.get(sub_id, 0)
        for span in spans:
            if not isinstance(span, dict): continue
            self.speaker_policy.ingest(turn_id=ws.turn_id, generation=ws.generation,
                revision=int(span.get("revision", 0)) + self._sub_sequences.get(sub_id, 0) * 1000000,
                start=origin+int(span.get("audio_start_sample", 0)),
                end=origin+int(span.get("audio_end_sample", 0)),
                text=str(span.get("text_delta", "")), bypass=ws.speaker_mode != "filter")
        flush = getattr(self, "_flush_speaker_admissions", None)
        self._sub_parts[sub_id] = text if message.get("type") == "asr.final" else text or self._sub_parts[sub_id]
        if ws.speaker_mode == "filter" and ws.turn_id in self.speaker_policy.turns:
            self.speaker_policy.set_turn_text(ws.turn_id, "".join(self._sub_parts.values()), generation=ws.generation)
        if callable(flush): await flush()
        if self.workspace is not ws or ws.token != token or sub_id not in self._sub_parts:
            return
        stream = self._enhancement_streams.get(sub_id)
        if stream is not None:
            stream["text"] = self._sub_parts[sub_id]
        ws = self.workspace
        if text and text.strip():
            wake = getattr(self, "_wake_preparation", None)
            if wake is not None and not wake.prewarm_released and wake.source_id != ws.turn_id:
                wake.prewarm_released = True
                await self._cancel_tts_prewarm(wake.source_id)
                if self.workspace is not ws or ws.token != token:
                    return  # 预热清理期间发生输入取消，不为旧回合重启任务。
            ws.timings.setdefault("asr_first_text", time.monotonic())
            # The first non-empty local ASR result is the earliest reliable
            # signal that this turn may need an answer.  Start the Bidi
            # handshake in the background; it must never sit on the ASR/VAD
            # capture path or wait for endpoint/final/LLM work.
            self._start_tts_prewarm(ws)
        ws.raw_partial = "".join(self._sub_parts.values())
        if message.get("type") == "asr.final":
            ws.timings.setdefault("asr_final", time.monotonic())
            self._sub_finals[sub_id].set()
            if sub_id == getattr(self, "_observation_boundary", None):
                self._observation_boundary = None
                self._observation_idle = True
        if self._active_input:
            await self._publish_partial_transcript(ws)
        await self._latency(ws)

    async def _segment(self, text: str, *, pause: bool = False) -> None:
        ws = self.workspace
        if ws is None or (ws.speaker_mode == "filter" and not self._speaker_text_visible(ws)):
            return
        result = self.segmenter.feed(text, pause=pause)
        if result is None or ws is None:
            return
        if ws.speaker_mode == "filter":
            admitted = self.speaker_policy.admitted_text(ws.turn_id)
            if not admitted.strip():
                return
            # text（过滤后正文）保持分段结果契约，热词修订只能读取已准入内容。
            result = {"text": admitted, "new_segment": "",
                      "segments": [admitted] if admitted else [],
                      "sentences": [{"text": admitted}] if admitted else [], "changed_ids": []}
        if getattr(self, "hotwords", None) is not None:
            token = ws.token
            result["sentences"] = await self.hotwords.sentences(list(result["sentences"]), token)
            if self.workspace is not ws or ws.token != token:
                return
            result["segments"] = [row["text"] for row in result["sentences"]]
            result["raw_text"] = result["text"]
            result["text"] = self.hotwords.live_text(result["raw_text"], token)
            result["new_segment"] = "".join(row["text"] for row in result["sentences"] if row.get("sentence_id") in result["changed_ids"])
        ws.segments = list(result.get("sentences") or [{"text": s} for s in result["segments"]])
        self.state.current["partial_text"] = result["text"]
        ws.timings.setdefault("first_segment", time.monotonic())
        await self._detail("transcript.segment", **result)

    def _on_playback_started(self, key: str) -> None:
        ws = self.workspace
        if ws is None or key != ws.playback_key or not ws.committed:
            return
        # Callback sets the boundary immediately, before the loop publishes it.
        ws.playback_started = True
        ws.timings.setdefault("playback", time.monotonic())
        if self._loop and not self._loop.is_closed():
            async def publish():
                if self.workspace is ws and key == ws.playback_key:
                    await self._state_event(TerminalState.SPEAKING, listening=True, turn_id=ws.turn_id)
                    await self._latency(ws)
            self._loop.call_soon_threadsafe(lambda: self._track(asyncio.create_task(publish())))

    async def _latency(self, ws, *, complete=False):
        if self.workspace is not ws:
            return
        t = ws.timings
        def delta(end, start):
            a, b = t.get(end), ws.started_at if start == "start" else t.get(start)
            return max(0, round((a - b) * 1000)) if a is not None and b is not None else None
        values = {
            "wake_detection_ms": None, "asr_first_text_ms": delta("asr_first_text", "start"),
            "speech_end_confirmation_ms": delta("endpoint_accepted", "last_speech"),
            "asr_final_to_commit_ms": delta("commit", "asr_final"),
            "speaker_wait_ms": delta("speaker_admitted", "turn_started"),
            "speaker_inference_ms": delta("speaker_inference_completed", "speaker_inference_started"),
            "llm_first_token_ms": delta("first_token", "llm_request"),
            "llm_request_to_first_tts_text_ms": delta("first_tts_text", "llm_request"),
            "tts_text_to_first_audio_ms": delta("first_audio", "first_tts_text"),
            "first_audio_to_playback_ms": delta("playback", "first_audio"),
            "speech_end_to_playback_ms": delta("playback", "last_speech"), "turn_total_ms": delta("completed", "start"),
            "first_segment_ms": delta("first_segment", "start"),
            "smart_turn_ms": t.get("smart_turn_ms"), "sensevoice_refine_ms": t.get("sensevoice_refine_ms"),
            "paraformer_refine_ms": t.get("paraformer_refine_ms"),  # 离线片段精修耗时。
            "commit_to_final_llm_ms": delta("llm_request", "commit"),
            "refine_duration_ms": t.get("paraformer_refine_ms", t.get("sensevoice_refine_ms")),
            "refine_to_redecision_ms": delta("refinement_redecision_started", "refinement_completed"),
            "agent_request_to_speak_ms": delta("speak_requested", "llm_request"),
            "tts_prewarm_requested_ms": delta("tts_prewarm_requested", "start"),
            "tts_prewarm_ready_ms": delta("tts_prewarm_ready", "tts_prewarm_requested"),
            "tts_checkout_ms": delta("tts_prewarm_checkout", "tts_prewarm_requested"),
            "tts_cold_start_ms": delta("tts_session_ready", "tts_session_start")
            if not t.get("tts_prewarm_used") else None,
            "speech_end_to_first_pcm_ms": delta("first_pcm_submitted", "last_speech"),
            "first_pcm_to_player_submit_ms": delta("first_pcm_submitted", "first_audio"),
            "replacement_count": int(t.get("replacement_count", 0) or 0),
        }
        self.state.latency = {"complete": complete, "values": values}
        # 这些值原本只随 WebSocket 事件发往界面；落一行 INFO 才能事后从日志复盘本地 TTS 时序。
        logger.info(
            "controller.turn_latency turn_id=%s complete=%s values=%s",
            ws.turn_id, complete,
            json.dumps(values, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
        )
        monitor = self.state.response_latency
        update = monitor.take_update() if monitor.recognized(ws.turn_id, t) else {}
        await self._detail("latency.snapshot", complete=complete, values=values, **update)

    async def _finish_v2(self, ws, response):
        if self.workspace is not ws:
            return
        delivery = {
            "status": "full" if response else "none",
            "termination": "completed",
            "heard_text": response,
            "uncertain_text": "",
            "unheard_text": "",
            "precision": "complete",
        }
        if self.player is not None:
            progress_reader = getattr(self.player, "progress", None)
            if callable(progress_reader):
                progress = progress_reader(ws.playback_key)
                delivery["played_ms"] = int(progress.get("output_estimated_ms", progress.get("played_ms", 0)) or 0)
                delivery["callback_played_ms"] = int(progress.get("played_ms", 0) or 0)
                delivery["output_tail_estimated_ms"] = max(
                    0,
                    delivery["callback_played_ms"] - delivery["played_ms"],
                )
                delivery["playback_precision"] = "device_time" if progress.get("device_output_time") is not None else "callback"
        if self.state.current.get("tts_status") == "DEGRADED":
            snapshot = await self._confirmed_stop_snapshot(ws.playback_key)
            resolver = self._delivery_resolvers.get(ws.turn_id)
            if self._last_playback_stop_unknown:
                delivery = {
                    "status": "unknown",
                    "heard_text": "",
                    "uncertain_text": response,
                    "unheard_text": "",
                    "precision": "unknown",
                    "played_ms": 0,
                    "reason": "playback_stop_unconfirmed",
                }
            elif resolver is not None:
                delivery = resolver.resolve(snapshot or {"started": False}, response)
            else:
                delivery = {
                    "status": "unknown",
                    "heard_text": "",
                    "uncertain_text": response,
                    "unheard_text": "",
                    "precision": "unknown",
                    "played_ms": snapshot.output_estimated_ms if snapshot else 0,
                }
            delivery["termination"] = "failed"
            self._add_playback_delivery_fields(delivery, snapshot)
        ws.delivery = delivery
        self.state.current["delivery"] = dict(delivery)
        if ws.final_text:
            self.history.append_exchange(ws.final_text, delivery.get("heard_text", ""), delivery=delivery)
        ws.timings["completed"] = time.monotonic()
        await self._latency(ws, complete=True)
        latency = self.state.latency["values"]
        self.history.append_record(
            turn_id=ws.turn_id,
            transcript=ws.final_text,
            response=response,
            latency=latency,
            delivery=delivery,
        )
        # Preserve a provider/playback degradation that was reported while
        # the textual answer was still completed.  Replacing it with
        # FINISHED would make the WebUI hide the reason the tail was not
        # spoken, even though the turn itself was committed successfully.
        if self.state.current.get("tts_status") == "DEGRADED":
            self.state.current["audio_buffer_ms"] = 0
        else:
            self.state.current.update(tts_status="FINISHED", audio_buffer_ms=0)
        self._interrupted_turns.add(ws.turn_id)
        await self._detail(
            "turn.completed",
            transcript=ws.final_text,
            response=response,
            completed_at=utc_now_iso(),
            latency=latency,
            status=delivery.get("termination", "completed"),
            delivery=delivery,
        )
        await self._cancel_turn(reason="completed")
        await self._state_event(TerminalState.IDLE, listening=self.state.listening)

    async def _cancel_turn(
        self,
        *,
        reason: str = "stopped",
        snapshot=None,
        record: bool = True,
    ) -> None:
        self._ensure_speaker_policy()
        ws = self.workspace
        if ws is not None:
            self.speaker_policy.close_turn(ws.turn_id, completed=reason == "completed", reason=reason)
        if record and ws is not None and reason != "interrupted" and ws.turn_id not in self._interrupted_turns:
            if snapshot is None and self.player:
                snapshot = await self._confirmed_stop_snapshot(ws.playback_key)
            await self._record_interruption(
                ws.turn_id,
                snapshot,
                termination=reason,
                publish_interrupted=False,
            )
        self.workspace = None
        self.turns.invalidate()
        self._active_input = False
        self.barge_in_gate.reset()
        if self.player and snapshot is None:
            # Gate and snapshot the old playback before sending a network
            # cancellation.  A late audio callback then has no route into the
            # next generation.
            await self._confirmed_stop_snapshot(ws.playback_key if ws else None)
        active_tts = getattr(self, "_tts_session", None)
        keep_tts_session = False
        if active_tts is not None:
            cancel = getattr(active_tts, "cancel", None)
            if reason == "completed" and getattr(active_tts, "generation_finished", False):
                # Normal Bidi completion already crossed task_flushed.  Keep
                # the connection idle for the next turn; do not turn the
                # normal finish into a second task_cancel.
                keep_tts_session = True
            elif getattr(active_tts, "bidi", False) and cancel is not None:
                idle_generation = bool(getattr(active_tts, "generation_finished", False)) and not bool(
                    getattr(active_tts, "generation_active", True)
                )
                if idle_generation:
                    keep_tts_session = True
                elif self._tts_cancel_task is None or self._tts_cancel_task.done():
                    self._tts_cancel_task = asyncio.create_task(
                        self._cancel_bidi_in_background(active_tts, cancel),
                        name=f"tts-cancel-{ws.turn_id if ws else 'idle'}",
                    )
                    keep_tts_session = True
                else:
                    keep_tts_session = True
            elif cancel is not None:
                try:
                    keep_tts_session = bool(await asyncio.wait_for(cancel(timeout_seconds=2.0), 2.0))
                except Exception:
                    logger.warning("controller.tts_cancel_degraded turn_id=%s", ws.turn_id if ws else None, exc_info=True)
        stopped = self._stop_generation()
        if stopped:
            await asyncio.gather(*stopped, return_exceptions=True)
        if active_tts is not None and not (keep_tts_session and getattr(active_tts, "reusable", False)):
            await active_tts.close()
        if getattr(self, "_tts_session", None) is active_tts:
            self._tts_session = active_tts if keep_tts_session and getattr(active_tts, "reusable", False) else None
        if ws:
            self._cancel_tool_scope(ws.turn_id)
        for sub_id in self._sub_parts:
            try:
                self._queue_asr(sub_id)
            except asyncio.QueueFull:
                pass
        self._sub_parts.clear()
        self._sub_origins.clear()
        self._sub_sequences.clear()
        self._sub_generations.clear()
        self._sub_finals.clear()
        self._resume_started = None
        self._observation_boundary = None
        self._observation_idle = False
        self._observation_speech_until = 0.
        self._speech_samples = 0
        self._speech_start_sample = self._speech_end_sample = None
        self._vad_origin = None
        self._vad_generation += 1
        self._reset_vad_pending = True

    async def stop_listening(self) -> None:
        self._revoke_asr_stream()
        self._observation_boundary = None
        self._observation_idle = False
        self._observation_speech_until = 0.
        if bool(getattr(self.tts, "vad_prewarm", False)):
            await self._cancel_tts_prewarm()
        await self._cancel_wake_preparation()
        self._activation_generation += 1
        recovery = self._asr_recovery_task
        if recovery is not None and recovery is not asyncio.current_task() and not recovery.done():
            recovery.cancel()
            await asyncio.gather(recovery, return_exceptions=True)
        self._asr_recovery_task = None
        await super().stop_listening()
        if self._asr_sender:
            self._asr_sender.cancel()
            await asyncio.gather(self._asr_sender, return_exceptions=True)
            self._asr_sender = None
        while not self._asr_queue.empty():
            self._asr_queue.get_nowait()
            self._asr_queue.task_done()
        self._asr_queue_overflow = False
        self._asr_queue_overflow_at = None
        self._recent.clear()
        self._last_frame = None

    async def close(self) -> None:
        try:
            await super().close()
        finally:
            if self._tts_prewarm_cleanup:
                await asyncio.gather(*tuple(self._tts_prewarm_cleanup), return_exceptions=True)
            self.registry.close()
            for task in list(self._background):
                task.cancel()
            if self._background:
                await asyncio.wait(self._background, timeout=1)

    async def _observe_activity(self, activity, frame):
        return activity

    async def _input_committed(self, ws, token):
        return False

    def _begin_tool_scope(self, turn_id):
        self.registry.begin_turn(turn_id)

    def _reset_tool_scope(self, turn_id):
        self.registry.cancel_turn(turn_id)
        self.registry.begin_turn(turn_id)

    def _cancel_tool_scope(self, turn_id):
        self.registry.cancel_turn(turn_id)
