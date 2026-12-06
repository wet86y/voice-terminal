from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import replace
from uuid import uuid4

from .realtime_controller import RealtimeController
from .episode_output import EpisodeSpeechOutput
from .turn_workspace import AudioFrame
from ..agent.episode import AgentEpisodeRuntime
from ..core.events import VoiceEvent, event, utc_now_iso
from ..core.state import TerminalState
from ..session.contracts import DeliveryReport
from ..session.conversation_log import USER_TURN, speech_kind
from ..speaker.rolling import RollingSpeakerIdentity
from ..speaker.contracts import SpeakerState
from ..speaker.turn_admission import FIRST_AUDIO_MS, FIRST_DECISION_MAX_MS
from ..speaker.audit import audit as speaker_audit, transcript_audit


logger = logging.getLogger(__name__)

_FILLERS = frozenset(("嗯", "嗯嗯", "嗯嗯嗯", "啊", "啊啊", "哦", "哦哦"))


def _filter_filler(text: str, timings: dict) -> bool:
    """Only match an entire ASR update. Stop scanning as soon as it carries other content."""
    if timings.get("short_reply_in_window"):
        return False
    syllables = []
    for char in text:
        if char in "嗯啊哦":
            syllables.append(char)
            if len(syllables) > 3:
                return False
        elif not char.isspace() and char not in "，。！？、；：…,.!?;:":
            return False
    return "".join(syllables) in _FILLERS


class EpisodeController(RealtimeController):
    def __init__(self, *, agent_options, persona_config=None,
                 custom_instructions_provider=None, instruction_matcher=None,
                 continuity_document_provider=None, on_user_activity=None,
                 on_silence_anchor=None, floating_display=None, **kwargs):
        self.quiet_policy = kwargs.pop("quiet_policy", None)
        self.deferred_capture = kwargs.pop("deferred_capture", None)
        self.deferred_append = kwargs.pop("deferred_append", None)
        super().__init__(**kwargs)
        self.agent_options = agent_options
        self.persona_config = persona_config
        self.custom_instructions_provider = custom_instructions_provider
        self.instruction_matcher = instruction_matcher  # 会话共享的音素候选检索服务。
        self.continuity_document_provider = continuity_document_provider
        self.on_user_activity = on_user_activity
        self.on_silence_anchor = on_silence_anchor
        self.floating_display = floating_display
        self.output = EpisodeSpeechOutput(self)
        self.episode = self._make_episode()
        self._endpoint_context = None
        self._barge_trace_state = None
        self._aec_recovery_task: asyncio.Task | None = None
        self._committed_workspaces: dict[str, object] = {}
        self._owner_barge_candidate_id: str | None = None
        self._owner_barge_start_sample: int | None = None
        self._owner_barge_started_at: float | None = None
        self._owner_barge_output_key: str | None = None
        self._owner_barge_expired = False
        self._early_silence_task: asyncio.Task | None = None  # 提前静默请求：保留到进入 KWS（关键词唤醒）待机。

    async def request_early_silence(self) -> str:
        """Queue the final check now; dispatch and KWS handover remain boundary-safe."""
        if not self.wake_always_on or self.kws is None:
            return "kws_disabled"
        if self.kws.error is not None or not self.kws.running:
            return "kws_unavailable"
        if not self.state.listening:
            return "not_listening"
        if self.state.input_owner != "asr":
            return "not_asr"
        if self.episode.closed:
            return "unavailable"
        if self.episode.scheduler.final_dispatched:
            return "already_finishing"
        task = self._early_silence_task
        if task is not None and not task.done():
            return "already_pending"
        self._early_silence_task = asyncio.create_task(
            self._advance_early_silence(), name="early-silence-request",
        )
        self._track(self._early_silence_task)
        # Let the task immediately mark an active ladder before acknowledging.
        # The background task remains alive to carry the request across later
        # input generations until KWS (关键词唤醒) owns the microphone again.
        await asyncio.sleep(0)
        return "scheduled"

    async def _cancel_early_silence(self) -> None:
        task = getattr(self, "_early_silence_task", None)
        self._early_silence_task = None
        was_pending = task is not None and task is not asyncio.current_task() and not task.done()
        if was_pending:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if was_pending:
            # Stopping/resetting input must not leave an early final check
            # behind to fire if the same Episode is later resumed.
            scheduler = getattr(getattr(self, "episode", None), "scheduler", None)
            if (scheduler is not None and scheduler.final_pending
                    and not scheduler.final_dispatched):
                scheduler.disarm()

    async def _advance_early_silence(self) -> None:
        activation_generation = self._activation_generation
        episode = self.episode
        marked_generation: int | None = None
        try:
            while (self.state.listening and self.state.input_owner == "asr"
                   and activation_generation == self._activation_generation
                   and episode is self.episode and not episode.closed):
                scheduler = episode.scheduler
                if scheduler.final_dispatched:
                    await asyncio.sleep(0.05)
                    continue
                if not scheduler.armed and not scheduler.is_deferred():
                    await episode.arm_silence_window(
                        f"early-silence-{uuid4().hex}", anchor_source="early_silence",
                    )
                # Marking the final check is immediate and independent of
                # live ASR (语音识别), Agent (代理) or TTS (语音合成) work.
                # Actual dispatch is separately gated by the runtime so no
                # current user input or playback is interrupted.
                if not scheduler.armed:
                    await asyncio.sleep(0.05)
                    continue
                if not scheduler.anchor_turn_id:
                    # System checks need a source even before the first user turn.
                    scheduler.anchor_turn_id = f"early-silence-{uuid4().hex}"
                if (marked_generation != scheduler.generation
                        and (scheduler.mark_final_pending() or scheduler.final_pending)):
                    episode._ensure_runner()
                    marked_generation = scheduler.generation
                    await episode.log(
                        "SCHEDULER_FINAL_PENDING", window_index=scheduler.FINAL_WINDOW,
                        reason="early_silence_request", scheduler_generation=scheduler.generation,
                    )
                await asyncio.sleep(0.05)
        finally:
            if self._early_silence_task is asyncio.current_task():
                self._early_silence_task = None

    async def initialize(self) -> None:
        await self.history.prepare_model_context()
        await super().initialize()

    def _make_episode(self):
        mode = getattr(self, "reasoning_mode", "fast")
        runtime = AgentEpisodeRuntime(self.llm, self.registry, self.output, self._agent_event,
                                      conversation=self.conversation, ledger=self.history,
                                      options=self.agent_options, tools_enabled=True,
                                       shadow_waker=self.shadow_waker,
                                       reasoning_mode=mode, persona_config=self.persona_config,
                                       custom_instructions_provider=self.custom_instructions_provider,
                                       instruction_matcher=self.instruction_matcher,
                                       defer_silence_until_output=self.wake_always_on,
                                       on_final_system_check_settled=self._final_system_check_settled,
                                       can_dispatch_final_silence=self._final_silence_dispatch_ready,
                                       continuity_document_provider=self.continuity_document_provider,
                                       on_user_activity=self.on_user_activity,
                                        on_silence_anchor=self.on_silence_anchor,
                                        on_speaker_heartbeat=self._speaker_heartbeat_pulse,
                                        admit_user_turn=self._speaker_admit_turn,
                                        defer_user_turn=self._speaker_defer_turn)
        runtime.floating_display = self.floating_display
        runtime.response_latency = self.state.response_latency
        runtime.quiet_policy = self.quiet_policy
        runtime.perception = self.perception
        runtime.deferred_capture = self.deferred_capture
        runtime.deferred_append = self.deferred_append
        self.output.runtime = runtime
        return runtime

    def _speaker_admit_turn(self, turn_id: str) -> bool:
        turn = self.speaker_policy.turns.get(turn_id)
        if turn is not None:
            return turn.admitted
        if self.speaker_mode != "filter": return True
        return bool(self.speaker_policy.admitted_text(turn_id))

    def _speaker_defer_turn(self, turn_id: str) -> bool:
        turn = self.speaker_policy.turns.get(turn_id)
        if turn is not None:
            return not turn.admitted
        return self.speaker_mode == "filter" and not self.speaker_policy.admitted_text(turn_id)

    async def _flush_speaker_admissions(self) -> None:
        """一个事件批量恢复按原始顺序排列的获准轮次，正文修订只发布一次。"""
        if self.speaker_mode != "filter" and not any(
                turn.filtering and not turn.closed for turn in self.speaker_policy.turns.values()): return
        changes = []
        activation_id = self.speaker_policy.activation_id  # activation_id（准入恢复所属录音窗口）。
        for item in self.speaker_policy.admitted_turns():
            turn = self.speaker_policy.turns.get(item["turn_id"])
            if turn is not None and not turn.filtering:
                continue
            if self._speaker_published.get(item["turn_id"]) == item["text"]: continue
            previous_text = self._speaker_published.get(item["turn_id"], "")
            raw_text = item["text"]
            if getattr(self, "hotwords", None) is not None:
                correction = await self.hotwords.finalized(item["text"], (item["turn_id"], item.get("generation", 0)))
                item = {**item, "text": correction["text"], "raw_text": correction["raw_text"], "hotword_matches": correction["matches"]}
                if activation_id != self.speaker_policy.activation_id:
                    return  # 纠正等待期间录音窗口改变，不提交旧准入正文。
                if self.speaker_policy.admitted_text(item["turn_id"]) != raw_text:
                    continue
            self._speaker_published[item["turn_id"]] = raw_text
            transcript_audit(item["turn_id"], "admitted（实际放行全文）", item["text"],
                             previous_text, self.speaker_policy.turns[item["turn_id"]].text_revision
                             if item["turn_id"] in self.speaker_policy.turns else 0,
                             settings_revision=self.speaker_policy.settings_revision,
                             speaker_summary=item.get("speaker_summary", {}))
            changes.append(item)
        if len(self._speaker_published) > 64:
            self._speaker_published = dict(list(self._speaker_published.items())[-64:])
        if changes:
            # A recovered transcript keeps its original onset even if a later turn is active.
            timings = getattr(self, "_turn_timings", {})
            entries = [item for item in changes
                       if not _filter_filler(item["text"], timings.get(item["turn_id"], {}))]
            if entries:
                await self.episode.observe("USER_INPUT_RELEASED_BATCH", entries=entries,
                                           activation_id=self.speaker_policy.activation_id)
            await self._detail("speaker.recovered", count=len(changes),
                               activation_id=self.speaker_policy.activation_id)
            for ws in {id(value["workspace"]): value["workspace"]
                       for value in getattr(self, "_enhancement_streams", {}).values()}.values():
                self._schedule_segment_refinements(ws)

    async def _refresh_turn_speaker_summary(self, ws) -> None:
        if self.workspace is not ws:
            return
        turn = self.speaker_policy.turns.get(ws.turn_id)
        if turn is not None and not turn.first_pending:
            handle = getattr(ws, "_speaker_first_deadline_handle", None)
            if handle is not None:
                handle.cancel()
                ws._speaker_first_deadline_handle = None
        summary = self.speaker_policy.turn_summary(ws.turn_id)
        if not summary:
            return
        unchanged = ws.speaker_summary == summary
        ws.speaker_summary, ws.admission_phase = summary, summary["admission_phase"]
        self.state.current.update(admission_phase=ws.admission_phase, speaker_summary=summary)
        if unchanged:
            return  # 重试结束仍是相同待判状态，只同步本地阶段，不重复推送界面事件。
        inputs = getattr(self.episode, "inputs", {})
        if ws.turn_id in inputs:
            inputs[ws.turn_id]["speaker_summary"] = dict(summary)
        await self._publish(event("speaker.admission", ws.turn_id, admission_phase=ws.admission_phase,
                                  speaker_summary=summary, settings_revision=self.speaker_policy.settings_revision))

    def _prime_speaker_turn_audio(self, ws, frame) -> None:
        super()._prime_speaker_turn_audio(ws, frame)
        self._arm_first_speaker_deadline(ws)

    def _arm_first_speaker_deadline(self, ws) -> None:
        """独立截止计时；没有新音频或推理在途也不能超过四秒后继续待判。"""
        turn = self.speaker_policy.turns.get(ws.turn_id)
        if turn is None or not turn.first_pending or getattr(ws, "_speaker_first_deadline_handle", None) is not None:
            return
        activation = self.speaker_policy.activation_id

        def expire():
            ws._speaker_first_deadline_handle = None
            if (self.workspace is not ws or turn is not self.speaker_policy.turns.get(ws.turn_id)
                    or activation != self.speaker_policy.activation_id or not turn.first_pending):
                return
            self._hold_first_speaker_unknown(ws, "first_identity_timeout")

        delay = ws.started_at + FIRST_DECISION_MAX_MS / 1000 - time.monotonic()
        # _speaker_first_deadline_handle（本轮首段身份截止计时器）不随续说或设置重算延期。
        ws._speaker_first_deadline_handle = asyncio.get_running_loop().call_later(max(0, delay), expire)

    def _hold_first_speaker_unknown(self, ws, reason: str) -> None:
        """同步收紧准入，再异步发布一次状态；不生成空转写事件。"""
        turn = self.speaker_policy.turns.get(ws.turn_id)
        if turn is None or not turn.first_pending:
            return
        turn.hold_unknown(reason)
        speaker_audit("admission_changed（未确认身份执行拦截）", turn_id=ws.turn_id,
                      settings_revision=self.speaker_policy.settings_revision, **turn.summary())
        self._track(asyncio.create_task(self._refresh_turn_speaker_summary(ws)))

    def _ensure_first_speaker_decision(self, ws, *, force=False, sequence=0):
        """首窗1.2秒；未知时按新增音频增长重试，闭段或开口四秒时停止等待。"""
        turn = getattr(self.speaker_policy, "turns", {}).get(ws.turn_id)
        if turn is None or not turn.first_pending:
            return None
        self._arm_first_speaker_deadline(ws)
        if force:
            ws._speaker_first_final_requested = True  # 闭段要求；在途首窗之后仍可补查新增尾音。
        remaining = ws.started_at + FIRST_DECISION_MAX_MS / 1000 - time.monotonic()
        if remaining <= 0:
            self._hold_first_speaker_unknown(ws, "first_identity_timeout")
            return None
        task = getattr(ws, "_speaker_first_task", None)
        if task is not None and not task.done():
            return task
        start = turn.start_sample
        limit_ms = FIRST_AUDIO_MS if turn.last_end < start and not force else FIRST_DECISION_MAX_MS
        end = min(ws.audio.end_sample, start + limit_ms * 16)
        if not force and end-start < FIRST_AUDIO_MS*16:
            return None
        revision = self.speaker_policy.settings_revision
        attempt = (end, revision)  # 本次音频末端和设置版本；没有新证据不重复推理。
        if attempt == getattr(ws, "_speaker_first_attempt", None):
            if force:
                self._hold_first_speaker_unknown(ws, "first_identity_unresolved_at_end")
            return None
        ws._speaker_first_attempt = attempt
        origin = ws.audio.start_sample
        pcm = (bytes(ws.audio.pcm[max(0, start-origin)*2:max(0, end-origin)*2:])
               if origin is not None and origin <= start else b"")
        activation = self.speaker_policy.activation_id
        sensor = self.speaker_sensor
        speech_ms = sensor.speech_ms(start, end) if sensor is not None else 0
        new_speech_ms = sensor.speech_ms(max(start, turn.last_end), end) if sensor is not None else 0
        turn.phase = "inferring"
        ws.admission_phase = turn.phase
        self.state.current["admission_phase"] = turn.phase
        ws.timings.setdefault("speaker_first_ready", time.monotonic())

        async def infer():
            started = time.monotonic()
            ws.timings["speaker_inference_started"] = started
            speaker_audit("first_inference_started（首段推理开始）", turn_id=ws.turn_id,
                          generation=ws.generation, activation_id=activation, settings_revision=revision,
                          sequence=sequence, start_sample=start, end_sample=end, speech_ms=speech_ms)
            vector, quality = (), "insufficient_audio"
            try:
                if pcm:
                    async with asyncio.timeout(max(0, ws.started_at + FIRST_DECISION_MAX_MS / 1000 - time.monotonic())):
                        vector = await self.speaker_client.embed_pcm(pcm)
                    quality = "ready"
            except Exception as exc:
                quality = getattr(exc, "quality", None) or "unavailable"
                speaker_audit("first_inference_failed（首段推理异常）", turn_id=ws.turn_id,
                              settings_revision=revision, reason=f"{type(exc).__name__}: {str(exc)[:240]}")
            completed = time.monotonic()
            ws.timings["speaker_inference_completed"] = completed
            if turn.closed or turn is not self.speaker_policy.turns.get(ws.turn_id) or activation != self.speaker_policy.activation_id:
                speaker_audit("result_discarded（过期结果）", turn_id=ws.turn_id, reason="turn_closed_or_activation_changed")
                return
            if completed >= ws.started_at + FIRST_DECISION_MAX_MS / 1000:
                self._hold_first_speaker_unknown(ws, "first_identity_timeout")
            if revision != self.speaker_policy.settings_revision:
                if turn.first_pending:
                    turn.phase = "collecting"
                speaker_audit("result_discarded（过期设置结果）", turn_id=ws.turn_id,
                              settings_revision=revision, reason="settings_changed")
                return
            if not turn.first_pending:
                speaker_audit("result_discarded（首段等待结束后的结果）", turn_id=ws.turn_id,
                              reason="first_decision_finished")
                return
            elapsed = (completed-started)*1000
            if elapsed > 100:
                self.speaker_policy.timeout_count += 1
                speaker_audit("inference_late（软预算迟到仍消费）", turn_id=ws.turn_id, latency_ms=elapsed)
            self.speaker_policy.observe_turn(ws.turn_id, vector, start=start, end=end,
                speech_ms=new_speech_ms, first=True, quality=quality, sequence=sequence, latency_ms=elapsed,
                window_speech_ms=speech_ms, first_final=bool(getattr(ws, "_speaker_first_final_requested", False)
                    and end >= min(ws.audio.end_sample, start + FIRST_DECISION_MAX_MS * 16)))
            if turn.admitted:
                ws.timings.setdefault("speaker_admitted", completed)
            await self._refresh_turn_speaker_summary(ws)
            await self._flush_speaker_admissions()
            if self.workspace is ws and not ws.committed:
                await self._publish_partial_transcript(ws)
        task = asyncio.create_task(infer(), name=f"speaker-first-{ws.turn_id}")
        ws._speaker_first_task = task
        self._track(task)
        return task

    def _speaker_heartbeat_pulse(self, pulse) -> None:
        if self.speaker_sensor is None:
            return
        loop = asyncio.get_running_loop()
        interval = float(self.episode.scheduler.interval)
        next_heartbeat = pulse.scheduled_at + interval
        if loop.time() >= next_heartbeat:
            logger.info("speaker.heartbeat_skipped sequence=%s reason=late_pulse", pulse.sequence)
            return
        pending = self._speaker_timer_handle
        if pending is not None and not pending.cancelled():
            pending.cancel()
        self._speaker_timer_handle = loop.call_at(
            max(loop.time(), pulse.scheduled_at + max(0.0, interval - 0.1)),
            self._launch_speaker_analysis, pulse.episode_generation, pulse.sequence,
        )

    def _launch_speaker_analysis(self, generation: int, sequence: int) -> None:
        self._ensure_speaker_policy()
        self._speaker_timer_handle = None
        if self.speaker_sensor is None or self.episode.closed:
            return
        if generation != self.episode._heartbeat_episode_generation:
            return
        ws = self.workspace
        if ws is not None and ws.speaker_mode == "filter" and ws.turn_id in self.speaker_policy.turns:
            if self.speaker_policy.turns[ws.turn_id].first_pending:
                self._ensure_first_speaker_decision(ws, sequence=sequence)
                return
        if self._speaker_analysis_task is not None and not self._speaker_analysis_task.done():
            self.speaker_policy.timeout_count += 1
            logger.warning("speaker.analysis_skipped sequence=%s reason=inference_in_progress", sequence)
            self._track(asyncio.create_task(self._emit_speaker_diagnostics()))
            return
        pending = getattr(self, "_speaker_pending_audio", {})
        analyze = self._analyze_pending_speaker_audio(sequence) if self.workspace is None and pending else self._analyze_speaker_snapshot(sequence)
        task = asyncio.create_task(analyze, name="speaker-heartbeat-analysis")
        self._speaker_analysis_task = task

    async def _emit_speaker_diagnostics(self) -> None:
        """错误也刷新诊断，但不改变此前有效身份快照。"""
        self.state.current["speaker_session"] = self.speaker_policy.snapshot()
        await self._publish(event("speaker.rolling",getattr(self.workspace,"turn_id",None),
                                  state=self.state.current.get("speaker_rolling",{}),
                                  speaker_session=self.state.current["speaker_session"]))

    async def _analyze_pending_speaker_audio(self, sequence: int) -> None:
        """短句结束早于首次心跳时，空闲心跳补齐暂存正文的声纹证据。"""
        key = next(iter(self._speaker_pending_audio))
        item = self._speaker_pending_audio.pop(key)
        pcm, start, end, created, activation = item[:5]
        if activation != self.speaker_policy.activation_id or (time.monotonic()-created)*1000 >= self.speaker_config.pending_ttl_ms:
            return
        revision = self.speaker_policy.settings_revision
        started = time.monotonic()
        try:
            if len(item) > 5 and item[6] == revision:
                vector = item[5] # 合格迟到结果在后续心跳消费，不重新堆积推理。
            else:
                vector = await self.speaker_client.embed_pcm(pcm)
            if activation != self.speaker_policy.activation_id or revision != self.speaker_policy.settings_revision: return
            elapsed = (time.monotonic()-started)*1000
            if elapsed > 100:
                self.speaker_policy.timeout_count += 1
                logger.warning("speaker.pending_timeout（暂存声纹超时） sequence=%s elapsed_ms=%.1f", sequence, elapsed)
                self._speaker_pending_audio[key] = (pcm, start, end, created, activation, vector, revision)
                await self._emit_speaker_diagnostics()
                return
            self.speaker_policy.observe(vector, turn_id=key[0], generation=key[1], start=start, end=end,
                                        speech_ms=(end-start)*1000//16000)
            await self._flush_speaker_admissions()
        except Exception as exc:
            self.speaker_policy.timeout_count += 1
            logger.warning("speaker.pending_failed（暂存声纹失败） error=%s", str(exc)[:200])
            await self._emit_speaker_diagnostics()

    async def _analyze_speaker_snapshot(self, sequence: int) -> None:
        self._ensure_speaker_policy()
        sensor = self.speaker_sensor
        if sensor is None:
            return
        end_sample = sensor.latest_sample
        if end_sample is None:
            return
        ws = self.workspace
        owner_candidate = self._owner_barge_start_sample is not None
        barge_id = self._owner_barge_candidate_id if owner_candidate else None
        start_sample = (self._owner_barge_start_sample if owner_candidate
                        else self._speaker_turn_start_sample if ws is not None else None)
        turn_id = ws.turn_id if ws is not None and not owner_candidate else None
        turn_generation = ws.generation if ws is not None and not owner_candidate else None
        activation_id = self.speaker_policy.activation_id
        settings_revision = self.speaker_policy.settings_revision
        started = time.monotonic()
        late = getattr(self, "_speaker_late_result", None)
        self._speaker_late_result = None
        if (late and late[0] == activation_id and late[1] == settings_revision
                and late[3] == turn_id and late[4] == turn_generation and late[5] == barge_id
                and late[2].candidate_start_sample == start_sample and late[2].is_fresh()
                and 0 <= time.monotonic()-late[2].analyzed_at <= 0.8):
            snapshot = late[2]
        else:
            snapshot = await sensor.analyze(
                candidate_start_sample=start_sample,
                candidate_end_sample=end_sample if start_sample is not None else None,
            )
        if activation_id != self.speaker_policy.activation_id or settings_revision != self.speaker_policy.settings_revision:
            return
        elapsed = (time.monotonic() - started) * 1000
        turn_admission = self.speaker_policy.turns.get(turn_id)
        if (elapsed > 100 or snapshot.quality == "unavailable") and turn_admission is None:
            self.speaker_policy.timeout_count += 1
            logger.warning("speaker.heartbeat_timeout（声纹心跳超时） sequence=%s latency_ms=%.1f", sequence, elapsed)
            # 不修改本次原先判断；合格迟到证据留到下一心跳。
            if snapshot.embedding:
                self._speaker_late_result = (activation_id, settings_revision, snapshot, turn_id, turn_generation, barge_id)
            await self._emit_speaker_diagnostics()
            return
        if sensor is not self.speaker_sensor:
            return
        if owner_candidate:
            if (self._owner_barge_candidate_id != barge_id
                    or self._owner_barge_start_sample != start_sample):
                logger.info("speaker.analysis_discarded sequence=%s reason=barge_candidate_changed", sequence)
                return
        elif ws is not None:
            if self.workspace is not ws or ws.generation != turn_generation:
                logger.info("speaker.analysis_discarded sequence=%s reason=input_turn_changed", sequence)
                return
        elif self.workspace is not None or self._owner_barge_candidate_id is not None:
            logger.info("speaker.analysis_discarded sequence=%s reason=candidate_started", sequence)
            return
        if turn_admission is not None:
            state = self.speaker_policy.observe_turn(turn_id, snapshot.embedding,
                start=snapshot.analysis_start_sample, end=snapshot.analysis_end_sample,
                speech_ms=sensor.speech_ms(max(snapshot.analysis_start_sample, turn_admission.last_end),
                                          snapshot.analysis_end_sample), quality=snapshot.quality,
                sequence=sequence, latency_ms=elapsed, window_speech_ms=snapshot.speech_ms)
            if turn_admission.admitted:
                ws.timings.setdefault("speaker_admitted", time.monotonic())
            await self._refresh_turn_speaker_summary(ws)
            snapshot = replace(snapshot, identity=(RollingSpeakerIdentity.OWNER if state in {
                SpeakerState.OWNER_CONFIRMED, SpeakerState.OWNER_CONTINUITY}
                else RollingSpeakerIdentity.NON_OWNER if state == SpeakerState.NON_OWNER_CONFIRMED
                else RollingSpeakerIdentity.UNKNOWN),
                score=turn_admission.scores.get("combined_score"), reason=turn_admission.reason)
            await self._flush_speaker_admissions()
            if self.workspace is ws and not ws.committed:
                await self._publish_partial_transcript(ws)
        elif snapshot.embedding:
            identity_key = turn_id or f"barge-{barge_id}" if owner_candidate else turn_id or "idle"
            state = self.speaker_policy.observe(snapshot.embedding,
                turn_id=identity_key, generation=turn_generation or 0,
                start=snapshot.analysis_start_sample, end=snapshot.analysis_end_sample,
                speech_ms=snapshot.new_speech_ms)
            identity = (RollingSpeakerIdentity.OWNER if state in {SpeakerState.OWNER_CONFIRMED, SpeakerState.OWNER_CONTINUITY}
                        else RollingSpeakerIdentity.NON_OWNER if state == SpeakerState.NON_OWNER_CONFIRMED
                        else RollingSpeakerIdentity.UNKNOWN)
            snapshot = replace(snapshot, identity=identity, score=self.speaker_policy.last_scores.get("combined_score"), reason=state.value)
            await self._flush_speaker_admissions()
        elif self._speaker_snapshot is not None:
            # 无新增证据和短静音不会撤销本句已确认身份。
            return
        if turn_admission is None:
            speaker_audit("rolling_observation（独立观察或打断）", turn_id=turn_id,
                object_kind="barge" if owner_candidate else "idle" if turn_id is None else "input",
                activation_id=activation_id, settings_revision=settings_revision, sequence=sequence,
                start_sample=snapshot.analysis_start_sample, end_sample=snapshot.analysis_end_sample,
                speech_ms=snapshot.speech_ms, new_speech_ms=snapshot.new_speech_ms,
                quality=snapshot.quality, latency_ms=elapsed,
                **self.speaker_policy.last_scores)
        self.state.current["speaker_session"] = self.speaker_policy.snapshot()
        previous_identity = getattr(getattr(self, "_speaker_snapshot", None), "identity", None)
        if previous_identity is not None and previous_identity != snapshot.identity and hasattr(self, "perception"):
            self._clear_emotion_background()
        self._speaker_snapshot = snapshot
        self._speaker_snapshot_turn_id = turn_id
        self._speaker_snapshot_generation = turn_generation
        self._speaker_snapshot_barge_id = barge_id
        age_ms = max(0, round((time.monotonic() - snapshot.completed_at) * 1000, 2))
        elapsed_ms = round((time.monotonic() - started) * 1000, 2)
        logger.info(
            "speaker.rolling_result sequence=%s turn_id=%s candidate_id=%s start_sample=%s "
            "end_sample=%s identity=%s quality=%s reason=%s score=%s latency_ms=%s age_ms=%s",
            sequence, turn_id, self._owner_barge_candidate_id if owner_candidate else None,
            snapshot.analysis_start_sample, snapshot.analysis_end_sample,
            snapshot.identity.value, snapshot.quality, snapshot.reason,
            snapshot.score, elapsed_ms, age_ms,
        )
        if self.speaker_mode != "off":
            self.state.current["speaker_rolling"] = {
                "activation_id": activation_id, # 激活会话编号。
                "settings_revision": settings_revision, # 设置版本。
                "generation": turn_generation, # 输入代次。
                "state": snapshot.identity.value,
                "quality": snapshot.quality,
                "reason": snapshot.reason,
                "score": snapshot.score,
                "analysis_start_sample": snapshot.analysis_start_sample,
                "analysis_end_sample": snapshot.analysis_end_sample,
                "completed_at_monotonic": snapshot.completed_at,
            }
            await self._publish(event("speaker.rolling", turn_id,
                                      state=self.state.current["speaker_rolling"],
                                      speaker_session=self.speaker_policy.snapshot()))

    async def _on_kws_activated(self, source_id: str, generation: int) -> bool:
        await self.episode.prepare_context()
        wake = getattr(self, "_wake_preparation", None)
        if (generation != self._activation_generation or not self.state.listening
                or source_id in getattr(self.episode, "_invalid_kws_wakes", ())):
            return False
        if wake is not None and (wake.source_id != source_id or not self._wake_preparation_valid(wake)):
            return False
        self._ensure_speaker_policy()
        if (review := getattr(self, "review_speaker_profile", None)) and not self.speaker_policy.activation_id:
            review()
        self.speaker_policy.activate("kws")
        quiet = getattr(self, "quiet_policy", None)
        if quiet is not None:
            quiet.user_interaction = True
        try:
            await self.episode.schedule_system_check(
                "kws_wake", source_id, arm_silence=True,
                immediate_dispatch=True,
                controller_generation=generation,
            )
        except Exception as exc:
            logger.exception("controller.kws_wake_schedule_failed")
            await self._error("KWS_WAKE_SCHEDULE_FAILED", str(exc), recoverable=True)
        # The acknowledgement is advisory.  Once ASR readiness has succeeded,
        # an LLM/TTS scheduling failure must not close the protected input path.
        return True

    async def _on_model_speech_accepted(self) -> tuple[int, int] | None:
        if callable(self.on_user_activity):
            self.on_user_activity()
        output = getattr(self, "output", None)
        previous_epoch = getattr(output, "speech_control_epoch", 0)
        if await self.activate_asr_for_model_speech():
            control_transition = (previous_epoch, getattr(output, "speech_control_epoch", 0))
            # A model-initiated speech (scheduled/DSH wake task) moved the
            # microphone from KWS standby to ASR.  Arm the same silence window
            # a wake word arms, so ownership returns to KWS only after the
            # configured final silence has really elapsed.
            await self.episode.arm_silence_window()
            return control_transition
        return None

    async def _final_system_check_settled(self, context: dict) -> None:
        scheduler_generation = context.get("generation")
        if not isinstance(scheduler_generation, int):
            # Only an elapsed silence ladder may hand input ownership back to
            # KWS.  A callback that cannot name its ladder generation cannot
            # prove the configured window expired, so it must not rearm KWS.
            return
        activation_generation = self._activation_generation

        async def return_when_input_is_idle() -> None:
            while (self.state.listening and self.state.input_owner == "asr"
                   and activation_generation == self._activation_generation):
                if scheduler_generation != self.episode.scheduler.generation:
                    return
                output_busy = self._output_is_busy()
                if (self.workspace is None and self.episode.user_speaking is not True
                        and not output_busy):
                    quiet = getattr(self, "quiet_policy", None)
                    if quiet is not None:
                        quiet.user_interaction = False
                    await self._return_to_kws(activation_generation)
                    return
                await asyncio.sleep(0.05)

        task = asyncio.create_task(
            return_when_input_is_idle(), name="final-system-check-kws-return",
        )
        self._track(task)

    def _output_is_busy(self) -> bool:
        episode = getattr(self, "episode", None)
        checker = getattr(episode, "_output_is_busy", None)
        if callable(checker):
            return bool(checker())
        output = getattr(self, "output", None)
        if (bool(getattr(output, "busy", False))
                or bool(getattr(output, "active", False))
                or bool(getattr(output, "_settling_speech_ids", None))):
            return True
        pending = getattr(output, "_pending", None)
        if not pending:
            return False
        return any(
            item is not None
            and not getattr(item, "reason", None)
            and not getattr(getattr(item, "task", None), "done", lambda: False)()
            for item in pending
        )

    def _final_silence_dispatch_ready(self) -> bool:
        """Whether a final system check may start without racing live input/output."""

        episode = getattr(self, "episode", None)
        state = getattr(self, "state", None)
        if (episode is None or state is None or not state.listening
                or state.input_owner != "asr" or self.workspace is not None
                or episode.user_speaking is True):
            return False
        return not self._output_is_busy()

    def set_reasoning_mode(self, mode: str) -> None:
        if mode not in {"fast", "deep"}:
            raise ValueError("reasoning_mode（运行模式）必须是 fast（快速）或 deep（深度）")
        self.reasoning_mode = mode
        # episode（代理会话）跨暂停保留，后续请求必须读取最新选择。
        # reasoning_effort（请求推理强度）在派发时已复制；更新模式不会改变当前请求。
        self.episode.reasoning_mode = mode

    def set_agent_options(self, options) -> None:
        """set_agent_options（更新代理参数）：当前静默窗口立即采用新时长。"""
        self.agent_options = options
        self.episode.options = options
        self.episode.scheduler.set_options(options)

    async def _agent_event(self, kind, payload):
        if kind in {"speech.started", "speech.completed", "agent.turn_settled", "turn.latency"}:
            speaker_audit(kind+"（输出时间线）", **{key: payload[key] for key in (
                "turn_id", "speech_id", "request_id", "request_attempt_id", "provider_attempt_id",
                "response_scope", "user_response", "status", "latency", "delivery") if key in payload})
        # Only an authoritative Episode snapshot may replace the compact
        # current-state projection.  Late trace/output events deliberately
        # retain their own source identity and must remain history-only.
        if kind == "agent.episode":
            self.state.agent = dict(payload)
        elif kind == "speech.completed":
            late_delivery = payload.get("late_delivery") is True
            # Speech settlement never moves input ownership: only a settled
            # silence ladder may rearm KWS.  See _final_system_check_settled.
            # The session ledger is the only durable conversational memory.
            # A speech record enters it only after the player reports what the
            # user actually heard.
            delivery = DeliveryReport.from_payload(
                payload.get("delivery") if isinstance(payload.get("delivery"), dict) else None,
                termination=str(payload.get("status") or "completed"),
            )
            speech_id = str(payload.get("speech_id") or "")
            added = self.history.commit_delivery(
                speech_id, str(payload.get("text") or ""), delivery,
                metadata={key: payload.get(key) for key in (
                    "conversation_id", "request_id", "turn_id", "owner_scope", "kind", "envelope_validated",
                    "revision_source_turn_id", "revision_request_id", "occurred_at")},  # 修订来源与原播报归属分别持久化。
            )
            # Every settled transaction becomes one conversation line — also a
            # failed or interrupted one, whose status is what the user needs to
            # understand why they did not hear it.
            payload_delivery = payload.get("delivery") if isinstance(payload.get("delivery"), dict) else {}
            self.history.conversation.append(
                speech_kind(payload.get("owner_scope")),
                conversation_id=str(payload.get("conversation_id") or ""),
                turn_id=str(payload.get("turn_id") or ""),
                speech_id=speech_id,
                text=str(payload.get("text") or ""),
                status=str(payload.get("status") or "completed"),
                delivery=dict(payload_delivery),
                termination=str(payload_delivery.get("termination") or payload.get("status") or ""),
            )
            await self.episode.log(
                "SPEECH_HISTORY_COMMITTED",
                identity=(payload.get("conversation_id"), payload.get("request_id")),
                turn_id=str(payload.get("turn_id") or ""),
                speech_id=speech_id,
                added=added,
                history_present=self.history.has_speech(speech_id),
                delivery_status=delivery.status, termination=delivery.termination, precision=delivery.precision,
                text_chars=len(str(payload.get("text") or "")), heard_chars=len(delivery.heard_text),
                uncertain_chars=len(delivery.uncertain_text), unheard_chars=len(delivery.unheard_text),
            )
            logger.info(
                "speech.history_committed speech_id=%s turn_id=%s added=%s history_present=%s",
                speech_id, payload.get("turn_id"), added, self.history.has_speech(speech_id),
            )
            if not late_delivery and payload.get("owner_scope") != "system_check" and payload.get("user_response") is not False:
                await self._settle_committed_turn(
                    str(payload.get("turn_id") or ""),
                    outcome=str(payload.get("status") or "completed"),
                    speech_id=str(payload.get("speech_id") or "") or None,
                    latency=payload.get("latency") if isinstance(payload.get("latency"), dict) else None,
                )
                if (payload.get("status", "completed") == "completed" and payload.get("envelope_validated") is True
                        and payload.get("conversation_id") == self.episode.episode_id):
                    self.episode._track_background_tool(asyncio.create_task(self.episode._notify_research(
                        f"speech:{payload.get('request_id')}:{speech_id}", "voice_speak_settled"), name="research-speech-opportunity"))
            # The continuity anchor callback is optional, exactly like every
            # other observer this path consults.
            if not late_delivery and callable(getattr(self, "on_silence_anchor", None)):
                self.on_silence_anchor(time.time())
        elif kind == "turn.latency":
            latency = payload.get("latency")
            update = getattr(self.history, "update_turn_latency", None)
            if (payload.get("owner_scope") != "system_check"
                    and payload.get("user_response") is not False
                    and callable(update) and isinstance(latency, dict)):
                update(str(payload.get("turn_id") or ""), latency)
            if (payload.get("owner_scope") != "system_check" and payload.get("user_response") is not False
                    and isinstance(latency, dict)):
                current_values = dict(self.state.latency.get("values") or {})
                for key, value in latency.items():
                    if key in current_values and (value is None or isinstance(value, (int, float))):
                        current_values[key] = value
                self.state.latency = {"complete": True, "values": current_values}
        elif kind == "agent.turn_settled":
            if payload.get("user_response") is not False:
                timing_snapshot = getattr(self.episode, "request_timing_snapshot", None)
                request_timing = (timing_snapshot((payload.get("conversation_id"), payload.get("request_id")))
                                  if callable(timing_snapshot) else None)
                await self._settle_committed_turn(
                    str(payload.get("turn_id") or ""),
                    outcome=str(payload.get("outcome") or "completed"),
                    request_timing=request_timing,
                )
        if kind in {"speech.started", "turn.latency"}:
            # Live projection only; the durable speech record and diagnostic log keep their original payload.
            if update := self.state.response_latency.take_update():
                payload = {**payload, **update}
        await self._publish(VoiceEvent(kind, payload.get("input_id") or payload.get("turn_id") or self.episode.last_turn_id, payload))
        # Do not infer turn settlement from a snapshot which happens to say
        # ``agent_busy=False``.  There is a hand-off window between input
        # retirement and LLM dispatch where that snapshot is stale, while the
        # Bidi TTS prewarm is still connecting.  Cancelling it here closes the
        # warm socket immediately before the first speak can check it out and
        # turns the critical path back into a cold start.  The authoritative
        # terminal paths (speech.completed / agent.turn_settled, cancellation,
        # reset, and close) all dispose the prewarm explicitly.

    async def start_listening(self):
        was_listening = self.state.listening  # was_listening（重复开始保护）：不重置现有静默期限。
        if not was_listening and (review := getattr(self, "review_speaker_profile", None)):
            review()
        manual_generation = None
        if self.episode.closed:
            self.episode = self._make_episode()
        else:
            # Retire the previous silence generation before opening dispatch
            # or yielding to ASR health/start.  Stop preserves live output and
            # requests; their old FINAL must not close this new input scope.
            if not was_listening and self.wake_always_on:
                manual_generation = self.episode.prepare_manual_silence_window()
            # A previous stop closed the input scope while leaving the running
            # request alive.  Starting the microphone again re-opens dispatch.
            open_input_scope = getattr(self.episode, "open_input_scope", None)
            if callable(open_input_scope):
                open_input_scope()
        if not was_listening:
            await self.episode.prepare_context()
        prewarm = getattr(self.llm, "prewarm", None)
        task = getattr(self, "_llm_prewarm_task", None)
        if not was_listening and callable(prewarm) and (task is None or task.done()):
            self._llm_prewarm_task = asyncio.create_task(
                self._prewarm_listening_transport(prewarm, self.episode), name="voice-listening-prewarm",
            )
        await super().start_listening()
        if not was_listening and self.state.listening:
            self._ensure_speaker_policy()
            self.speaker_policy.activate("manual")
        if not was_listening and self.state.listening and self.wake_always_on:
            if self.quiet_policy is not None:
                self.quiet_policy.user_interaction = True
            await self.episode.arm_silence_window(
                f"manual-start-{uuid4().hex}", anchor_source="manual_start",
                manual_generation=manual_generation,
            )

    async def _prewarm_listening_transport(self, prewarm, episode) -> None:
        """复用主模型连接，独立于麦克风启动。"""
        try:
            await asyncio.wait_for(prewarm(), timeout=2.0)
            await episode.log("LLM_PREWARM_READY")
        except asyncio.TimeoutError:
            await episode.log("LLM_PREWARM_FALLBACK", reason="timeout")
        except Exception as exc:
            await episode.log("LLM_PREWARM_FALLBACK", reason=str(exc)[:200])

    async def accept_shadow_events(self, events) -> None:
        for item in events:
            await self.episode.accept_shadow_event(item)

    async def accept_durable_voice_event(self, item) -> None:
        await self.episode.accept_durable_voice_event(item)

    async def enqueue_scheduled_wake(self, task: dict) -> bool:
        if self.episode.closed:
            self.episode = self._make_episode()
        return await self.episode.enqueue_scheduled_wake(task)

    def _begin_tool_scope(self, turn_id):
        pass  # Tools belong to the episode, not the audio turn.

    def _reset_tool_scope(self, turn_id):
        pass

    def _cancel_tool_scope(self, turn_id):
        pass

    async def _detail(self, kind, **payload):
        if kind == "turn.started" and self.workspace is not None:
            self.workspace.timings["short_reply_in_window"] = self.output.accepts_short_reply(
                self.workspace.started_at, self._activation_generation)
        await super()._detail(kind, **payload)
        ws = self.workspace
        if not ws:
            return
        if kind == "transcript.segment":
            if not self._speaker_admit_turn(ws.turn_id) or self._speaker_defer_turn(ws.turn_id):
                # 待确认文本仅存于声纹账本，最终稿也不能绕过准入。
                return
            text = "".join(s["text"] for s in ws.segments)
            if _filter_filler(text, ws.timings):
                return
            await self.episode.observe("USER_SEGMENT_UPDATED", turn_id=ws.turn_id,
                                       text=text,
                                       output_generation=ws.generation, sentences=list(ws.segments),
                                       sentence_ids=list(payload.get("changed_ids") or []))
        elif kind == "turn.endpoint_candidate":
            key = (ws.turn_id, ws.generation)
            if key != self._endpoint_context:
                self._endpoint_context = key
                await self.episode.observe("ENDPOINT_CANDIDATE", turn_id=ws.turn_id)

    def _admitted_passive_speech(self, activity) -> bool:
        """只让已准入的讲话改变待播输出的暂停状态，原始检测仍继续识别。"""
        ws = getattr(self, "workspace", None)
        mode = getattr(ws, "speaker_mode", getattr(self, "speaker_mode", "off"))
        if mode != "filter":
            return bool(activity.is_speech)
        self._ensure_speaker_policy()
        turn = self.speaker_policy.turns.get(ws.turn_id) if ws is not None else None
        if turn is not None:
            return bool(activity.is_speech and turn.admitted)
        return bool(activity.is_speech and ws is not None and (
            self.speaker_policy.grace() or self.speaker_policy.state(ws.turn_id, ws.generation)
            in {SpeakerState.OWNER_CONFIRMED, SpeakerState.OWNER_CONTINUITY}))

    async def _observe_activity(self, activity, frame):
        if not self.state.listening or self.episode.closed:
            return None
        handle = getattr(self.output, "handle", None)
        if self.output.active and handle and handle.workspace.playback_started:
            progress = self._playback_progress(handle)
            # The output transaction deliberately remains active for a brief
            # append window after TTS and PCM have drained.  That bookkeeping
            # window is not audible output: classifying later user speech as
            # barge-in would incorrectly settle a fully delivered sentence as
            # ``interrupted/full``.  Preserve the handle for same-turn suffix
            # appends, but return VAD ownership to the normal input path once
            # the player's conservative device-tail estimate is empty.
            if self.player and int(progress.get("remaining_ms", 0) or 0) <= 0:
                self._clear_owner_barge_candidate()
                self._owner_barge_expired = False
                self.barge_in_gate.reset()
                self._barge_trace_state = None
                await self.episode.speech_activity(self._admitted_passive_speech(activity))
                return activity
            protected = self._barge_in_protected_available()
            if not protected:
                self._clear_owner_barge_candidate()
                self.barge_in_gate.reset()
                if getattr(frame, "processing_identity", None) is not None:
                    # The remote device owns both the microphone path and its
                    # AEC playback reference.  Recovering this host's local
                    # processor cannot make the remote frame safe for barge-in;
                    # suppress this candidate and leave audible playback alone.
                    remote_processing = getattr(frame, "audio_processing", None)
                    remote_status = getattr(remote_processing, "state", "unavailable")
                    remote_error = getattr(remote_processing, "error", None)
                    remote_marker = (
                        "remote_aec_unavailable", frame.processing_identity,
                        remote_status, getattr(remote_processing, "reverse_generation", None),
                    )
                    if getattr(self, "owner_only_barge_in", False):
                        if self._barge_trace_state != remote_marker:
                            await self.episode.log("SPEAKER_BARGE_SUPPRESSED", reason="remote_aec_unavailable",
                                                   status=remote_status, error=remote_error)
                    else:
                        if self._barge_trace_state != remote_marker:
                            await self.episode.log(
                                "AEC_BARGE_IN_SUPPRESSED", policy="continue_without_barge_in",
                                status=remote_status, error=remote_error,
                            )
                    self._barge_trace_state = remote_marker
                    return None
                processor = getattr(self, "audio_processor", None)
                if getattr(processor, "reference_window_missing", False) is True:
                    return None
                if getattr(self, "owner_only_barge_in", False):
                    await self.episode.log("SPEAKER_BARGE_SUPPRESSED", reason="aec_unavailable")
                    return None
                await self._handle_aec_unavailable(handle)
                # Never hand a playing-output frame to normal input handling:
                # AEC-unavailable audio is neither trustworthy user speech nor
                # eligible raw-VAD fallback.
                return None
            if self._barge_trace_state and self._barge_trace_state[0] == "remote_aec_unavailable":
                self._barge_trace_state = None
            decision = self._feed_barge_in_gate(activity, frame,
                                                near_voice=self._near_voice_activity(),
                                                protected_available=protected)
            if getattr(self, "owner_only_barge_in", False):
                return await self._observe_owner_barge(activity, frame, handle, progress, decision)
            h = handle
            evidence = {"identity": h.identity, "turn_id": h.turn_id, "speech_id": h.speech_id,
                        "output_generation": h.workspace.generation, "vad_speech": bool(activity.is_speech),
                        "near_voice": self._near_voice_activity(),
                        "protected_available": protected,
                        "duration_ms": decision.duration_ms, "reason": decision.reason,
                        "played_ms": progress.get("played_ms"), "remaining_ms": progress.get("remaining_ms")}
            marker = (decision.candidate, decision.confirmed, decision.reason)
            previous = self._barge_trace_state
            if decision.confirmed and marker != previous:
                await self.episode.log("BARGE_IN_CONFIRMED", **evidence)
                logger.info("episode.barge_in kind=confirmed speech_id=%s vad_speech=%s near_voice=%s protected_available=%s duration_ms=%s reason=%s played_ms=%s remaining_ms=%s",
                            h.speech_id, evidence["vad_speech"], evidence["near_voice"], evidence["protected_available"],
                            evidence["duration_ms"], evidence["reason"], evidence["played_ms"], evidence["remaining_ms"])
            elif decision.candidate and not (previous and previous[0]):
                await self.episode.log("BARGE_IN_CANDIDATE_STARTED", **evidence)
                logger.info("episode.barge_in kind=candidate_started speech_id=%s vad_speech=%s near_voice=%s protected_available=%s duration_ms=%s reason=%s",
                            h.speech_id, evidence["vad_speech"], evidence["near_voice"], evidence["protected_available"],
                            evidence["duration_ms"], evidence["reason"])
            elif not decision.candidate and previous and previous[0]:
                evidence["discarded_duration_ms"] = decision.discarded_duration_ms
                evidence["evidence_runs_ms"] = decision.evidence_runs_ms
                await self.episode.log("BARGE_IN_CANDIDATE_CLEARED", **evidence)
                logger.info("episode.barge_in kind=candidate_cleared speech_id=%s duration_ms=%s reason=%s discarded_duration_ms=%s evidence_runs_ms=%s",
                            h.speech_id, evidence["duration_ms"], evidence["reason"],
                            decision.discarded_duration_ms, decision.evidence_runs_ms)
            elif bool(activity.is_speech) and decision.reason in {"not_near_voice", "near_voice_unknown", "protected_audio_unavailable"} and marker != previous:
                await self.episode.log("BARGE_IN_REJECTED", **evidence)
                logger.info("episode.barge_in kind=rejected speech_id=%s vad_speech=%s near_voice=%s protected_available=%s duration_ms=%s reason=%s",
                            h.speech_id, evidence["vad_speech"], evidence["near_voice"], evidence["protected_available"],
                            evidence["duration_ms"], evidence["reason"])
            self._barge_trace_state = marker
            if not decision.confirmed:
                # Keep microphone/VAD running; echo/noise must not create a user turn.
                return None
            if self.player:
                self._record_barge_opening(h, frame, decision)
            await self.episode.speech_activity(True, interrupt_reason="user_interrupted")
            self.barge_in_gate.reset()
            self._barge_trace_state = None
        else:
            await self.episode.speech_activity(self._admitted_passive_speech(activity))
        return activity

    def _clear_owner_barge_candidate(self) -> None:
        self._owner_barge_candidate_id = None
        self._owner_barge_start_sample = None
        self._owner_barge_started_at = None
        self._owner_barge_output_key = None

    async def _observe_owner_barge(self, activity, frame, handle, progress, decision):
        """Fail closed until this playback candidate has its own owner proof."""
        boundaries = getattr(activity, "boundaries", ())
        had_end = (any(boundary.kind == "end" for boundary in boundaries)
                   if boundaries else bool(getattr(activity, "speech_ended", False)))
        if had_end:
            self._owner_barge_expired = False
            if activity.is_speech:
                # An end followed by a new opening starts a different owner
                # candidate even though the final aggregate remains speech.
                # A fresh old snapshot must not authorize this new interval.
                self._clear_owner_barge_candidate()
        if self._owner_barge_expired:
            if not bool(activity.is_speech):
                self._owner_barge_expired = False
                self.barge_in_gate.reset()
            return None
        if not decision.candidate:
            if self._owner_barge_candidate_id is not None:
                logger.info("speaker.barge_candidate_cleared candidate_id=%s reason=%s",
                            self._owner_barge_candidate_id, decision.reason)
            self._clear_owner_barge_candidate()
            return None
        confirmed_at = getattr(decision, "speech_started_at", None)
        confirmed_start = (frame.end_sample - round((frame.captured_at - confirmed_at) * 16000)
                           if confirmed_at is not None else None)
        origin = getattr(self, "_vad_origin", None) or 0
        starts = [origin + boundary.sample for boundary in boundaries if boundary.kind == "start"]
        if activity.is_speech:
            candidate_start = (starts[-1] if starts else getattr(self, "_speech_start_sample", None))
        else:
            # A complete closed batch can begin before this capture frame;
            # when qualified, its confirmation identifies the relevant span.
            candidate_start = confirmed_start if decision.confirmed else None
            if candidate_start is None:
                candidate_start = (starts[0] if starts else getattr(self, "_vad_batch_start_sample", None))
        if candidate_start is None:
            candidate_start = self._owner_barge_start_sample
        if candidate_start is None:
            candidate_start = frame.start_sample
        if (self._owner_barge_candidate_id is not None
                and self._owner_barge_start_sample != candidate_start):
            self._clear_owner_barge_candidate()
        if self._owner_barge_candidate_id is None:
            self._owner_barge_candidate_id = uuid4().hex
            self._owner_barge_start_sample = candidate_start
            gate_started_at = getattr(self.barge_in_gate, "candidate_started_at", None)
            if activity.is_speech and gate_started_at is not None:
                self._owner_barge_started_at = gate_started_at
            elif decision.confirmed and confirmed_start == candidate_start:
                self._owner_barge_started_at = confirmed_at
            else:
                self._owner_barge_started_at = frame.captured_at - max(0, frame.end_sample - candidate_start) / 16000
            self._owner_barge_output_key = handle.workspace.playback_key
            self._ensure_speaker_policy()
            self.speaker_policy.begin_candidate(self._owner_barge_candidate_id,
                start_sample=self._owner_barge_start_sample,
                started_at=frame.captured_at-max(0, frame.end_sample-self._owner_barge_start_sample)/16000)
            logger.info("speaker.barge_candidate_started candidate_id=%s speech_id=%s start_sample=%s",
                        self._owner_barge_candidate_id, handle.speech_id,
                        self._owner_barge_start_sample)
        candidate_id = self._owner_barge_candidate_id
        started_at = self._owner_barge_started_at
        elapsed_ms = max(0, (frame.captured_at - (frame.captured_at if started_at is None else started_at)) * 1000)
        if elapsed_ms >= 2500:
            logger.info("speaker.barge_denied candidate_id=%s reason=deadline elapsed_ms=%.1f",
                        candidate_id, elapsed_ms)
            self._owner_barge_expired = True
            self._clear_owner_barge_candidate()
            self.barge_in_gate.reset()
            return None
        snapshot = self._speaker_snapshot
        self._ensure_speaker_policy()
        granted = self.speaker_policy.grace()
        if not granted and snapshot is not None and snapshot.identity == RollingSpeakerIdentity.NON_OWNER and snapshot.quality == "ready" and (
            snapshot.candidate_start_sample == self._owner_barge_start_sample
            and snapshot.is_fresh()
        ):
            logger.info("speaker.barge_denied candidate_id=%s reason=non_owner score=%s",
                        candidate_id, snapshot.score)
            self._owner_barge_expired = True
            self._clear_owner_barge_candidate()
            self.barge_in_gate.reset()
            return None
        verified = bool(snapshot is not None and snapshot.identity == RollingSpeakerIdentity.OWNER
            and (self.speaker_policy.state(f"barge-{candidate_id}",0) in {SpeakerState.OWNER_CONFIRMED,SpeakerState.OWNER_CONTINUITY}
                 or (snapshot.score is not None and snapshot.score >= self.speaker_config.confirm_threshold))
            and snapshot.is_fresh()
            and snapshot.candidate_start_sample == self._owner_barge_start_sample
            and self._speaker_snapshot_barge_id == candidate_id
            and snapshot.candidate_end_sample is not None
            and snapshot.candidate_end_sample <= frame.end_sample)
        confirmation_matches = (confirmed_at is None or (
            started_at is not None and abs(confirmed_at - started_at) <= 0.5 / 16000
        ))
        authorized = bool(decision.confirmed and confirmation_matches and (granted or verified)
                          and self._owner_barge_output_key == handle.workspace.playback_key
                          and self._barge_in_protected_available())
        if not authorized:
            return None
        start_sample = self._owner_barge_start_sample if self._owner_barge_start_sample is not None else frame.start_sample
        self._recent = deque(
            replace(f, pcm=f.pcm[max(0, start_sample - f.start_sample) * 2:],
                    start_sample=max(start_sample, f.start_sample))
            for f in self._recent if f.end_sample > start_sample
        )
        logger.info("speaker.barge_authorized candidate_id=%s speech_id=%s score=%s elapsed_ms=%.1f",
                    candidate_id, handle.speech_id, snapshot.score if snapshot else None, elapsed_ms)
        await self.episode.log("SPEAKER_BARGE_AUTHORIZED", candidate_id=candidate_id,
                               speech_id=handle.speech_id, score=snapshot.score if snapshot else None,
                               elapsed_ms=round(elapsed_ms, 1))
        self._record_barge_opening(handle, frame, decision)
        self._clear_owner_barge_candidate()
        self._owner_barge_expired = False
        self.barge_in_gate.reset()
        self.turns.invalidate()
        await self._state_event(TerminalState.INTERRUPTING, listening=True, turn_id=handle.turn_id)
        await self.episode.speech_activity(True, interrupt_reason="user_interrupted")
        await self._cancel_turn(reason="interrupted")
        self._speech_start_sample = start_sample
        await self._new_turn(frame)
        self._speaker_turn_start_sample = start_sample
        return None

    async def _handle_aec_unavailable(self, handle) -> None:
        """Apply the explicit, non-raw-VAD fallback while audio is audible."""
        policy = getattr(self, "aec_failure_policy", "pause_recover")
        processor = self.audio_processor
        status = getattr(processor, "status", "UNAVAILABLE") if processor else "UNAVAILABLE"
        error = getattr(processor, "error", None) if processor else "processor_missing"
        if policy == "continue_without_barge_in":
            await self.episode.log("AEC_BARGE_IN_SUPPRESSED", policy=policy, status=status, error=error)
            return
        if policy == "stop_and_listen":
            await self.episode.log("AEC_FAILED", policy=policy, status=status, error=error)
            self.episode._schedule_output_cancel_confirmed("input_unavailable")
            self.barge_in_gate.reset()
            return
        task = self._aec_recovery_task
        if task is not None and not task.done():
            return
        async def pause_and_recover():
            try:
                confirmed_pause = getattr(self.player, "pause_confirmed", None)
                pause = getattr(self.player, "pause", None)
                try:
                    paused = (bool(await confirmed_pause(handle.workspace.playback_key))
                              if callable(confirmed_pause)
                              else bool(pause and pause(handle.workspace.playback_key)))
                except Exception:
                    paused = False
                # An old pause receipt cannot restart a replaced/cancelled output.
                if self.output.handle is not handle or handle.reason:
                    return
                if not paused:
                    await self.episode.log("AEC_FAILED", policy="stop_and_listen", status=status,
                                           error="pause_unconfirmed")
                    await self.output.cancel_all_confirmed("input_unavailable")
                    return
                await self.episode.log("AEC_RECOVERING", policy=policy, status=status, error=error)
                await self._recover_aec_playback(handle.workspace.playback_key)
            finally:
                self._aec_recovery_task = None

        self._aec_recovery_task = asyncio.create_task(pause_and_recover(), name="aec-playback-recovery")
        self._track(self._aec_recovery_task)

    async def _recover_aec_playback(self, playback_key: str) -> None:
        processor = self.audio_processor
        try:
            recover = getattr(processor, "recover", None)
            ok = bool(recover and await asyncio.to_thread(recover))
            if ok:
                # The rebuilt processor is not protected until it has received
                # a fresh reverse callback.  Paused playback keeps callbacks
                # producing aligned silence references during this short wait.
                deadline = time.monotonic() + 0.75
                while time.monotonic() < deadline and not self._barge_in_protected_available():
                    await asyncio.sleep(0.02)
                resumed = False
                current = self.output.handle
                if current is None or current.reason or current.workspace.playback_key != playback_key:
                    return
                if self._barge_in_protected_available() and self.player:
                    confirmed_resume = getattr(self.player, "resume_confirmed", None)
                    try:
                        resumed = (bool(await confirmed_resume(playback_key))
                                   if callable(confirmed_resume)
                                   else bool(self.player.resume(playback_key)))
                    except Exception:
                        resumed = False
                if resumed:
                    self.barge_in_gate.reset()
                    await self.episode.log("AEC_RECOVERED", recovery_ms=getattr(processor, "last_recovery_ms", None),
                                           recovery_count=getattr(processor, "recovery_count", None))
                    return
            await self.episode.log("AEC_FAILED", policy="stop_and_listen",
                                   status=getattr(processor, "status", "FAILED"),
                                   error=getattr(processor, "error", "recovery_timeout"))
            await self.output.cancel_all_confirmed("input_unavailable")
            self.barge_in_gate.reset()
        finally:
            self._aec_recovery_task = None

    def _playback_progress(self, handle):
        """Return player progress with a conservative audible-tail estimate.

        ``PcmPlayer.progress`` intentionally exposes raw queue and output
        positions.  Barge-in needs the derived remaining duration so it does
        not confuse the output layer's post-playback append window with audio
        the listener can still hear.
        """

        if not self.player:
            return {}
        progress = dict(self.player.progress(handle.workspace.playback_key) or {})
        try:
            if "enqueued_ms" not in progress or "output_estimated_ms" not in progress:
                raise ValueError("playback progress is incomplete")
            enqueued = int(progress.get("enqueued_ms", 0) or 0)
            output_estimated = int(progress.get("output_estimated_ms", 0) or 0)
            progress["remaining_ms"] = max(0, enqueued - output_estimated)
        except (TypeError, ValueError):
            # Preserve the existing conservative behavior if an alternate
            # player implementation cannot provide numeric progress.
            progress["remaining_ms"] = 1
        return progress

    async def _input_committed(self, ws, token):
        turn = getattr(self.speaker_policy, "turns", {}).get(ws.turn_id)
        if turn is not None and ws.speaker_mode == "filter":
            self.speaker_policy.set_turn_text(ws.turn_id, ws.final_text.strip(),
                                             stage="asr_final（主识别定稿）", generation=ws.generation)
            while turn.first_pending:
                task = self._ensure_first_speaker_decision(ws, force=True)
                if task is None:
                    break
                await asyncio.shield(task)
                if ws.token != token or self.workspace is not ws:
                    return True
            pending = getattr(self, "_speaker_analysis_task", None)
            if not turn.admitted and pending is not None and not pending.done():
                await asyncio.shield(pending)
                if ws.token != token or self.workspace is not ws:
                    return True
        speaker_decision = await self._speaker_decision(ws)
        if ws.token != token or self.workspace is not ws:
            return True
        ws.speaker_routing_finalized = True
        mode = str(getattr(ws, "speaker_mode", getattr(self, "speaker_mode", "off")))
        if mode == "filter":
            if turn is None and any(p.turn_id == ws.turn_id and p.status == "pending" for p in self.speaker_policy.pieces):
                if not hasattr(self, "_speaker_pending_audio"): self._speaker_pending_audio = {}
                end = ws.audio.end_sample
                start = max(ws.audio.start_sample or 0, end-self.speaker_config.context_max_ms*16)
                pcm = bytes(ws.audio.pcm)[max(0, start-(ws.audio.start_sample or 0))*2:]
                if len(pcm) >= 1440:
                    self._speaker_pending_audio[(ws.turn_id, ws.generation)] = (pcm, start, end, time.monotonic(), self.speaker_policy.activation_id)
                    while len(self._speaker_pending_audio) > self.speaker_config.pending_max_turns:
                        self._speaker_pending_audio.pop(next(iter(self._speaker_pending_audio)))

            ws.final_text = self.speaker_policy.admitted_text(ws.turn_id).strip()
            if turn is None:
                ws.paraformer_final = ws.final_text
            ws.refinement_available = bool(ws.refined_text)
            ws.segments = [{"text": ws.final_text}] if ws.final_text else []
            if turn is None and not self.speaker_policy.fully_admitted(ws.turn_id):
                ws.analysis = {}
                ws.audio_cues = []
                # 精修入口已逐音频片段准入；其他尾段待定不能删除已获准的精修证据。
                ws.transcript_updates = [item for item in ws.transcript_updates
                                         if item.get("kind") == "refinement"]
            self.state.current.update(final_text=ws.final_text, partial_text="")
            await self._flush_speaker_admissions()
            if ws.token != token or self.workspace is not ws:
                return True
        if mode == "filter" and ws.final_text and getattr(self, "hotwords", None) is not None:
            ws.raw_final_text = ws.final_text
            correction = await self.hotwords.finalized(ws.final_text, ws.token)
            if ws.token != token or self.workspace is not ws:
                return True
            ws.final_text = correction["text"]
            ws.hotword_final = correction
            ws.segments = [{"text": ws.final_text, "raw_text": ws.raw_final_text, "hotword_matches": correction["matches"]}] if ws.final_text else []
        if mode == "filter" and ws.final_text:
            self.state.current.update(final_text=ws.final_text)
            await self._detail("transcript.final", text=ws.final_text, raw_text=ws.raw_final_text, source="paraformer")
        ws.speaker_blocked = not bool(ws.final_text)
        if turn is not None:
            ws.timings.setdefault("speaker_wait_finished", ws.timings.get("speaker_admitted", time.monotonic()))
            await self._refresh_turn_speaker_summary(ws)
            if ws.token != token or self.workspace is not ws:
                return True
            transcript_audit(ws.turn_id, "committed（实际提交全文）", ws.final_text, turn.text,
                             turn.text_revision, generation=ws.generation,
                             settings_revision=self.speaker_policy.settings_revision,
                             speaker_summary=turn.summary(), raw_text=turn.text)
        filtered = _filter_filler(ws.final_text, ws.timings)
        if ws.final_text and not filtered:
            if not any(item.get("kind") == "asr_final" for item in ws.transcript_updates):
                ws.transcript_updates.append({
                    "kind": "asr_final", "source": "paraformer",
                    "text": ws.final_text, "raw_text": ws.raw_final_text or ws.paraformer_final or ws.final_text, "revision": 1,
                })
            await self.episode.observe("USER_INPUT_FINALIZED", turn_id=ws.turn_id,
                                       text=ws.final_text,
                                       source="paraformer", source_revision=ws.generation,
                                       provisional_transcript=ws.paraformer_final, audio_cues=list(ws.audio_cues),
                                       analysis=dict(ws.analysis), speaker_decision=dict(ws.speaker_decision),
                                        speaker_summary=dict(ws.speaker_summary),
                                       output_generation=ws.generation,
                                       raw_text=getattr(ws, "raw_final_text", "") or ws.final_text,
                                       hotword_matches=getattr(ws, "hotword_final", {}).get("matches", []),
                                       sentences=list(ws.segments),
                                       input_finished_at=ws.timings.get("commit"))
            if ws.token != token or self.workspace is not ws:
                return True
            ws.episode_id = self.episode.episode_id
        # 兼容尚未投递的精修稿；主稿命中过滤也不能丢掉同轮有效精修。
        if ws.final_text and ws.refinement_available and ws.refined_text and not hasattr(ws, "_published_refinement"):
            await self._refinement_completed(ws, {
                "text": ws.refined_text,
                "segments": list(ws.audio_cues),
            })
            if ws.token != token or self.workspace is not ws:
                return True
        # Finalized input is not a completed dialogue turn.  Retire only the
        # capture workspace so ASR resources are released while Agent/TTS and
        # late Paraformer（离线识别）refinement retain the same turn correlation.
        ws.filler_commit_deferred = filtered and ws.turn_id not in self.episode.inputs
        if filtered:
            ws.episode_id = self.episode.episode_id
            if not ws.filler_commit_deferred:
                self.episode.mark_input_finalized(ws.turn_id, ws.timings.get("commit"))
        await self._commit_input_workspace(ws)
        if ws.token != token or self.workspace is not ws:
            return True
        if turn is not None:
            self.speaker_policy.close_turn(ws.turn_id, completed=True)
        if not ws.final_text:
            await self._settle_committed_turn(ws.turn_id, outcome="speaker_blocked" if turn is not None and turn.text else "empty_input")
        await self._retire_committed_input(ws)
        return True

    def _commit_model_input(self, ws):
        self.history.commit_input(ws.turn_id, ws.final_text, details={
            "raw_text": getattr(ws, "raw_final_text", "") or ws.final_text, "hotwords": dict(getattr(ws, "hotword_final", {})),
            "segments": list(ws.segments), "audio_cues": list(ws.audio_cues),
            "analysis": dict(ws.analysis), "refined_text": ws.refined_text,
            "refinement_source": getattr(ws, "_published_refinement", ("paraformer_offline",))[0],
            "raw_refined_text": getattr(ws, "raw_refined_text", "") if ws.final_text else "",
            "refinement_available": ws.refinement_available,
            "speaker_decision": dict(ws.speaker_decision),
            "speaker_summary": dict(getattr(ws, "speaker_summary", {}) or {}),
            "transcript_updates": [dict(item) for item in ws.transcript_updates],
        })

    async def _commit_input_workspace(self, ws):
        """Persist recognition diagnostics even when a filler does not enter model history."""
        generation = getattr(ws, "generation", None)
        provisional = ws.final_text if ws.speaker_mode == "filter" else ws.paraformer_final
        publish_text = bool(ws.final_text)
        commit_to_model = not getattr(ws, "filler_commit_deferred", False)
        if commit_to_model:
            await self._ensure_workspace_episode(ws)
        if getattr(ws, "generation", None) != generation:
            return None
        if ws.history_committed:
            return next((item for item in self.history.records if item.turn_id == ws.turn_id), None)
        if commit_to_model:
            self._commit_model_input(ws)
        record = self.history.append_record({
            "turn_id": ws.turn_id, "transcript": ws.final_text,
            "delivery": {"status": "pending", "termination": "pending"},
            "conversation_id": ws.episode_id,
            "details": {"segments": list(ws.segments), "provisional_transcript": provisional,
                        "raw_text": getattr(ws, "raw_final_text", "") or ws.final_text, "hotwords": dict(getattr(ws, "hotword_final", {})),
                        "audio_cues": list(ws.audio_cues), "analysis": dict(ws.analysis),
                        "refined_text": ws.refined_text,
                        "refinement_source": getattr(ws, "_published_refinement", ("paraformer_offline",))[0],
                        "raw_refined_text": getattr(ws, "raw_refined_text", "") if publish_text else "",
                        "refinement_available": ws.refinement_available,
                        "speaker_decision": dict(ws.speaker_decision),
                         "speaker_summary": dict(getattr(ws, "speaker_summary", {}) or {}),
                        "transcript_updates": [dict(item) for item in ws.transcript_updates]},
        })
        ws.history_committed = True
        self._committed_workspaces[ws.turn_id] = ws
        if len(self._committed_workspaces) > 64:
            self._committed_workspaces.pop(next(iter(self._committed_workspaces)), None)
        # The user's line owns the position of the moment the user said it.  A
        # turn only settles after its reply has been generated, spoken and
        # settled, so creating this line at settlement filed every assistant
        # reply above the utterance it answered.  The commit (ASR final) is the
        # last boundary that provably precedes any reply, and settlement later
        # refreshes this same line in place — the log keys a line by
        # ``turn_id``, so the true outcome never moves it.
        if ws.final_text:
            self._record_user_turn(ws, text=ws.final_text, status="completed")
        return record

    def _record_user_turn(self, ws, *, text, status, delivery=None, termination=""):
        """Give the user's turn its one line in the ordered conversation.

        Identity is ``turn_id``: the commit creates the line, and every later
        settlement of the same turn (``turn.completed``/``turn.latency``) only
        refreshes its text and status, so a status that arrives late can never
        reorder the rail.
        """

        self.history.conversation.append(
            USER_TURN,
            conversation_id=str(ws.episode_id or ""),
            turn_id=ws.turn_id,
            text=text,
            status=status,
            delivery=dict(delivery or {"status": "pending", "termination": "pending"}),
            termination=termination,
        )

    async def _retire_committed_input(self, ws):
        """Release capture-only state after commit without cancelling output work."""

        if self.workspace is not ws:
            return
        self.workspace = None
        self._retire_enhancement_streams(ws)
        self._active_input = False
        if self._completion_task is asyncio.current_task():
            self._completion_task = None
        self._endpoint_task = None
        for sub_id in self._sub_parts:
            try:
                self._queue_asr(sub_id)
            except asyncio.QueueFull:
                pass
        self._sub_parts.clear()
        self._sub_finals.clear()
        self._resume_started = None
        self._speech_samples = 0
        self._speech_start_sample = self._speech_end_sample = None
        self._vad_origin = None
        self._vad_generation += 1
        self._reset_vad_pending = True
        # Retiring a hard-closed input may reset VAD before its final end
        # notification. The first admitted silence in the new stream restores
        # one bounded playback deadline; an opening still cancels it normally.
        self._tts_hold_vad_reset_generation = (
            self._vad_generation if bool(getattr(getattr(self, "output", None), "playback_hold_active", False)) else None
        )
        self._restore_tts_hold_after_vad_reset()

    def _retire_enhancement_streams(self, ws):
        released = super()._retire_enhancement_streams(ws)
        if released:
            self._settle_filtered_input(ws)
        return released

    def _settle_filtered_input(self, ws):
        if ws.filler_commit_deferred and ws.history_committed:
            ws.filler_commit_deferred = False
            self._track(asyncio.create_task(
                self._settle_committed_turn(ws.turn_id, outcome="filler_filtered")))

    async def _invalidate_dual_refinements(self):
        # Turning refinement off can retire a worker request before any result arrives.
        for ws in getattr(self, "_committed_workspaces", {}).values():
            self._settle_filtered_input(ws)
        await super()._invalidate_dual_refinements()

    async def _settle_committed_turn(self, turn_id, *, outcome, speech_id=None, latency=None, request_timing=None):
        """Emit one terminal record for a committed turn after its true outcome."""

        if not turn_id:
            return
        ws = self._committed_workspaces.get(turn_id)
        if ws is None or ws.settled:
            return
        ws.settled = True
        ws.timings.setdefault("completed", time.monotonic())
        speaker_audit("turn_settled（轮次最终结算）", turn_id=turn_id, outcome=outcome,
                      speech_id=speech_id, timings=dict(ws.timings))
        record = next((item for item in self.history.records if item.turn_id == turn_id), None)
        # Formal speech owns its measured latency and emits it immediately
        # after speech.completed.  Control-only/empty-input paths have no
        # SpeechHandle, so settlement itself produces their single final
        # latency snapshot.
        if latency is None:
            ws.timings.setdefault("completed", time.monotonic())
            if isinstance(request_timing, dict):
                from .episode_output import _INPUT_TIMING_KEYS
                timings = {key: value for key, value in ws.timings.items() if key in _INPUT_TIMING_KEYS}
                timings.update(request_timing.get("timings") or {})
                timings["completed"] = ws.timings["completed"]
            else:
                timings = ws.timings

            def elapsed(end, start):
                left = timings.get(end)
                right = ws.started_at if start == "start" else timings.get(start)
                from ..request_audit import interval
                return interval(right, left)

            latency = {
                "wake_detection_ms": None,
                "asr_first_text_ms": elapsed("asr_first_text", "start"),
                "speech_end_confirmation_ms": elapsed("endpoint_accepted", "last_speech"),
                "asr_final_to_commit_ms": elapsed("commit", "asr_final"),
                "speaker_wait_ms": elapsed("speaker_admitted" if "speaker_admitted" in timings
                                           else "speaker_wait_finished", "turn_started"),
                "speaker_inference_ms": elapsed("speaker_inference_completed", "speaker_inference_started"),
                "llm_first_token_ms": elapsed("first_token", "llm_request"),
                "llm_request_to_first_tts_text_ms": elapsed("first_tts_text", "llm_request"),
                "tts_text_to_first_audio_ms": elapsed("first_audio", "first_tts_text"),
                "first_audio_to_playback_ms": elapsed("playback", "first_audio"),
                "speech_end_to_playback_ms": elapsed("playback", "last_speech"),
                "turn_total_ms": elapsed("completed", "start"),
                "first_segment_ms": elapsed("first_segment", "start"),
                "smart_turn_ms": timings.get("smart_turn_ms"),
                "sensevoice_refine_ms": timings.get("paraformer_refine_ms", timings.get("sensevoice_refine_ms")),
                "refine_duration_ms": timings.get("paraformer_refine_ms", timings.get("sensevoice_refine_ms")),
                "refine_to_redecision_ms": elapsed("refinement_redecision_started", "refinement_completed"),
                "agent_request_to_speak_ms": elapsed("speak_requested", "llm_request"),
                "tts_prewarm_requested_ms": elapsed("tts_prewarm_requested", "start"),
                "tts_prewarm_ready_ms": elapsed("tts_prewarm_ready", "tts_prewarm_requested"),
                "tts_checkout_ms": elapsed("tts_prewarm_checkout", "tts_prewarm_requested"),
                "tts_cold_start_ms": elapsed("tts_session_ready", "tts_session_start")
                if not timings.get("tts_prewarm_used") else None,
                "speech_end_to_first_pcm_ms": elapsed("first_pcm_submitted", "last_speech"),
                "first_pcm_to_player_submit_ms": elapsed("first_pcm_submitted", "first_audio"),
                "replacement_count": int(timings.get("replacement_count", 0) or 0),
            }
            self.state.latency = {"complete": True, "values": dict(latency)}
            turn_latency = {
                "turn_id": turn_id,
                "input_id": turn_id,
                "speech_id": None,
                "asr_first_text_ms": latency.get("asr_first_text_ms"),
                "speech_end_confirmation_ms": latency.get("speech_end_confirmation_ms"),
                "asr_final_ms": None,
                "finalized_ms": None,
                "llm_first_token_ms": latency.get("llm_first_token_ms"),
                "speak_requested_ms": None,
                "tts_first_audio_ms": None,
                "player_first_pcm_submitted_ms": None,
                "refinement_ms": ws.timings.get("paraformer_refine_ms", ws.timings.get("sensevoice_refine_ms")),
                "prewarm_status": getattr(ws, "tts_prewarm_status", None),
                "replacement_count": int(ws.timings.get("replacement_count", 0) or 0),
            }
            await self._publish(event("turn.latency", turn_id, input_id=turn_id,
                **({key: request_timing[key] for key in ("request_id", "request_attempt_id", "provider_attempt_id",
                    "response_scope", "user_response") if key in request_timing} if isinstance(request_timing, dict) else {}),
                speech_id=None, turn=turn_latency, latency=latency))
        if record is not None:
            record.delivery = {"status": outcome, "termination": outcome}
            if isinstance(latency, dict):
                record.details["latency"] = dict(latency)
        # Settlement never decides the position of this turn: the commit gave it
        # one before the reply could exist, so this is an in-place refresh of
        # that line.  A turn that never committed a transcript (an empty input)
        # has no line yet and gets its single one here.
        input_status = "completed" if ws.final_text.strip() else outcome
        self._record_user_turn(
            ws,
            text=ws.final_text,
            status=input_status,
            delivery={"status": input_status, "termination": input_status},
            termination=input_status,
        )
        await self._publish(VoiceEvent("turn.completed", turn_id, {
            "turn_id": turn_id, "input_id": turn_id, "speech_id": speech_id,
            "transcript": ws.final_text, "status": input_status, "output_status": outcome,
            "conversation_id": ws.episode_id, "completed_at": utc_now_iso(),
            "details": record.details if record else {},
        }))
        self._committed_workspaces.pop(turn_id, None)
        if self.conversation.current_turn_id == turn_id and self.workspace is None and not self.output.active:
            await self._state_event(TerminalState.IDLE, listening=self.state.listening)
        await self._cancel_tts_prewarm(turn_id)

    async def _refinement_completed(self, ws, result: dict) -> None:
        """精修稿按原轮次和修订号投递，声学闭段不确认业务轮次。"""
        if getattr(ws, "_enhancement_invalidated", False):
            return
        incoming = str(result.get("text") or "").strip()
        if incoming:
            transcript_audit(ws.turn_id, "refinement（精修全文）", incoming,
                             ws.raw_refined_text, int(result.get("source_revision") or ws.generation+1),
                             generation=ws.generation, source=result.get("source", "paraformer_offline"),
                             speaker_summary=dict(ws.speaker_summary))
        if ws.speaker_blocked and ws.speaker_summary:
            ws.raw_refined_text = incoming
            return
        if (ws.speaker_mode == "filter" and not result.get("admission_checked")
                and not ws.speaker_summary.get("admitted") and not self.speaker_policy.fully_admitted(ws.turn_id)):
            return
        raw_text = str(result.get("text") or "").strip()
        if self.wake_enabled:
            from ..kws.keywords import strip_wake_prefix
            raw_text = strip_wake_prefix(raw_text, self.wake_keywords)
        if not raw_text:
            return
        source = str(result.get("source") or "paraformer_offline")
        revision = int(result.get("source_revision") or max(1, ws.generation + 1))
        key = (source, revision, raw_text)
        if key == getattr(ws, "_published_refinement", None):
            return
        text = raw_text
        ws._published_refinement = key
        ws.raw_refined_text, ws.refined_text = raw_text, text
        ws.refinement_available = True
        ws.transcript_updates.append({"kind": "refinement", "source": source, "text": text,
                                      "raw_text": raw_text, "revision": revision})
        ws.timings.setdefault("refinement_completed", time.monotonic())
        if self.workspace is ws:
            await self._detail("transcript.refined", text=text, source=source, revision=revision)
        else:
            await self._publish(event("transcript.refined", ws.turn_id, output_generation=ws.generation,
                                      text=text, source=source, revision=revision, workspace=ws.snapshot()))
        if ws.speaker_blocked or _filter_filler(text, ws.timings):
            return
        updater = getattr(self.history, "update_input_refinement", None)
        if callable(updater):
            updater(ws.turn_id, text, details={"analysis": dict(ws.analysis), "raw_refined_text": raw_text,
                                              "refinement_source": source})
        if self.episode.closed:
            return
        if ws.episode_id is None:
            await self._ensure_workspace_episode(ws)
        if ws.episode_id is not None and ws.episode_id != self.episode.episode_id:
            return
        await self.episode.observe("USER_INPUT_REFINED", turn_id=ws.turn_id, text=text,
                                   source=source, source_revision=revision,
                                   analysis=dict(ws.analysis), output_generation=ws.generation,
                                   filtered_primary_finished=ws.filler_commit_deferred,
                                   input_finished_at=ws.timings.get("commit"), sentences=list(ws.segments))
        ws.episode_id = self.episode.episode_id
        if ws.filler_commit_deferred:
            self._commit_model_input(ws)
            ws.filler_commit_deferred = False

    async def _ensure_workspace_episode(self, ws):
        if ws.episode_id:
            return ws.episode_id
        text = ws.final_text or ws.paraformer_final or ws.raw_partial or "".join(
            segment.get("text", "") for segment in ws.segments
        )
        if getattr(ws,"speaker_mode","off") == "filter":
            self._ensure_speaker_policy()
            text = self.speaker_policy.admitted_text(ws.turn_id)
            if not self.speaker_policy.fully_admitted(ws.turn_id):
                ws.audio_cues = []
                ws.analysis = {}
        if text.strip():
            if getattr(self, "hotwords", None) is not None and not getattr(ws, "hotword_final", {}):
                correction = await self.hotwords.finalized(text, ws.token)
                text = correction["text"]
            await self.episode.ensure_episode(turn_id=ws.turn_id, text=text,
                                               audio_cues=list(ws.audio_cues),
                                               analysis=dict(ws.analysis))
            ws.episode_id = self.episode.episode_id
        return ws.episode_id

    async def _finish_v2(self, ws, response):
        if self.workspace is not ws:
            return
        if ws.speaker_mode == "filter" and not self.speaker_policy.fully_admitted(ws.turn_id):
            await self._cancel_turn(reason="stopped", record=True)
            return
        await self._ensure_workspace_episode(ws)
        delivery = {"status": "none", "termination": "completed", "heard_text": "",
                    "uncertain_text": "", "unheard_text": "", "precision": "complete"}
        if not ws.history_committed:
            self.history.commit_input(ws.turn_id, ws.final_text, details={"segments": list(ws.segments),
                                      "audio_cues": list(ws.audio_cues), "analysis": dict(ws.analysis),
                                      "refined_text": ws.refined_text,
                                      "refinement_source": getattr(ws, "_published_refinement", ("paraformer_offline",))[0],
                                      "transcript_updates": list(ws.transcript_updates),
                                      "refinement_available": ws.refinement_available})
            record = self.history.append_record({"turn_id": ws.turn_id, "transcript": ws.final_text,
                                                 "delivery": delivery, "conversation_id": ws.episode_id,
                                                 "details": {"segments": list(ws.segments), "provisional_transcript": ws.paraformer_final,
                                                             "audio_cues": list(ws.audio_cues), "analysis": dict(ws.analysis),
                                                             "refined_text": ws.refined_text,
                                      "refinement_source": getattr(ws, "_published_refinement", ("paraformer_offline",))[0],
                                      "transcript_updates": list(ws.transcript_updates),
                                                             "refinement_available": ws.refinement_available}})
            ws.history_committed = True
            # Same rule as the commit path: the user's line enters the ordered
            # conversation where the user said it, never where the turn settled.
            if ws.final_text:
                self._record_user_turn(ws, text=ws.final_text, status="completed")
        else:
            record = next((item for item in self.history.records if item.turn_id == ws.turn_id), None)
        # A turn without an output still needs a terminal timestamp.  If a
        # speech transaction is later created, EpisodeSpeechOutput replaces
        # this provisional value with the actual output-settlement time.
        ws.timings.setdefault("completed", time.monotonic())
        await self._latency(ws, complete=True)
        latency = dict(self.state.latency.get("values") or {})
        def since_turn(key):
            return round((ws.timings[key] - ws.timings["turn_started"]) * 1000) \
                if key in ws.timings and "turn_started" in ws.timings else None

        def elapsed(start, end):
            return round((ws.timings[end] - ws.timings[start]) * 1000) \
                if start in ws.timings and end in ws.timings else None

        turn_latency = {
            "turn_id": ws.turn_id,
            "input_id": ws.turn_id,
            "speech_id": None,
            "asr_first_text_ms": since_turn("asr_first_text"),
            "speech_end_confirmation_ms": elapsed("last_speech", "endpoint_accepted"),
            "asr_final_ms": since_turn("asr_final"),
            "finalized_ms": since_turn("commit"),
            "llm_first_token_ms": since_turn("first_token"),
            "speak_requested_ms": since_turn("speak_requested"),
            "tts_first_audio_ms": since_turn("first_audio"),
            "player_first_pcm_submitted_ms": since_turn("first_pcm_submitted"),
            "refinement_ms": ws.timings.get("paraformer_refine_ms", ws.timings.get("sensevoice_refine_ms")),
            "prewarm_status": ws.tts_prewarm_status,
            "prewarm_used": bool(ws.timings.get("tts_prewarm_used")),
            "replacement_count": int(ws.timings.get("replacement_count", 0) or 0),
        }
        latency.update({"turn_id": ws.turn_id, "input_id": ws.turn_id,
                        "speech_id": None, "prewarm_status": ws.tts_prewarm_status,
                        "replacement_count": int(ws.timings.get("replacement_count", 0) or 0)})
        if record is not None:
            record.details["latency"] = dict(latency)
            record.details["turn_latency"] = dict(turn_latency)
        await self._publish(event("turn.latency", ws.turn_id,
                                  turn_id=ws.turn_id, input_id=ws.turn_id,
                                  speech_id=None, turn=turn_latency, latency=latency))
        await self._detail("turn.completed", transcript=ws.final_text, response="", latency=latency,
                           delivery=delivery, status="completed", conversation_id=ws.episode_id,
                           completed_at=utc_now_iso(), details=record.details if record else {})
        await self._cancel_turn(reason="completed", record=False)
        await self._state_event(TerminalState.IDLE, listening=self.state.listening)

    async def _cancel_turn(self, *, reason="stopped", snapshot=None, record=True):
        self._observation_boundary = None
        if reason != "completed":
            self._observation_idle = False
            self._observation_speech_until = 0.
        if self.workspace is not None and hasattr(self, "speaker_policy"):
            ws = self.workspace
            handle = getattr(ws, "_speaker_first_deadline_handle", None)
            if handle is not None:
                handle.cancel()
                ws._speaker_first_deadline_handle = None
            hard_boundary = getattr(ws, "hard_closed", False) and reason == "interrupted" and ws.turn_id in self.speaker_policy.turns
            self.speaker_policy.close_turn(ws.turn_id, completed=reason == "completed" or hard_boundary, reason=reason)
        # Input cleanup never blocks/cancels the independently owned output.
        ws = self.workspace
        if reason != "completed" and ws is not None:
            ws._enhancement_invalidated = True
            self._enhancement_streams = {key: value for key, value in getattr(self, "_enhancement_streams", {}).items()
                                        if value["workspace"] is not ws}
        if reason != "completed":
            self._cancel_tts_hold_fallback()
        if reason != "completed":
            await self._cancel_tts_prewarm(ws.turn_id if ws else None)
        admitted = ((self.speaker_policy.admitted_text(ws.turn_id) if getattr(ws, "speaker_mode", "off") == "filter"
                     else ws.final_text or ws.raw_partial) if ws is not None else "")
        if record and ws and not ws.history_committed and admitted.strip():
            await self._ensure_workspace_episode(ws)
            self.history.commit_input(ws.turn_id, admitted)
            record = self.history.append_record({
                "turn_id": ws.turn_id, "transcript": admitted,
                "delivery": {"termination": reason, "status": "none"},
                "conversation_id": ws.episode_id,
            })
            ws.history_committed = True
            # A turn cancelled before its transcript became final has no line
            # yet; this is its one line, created where the capture stopped.
            self._record_user_turn(
                ws,
                text=admitted,
                status=reason,
                delivery={"termination": reason, "status": "none"},
                termination=reason,
            )
            await self._detail("turn.completed", **{k: v for k, v in record.to_payload().items()
                                                     if k != "turn_id"})
        self.workspace = None
        self.turns.invalidate()
        self._active_input = False
        if reason not in {"completed", "stopped"}:
            # Dropping the active Agent request belongs to lifecycle boundaries
            # (reset/failed/close/confirmed barge-in).  ``stopped`` is the
            # microphone boundary: a reply that is already being generated or
            # queued still has to be heard, so it is closed by input scope
            # instead of being cancelled.
            self.episode.cancel_active_request(reason)
        self._stop_generation()  # Cancelled work is already tracked; input must not await its network cleanup.
        for sub_id in self._sub_parts:
            try:
                self._queue_asr(sub_id)
            except asyncio.QueueFull:
                pass
        self._sub_parts.clear()
        self._sub_finals.clear()
        self._resume_started = None
        self._speech_samples = 0
        self._speech_start_sample = self._speech_end_sample = None
        self._vad_origin = None
        self._vad_generation += 1
        self._reset_vad_pending = True

    def _on_playback_started(self, key):
        wake = getattr(self, "_wake_preparation", None)
        if wake is not None and key == f"cue-{wake.source_id}":
            wake.workspace.timings.setdefault("wake_cue_first_pcm", time.monotonic())
            logger.info("controller.wake_cue_started source_id=%s delay_ms=%.3f",
                        wake.source_id, (time.monotonic() - wake.workspace.timings["wake_detected"]) * 1000)
            return
        self.output.playback_started(key)

    async def _handle_asr_disconnect(self):
        self._revoke_asr_stream()
        self._cancel_tts_hold_fallback()
        await self.episode.speech_activity(None, interrupt_reason="input_unavailable")
        await self.output.cancel_all_confirmed("input_unavailable")
        await super()._handle_asr_disconnect()

    async def _error(self, code, message, *, recoverable, turn_id=None):
        if not recoverable or code == "AUDIO_PIPELINE_FAILED":
            self._cancel_tts_hold_fallback()
            await self._cancel_wake_preparation()
            if self.workspace is not None:
                await self._cancel_turn(reason="failed", record=True)
            await self.episode.end("fatal_error")
            await self.episode.speech_activity(None, interrupt_reason="input_unavailable")
        await super()._error(code, message, recoverable=recoverable, turn_id=turn_id)

    async def stop_listening(self):
        self.state.listening = False  # 先撤销输入准入，再等待原生任务退出。
        self.state.response_latency.clear()
        await self._stop_enhancements()
        self._ensure_speaker_policy()
        """Stop microphone input without cancelling the Agent output scope.

        Listening is an input boundary.  The Agent episode and its FIFO TTS
        output may already contain a response that still needs to be heard,
        so closing the episode here would incorrectly cancel that response.
        Full output teardown remains owned by reset/close/error paths.
        """
        self._cancel_tts_hold_fallback()
        await self._cancel_early_silence()
        self.state.listening = False
        if self.workspace is not None:
            await self._cancel_turn(reason="stopped", record=True)
        self.speaker_policy.clear()
        self._speaker_published.clear()
        self._speaker_pending_audio.clear()
        if not self.episode.closed:
            await self.episode.speech_activity(None)
        # No new turn may be dispatched for the closed input scope, but the
        # request already in flight and everything in the TTS FIFO survives.
        close_input_scope = getattr(self.episode, "close_input_scope", None)
        if callable(close_input_scope):
            close_input_scope()
        # A response queued while the user was speaking waits behind the
        # pre-playback hold.  Releasing it here is what lets the surviving
        # output actually be heard after the microphone stopped.
        release_held = getattr(getattr(self, "output", None), "release_held", None)
        if callable(release_held):
            release_held()
        await self._cancel_tts_prewarm()
        await super().stop_listening()

    async def reset_session(self):
        """End the active Agent task while keeping microphone listening alive."""
        self.state.response_latency.clear()
        self._revoke_asr_stream()
        self._input_resetting = True  # 重置期间暂停音频准入，采集循环仍继续消耗帧。
        try:
            await self._reset_session_state()
        finally:
            self._input_resetting = False

    async def _reset_session_state(self):
        await self._stop_enhancements(clear=True)
        """在音频准入暂停期间完成会话及输入边界清理。"""
        self._cancel_tts_hold_fallback()
        self._ensure_speaker_policy()
        self._activation_generation = getattr(self, "_activation_generation", 0) + 1
        await self._cancel_wake_preparation()
        await self._cancel_early_silence()
        if self.workspace is not None:
            await self._cancel_turn(reason="reset", record=True)
        self.speaker_policy.clear()
        self._speaker_published.clear()
        self._speaker_pending_audio.clear()
        if not self.episode.closed:
            await self.episode.speech_activity(None, interrupt_reason="reset")
            await self.episode.end("reset")
        await self.output.close()
        self._committed_workspaces.clear()
        await self._cancel_tts_prewarm()
        if getattr(self, "hotwords", None) is not None:
            self.hotwords.clear()
        close_tts = getattr(self.tts, "close", None)
        if callable(close_tts):
            await close_tts()
        self._endpoint_context = None
        self.barge_in_gate.reset()
        if self.vad is not None:
            self.vad.reset()
        if self.audio_processor is not None:
            self.audio_processor.reset()
        await self._stop_speaker_sensor()
        self._clear_owner_barge_candidate()
        self._owner_barge_expired = False
        self.state.clear_current()
        self.state.agent = {}
        if self.wake_always_on and self.state.listening:
            if self.state.input_owner == "asr":
                await self._return_to_kws(self._activation_generation)
                return
            if self.kws is not None:
                self.kws.reset()
            await self._reset_owner_boundary()
        if self.state.listening and self.state.input_owner == "asr":
            self._grant_asr_stream()
        await self._state_event(TerminalState.IDLE, listening=self.state.listening)

    async def close(self):
        self._input_resetting = True  # 关闭期间不允许建立新的用户输入。
        self.state.response_latency.clear()
        prewarm = getattr(self, "_llm_prewarm_task", None)
        if prewarm is not None:
            prewarm.cancel()
            await asyncio.gather(prewarm, return_exceptions=True)
        self._cancel_tts_hold_fallback()
        self._ensure_speaker_policy()
        self._activation_generation = getattr(self, "_activation_generation", 0) + 1
        await self._cancel_wake_preparation()
        if self.workspace is not None:
            await self._cancel_turn(reason="stopped", record=True)
        self.speaker_policy.clear()
        self._speaker_published.clear()
        self._speaker_pending_audio.clear()
        if not self.episode.closed:
            await self.episode.speech_activity(None, interrupt_reason="stopped")
            await self.episode.stop()
        await self._cancel_tts_prewarm()
        close_tts = getattr(self.tts, "close", None)
        try:
            if callable(close_tts):
                await close_tts()
        finally:
            await super().close()
