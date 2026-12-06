from __future__ import annotations

import asyncio
from copy import deepcopy
from collections import deque, OrderedDict
from contextlib import aclosing, nullcontext
import json
import inspect
import logging
import time
import unicodedata
from uuid import uuid4

from .scheduler import AgentDecisionScheduler
from .streamed_speech import StreamedSpeechAdmissionState, queue_streamed_speech
from .decision_application import ProtocolError, apply_decision_v06
from .context_builder import AgentContextMixin
from .deferred_speech import DeferredSpeechMixin
from .runtime_events import RecoverySignal, HeartbeatPulse, EpisodeHeartbeatClock
from .prompts import (
    PROMPT, DEEP_THINKING_PROMPT,
    PERSONA_DOCUMENT_POLICY, SECONDARY_MAILBOX_PROMPT,
    FINAL_SILENCE_PROMPT, KWS_WAKE_PROMPT,
)
from .options import AgentOptions
from .listening import ListeningRequests
from .context_audit import projection_metrics, queue_context_snapshot
from .display_decision import DISPLAY_INACTIVE, DISPLAY_RULES
from .decision_envelope import (
    Action, ActionContractError, DecisionEnvelope, EnvelopeError, SpeechDecisionEnvelopeStream,
    envelope_error_diagnostics, json_structure_fingerprint,
    parse_compatible_decision_envelope, provider_schema_diagnostics,
)
from .persona import PersonaDocumentLoader, PersonaDocuments
from .sentences import map_refinement
from ..session.context import (
    CURRENT_USER_INPUT_TYPE, FINAL_OUTPUT_CONSTRAINT, OUTPUT_CONSTRAINT_KIND,
    VOICE_REQUEST_CONTEXT_TYPE, CurrentInput, LLMContextProjector,
    consolidate_request_tail,
)
from ..session.context_frames import ContextFrame, ContextLane
from .. import request_audit
from ..core.response_latency import INPUT_EVENTS
from ..session.runtime import ConversationRuntime
from ..shadow_agent.contracts import DurableVoiceEvent, ShadowEvent, parse_shadow_wake


logger = logging.getLogger(__name__)





def _heard_delivery(value) -> dict | None:
    """Sanitize one played-and-heard delivery fact for the request tail.

    Only the audible text and its settlement kind cross the model boundary;
    speech, request and turn identifiers are execution-layer data and must
    never reach the provider (see the context cache contract).
    """

    if not isinstance(value, dict):
        return None
    heard = str(value.get("heard_text") or "").strip()
    status = str(value.get("status") or "").strip()
    if not heard and status != "unknown":
        return None
    fact = {"heard_text": heard}
    if status:
        fact["status"] = status
    if status == "unknown":
        uncertain = str(value.get("uncertain_text") or "").strip()
        if uncertain:
            fact["uncertain_text"] = uncertain
    termination = str(value.get("termination") or "").strip()
    if termination:
        fact["termination"] = termination
    return fact


def semantic_text(text: str) -> str:
    """Return a comparison form for ASR refinements.

    ASR engines commonly disagree about spaces and sentence punctuation in
    Chinese.  Those display-only changes should not wake the agent.  Removing
    every punctuation code point, however, turns values such as ``-1.5`` into
    ``15`` and corrupts paths, URLs and identifiers.  Keep punctuation when it
    is attached to an ASCII token, and only discard the small set of ordinary
    sentence separators when they sit between non-ASCII prose characters.
    """

    def ascii_token(value: str) -> bool:
        return bool(value) and value.isascii() and value.isalnum()

    sentence_marks = set("，。！？；、,!?;.")
    result: list[str] = []
    for index, char in enumerate(text):
        previous = text[index - 1] if index else ""
        following = text[index + 1] if index + 1 < len(text) else ""
        if char.isspace():
            # Spaces inside an ASCII name/path remain meaningful; spaces used
            # to separate Chinese words remain display-only.
            if ascii_token(previous) and ascii_token(following):
                result.append(char)
            continue
        if unicodedata.category(char).startswith("P") and char in sentence_marks:
            if not (ascii_token(previous) or ascii_token(following)):
                continue
        result.append(char)
    return "".join(result)




from .screen_input import ScreenInputMixin


class AgentEpisodeRuntime(ScreenInputMixin, DeferredSpeechMixin, AgentContextMixin):
    # Tool adapters already bound the provider response, but a search can
    # still contain several thousand characters of snippets and links.  Keep
    # the model-facing protocol bounded without changing the cached result or
    # the trace payload used for diagnostics.
    CONTEXT_TOOL_RESULT_CHARS = 4096
    CONTEXT_ASSISTANT_CONTENT_CHARS = 4000

    def __init__(self, provider, registry, output, emit, *, conversation: ConversationRuntime, ledger,
                 options=None, tools_enabled=True, reasoning_mode="fast", persona_config=None,
                 custom_instructions_provider=None, instruction_matcher=None,
                 shadow_waker=None, on_final_system_check_settled=None,
                 can_dispatch_final_silence=None,
                 defer_silence_until_output=False, continuity_document_provider=None,
                 on_user_activity=None, on_silence_anchor=None,
                 on_speaker_heartbeat=None, admit_user_turn=None, defer_user_turn=None):
        self.provider, self.registry, self.output, self.emit = provider, registry, output, emit
        self.response_latency = None
        self.quiet_policy = None
        self.deferred_capture = None
        self.deferred_append = None
        self._deferred_outputs = []
        self._deferred_seen = set()
        self.options = options or AgentOptions()
        self.tools_enabled = tools_enabled
        self._screen_pending = None  # 待认领的双图包。
        self._screen_context_packet = None  # 当前请求的双图附件。
        self._screen_requests = {}  # 原请求及重试引用。
        self._screen_error = ""
        self._screen_task = None
        self._research_read_pages = set()  # 当前会话已受理的逻辑阅读请求；重放不重复执行。
        if reasoning_mode not in {"fast", "deep"}:
            raise ValueError("reasoning_mode（运行模式）必须是 fast（快速）或 deep（深度）")
        self.reasoning_mode = reasoning_mode  # reasoning_mode（运行模式）：后续请求使用的快速或深度选择。
        self.conversation = conversation
        self.ledger = ledger
        self.listening = ListeningRequests(ledger.secondary_mailbox)
        self._listening_by_identity: dict[tuple, dict] = {}  # 每次请求冻结的关注状态及作用域。
        self._retry_listening_by_turn: dict[str, dict] = {}  # 原逻辑请求的关注快照。
        self.shadow_waker = shadow_waker
        self.on_final_system_check_settled = on_final_system_check_settled
        self.can_dispatch_final_silence = can_dispatch_final_silence
        self.continuity_document_provider = continuity_document_provider
        self.on_user_activity = on_user_activity
        self.on_silence_anchor = on_silence_anchor
        self.on_speaker_heartbeat = on_speaker_heartbeat
        self.admit_user_turn = admit_user_turn
        self.defer_user_turn = defer_user_turn  # defer_user_turn（身份待定时保留输入、暂缓派发）。
        # This is enabled only for the resident-KWS product mode.  Ordinary
        # sessions retain the historical behavior where the finalized input
        # itself arms the silence window.
        self.defer_silence_until_output = bool(defer_silence_until_output)
        self.context_projector = LLMContextProjector()
        self.persona_loader = PersonaDocumentLoader(persona_config) if persona_config is not None else None
        self.persona_documents = PersonaDocuments()
        self.custom_instructions_provider = custom_instructions_provider
        self.custom_instructions = []
        self.instruction_matcher = instruction_matcher  # 指令检索：只返回内部条目标识。
        self._instruction_candidates_by_turn = OrderedDict()  # 原逻辑请求的冻结模型投影，最多 64 轮。
        self.scheduler = AgentDecisionScheduler(self.options)
        self.episode_id = None
        self.agent_step_id = None
        self.user_speaking = None
        self.state = "IDLE"
        self.current_action = None
        # Set only while one completed model envelope is being applied.  It
        # keeps the public/private apply method signature stable for adapters
        # and tests while narrowing completed-speech continuation to an ASR
        # reassessment request.
        self._applying_transcript_reassessment = False
        self.inputs = {}
        self.trace = deque(maxlen=self.options.trace_limit)
        self.outputs = deque(maxlen=self.options.output_limit)
        self._last_model_speak_snapshot = {}  # 原始输出边界快照，仅本地确认使用。
        self._applying_speech_admission = None  # 当前请求的播报受理状态。
        self._last_model_speak_state = {
            "state": "empty", "owner_scope": "none", "continuation_mode": "none",
        }
        self._completed_speech_ids: set[str] = set()
        self.pending = set()
        self._secondary_version_start = self.ledger.secondary_mailbox.version  # 本轮全来源登记计数起点。
        self._secondary_consumed_normal = 0  # 普通请求消费的来源数。
        self._secondary_consumed_check = 0  # 二等评估消费的来源数。
        self._secondary_cleared_final = 0  # 最终静默检查清理的来源数。
        self._secondary_dispatched = 0  # 二等评估派发次数。
        self._secondary_skipped_speaking = 0  # 因用户讲话跳过的检查次数。
        self._secondary_skipped_busy = 0  # 因忙碌或退避跳过的检查次数。
        self._scheduled_wakes: list[dict] = []
        self._pending_since: float | None = None
        self._pending_transcript_turn_id: str | None = None
        self.event_inbox = deque(maxlen=128)
        self.queue = asyncio.Queue(maxsize=1)
        self.heartbeat_queue = asyncio.Queue(maxsize=1)
        self._heartbeat_clock: EpisodeHeartbeatClock | None = None
        self._heartbeat_episode_generation = 0
        self._heartbeat_generated = 0
        self._heartbeat_delivered = 0
        self._heartbeat_coalesced = 0
        self.runner = None
        self.last_reasoning = None
        self.delay_task = None
        self.input_scope_closed = False
        self.recovery_queue: deque[RecoverySignal] = deque()
        self.deferred_recovery_feedback: deque[RecoverySignal] = deque(maxlen=4)
        self.minor_protocol_feedback: deque[dict[str, str]] = deque(maxlen=8)
        self.active_recovery: RecoverySignal | None = None
        self.last_llm_completed_at: float | None = None
        self.scheduler_last_dispatch_at: float | None = None
        self._last_heartbeat_timing = None
        self.backoff_until = 0.0
        self.backoff_step = 0
        self.voice_activation_task = None
        self.active_request = None
        self._dispatch_task = None
        self.active_request_kinds: set[str] = set()
        self.active_request_identity = None
        self.active_request_source_turn_id = None
        self.active_dispatch_context: dict | None = None
        # Advances only when a new microphone speech interval begins.  The
        # scheduler generation intentionally waits for finalized/refined ASR,
        # but an unplayed system-check answer must become stale earlier: it
        # must never be released behind a newer user utterance merely because
        # that utterance's ASR final has not arrived yet.
        self._user_speech_epoch = 0
        self._system_check_turn_ids: set[str] = set()
        self._system_check_output_turn_ids: set[str] = set()
        self._system_check_speeches: dict[str, dict] = {}
        self._immediate_system_check: dict | None = None
        self._final_system_checks: dict[str, dict] = {}
        self._settled_final_system_checks: set[str] = set()
        self._pending_silence_anchor: dict | None = None
        self._speech_transactions_by_request: dict[str, set[str]] = {}
        self.closed = False
        self.request_count = 0
        self.active_request_count = 0
        self.max_request_concurrency = 0
        self.request_started_at = None
        self.last_turn_id = None
        # A model step can finish after a newer input has become the live
        # turn.  Keep the source turn alongside the step identity so late
        # traces cannot inherit ``last_turn_id`` from that newer input.
        self._identity_turns: dict[tuple, str | None] = {}
        self._request_audits: OrderedDict[tuple, request_audit.RequestAudit] = OrderedDict()  # 有界请求计时索引。
        self.input_finished_at: dict[str, float] = {}
        self._trace_seq = 0
        self.context_limited = False
        self.context_limit_reason = None
        self.context_compacted = False
        self.context_compaction = {}
        self.context_chars = 0
        self.context_token_estimate = 0
        self.context_usage_percent = 0.0
        self._context_budget_epoch = None
        self._context_budget_owner = None
        self.provider_prompt_tokens = None
        self.provider_input_tokens = None
        self.provider_cached_tokens = None
        self.provider_cache_miss_tokens = None
        self.provider_cache_hit_ratio = None
        self.static_context_digest = None
        self.history_context_digest = None
        self.observation_context_digest = None
        self.schema_digest = None
        self._history_prefix: list[dict] = []
        self._closed_model_turns: set[str] = set()
        self._retry_model_context: dict | None = None  # 仅持有当前逻辑请求的完整重试快照。
        self._background_tools: set[asyncio.Task] = set()
        self._recovery_attempts_by_turn: dict[str, int] = {}
        self._transport_retry_attempts_by_turn: dict[str, int] = {}
        self._retry_shadow_information_by_turn: dict[str, dict] = {}
        self._retry_secondary_by_turn: dict[str, dict] = {}  # 原逻辑请求冻结的二等进度。
        self._retry_system_check: dict | None = None  # 二等评估传输重试的原始场景和所有权。
        self._frozen_action_definitions: tuple[dict, ...] | None = None
        self._frozen_tool_catalog: tuple[dict, ...] | None = None
        self._frozen_decision_schema: dict | None = None
        self._static_frame_cache = None
        self._stable_digest_cache = {}
        self._history_digest_state = None
        self._pending_output_cancellations: set[asyncio.Task] = set()

    def _ensure_runner(self) -> None:
        if self.closed or self.episode_id is None:
            return
        if self._heartbeat_clock is None:
            clock = self._start_heartbeat_clock_sync()
            if clock is not None:
                asyncio.create_task(self.log(
                    "SCHEDULER_HEARTBEAT_THREAD_STARTED",
                    episode_generation=clock.episode_generation,
                    interval_ms=int(round(self.scheduler.interval * 1000)),
                ))
        if self.runner is None or self.runner.done():
            self.runner = asyncio.create_task(self._run(), name="agent-episode")

    def _receive_heartbeat_pulse(self, pulse: HeartbeatPulse) -> None:
        """Publish one clock pulse into the loop-owned capacity-one mailbox."""

        if (
            self.closed or self.episode_id is None
            or pulse.episode_generation != self._heartbeat_episode_generation
        ):
            try:
                asyncio.get_running_loop().create_task(self.log(
                    "SCHEDULER_HEARTBEAT_STALE",
                    episode_generation=pulse.episode_generation,
                    pulse_sequence=pulse.sequence,
                ))
            except RuntimeError:
                pass
            return
        # The optional speaker sampler is a one-shot child of this clock,
        # never another periodic scheduler or a blocker of the Agent mailbox.
        if callable(self.on_speaker_heartbeat):
            try:
                self.on_speaker_heartbeat(pulse)
            except Exception:
                logger.exception("speaker.heartbeat_schedule_failed")
        self._heartbeat_generated = max(self._heartbeat_generated, pulse.sequence)
        coalesced = pulse.coalesced_count
        if self.heartbeat_queue.full():
            try:
                previous = self.heartbeat_queue.get_nowait()
            except asyncio.QueueEmpty:
                previous = None
            if isinstance(previous, HeartbeatPulse):
                coalesced += previous.coalesced_count + 1
        delivered = HeartbeatPulse(
            episode_generation=pulse.episode_generation,
            sequence=pulse.sequence,
            scheduled_at=pulse.scheduled_at,
            coalesced_count=coalesced,
        )
        self.heartbeat_queue.put_nowait(delivered)
        self._ensure_runner()

    def _start_heartbeat_clock_sync(self):
        if self._heartbeat_clock is not None:
            return None
        self._heartbeat_episode_generation += 1
        generation = self._heartbeat_episode_generation
        loop = asyncio.get_running_loop()
        first_deadline = self.scheduler.start_heartbeat(time.monotonic())
        clock = EpisodeHeartbeatClock(
            interval=self.scheduler.interval,
            first_deadline=first_deadline,
            episode_generation=generation,
            loop=loop,
            callback=self._receive_heartbeat_pulse,
        )
        self._heartbeat_clock = clock
        try:
            clock.start()
        except Exception as exc:
            self._heartbeat_clock = None
            logger.exception("agent.heartbeat_thread_start_failed")
            asyncio.create_task(self.log(
                "SCHEDULER_HEARTBEAT_THREAD_ERROR",
                episode_generation=generation,
                phase="start",
                error_type=type(exc).__name__,
            ))
            return None
        return clock

    async def _start_heartbeat_clock(self) -> None:
        clock = self._start_heartbeat_clock_sync()
        if clock is None:
            return
        await self.log(
            "SCHEDULER_HEARTBEAT_THREAD_STARTED",
            episode_generation=clock.episode_generation,
            interval_ms=int(round(self.scheduler.interval * 1000)),
        )

    async def _stop_heartbeat_clock(self) -> None:
        clock = self._heartbeat_clock
        if clock is None:
            return
        self._heartbeat_clock = None
        clock.stop()
        await asyncio.to_thread(clock.join)
        while not self.heartbeat_queue.empty():
            try:
                self.heartbeat_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        await self.log(
            "SCHEDULER_HEARTBEAT_THREAD_STOPPED",
            episode_generation=clock.episode_generation,
            thread_alive=clock.alive,
        )
        if clock.alive:
            await self.log(
                "SCHEDULER_HEARTBEAT_THREAD_ERROR",
                episode_generation=clock.episode_generation,
                phase="stop",
                error_type="join_timeout",
            )

    def snapshot(self, *, include_history=True):
        value = {"conversation_id": self.episode_id, "trace_id": self.agent_step_id,
                "request_id": self.agent_step_id,
                "agent_busy": self.state not in {"IDLE", "WAITING_EVENT"},
                "user_speaking": self.user_speaking,
                 "current_action": self.current_action, "request_count": self.request_count,
                 "max_request_concurrency": self.max_request_concurrency,
                 "playback_state": self.output.status,
                 "active_speech": getattr(self.output, "active_snapshot", None),
                 "speech_queue": getattr(self.output, "queue_snapshot", []),
                 "speak_snapshot": getattr(self.output, "speak_snapshot", {"queue_status": "empty", "text_only_queue": True}),
                 "recovery_pending": len(self.recovery_queue),
                 "reasoning": self.last_reasoning,
                  "reasoning_mode": self.reasoning_mode,
                  "scheduler": self.scheduler.snapshot(),
                  "secondary_mailbox": {  # 二等信箱诊断，不进入模型语义历史。
                      "pending_sources": sorted(self._secondary_pending),  # 待评估来源。
                      "pending_count": len(self._secondary_snapshot()),  # 待评估条目数。
                      "latest_version": self.ledger.secondary_mailbox.version,  # 全部来源最新本地版本。
                      "listening_request": {**self.listening.snapshot(), "injected": self.listening.injected,
                                            "truncated": self.listening.truncated, "cleared": self.listening.cleared},
                      "enqueued": self.ledger.secondary_mailbox.version - self._secondary_version_start,  # 全来源登记变化数。
                      "consumed_normal": self._secondary_consumed_normal,  # 普通请求消费数。
                      "consumed_check": self._secondary_consumed_check,  # 二等请求消费数。
                      "cleared_final": self._secondary_cleared_final,  # 最终静默清理数。
                      "dispatched": self._secondary_dispatched,  # 二等派发次数。
                      "skipped_speaking": self._secondary_skipped_speaking,  # 讲话跳过次数。
                      "skipped_busy": self._secondary_skipped_busy,  # 忙碌跳过次数。
                  },
                  "heartbeat": {
                      "episode_generation": self._heartbeat_episode_generation,
                      "generated": self._heartbeat_generated,
                      "delivered": self._heartbeat_delivered,
                      "coalesced": self._heartbeat_coalesced,
                      "timer_thread_alive": bool(
                          self._heartbeat_clock and self._heartbeat_clock.alive
                      ),
                  }}
        value.update(context_limited=self.context_limited,
                    context_limit_reason=self.context_limit_reason,
                    context_compacted=self.context_compacted,
                    context_compaction=dict(self.context_compaction),
                    context_chars=self.context_chars,
                    context_limit_tokens=self.options.max_context_tokens,
                    context_token_estimate=self.context_token_estimate,
                    provider_prompt_tokens=self.provider_prompt_tokens,
                    provider_input_tokens=self.provider_input_tokens,
                    provider_cached_tokens=self.provider_cached_tokens,
                    provider_cache_miss_tokens=self.provider_cache_miss_tokens,
                    provider_cache_hit_ratio=self.provider_cache_hit_ratio,
                    static_context_digest=self.static_context_digest,
                    # 兼容原诊断字段；分区后它只表示不可变交流历史。
                    history_context_digest=self.history_context_digest,
                    interaction_context_digest=self.history_context_digest,
                    observation_context_digest=self.observation_context_digest,
                    schema_digest=self.schema_digest,
                    context_usage_percent=round(self.context_usage_percent, 1))
        if include_history:
            value.update(trace=list(self.trace), outputs=list(self.outputs))
        return value

    async def log(self, kind, *, identity=None, turn_id=None, **payload):
        self._trace_seq += 1
        source = identity or self.identity()
        source_turn_id = self._identity_turns.get(source, self.last_turn_id)
        item = {"trace_seq": self._trace_seq, "kind": kind, "conversation_id": source[0],
                "trace_id": source[1], "request_id": source[1],
                "turn_id": source_turn_id if turn_id is None else turn_id,
                "at": time.time(), **payload}
        audit = self._request_audits.get(source)
        if audit is not None:
            item.update({key: value for key, value in audit.metadata().items()
                         if key in {"request_attempt_id", "response_scope", "user_response"}})
        self.trace.append(item)
        if kind in {"SCHEDULER_TICK", "TTS_PLAYBACK_COMPLETED", "USER_INPUT_FINALIZED",
                    "USER_INPUT_REFINED", "USER_INPUT_RELEASED_BATCH"}:
            from ..speaker.audit import audit as speaker_audit
            speaker_audit(kind+"（对话调度时间线）", turn_id=item["turn_id"], request_id=source[1],
                  **{key: value for key, value in payload.items() if key in {
                      "source", "source_revision", "input_finished_at", "speech_id", "count", "activation_id"}})
        # WebSocket debug logging deliberately avoids payloads, which made a
        # production incident impossible to attribute from server logs.  Log
        # the small, non-content control-plane subset needed to reconstruct
        # Agent wakeups and output gates.  User/assistant/tool text and tool
        # arguments remain confined to the bounded in-memory trace.
        if kind == "LLM_SPEAK_CONTEXT":
            logger.info(
                "agent.speak_context episode_id=%s request_id=%s turn=%s state=%s owner_scope=%s "
                "continuation_mode=%s committed_prefix_chars=%s current_clause_chars=%s "
                "prefetched_clause_chars=%s revisable_tail_chars=%s planned_chars=%s locked_chars=%s "
                "heard_chars=%s active_same_turn=%s speech_id=%s",
                source[0], source[1], item["turn_id"], payload.get("speak_state"),
                payload.get("owner_scope"), payload.get("continuation_mode"),
                payload.get("committed_prefix_chars"), payload.get("current_clause_chars"),
                payload.get("prefetched_clause_chars"), payload.get("revisable_tail_chars"),
                payload.get("planned_chars"), payload.get("locked_chars"), payload.get("heard_chars"),
                payload.get("active_same_turn"), payload.get("speech_id"),
            )
        elif kind in {"SPEECH_REVISED", "SPEECH_REVISION_REJECTED", "SPEECH_REVISION_NOOP"}:
            # 字符数均为 Unicode（统一字符编码）码点数，不输出实际语音文本。
            logger.info(
                "agent.speech_revision kind=%s episode_id=%s request_id=%s turn=%s speech_id=%s "
                "context_locked_chars=%s apply_locked_chars=%s new_tail_chars=%s reason=%s",
                kind, source[0], source[1], item["turn_id"], payload.get("speech_id"),
                payload.get("context_locked_chars"), payload.get("apply_locked_chars"),
                payload.get("new_tail_chars"), payload.get("reason"),
            )
        elif kind in {"SPEECH_PREFIX_RECONCILED", "CROSS_TURN_SPEECH_PREFIX_STRIPPED"}:
            logger.info(
                "agent.speech_prefix kind=%s episode_id=%s request_id=%s turn=%s baseline_source=%s "
                "baseline_chars=%s new_chars=%s suffix_chars=%s stripped=%s reason=%s speech_id=%s",
                kind, source[0], source[1], item["turn_id"], payload.get("baseline_source"),
                payload.get("baseline_chars"), payload.get("new_chars"), payload.get("suffix_chars"),
                payload.get("stripped"), payload.get("reason"), payload.get("speech_id"),
            )
        elif kind in {
            "AGENT_INVOKED", "SPEAK_REQUESTED", "SPEAK_ACCEPTED", "SPEAK_BLOCKED",
            "WAIT", "TTS_EMPTY_AUDIO", "TTS_EMPTY_AUDIO_RETRY_FAILED", "TTS_STARTED",
            "TTS_HELD", "TTS_RELEASED",
            "TTS_COMPLETED", "TTS_INTERRUPTED", "TTS_FAILED",
            "TTS_SEGMENT", "TTS_PLAYBACK_STARTED", "TTS_PLAYBACK_ENDED",
            "USER_SEGMENT_UPDATED", "USER_INPUT_FINALIZED", "USER_INPUT_REFINED",
            "SPEECH_STARTED", "SPEECH_ENDED", "ENDPOINT_CANDIDATE",
            "BARGE_IN_CONFIRMED", "BARGE_IN_CANDIDATE_STARTED", "BARGE_IN_CANDIDATE_CLEARED",
            "BARGE_IN_REJECTED", "AGENT_ERROR", "ASSISTANT_CONTENT_DISCARDED",
            "TTS_REPLACED", "TTS_REPLACE_FAILED", "TTS_PREWARM_REQUESTED", "TTS_PREWARM_READY",
            "TTS_PREWARM_FAILED", "TTS_PREWARM_FALLBACK",
            "SPEAK_CONFIRMATION_MISSING", "SPEAK_PROTOCOL_ERROR", "TOOL_PROTOCOL_ERROR",
            "LLM_RECOVERY_QUEUED", "LLM_RECOVERY_STARTING", "LLM_RECOVERY_STARTED", "LLM_RECOVERY_FAILED",
            "LLM_RECOVERY_COMPLETED", "LLM_DISPATCHED", "LLM_COALESCED",
            "LLM_ACTIVE_REQUEST_FINISHED",
            "SCHEDULER_ARMED", "SCHEDULER_EVENT_ENQUEUED",
            "SCHEDULER_ANCHOR_DEFERRED", "SCHEDULER_ANCHOR_ACTIVATED",
            "SCHEDULER_ANCHOR_WAITING_FOR_OUTPUT", "TTS_PLAYBACK_COMPLETED",
            "SCHEDULER_TICK", "SCHEDULER_FORCED_COVERED", "SCHEDULER_FORCED_RESOLVED",
            "SCHEDULER_FINAL_PENDING", "SYSTEM_CHECK_SUPERSEDED", "SYSTEM_CHECK_STALE",
            "SCHEDULER_HEARTBEAT_DELAYED", "SCHEDULER_HEARTBEAT_COALESCED",
            "SCHEDULER_HEARTBEAT_STALE", "SCHEDULER_HEARTBEAT_THREAD_STARTED",
            "SCHEDULER_HEARTBEAT_THREAD_STOPPED", "SCHEDULER_HEARTBEAT_THREAD_ERROR",
            "SYSTEM_CHECK_ACTION_REJECTED",
            "SPEAK_BUSY_IGNORED", "SPEECH_REVISED", "SPEECH_REVISION_REJECTED", "SPEECH_REVISION_NOOP",
            "SPEECH_IDENTICAL_IGNORED",
            "SENTENCE_CREATED", "SENTENCE_REVISED", "SPEAK_STATE_CHANGED",
            "ACTION_STARTED", "ACTION_COMPLETED", "SPEAK_ENVELOPE_INVALID", "EMOTION_NORMALIZED",
            "LLM_EMPTY_OUTPUT", "LLM_OUTPUT_COMPAT_RECOVERED",
            "LLM_REQUEST_COMPLETED", "SSE_STREAM_INTEGRITY",
            "RESPONSES_INCOMPLETE", "LLM_OUTPUT_FILTERED", "LLM_PROVIDER_UNAVAILABLE",
            "OUTPUT_CANCELLED", "OUTPUT_REPLACED",
            "LLM_RECOVERY_EXHAUSTED", "LLM_TRANSPORT_RETRY_EXHAUSTED",
        }:
            logger.info(
                "agent.trace kind=%s episode_id=%s request_id=%s turn=%s events=%s reason=%s "
                "status=%s speech_id=%s code=%s attempts=%s limit=%s terminal=%s "
                "effort=%s classification=%s error=%s raw_chars=%s non_whitespace_chars=%s "
                "provisional_chars=%s partial_speech=%s json_syntax_valid=%s "
                "json_first=%s json_last=%s json_fenced=%s json_error_kind=%s "
                "json_error_pos=%s json_error_at_end=%s json_brace_balance=%s "
                "json_bracket_balance=%s json_string_open=%s json_top_type=%s "
                "json_has_speak=%s json_has_actions=%s json_top_key_count=%s repairs=%s "
                "context_digest=%s validation=%s action_count=%s "
                "error_layer=%s error_code=%s provider_schema_valid=%s local_contract_valid=%s "
                "sse_events=%s sse_malformed=%s sequence_missing=%s sequence_duplicate=%s "
                "sequence_non_increasing=%s sequence_jump=%s dispatch_kind=%s prompt_kind=%s "
                "scheduler_generation=%s window_index=%s owner_scope=%s system_check_id=%s lateness_ms=%s "
                "anchor_source=%s user_silence_monotonic=%s tts_playback_completed_monotonic=%s "
                "anchor_monotonic=%s",
                kind, source[0], source[1], item["turn_id"],
                payload.get("events"), payload.get("reason"), payload.get("status"), payload.get("speech_id"),
                payload.get("code"), payload.get("attempts"), payload.get("limit"),
                payload.get("terminal_kind"),
                payload.get("reasoning_effort"), payload.get("classification"), payload.get("error"),
                payload.get("raw_chars"), payload.get("non_whitespace_chars"),
                payload.get("provisional_chars"), payload.get("partial_speech"),
                payload.get("json_syntax_valid"), payload.get("json_first"),
                payload.get("json_last"), payload.get("json_fenced"),
                payload.get("json_error_kind"), payload.get("json_error_pos"),
                payload.get("json_error_at_end"), payload.get("json_brace_balance"),
                payload.get("json_bracket_balance"), payload.get("json_string_open"),
                payload.get("json_top_type"), payload.get("json_has_speak"),
                payload.get("json_has_actions"), payload.get("json_top_key_count"),
                payload.get("repairs"),
                payload.get("context_digest"), payload.get("validation"), payload.get("action_count"),
                payload.get("error_layer"), payload.get("error_code"),
                payload.get("provider_schema_valid"), payload.get("local_contract_valid"),
                payload.get("sse_event_count"), payload.get("sse_malformed_count"),
                payload.get("sequence_missing_count"), payload.get("sequence_duplicate_count"),
                payload.get("sequence_non_increasing_count"), payload.get("sequence_jump_count"),
                payload.get("dispatch_kind"), payload.get("prompt_kind"),
                 payload.get("scheduler_generation"), payload.get("window_index"),
                 payload.get("owner_scope"), payload.get("system_check_id"), payload.get("lateness_ms"),
                 payload.get("anchor_source"), payload.get("user_silence_monotonic"),
                 payload.get("tts_playback_completed_monotonic"), payload.get("anchor_monotonic"),
            )
        with audit.phase("assembly_trace_publish") if audit is not None and "context_ready" not in audit.milestones else nullcontext():
            await self.emit("agent.trace", item)
            # A late output transaction must not rewrite the live snapshot.
            if source == self.identity():
                await self.emit("agent.episode", self.snapshot(include_history=False))

    def identity(self):
        return self.episode_id, self.agent_step_id

    def scope_active(self, identity):
        # Request identities are correlation only.  Input finalization,
        # refinement and tool completion never make an in-flight request
        # invalid.  Explicit stop/reset paths close the Episode or cancel the
        # request task instead.
        return (not getattr(self, "closed", False)
                and getattr(self, "episode_id", None) is not None
                and identity[0] == self.episode_id)

    # Compatibility alias for integrations that used the old gate callback.
    # It is a scope check only; it never compares input revisions or decides
    # that an ordinary event is stale.
    def valid(self, identity):
        return self.scope_active(identity)

    def _record_context_budget(self, tokens, owner, source_turn_id) -> None:
        manager = getattr(self.ledger, "_model_generation", None)
        if (self.closed or self.episode_id != owner[0] or self._context_budget_owner != owner
                or (manager is not None and manager.epoch != owner[2])):
            return
        self._context_budget_epoch = owner[2]
        if manager is not None:
            manager.measured_usage = (manager.epoch, tokens)
        self.context_token_estimate = tokens
        self.context_usage_percent = (
            tokens * 100 / self.options.max_context_tokens
            if self.options.max_context_tokens else 0.0
        )
        from .context_compaction import start_compaction
        start_compaction(self, source_turn_id)

    def _start_context_budget_fallback(self, provider, messages, schema, owner, source_turn_id) -> None:
        """请求已结束且无有效官方用量；后台估算不能延误下一次派发。"""
        if self.closed or self.episode_id != owner[0] or self._context_budget_owner != owner:
            return

        async def estimate():
            from .context_budget import estimate_context
            try:
                tokens = await asyncio.to_thread(estimate_context, provider, messages, schema)
                self._record_context_budget(tokens, owner, source_turn_id)
            except Exception as exc:
                logger.warning("agent.context_budget_failed error=%s", str(exc)[:200])

        task = asyncio.create_task(estimate(), name="context-budget-fallback")
        self._background_tools.add(task)
        task.add_done_callback(self._background_tools.discard)

    @staticmethod
    def _compact_audio_cues(value):
        if not isinstance(value, list):
            return []
        cues = []
        for cue in value[:96]:
            if not isinstance(cue, dict):
                continue
            compact = {}
            for key in ("text", "start", "end", "emotion", "score", "label", "type"):
                item = cue.get(key)
                if isinstance(item, str):
                    compact[key] = item[:160]
                elif isinstance(item, (int, float, bool)):
                    compact[key] = item
            if compact:
                cues.append(compact)
        if len(value) > len(cues):
            cues.append({"truncated": True, "total": len(value)})
        return cues

    def _context_inputs(self):
        result = {}
        for turn_id, value in self.inputs.items():
            if not isinstance(value, dict):
                continue
            item = {}
            for key in ("text", "refined_text", "refinement_available", "provisional_transcript", "final", "input_revision", "generation_id"):
                if key in value:
                    item[key] = value[key]
            cues = self._compact_audio_cues(value.get("audio_cues"))
            if cues:
                item["audio_cues"] = cues
            analysis = value.get("analysis")
            if isinstance(analysis, dict):
                compact_analysis = {}
                for lane in ("endpoint", "refine"):
                    details = analysis.get(lane)
                    if not isinstance(details, dict):
                        continue
                    compact_analysis[lane] = {
                        key: details[key]
                        for key in ("status", "model", "model_loaded", "fallback", "probability", "error")
                        if isinstance(details.get(key), (str, int, float, bool))
                    }
                if compact_analysis:
                    item["analysis"] = compact_analysis
            result[turn_id] = item
        return result

    def _context_outputs(self):
        result = []
        for output in list(self.outputs)[-8:]:
            delivery = output.get("delivery") if isinstance(output, dict) else None
            item = {
                key: output.get(key)
                for key in ("speech_id", "episode_id", "turn_id", "status", "generation_id", "kind")
                if isinstance(output, dict) and key in output
            }
            if isinstance(delivery, dict):
                item["delivery"] = {
                    key: value[:4000] if isinstance(value, str) else value
                    for key, value in delivery.items()
                    if key in {"status", "termination", "precision", "heard_text", "uncertain_text", "unheard_text"}
                }
            result.append(item)
        return result

    def refresh_custom_instructions(self, instructions) -> None:
        """refresh_custom_instructions（刷新自定义指令）：人格与资料只在新会话读取。"""
        if self.custom_instructions == instructions:
            return
        self.custom_instructions = [dict(item) for item in instructions]
        self._static_frame_cache = None
        self._stable_digest_cache.pop("static", None)
        # 后续请求重新计算前缀摘要；已经派发的请求保留其独立消息副本。
        # 历史前缀与动作目录的稳定性校验继续保留。
        self.static_context_digest = None

    async def prepare_context(self) -> None:
        """开始监听或切换输入时准备稳定历史、人格与动作合同，不启动心跳。"""
        def load_diagnostics():
            # 调度诊断依赖在监听激活节点加载，不留到首次 SCHEDULER_TICK。
            from ..speaker import audit

        async def prepare_history():
            await self.ledger.prepare_model_context()
            prepare = getattr(self.provider, "prepare_history_encoding", None)
            if callable(prepare):
                prepare(self.ledger._model_generation.project())

        async def prepare_static():
            if self._frozen_action_definitions is not None:
                return
            documents = (await asyncio.to_thread(self.persona_loader.load)
                         if self.persona_loader is not None else PersonaDocuments())
            if self._frozen_action_definitions is not None:
                return
            self.persona_documents = documents
            self.custom_instructions = (list(self.custom_instructions_provider())
                                        if callable(self.custom_instructions_provider) else [])
            definitions = (self.registry.action_definitions()
                           if self.tools_enabled and hasattr(self.registry, "action_definitions") else [])
            self._frozen_action_definitions = tuple(json.loads(json.dumps(item))
                                                    for item in definitions if isinstance(item, dict))
            self._frozen_tool_catalog = tuple(self._tool_catalog(self._frozen_action_definitions))
            self._frozen_decision_schema = self._decision_schema()
            prepare = getattr(self.provider, "prepare_request_encoding", None)
            if callable(prepare):
                prepare(self._static_context_frames(), self._frozen_decision_schema)

        preparation = [prepare_static(), prepare_history()]
        if not getattr(self, "_diagnostics_prepared", False):
            preparation.append(asyncio.to_thread(load_diagnostics))
        await asyncio.gather(*preparation)
        self._diagnostics_prepared = True

    async def ensure_episode(self, *, turn_id=None, text=None, **payload):
        """Create the Episode/input association without scheduling a request.

        Controllers use this while stopping a half-spoken turn so history can
        retain the stable Episode ID before the runtime is torn down.
        """
        if self.closed or self.episode_id is not None:
            if turn_id and text and self.episode_id:
                self.last_turn_id = turn_id
                previous = self.inputs.get(turn_id, {})
                self.inputs[turn_id] = {**previous, **payload, "text": text}
            return self.episode_id
        # System/action events can start a conversation without fabricating a
        # user turn.  Voice input remains the usual path, but it is no longer
        # the scheduler's only activation authority.
        if text is not None and not isinstance(text, str):
            return None
        # 正常输入已在激活节点准备；系统事件首次开启会话也复用同一准备入口。
        await self.prepare_context()
        if self.closed or self.episode_id is not None:
            if turn_id and text and self.episode_id:
                self.last_turn_id = turn_id
                previous = self.inputs.get(turn_id, {})
                self.inputs[turn_id] = {**previous, **payload, "text": text}
            return self.episode_id
        self.episode_id = self.conversation.conversation_id
        self.state = "WAITING_EVENT"
        self.inputs.clear()
        self._instruction_candidates_by_turn.clear()
        self.ledger.clear_shadow_progress(reset_seen=True)
        self._secondary_version_start = self.ledger.secondary_mailbox.version
        self._secondary_consumed_normal = 0
        self._secondary_consumed_check = 0
        self._secondary_cleared_final = 0
        self._secondary_dispatched = 0
        self._secondary_skipped_speaking = 0
        self._secondary_skipped_busy = 0
        # Request correlation is local to this Episode and is never consulted
        # to cancel an in-flight call.
        self.context_chars = 0
        self.context_token_estimate = 0
        self.context_usage_percent = 0.0
        self.context_compacted = False
        self.context_compaction = {}
        self.provider_prompt_tokens = None
        self.provider_input_tokens = None
        self.provider_cached_tokens = None
        self.provider_cache_miss_tokens = None
        self.provider_cache_hit_ratio = None
        self.static_context_digest = None
        self.history_context_digest = None
        self.observation_context_digest = None
        self.schema_digest = None
        self._history_prefix = []
        self._history_epoch = None
        self._summary_digest = None
        self._static_frame_cache = None
        self._stable_digest_cache = {}
        self._history_digest_state = None
        self._context_budget_epoch = None
        self._context_budget_owner = None
        self._closed_model_turns.clear()
        self._retry_model_context = None
        self.minor_protocol_feedback.clear()
        self.deferred_recovery_feedback.clear()
        self._recovery_attempts_by_turn.clear()
        self._transport_retry_attempts_by_turn.clear()
        self._retry_shadow_information_by_turn.clear()
        self._retry_secondary_by_turn.clear()
        self._retry_listening_by_turn.clear()
        self._retry_system_check = None
        self._heartbeat_generated = 0
        self._last_heartbeat_timing = None
        self._research_read_pages.clear()
        self._heartbeat_delivered = 0
        self._heartbeat_coalesced = 0
        self.registry.begin_turn(self.episode_id)
        prepare_capabilities = getattr(self.output, "schedule_speech_capabilities", None)
        if callable(prepare_capabilities):
            prepare_capabilities()
        if turn_id and text and text.strip():
            self.last_turn_id = turn_id
            self.inputs[turn_id] = {**payload, "text": text, "final": False}
        await self._start_heartbeat_clock()
        await self.log("EPISODE_STARTED")
        if self._scheduled_wakes:
            self._wake("SCHEDULED_WAKE")
        return self.episode_id

    async def schedule_system_check(self, prompt_kind: str, source_id: str,
                                    arm_silence: bool = False, immediate_dispatch: bool = False,
                                    **context) -> int | None:
        """Queue one system-owned check without fabricating a user input."""

        if prompt_kind != "kws_wake" or not isinstance(source_id, str) or not source_id:
            raise ValueError("unsupported system check")
        if source_id in getattr(self, "_invalid_kws_wakes", ()):
            return None
        if await self.ensure_episode() is None:
            return None
        generation = self.scheduler.generation
        if arm_silence:
            generation = self.scheduler.arm(
                time.monotonic(), wall_time=time.time(), turn_id=source_id,
            )
        candidate = {
            "dispatch_kind": "system_check",
            "prompt_kind": prompt_kind,
            "source_id": source_id,
            "anchor_turn_id": source_id,
            "anchor_wall_time": self.scheduler.anchor_wall_time,
            "silence_elapsed_ms": 0,
            "window_index": 0,
            "generation": generation,
            "immediate_dispatch": immediate_dispatch,  # 是否无需等待心跳派发。
            **context,
        }
        current = self._immediate_system_check
        if current is None or int(current.get("generation") or 0) <= generation:
            self._immediate_system_check = candidate
        self._ensure_runner()
        if immediate_dispatch:
            try:
                self.queue.put_nowait(True)
            except asyncio.QueueFull:
                pass  # 唤醒信号合并；候选仍保留在串行调度器中。
        return generation

    async def _dispatch_immediate_system_check(self) -> bool:
        """在原串行循环中派发即时唤醒候选，不推进普通心跳窗口。"""
        self._discard_obsolete_kws_candidate()
        candidate = self._immediate_system_check
        if candidate is None or not candidate.get("immediate_dispatch"):
            return False
        if int(candidate.get("generation") or 0) != self.scheduler.generation:
            self._immediate_system_check = None
            return False
        if self.active_request is not None or not self._dispatch_allowed():
            return False
        if await self._start_dispatch({"SYSTEM_CHECK"}, candidate=candidate):
            if self._immediate_system_check is candidate:
                self._immediate_system_check = None
            return True
        return False

    def _discard_obsolete_kws_candidate(self) -> None:
        candidate = self._immediate_system_check
        if candidate is not None and candidate.get("prompt_kind") == "kws_wake" and (
            self.user_speaking is True or self._meaningful_pending()
            or candidate.get("source_id") in getattr(self, "_invalid_kws_wakes", ())
        ):
            self._immediate_system_check = None  # 新的用户输入优先，避免确认候选阻塞普通请求。

    def invalidate_kws_wake(self, source_id: str) -> None:
        """使失败唤醒的候选和晚到结果失效；不取消其他请求或输出。"""
        invalid = getattr(self, "_invalid_kws_wakes", None)
        if invalid is None:
            invalid = self._invalid_kws_wakes = deque(maxlen=64)
        invalid.append(source_id)
        candidate = self._immediate_system_check
        if candidate is not None and candidate.get("source_id") == source_id:
            self._immediate_system_check = None

    def prepare_manual_silence_window(self) -> int | None:
        """Retire a previous listening scope before asynchronous ASR startup.

        Only an actual stopped→listening transition calls this.  The existing
        deferred generation invalidates old FINAL results while keeping live
        requests/output intact; its anchor is supplied after startup succeeds.
        ``defer`` does not use ``now`` as an anchor, so no clock read is needed.
        """
        if self.closed or self.episode_id is None:
            return None
        self._pending_silence_anchor = None
        return self.scheduler.defer(now=0)

    async def arm_silence_window(self, turn_id: str | None = None, *,
                                 anchor_source: str = "model_speech",
                                 manual_generation: int | None = None) -> int | None:
        """Arm the KWS final-silence ladder without dispatching a check.

        ``kws_wake`` and a finalized user input already enter ASR ownership
        together with their timer.  A model-initiated speech (scheduled/DSH
        wake task) rotates KWS→ASR as well, and the ladder's final window is
        the only operation that gives the microphone back to KWS.

        Returns the armed generation, or ``None`` when no ladder was armed:
        an active or deferred user ladder already owns the handover, and a
        closed or not-yet-started Episode has no ownership to protect.
        """

        if self.closed or self.episode_id is None:
            return None
        anchor_turn_id = turn_id or self.last_turn_id
        if manual_generation is not None:
            if not self.scheduler.activate_deferred(
                time.monotonic(), wall_time=time.time(),
                turn_id=anchor_turn_id, generation=manual_generation,
                anchor_source=anchor_source,
            ):
                return None
            generation = manual_generation
        else:
            if self.scheduler.armed or self.scheduler.is_deferred():
                return None
            generation = self.scheduler.arm(
                time.monotonic(), wall_time=time.time(),
                turn_id=anchor_turn_id, anchor_source=anchor_source,
            )
        self._ensure_runner()
        await self.log("SCHEDULER_ARMED", turn_id=anchor_turn_id,
                       generation=generation, anchor_source=anchor_source)
        return generation

    async def enqueue_scheduled_wake(self, task: dict) -> bool:
        """Queue a project wake for the next ordinary heartbeat dispatch."""

        task_id = str(task.get("task_id") or "").strip()
        occurrence_id = str(task.get("occurrence_id") or "").strip()
        text = str(task.get("text") or "").strip()
        if not task_id or not occurrence_id or not text or self.closed:
            return False
        if await self.ensure_episode() is None:
            return False
        self.open_input_scope()
        self._scheduled_wakes.append({
            "task_id": task_id,
            "occurrence_id": occurrence_id,
            "text": text[:500],
        })
        self._wake("SCHEDULED_WAKE")
        return True

    def gate(self, identity):
        if not self.scope_active(identity):
            return "scope_closed"
        return None

    @staticmethod
    def _is_system_check_context(context) -> bool:
        return bool(
            isinstance(context, dict)
            and context.get("owner_scope") == "system_check"
            and context.get("system_check_id")
        )

    def _system_check_stale_reason(self, context) -> str | None:
        if not self._is_system_check_context(context):
            return None
        if context.get("speech_turn_id") in getattr(self, "_invalid_kws_wakes", ()):
            return "wake_preparation_failed"  # 本次唤醒的输入准备失败。
        if int(context.get("generation") or 0) != self.scheduler.generation:
            return "scheduler_generation_changed"
        # 最终静默及关键词唤醒检查可在讲话时结算；二等检查派发前须确认用户未讲话。
        # 所有系统检查的语音都受讲话代次保护，不能播出缺少新话语上下文的旧候选。
        if bool(context.get("user_speaking_at_dispatch")):
            return "user_speaking_at_dispatch"
        dispatch_epoch = context.get("user_speech_epoch")
        if dispatch_epoch is not None and int(dispatch_epoch) != self._user_speech_epoch:
            return "user_speech_started_after_dispatch"
        scopes = context.get("secondary_scopes", ())
        if any(not self.ledger.secondary_mailbox.scope_valid(scope) for scope in scopes):
            return "secondary_scope_expired"  # 只检查本次实际涉及的生产者作用域。
        return None

    def _system_check_is_stale(self, context) -> bool:
        return self._system_check_stale_reason(context) is not None

    def _track_system_check_speech(self, handle, context) -> None:
        speech_id = getattr(handle, "speech_id", None)
        if not speech_id or not self._is_system_check_context(context):
            return
        system_check_id = str(context["system_check_id"])
        speech_context = {
            "system_check_id": system_check_id,
            "speech_turn_id": context.get("speech_turn_id"),
            "scheduler_generation": context.get("generation"),
        }
        if context.get("prompt_kind") is not None:
            speech_context["prompt_kind"] = context.get("prompt_kind")
        self._system_check_speeches[speech_id] = speech_context
        self._system_check_output_turn_ids.add(system_check_id)

    def _wake(self, kind, *, turn_id=None):
        if getattr(self, "_speaker_batch_release", False):
            self.pending.add(kind)
            if self._pending_since is None: self._pending_since = time.monotonic()
            return
        if self.context_limited:
            return
        if not self.scheduler.accepts(kind):
            return
        if kind in {"USER_INPUT_FINALIZED", "USER_INPUT_REFINED"}:
            self._supersede_recovery_without_request_cancel(kind)
        was_pending = bool(self.pending)
        self.pending.add(kind)
        if not was_pending:
            self._pending_since = time.monotonic()
        if kind in {"USER_INPUT_FINALIZED", "USER_INPUT_REFINED"} and turn_id:
            self._pending_transcript_turn_id = turn_id
        try:
            loop = asyncio.get_running_loop()
            identity = self.identity()
            turn_id = turn_id or self._identity_turns.get(identity, self.last_turn_id)
            pending_count = len(self.pending)
            loop.create_task(self.log("SCHEDULER_EVENT_ENQUEUED", identity=identity,
                                      turn_id=turn_id, event=kind,
                                      pending_count=pending_count))
            if was_pending:
                loop.create_task(self.log("LLM_COALESCED", identity=identity,
                                          turn_id=turn_id, event=kind,
                                          pending_count=pending_count))
        except RuntimeError:
            pass
        if self.queue.empty():
            self.queue.put_nowait(True)
        self._ensure_runner()
        # Once any ordinary, recovery, forced-poll, or final-silence request
        # has started, later input never preempts it.  New events remain in
        # the shared mailbox for the next idle heartbeat.

    def _notify_user_activity(self) -> None:
        if self.quiet_policy is not None:
            self.quiet_policy.user_interaction = True
        callback = self.on_user_activity
        if callable(callback):
            try:
                callback()
            except Exception:
                logger.exception("agent.continuity_user_activity_failed")

    def _notify_silence_anchor(self, wall_time: float) -> None:
        callback = self.on_silence_anchor
        if callable(callback):
            try:
                callback(float(wall_time))
            except Exception:
                logger.exception("agent.continuity_anchor_failed")

    def _supersede_recovery_without_request_cancel(self, kind: str) -> None:
        """Preserve queue/output supersede behavior without cancelling LLM.

        The former implementation also cancelled ``active_request``.  That
        single operation is intentionally removed; unstarted recovery work
        and speculative output retain their existing invalidation behavior.
        """

        queued_signals = list(self.recovery_queue)
        queued = len(queued_signals)
        if queued_signals:
            self.recovery_queue.clear()
            for signal in queued_signals:
                if (signal.system_check_id
                        and signal.system_check_id not in self._system_check_output_turn_ids):
                    self._system_check_turn_ids.discard(signal.system_check_id)
        running = self.active_recovery is not None
        if running:
            self._schedule_output_cancel_confirmed("superseded_recovery")
        if not queued and not running:
            return
        try:
            loop = asyncio.get_running_loop()
            identity = self.identity()
            turn_id = self._identity_turns.get(identity, self.last_turn_id)
            loop.create_task(self.log(
                "LLM_RECOVERY_SUPERSEDED",
                identity=identity,
                turn_id=turn_id,
                superseded_by=kind,
                queued=queued,
                running=running,
                cancelled_request=False,
            ))
        except RuntimeError:
            pass

    def _schedule_output_cancel_confirmed(self, reason: str) -> asyncio.Task | None:
        """Schedule the stop receipt from synchronous event entry points."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            cancel = getattr(self.output, "cancel_all", None)
            if callable(cancel):
                cancel(reason)
            return
        cancel = getattr(self.output, "request_cancel_all", None)
        if not callable(cancel):
            cancel = getattr(self.output, "cancel_all_confirmed", None)
        if not callable(cancel):
            cancel = getattr(self.output, "cancel_all", None)
        if not callable(cancel):
            return
        result = cancel(reason)
        if not inspect.isawaitable(result):
            return
        task = asyncio.ensure_future(result)
        self._pending_output_cancellations.add(task)
        task.add_done_callback(self._pending_output_cancellations.discard)
        return task

    async def _await_pending_output_cancellations(self) -> None:
        """Drain captured stop receipts for lifecycle cleanup, not model dispatch."""
        while self._pending_output_cancellations:
            pending = tuple(self._pending_output_cancellations)
            results = await asyncio.gather(*pending, return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    logger.warning("agent.output_stop_receipt_failed error_type=%s error=%s",
                                   type(result).__name__, str(result)[:200])

    async def _cancel_speech_output_confirmed(self, speech_id: str | None, reason: str):
        """Revoke one output now; its owner collects the device receipt independently."""
        request = getattr(self.output, "request_cancel", None)
        if callable(request):
            task = request(speech_id, reason)
            if task is not None:
                self._pending_output_cancellations.add(task)
                task.add_done_callback(self._pending_output_cancellations.discard)
            return True
        cancel = getattr(self.output, "cancel_confirmed", None)
        if not callable(cancel):
            cancel = getattr(self.output, "cancel", None)
        if not callable(cancel):
            return None
        result = cancel(speech_id, reason)
        return await result if inspect.isawaitable(result) else result

    async def _supersede_system_output_without_request_cancel(self, kind: str) -> None:
        """Invalidate only unplayed system-check output, never its LLM task."""

        context = self.active_dispatch_context
        running = bool(
            isinstance(context, dict)
            and context.get("owner_scope") == "system_check"
        )
        cancelled_output = 0
        candidates = ([getattr(self.output, "handle", None)]
                      + list(getattr(self.output, "_pending", []) or []))
        for candidate in candidates:
            speech_id = getattr(candidate, "speech_id", None) if candidate is not None else None
            if not speech_id or speech_id not in self._system_check_speeches:
                continue
            workspace = getattr(candidate, "workspace", None)
            if bool(getattr(workspace, "playback_started", False)):
                continue
            if speech_id:
                request = getattr(self.output, "request_cancel", None)
                if callable(request):
                    task = request(speech_id, "superseded_system_check")
                    self._pending_output_cancellations.add(task)
                    task.add_done_callback(self._pending_output_cancellations.discard)
                else:
                    await self._cancel_speech_output_confirmed(speech_id, "superseded_system_check")
                cancelled_output += 1

        if running or cancelled_output:
            try:
                loop = asyncio.get_running_loop()
                identity = self.identity()
                turn_id = self._identity_turns.get(identity, self.last_turn_id)
                loop.create_task(self.log(
                    "SYSTEM_CHECK_SUPERSEDED",
                    identity=identity,
                    turn_id=turn_id,
                    superseded_by=kind,
                    cancelled_request=False,
                    request_continued=running,
                    cancelled_output=cancelled_output,
                ))
            except RuntimeError:
                pass

    async def _queue_recovery(self, code, message, *, identity=None, turn_id=None,
                              delivery_feedback=None, contract_feedback=None):
        """Queue one immediate, model-correctable protocol recovery.

        This method is intentionally the only bypass of the ordinary 400 ms
        gate.  Once the turn-scoped budget is exhausted, the failure is
        reported locally and retained for the next ordinary dispatch; the
        bounded scheduler may also surface it on a later forced window.
        Exhaustion itself never schedules an unbounded provider loop.
        """
        if self.input_scope_closed:
            return None  # 停止倾听后不再派发恢复，也不能留下无法消费的切换等待项。
        source_turn = turn_id or (self._identity_turns.get(identity) if identity else self.last_turn_id)
        active_context = self.active_dispatch_context
        is_active_identity = identity is None or identity == self.active_request_identity
        system_check_id = (
            active_context.get("system_check_id")
            if is_active_identity and isinstance(active_context, dict)
            and active_context.get("owner_scope") == "system_check"
            else None
        )
        if (
            system_check_id is None and isinstance(active_context, dict)
            and active_context.get("system_check_id") in self._system_check_turn_ids
            and source_turn in self._system_check_turn_ids
        ):
            system_check_id = active_context.get("system_check_id")
            active_context = {**active_context, "owner_scope": "system_check"}
        dispatch_context = (
            dict(active_context)
            if system_check_id and isinstance(active_context, dict)
            else None
        )
        source_audit = self._request_audits.get(identity or self.identity())
        signal = RecoverySignal(
            code=str(code), message=str(message)[:500],
            contract_feedback=contract_feedback,
            source_request_id=identity[1] if identity else self.agent_step_id,
            response_scope=source_audit.response_scope if source_audit is not None else
                request_audit.response_scope(self.active_request_kinds,
                    self._request_prompt_kind(active_context)),
            source_turn_id=source_turn,
            delivery_feedback=delivery_feedback if isinstance(delivery_feedback, dict) else None,
            system_check_id=system_check_id,
            owner_scope="system_check" if system_check_id else None,
            dispatch_context=dispatch_context,
            shadow_information=(dict(self._retry_shadow_information_by_turn[source_turn or ""])
                                if (source_turn or "") in self._retry_shadow_information_by_turn
                                else None),
            secondary_context=self._retry_secondary_by_turn.get(source_turn or ""),
            shadow_observation=(dict(self._retry_model_context["shadow_observation"])
                if self._retry_model_context is not None
                and self._retry_model_context["turn_id"] == (source_turn or "")
                and self._retry_model_context.get("shadow_observation") is not None else None),
            listening_context=deepcopy(self._listening_by_identity.get(identity)
                                      or self._retry_listening_by_turn.get(source_turn or "")),
        )
        if getattr(self.provider, "transport", "chat_completions") == "responses":
            limit = int(getattr(self.provider, "protocol_recovery_limit", 1))
            attempts = self._recovery_attempts_by_turn.get(source_turn or "", 0)
            if attempts >= limit:
                await self.log("LLM_RECOVERY_EXHAUSTED", identity=identity, turn_id=source_turn,
                               code=str(code), attempts=attempts, limit=limit)
                self.deferred_recovery_feedback.append(signal)
                await self.emit("error", {
                    "conversation_id": identity[0] if identity else self.episode_id,
                    "request_id": identity[1] if identity else self.agent_step_id,
                    "turn_id": source_turn,
                    "input_id": source_turn,
                    "code": "LLM_PROTOCOL_RECOVERY_EXHAUSTED",
                    "message": "模型连续返回无效格式，本轮未能生成回复；你可以继续说话。",
                    "recoverable": True,
                    "problem_code": str(code),
                    "retry_after_event": True,
                })
                latest = self.inputs.get(source_turn or "", {})
                if latest.get("final") and not self.output.active:
                    await self._emit_turn_settled(identity or self.identity(), source_turn,
                                                  "protocol_recovery_exhausted")
                return None
            self._recovery_attempts_by_turn[source_turn or ""] = attempts + 1
        if self.active_recovery is not None:
            await self.log("LLM_RECOVERY_FAILED", identity=identity,
                           turn_id=signal.source_turn_id,
                           error_id=self.active_recovery.error_id,
                           next_error_id=signal.error_id,
                           code=signal.code)
        self.recovery_queue.append(signal)
        await self.log("LLM_RECOVERY_QUEUED", identity=identity, turn_id=signal.source_turn_id,
                       error_id=signal.error_id, code=signal.code,
                       owner_scope=signal.owner_scope,
                       system_check_id=signal.system_check_id)
        if self.queue.empty():
            self.queue.put_nowait(True)
        self._ensure_runner()
        return signal

    @staticmethod
    def _recovery_origin_prompt_kind(signal: RecoverySignal | None) -> str:
        context = signal.dispatch_context if signal is not None else None
        if not isinstance(context, dict):
            return "normal"
        value = str(context.get("origin_prompt_kind") or context.get("prompt_kind") or "normal")
        return value if value in {"secondary_mailbox", "final_silence", "kws_wake"} else "normal"

    @staticmethod
    def _recovery_instruction(code: str, *, deferred: bool = False,
                              origin_prompt_kind: str = "normal") -> str:
        """Return a short deterministic instruction for a known model error."""

        if deferred:
            prefix = (
                "上一次即时纠正仍未通过，失败输出未写入会话历史。"
                "不要延续、解释或复现错误；本次只依据当前请求及最新上下文重新生成。"
            )
        elif origin_prompt_kind == "normal":
            prefix = "失败输出未写入会话历史。这是本用户轮次唯一一次即时自动纠正。"
        else:
            prefix = "失败输出未写入会话历史。这是原系统检查唯一一次即时自动纠正。"
        templates = {
            "LLM_EMPTY_OUTPUT": (
                "上一次输出为空白。只输出一个完整 JSON 对象，顶层使用本次协议声明的字段；"
                "首个非空白字符必须是 {，末个必须是 }。需要等待也必须输出完整的 "
                "speak.state=wait，不能用空白代替。"
            ),
            "SPEAK_ENVELOPE_INVALID": (
                "上一次输出未通过语音信封校验。只输出完整 JSON，顶层使用本次协议声明的字段。"
                "state=speak（新播报）或 revision（尾巴修订）时 text（文本）必须非空；"
                "state=wait（等待）时文本必须为空；state=cancel（取消）的空文本只停止，"
                "非空文本停止并替换，允许条件仍须遵守本次请求的语音队列决策规则。"
                "不要输出 JSON 外文本。"
            ),
            "TOOL_PROTOCOL_ERROR": (
                "上一次 actions 不符合当前动作目录，失败动作未执行。actions 只能使用当前目录中的"
                "名称和精确参数；不需要动作时输出 actions:[]。同时输出完整 speak 字段，"
                "不要输出 JSON 外文本。"
            ),
            "RESPONSES_INCOMPLETE": (
                "上一次输出因长度上限未完成，截断内容未提交。请缩短内容并输出一个完整 JSON 对象；"
                "顶层使用本次协议声明的字段，不要输出 JSON 外文本。"
            ),
        }
        instruction = templates.get(code, templates["SPEAK_ENVELOPE_INVALID"])
        if deferred:
            scope = "遵守本次请求当前携带的场景约束，不要把上一次失败输出当成新的会话事实。"
        elif origin_prompt_kind == "secondary_mailbox":
            scope = "继续原 secondary_mailbox（二等信箱）状态评估；本次没有新的用户输入，不要重新回答历史用户请求。"
        elif origin_prompt_kind == "final_silence":
            scope = "继续原 final-silence 状态评估；不要把最后一条历史用户输入当成新的请求。"
        elif origin_prompt_kind == "kws_wake":
            scope = "只重新生成原唤醒确认；不要处理历史用户任务。"
        else:
            scope = "依据最新上下文重新评估本轮用户意图和当前队列，不重播已覆盖的回答；场景及队列规则仍有效。"
        return prefix + instruction + scope

    async def _record_emotion_normalizations(self, parser, *, identity, turn_id) -> None:
        """Make benign model protocol repairs visible to the next LLM poll."""

        for item in getattr(parser, "emotion_normalizations", ()):
            provided = item.get("provided") if isinstance(item, dict) else None
            applied = item.get("applied") if isinstance(item, dict) else None
            if not isinstance(provided, str) or not isinstance(applied, str):
                continue
            feedback = {"field": "speak.emotion", "provided": provided, "applied": applied}
            self.minor_protocol_feedback.append(feedback)
            await self.log("EMOTION_NORMALIZED", identity=identity, turn_id=turn_id,
                           provided=provided, applied=applied, severity="minor")

    def _note_identical_speak(self, baseline_source: str) -> None:
        """Tell the model that a repeat was handled locally instead of silently.

        The previous silent ignore left the model believing its decision had
        been applied, so an identical heartbeat dispatch repeated the same
        mistake indefinitely.  This rides the existing bounded minor-feedback
        channel: it reaches the next request without spending the protocol
        recovery budget or scheduling an extra provider round-trip.
        """

        self.minor_protocol_feedback.append({
            "field": "speak",
            "baseline_source": str(baseline_source),
            "applied": "ignored_identical_to_delivered",
            "hint": "该内容与已交付语音一致，本地未重播；没有新内容时使用 wait，"
                    "确有实质不符或必要补充且尾巴可改时才使用 revision（尾巴修订），不要为语气润色修改队列。",
        })

    def cancel_active_request(self, reason: str = "cancelled") -> None:
        """Cancel only an explicit lifecycle scope (stop/barge-in/close)."""
        request = self.active_request or self._dispatch_task
        if request is not None and request is not asyncio.current_task() and not request.done():
            request.cancel(reason)
        self.recovery_queue.clear()
        if self.delay_task is not None and not self.delay_task.done():
            self.delay_task.cancel()
        logger.info("agent.request_cancelled reason=%s episode_id=%s request_id=%s",
                    reason, self.episode_id, self.agent_step_id)

    def close_input_scope(self) -> None:
        """Stop starting new input-driven work without cancelling live work.

        Stopping the microphone is an input boundary: a response that is
        already being generated or is waiting in the TTS FIFO still has to be
        heard, so the active request keeps running.  Only the paths that would
        dispatch *new* work are closed here — a queued recovery signal or a
        scheduled revisit must not produce speech after the user stopped.
        """

        observation = getattr(self.ledger, "screen_observation", None)
        if observation is not None:
            observation.invalidate()
        self.invalidate_screen_capture()
        self.input_scope_closed = True
        self.listening.close()
        self.ledger.clear_shadow_progress(reset_seen=True)
        self._retry_secondary_by_turn.clear()
        # 原请求的无效倾听作用域保留至其结算，防止停止后才失败的旧请求借重试复活。
        self._discard_secondary_retry()
        self.pending.discard("LLM_RETRY")
        self.recovery_queue.clear()
        if self.delay_task is not None and not self.delay_task.done():
            self.delay_task.cancel()

    def open_input_scope(self) -> None:
        """Re-open dispatch for a session that starts listening again."""

        self.input_scope_closed = False
        self.listening.open()

    async def _emit_turn_settled(self, identity, turn_id, outcome):
        """Tell the controller that a finalized turn ended without speech.

        Speech-bearing turns settle from ``speech.completed`` because only the
        player knows what was actually delivered.  Control-only paths still
        need one explicit terminal signal instead of relying on controller
        input cleanup to guess that the turn ended.
        """
        if not turn_id:
            return
        audit = self._request_audits.get(identity)
        await self.emit("agent.turn_settled", {
            **({key: value for key, value in audit.metadata().items()
                if key in {"request_attempt_id", "response_scope", "user_response"}} if audit is not None else {}),
            "conversation_id": identity[0],
            "request_id": identity[1],
            "turn_id": turn_id,
            "input_id": turn_id,
            "outcome": outcome,
            "status": "completed",
        })

    @staticmethod
    def _positive_time(value):
        if isinstance(value, (int, float)) and value > 0:
            return float(value)
        return None

    def _output_is_busy(self) -> bool:
        """Return the output transaction's conservative busy state."""

        output = self.output
        if output is None:
            return False
        if bool(getattr(output, "busy", False)) or bool(getattr(output, "active", False)):
            return True
        settling = getattr(output, "_settling_speech_ids", None)
        if settling:
            return True
        pending = getattr(output, "_pending", None)
        if pending:
            return any(
                item is not None
                and not getattr(item, "reason", None)
                and not getattr(getattr(item, "task", None), "done", lambda: False)()
                for item in pending
            )
        return False

    def _register_speech_transaction(self, handle) -> None:
        """Associate a speech transaction with its originating LLM request."""

        identity = getattr(handle, "identity", None)
        speech_id = getattr(handle, "speech_id", None)
        if not isinstance(identity, (tuple, list)) or len(identity) < 2:
            return
        if not identity[1] or not speech_id:
            return
        request_id = str(identity[1])
        self._speech_transactions_by_request.setdefault(request_id, set()).add(str(speech_id))

    def _forget_speech_transaction(self, record) -> None:
        if not isinstance(record, dict):
            return
        request_id = record.get("request_id") or record.get("trace_id") or record.get("agent_step_id")
        speech_id = record.get("speech_id")
        if not request_id or not speech_id:
            return
        speech_ids = self._speech_transactions_by_request.get(str(request_id))
        if not speech_ids:
            return
        speech_ids.discard(str(speech_id))
        if not speech_ids:
            self._speech_transactions_by_request.pop(str(request_id), None)

    def release_request_origin(self, identity) -> None:
        """release_request_origin（释放请求来源）：活动请求、恢复及输出仍持有时延后释放。"""
        if identity == self.active_request_identity:
            return
        retains = getattr(self.output, "retains_request", None)
        if callable(retains) and retains(identity):
            return
        if any(signal.source_request_id == identity[1] for signal in self.recovery_queue):
            return
        self._identity_turns.pop(identity, None)

    def _bind_pending_silence_request(self, identity, turn_id, *, allow_rebind=False) -> None:
        pending = self._pending_silence_anchor
        if not self.defer_silence_until_output or not isinstance(pending, dict):
            return
        generation = pending.get("generation")
        if (pending.get("turn_id") != turn_id
                or generation != self.scheduler.generation
                or not self.scheduler.is_deferred(generation)):
            return
        if pending.get("request_id") is None or allow_rebind:
            pending["conversation_id"] = identity[0]
            pending["request_id"] = identity[1]

    def _defer_silence_anchor_for_input(self, turn_id, payload):
        now = time.monotonic()
        user_silence = self._positive_time(payload.get("input_finished_at")) or now
        user_wall_time = self._positive_time(payload.get("occurred_at")) or time.time()
        previous = self._pending_silence_anchor
        generation = self.scheduler.defer(
            now=now, wall_time=user_wall_time, turn_id=turn_id,
        )
        pending = {
            "turn_id": turn_id,
            "conversation_id": self.episode_id,
            "request_id": None,
            "generation": generation,
            "user_silence_monotonic": user_silence,
            "user_silence_wall_time": user_wall_time,
            "tts_playback_completed_monotonic": None,
            "tts_playback_completed_wall_time": None,
            "request_settled_at": None,
            "request_outcome": None,
            "waiting_for_output": False,
        }
        self._pending_silence_anchor = pending
        return previous, pending

    def _pending_silence_matches(self, *, turn_id=None, request_id=None,
                                 generation=None, allow_output_settlement=False) -> bool:
        pending = self._pending_silence_anchor
        if not self.defer_silence_until_output or not isinstance(pending, dict):
            return False
        expected_generation = pending.get("generation")
        if (expected_generation != self.scheduler.generation
                or not self.scheduler.is_deferred(expected_generation)):
            return False
        if generation is not None and generation != expected_generation:
            return False
        if turn_id is not None and pending.get("turn_id") != turn_id:
            return False
        expected_request = pending.get("request_id")
        if expected_request is None:
            return request_id is None
        if allow_output_settlement and pending.get("waiting_for_output"):
            return True
        return request_id is not None and str(request_id) == str(expected_request)

    async def _activate_pending_silence_anchor(
        self, *, turn_id, request_id=None, generation=None,
        playback_completed_at=None, playback_wall_time=None,
        settled_at=None, settled_wall_time=None, source_hint=None,
        speech_id=None, allow_output_settlement=False,
    ) -> bool:
        if not self._pending_silence_matches(
                turn_id=turn_id, request_id=request_id, generation=generation,
                allow_output_settlement=allow_output_settlement):
            return False
        pending = self._pending_silence_anchor
        user_silence = pending["user_silence_monotonic"]
        playback_at = self._positive_time(playback_completed_at)
        settled = self._positive_time(settled_at)
        candidate = playback_at if source_hint == "tts_playback_completed" else settled
        if candidate is None and source_hint == "tts_playback_completed":
            candidate = time.monotonic()
        if candidate is None and source_hint == "transaction_settled":
            candidate = time.monotonic()

        if candidate is not None and candidate >= user_silence:
            anchor_at = candidate
            if source_hint == "tts_playback_completed" and playback_at is not None:
                anchor_source = "tts_playback_completed"
                anchor_wall_time = (
                    self._positive_time(playback_wall_time) or time.time()
                )
            elif source_hint == "transaction_settled":
                anchor_source = "transaction_settled"
                anchor_wall_time = (
                    self._positive_time(settled_wall_time) or time.time()
                )
            else:
                anchor_source = "user_silence"
                anchor_wall_time = pending["user_silence_wall_time"]
        else:
            anchor_at = user_silence
            anchor_source = "user_silence"
            anchor_wall_time = pending["user_silence_wall_time"]

        activated = self.scheduler.activate_deferred(
            anchor_at,
            wall_time=anchor_wall_time,
            turn_id=pending["turn_id"],
            generation=pending["generation"],
            anchor_source=anchor_source,
        )
        if not activated:
            return False
        self._notify_silence_anchor(anchor_wall_time)
        pending.update({
            "tts_playback_completed_monotonic": playback_at,
            "tts_playback_completed_wall_time": self._positive_time(playback_wall_time),
            "anchor_monotonic": anchor_at,
            "anchor_wall_time": anchor_wall_time,
            "anchor_source": anchor_source,
            "speech_id": speech_id,
        })
        self._pending_silence_anchor = None
        identity = (
            pending.get("conversation_id") or self.episode_id,
            pending.get("request_id") or self.agent_step_id,
        )
        await self.log(
            "SCHEDULER_ANCHOR_ACTIVATED",
            identity=identity,
            turn_id=pending["turn_id"],
            request_id=pending.get("request_id"),
            speech_id=speech_id,
            scheduler_generation=pending["generation"],
            anchor_source=anchor_source,
            user_silence_monotonic=pending["user_silence_monotonic"],
            user_silence_wall_time=pending["user_silence_wall_time"],
            tts_playback_completed_monotonic=playback_at,
            tts_playback_completed_wall_time=self._positive_time(playback_wall_time),
            settled_at=settled,
            anchor_monotonic=anchor_at,
            anchor_wall_time=anchor_wall_time,
        )
        await self.log(
            "SCHEDULER_ARMED",
            identity=identity,
            turn_id=pending["turn_id"],
            request_id=pending.get("request_id"),
            generation=pending["generation"],
            anchor_time=anchor_wall_time,
            anchor_source=anchor_source,
            user_silence_monotonic=pending["user_silence_monotonic"],
            tts_playback_completed_monotonic=playback_at,
            anchor_monotonic=anchor_at,
        )
        self._ensure_runner()
        return True

    async def playback_completed(self, *, turn_id, speech_id=None,
                                 conversation_id=None, request_id=None,
                                 output_generation=None,
                                 playback_completed_at=None, wall_time=None):
        """Activate a deferred KWS ladder at the real player drain boundary."""

        if not self.defer_silence_until_output:
            return False
        if conversation_id is not None and conversation_id != self.episode_id:
            return False
        pending = self._pending_silence_anchor
        generation = pending.get("generation") if isinstance(pending, dict) else None
        if not self._pending_silence_matches(
                turn_id=turn_id, request_id=request_id, generation=generation):
            return False
        await self.log(
            "TTS_PLAYBACK_COMPLETED",
            identity=(conversation_id or self.episode_id, request_id),
            turn_id=turn_id,
            request_id=request_id,
            speech_id=speech_id,
            output_generation=output_generation,
            playback_completed_at=playback_completed_at,
        )
        return await self._activate_pending_silence_anchor(
            turn_id=turn_id,
            request_id=request_id,
            generation=generation,
            playback_completed_at=playback_completed_at,
            playback_wall_time=wall_time,
            source_hint="tts_playback_completed",
            speech_id=speech_id,
        )

    async def _settle_pending_silence_after_request(self, identity, turn_id,
                                                     outcome) -> bool:
        """Use request settlement only when that request created no speech."""

        request_id = identity[1] if isinstance(identity, (tuple, list)) and len(identity) > 1 else None
        pending = self._pending_silence_anchor
        if not self._pending_silence_matches(
                turn_id=turn_id, request_id=request_id,
                generation=(pending.get("generation") if isinstance(pending, dict) else None),
        ):
            return False
        if request_id and self._speech_transactions_by_request.get(str(request_id)):
            return False
        settled_at = time.monotonic()
        pending["request_settled_at"] = settled_at
        pending["request_outcome"] = outcome
        if self._output_is_busy():
            pending["waiting_for_output"] = True
            await self.log(
                "SCHEDULER_ANCHOR_WAITING_FOR_OUTPUT",
                identity=identity,
                turn_id=turn_id,
                request_id=request_id,
                scheduler_generation=pending["generation"],
                outcome=outcome,
            )
            return False
        return await self._activate_pending_silence_anchor(
            turn_id=turn_id,
            request_id=request_id,
            generation=pending["generation"],
            settled_at=settled_at,
            settled_wall_time=time.time(),
            source_hint="transaction_settled",
        )

    async def output_transaction_settled(self, record) -> bool:
        """Complete the no-audio fallback after output bookkeeping settles."""

        if not isinstance(record, dict) or record.get("status") not in {"completed", "failed"}:
            return False
        pending = self._pending_silence_anchor
        if not isinstance(pending, dict) or not pending.get("waiting_for_output"):
            return False
        request_id = record.get("request_id") or record.get("trace_id") or record.get("agent_step_id")
        turn_id = record.get("turn_id") or record.get("input_id")
        strict_match = self._pending_silence_matches(
            turn_id=turn_id, request_id=request_id,
            generation=pending.get("generation"),
        )
        if not strict_match:
            if not self._pending_silence_matches(
                    turn_id=None, request_id=request_id,
                    generation=pending.get("generation"),
                    allow_output_settlement=True,
            ):
                return False
            turn_id = pending["turn_id"]
        return await self._activate_pending_silence_anchor(
            turn_id=turn_id,
            request_id=pending.get("request_id") if not strict_match else request_id,
            generation=pending["generation"],
            settled_at=time.monotonic(),
            settled_wall_time=time.time(),
            source_hint="transaction_settled",
            speech_id=record.get("speech_id"),
            allow_output_settlement=not strict_match,
        )

    def mark_input_finalized(self, turn_id, finished_at):
        """Record a real microphone commit for admitted text without waking the scheduler."""
        current = self.inputs.get(turn_id)
        if current is None:
            return
        current["final"] = True
        if isinstance(finished_at, (int, float)) and finished_at > 0:
            self.input_finished_at[turn_id] = float(finished_at)
            if len(self.input_finished_at) > 64:
                self.input_finished_at.pop(next(iter(self.input_finished_at)), None)

    async def observe(self, kind, *, turn_id=None, text=None, filtered_primary_finished=False, **payload):
        if kind == "USER_INPUT_RELEASED_BATCH":
            if self.closed: return
            entries = payload.get("entries", [])
            self._speaker_batch_release = True
            try:
                for item in entries:
                    if isinstance(item, dict) and item.get("text"):
                        await self.observe("USER_SEGMENT_UPDATED", turn_id=item["turn_id"], text=item["text"],
                                           output_generation=item.get("generation", 0), source="speaker_recovery",
                                           raw_text=item.get("raw_text", item["text"]),
                                            speaker_summary=dict(item.get("speaker_summary") or {}),
                                           hotword_matches=item.get("hotword_matches", []),
                                           occurred_at=item.get("occurred_at", time.time()))
            finally:
                self._speaker_batch_release = False
            if entries: self._wake("USER_SEGMENT_UPDATED", turn_id=entries[-1]["turn_id"])
            await self.log("USER_INPUT_RELEASED_BATCH", count=len(entries), activation_id=payload.get("activation_id"))
            return
        if self.closed:
            return
        if kind in {"USER_INPUT_FINALIZED", "USER_INPUT_REFINED"}:
            self._notify_user_activity()
        if kind in {"USER_INPUT_FINALIZED", "USER_INPUT_REFINED"} and (
            not isinstance(text, str) or not text.strip()
        ):
            return
        input_ready_at = time.monotonic() if self.response_latency is not None and kind in INPUT_EVENTS else None
        payload.setdefault("received_at", time.time())
        payload.setdefault("occurred_at", payload["received_at"])
        self.event_inbox.append({
            "event_id": uuid4().hex, "source": str(payload.get("source") or kind.lower()),
            "kind": kind, "turn_id": turn_id,
            "revision": payload.get("source_revision", payload.get("input_revision")),
            "occurred_at": payload["occurred_at"], "received_at": payload["received_at"],
        })
        if not self.scheduler.accepts(kind):
            # TTS is an output-side lifecycle signal.  Keep its diagnostic
            # trace, but do not let even a malformed/overloaded TTS payload
            # create an Episode, mutate last_turn_id, arm the silence ladder,
            # or wake the scheduler mailbox.
            await self.log(kind, turn_id=turn_id, **({"text": text} if text is not None else {}), **payload)
            return
        if self.episode_id is None:
            if kind in {"USER_SEGMENT_UPDATED", "USER_INPUT_FINALIZED"} and (not text or not text.strip()):
                return
            # A refinement can be the first useful evidence before the primary ASR has text.
            await self.ensure_episode(turn_id=turn_id, text=None if kind == "USER_INPUT_REFINED" else text, **payload)
            # Let this observation pass through the normal change path so an
            # actual first utterance schedules a decision.  ``ensure_episode``
            # pre-populates input only for controller stop/error cleanup.
            if turn_id:
                self.inputs.pop(turn_id, None)
        elif self.context_limited and turn_id and turn_id not in self.inputs:
            # Keep the over-budget input in the turn history owned by the
            # controller, but do not grow the Agent context indefinitely.
            self.last_turn_id = turn_id
            await self.log(kind, turn_id=turn_id, **({"text": text} if text is not None else {}), **payload)
            return
        late_refinement = bool(
            turn_id and self.last_turn_id and turn_id != self.last_turn_id
            and kind == "USER_INPUT_REFINED"
        )
        if turn_id and not late_refinement:
            self.last_turn_id = turn_id
        changed = False
        transcript_update = None
        duplicate_transcript_update = False
        if kind == "USER_INPUT_REFINED" and turn_id:
            previous = self.inputs.get(turn_id, {})
            source = str(payload.get("source") or "sensevoice")
            source_revision = payload.get("source_revision")
            update_key = (kind, source, source_revision)
            update_keys = set(previous.get("_transcript_update_keys") or ())
            duplicate_transcript_update = source_revision is not None and update_key in update_keys
            if duplicate_transcript_update:
                await self.log("TRANSCRIPT_UPDATE_DUPLICATE", turn_id=turn_id,
                               update_kind="refinement", source=source,
                               source_revision=source_revision)
                return
            update_keys.add(update_key)
            changed = True
            primary = previous.get("text", "")
            sentences = previous.get("sentences") if isinstance(previous.get("sentences"), list) else payload.get("sentences", [])
            mapping = map_refinement(sentences if isinstance(sentences, list) else [], text or "")
            revision = max(
                [int(item.get("revision") or 0) for item in previous.get("transcript_updates", [])
                 if isinstance(item, dict)] or [0]
            ) + 1
            transcript_update = {
                "kind": "refinement", "source": source, "text": text or "", "revision": revision,
            }
            if isinstance(payload.get("audio_cues"), list):
                transcript_update["audio_cues"] = payload["audio_cues"]
            updates = [
                dict(item) for item in previous.get("transcript_updates", [])
                if isinstance(item, dict) and item.get("kind") != "refinement"
            ]
            updates.append(transcript_update)
            # Refined ASR is evidence, not an automatic replacement of the
            # Paraformer final that anchors the user input.
            self.inputs[turn_id] = {**previous, **payload, "text": primary,
                                    "refined_text": text or "", "refinement_available": bool(text),
                                    "refinement_mapping": mapping,
                                    "transcript_updates": updates,
                                    "_transcript_update_keys": update_keys,
                                    "final": previous.get("final", False)}
            await self.log("REFINEMENT_MAPPED" if not mapping["unmapped_refinement"] else "REFINEMENT_UNMAPPED",
                           turn_id=turn_id, sentence_ids=mapping["sentence_ids"], confidence=mapping["confidence"])
        elif text is not None and turn_id:
            previous = self.inputs.get(turn_id, {})
            changed = (
                True if kind == "USER_INPUT_FINALIZED"
                else semantic_text(previous.get("text", "")) != semantic_text(text)
            )
            revision = int(previous.get("input_revision") or 0) + (1 if changed or kind == "USER_INPUT_FINALIZED" else 0)
            if kind == "USER_INPUT_FINALIZED":
                source = str(payload.get("source") or "paraformer")
                source_revision = payload.get("source_revision")
                update_key = (kind, source, source_revision)
                update_keys = set(previous.get("_transcript_update_keys") or ())
                duplicate_transcript_update = source_revision is not None and update_key in update_keys
                if duplicate_transcript_update:
                    await self.log("TRANSCRIPT_UPDATE_DUPLICATE", turn_id=turn_id,
                                   update_kind="asr_final", source=source,
                                   source_revision=source_revision)
                    return
                update_keys.add(update_key)
                transcript_revision = max(
                    [int(item.get("revision") or 0) for item in previous.get("transcript_updates", [])
                     if isinstance(item, dict)] or [0]
                ) + 1
                transcript_update = {
                    "kind": "asr_final", "source": source, "text": text,
                    "revision": transcript_revision,
                }
                streamed_text = str(previous.get("text") or "")
                if streamed_text.strip():
                    transcript_update["streamed_text"] = streamed_text
            previous_sentences = previous.get("sentences") if isinstance(previous.get("sentences"), list) else []
            incoming_sentences = payload.get("sentences") if isinstance(payload.get("sentences"), list) else None
            updated = {**previous, **payload, "text": text,
                       "input_revision": revision,
                       "final": kind == "USER_INPUT_FINALIZED"
                       or previous.get("final", False)}
            if kind == "USER_INPUT_FINALIZED":
                updates = [
                    dict(item) for item in previous.get("transcript_updates", [])
                    if isinstance(item, dict) and item.get("kind") != "asr_final"
                ]
                updates.append(transcript_update)
                updated["transcript_updates"] = updates
                updated["_transcript_update_keys"] = update_keys
                updated["primary_text"] = text
            self.inputs[turn_id] = updated
            if incoming_sentences is not None:
                old_by_id = {
                    int(item.get("sentence_id")): item for item in previous_sentences
                    if isinstance(item, dict) and isinstance(item.get("sentence_id"), int)
                }
                for item in incoming_sentences:
                    if not isinstance(item, dict) or not isinstance(item.get("sentence_id"), int):
                        continue
                    sentence_id = item["sentence_id"]
                    if sentence_id not in old_by_id:
                        await self.log("SENTENCE_CREATED", turn_id=turn_id,
                                       sentence_id=sentence_id,
                                       sentence_revision=item.get("revision", 1))
                    elif old_by_id[sentence_id].get("text") != item.get("text"):
                        await self.log("SENTENCE_REVISED", turn_id=turn_id,
                                       sentence_id=sentence_id,
                                       sentence_revision=item.get("revision", 1))
        if kind == "USER_INPUT_FINALIZED" or filtered_primary_finished:
            self.mark_input_finalized(turn_id, payload.get("input_finished_at"))
        if changed and kind in {"USER_INPUT_FINALIZED", "USER_INPUT_REFINED"}:
            self.current_action = None
        valid_anchor = (
            kind == "USER_INPUT_FINALIZED"
            and isinstance(text, str)
            and bool(text.strip())
        ) or (
            kind == "USER_INPUT_REFINED"
            and isinstance(text, str)
            and bool(text.strip())
        )
        if valid_anchor:
            # A meaningful user event is the only operation that re-arms or
            # replaces the silence ladder.  Re-arming invalidates only an
            # unstarted final_pending candidate; it never cancels an in-flight
            # request.  TTS and microphone activity never enter the semantic
            # scheduler mailbox.
            await self._supersede_system_output_without_request_cancel(kind)
            superseded_windows = self.scheduler.pending_checkpoint_windows()
            superseded_generation = self.scheduler.generation
            superseded_turn_id = self.scheduler.anchor_turn_id
            if self.defer_silence_until_output:
                superseded_anchor = self._pending_silence_anchor
                generation, pending_anchor = self._defer_silence_anchor_for_input(
                    turn_id, payload,
                )
                anchor_log = {
                    "turn_id": turn_id,
                    "generation": generation,
                    "user_silence_monotonic": pending_anchor["user_silence_monotonic"],
                    "user_silence_wall_time": pending_anchor["user_silence_wall_time"],
                    "superseded_generation": (
                        superseded_anchor.get("generation")
                        if isinstance(superseded_anchor, dict) else None
                    ),
                    "superseded_turn_id": (
                        superseded_anchor.get("turn_id")
                        if isinstance(superseded_anchor, dict) else None
                    ),
                }
                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(self.log(
                        "SCHEDULER_ANCHOR_DEFERRED", **anchor_log,
                    ))
                except RuntimeError:
                    pass
            else:
                self._pending_silence_anchor = None
                generation = self.scheduler.arm(
                    now=time.monotonic(),
                    wall_time=(payload.get("occurred_at")
                               if isinstance(payload.get("occurred_at"), (int, float))
                               else None),
                    turn_id=turn_id,
                )
                if kind in {"USER_INPUT_FINALIZED", "USER_INPUT_REFINED"}:
                    self._notify_silence_anchor(self.scheduler.anchor_wall_time)
            try:
                loop = asyncio.get_running_loop()
                for window in superseded_windows:
                    loop.create_task(self.log(
                        "SCHEDULER_FORCED_RESOLVED",
                        turn_id=superseded_turn_id or turn_id,
                        window_index=window,
                        scheduler_generation=superseded_generation,
                        current_scheduler_generation=generation,
                        expected=True,
                        resolution="superseded_by_new_generation",
                        reason=kind,
                    ))
                if not self.defer_silence_until_output:
                    loop.create_task(self.log(
                        "SCHEDULER_ARMED",
                        turn_id=turn_id,
                        anchor_time=payload.get("occurred_at"),
                        generation=generation,
                    ))
            except RuntimeError:
                pass
        if text is not None and turn_id and self.instruction_matcher is not None:
            current = self.inputs.get(turn_id, {})
            texts = tuple(dict.fromkeys(str(value).strip() for value in (
                current.get("text"), current.get("refined_text"),
                *(item.get("text") for item in current.get("transcript_updates", [])),
            ) if value and str(value).strip()))
            self.instruction_matcher.update(turn_id, texts)
        await self.log(kind, turn_id=turn_id, **({"text": text} if text is not None else {}), **payload)
        if transcript_update is not None:
            scheduler_action = "coalesced" if self.pending else "enqueued"
            await self.log(
                "TRANSCRIPT_UPDATE", turn_id=turn_id,
                update_kind=transcript_update["kind"], source=transcript_update["source"],
                revision=transcript_update["revision"], scheduler_action=scheduler_action,
                same_turn=True,
            )
            logger.info(
                "transcript.update turn_id=%s kind=%s source=%s revision=%s scheduler_action=%s",
                turn_id, transcript_update["kind"], transcript_update["source"],
                transcript_update["revision"], scheduler_action,
            )
        if kind in {"SPEECH_STARTED", "SPEECH_ENDED", "ENDPOINT_CANDIDATE"}:
            # Activity updates local state and diagnostics, not either decision mailbox.
            return
        if kind == "USER_SEGMENT_UPDATED" and not changed:
            return
        if input_ready_at is not None:
            self.response_latency.input_ready(turn_id, kind, input_ready_at)
        if kind in {"USER_INPUT_FINALIZED", "USER_INPUT_REFINED"} and turn_id:
            # Keep the turn hint outside _wake so compatibility probes that
            # replace the wake callback still observe the unchanged API.
            self._pending_transcript_turn_id = turn_id
        self._wake(kind)

    async def _cancel_output_confirmed(self, reason: str) -> None:
        cancel = getattr(self.output, "cancel_all_confirmed", None)
        if callable(cancel):
            await cancel(reason)
            return
        # Compatibility for lightweight output adapters without the device port.
        cancel = getattr(self.output, "cancel_all", None)
        if callable(cancel):
            result = cancel(reason)
            if inspect.isawaitable(result):
                await result
            return
        suspend = getattr(self.output, "suspend_pending", None)
        if callable(suspend):
            result = suspend()
            if inspect.isawaitable(result):
                await result

    async def speech_activity(self, speaking, *, interrupt_reason: str | None = None):
        """Update microphone activity without conflating it with interruption.

        Ordinary microphone activity is deliberately non-destructive: the LLM
        request and any not-yet-audible speech candidate remain alive while the
        user's ASR input enters the normal coalescing scheduler.  Only callers
        that have crossed an explicit lifecycle boundary (confirmed barge-in,
        unavailable input, etc.) may pass ``interrupt_reason``.
        """
        explicit_interrupt = bool(interrupt_reason)
        # A confirmed barge-in may arrive after passive activity has already
        # set user_speaking=True.  Do not let the duplicate-state fast path
        # swallow that explicit cancellation boundary.
        if speaking == self.user_speaking and not explicit_interrupt:
            return
        previous = self.user_speaking
        self.user_speaking = speaking
        if speaking is True and previous is not True:
            self._notify_user_activity()
            self._user_speech_epoch += 1
            # Withdraw only unplayed system-check speech.  The active provider
            # request deliberately keeps running; its later output is rejected
            # by the epoch check above.  Ordinary user-requested candidates are
            # still held and released by the existing speech lifecycle.
            await self._supersede_system_output_without_request_cancel("SPEECH_STARTED")
        if speaking is True and not explicit_interrupt:
            hold = getattr(self.output, "hold_unplayed", None)
            if callable(hold):
                hold()
            # 被动开始讲话不使当前模型请求失效；转写更新仍进入普通 400 毫秒调度窗口。
            if self.voice_activation_task:
                self.voice_activation_task.cancel()
            async def activate_voice():
                try:
                    await asyncio.sleep(self.options.voice_activation_ms / 1000)
                    if self.user_speaking is True:
                        prewarm = getattr(self.provider, "prewarm", None)
                        if callable(prewarm):
                            await prewarm()
                        await self.log("SCHEDULER_VOICE_ACTIVE")
                except asyncio.CancelledError:
                    pass
            self.voice_activation_task = asyncio.create_task(activate_voice(), name="agent-voice-activation")
        elif explicit_interrupt:
            # 显式打断边界使动作失效，再取消 Agent（代理）侧工作。
            self.current_action = None
            self.cancel_active_request(interrupt_reason)
            # The controller owns USER_INTERRUPTED.  This callback is invoked
            # after that boundary and only invalidates Agent-side work.
            completion = self._schedule_output_cancel_confirmed(
                "interrupted" if interrupt_reason == "user_interrupted" else interrupt_reason
            )
            if interrupt_reason == "user_interrupted" and completion is not None:
                await asyncio.shield(completion)  # Local business settlement, never the fade/provider receipt.
            if speaking is True:
                hold = getattr(self.output, "hold_unplayed", None)
                if callable(hold):
                    hold()
            if speaking is True and self.voice_activation_task:
                self.voice_activation_task.cancel()
        if self.episode_id and speaking is not None and speaking != previous:
            await self.observe("SPEECH_STARTED" if speaking else "SPEECH_ENDED")
        # SPEECH_ENDED（静默事件）只报告用户活动状态。
        # 待播语音由 SmartTurn（语音结束判断）或控制器的静默兜底计时显式放行。

    def _meaningful_pending(self):
        return {
            kind for kind in self.pending
            if kind not in AgentDecisionScheduler.NON_SEMANTIC_EVENTS
            and not (isinstance(kind, str) and kind.startswith("TTS_"))
        }

    def discard_speaker_vetoed_input(self, turn_id: str) -> None:
        """Remove provisional text after a confirmed pre-dispatch veto."""
        self.inputs.pop(turn_id, None)
        if self.last_turn_id == turn_id:
            self.pending.difference_update({
                "USER_SEGMENT_UPDATED", "USER_INPUT_FINALIZED", "USER_INPUT_REFINED",
            })
        if self._pending_transcript_turn_id == turn_id:
            self._pending_transcript_turn_id = None

    def _dispatch_allowed(self, *, respect_backoff=True):
        if self.closed or not self.episode_id:
            return False
        if self.input_scope_closed:
            # Microphone input was stopped; the request already in flight may
            # finish, but no new turn may be dispatched for it.
            return False
        if self.active_request is not None:
            return False
        if respect_backoff and self.backoff_until > time.monotonic():
            return False
        return True

    def _busy_reason(self):
        if self.active_request is not None:
            return "active_request"
        if self.backoff_until > time.monotonic():
            return "backoff"
        return "not_allowed"

    async def _start_dispatch(self, kinds, *, recovery_signal=None, candidate=None):
        # 派发准备包含异步日志，需在首次让出前预留，避免切换误判为空闲。
        self._dispatch_starting = True
        try:
            return await self._start_dispatch_inner(kinds, recovery_signal=recovery_signal, candidate=candidate)
        finally:
            self._dispatch_starting = False

    async def _start_dispatch_inner(self, kinds, *, recovery_signal=None, candidate=None):
        """Create one request task without ever waiting for its result."""

        recovery = recovery_signal is not None
        if getattr(self, "inference_switch_pending", False) and not recovery:
            if "LLM_RETRY" not in kinds:
                return False
            kinds = {"LLM_RETRY"}  # 切换等待期间只完成已开始逻辑请求的恢复。
            candidate = None
        dispatch_kind = "normal"
        prompt_kind = "normal"
        dispatch_context = None
        if isinstance(candidate, dict):
            dispatch_kind = str(candidate.get("dispatch_kind") or candidate.get("prompt_kind") or "system_check")
            prompt_kind = str(candidate.get("prompt_kind") or dispatch_kind)
            dispatch_context = dict(candidate)
        elif recovery_signal and recovery_signal.system_check_id:
            dispatch_kind = "system_check_recovery"
            prompt_kind = "exception_recovery"
            dispatch_context = dict(recovery_signal.dispatch_context or {})
            origin_prompt_kind = self._recovery_origin_prompt_kind(recovery_signal)
            dispatch_context.update({
                "system_check_id": recovery_signal.system_check_id,
                "dispatch_kind": dispatch_kind,
                "prompt_kind": prompt_kind,
                "origin_prompt_kind": origin_prompt_kind,
                "owner_scope": "system_check",
            })
        elif "LLM_RETRY" in kinds and self._retry_system_check is not None:
            # 传输重试仍走原单循环；新普通事件优先，旧系统评估不能冒充新用户请求。
            ordinary = set(kinds) - self.scheduler.NON_SEMANTIC_EVENTS - {"LLM_RETRY"}
            if ordinary or self._system_check_stale_reason(self._retry_system_check):
                self._discard_secondary_retry()
                kinds = set(kinds) - {"LLM_RETRY"}
                if not ordinary:
                    return True  # 已消费过期重试事件，不创建请求。
            else:
                dispatch_context = dict(self._retry_system_check)
                dispatch_kind = "system_check_retry"
                prompt_kind = "secondary_mailbox"
                dispatch_context.update(dispatch_kind=dispatch_kind, prompt_kind=prompt_kind)

        scheduled_wakes = []
        if candidate is None and not recovery and "SCHEDULED_WAKE" in kinds:
            scheduled_wakes = list(self._scheduled_wakes)
            if scheduled_wakes:
                dispatch_context = {
                    "dispatch_kind": "scheduled_wake",
                    "scheduled_wakes": scheduled_wakes,
                }
                dispatch_kind = "scheduled_wake"

        if getattr(self, "inference_switch_pending", False) and not recovery and "LLM_RETRY" not in kinds:
            return False
        if not self._dispatch_allowed(respect_backoff=not recovery):
            return False
        # A system check is only valid while the ordinary mailbox is empty.
        # Re-check after each await before creating the provider task.
        if candidate is not None and self._meaningful_pending():
            return False

        self.agent_step_id = uuid4().hex
        self.state = "INVOKING"
        identity = self.identity()
        if not recovery and "LLM_RETRY" not in kinds and prompt_kind != "final_silence":
            self.listening.open()
        self._listening_by_identity[identity] = {
            "scope": self.listening.scope, "logical_id": identity[1],
        }
        source_turn_id = (
            recovery_signal.source_turn_id if recovery_signal and recovery_signal.source_turn_id
            else self.last_turn_id
        )
        if getattr(self, "inference_switch_pending", False) and "LLM_RETRY" in kinds:
            source_turn_id = getattr(self, "_transport_retry_source_turn_id", None) or source_turn_id
        if (
            not recovery and candidate is None
            and {"USER_INPUT_FINALIZED", "USER_INPUT_REFINED"}.intersection(kinds)
            and self._pending_transcript_turn_id
        ):
            source_turn_id = self._pending_transcript_turn_id
        if candidate is None and self.defer_silence_until_output:
            final_input_dispatch = bool(
                {"USER_INPUT_FINALIZED", "USER_INPUT_REFINED"}.intersection(kinds)
            )
            recovery_or_retry = bool(recovery or "LLM_RETRY" in kinds)
            if final_input_dispatch or recovery_or_retry:
                self._bind_pending_silence_request(
                    identity, source_turn_id, allow_rebind=recovery_or_retry,
                )
        system_check_id = None
        if candidate is not None:
            system_check_id = f"system-check-{uuid4().hex}"
            source_turn_id = (
                candidate.get("source_id")
                or candidate.get("speech_turn_id")
                or candidate.get("anchor_turn_id")
            )
            if not source_turn_id:
                return False
            dispatch_context["system_check_id"] = system_check_id
            dispatch_context["speech_turn_id"] = source_turn_id
            dispatch_context["dispatch_kind"] = dispatch_kind
            dispatch_context["prompt_kind"] = prompt_kind
            dispatch_context["owner_scope"] = "system_check"
            dispatch_context["user_speech_epoch"] = self._user_speech_epoch
            dispatch_context["user_speaking_at_dispatch"] = self.user_speaking is True
            if prompt_kind == "secondary_mailbox":
                dispatch_context["secondary_scopes"] = sorted({
                    row["scope"] for row in self._secondary_snapshot().values()})
            self._system_check_turn_ids.add(system_check_id)
            if prompt_kind == "final_silence":
                self._final_system_checks[system_check_id] = dict(dispatch_context)
        elif recovery_signal and recovery_signal.system_check_id:
            system_check_id = recovery_signal.system_check_id
            source_turn_id = (
                dispatch_context.get("speech_turn_id")
                if isinstance(dispatch_context, dict) else recovery_signal.source_turn_id
            ) or recovery_signal.source_turn_id
            if isinstance(dispatch_context, dict):
                dispatch_context["speech_turn_id"] = source_turn_id
                dispatch_context.setdefault("user_speech_epoch", self._user_speech_epoch)
                dispatch_context.setdefault(
                    "user_speaking_at_dispatch", self.user_speaking is True,
                )
            self._system_check_turn_ids.add(system_check_id)
        elif self._is_system_check_context(dispatch_context):
            system_check_id = dispatch_context["system_check_id"]
            source_turn_id = dispatch_context["speech_turn_id"]
            self._system_check_turn_ids.add(system_check_id)
        # reasoning_effort（推理强度）：冻结本次请求参数，后续模式切换不修改本次派发。
        reasoning_effort = "low" if self.reasoning_mode == "deep" else "none"
        if prompt_kind == "kws_wake":
            reasoning_effort = "none"
        from ..inference import MODEL_CAPABILITIES
        reasoning_effort = MODEL_CAPABILITIES.get(getattr(self.provider, "model", ""), {}).get("forced_effort") or reasoning_effort
        self._identity_turns[identity] = source_turn_id
        self.active_request_identity = identity
        self.active_request_source_turn_id = source_turn_id
        self.active_request_kinds = set(kinds)
        self.active_recovery = recovery_signal
        self.active_dispatch_context = dispatch_context
        self.scheduler_last_dispatch_at = time.monotonic()
        controller = getattr(self.output, "controller", None)
        source_timings = getattr(controller, "_turn_timings", {}).get(source_turn_id)
        origin = request_audit.response_scope(kinds, prompt_kind)
        if isinstance(source_timings, dict) and origin == "user":
            source_timings["llm_request"] = self.scheduler_last_dispatch_at
        pending_wait_ms = (
            round(max(0.0, self.scheduler_last_dispatch_at - self._pending_since) * 1000, 3)
            if self._pending_since is not None and candidate is None and not recovery else None
        )
        audit = self._new_request_audit(identity, kinds, dispatch_context, recovery=recovery, recovery_signal=recovery_signal)
        audit.assembly_started_perf = time.perf_counter()
        audit.milestones["dispatch"] = self.scheduler_last_dispatch_at
        if not recovery and self._last_heartbeat_timing is not None:
            scheduled, delivered, sequence = self._last_heartbeat_timing
            audit.milestones.update(heartbeat_scheduled=scheduled, heartbeat_delivered=delivered)
            audit.counters.update(heartbeat_delay_ms=round(max(0., delivered - scheduled) * 1000, 3),
                                  heartbeat_sequence=sequence)
        if pending_wait_ms is not None:
            audit.counters["scheduler_wait_ms"] = pending_wait_ms
        if not recovery:
            await self.log(
                "SCHEDULER_TICK", identity=identity, turn_id=source_turn_id,
                events=sorted(kinds) if candidate is None else ["SYSTEM_CHECK"],
                mode=prompt_kind, dispatch_kind=dispatch_kind,
                prompt_kind=prompt_kind,
                scheduler_generation=(dispatch_context.get("generation")
                                      if isinstance(dispatch_context, dict) else self.scheduler.generation),
                window_index=(dispatch_context.get("window_index")
                              if isinstance(dispatch_context, dict) else None),
                system_check_id=system_check_id,
            )
            if {"USER_INPUT_FINALIZED", "USER_INPUT_REFINED"}.intersection(kinds):
                current_updates = self.inputs.get(source_turn_id or "", {}).get(
                    "transcript_updates", []
                )
                available = [
                    item.get("kind") for item in current_updates
                    if isinstance(item, dict) and item.get("kind") in {"asr_final", "refinement"}
                ]
                triggered_by = [
                    name for event, name in (
                        ("USER_INPUT_FINALIZED", "asr_final"),
                        ("USER_INPUT_REFINED", "refinement"),
                    ) if event in kinds
                ]
                await self.log(
                    "TRANSCRIPT_UPDATES_DISPATCH", identity=identity,
                    turn_id=source_turn_id,
                    transcript_updates_available=available,
                    transcript_updates_triggered_by=triggered_by,
                    same_turn=True,
                )
                logger.info(
                    "transcript.dispatch turn_id=%s available=%s triggered_by=%s same_turn=true",
                    source_turn_id, available, triggered_by,
                )
        await self.log("LLM_DISPATCHED", identity=identity,
                       mode="exception_recovery" if recovery else dispatch_kind,
                       dispatch_kind=("normal" if recovery else dispatch_kind),
                       prompt_kind=("normal" if recovery else prompt_kind),
                       system_check_id=system_check_id,
                       window_index=(dispatch_context.get("window_index")
                                    if isinstance(dispatch_context, dict) else None),
                       silence_elapsed_ms=(dispatch_context.get("silence_elapsed_ms")
                                           if isinstance(dispatch_context, dict) else None),
                       pending_wait_ms=pending_wait_ms,
                       events=sorted(kinds), reasoning_effort=reasoning_effort,
                       error_id=(recovery_signal.error_id if recovery_signal else None))
        if recovery and recovery_signal is not None:
            await self.log("LLM_RECOVERY_STARTED", identity=identity,
                           error_id=recovery_signal.error_id, code=recovery_signal.code)
        if (
            candidate is not None
            and int(candidate.get("generation") or 0) != self.scheduler.generation
        ):
            await self.log(
                "SCHEDULER_FORCED_RESOLVED",
                identity=identity,
                turn_id=source_turn_id,
                window_index=candidate.get("window_index"),
                scheduler_generation=candidate.get("generation"),
                current_scheduler_generation=self.scheduler.generation,
                resolution="superseded_by_new_generation",
                reason="scheduler_generation_changed_before_task_start",
                system_check_id=system_check_id,
            )
            self._identity_turns.pop(identity, None)
            self._listening_by_identity.pop(identity, None)
            if system_check_id:
                self._system_check_turn_ids.discard(system_check_id)
                self._final_system_checks.pop(system_check_id, None)
            self.active_request_identity = None
            self.active_request_source_turn_id = None
            self.active_request_kinds = set()
            self.active_recovery = None
            self.active_dispatch_context = None
            self.state = "WAITING_EVENT" if self.episode_id else "IDLE"
            return False
        if candidate is not None and self._meaningful_pending():
            self._identity_turns.pop(identity, None)
            self._listening_by_identity.pop(identity, None)
            if system_check_id:
                self._system_check_turn_ids.discard(system_check_id)
                self._final_system_checks.pop(system_check_id, None)
            self.active_request_identity = None
            self.active_request_source_turn_id = None
            self.active_request_kinds = set()
            self.active_recovery = None
            self.active_dispatch_context = None
            self.state = "WAITING_EVENT" if self.episode_id else "IDLE"
            return False
        if candidate is not None and prompt_kind == "secondary_mailbox" and (
            self.user_speaking is True or not self._secondary_snapshot()
            or not self.scheduler.secondary_active
            or self._system_check_is_stale(dispatch_context)
        ):
            # 日志和界面回调会让出执行权，派发前必须再次确认讲话、信箱及最终期限。
            self._system_check_turn_ids.discard(system_check_id)
            self._identity_turns.pop(identity, None)
            self._listening_by_identity.pop(identity, None)
            self.active_request_identity = None
            self.active_request_source_turn_id = None
            self.active_request_kinds = set()
            self.active_dispatch_context = None
            self.state = "WAITING_EVENT"
            return False
        if prompt_kind == "final_silence":
            self.listening.suspend()
        self._dispatch_task = asyncio.create_task(
            self._step(identity, kinds, recovery=recovery,
                       recovery_signal=recovery_signal,
                       reasoning_effort=reasoning_effort,
                       dispatch_context=dispatch_context),
            name=f"agent-step-{identity[1]}",
        )
        if candidate is not None and prompt_kind in {"secondary_mailbox", "final_silence"}:
            self.scheduler.mark_forced_dispatched(candidate)
        if scheduled_wakes:
            count = min(len(scheduled_wakes), len(self._scheduled_wakes))
            del self._scheduled_wakes[:count]
        if not recovery and candidate is None:
            self._pending_since = None
        if (not recovery and candidate is None
                and self._pending_transcript_turn_id == source_turn_id):
            self._pending_transcript_turn_id = None
        # 执行本次本地装配直到供应商调用；不等待模型结果。
        await asyncio.sleep(0)
        return True

    async def _start_recovery(self):
        self._recovery_starting = True  # 恢复队列出队至活动请求建立之间也属于原逻辑请求。
        try:
            return await self._start_recovery_inner()
        finally:
            self._recovery_starting = False

    async def _start_recovery_inner(self):
        if not self.recovery_queue or not self._dispatch_allowed(respect_backoff=False):
            return False
        signal = self.recovery_queue.popleft()
        signal.consumed = True
        if self._recovery_origin_prompt_kind(signal) == "secondary_mailbox" and self._system_check_is_stale(signal.dispatch_context):
            self._retry_secondary_by_turn.pop(signal.source_turn_id or "", None)
            self._retry_listening_by_turn.pop(signal.source_turn_id or "", None)
            self._retry_shadow_information_by_turn.pop(signal.source_turn_id or "", None)
            self._system_check_turn_ids.discard(signal.system_check_id)
            await self.log("LLM_RECOVERY_SUPERSEDED", turn_id=signal.source_turn_id,
                           error_id=signal.error_id, reason=self._system_check_stale_reason(signal.dispatch_context),
                           cancelled_request=False)
            return False
        scheduler_generation = self.scheduler.generation
        recovery_queue_wait_ms = round(
            max(0.0, time.monotonic() - signal.queued_at_monotonic) * 1000, 3,
        )
        await self.log("LLM_RECOVERY_STARTING", turn_id=signal.source_turn_id,
                       error_id=signal.error_id, code=signal.code,
                       owner_scope=signal.owner_scope,
                       system_check_id=signal.system_check_id,
                       recovery_queue_wait_ms=recovery_queue_wait_ms)
        if scheduler_generation != self.scheduler.generation:
            # The provider task has not been created yet.  Preserve the
            # existing pre-dispatch ownership rule without cancelling any
            # in-flight request.
            await self.log("LLM_RECOVERY_SUPERSEDED", turn_id=signal.source_turn_id,
                           error_id=signal.error_id, reason="new_input_during_dispatch",
                           cancelled_request=False)
            return False
        started = await self._start_dispatch(
            {"EXCEPTION_RECOVERY", signal.code}, recovery_signal=signal,
        )
        if not started:
            self.recovery_queue.appendleft(signal)
        return started

    async def _on_heartbeat(self, heartbeat_at, *, pulse: HeartbeatPulse | None = None,
                            delivered_at: float | None = None):
        if pulse is not None:
            delivered_at = time.monotonic() if delivered_at is None else delivered_at
            self._last_heartbeat_timing = (pulse.scheduled_at, delivered_at, pulse.sequence)
        observation = getattr(getattr(self, "ledger", None), "screen_observation", None)
        if observation is not None:
            observation.tick(self)
        if pulse is not None:
            delivered_at = time.monotonic() if delivered_at is None else delivered_at
            # 使用回调实际到达时间；暂停后直接跨到当前检查点，不能重放旧二等请求。
            heartbeat_at = max(heartbeat_at, delivered_at)
        previous_window = self.scheduler.window_index
        previous_secondary_window = self.scheduler.secondary_window_index
        was_final_pending = self.scheduler.final_pending
        candidate = self.scheduler.heartbeat(heartbeat_at)
        current_window = self.scheduler.window_index
        secondary_due = self.scheduler.secondary_due(previous_secondary_window)
        if pulse is not None:
            delivered_at = time.monotonic() if delivered_at is None else delivered_at
            delivery_delay_ms = max(0.0, (delivered_at - pulse.scheduled_at) * 1000)
            self._heartbeat_delivered += 1
            self._heartbeat_coalesced += pulse.coalesced_count
            if delivery_delay_ms >= self.scheduler.interval * 1000:
                await self.log(
                    "SCHEDULER_HEARTBEAT_DELAYED",
                    episode_generation=pulse.episode_generation,
                    pulse_sequence=pulse.sequence,
                    scheduled_at=pulse.scheduled_at,
                    delivered_at=delivered_at,
                    delivery_delay_ms=round(delivery_delay_ms, 3),
                    coalesced_count=pulse.coalesced_count,
                    scheduler_generation=self.scheduler.generation,
                    previous_window=previous_window,
                    current_window=current_window,
                    selected_checkpoint=(candidate.get("window_index") if candidate else None),
                )
            if pulse.coalesced_count:
                await self.log(
                    "SCHEDULER_HEARTBEAT_COALESCED",
                    episode_generation=pulse.episode_generation,
                    pulse_sequence=pulse.sequence,
                    scheduled_at=pulse.scheduled_at,
                    delivered_at=delivered_at,
                    delivery_delay_ms=round(delivery_delay_ms, 3),
                    coalesced_count=pulse.coalesced_count,
                    scheduler_generation=self.scheduler.generation,
                    previous_window=previous_window,
                    current_window=current_window,
                    selected_checkpoint=(candidate.get("window_index") if candidate else None),
                )
        if self.scheduler.final_pending and not was_final_pending:
            await self.log("SCHEDULER_FINAL_PENDING",
                           window_index=self.scheduler.FINAL_WINDOW,
                           reason="final_window_crossed",
                           scheduler_generation=self.scheduler.generation)
        self._discard_obsolete_kws_candidate()
        immediate = self._immediate_system_check
        if immediate is not None:
            if int(immediate.get("generation") or 0) != self.scheduler.generation:
                self._immediate_system_check = None
            elif self.active_request is not None or not self._dispatch_allowed():
                return
            elif await self._start_dispatch({"SYSTEM_CHECK"}, candidate=immediate):
                if self._immediate_system_check is immediate:
                    self._immediate_system_check = None
                return
            else:
                return
        if candidate is not None and self._retry_system_check is not None and not (
            self._meaningful_pending() - {"LLM_RETRY"}
        ):
            # 二等评估的重试仍属系统工作；最终静默检查到期时优先结算和交接。
            self._discard_secondary_retry()
        meaningful = self._meaningful_pending()
        if meaningful:
            if not self.scheduler.normal_due(meaningful, at_heartbeat=True):
                return
            if self.active_request is not None:
                return
            if not self._dispatch_allowed():
                return
            kinds = set(self.pending)
            user_kinds = kinds.intersection({
                "USER_SEGMENT_UPDATED", "USER_INPUT_FINALIZED", "USER_INPUT_REFINED",
            })
            source_turn_id = self._pending_transcript_turn_id or self.last_turn_id
            defer = getattr(self, "defer_user_turn", None)
            if user_kinds and source_turn_id and callable(defer) and defer(source_turn_id):
                # 身份尚未结算不等于否决，保留正文和事件供下一心跳或最终稿使用。
                return
            if user_kinds and source_turn_id and callable(self.admit_user_turn):
                try:
                    admitted = bool(self.admit_user_turn(source_turn_id))
                except Exception:
                    # An optional speaker failure must preserve the ordinary
                    # fail-open request policy.
                    logger.exception("speaker.admission_check_failed")
                    admitted = True
                if not admitted:
                    self.inputs.pop(source_turn_id, None)
                    self.pending.difference_update(user_kinds)
                    kinds.difference_update(user_kinds)
                    await self.log("SPEAKER_REQUEST_VETOED", turn_id=source_turn_id,
                                   events=sorted(user_kinds))
                    if not kinds or not self._meaningful_pending():
                        self.pending.clear()
                        self._pending_since = None
                        return
            if getattr(self, "inference_switch_pending", False):
                kinds = set(kinds) & {"LLM_RETRY"}
                self.pending.difference_update(kinds)
            else:
                self.pending.clear()
            if not await self._start_dispatch(kinds):
                self.pending.update(kinds)
            return

        # Activity-only entries are consumed at the heartbeat but never become
        # an LLM request or a Voice-model context item.
        self.pending.clear()
        self._pending_since = None
        if candidate is not None:
            if candidate.get("prompt_kind") == "final_silence":
                readiness = self.can_dispatch_final_silence
                if callable(readiness):
                    try:
                        if not readiness():
                            return
                    except Exception:
                        logger.exception("agent.final_silence_readiness_check_failed")
                        return
            if not self._dispatch_allowed():
                return
            if await self._start_dispatch({"SYSTEM_CHECK"}, candidate=candidate):
                await self.log(
                    "SCHEDULER_FINAL_DISPATCHED",
                    turn_id=candidate.get("speech_turn_id") or candidate.get("anchor_turn_id"),
                    window_index=candidate.get("window_index"),
                    scheduler_generation=candidate.get("generation"),
                    system_check_id=(self.active_dispatch_context.get("system_check_id")
                                     if isinstance(self.active_dispatch_context, dict) else None),
                )
                return
            return

        if not secondary_due or not self._secondary_snapshot():
            return
        if self.user_speaking is True:
            self._secondary_skipped_speaking += 1
            await self.log("SECONDARY_MAILBOX_SKIPPED", reason="user_speaking",
                           window_index=self.scheduler.secondary_window_index, pending_count=len(self._secondary_snapshot()))
            return
        if not self._dispatch_allowed():
            self._secondary_skipped_busy += 1
            await self.log("SECONDARY_MAILBOX_SKIPPED", reason=self._busy_reason(),
                           window_index=self.scheduler.secondary_window_index, pending_count=len(self._secondary_snapshot()))
            return
        secondary_candidate = self.scheduler.secondary_candidate(now=heartbeat_at)
        if secondary_candidate is not None and await self._start_dispatch(
            {"SYSTEM_CHECK"}, candidate=secondary_candidate,
        ):
            self._secondary_dispatched += 1
            await self.log("SECONDARY_MAILBOX_DISPATCHED", window_index=secondary_candidate["window_index"],
                           pending_count=len(self._secondary_snapshot()),
                           system_check_id=self.active_dispatch_context.get("system_check_id"))

    async def _settle_final_system_check(self, system_check_id: str) -> None:
        context = self._final_system_checks.pop(system_check_id, None)
        if context is None or system_check_id in self._settled_final_system_checks:
            return
        self._settled_final_system_checks.add(system_check_id)
        if int(context.get("generation") or 0) != self.scheduler.generation:
            return
        self.listening.close()
        cleared = self.ledger.clear_shadow_progress()
        self._secondary_cleared_final += cleared
        if cleared:
            await self.log("SECONDARY_MAILBOX_CLEARED_FINAL", count=cleared,
                           scheduler_generation=self.scheduler.generation)
        callback = self.on_final_system_check_settled
        if not callable(callback):
            return
        result = callback(dict(context))
        if asyncio.iscoroutine(result):
            await result

    async def _finish_active_request(self, request):
        """Consume a completed request task without blocking the heartbeat."""

        if request is None or request not in (self.active_request, self._dispatch_task):
            return
        identity = self.active_request_identity or self.identity()
        source_turn_id = self.active_request_source_turn_id
        recovery_signal = self.active_recovery
        recovery = recovery_signal is not None
        dispatch_context = self.active_dispatch_context
        system_check_id = (
            dispatch_context.get("system_check_id")
            if self._is_system_check_context(dispatch_context) else None
        )

        def discard_shadow_snapshot(snapshot) -> None:
            if not isinstance(snapshot, dict):
                return
            version = snapshot.get("version")
            if isinstance(version, int) and not isinstance(version, bool):
                self.ledger.consume_shadow_information(version)

        settle_pending_silence = False
        step_outcome = None
        try:
            step_outcome = request.result()
            settle_pending_silence = step_outcome in {
                "completed", "system_check_stale", "terminal_failure",
                "recovery_exhausted",
            }
            if recovery and recovery_signal is not None:
                await self.log(
                    "LLM_RECOVERY_COMPLETED" if step_outcome == "completed" else "LLM_RECOVERY_FAILED",
                    identity=identity, error_id=recovery_signal.error_id,
                    outcome=step_outcome or "cancelled",
                )
            if step_outcome == "completed":
                context = dispatch_context if isinstance(dispatch_context, dict) else {}
                prompt = context.get("origin_prompt_kind") or context.get("prompt_kind")
                reason = ("final_silence" if prompt == "final_silence" else "secondary_mailbox"
                          if prompt == "secondary_mailbox" else "dsh_information"
                          if context.get("shadow_information") or "SHADOW_INFORMATION" in self.active_request_kinds else None)
                if reason:
                    self._track_background_tool(asyncio.create_task(self._notify_research(
                        f"evaluated:{identity[1]}", reason, silent=reason == "final_silence"), name="research-opportunity"))
                if source_turn_id:
                    self._closed_model_turns.add(source_turn_id)
                self._retry_model_context = None
                self._transport_retry_attempts_by_turn.pop(source_turn_id or "", None)
                self._retry_shadow_information_by_turn.pop(source_turn_id or "", None)
                self._retry_secondary_by_turn.pop(source_turn_id or "", None)
                self._retry_listening_by_turn.pop(source_turn_id or "", None)
            elif recovery:
                retry_snapshot = self._retry_shadow_information_by_turn.pop(source_turn_id or "", None)
                discard_shadow_snapshot(
                    recovery_signal.shadow_information if recovery_signal is not None
                    else retry_snapshot
                )
            self.backoff_step = 0
            self.backoff_until = 0.0
        except asyncio.CancelledError:
            if self.closed:
                raise
            discard_shadow_snapshot(
                self._retry_shadow_information_by_turn.pop(source_turn_id or "", None)
            )
        except Exception as exc:
            if getattr(exc, "error_code", None) == "IMAGE_REFERENCE_INVALID" and self._retry_model_context:
                self._retry_model_context.pop("prepared_messages", None)
            # 最终静默及关键词唤醒检查的传输失败直接结算；二等检查可限次重试，
            # 但必须保留原系统评估作用域，不能退化为普通用户请求。
            failed_prompt_kind = (
                dispatch_context.get("origin_prompt_kind") or dispatch_context.get("prompt_kind")
                if isinstance(dispatch_context, dict) else None
            )  # 失败请求的原始场景；协议恢复失败后传输重试也必须保留。
            terminal_system_check = bool(
                system_check_id and isinstance(dispatch_context, dict)
                and failed_prompt_kind in {"final_silence", "kws_wake"}
            )
            retryable = bool(getattr(exc, "retryable", False)) and not terminal_system_check and not self.input_scope_closed
            await self.log(
                "AGENT_ERROR", error=str(exc)[:300],
                error_layer=getattr(exc, "error_layer", "runtime"),
                error_code=getattr(exc, "error_code", type(exc).__name__),
                retryable=retryable,
            )
            if retryable:
                retry_key = source_turn_id or ""
                attempts = self._transport_retry_attempts_by_turn.get(retry_key, 0)
                limit = int(getattr(self.provider, "transport_retry_limit", 2))
                if attempts >= limit:
                    discard_shadow_snapshot(
                        self._retry_shadow_information_by_turn.pop(retry_key, None)
                    )
                    settle_pending_silence = True
                    await self.log("LLM_TRANSPORT_RETRY_EXHAUSTED", identity=identity,
                                   turn_id=source_turn_id, attempts=attempts, limit=limit)
                    await self.emit("error", {
                        "conversation_id": identity[0], "request_id": identity[1],
                        "turn_id": source_turn_id, "input_id": source_turn_id,
                        "code": "LLM_PROVIDER_UNAVAILABLE",
                        "message": "模型服务暂时不可用，本轮未完成；请稍后继续。",
                        "recoverable": True, "retry_after_event": True,
                    })
                    latest = self.inputs.get(source_turn_id or "", {})
                    if latest.get("final") and not self.output.active:
                        await self._emit_turn_settled(identity, source_turn_id,
                                                      "provider_unavailable")
                    self.backoff_step = 0
                    self.backoff_until = 0.0
                else:
                    self._transport_retry_attempts_by_turn[retry_key] = attempts + 1
                    waits = (0.8, 1.6, 3.2, 8.0)
                    self.backoff_step = min(attempts + 1, len(waits))
                    wait_seconds = waits[self.backoff_step - 1]
                    self.backoff_until = time.monotonic() + wait_seconds
                    await self.log("LLM_BACKOFF", seconds=wait_seconds, step=self.backoff_step)
                    self.pending.add("LLM_RETRY")
                    self._transport_retry_source_turn_id = retry_key  # 重试源轮次，切换等待不能借新输入启动普通请求。
                    if system_check_id and failed_prompt_kind == "secondary_mailbox":
                        self._retry_system_check = dict(dispatch_context)
                    if self.queue.empty():
                        self.queue.put_nowait(True)
            else:
                discard_shadow_snapshot(
                    self._retry_shadow_information_by_turn.pop(source_turn_id or "", None)
                )
                settle_pending_silence = True
                self.backoff_step = 0
                self.backoff_until = 0.0
            latest = self.inputs.get(source_turn_id or "", {})
            if latest.get("final") and not self.output.active and not retryable:
                await self._emit_turn_settled(identity, source_turn_id, "agent_error")
        finally:
            secondary_retry_pending = bool(
                self._retry_system_check and "LLM_RETRY" in self.pending
                and self._retry_system_check.get("system_check_id") == system_check_id
            )
            if "LLM_RETRY" not in self.pending and not any(
                signal.source_turn_id == source_turn_id for signal in self.recovery_queue
            ):
                self._settle_screen_context(source_turn_id or "", step_outcome)
                self._retry_secondary_by_turn.pop(source_turn_id or "", None)
                self._retry_listening_by_turn.pop(source_turn_id or "", None)
                if self._retry_system_check and self._retry_system_check.get("system_check_id") == system_check_id:
                    self._retry_system_check = None
                self._retry_model_context = None
            if settle_pending_silence:
                await self._settle_pending_silence_after_request(
                    identity, source_turn_id,
                    step_outcome or "request_settled",
                )
            active_request_duration_ms = (
                round(max(0.0, time.monotonic() - self.request_started_at) * 1000, 3)
                if self.request_started_at is not None else None
            )
            await self.log(
                "LLM_ACTIVE_REQUEST_FINISHED",
                identity=identity,
                turn_id=source_turn_id,
                system_check_id=system_check_id,
                active_request_duration_ms=active_request_duration_ms,
                active_request_concurrency_peak=self.max_request_concurrency,
            )
            self.request_started_at = None
            self.active_request_count = max(0, self.active_request_count - 1)
            self.active_request = None
            self._dispatch_task = None
            self.active_request_identity = None
            self.active_request_source_turn_id = None
            self.active_request_kinds = set()
            self.active_recovery = None
            self.active_dispatch_context = None
            self.last_llm_completed_at = time.monotonic()
            self._listening_by_identity.pop(identity, None)
            if (system_check_id in self._system_check_turn_ids
                    and system_check_id not in self._system_check_output_turn_ids
                    and not secondary_retry_pending
                    and not any(
                        signal.system_check_id == system_check_id
                        for signal in self.recovery_queue
                    )):
                # No speech candidate was created by this system-check.  If
                # one was created, output_completed owns the final cleanup;
                # keeping the ID until then prevents a cancellation race from
                # losing owner_scope=system_check.
                self._system_check_turn_ids.discard(system_check_id)
                await self._settle_final_system_check(system_check_id)
        self.state = "WAITING_EVENT" if self.episode_id else "IDLE"
        try:
            await self.emit("agent.episode", self.snapshot(include_history=False))
        finally:
            for request_identity in tuple(self._identity_turns):
                self.release_request_origin(request_identity)

    async def _run(self):
        """Serialise runtime state while an independent thread owns the clock."""

        wake_task = asyncio.create_task(self.queue.get(), name="agent-episode-wakeup")
        heartbeat_task = asyncio.create_task(
            self.heartbeat_queue.get(), name="agent-heartbeat-wakeup",
        )
        try:
            while not self.closed and self.episode_id is not None:
                active = self.active_request or self._dispatch_task
                waiters = {wake_task, heartbeat_task}
                if active is not None:
                    waiters.add(active)
                done, _ = await asyncio.wait(
                    waiters, return_when=asyncio.FIRST_COMPLETED,
                )
                wake_ready = wake_task in done
                if wake_ready:
                    try:
                        wake_task.result()
                    except asyncio.CancelledError:
                        if self.closed:
                            raise
                    wake_task = asyncio.create_task(self.queue.get(), name="agent-episode-wakeup")
                heartbeat_pulse = None
                if heartbeat_task in done:
                    heartbeat_pulse = heartbeat_task.result()
                    heartbeat_task = asyncio.create_task(
                        self.heartbeat_queue.get(), name="agent-heartbeat-wakeup",
                    )
                if active is not None and active in done and active in (self.active_request, self._dispatch_task):
                    await self._finish_active_request(active)

                # Recovery is the existing bounded exception path.  It shares
                # this loop but may begin as soon as its queue is observed;
                # ordinary and forced dispatches remain heartbeat-bound.
                await self._start_recovery()

                # If a provider task finished exactly as the timeout fired,
                # consume it before considering a new heartbeat dispatch.
                if self.active_request is not None and self.active_request.done():
                    await self._finish_active_request(self.active_request)

                await self._dispatch_immediate_system_check()
                if heartbeat_pulse is not None:
                    if heartbeat_pulse.episode_generation != self._heartbeat_episode_generation:
                        await self.log(
                            "SCHEDULER_HEARTBEAT_STALE",
                            episode_generation=heartbeat_pulse.episode_generation,
                            pulse_sequence=heartbeat_pulse.sequence,
                        )
                    else:
                        delivered_at = time.monotonic()
                        await self._on_heartbeat(
                            heartbeat_pulse.scheduled_at,
                            pulse=heartbeat_pulse,
                            delivered_at=delivered_at,
                        )
        except asyncio.CancelledError:
            pass
        finally:
            if wake_task is not None and not wake_task.done():
                wake_task.cancel()
                await asyncio.gather(wake_task, return_exceptions=True)
            if heartbeat_task is not None and not heartbeat_task.done():
                heartbeat_task.cancel()
                await asyncio.gather(heartbeat_task, return_exceptions=True)
            if self.runner is asyncio.current_task():
                if self._heartbeat_clock is not None:
                    await self._stop_heartbeat_clock()
                self.runner = None









    @staticmethod
    def _model_speak_state(snapshot, *, conversation_id=None, turn_id=None):
        """Expose speech semantics, not queue implementation identifiers."""

        if not isinstance(snapshot, dict):
            return {"state": "empty", "owner_scope": "none", "continuation_mode": "none"}
        state = str(snapshot.get("queue_status") or "empty")
        if state == "empty":
            value = {"state": "empty", "owner_scope": "none", "continuation_mode": "none"}
            # With no active transaction the only honest location of "where the
            # speech continues" is what the listener already heard.  Without
            # this the authoritative state block reported nothing at exactly
            # the moment a barge-in interrupted the answer, which is why a
            # model re-issued the whole sentence from the first character.
            delivery = _heard_delivery(snapshot.get("delivery"))
            if delivery is not None:
                value["delivery"] = delivery
            return value
        same_turn = bool(
            conversation_id and turn_id
            and snapshot.get("conversation_id") == conversation_id
            and snapshot.get("turn_id") == turn_id
        )
        text = str(snapshot.get("text") or "")
        raw_parts = snapshot.get("_model_text_parts")
        part_names = (
            "committed_prefix", "current_clause", "prefetched_clause", "revisable_tail",
        )
        parts_valid = bool(snapshot.get("_model_text_parts_valid", True))
        if isinstance(raw_parts, dict) and all(isinstance(raw_parts.get(key), str) for key in part_names):
            parts = {key: raw_parts[key] for key in part_names}
            parts_valid = parts_valid and "".join(parts.values()) == text
            sent_chars = snapshot.get("sent_chars")
            if isinstance(sent_chars, int):
                locked = parts["committed_prefix"] + parts["current_clause"] + parts["prefetched_clause"]
                parts_valid = parts_valid and 0 <= sent_chars <= len(text) and locked == text[:sent_chars]
        else:
            sent_chars = snapshot.get("sent_chars")
            if isinstance(sent_chars, int) and 0 <= sent_chars <= len(text):
                parts = {
                    "committed_prefix": text[:sent_chars],
                    "current_clause": "",
                    "prefetched_clause": "",
                    "revisable_tail": text[sent_chars:],
                }
            else:
                parts = {
                    "committed_prefix": text,
                    "current_clause": "",
                    "prefetched_clause": "",
                    "revisable_tail": "",
                }
                parts_valid = False
        if not parts_valid:
            parts = {
                "committed_prefix": text,
                "current_clause": "",
                "prefetched_clause": "",
                "revisable_tail": "",
            }
        same_conversation = bool(conversation_id and snapshot.get("conversation_id") == conversation_id)
        continuation_mode = (
            "rewrite_tail"
            if same_conversation and parts_valid and bool(snapshot.get("rewritable"))
            else "none"
        )
        value = {
            "state": state,
            "owner_scope": "current_turn" if same_turn else "previous_turn",
            "continuation_mode": continuation_mode,
            "text_parts": parts,
        }
        delivery = snapshot.get("delivery")
        if isinstance(delivery, dict) and delivery.get("speech_id") == snapshot.get("speech_id"):
            heard = delivery.get("heard_text")
            if isinstance(heard, str) and heard:
                value["delivery"] = {"heard_text": heard}
        return value

    async def _request_output_cancel(self, reason: str) -> None:
        """Apply the cancellation now without putting its receipt on the decision path."""
        self._schedule_output_cancel_confirmed(reason)

    async def _apply_revision_tail(self, identity, turn_id, snapshot, tail, *, emotion, controls=None,
                                   dispatch_context=None):
        """revision（尾巴修订）只修改请求快照仍匹配的活动事务，拒绝过期边界。"""
        proposal = str(tail or "")
        if not proposal.strip():
            return None
        snapshot = snapshot if isinstance(snapshot, dict) else {}
        current = getattr(self.output, "speak_snapshot", {})
        current = current if isinstance(current, dict) else {}
        speech_id = snapshot.get("speech_id")
        reason = None
        if not speech_id or snapshot.get("conversation_id") != identity[0]:
            reason = "no_owned_transaction"
        elif any(current.get(key) != snapshot.get(key) for key in (
                "speech_id", "output_generation", "sent_chars", "text", "text_revision")):
            reason = "request_boundary_changed"
        elif not snapshot.get("rewritable") or not current.get("rewritable"):
            reason = "revision_window_closed"
        active = str(snapshot.get("text") or "")
        sent_chars = snapshot.get("sent_chars")
        if not isinstance(sent_chars, int):
            reason = reason or "missing_confirmation_boundary"
            sent_chars = len(active)
        locked = active[:sent_chars]
        system_check_id = (dispatch_context.get("system_check_id")
                           if isinstance(dispatch_context, dict) else None)
        if reason is None and locked.endswith(proposal):
            self.minor_protocol_feedback.append({
                "field": "speak.text", "provided_chars": len(proposal),
                "applied": "noop_tail_already_locked",
                "hint": "该尾巴已锁定无需修订；没有新内容时使用 wait（等待）。",
            })
            await self.log("SPEECH_REVISION_NOOP", identity=identity, turn_id=turn_id,
                           speech_id=speech_id, locked_chars=len(locked),
                           context_locked_chars=sent_chars, apply_locked_chars=current.get("sent_chars"),
                           new_tail_chars=len(proposal), reason="tail_already_locked",
                           system_check_id=system_check_id)
            return "noop"
        rewrite = getattr(self.output, "rewrite_unsent", None)
        if reason is None and callable(rewrite):
            control_kwargs = {}
            if controls is not None and hasattr(self.output, "speech_control_epoch"):
                control_kwargs = {"controls": controls,
                                  "control_epoch": snapshot.get("_speech_control_epoch"),
                                  "control_profile": snapshot.get("_speech_control_profile")}
            rewritten = await rewrite(
                identity, turn_id, speech_id=speech_id, text=proposal,
                expected_generation=snapshot.get("output_generation"),
                expected_sent_chars=sent_chars, expected_text=active,
                expected_text_revision=snapshot.get("text_revision", 0),
                **control_kwargs,
            )
            if rewritten is not None:
                await self.log("SPEECH_REVISED", identity=identity, turn_id=turn_id,
                               path="rewrite", speech_id=rewritten.speech_id,
                               speech_turn_id=snapshot.get("turn_id"),  # 原播报所属轮次。
                               locked_chars=len(locked), new_tail_chars=len(proposal),
                               context_locked_chars=sent_chars,
                               apply_locked_chars=getattr(rewritten, "sent_chars", sent_chars),
                               system_check_id=system_check_id)
                return rewritten
        reason = reason or "confirmation_boundary_changed"
        self.minor_protocol_feedback.append({
            "field": "speak.text", "applied": "rejected_boundary_changed",
            "reason": reason,
            "hint": "修订未受理：请求中的尾巴边界已失效或不可修订。核对最新输出状态并遵守固定队列规则；"
                    "边界变化不构成取消理由，不得为此取消重讲，没有允许的必要变更时 wait（等待）。",
        })
        await self.log("SPEECH_REVISION_REJECTED", identity=identity, turn_id=turn_id,
                       speech_id=speech_id, reason=reason, context_locked_chars=sent_chars,
                       apply_locked_chars=current.get("sent_chars"),
                       new_tail_chars=len(proposal),
                       system_check_id=system_check_id)
        return None

    def _completed_speech_guard(self, identity, turn_id, *, allow_same_turn=False):
        """Return a settled delivery usable as an exact-text baseline.

        A preceding turn is observational only: it may protect against an
        accidental copied prefix, but it never grants same-turn continuation.
        A completed speech from this turn is eligible only during an explicit
        ASR transcript reassessment.  That narrow opt-in lets a late
        refinement suppress an exact replay or create a suffix successor
        without making arbitrary heartbeats extend old speech.

        An interrupted delivery qualifies through its ``heard_text`` instead
        of its full text: the listener provably received that prefix, so a
        re-issued answer may resume there rather than from the first
        character.  The partial remainder is never treated as delivered.
        """

        item = getattr(self.output, "last_completed_speech", None)
        conversation_id = identity[0] if isinstance(identity, (tuple, list)) and identity else None
        if not isinstance(item, dict):
            return None
        heard = item.get("heard_text")
        if (
            not conversation_id or not turn_id
            or item.get("conversation_id") != conversation_id
            or not isinstance(heard, str) or not heard
        ):
            return None
        completed = (item.get("status") == "completed"
                     and item.get("delivery_status") == "full")
        interrupted = (item.get("delivery_status") == "partial"
                       and item.get("termination") in {"interrupted", "replaced"})
        if not completed and not interrupted:
            return None
        same_turn = item.get("turn_id") == turn_id
        if same_turn and not allow_same_turn:
            return None
        return {
            "text": heard,
            "speech_id": item.get("speech_id"),
            "generation": item.get("output_generation"),
            "source": ("completed_same_turn_guard" if same_turn
                       else "completed_guard" if completed
                       else "heard_prefix_guard"),
        }





    def _provider_stream(self, messages, *, reasoning_effort=None):
        if self._dispatch_task is not None and self._dispatch_task is asyncio.current_task() and self.active_request is None:
            self.active_request = self._dispatch_task
            self.active_request_count += 1
            self.max_request_concurrency = max(self.max_request_concurrency, self.active_request_count)
        if getattr(self.provider, "supports_decision_schema", False):
            return self.provider.stream_events(
                messages,
                json_mode=True,
                schema=self._decision_schema(),
                reasoning_effort=reasoning_effort,
            )
        return self.provider.stream_events(messages, json_mode=True)

    async def _submit_shadow_actions(self, identity, turn_id, actions: tuple[Action, ...]) -> bool:
        """Submit content-free wakes after the whole decision validates."""

        for action in actions:
            try:
                if action.name != "request_shadow" or self.shadow_waker is None:
                    raise ValueError(f"action not permitted: {action.name}")
                parse_shadow_wake(action.arguments)
                current = self.inputs.get(turn_id, {})
                project_speaker = getattr(self.ledger, "project_shadow_speaker_summary", None)
                if callable(project_speaker) and isinstance(current, dict):
                    project_speaker(turn_id, dict(current.get("speaker_summary") or {}))
                merge = getattr(self.ledger, "project_shadow_current_turn", None)
                if callable(merge) and isinstance(current, dict):
                    merge(
                        turn_id, str(current.get("text") or ""),
                        str(current.get("refined_text") or ""),
                    )
                # turn_id（用户轮次）只在内部传递，固定 request_shadow（后台请求）参数不变。
                try:
                    accepts_turn = "turn_id" in inspect.signature(self.shadow_waker).parameters
                except (TypeError, ValueError):
                    accepts_turn = False
                result = self.shadow_waker(turn_id=turn_id) if accepts_turn else self.shadow_waker()
                if asyncio.iscoroutine(result):
                    result = await result
                await self.log(
                    "SHADOW_WAKE", identity=identity, turn_id=turn_id, result=str(result),
                )
            except (ValueError, TypeError) as exc:
                await self.log("SHADOW_WAKE_ERROR", identity=identity, turn_id=turn_id,
                               error=str(exc)[:300])
                return False
        return True

    def _track_background_tool(self, task: asyncio.Task) -> None:
        self._background_tools.add(task)
        task.add_done_callback(self._background_tools.discard)

    async def _dispatch_actions_v06(self, identity, turn_id, envelope: DecisionEnvelope,
                                    *, system_check=None, system_check_id=None,
                                    system_check_prompt_kind=None) -> None:
        actions = envelope.actions
        if system_check is None:
            system_check = turn_id in self._system_check_turn_ids
        # 二等检查沿用普通动作能力；最终静默及关键词唤醒检查仍禁止动作。
        # SHADOW_INFORMATION is an ordinary dispatch and follows the normal
        # advertised-action policy.
        if system_check and system_check_prompt_kind != "secondary_mailbox" and actions:
            await self.log(
                "SYSTEM_CHECK_ACTION_REJECTED", identity=identity, turn_id=turn_id,
                system_check_id=system_check_id or turn_id, owner_scope="system_check",
                prompt_kind=system_check_prompt_kind,
                action_names=[action.name for action in actions],
                action_count=len(actions),
            )
            return
        shadow_actions = tuple(action for action in actions if action.name == "request_shadow")
        research_actions = tuple(action for action in actions if action.name == "read_research_card")
        approval_actions = tuple(action for action in actions if action.name == "resolve_approvals")
        screen_actions = tuple(a for a in actions if a.name == "capture_screen")
        listening_actions = tuple(a for a in actions if a.name == "continue_listening")
        observation_actions = tuple(a for a in actions if a.name in {"screen_companion", "record_observation_point", "recall_observation", "read_interaction_originals"})
        invalid = tuple(action for action in actions if action.name not in {"request_shadow", "capture_screen", "continue_listening", "screen_companion", "record_observation_point", "recall_observation", "read_interaction_originals", "read_research_card", "resolve_approvals"})
        if invalid:
            raise ActionContractError("unsupported action: " + ", ".join(action.name for action in invalid))
        from .decision_envelope import _validate_schema_subset
        definitions = {item["name"]: item["parameters"] for item in self._session_action_definitions()}
        for index, action in enumerate(actions):
            path = f"$.actions[{index}]"
            if action.name not in definitions:
                raise ActionContractError("动作当前不可用", path=path + ".name", code="ACTION_UNAVAILABLE")
            valid, code, field = _validate_schema_subset(action.arguments, definitions[action.name], path + ".arguments")
            if not valid:
                raise ActionContractError(f"{action.name}（动作）参数不符合定义：{field}（字段路径），{code}（错误码）", path=field or path, code=code or "INVALID_ARGUMENT")
        if listening_actions:
            advertised = {row.get("name") for row in self._session_action_definitions()}
            if not self.tools_enabled or "continue_listening" not in advertised:
                raise ActionContractError("continue_listening（持续倾听）当前不可用")
            if len(listening_actions) != 1:
                raise ActionContractError("continue_listening（持续倾听）每次决策最多一次")
            arguments = listening_actions[0].arguments
            if (set(arguments) != {"count"} or type(arguments["count"]) is not int
                    or arguments["count"] not in (1, 2, 3)):
                raise ActionContractError("continue_listening count（注入次数）必须为整数1、2或3")
        # 所有动作参数先校验，再施加本地或后台副作用。
        if len(approval_actions) > 1:
            raise ActionContractError("resolve_approvals（审批答复）每份决策最多一次")
        if len(research_actions) > 1:
            raise ActionContractError("read_research_card（读取卡片）每次决策最多一页")
        if sum(action.name == "screen_companion" for action in actions) > 1:
            raise ActionContractError("screen_companion（持续观察）每份决策最多一次，不能并发开启和退出")
        if len(shadow_actions) > 1:
            raise ActionContractError("request_shadow（后台请求）每份决策最多一次", code="TOO_MANY_BACKGROUND_REQUESTS")
        if shadow_actions:
            for action in shadow_actions:
                try:
                    parse_shadow_wake(action.arguments)
                except ValueError as exc:
                    raise ActionContractError(str(exc), path="$.actions.arguments.request") from exc
        if screen_actions and any(a.arguments.get("request") is not True for a in screen_actions):
            raise ActionContractError("capture_screen（截屏）request（请求信号）必须为 true（真值）", path="$.actions.arguments.request")
        if listening_actions:
            context = self._listening_by_identity.get(identity, {
                "scope": self.listening.scope, "logical_id": identity[1]})
            result = ({"accepted": 0, "reason": "input_scope_closed"} if self.input_scope_closed or self.closed
                      else self.listening.request(listening_actions[0].arguments["count"],
                           scope=context["scope"], logical_id=context["logical_id"]))
            await self.log("LISTENING_REQUEST", identity=identity, turn_id=turn_id,
                           requested_count=listening_actions[0].arguments["count"], **result)
        if screen_actions:
            if self._screen_task is None or self._screen_task.done():
                target = screen_actions[0].arguments.get("target", "desktop")
                self._screen_task = asyncio.create_task(self._capture_screen_action(identity, turn_id, target), name="screen-capture")
                self._track_background_tool(self._screen_task)
        if observation_actions:
            self._track_background_tool(asyncio.create_task(
                self._execute_observation_actions(identity, observation_actions), name="observation-query"))
        if shadow_actions:
            self._track_background_tool(asyncio.create_task(
                self._submit_shadow_actions(identity, turn_id, shadow_actions),
                name=f"shadow-wake-{turn_id}",
            ))
        if approval_actions and not system_check and not self.input_scope_closed:
            source_turn = self._identity_turns.get(identity, turn_id)
            if source_turn:
                self._track_background_tool(asyncio.create_task(
                    self._resolve_approvals(identity, source_turn, approval_actions[0].arguments),
                    name=f"approval-decisions-{source_turn}",
                ))
        if research_actions:
            self._track_background_tool(asyncio.create_task(
                self._read_research_card(identity, self._identity_turns.get(identity, turn_id), research_actions[0].arguments,
                                         input_scope=self._listening_by_identity.get(identity, {}).get("scope", self.listening.scope)),
                name=f"research-card-{turn_id}",
            ))

    async def _resolve_approvals(self, identity, turn_id: str, arguments: dict) -> None:
        resolver = getattr(self.registry, "approval_resolver", None)
        if not callable(resolver) or self.closed or self.input_scope_closed or identity[0] != self.episode_id:
            return
        reply = await resolver(arguments, turn_id)
        if (self.closed or self.input_scope_closed or identity[0] != self.episode_id
                or (not reply.get("decisions") and reply.get("result") != "unconfirmed")):
            return
        from ..session.contracts import ToolExchange
        from ..core.events import utc_now_iso
        self.ledger.commit_tool(ToolExchange(
            name="resolve_approvals", arguments=dict(arguments), result=reply,
            executed_at=utc_now_iso(), conversation_id=identity[0], request_id=identity[1],
        ))
        if reply.get("result") == "unconfirmed" or any(row.get("result") in {"accepted", "unknown"} for row in reply["decisions"]):
            self._wake("APPROVAL_RESULT")

    async def _read_research_card(self, identity, turn_id, arguments, *, input_scope=None):
        """读取结果沿正式账本进入历史，只唤醒仍属于原用户轮次的一次评估。"""
        from ..session.contracts import ToolExchange
        from ..core.events import utc_now_iso
        seen = getattr(self, "_research_read_pages", None)
        if seen is None:
            seen = self._research_read_pages = set()  # _research_read_pages（已处理页的去重集合）。
        token = (identity, arguments.get("source", "research_card"), arguments["id"], arguments.get("section"),
                 arguments.get("revision"), arguments["offset"], arguments["limit"])
        listening = getattr(self, "listening", None)
        if input_scope is None:
            input_scope = getattr(listening, "scope", None)
        if (token in seen or self.closed or self.input_scope_closed or identity[0] != self.episode_id
                or input_scope != getattr(listening, "scope", None)):
            return
        seen.add(token)
        # 二等评估也能按需阅读，后续机会归属其发起时的用户轮次。
        owner_turn = self.last_turn_id if turn_id in getattr(self, "_system_check_turn_ids", ()) else turn_id
        if arguments.get("source") == "device":
            error = None
            try:
                if arguments.get("section") == "cursor" and not self.registry.supports_images:
                    raise ValueError("当前模型不支持光标图")
                self.registry.device_materials.prepare(arguments)
            except (RuntimeError, ValueError) as exc:
                error = str(exc)
            if self.last_turn_id == owner_turn:
                self._device_read = (identity, owner_turn, input_scope, dict(arguments), error)
                self._wake("RESEARCH_CARD_READY", turn_id=owner_turn)
            return
        try:
            result = await self.registry.read_research(arguments, f"read-card:{identity[1]}")
        except Exception as exc:
            result = {"error": str(exc)[:500]}  # error（读取失败）：仍为原请求提供一次可审查结果。
        if (self.closed or self.input_scope_closed or identity[0] != self.episode_id
                or input_scope != getattr(listening, "scope", None)):
            return
        self.ledger.commit_tool(ToolExchange(name="read_research_card", arguments=dict(arguments), result=result,
            executed_at=utc_now_iso(), conversation_id=identity[0], request_id=identity[1]))
        if self.last_turn_id == owner_turn:
            self._wake("RESEARCH_CARD_READY", turn_id=owner_turn)

    def _freeze_device_read(self):
        pending = getattr(self, "_device_read", None)
        if pending is None:
            return
        self._device_read = None
        identity, turn, scope, args, error = pending
        if (self.closed or self.input_scope_closed or identity[0] != self.episode_id
                or self.listening.scope != scope or turn != self.last_turn_id):
            return
        from ..session.contracts import ToolExchange
        from ..core.events import utc_now_iso
        try:
            if error:
                raise ValueError(error)
            result, image = self.registry.device_materials.ready(args)
            if image:
                packet = self.ledger.live_screen_capture(image["packet"]["capture_id"])
                if packet is None:
                    packet = self.ledger.store_screen_capture(image["packet"], self.episode_id, turn or "")
                self.ledger.commit_screen_capture(packet)
        except (RuntimeError, ValueError) as exc:
            result = {"error": str(exc)[:240]}
        self.ledger.commit_tool(ToolExchange(name="read_research_card", arguments=args, result=result,
            executed_at=utc_now_iso(), conversation_id=identity[0], request_id=identity[1]))

    async def _notify_research(self, request_id, reason, *, silent=False):
        notify = getattr(self.registry, "research_opportunity", None)
        if not callable(notify) or self.closed:
            return
        try:
            await notify(str(request_id), reason, silent=silent)
        except Exception as exc:
            await self.log("RESEARCH_OPPORTUNITY_UNAVAILABLE", reason=reason, error_type=type(exc).__name__)

    async def accept_shadow_event(self, event: ShadowEvent) -> None:
        """Project a Bridge event into the Voice ledger and scheduler.

        The event's lifecycle fields are local control metadata; its text is
        explicitly marked untrusted by the ledger before a later main-model
        request sees it.
        """
        if self.closed or (event.kind == "progress" and self.input_scope_closed):
            return
        await self.ensure_episode()
        previous_version = self.ledger._shadow_progress_version
        if not self.ledger.commit_shadow_event(event):
            await self.log("SHADOW_EVENT_DUPLICATE", event_id=event.event_id, event_kind=event.kind)
            return
        if self.ledger._shadow_progress_version != previous_version:
            await self.log("SECONDARY_MAILBOX_ENQUEUED", source=event.source,
                           version=self.ledger._shadow_progress_version,
                           pending_count=len(self._secondary_snapshot()))
        await self.log("SHADOW_EVENT", event_id=event.event_id, event_kind=event.kind)
        if event.kind == "information":
            if self.ledger.shadow_information_snapshot() is not None:
                self._wake("SHADOW_INFORMATION")
            else:
                await self.log("SHADOW_INFORMATION_ALREADY_EVALUATED", event_id=event.event_id)
        elif event.kind in {"input_required", "result", "failed"}:
            self._wake("SHADOW_EVENT_PRIORITY")

    @property
    def _secondary_pending(self) -> dict[str, int]:
        """待评估来源与 version（版本）的诊断视图；账本拥有唯一信箱状态。"""
        pending = {}
        for state in self._secondary_snapshot().values():
            pending[state["source"]] = max(pending.get(state["source"], 0), state["version"])
        return pending

    @property
    def perception(self):
        return getattr(self, "_perception", {})

    @perception.setter
    def perception(self, value):
        self._perception = value
        acoustic = value.get("acoustic")
        if acoustic is not None:
            acoustic.bind_mailbox(self.ledger.secondary_mailbox)

    def _secondary_snapshot(self) -> dict[str, dict]:
        return self.ledger.secondary_mailbox.snapshot()

    def _valid_secondary(self, captured):
        return self.ledger.secondary_mailbox.valid(captured)

    def _acoustic_context(self, captured):
        return [deepcopy(row["payload"]) for row in (captured or {}).values()
                if row["kind"] == "acoustic_observation"]  # 旧内部读取适配，不参与信箱拼装。

    def _consume_secondary(self, captured: dict[str, dict], *, prompt_kind: str) -> list[str]:
        consumed = self.ledger.secondary_mailbox.consume(captured)
        if consumed and prompt_kind != "final_silence":
            self.listening.refill()
        if prompt_kind == "final_silence":
            self._secondary_cleared_final += len(consumed)
        elif prompt_kind == "secondary_mailbox":
            self._secondary_consumed_check += len(consumed)
        else:
            self._secondary_consumed_normal += len(consumed)
        return [captured[key]["source"] for key in consumed]

    def _discard_secondary_retry(self) -> None:
        """丢弃已被新输入或生命周期边界替换的系统评估重试。"""
        context = self._retry_system_check
        self._retry_system_check = None
        if context is None:
            return
        self.pending.discard("LLM_RETRY")
        source = context.get("speech_turn_id") or ""
        self._retry_secondary_by_turn.pop(source, None)
        self._retry_listening_by_turn.pop(source, None)
        self._retry_shadow_information_by_turn.pop(source, None)
        self._transport_retry_attempts_by_turn.pop(source, None)
        self._system_check_turn_ids.discard(context.get("system_check_id"))

    async def accept_durable_voice_event(self, event: DurableVoiceEvent) -> None:
        """Commit a scheduled durable event independently of Shadow information."""

        await self.ensure_episode()
        self.ledger.commit_semantic_event("durable_voice_event", {
            "event_id": event.event_id,
            "text": event.text,
            "source_session_id": event.source_session_id,
            "payload": dict(event.payload),
        })
        await self.log("DURABLE_VOICE_EVENT", event_id=event.event_id)
        self._wake("DURABLE_VOICE_EVENT")

    async def _apply_decision_v06(self, identity, turn_id, envelope: DecisionEnvelope,
                                  *, dispatch_context=None):
        return await apply_decision_v06(
            self, identity, turn_id, envelope, dispatch_context=dispatch_context,
        )

    @staticmethod
    def _request_prompt_kind(dispatch_context, *, recovery=False):
        """_request_prompt_kind（请求场景）：恢复请求沿用原始评估场景。"""
        if not isinstance(dispatch_context, dict):
            return "normal"
        selected = (dispatch_context.get("origin_prompt_kind")
                    if recovery else dispatch_context.get("prompt_kind"))
        return str(selected or "normal")

    def _request_secondary_context(self, source_turn_id, kinds, *, recovery=False,
                                   recovery_signal=None):
        """_request_secondary_context（有效二等上下文）：重试保留原请求快照。"""
        retry_key = source_turn_id or ""
        if recovery and recovery_signal is not None and recovery_signal.secondary_context is not None:
            return self._valid_secondary(recovery_signal.secondary_context)
        if ("LLM_RETRY" in kinds and retry_key in self._retry_secondary_by_turn
                and not (set(kinds) - self.scheduler.NON_SEMANTIC_EVENTS - {"LLM_RETRY"})):
            return self._valid_secondary(self._retry_secondary_by_turn[retry_key])
        return self._secondary_snapshot()

    def _new_request_audit(self, identity, kinds, dispatch_context=None, *, recovery=False, recovery_signal=None):
        """只用于诊断归属；不参与调度、上下文构建或输出准入。"""
        prompt = self._request_prompt_kind(dispatch_context, recovery=recovery)
        origin = request_audit.response_scope(kinds, prompt)
        previous = self._request_audits.get(identity)
        source_request_id = recovery_signal.source_request_id if recovery_signal is not None else None
        if source_request_id:
            previous = self._request_audits.get((identity[0], source_request_id), previous)
        cached = self._retry_model_context
        if recovery_signal is not None and recovery_signal.response_scope is not None:
            origin = recovery_signal.response_scope
        elif recovery and previous is not None:
            origin = previous.response_scope
        elif (origin != "user" and "LLM_RETRY" in kinds and cached
                and cached.get("turn_id") == (self._identity_turns.get(identity, self.last_turn_id) or "")):
            origin = cached.get("response_scope", origin)
        audit = request_audit.RequestAudit(identity[0], identity[1],
            self._identity_turns.get(identity, self.last_turn_id), origin,
            events=tuple(sorted(kinds)), prompt_kind=prompt, source_request_id=source_request_id)
        if self.response_latency is not None and origin == "user":
            if recovery and previous is not None:
                audit.response_trigger = previous.response_trigger
            elif INPUT_EVENTS.intersection(kinds):
                audit.response_trigger = self.response_latency.trigger(audit.turn_id, kinds)
            elif "LLM_RETRY" in kinds and cached and cached.get("turn_id") == audit.turn_id:
                audit.response_trigger = cached.get("response_trigger")
        self._request_audits[identity] = audit
        self._request_audits.move_to_end(identity)
        while len(self._request_audits) > 256:
            self._request_audits.popitem(last=False)
        return audit

    def request_timing_snapshot(self, identity):
        """冻结给具体播报事务；后续请求不能改写其模型起点。"""
        active = request_audit.current()
        audit = active if active is not None and (active.conversation_id, active.request_id) == identity else self._request_audits.get(identity)
        return audit.timing_snapshot() if audit is not None else None

    async def _step(self, identity, kinds, *, recovery=False, recovery_signal=None,
                    reasoning_effort=None, dispatch_context=None):
        scope = getattr(self.provider, "credential_scope", nullcontext)
        audit = self._request_audits.get(identity)
        if audit is None or audit.finished:
            audit = self._new_request_audit(identity, kinds, dispatch_context, recovery=recovery, recovery_signal=recovery_signal)
        status, error = "completed", None
        try:
            with request_audit.bind(audit), scope():
                result = await self._step_scoped(identity, kinds, recovery=recovery, recovery_signal=recovery_signal,
                    reasoning_effort=reasoning_effort, dispatch_context=dispatch_context)
                status = result or "completed"
                return result
        except BaseException as exc:
            error = type(exc).__name__
            status = "cancelled" if error in {"CancelledError", "GeneratorExit"} else "failed"
            raise
        finally:
            audit.finish(status, error)

    async def _step_scoped(self, identity, kinds, *, recovery=False, recovery_signal=None,
                           reasoning_effort=None, dispatch_context=None):
        """有效请求才冻结语音提交；输出应用及所有退出路径均释放边界。"""
        if kinds != {"DEFERRED_OUTPUT"} and (self.closed or not self.episode_id):
            return
        source_turn_id = self._identity_turns.get(identity, self.last_turn_id)
        prompt_kind = self._request_prompt_kind(dispatch_context, recovery=recovery)
        if prompt_kind == "secondary_mailbox" and (
                self._system_check_is_stale(dispatch_context)
                or (not recovery and not self._request_secondary_context(
                    source_turn_id, kinds, recovery=recovery, recovery_signal=recovery_signal))):
            return "system_check_stale"
        boundary = getattr(self.output, "inference_boundary", None)
        if boundary is None or kinds == {"DEFERRED_OUTPUT"}:
            return await self._step_with_speech_boundary(
                identity, kinds, recovery=recovery, recovery_signal=recovery_signal,
                reasoning_effort=reasoning_effort, dispatch_context=dispatch_context,
            )
        async with boundary.request(identity):
            return await self._step_with_speech_boundary(
                identity, kinds, recovery=recovery, recovery_signal=recovery_signal,
                reasoning_effort=reasoning_effort, dispatch_context=dispatch_context,
            )

    def _request_instruction_candidates(self, turn_id, kinds, *, prompt_kind="normal", recovery=False):
        """冻结本次候选投影：重试复用，系统调度不重放历史触发。"""
        if prompt_kind != "normal":
            return ""
        key = turn_id or ""
        user_update = bool({
            "USER_SEGMENT_UPDATED", "USER_INPUT_FINALIZED", "USER_INPUT_REFINED", "USER_INPUT_RELEASED_BATCH",
        }.intersection(kinds))
        if recovery or ("LLM_RETRY" in kinds and not user_update):
            return self._instruction_candidates_by_turn.get(key, "")
        if self.instruction_matcher is None or not user_update:
            # 普通后台结果评估不是上次用户请求，后续重试也不沿用旧提醒。
            self._instruction_candidates_by_turn.pop(key, None)
            return ""
        from ..custom_instructions import voice_projection
        current = self.inputs.get(key, {})
        entries = deepcopy(self.custom_instructions)
        configured_for = getattr(self.instruction_matcher, "configured_for", None)
        if callable(configured_for) and not configured_for(entries):
            self._instruction_candidates_by_turn.pop(key, None)
            return ""
        texts = tuple(dict.fromkeys(
            str(text).strip() for text in (
                current.get("text"), current.get("refined_text"),
                *(item.get("text") for item in current.get("transcript_updates", []) if isinstance(item, dict)),
            ) if text and str(text).strip()
        ))
        identifiers = self.instruction_matcher.snapshot(key, texts)
        if (self.closed or self.inputs.get(key, {}) is not current
                or entries != self.custom_instructions):
            return ""
        selected = {identifier for identifier in identifiers}
        projection = voice_projection([item for item in entries if item["id"] in selected])
        self._instruction_candidates_by_turn[key] = projection
        self._instruction_candidates_by_turn.move_to_end(key)
        while len(self._instruction_candidates_by_turn) > 64:
            self._instruction_candidates_by_turn.popitem(last=False)
        return projection

    async def _step_with_speech_boundary(self, identity, kinds, *, recovery=False,
                                       recovery_signal=None, reasoning_effort=None,
                                       dispatch_context=None):
        """The V0.6 content-envelope request path (no native provider tools)."""
        if kinds == {"DEFERRED_OUTPUT"}:
            await self._normalize_deferred_outputs()
            return "deferred_output"
        # 协议恢复会复用 identity（请求标识）；本次流仍须重新通过完整决策校验。
        self._validated_envelope_identity = None
        source_turn_id = self._identity_turns.get(identity, self.last_turn_id)
        system_check = self._is_system_check_context(dispatch_context)
        system_check_id = (
            str(dispatch_context.get("system_check_id")) if system_check else None
        )
        prompt_kind = self._request_prompt_kind(dispatch_context, recovery=recovery)
        same_turn_transcript_reassessment = bool(
            {"USER_INPUT_FINALIZED", "USER_INPUT_REFINED"}.intersection(kinds)
        )
        if prompt_kind == "secondary_mailbox" and self._system_check_is_stale(dispatch_context):
            return "system_check_stale"
        retry_key = source_turn_id or ""
        secondary_context = self._request_secondary_context(
            source_turn_id, kinds, recovery=recovery, recovery_signal=recovery_signal,
        )
        if system_check and prompt_kind == "secondary_mailbox" and not recovery and "LLM_RETRY" not in kinds:
            # 上下文冻结时重新登记实际来源，覆盖派发日志期间新到条目的作用域。
            dispatch_context["secondary_scopes"] = sorted({row["scope"] for row in secondary_context.values()})
        listening_context = self._listening_by_identity.get(identity)
        if recovery and recovery_signal is not None and recovery_signal.listening_context is not None:
            listening_context = deepcopy(recovery_signal.listening_context)
        elif ("LLM_RETRY" in kinds and retry_key in self._retry_listening_by_turn
              and not (set(kinds) - self.scheduler.NON_SEMANTIC_EVENTS - {"LLM_RETRY"})):
            listening_context = deepcopy(self._retry_listening_by_turn[retry_key])
        if listening_context is None:
            listening_context = {"scope": self.listening.scope, "logical_id": identity[1],
                                 "state": self.listening.snapshot()}
        elif "state" not in listening_context:
            listening_context = {**listening_context, "state": self.listening.snapshot()}
        self._listening_by_identity[identity] = listening_context
        if prompt_kind == "secondary_mailbox" and not secondary_context and not recovery:
            return "system_check_stale"
        if recovery and recovery_signal is not None and recovery_signal.shadow_information:
            shadow_information = dict(recovery_signal.shadow_information)
        elif "LLM_RETRY" in kinds and retry_key in self._retry_shadow_information_by_turn:
            shadow_information = dict(self._retry_shadow_information_by_turn[retry_key])
        else:
            shadow_information = self.ledger.shadow_information_snapshot()
        if not recovery and "LLM_RETRY" not in kinds:
            self._freeze_device_read()
        self._prepare_screen_context(retry_key, kinds, recovery)
        self._claim_screen_context(retry_key)
        observation = getattr(self.ledger, "screen_observation", None)
        cached = self._retry_model_context
        reuse_context = "LLM_RETRY" in kinds and cached is not None and cached["turn_id"] == retry_key
        if recovery and recovery_signal is not None:
            shadow_observation = recovery_signal.shadow_observation
        elif reuse_context:
            shadow_observation = cached.get("shadow_observation")
        else:
            shadow_observation = self._shadow_observation_snapshot()
        observation_batches = []
        observation_view = None  # observation_view（本次关注发现所依据的冻结采集来源）。
        if reuse_context:
            # 重试只结算原请求实际携带的批次，后来画面继续等待下一次派发。
            observation_batches = list(cached.get("observation_batches", []))
            observation_view = deepcopy(cached.get("observation_view"))
        elif observation is not None and (getattr(observation, "cycle", None) is not None
                or getattr(observation, "has_materials", False)) and not self.input_scope_closed:
            with request_audit.phase("observation_freeze"):
                observation_batches = observation.freeze(identity[1], secondary_context)
            snapshot_observation = getattr(observation, "request_snapshot", None)
            if callable(snapshot_observation):
                observation_view = snapshot_observation()
        instruction_candidates = self._request_instruction_candidates(
            source_turn_id, kinds, prompt_kind=prompt_kind, recovery=recovery,
        )
        display = getattr(self, "floating_display", None)
        display_target = None
        display_context = {}
        if display is not None:
            if prompt_kind not in {"kws_wake", "final_silence"}:
                display_target = display.target()
            feedback = display.feedback if display_target is not None else ""
            display_prompt = DISPLAY_RULES if display_target is not None else DISPLAY_INACTIVE
            if feedback:
                display_prompt += " 上一条展示状态：" + feedback
            display_context["floating_display_prompt"] = display_prompt
        with request_audit.phase("context_build"):
            messages = self.messages(
                kinds,
                recovery_signal=recovery_signal,
                prompt_kind=prompt_kind,
                force_context=dispatch_context,
                current_turn_id=source_turn_id,
                shadow_information=shadow_information,
                shadow_observation=shadow_observation,
                secondary_context=secondary_context,
                listening_context=listening_context["state"],
                reasoning_effort=reasoning_effort,
                instruction_candidates=instruction_candidates,
                **display_context,
            )
        request_speak_snapshot = dict(self._last_model_speak_snapshot)
        request_speak_context = dict(self._last_model_speak_state)
        if reuse_context:
            messages = deepcopy(cached.get("prepared_messages") or cached["messages"])
            request_speak_snapshot = deepcopy(cached["speak_snapshot"])
            request_speak_context = deepcopy(cached["speak_context"])
            frozen_context_epoch = cached["epoch"]
        else:
            frozen_context_epoch = getattr(self, "_history_epoch", 1)
            self._retry_model_context = {"turn_id": retry_key, "messages": deepcopy(messages),
                "shadow_observation": deepcopy(shadow_observation),
                "speak_snapshot": deepcopy(request_speak_snapshot), "speak_context": deepcopy(request_speak_context),
                "observation_batches": list(observation_batches),
                "observation_view": deepcopy(observation_view),
                "epoch": frozen_context_epoch,
                "response_trigger": request_audit.current().response_trigger if request_audit.current() else None,
                "response_scope": request_audit.current().response_scope if request_audit.current() else "background"}
        if self.closed or not self.episode_id:
            return
        prepare_messages = getattr(self.provider, "prepare_messages", None)
        input_scope_was_closed = self.input_scope_closed
        if callable(prepare_messages) and (not reuse_context or not cached.get("prepared_messages")):
            with request_audit.phase("image_projection"):
                messages = prepare_messages(messages)
                self._retry_model_context["prepared_messages"] = deepcopy(messages)
        if self.closed or (self.input_scope_closed and not input_scope_was_closed):
            return "input_scope_closed"
        # 软预算只读取已经完成的用量；新代次等待自己的响应，不在派发前重新计数。
        if self._context_budget_epoch != frozen_context_epoch:
            self.context_token_estimate = 0
            self.context_usage_percent = 0.0
        audit = request_audit.current()
        if audit is not None:
            audit.context["epoch"] = frozen_context_epoch
        compacted = {}
        manager = getattr(self.ledger, "_model_generation", None)
        if manager is not None and audit is not None:
            audit.context.update(interaction_version=manager.interaction_version,
                                 observation_version=manager.observation_version,
                                 retained_image_version=manager.retained_version)
        if manager is not None and manager.through_seq:
            compacted.update(summary_epoch=frozen_context_epoch, summary_through_seq=manager.through_seq)
        # 同代次历史前缀固定，后台摘要只在新请求边界发布；软线超量不代表已完成压缩。
        self.context_compacted = bool(compacted)
        self.context_compaction = compacted if self.context_compacted else {}
        audit_schema = (
            self._decision_schema()
            if getattr(self.provider, "supports_decision_schema", False)
            else {}
        )
        # 字符数与图片数用于现有界面及请求计量，不构造线上正文或图片字符串表示。
        metrics = projection_metrics(messages)
        self.context_chars = sum(metrics["lane_text_chars"].values())
        if audit is not None:
            audit.context.update(metrics, context_token_estimate=self.context_token_estimate)
        if shadow_information and self.ledger.consume_shadow_information(int(shadow_information["version"])):
            await self.log(
                "SHADOW_INFORMATION_CONSUMED", identity=identity,
                turn_id=source_turn_id, prompt_kind=prompt_kind,
                source=shadow_information["source"],
                captured_version=shadow_information["version"],
            )
        # 本次请求已冻结后确认实际消费；审计只是留档，不决定资料消费或模型派发。
        self._retry_secondary_by_turn[retry_key] = secondary_context
        self._retry_listening_by_turn[retry_key] = deepcopy(listening_context)
        if shadow_information is not None:
            self._retry_shadow_information_by_turn[retry_key] = dict(shadow_information)
        consumed_secondary = self._consume_secondary(secondary_context, prompt_kind=prompt_kind)
        if observation is not None:
            observation.consume(observation_batches)
        if consumed_secondary:
            await self.log("SECONDARY_MAILBOX_CONSUMED", identity=identity,
                           turn_id=source_turn_id, prompt_kind=prompt_kind,
                           sources=consumed_secondary,
                           captured_version=max(state["version"] for state in secondary_context.values()),
                           pending_count=len(self._secondary_snapshot()))
        with request_audit.phase("context_audit_enqueue"):
            request_context_audit = queue_context_snapshot(
                self.provider, messages, audit_schema,
                conversation_id=identity[0], request_id=identity[1], turn_id=source_turn_id,
                events=sorted(kinds),
                mode=("system_check" if system_check else "exception_recovery" if recovery else "normal"),
                dispatch_kind=(dispatch_context.get("dispatch_kind") if isinstance(dispatch_context, dict)
                               else "exception_recovery" if recovery else "normal"),
                prompt_kind=prompt_kind,
                scheduler_generation=(dispatch_context.get("generation") if isinstance(dispatch_context, dict)
                                      else self.scheduler.generation),
                window_index=dispatch_context.get("window_index") if isinstance(dispatch_context, dict) else None,
                system_check_id=dispatch_context.get("system_check_id") if isinstance(dispatch_context, dict) else None,
                owner_scope="system_check" if system_check else None,
                reasoning_effort=reasoning_effort or "none", context_compaction=self.context_compaction,
                context_token_estimate=self.context_token_estimate,
            )
        request_context_digest = None  # 正文摘要只在后台留档；实时事件沿已有派发编号关联。
        self.request_count += 1
        self.request_started_at = time.monotonic()
        await self.log("AGENT_INVOKED", events=sorted(kinds),
                       mode=("system_check" if system_check
                             else "exception_recovery" if recovery else "normal"),
                       dispatch_kind=("normal" if recovery else prompt_kind),
                       prompt_kind=prompt_kind,
                       system_check_id=(dispatch_context.get("system_check_id")
                                        if isinstance(dispatch_context, dict) else None))
        speak_context = request_speak_context
        # One request-scoped view of the accepted transaction.  ``messages``
        # already projected it, so the streaming fallbacks must judge against
        # the same frontier the model was shown.
        snapshot = request_speak_snapshot
        speak_parts = speak_context.get("text_parts")
        if not isinstance(speak_parts, dict):
            speak_parts = {}
        committed_prefix = str(speak_parts.get("committed_prefix") or "")
        current_clause = str(speak_parts.get("current_clause") or "")
        prefetched_clause = str(speak_parts.get("prefetched_clause") or "")
        revisable_tail = str(speak_parts.get("revisable_tail") or "")
        context_locked_chars = len(committed_prefix) + len(current_clause) + len(prefetched_clause)
        delivery = speak_context.get("delivery")
        heard_text = str(delivery.get("heard_text") or "") if isinstance(delivery, dict) else ""

        await self.log(
            "LLM_SPEAK_CONTEXT", identity=identity, turn_id=source_turn_id,
            speech_id=snapshot.get("speech_id"),
            speak_state=speak_context.get("state"),
            owner_scope=speak_context.get("owner_scope"),
            continuation_mode=speak_context.get("continuation_mode"),
            committed_prefix_chars=len(committed_prefix),
            current_clause_chars=len(current_clause),
            prefetched_clause_chars=len(prefetched_clause),
            revisable_tail_chars=len(revisable_tail),
            planned_chars=(len(committed_prefix) + len(current_clause)
                           + len(prefetched_clause) + len(revisable_tail)),
            locked_chars=context_locked_chars,
            heard_chars=len(heard_text),
            active_same_turn=bool(speak_context.get("owner_scope") == "current_turn"),
        )
        from ..screen_capture import image_summary
        with request_audit.phase("context_publish"):
            await self.emit("llm.context", {"messages": image_summary(messages), "message_count": len(messages),
                                         "context_chars": self.context_chars,
                                         "context_limit_tokens": self.options.max_context_tokens,
                                         "context_token_estimate": self.context_token_estimate,
                                         "provider_input_tokens": self.provider_input_tokens,
                                         "provider_cached_tokens": self.provider_cached_tokens,
                                         "provider_cache_miss_tokens": self.provider_cache_miss_tokens,
                                         "provider_cache_hit_ratio": self.provider_cache_hit_ratio,
                                         "context_digest": request_context_digest,
                                          "request_attempt_id": audit.request_attempt_id if audit is not None else None,
                                          "audit_status": "queued" if request_context_audit.queued else "unavailable",
                                         "conversation_id": identity[0], "request_id": identity[1]})
        parser = SpeechDecisionEnvelopeStream(
            allow_empty_control_text=getattr(self.provider, "transport", "chat_completions") == "responses",
            require_controls=True,
        )
        reasoning: list[str] = []
        content_chars = 0
        finished = False
        provisional = ""
        admission = StreamedSpeechAdmissionState(
            identity, source_turn_id, snapshot, context_locked_chars,
            system_check_id, same_turn_transcript_reassessment, dispatch_context,
        )
        speech_handle_finished = False
        validation = "strict_valid"
        audit_outcome_recorded = False
        stale_reported = False
        early_stream_abort = False
        early_stream_abort_non_whitespace_chars: int | None = None

        async def report_stale() -> None:
            nonlocal stale_reported
            if stale_reported:
                return
            stale_reported = True
            reason = self._system_check_stale_reason(dispatch_context)
            restored = (self.ledger.secondary_mailbox.restore(secondary_context)
                        if reason == "secondary_scope_expired" else [])
            await self.log(
                "SYSTEM_CHECK_STALE",
                identity=identity,
                turn_id=source_turn_id,
                system_check_id=system_check_id,
                speech_turn_id=source_turn_id,
                scheduler_generation=(dispatch_context.get("generation")
                                      if isinstance(dispatch_context, dict) else None),
                current_scheduler_generation=self.scheduler.generation,
                stale_reason=reason,
                restored_secondary_count=len(restored),  # 归还仍有效的其他来源条目数。
                system_check_user_speech_epoch=(dispatch_context.get("user_speech_epoch")
                                                if isinstance(dispatch_context, dict) else None),
                current_user_speech_epoch=self._user_speech_epoch,
                user_speaking_at_dispatch=(dispatch_context.get("user_speaking_at_dispatch")
                                           if isinstance(dispatch_context, dict) else None),
                stale_system_check_output_discarded=True,
            )

        def record_audit_outcome(outcome: str, **details) -> None:
            nonlocal audit_outcome_recorded
            if audit_outcome_recorded:
                return
            audit_outcome_recorded = True
            full_details = {
                **details,
                "output_text": parser.raw,
                "reasoning_text": "".join(reasoning),
            }
            request_context_audit.record_outcome(outcome, full_details)

        async def finish_streamed_speech() -> None:
            nonlocal speech_handle_finished
            if admission.speech_handle is not None and not speech_handle_finished:
                try:
                    await admission.speech_handle.finish()
                except ValueError:
                    # A rewritten transaction is the already-running handle
                    # from the previous decision.  It may settle between the
                    # replacement and this close, and a closed producer is not
                    # a protocol error in the model's output.
                    pass
                speech_handle_finished = True


        audit = request_audit.current()
        if audit is not None:
            ready_at = time.monotonic()
            audit.milestones["context_ready"] = ready_at
            if audit.assembly_started_perf is not None:
                audit.counters["assembly_ms"] = round((time.perf_counter() - audit.assembly_started_perf) * 1000, 3)
        from ..agent_debug import point
        await point("llm.provider", "input", {"turn_id": source_turn_id, "message_count": len(messages),
                                              "reasoning_effort": reasoning_effort})
        budget_owner = (identity[0], object(), frozen_context_epoch)
        self._context_budget_owner = budget_owner
        budget_provider = self.provider
        official_budget_received = False
        try:
            audit = request_audit.current()
            if audit is not None:
                audit.milestones["model_started"] = time.monotonic()
            async with aclosing(self._provider_stream(messages, reasoning_effort=reasoning_effort)) as stream:
                async for item in stream:
                    if self.closed or not self.episode_id:
                        return
                    if item["type"] == "accepted":
                        self._screen_accepted()
                    if item["type"] == "finish":
                        await point("llm.provider", "result", {"turn_id": source_turn_id, "item": item})
                        finished = True
                        metrics = item.get("stream_metrics")
                        if isinstance(metrics, dict):
                            await self.log(
                                "SSE_STREAM_INTEGRITY", identity=identity,
                                turn_id=source_turn_id, **metrics,
                            )
                    elif item["type"] == "reasoning":
                        reasoning.append(item["text"])
                        self.last_reasoning = {"conversation_id": identity[0], "request_id": identity[1],
                                               "text": "".join(reasoning)}
                        await self.emit("agent.reasoning", dict(self.last_reasoning))
                    elif item["type"] == "usage":
                        usage = item.get("usage") or {}
                        if type(usage.get("prompt_tokens")) is int and usage["prompt_tokens"] > 0:
                            official_budget_received = True
                            self.provider_prompt_tokens = usage["prompt_tokens"]
                            self.provider_input_tokens = usage["prompt_tokens"]
                            self._record_context_budget(usage["prompt_tokens"], budget_owner, source_turn_id)
                        if isinstance(usage.get("cached_tokens"), int):
                            self.provider_cached_tokens = usage["cached_tokens"]
                        if isinstance(usage.get("cache_miss_tokens"), int):
                            self.provider_cache_miss_tokens = usage["cache_miss_tokens"]
                        elif isinstance(self.provider_input_tokens, int) and isinstance(self.provider_cached_tokens, int):
                            self.provider_cache_miss_tokens = max(0, self.provider_input_tokens - self.provider_cached_tokens)
                        if isinstance(self.provider_input_tokens, int) and self.provider_input_tokens > 0 and isinstance(self.provider_cached_tokens, int):
                            self.provider_cache_hit_ratio = self.provider_cached_tokens / self.provider_input_tokens
                        await self.log(
                            "LLM_USAGE", identity=identity, turn_id=source_turn_id,
                            provider_input_tokens=self.provider_input_tokens,
                            provider_cached_tokens=self.provider_cached_tokens,
                            provider_cache_miss_tokens=self.provider_cache_miss_tokens,
                            provider_cache_hit_ratio=self.provider_cache_hit_ratio,
                        )
                    elif item["type"] == "content":
                        if audit is not None:
                            audit.milestones.setdefault("first_token", time.monotonic())
                        content_chars += len(item["text"])
                        if content_chars > 32768:
                            raise EnvelopeError("decision content too large")
                        text_delta = parser.feed(item["text"])
                        if parser.definitive_non_json_prefix():
                            early_stream_abort = True
                            early_stream_abort_non_whitespace_chars = sum(
                                not char.isspace() for char in parser.raw
                            )
                            raise EnvelopeError(
                                "streamed decision is prose instead of JSON"
                            )
                        if text_delta:
                            provisional += text_delta
                            if system_check and self._system_check_is_stale(dispatch_context):
                                await report_stale()
                                continue
                            prefix = parser.speak_prefix()
                            if prefix is not None and prefix.state == "speak":
                                await queue_streamed_speech(self, admission, prefix, provisional)
                            # Keep this event as a model-stream diagnostic for
                            # existing clients.  The actual queue truth is
                            # speech.queued/speech.delta.
                            await self.emit("speak.preview", {
                                "conversation_id": identity[0],
                                "request_id": identity[1],
                                "turn_id": source_turn_id,
                                "state": "speak",
                                "text_delta": text_delta,
                                "text": provisional,
                                "committed": False,
                            })
            if not finished:
                raise EnvelopeError("model stream missing finish")
            responses_transport = getattr(self.provider, "transport", "chat_completions") == "responses"
            try:
                envelope = parser.finish()
            except (EnvelopeError, ValueError, json.JSONDecodeError) as strict_exc:
                if not responses_transport:
                    raise
                try:
                    compatible = parse_compatible_decision_envelope(
                        parser.raw, allow_empty_control_text=True,
                    )
                except (EnvelopeError, ValueError, json.JSONDecodeError):
                    # Keep the original contract failure actionable for the
                    # recovery prompt; compatibility rejection itself adds no
                    # useful model-facing information.
                    raise strict_exc
                envelope = compatible.envelope
                validation = "compat_recovered"
                await self.log(
                    "LLM_OUTPUT_COMPAT_RECOVERED",
                    identity=identity,
                    turn_id=source_turn_id,
                    repairs=list(compatible.repairs),
                    raw_chars=len(parser.raw),
                    classification="bounded_json_repair",
                    **json_structure_fingerprint(parser.raw),
                )
            if responses_transport:
                envelope = self._normalize_schema_envelope(envelope)
            schema_diagnostics = provider_schema_diagnostics(parser.raw, audit_schema)
            if system_check and self._system_check_is_stale(dispatch_context):
                await report_stale()
                if admission.speech_handle is not None:
                    await self._cancel_speech_output_confirmed(
                        getattr(admission.speech_handle, "speech_id", None), "superseded_system_check")
                record_audit_outcome(
                    "system_check_stale",
                    content_chars=content_chars,
                    system_check_id=system_check_id,
                    actions_executed=0,
                )
                return "system_check_stale"
            await self._record_emotion_normalizations(parser, identity=identity, turn_id=source_turn_id)
            self._validated_envelope_identity = identity
            if admission.speech_handle is not None:
                admission.speech_handle.envelope_validated = True
            if (admission.speech_handle is not None
                    and getattr(admission.speech_handle, "reason", None) == "passive_quiet"):
                handle = admission.speech_handle
                handle.text = envelope.speak.text[admission.prefix_chars_stripped:]
                handle.finished = True
                remainder, heard = self.output.deferred_remainder(handle, handle.text)
                self.defer_speech(admission.speech_handle.speech_id,
                                  remainder, heard_text=heard)
            if admission.speech_handle is not None:
                await finish_streamed_speech()
                await self.log("SPEAK_STATE_CHANGED", identity=identity, turn_id=source_turn_id,
                               state=envelope.speak.state,
                               queue_status=getattr(self.output, "speak_snapshot", {}).get("queue_status", "queued"),
                               action_count=len(envelope.actions))
            else:
                previous_reassessment = self._applying_transcript_reassessment
                previous_admission = getattr(self, "_applying_speech_admission", None)
                self._applying_speech_admission = admission
                self._applying_transcript_reassessment = same_turn_transcript_reassessment
                try:
                    if system_check:
                        await self._apply_decision_v06(
                            identity, source_turn_id, envelope, dispatch_context=dispatch_context,
                        )
                    else:
                        await self._apply_decision_v06(identity, source_turn_id, envelope)
                finally:
                    self._applying_transcript_reassessment = previous_reassessment
                    self._applying_speech_admission = previous_admission
            if system_check:
                await self._dispatch_actions_v06(
                    identity, source_turn_id, envelope,
                    system_check=True,
                    system_check_id=system_check_id,
                    system_check_prompt_kind=(
                        (dispatch_context.get("origin_prompt_kind")
                         or dispatch_context.get("prompt_kind"))
                        if isinstance(dispatch_context, dict) else None
                    ),
                )
            else:
                await self._dispatch_actions_v06(identity, source_turn_id, envelope)
            commit_note = getattr(observation, "commit_note", None)
            if callable(commit_note):
                commit_note(identity[1], observation_view, envelope.observation_note)
            if display_target is not None and envelope.display is not None and not self.closed:
                await display.submit(display_target, identity[0], source_turn_id, envelope.display)
            await self._normalize_deferred_outputs()
            record_audit_outcome(
                validation,
                state=envelope.speak.state,
                action_count=len(envelope.actions),
                content_chars=content_chars,
                reasoning_effort=reasoning_effort or "none",
                local_contract_valid=True,
                action_adapter_valid=True,
                **schema_diagnostics,
            )
            await self.log(
                "LLM_REQUEST_COMPLETED",
                identity=identity,
                turn_id=source_turn_id,
                context_digest=request_context_digest,
                validation=validation,
                state=envelope.speak.state,
                action_count=len(envelope.actions),
                content_chars=content_chars,
                local_contract_valid=True,
                action_adapter_valid=True,
                **schema_diagnostics,
            )
            await self.emit("speak.preview", {
                "conversation_id": identity[0], "request_id": identity[1],
                "turn_id": source_turn_id, "status": "committed",
            })
            return "completed"
        except asyncio.CancelledError as exc:
            record_audit_outcome(
                "cancelled",
                cancel_reason=str(exc) or "cancelled",
                content_chars=content_chars,
                finished=finished,
                reasoning_effort=reasoning_effort or "none",
            )
            raise
        except (EnvelopeError, ValueError, json.JSONDecodeError) as exc:
            error_text = str(exc)[:300]
            failure_diagnostics = {
                **json_structure_fingerprint(parser.raw),
                **envelope_error_diagnostics(parser.raw, exc, audit_schema),
                "early_stream_abort": early_stream_abort,
                "early_stream_abort_non_whitespace_chars": (
                    early_stream_abort_non_whitespace_chars
                ),
            }
            if system_check and self._system_check_is_stale(dispatch_context):
                await report_stale()
                if admission.speech_handle is not None:
                    await self._cancel_speech_output_confirmed(
                        getattr(admission.speech_handle, "speech_id", None), "superseded_system_check")
                record_audit_outcome(
                    "system_check_stale",
                    content_chars=content_chars,
                    system_check_id=system_check_id,
                    actions_executed=0,
                    **failure_diagnostics,
                )
                return "system_check_stale"
            recovery_code = (
                "LLM_EMPTY_OUTPUT" if not parser.raw.strip()
                else "TOOL_PROTOCOL_ERROR" if isinstance(exc, ActionContractError) or any(marker in error_text for marker in ("action", "tool"))
                else "SPEAK_ENVELOPE_INVALID"
            )
            # The streamed ``speak`` prefix is deliberately validated apart
            # from the complete decision envelope.  A later malformed tail or
            # invalid action must not cut off speech that is already safely in
            # the local text-only queue.  This is a one-way compatibility
            # downgrade: no unvalidated action or control state is applied,
            # and the next ordinary heartbeat receives a chance to make a
            # fresh complete decision.
            speak_prefix = None
            if admission.speech_handle is not None:
                try:
                    speak_prefix = parser.speak_prefix()
                except (EnvelopeError, ValueError, json.JSONDecodeError):
                    speak_prefix = None
            if not isinstance(exc, ActionContractError) and speak_prefix is not None and speak_prefix.state == "speak" and speak_prefix.text.strip():
                try:
                    await finish_streamed_speech()
                except Exception:
                    # The queue has already accepted text, but a failure to
                    # close its producer is not a reason to execute actions
                    # or start a protocol-recovery loop.
                    pass
                workspace = getattr(admission.speech_handle, "workspace", None)
                if workspace is not None and isinstance(getattr(workspace, "timings", None), dict):
                    workspace.timings["partial_speech_protocol_error"] = True
                    workspace.timings["speak_only_compat_accepted"] = True
                invalid_components = (
                    ["actions"] if recovery_code == "TOOL_PROTOCOL_ERROR"
                    else ["envelope_tail"]
                )
                await self.log(
                    "LLM_OUTPUT_COMPAT_SPEAK_ACCEPTED",
                    identity=identity,
                    turn_id=source_turn_id,
                    error=error_text,
                    recovery_code=recovery_code,
                    speak_chars=len(speak_prefix.text),
                    queued_speech_id=getattr(admission.speech_handle, "speech_id", None),
                    invalid_components=invalid_components,
                    actions_executed=0,
                    next_dispatch="next_triggered_request",
                    **failure_diagnostics,
                )
                await self.emit("speak.preview", {
                    "conversation_id": identity[0], "request_id": identity[1],
                    "turn_id": source_turn_id, "status": "committed_speak_only",
                    "invalid_components": invalid_components,
                    "actions_executed": 0,
                })
                record_audit_outcome(
                    "compat_speak_only",
                    recovery_code=recovery_code,
                    recovery_outcome="not_queued",
                    speak_chars=len(speak_prefix.text),
                    invalid_components=invalid_components,
                    actions_executed=0,
                    content_chars=content_chars,
                    **failure_diagnostics,
                )
                return "compat_speak_only"
            if admission.speech_handle is not None:
                try:
                    await finish_streamed_speech()
                except Exception:
                    pass
            if recovery_code == "LLM_EMPTY_OUTPUT":
                # Preserve the frozen V0.6 aggregate while exposing the new,
                # actionable empty-output classification.
                await self.log("SPEAK_ENVELOPE_INVALID", identity=identity,
                               turn_id=source_turn_id, error=error_text,
                               classification="LLM_EMPTY_OUTPUT", legacy_alias=True)
            await self.log(recovery_code, identity=identity, turn_id=source_turn_id,
                           error=error_text,
                           classification=("empty_output" if recovery_code == "LLM_EMPTY_OUTPUT"
                                           else "envelope_validation"),
                           raw_chars=len(parser.raw),
                            non_whitespace_chars=len(parser.raw.strip()),
                            provisional_chars=len(provisional),
                            partial_speech=admission.speech_handle is not None,
                            **failure_diagnostics)
            if admission.speech_handle is not None:
                workspace = getattr(admission.speech_handle, "workspace", None)
                if workspace is not None and isinstance(getattr(workspace, "timings", None), dict):
                    workspace.timings["partial_speech_protocol_error"] = True
            if admission.speech_handle is not None and not isinstance(exc, ActionContractError):
                # A legal prefix can start speaking before a later JSON error.
                # Stop that provisional generation; the superseded output is
                # intentionally never resumed.
                await self._cancel_speech_output_confirmed(
                    getattr(admission.speech_handle, "speech_id", None), "cancelled")
            queued = await self._queue_recovery(recovery_code, error_text,
                                                identity=identity, turn_id=source_turn_id,
                                                contract_feedback=({"type": "action_contract", "code": exc.code, "path": exc.path}
                                                    if isinstance(exc, ActionContractError) else None))
            outcome = "recovery_queued" if queued is not None else "recovery_exhausted"
            record_audit_outcome(
                "invalid_envelope",
                recovery_code=recovery_code,
                recovery_outcome=outcome,
                content_chars=content_chars,
                **failure_diagnostics,
            )
            return outcome
        except Exception as exc:
            terminal_kind = getattr(exc, "terminal_kind", None)
            if terminal_kind is None:
                error_layer = getattr(exc, "error_layer", "runtime")
                error_code = getattr(exc, "error_code", type(exc).__name__)
                record_audit_outcome(
                    "transport_error" if error_layer == "transport" else "runtime_error",
                    error_type=type(exc).__name__,
                    error_layer=error_layer,
                    error_code=error_code,
                    retryable=bool(getattr(exc, "retryable", False)),
                    status_code=getattr(exc, "status_code", None),
                    received_content=getattr(exc, "received_content", None),
                    content_chars=content_chars,
                )
                raise
            reason = getattr(exc, "reason", None)
            stream_metrics = getattr(exc, "stream_metrics", None)
            if isinstance(stream_metrics, dict):
                await self.log(
                    "SSE_STREAM_INTEGRITY", identity=identity,
                    turn_id=source_turn_id, **stream_metrics,
                )
            if admission.speech_handle is not None:
                try:
                    await finish_streamed_speech()
                except Exception:
                    pass
                await self._cancel_speech_output_confirmed(
                    getattr(admission.speech_handle, "speech_id", None), "cancelled")
            if terminal_kind == "response.incomplete" and reason == "max_output_tokens":
                await self.log("RESPONSES_INCOMPLETE", identity=identity,
                               turn_id=source_turn_id, reason=reason,
                               partial_speech=admission.speech_handle is not None)
                queued = await self._queue_recovery(
                    "RESPONSES_INCOMPLETE", "max_output_tokens",
                    identity=identity, turn_id=source_turn_id,
                )
                outcome = "recovery_queued" if queued is not None else "recovery_exhausted"
                record_audit_outcome(
                    "provider_incomplete",
                    terminal_kind=terminal_kind,
                    reason=reason,
                    recovery_outcome=outcome,
                    content_chars=content_chars,
                )
                return outcome
            if terminal_kind == "response.completed" and reason == "stream_final_mismatch":
                await self.log("SPEAK_ENVELOPE_INVALID", identity=identity,
                               turn_id=source_turn_id,
                               classification="stream_final_mismatch",
                               partial_speech=admission.speech_handle is not None)
                queued = await self._queue_recovery(
                    "SPEAK_ENVELOPE_INVALID", "stream_final_mismatch",
                    identity=identity, turn_id=source_turn_id,
                )
                outcome = "recovery_queued" if queued is not None else "recovery_exhausted"
                record_audit_outcome(
                    "stream_final_mismatch",
                    terminal_kind=terminal_kind,
                    reason=reason,
                    recovery_outcome=outcome,
                    content_chars=content_chars,
                )
                return outcome

            filtered = terminal_kind == "response.incomplete" and reason == "content_filter"
            code = "LLM_OUTPUT_FILTERED" if filtered else "LLM_PROVIDER_UNAVAILABLE"
            message = (
                "本轮内容无法生成；请换一种说法。" if filtered else
                "模型服务暂时不可用，本轮未完成；请稍后继续。"
            )
            await self.log(code, identity=identity, turn_id=source_turn_id,
                           terminal_kind=terminal_kind, reason=reason)
            await self.emit("error", {
                "conversation_id": identity[0], "request_id": identity[1],
                "turn_id": source_turn_id, "input_id": source_turn_id,
                "code": code, "message": message, "recoverable": True,
                "retry_after_event": True,
            })
            latest = self.inputs.get(source_turn_id or "", {})
            if latest.get("final") and not self.output.active:
                await self._emit_turn_settled(identity, source_turn_id,
                                              "output_filtered" if filtered else "provider_unavailable")
            record_audit_outcome(
                "output_filtered" if filtered else "provider_unavailable",
                terminal_kind=terminal_kind,
                reason=reason,
                content_chars=content_chars,
            )
            return "terminal_failure"
        finally:
            if not official_budget_received:
                self._start_context_budget_fallback(budget_provider, messages, audit_schema,
                                                    budget_owner, source_turn_id)
            if not audit_outcome_recorded:
                record_audit_outcome(
                    "abandoned",
                    content_chars=content_chars,
                    finished=finished,
                )
            if admission.speech_handle is not None and not speech_handle_finished:
                try:
                    await finish_streamed_speech()
                except Exception:
                    pass
            if admission.first_speech_text_at is not None:
                workspace = getattr(admission.speech_handle, "workspace", None)
                if (workspace is not None and isinstance(getattr(workspace, "timings", None), dict)
                        and getattr(admission.speech_handle, "identity", identity) == identity):
                    finish_at = time.monotonic()
                    workspace.timings["first_speech_text_to_json_finish_ms"] = round(
                        (finish_at - admission.first_speech_text_at) * 1000
                    )
                    request_at = workspace.timings.get("llm_request")
                    if request_at is not None:
                        workspace.timings["llm_request_to_first_speech_text_ms"] = round(
                            (admission.first_speech_text_at - request_at) * 1000
                        )
            self.last_llm_completed_at = time.monotonic()

    async def output_completed(self, record):
        speech_id = record.get("speech_id")
        if not isinstance(speech_id, str) or not speech_id:
            return
        if speech_id in self._completed_speech_ids:
            return
        self._completed_speech_ids.add(speech_id)
        self._forget_speech_transaction(record)
        if len(self._completed_speech_ids) > self.options.output_limit * 4:
            self._completed_speech_ids = set(list(self._completed_speech_ids)[-self.options.output_limit * 2:])
        system_context = self._system_check_speeches.pop(speech_id, None)
        system_check_id = (
            system_context.get("system_check_id")
            if isinstance(system_context, dict) else None
        )
        if not system_check_id and record.get("turn_id") in self._system_check_turn_ids:
            # Backward-compatible completion for transactions created before
            # speech/system ownership was split.
            system_check_id = record.get("turn_id")
            system_context = {}
        if system_check_id:
            # This additive marker lets the controller keep delivery in the
            # assistant ledger without treating a system check as a user turn.
            record["owner_scope"] = "system_check"
            record["system_check_id"] = system_check_id
            record["speech_turn_id"] = record.get("turn_id")
            record["scheduler_generation"] = system_context.get("scheduler_generation")
        self.outputs.append(record)
        record_identity = (record.get("conversation_id") or record.get("episode_id"),
                           record.get("request_id") or record.get("trace_id") or record.get("agent_step_id"))
        current_output = record_identity == (self.episode_id, self.agent_step_id)
        if current_output:
            self.current_action = None
        await self.emit("speech.completed", record)
        turn_latency = record.get("turn_latency")
        if isinstance(turn_latency, dict):
            latency_payload = {
                **{key: record[key] for key in ("request_id", "request_attempt_id", "provider_attempt_id",
                    "response_scope", "user_response") if key in record},
                "turn_id": record.get("turn_id"),
                "input_id": record.get("input_id") or record.get("turn_id"),
                "speech_id": speech_id,
                "turn": dict(turn_latency),
                "latency": dict(record.get("latency") or {}),
            }
            if record.get("owner_scope") == "system_check":
                latency_payload.update({
                    "owner_scope": "system_check",
                    "system_check_id": record.get("system_check_id"),
                })
            await self.emit("turn.latency", latency_payload)
        status = record.get("status")
        trace_kind = ("TTS_COMPLETED" if status == "completed" else
                      "TTS_REPLACED" if status == "replaced" else
                      "TTS_INTERRUPTED" if status in {"interrupted", "scope_closed", "stopped", "reset", "cancelled"} else
                      "TTS_FAILED")
        await self.log(trace_kind,
                       identity=record_identity, turn_id=record.get("turn_id"),
                       speech_id=speech_id, status=status)
        if record.get("owner_scope") == "system_check":
            system_check_id = str(record.get("system_check_id") or "")
            self._system_check_turn_ids.discard(system_check_id)
            self._system_check_output_turn_ids.discard(system_check_id)
            await self._settle_final_system_check(system_check_id)

    async def end(self, reason):
        observation = getattr(self.ledger, "screen_observation", None)
        if observation is not None:
            observation.invalidate()
        self._instruction_candidates_by_turn.clear()
        self.listening.close()
        refresh_controls = getattr(self.output, "refresh_speech_controls", None)
        if callable(refresh_controls):
            refresh_controls("session_ended")
        perception = getattr(self, "perception", {})
        if perception:
            perception["scope"] += 1
            perception["voice_emotion"] = None
            perception["acoustic"].clear()
        self.invalidate_screen_capture()
        self._screen_requests.clear()
        self._screen_context_packet = None
        old = self.episode_id
        self.scheduler.disarm()
        self.ledger.clear_shadow_progress(reset_seen=True)
        self.ledger.secondary_mailbox.clear()
        await self._stop_heartbeat_clock()
        self.recovery_queue.clear()
        self.active_dispatch_context = None
        await self._await_pending_output_cancellations()
        await self._cancel_output_confirmed(reason)
        current_task = asyncio.current_task()
        active_request = self.active_request or self._dispatch_task
        if active_request and active_request is not current_task and not active_request.done():
            active_request.cancel(str(reason) or "episode_ended")
        if self.delay_task is not None and not self.delay_task.done():
            self.delay_task.cancel()

        # ``end`` is also used by reset/fatal-error paths while the single
        # scheduler loop is waiting on its queue or on an active provider
        # task.  Reap both tasks here so a new Episode cannot inherit a stale
        # completed request or a runner whose heartbeat axis belongs to the
        # previous Episode.
        runner = self.runner
        if runner is not None and runner is not current_task and not runner.done():
            runner.cancel()
        if runner is not None and runner is not current_task:
            await asyncio.gather(runner, return_exceptions=True)
            if self.runner is runner:
                self.runner = None
        if active_request is not None and active_request is not current_task:
            await asyncio.gather(active_request, return_exceptions=True)
            if self.active_request is active_request:
                self.active_request = None
            if self._dispatch_task is active_request:
                self._dispatch_task = None
        if active_request is not current_task:
            self.active_request_identity = None
            self.active_request_source_turn_id = None
            self.active_request_kinds = set()
            self.active_recovery = None
            self.active_request_count = 0
        self.delay_task = None
        background = list(self._background_tools)
        for task in background:
            if not task.done():
                task.cancel()
        if background:
            await asyncio.gather(*background, return_exceptions=True)
        self._background_tools.clear()
        self._research_read_pages.clear()
        self._listening_by_identity.clear()
        self._retry_listening_by_turn.clear()
        if old:
            self.registry.cancel_turn(old)
        self.pending.clear()
        self._pending_silence_anchor = None
        self._speech_transactions_by_request.clear()
        self._identity_turns.clear()
        self._immediate_system_check = None
        self._system_check_speeches.clear()
        self._system_check_turn_ids.clear()
        self._system_check_output_turn_ids.clear()
        self._final_system_checks.clear()
        self._settled_final_system_checks.clear()
        await self.log("EPISODE_ENDED", reason=reason)
        self.episode_id = None
        self.persona_documents = PersonaDocuments()
        self.agent_step_id = None
        self.current_action = None
        self.inputs.clear()
        self.context_limited = False
        self.context_limit_reason = None
        self.context_chars = 0
        self.context_token_estimate = 0
        self.context_usage_percent = 0.0
        self.context_compacted = False
        self.context_compaction = {}
        self.provider_prompt_tokens = None
        self.provider_input_tokens = None
        self.provider_cached_tokens = None
        self.provider_cache_miss_tokens = None
        self.provider_cache_hit_ratio = None
        self.static_context_digest = None
        self.history_context_digest = None
        self.observation_context_digest = None
        self.schema_digest = None
        self._history_prefix = []
        self._recovery_attempts_by_turn.clear()
        clear_encoding = getattr(self.provider, "clear_request_encoding", None)
        if callable(clear_encoding):
            clear_encoding()
        self._history_epoch = None
        self._summary_digest = None
        self._static_frame_cache = None
        self._stable_digest_cache = {}
        self._history_digest_state = None
        self._closed_model_turns.clear()
        self._retry_model_context = None
        self._transport_retry_attempts_by_turn.clear()
        self._retry_shadow_information_by_turn.clear()
        self._retry_secondary_by_turn.clear()
        self._retry_listening_by_turn.clear()
        self._retry_system_check = None
        self.deferred_recovery_feedback.clear()
        self.state = "IDLE"
        await self.emit("agent.episode", self.snapshot(include_history=False))

    async def stop(self):
        self.closed = True
        await self.end("stopped")
        await self.output.close()
        self._system_check_turn_ids.clear()
        self._system_check_output_turn_ids.clear()
        self._identity_turns.clear()
        self._listening_by_identity.clear()
        self.input_finished_at.clear()
