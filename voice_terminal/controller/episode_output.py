from __future__ import annotations

import asyncio
import logging
import time
import weakref
from collections import OrderedDict, deque
from uuid import uuid4

from .speech_pipeline import SpeechPipeline
from .speech_frontier import SpeechFrontierMixin
from .speech_inference import SpeechInferenceBoundary
from .speech_continuation import SpeechContinuationMixin
from .speech_controls import SpeechControlMixin
from ..tts.controls import DEFAULT_CONTROLS
from .turn_workspace import TurnWorkspace
from ..core.state import RuntimeState
from ..core.events import utc_now_iso
from ..tts.alignment import DeliveryResolver
from ..tts.call_options import call_tts_hook
from ..quiet_hours import PassiveQuietSuppressed
from ..devices.contracts import PlaybackOutcomeUnknown, PlaybackReplacementTicket, PlaybackReplacementResult
from .. import request_audit


logger = logging.getLogger(__name__)
_INTERRUPTION_FADE_MS = 120  # Software tail budget; the device settles its physical output separately.
_SHORT_REPLY_WINDOW_SECONDS = 2.0

# 输入时钟可在识别定稿时补齐；模型、合成、播放时钟必须由各自请求和播报持有。
_INPUT_TIMING_KEYS = frozenset({
    "turn_started", "last_speech", "endpoint_accepted", "asr_first_text", "asr_final", "commit",
    "first_segment", "smart_turn_ms", "speaker_admitted", "speaker_wait_finished",
    "speaker_inference_started", "speaker_inference_completed", "paraformer_refine_ms",
    "sensevoice_refine_ms", "refinement_completed", "refinement_redecision_started",
    "tts_prewarm_requested", "tts_prewarm_ready", "tts_prewarm_status",
    "wake_detected", "wake_cue_first_pcm", "wake_asr_ready", "wake_buffer_drained",
})


def _refresh_input_timings(handle, source):
    if getattr(handle, "request_metadata", {}).get("user_response", True) and isinstance(source, dict):
        handle.workspace.timings.update({key: value for key, value in source.items() if key in _INPUT_TIMING_KEYS})


def _identity_pair(identity):
    """Return stable correlation fields without trusting diagnostic input.

    Older live runtimes occasionally supplied ``(conversation_id,)`` while
    winding down a request.  Correlation must be best-effort: a missing trace
    ID may reduce diagnostics, but must never make barge-in fail inside the
    audio-frame loop.
    """
    if isinstance(identity, (tuple, list)):
        return (
            identity[0] if len(identity) > 0 else None,
            identity[1] if len(identity) > 1 else None,
        )
    return identity, None


class SpeechHandle:
    def __init__(self, owner, identity, turn_id, _queue_order, emotion, *, kind="formal"):
        self.owner, self.identity, self.turn_id = owner, _identity_pair(identity), turn_id
        self.speech_id = uuid4().hex
        self.emotion_requested = emotion
        self.emotion_applied = emotion
        self.speech_controls = DEFAULT_CONTROLS
        self.speech_control_epoch = getattr(owner, "speech_control_epoch", 0)
        self.kind = kind
        snapshot = getattr(owner.runtime, "request_timing_snapshot", None)
        measured = snapshot(self.identity) if callable(snapshot) else None
        # 旧输出适配器没有请求计量接口时保持兼容；正式运行缺少关联时归为未知后台。
        self.request_metadata = ({key: measured[key] for key in (
            "request_attempt_id", "provider_attempt_id", "response_scope", "user_response", "events")
            if key in measured} if isinstance(measured, dict) else
            {"response_scope": "background" if callable(snapshot) else "user", "user_response": not callable(snapshot)})
        self.request_timings = dict(measured.get("timings", {})) if isinstance(measured, dict) else {}
        self.response_trigger = measured.get("response_trigger") if isinstance(measured, dict) else None
        self.response_text_at: float | None = None
        self.queue = asyncio.Queue(maxsize=32)
        self.output_generation = owner.generation
        self.input_activation = getattr(owner.controller, "_activation_generation", None)
        self.confirmed_playback_end: float | None = None
        self.workspace = TurnWorkspace(turn_id, generation=self.output_generation,
                                       phase="FINALIZING", committed=True,
                                       playback_id=self.speech_id)
        self.reason = None
        self.snapshot = None
        self.playback_ticket: PlaybackReplacementTicket | None = None  # playback_ticket（只含纯数据的替换事务票据）。
        self.playback_result: PlaybackReplacementResult | None = None  # playback_result（原设备的最终替换回执）。
        self.playback_settlement_task: asyncio.Task | None = None  # playback_settlement_task（去重后的停止确认任务）。
        self.playback_terminal_future = None  # Original media receipt, independent of its bounded observer.
        self.playback_ticket_settlement_task: asyncio.Task | None = None  # playback_ticket_settlement_task（去重后的替换回执任务）。
        self.interruption_fade = False
        self.playback_hard_stop_reason = None
        self.playback_hard_stop_requested = asyncio.Event()
        self.playback_hard_stop_task: asyncio.Task | None = None
        self.playback_outcome_unknown = False  # playback_outcome_unknown（设备未确认结束，不能推断静音）。
        self.playback_error = None  # playback_error（设备回执失败诊断）。
        self.revoked_delivery = None  # Frozen business fact at source revocation; fades cannot change it.
        self.revoked_snapshot = None
        self.delivery_settlement_task = None
        self.delivery_committed = False
        self.interruption_fade_start_ms = None
        self.playback_occurred_at = None
        self.replacement_predecessor: PlaybackReplacementTicket | None = None  # replacement_predecessor（后继关联的纯数据票据）。
        self.text = ""
        self.delivered_prefix = None  # Admission fixes the prefix; late receipts never rewrite a successor.
        self.task = None
        self.finished = False
        self.envelope_validated = False  # envelope_validated（完整决策已通过协议校验）。
        self.run_started = False  # run_started（是否进入播放及结算路径）。
        # A replacement must never borrow the socket that is still flushing
        # the superseded transaction.  The pipeline binds the concrete
        # session to this handle, not to the output singleton.
        self.tts_session = None
        self.tts_session_prepared = False  # 会话是否在回答受理时预建，仅领取一次。
        self.tts_voice_snapshot = None  # 回答固定的音色快照。
        self.tts_inference_steps = None  # 回答固定的推理步数。
        self.tts_voice_release = None  # 整个回答持有的素材租约释放函数。
        self.tts_backend = "minimax"
        self.tts_client = None
        self.force_fresh_tts_session = False
        self.overlap_start_ms = None
        self.queued_at = time.monotonic()
        self.started = asyncio.Event()
        self.production_ready = asyncio.Event()  # production_ready（生产许可）：显式暂停关闭。
        self.production_ready.set()
        self.playback_ready = asyncio.Event()
        self.player_held = False  # player_held（该事务是否实际暂停了播放器）。
        self.state = "CREATING"
        # Bound by ``_play_stream`` for the duration of this transaction.  It
        # owns the boundary between text the provider already received and
        # text this transaction can still replace.
        self.admission = None
        self.continuation_tail = ""  # continuation_tail（发送结束后等待接播的新尾巴）。
        self.continuation_identity = None  # continuation_identity（最近一次有效修订请求）。
        self.revision_source_turn_id = None  # revision_source_turn_id（最近修订来源轮次）。
        self.revision_request_id = None  # revision_request_id（最近修订来源请求）。
        self.continuation_base = ""  # continuation_base（本次窗口已实际播放的完整前缀）。
        self.continuation_deadline = None  # continuation_deadline（实际播放完成后的窗口截止时间）。
        self.continuation_tickets = set()  # continuation_tickets（已获得续写权限的推理票据）。
        self.continuation_signal = asyncio.Event()  # continuation_signal（尾巴或推理状态变化通知）。
        self.resources_released = False  # resources_released（音色与模型租约已释放）。

    @property
    def sent_chars(self):
        """Length of the irreversible prefix already handed to the provider.

        尚未进入管线的文字没有提交，不得成为锁定正文。
        """

        state = self.admission
        return state.sent_chars if state is not None else 0

    @property
    def rewritable(self):
        """Whether a later decision may still replace this tail in place."""

        state = self.admission
        return bool(state is not None and getattr(state, "producer_done", False) and self.finished
                    and (state.rewritable or self.owner._can_continue(self)))

    async def _put(self, value):
        if self.reason or self.task.done():
            raise ValueError("speech output closed")
        put = asyncio.create_task(self.queue.put(value))
        try:
            await asyncio.wait({put, self.task}, return_when=asyncio.FIRST_COMPLETED)
            if not put.done() or self.reason:
                raise ValueError("speech output closed")
            await put
        finally:
            if not put.done():
                put.cancel()
            await asyncio.gather(put, return_exceptions=True)

    async def feed(self, text):
        if self.reason == "passive_quiet":
            self.text += text
            return
        if self.reason or self.task.done():
            raise ValueError("speech output closed")
        self.text += text
        if self.response_trigger is not None and self.response_text_at is None and text.strip():
            self.response_text_at = self.workspace.timings.get("first_speech_text") or time.monotonic()
        await self.owner._text_delta(self, text)
        await self._put(text)

    async def finish(self):
        if self.reason == "passive_quiet":
            self.finished = True
            return
        await self._put(None)
        self.finished = True

    async def stream(self):
        while True:
            value = await self.queue.get()
            if value is None:
                return
            yield value


class EpisodeSpeechOutput(SpeechControlMixin, SpeechContinuationMixin, SpeechFrontierMixin, SpeechPipeline):
    """Generation-owned output transactions sharing the audio pipeline.

    A superseded transaction is revoked synchronously. Its bounded device
    tail and provider cleanup settle off the input path, so a new LLM decision
    can enter TTS without waiting for the previous cancel/close barrier.
    """
    def __init__(self, controller):
        self.controller = controller
        self.tts, self.player = controller.tts, controller.player
        self.options, self.bridge_options = controller.options, controller.bridge_options
        self.state = RuntimeState()
        self._delivery_resolvers = {}
        self._unresolved_stops = OrderedDict()  # Original device receipts only; never model context.
        self._tts_session = None
        self.handle = None
        self._pending = deque()
        self._settling_speech_ids: set[str] = set()
        self._handles_by_token = {}
        self.generation = 0
        self.tasks = set()
        self._cancel_receipts: set[asyncio.Task] = set()
        self.runtime = None
        self.loop = None
        self._playback_hold = False
        self._playback_release = asyncio.Event()
        self._playback_release.set()
        self.last_replacement = {}
        self.last_delivery = None
        # The most recently settled output is diagnostic/reconciliation state,
        # never an active continuation target.  Agent requests may use a full
        # delivery from the preceding turn as a last-resort duplicate guard,
        # but it must not leak back into ``speak_snapshot`` as current speech.
        self.last_completed_speech = None
        self.short_reply_anchor: tuple[int, float] | None = None
        self._next_playback_start: float | None = None
        # Root cause of the duplicate-playback defect: ``speak_snapshot`` used
        # to expose only the queue head, so once an appended successor became
        # active the text already delivered by its predecessor vanished from
        # the model-visible state (a 71-char frontier collapsed to 13).  Keep
        # one running "already delivered in this turn" frontier and expose it
        # as the snapshot's accepted text, so a continuation baseline can never
        # shrink behind what the listener already has.
        self.delivered = {"turn_id": None, "text": ""}
        self._delivery_segments = {}  # 同轮实际传达按输出代次排序，防止旧清理迟到造成倒退。
        self._delivery_frontier_generation = -1
        self.inference_boundary = SpeechInferenceBoundary(self)  # inference_boundary（模型推理提交边界）。
        self._init_continuation()
        self._init_speech_controls()

    @property
    def active(self):
        return self.handle is not None and not self.handle.task.done() and self.handle.reason is None

    def retains_request(self, identity):
        """retains_request（仍持有请求）：播放结算及续写窗口结束前保留来源关联。"""
        handles = list(self._handles_by_token.values())
        if self._continuation_handle is not None:
            handles.append(self._continuation_handle)
        return any(h.identity == identity and not h.resources_released for h in handles)

    @property
    def busy(self):
        return bool(
            self.active
            or bool(getattr(self.player, "replacement_active", False))
            or self._settling_speech_ids
            or any(not item.reason and not item.task.done() for item in self._pending)
            or any(self._has_pending_device_tail(h) for h in self._handles_by_token.values())
        )

    @property
    def speech_busy(self):
        """Semantic speech ownership; retired device tails keep only resource ownership."""
        return bool(self.active or any(
            not h.reason and not h.task.done() for h in self._handles_by_token.values()
        ))

    def _capture_revoked_delivery(self, h, reason):
        if h.revoked_delivery is not None:
            return
        read_progress = getattr(self.player, "progress", None)
        progress = read_progress(h.workspace.playback_key) if callable(read_progress) else {"started": False}
        resolver = self._delivery_resolvers.get(h.speech_id)
        delivery = resolver.resolve(progress, h.text, submitted_chars=h.sent_chars,
                                    overlap_start_ms=h.overlap_start_ms) if resolver is not None else {}
        h.revoked_snapshot = dict(progress)
        h.revoked_delivery = {**delivery, "termination": reason}
        h.interruption_fade_start_ms = int(progress.get("output_estimated_ms", 0) or 0)

    def _settle_interruption(self, h):
        """Reuse the output owner's one completion path, before any external cleanup."""
        if not h.run_started or h.delivery_settlement_task is not None:
            return
        self._capture_revoked_delivery(h, "interrupted")
        detach = getattr(h.tts_client, "detach_session", None)
        if callable(detach):
            detach(h.tts_session)
        if self._tts_session is h.tts_session:
            self._tts_session = None
        h.delivery_settlement_task = asyncio.create_task(
            self._settle_output(h, dict(h.revoked_delivery)), name=f"speech-interrupted-{h.speech_id}")
        self.controller._track(h.delivery_settlement_task)

    @property
    def status(self):
        if not self.active:
            return "IDLE"
        if self.handle and self.handle.state == "SUSPENDED":
            return "SUSPENDED"
        if self.handle and self.handle.state == "HELD":
            return "HELD"
        return "SPEAKING" if self.handle.workspace.playback_started else "SPEAK_REQUESTED"

    @property
    def playback_hold_active(self) -> bool:
        """Whether pre-playback output is currently held by user speech."""

        return self._playback_hold

    @property
    def active_snapshot(self):
        h = self.handle
        if not h or h.task.done():
            return None
        return {"speech_id": h.speech_id, "conversation_id": h.identity[0], "trace_id": h.identity[1],
                "turn_id": h.turn_id, "output_generation": h.workspace.generation, "text": h.text,
                "text_revision": getattr(h, "text_revision", 0),
                "status": self.status, "kind": h.kind, "speech_state": h.state, "emotion_requested": h.emotion_requested,
                "emotion_applied": h.emotion_applied}

    @property
    def queue_snapshot(self):
        return [{"speech_id": item.speech_id, "kind": item.kind, "text": item.text,
                 "conversation_id": item.identity[0], "trace_id": item.identity[1],
                 "turn_id": item.turn_id, "output_generation": item.workspace.generation,
                 "text_revision": getattr(item, "text_revision", 0), "status": "QUEUED"}
                for item in self._pending if not item.reason and not item.task.done()]

    def record_delivery(self, record):
        """Advance the cross-transaction delivery frontier for one settlement.

        The frontier is the authoritative answer to "what has this turn
        already delivered", accumulated over every transaction of the turn
        rather than recomputed from whichever handle happens to be the queue
        head.  It is what keeps a continuation baseline monotonic.
        """

        if not isinstance(record, dict):
            return
        turn_id = record.get("turn_id")
        delivery = record.get("delivery")
        delivery = delivery if isinstance(delivery, dict) else {}
        # 已送达只采用播放器确认的文字，提前合成状态不能替代听到的事实。
        heard = str(delivery.get("heard_text") or "")
        text = heard  # 只有实际听到的正文可进入跨事务送达前沿。
        if not isinstance(turn_id, str) or not turn_id:
            return
        latest_generation = getattr(self, "_delivery_frontier_generation", -1)
        if not hasattr(self, "_delivery_segments"):
            self._delivery_segments = {}
        generation = record.get("output_generation", latest_generation + 1)
        frontier = self.delivered if isinstance(self.delivered, dict) else {}
        if frontier.get("turn_id") != turn_id:
            if generation < latest_generation:
                return
            self._delivery_segments.clear()
        elif not self._delivery_segments and frontier.get("text"):
            self._delivery_segments[(-1, "baseline")] = frontier["text"]
        self._delivery_segments[(generation, str(record.get("speech_id") or generation))] = text
        self.delivered = {"turn_id": turn_id,
                          "text": "".join(value for _, value in sorted(self._delivery_segments.items()))}
        if generation >= latest_generation:
            self._delivery_frontier_generation = generation
            self.last_delivery = {"turn_id": turn_id, "text": text, "heard_text": heard,
                                  "status": delivery.get("status"), "termination": delivery.get("termination"),
                                  "uncertain_text": str(delivery.get("uncertain_text") or "")}

    def _valid(self, token):
        h, r = self.handle, self.runtime
        return bool(h and h.workspace.token == token and not h.reason and r and not r.closed)

    def deferred_remainder(self, handle, full_text):
        """只扣除本事务已确认播放的前缀，尚不确定的部分仍作为未播放材料。"""
        resolver = self._delivery_resolvers.get(handle.speech_id)
        delivery = (resolver.resolve(handle.snapshot or {"started": False}, full_text,
                    overlap_start_ms=handle.overlap_start_ms) if resolver is not None else {})
        heard = str(delivery.get("heard_text") or "")
        return full_text[len(heard):], heard

    async def _wait_for_playback_permission(self, ws, token):
        """Wait while user speech owns the pre-playback output boundary."""
        wait_wake = getattr(self.controller, "_wait_for_wake_output", None)
        if callable(wait_wake):
            await wait_wake(ws.turn_id)
        h = self._handle_for_workspace(ws)
        if h is not None and getattr(h, "playback_ready", None) is not None and not h.workspace.playback_started and not h.playback_ready.is_set():
            await h.playback_ready.wait()
        if getattr(self.runtime, "should_defer_speech", lambda: False)():
            raise PassiveQuietSuppressed()
        while self._valid(token):
            h = self._handle_for_workspace(ws)
            if h is None or h.workspace.playback_started or not self._playback_hold:
                return
            await self._playback_release.wait()

    def _unplayed_candidate(self):
        candidates = ([self.handle] if self.handle else []) + list(self._pending)
        for h in candidates:
            task = getattr(h, "task", None) if h else None
            task_done = task.done() if task is not None else False
            if (h and h.state != "SUSPENDED" and not h.reason and not task_done
                    and not h.workspace.playback_started):
                return h
        return None

    def _schedule_output_event(self, h, trace_kind, event, **payload):
        """Publish hold diagnostics without blocking the audio frame path."""
        loop = self.loop
        if loop is None or loop.is_closed() or self.runtime is None:
            return

        async def publish():
            log = getattr(self.runtime, "log", None)
            if callable(log):
                await log(trace_kind, identity=h.identity, turn_id=h.turn_id,
                          speech_id=h.speech_id, **payload)
            await self._emit_handle_progress(h, event, **payload)

        task = loop.create_task(publish(), name=f"speech-{event}-{h.speech_id}")
        track = getattr(self.controller, "_track", None)
        if callable(track):
            track(task)

    def hold_unplayed(self) -> str | None:
        """Hold all output that has not crossed the real playback boundary."""
        self._playback_hold = True
        self._playback_release.clear()
        h = self._unplayed_candidate()
        if h is None:
            return None

        if self.player is not None:
            hold = getattr(self.player, "hold", None)
            held = hold(h.workspace.playback_key) if callable(hold) else False
            h.player_held = bool(held)
            if callable(hold) and not held:
                has_started = getattr(self.player, "has_started", None)
                if callable(has_started) and has_started(h.workspace.playback_key):
                    # The player won the race and has already crossed the
                    # playback boundary. The caller will use the confirmed
                    # barge-in path on the next activity frame.
                    self._playback_hold = False
                    self._playback_release.set()
                    return None

        h.state = "HELD"
        h.playback_ready.clear()
        if "playback_hold_started" not in h.workspace.timings:
            started_at = time.monotonic()
            h.workspace.timings["playback_hold_started"] = started_at
            self._schedule_output_event(
                h, "TTS_HELD", "tts_hold_started",
                reason="user_speaking_pre_playback",
                hold_started_at=started_at,
            )
        return h.speech_id

    async def _await_tts_cancel_barrier(self):
        # Provider cancellation belongs to the old handle's background
        # cleanup.  A new generation is deliberately never gated on it.
        return

    def _handle_for_workspace(self, ws):
        return self._handles_by_token.get(ws.token)

    def _new_tts_session(self, ws, *, fresh=False):
        """Create and bind a provider session to this output transaction."""
        h = self._handle_for_workspace(ws)
        if h is not None and getattr(h, "tts_session_prepared", False) and h.tts_session is not None:
            h.tts_session_prepared = False
            self._tts_session = h.tts_session
            return h.tts_session
        fresh = bool(fresh or (h and h.force_fresh_tts_session))
        client = h.tts_client if h is not None else self.tts
        if client is None and not hasattr(self.tts, "bind"):
            client = self.tts
        if client is None:
            raise RuntimeError("所选 TTS provider 不可用。")
        # turn_id / speech_id（轮次与语音事务标识）随会话进入 provider，供日志串联。
        correlation = {"turn_id": ws.turn_id, "speech_id": getattr(h, "speech_id", None)}
        if h is not None and getattr(client, "uses_client_tts", False):
            correlation["playback_key"] = h.workspace.playback_key
        if h is not None and callable(getattr(client, "prepare_speech_controls", None)):
            from ..tts.controlled_session import ControlledTtsSession
            def factory(values, isolated):
                return call_tts_hook(client.session, fresh=isolated, controls=values, **correlation)
            session = ControlledTtsSession(client, factory(self._handle_controls(h), fresh),
                                           lambda: self._handle_controls(h), factory)
            h.tts_session = session
            if h is self.handle:
                self._tts_session = session
            return session
        if h is not None and getattr(h, "tts_voice_snapshot", None) is not None:
            session = call_tts_hook(client.session, voice_snapshot=h.tts_voice_snapshot,
                                    inference_steps=h.tts_inference_steps, **correlation)
        else:
            session = call_tts_hook(client.session, fresh=fresh, emotion=h.emotion_applied if h else "calm",
                                    **correlation)
        if h is not None and getattr(client, 'supports_local_audio_controls', False):
            from ..tts.aniflive_audio_session import AnifLiveAudioSession
            session = AnifLiveAudioSession(client, session)
        if h is not None:
            if getattr(client, "supports_speech_controls", False):
                session.speech_control_reader = lambda: self._handle_controls(h)
            h.tts_session = session
        if h is self.handle:
            self._tts_session = session  # compatibility for controller prewarm state
        return session

    def _bind_tts_session(self, ws, session):
        h = self._handle_for_workspace(ws)
        if h is not None:
            h.tts_session = session
        if h is self.handle:
            self._tts_session = session

    def _release_tts_session(self, ws, session, *, retain):
        # A stale generation must never clear or retain the new generation's
        # session pointer after its reader finally exits.
        h = self._handle_for_workspace(ws)
        if h is self.handle and self._tts_session is session:
            self._tts_session = session if retain else None

    async def _emit_handle_progress(self, h, event, **payload):
        if self.runtime is None:
            return
        await self.runtime.emit("speech.progress", {
            "speech_id": h.speech_id,
            "conversation_id": h.identity[0],
            "turn_id": h.turn_id,
            "output_generation": h.workspace.generation,
            "event": event,
            "provider": h.tts_backend,
            **payload,
        })

    async def _detail(self, kind, **payload):
        h = self.handle
        if h:
            await self.runtime.emit("speech.progress", {
                "speech_id": h.speech_id, "conversation_id": h.identity[0], "turn_id": h.turn_id,
                "output_generation": h.workspace.generation, "event": kind,
                "provider": h.tts_backend, **payload})

    async def _text_delta(self, h, text):
        if not text:
            return
        await self.runtime.emit("speech.text_delta", {
            "speech_id": h.speech_id, "conversation_id": h.identity[0], "turn_id": h.turn_id,
            "output_generation": h.workspace.generation, "text_delta": text,
            "text_revision": getattr(h, "text_revision", 0),
            "emotion_requested": h.emotion_requested, "emotion_applied": h.emotion_applied,
            "provider": h.tts_backend,
        })

    async def _latency(self, ws):
        return

    def _measure_first_playback(self, h, *, settled=False):
        monitor = getattr(self.controller.state, "response_latency", None)
        if monitor is not None and h.response_trigger is not None:
            monitor.played(
                h.speech_id, h.response_trigger, h.workspace.timings, speech_text=h.response_text_at,
                first_audio=getattr(h.tts_session, "first_audio_ready_at", None), settled=settled)

    def accepts_short_reply(self, onset, input_activation):
        anchor = self.short_reply_anchor
        if anchor is None:
            return False
        activation, completed_at = anchor
        # VAD may report an onset just before a successor started playing.
        return (activation == input_activation and 0 <= onset - completed_at <= _SHORT_REPLY_WINDOW_SECONDS
                and (self._next_playback_start is None or onset < self._next_playback_start))

    def playback_started(self, key):
        h = self.handle
        if h and key == h.workspace.playback_key and not h.workspace.playback_started:
            metadata = getattr(h, "request_metadata", {})
            h.workspace.playback_started = True
            h.playback_occurred_at = utc_now_iso()
            started_at = time.monotonic()
            if h.confirmed_playback_end is None:
                self._next_playback_start = started_at
            h.workspace.timings.setdefault("playback", started_at)
            # PcmPlayer invokes this callback from the first callback that
            # consumes the new generation.  Keep the explicit name for the
            # end-to-end latency metric while retaining ``playback`` for the
            # existing delivery contract.
            h.workspace.timings.setdefault("first_pcm_submitted", started_at)
            source_timings = getattr(self.controller, "_turn_timings", {}).get(h.turn_id)
            if isinstance(source_timings, dict) and metadata.get("user_response", True):
                source_timings.setdefault("playback", started_at)
                source_timings.setdefault("first_pcm_submitted", started_at)
            if self.player is not None:
                self.controller.state.current["playback_diagnostics"] = self.player.diagnostics
            if self.loop and not self.loop.is_closed():
                async def publish():
                    self._measure_first_playback(h)
                    if self.handle is h and not h.reason:
                        ticket = getattr(h, "replacement_predecessor", None)
                        if ticket is not None:
                            await self._emit_handle_progress(h, "replacement_audio_started",
                                replacement_id=ticket.replacement_id,
                                old_playback_key=ticket.old_key)
                        # Preserve the existing latency trace even if the
                        # additional observer event cannot be delivered.
                        await self.runtime.log("TTS_STARTED", identity=h.identity, turn_id=h.turn_id,
                                               speech_id=h.speech_id)
                        await self.runtime.emit("speech.started", {
                            **metadata,
                            "speech_id": h.speech_id,
                            "conversation_id": h.identity[0],
                            "request_id": h.identity[1],
                            "trace_id": h.identity[1],
                            "turn_id": h.turn_id,
                            "output_generation": h.workspace.generation,
                            "text": h.text,
                            "status": "playing",
                            "kind": h.kind,
                            "emotion_requested": h.emotion_requested,
                            "emotion_applied": h.emotion_applied,
                            "provider": h.tts_backend,
                        })
                self.loop.call_soon_threadsafe(lambda: self.controller._track(asyncio.create_task(publish())))

    async def begin(self, identity, turn_id, *, emotion="calm", kind="formal",
                    controls=None, control_epoch=None, control_profile=None, _control_base=None,
                    _generation_advanced=False, _fresh_session=False, _continuation_parent=None,
                    _expected_generation=None, _prepared_handle=None):
        if _expected_generation is not None and self.generation != _expected_generation:
            return None
        if self.runtime.gate(identity):
            raise ValueError("speech authorization expired during cleanup")
        # speak（新播报）只有空闲时可创建；显式 cancel（取消）替换由专用入口授权。
        if not _generation_advanced and self.speech_busy:
            return None
        if _continuation_parent is None:
            self._invalidate_revision_window()
        elif not self._continuation_current(_continuation_parent):
            return None
        on_model_speech = getattr(self.controller, "_on_model_speech_accepted", None)
        if callable(on_model_speech) and not getattr(self.runtime, "should_defer_speech", lambda: False)():
            transition = await on_model_speech()
            # 本次受理主动播报自身恢复监听时，允许其补丁通过自身触发的刷新；
            # 其他并发刷新或先前已过期的请求仍必须被代次检查拒绝。
            if (isinstance(transition, tuple) and len(transition) == 2
                    and control_epoch == transition[0]
                    and transition[1] == transition[0] + 1
                    and self.speech_control_epoch == transition[1]):
                control_epoch = transition[1]
        # 异步准备后再次确认；检查与注册之间没有让出事件循环。
        if self.runtime.gate(identity):
            raise ValueError("speech authorization expired during preparation")
        if _expected_generation is not None and self.generation != _expected_generation:
            return None
        if _continuation_parent is not None and not self._continuation_current(_continuation_parent):
            return None
        if not _generation_advanced and self.speech_busy:
            return None
        if not _generation_advanced:
            self.generation += 1
        self.loop = asyncio.get_running_loop()
        if _continuation_parent is not None:
            identity = _continuation_parent.continuation_identity or identity
        h = _prepared_handle or SpeechHandle(self, identity, turn_id, self.generation, emotion, kind=kind)
        if _continuation_parent is not None:
            # A continuation inherits only its parent's already fixed semantic prefix.
            h.delivered_prefix = _continuation_parent.continuation_base
            h.revision_source_turn_id = _continuation_parent.revision_source_turn_id
            h.revision_request_id = _continuation_parent.revision_request_id
        elif _prepared_handle is None:
            frontier = self.delivered if isinstance(self.delivered, dict) else {}
            h.delivered_prefix = str(frontier.get("text") or "") if frontier.get("turn_id") == turn_id else ""
        h.envelope_validated = getattr(self.runtime, "_validated_envelope_identity", None) == identity
        if hasattr(self.tts, "bind"):
            if _continuation_parent is None:
                h.tts_backend, h.tts_client = self.tts.bind()
            else:
                h.tts_backend, h.tts_client = self.tts.bind(backend=_continuation_parent.tts_backend)
        else:
            h.tts_backend, h.tts_client = "minimax", self.tts
        base = (_continuation_parent.speech_controls if _continuation_parent is not None
                else _control_base if _control_base is not None else self.session_speech_controls)
        patch = controls
        if patch is None and emotion and self.speech_control_profile.guidance_kind == "enum":
            patch = ({"name": "guidance", "value": emotion},)
        if _continuation_parent is not None:
            # 后继已注册才移交窗口；异步准备期间保留旧锚，取消仍能撤销接播。
            self._continuation_handle = None
        h.force_fresh_tts_session = _fresh_session
        self._handles_by_token[h.workspace.token] = h
        register = getattr(self.runtime, "_register_speech_transaction", None)
        if callable(register):
            register(h)
        if (getattr(self.runtime, "user_speaking", False) is False
                and not self._playback_hold):
            h.playback_ready.set()
            h.state = "READY"
        else:
            h.state = "HELD"
        source_timings = getattr(self.controller, "_turn_timings", {}).get(turn_id)
        _refresh_input_timings(h, source_timings)
        h.workspace.timings.update({key: value for key, value in h.request_timings.items() if value is not None})
        h.workspace.timings.setdefault("llm_request", getattr(self.runtime, "request_started_at", None) or time.monotonic())
        h.workspace.timings["speak_requested"] = time.monotonic()
        h.task = asyncio.create_task(self._wait_then_run(h), name=f"speech-{h.speech_id}")
        self.tasks.add(h.task)
        def forget_finished(task, handle=h):
            self.tasks.discard(task)
            if not self._continuation_alive(handle):
                self._release_speech_resources(handle)
            if not handle.run_started and handle.tts_session is not None:
                # 未进入执行管线的会话也必须释放音色素材租约。
                cleanup = asyncio.create_task(handle.tts_session.close(), name=f"speech-unused-{handle.speech_id}")
                self.tasks.add(cleanup)
                cleanup.add_done_callback(self.tasks.discard)
            # A held/superseded task can be cancelled before it ever enters
            # _run() (and therefore before _run's final cleanup executes).
            if not handle.run_started:
                if self.handle is handle:
                    self.handle = None
                try:
                    self._pending.remove(handle)
                except ValueError:
                    pass
            self._handles_by_token.pop(handle.workspace.token, None)
        h.task.add_done_callback(forget_finished)
        # Register the candidate before awaiting emotion preparation.  User
        # speech can arrive during that await; keeping the handle visible lets
        # ``hold_unplayed`` mark it HELD instead of only setting the global
        # gate and leaving the handle READY.
        self.inference_boundary.authorize_new(h)
        if getattr(h.tts_client, "resolve_voice", None) is not None or getattr(h.tts_client, "freeze_session_at_admission", False):
            try:
                if _continuation_parent is not None and (getattr(h.tts_client, "freeze_session_at_admission", False) or _continuation_parent.tts_voice_snapshot is not None):
                    h.tts_session = call_tts_hook(h.tts_client.session, voice_snapshot=_continuation_parent.tts_voice_snapshot,
                                                        inference_steps=_continuation_parent.tts_inference_steps,
                                                        turn_id=turn_id, speech_id=h.speech_id)
                else:
                    h.tts_session = call_tts_hook(h.tts_client.session, turn_id=turn_id, speech_id=h.speech_id)
                if getattr(h.tts_client, 'supports_local_audio_controls', False):
                    from ..tts.aniflive_audio_session import AnifLiveAudioSession
                    h.tts_session = AnifLiveAudioSession(h.tts_client, h.tts_session)
                h.tts_session_prepared = True
                if _continuation_parent is not None and getattr(h.tts_client, "freeze_session_at_admission", False):
                    previous_session = _continuation_parent.tts_session
                    h.tts_session.chunk_optimization = previous_session.chunk_optimization
                    h.tts_session.first_audio_wait_ms = previous_session.first_audio_wait_ms
                    h.tts_session.gpu_max_performance = getattr(previous_session, 'gpu_max_performance', False)
                if getattr(h.tts_client, "supports_speech_controls", False):
                    h.tts_session.speech_control_reader = lambda: self._handle_controls(h)
                h.tts_voice_snapshot = getattr(h.tts_session, "voice_snapshot", None)
                h.tts_inference_steps = getattr(h.tts_session, "_inference_steps", None)
                library = getattr(h.tts_client, "voice_library", None)
                if h.tts_voice_snapshot is not None and callable(getattr(library, "pin", None)):
                    h.tts_voice_release = library.pin(h.tts_voice_snapshot)
            except Exception:
                h.reason = "failed"
                h.task.cancel()  # 冻结音色失败时同样释放路由租约与待启动任务。
                raise
        # 音色冻结及准入确认后同步登记参数，先于可能等待网络的合成准备。
        self._set_handle_controls(h, patch, base=base,
                                  expected_epoch=control_epoch, expected_profile=control_profile)
        self._pending.append(h)
        try:
            await self._activate(h)  # 先合成，设备输出仍等待播放许可。
            await self.runtime.emit("speech.queued", {**h.request_metadata, "speech_id": h.speech_id, "conversation_id": h.identity[0],
                                     "turn_id": turn_id, "output_generation": h.workspace.generation,
                                     "kind": kind, "text": h.text, "status": h.state,
                                     "provider": h.tts_backend})
            await asyncio.sleep(0)
        except BaseException:
            # 音色准备或事件发布时取消，已登记的后继也必须撤销，不能留下空事务。
            self.request_cancel(h.speech_id, "cancelled")
            raise
        return h

    async def replace_current(self, identity, turn_id, *, emotion="calm", expected_generation=None,
                              controls=None, control_epoch=None, control_profile=None):
        """Replace all output based on the current decision in one tool call.

        expected_generation（请求快照输出代次）不匹配时拒绝，锁定边界推进不影响取消。

        The caller validates the new text incrementally before invoking this
        method.  Stopping the old generation first closes the player gate and
        cancels queued output, so no stale PCM can overtake the replacement.
        """

        if self.runtime.gate(identity):
            raise ValueError("speech authorization expired during replacement")
        if expected_generation is not None and expected_generation != self.generation:
            return None
        # Advance the transaction generation before closing the old PCM gate.
        # Late audio/progress from the old token will fail ``_valid`` even if
        # its socket has not finished its provider-side cancellation.
        predecessor = self.handle or self._continuation_handle
        control_base = self._handle_controls(predecessor) if predecessor is not None else self.session_speech_controls
        self.generation += 1
        replacement_generation = self.generation
        old = self.handle
        old_candidate = (
            old if old and not old.task.done() and not old.reason else
            next((item for item in self._pending if not item.task.done() and not item.reason), None)
        )
        old_speech_id = old_candidate.speech_id if old_candidate else None
        successor = SpeechHandle(self, identity, turn_id, self.generation, emotion, kind="formal")
        frontier = self.delivered if isinstance(self.delivered, dict) else {}
        successor.delivered_prefix = str(frontier.get("text") or "") if frontier.get("turn_id") == turn_id else ""
        request_replace = getattr(self.player, "request_replacement", None)
        if old_candidate is not None and callable(request_replace):
            self._capture_revoked_delivery(old_candidate, "replaced")
            if old_candidate.turn_id == turn_id:
                successor.delivered_prefix += str(old_candidate.revoked_delivery.get("heard_text") or "")
            options = getattr(self.runtime, "options", None)
            terminal = request_replace(old_candidate.workspace.playback_key, successor.workspace.playback_key,
                max_ms=min(600, getattr(options, "replace_grace_ms", 600)))
            async def settle_replacement():
                try:
                    result = await asyncio.shield(terminal)
                    self._record_replacement_result(old_candidate, result)
                    return result.snapshot
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    old_candidate.playback_outcome_unknown = True
                    old_candidate.playback_error = f"replacement: {type(exc).__name__}: {str(exc)[:120]}"
                    raise  # Observation failure does not authorize a second physical command.
            old_candidate.playback_terminal_future = getattr(terminal, "playback_terminal", None)
            old_candidate.playback_settlement_task = asyncio.create_task(
                settle_replacement(), name=f"playback-replace-{old_candidate.speech_id[:8]}")
            self.controller._track(old_candidate.playback_settlement_task)
        else:
            # Lightweight local adapters have no remote control contract.
            # Their existing synchronous stop still revokes the captured key.
            stop = getattr(self.player, "stop_and_snapshot", None)
            if old_candidate is not None and callable(stop):
                self._capture_revoked_delivery(old_candidate, "replaced")
                old_candidate.snapshot = stop(old_candidate.workspace.playback_key)
        # 撤销和启动降音量必须早于任何异步诊断、音色准备及服务端清理。
        self.cancel_all("replaced", _stop_now=False, _abort_legacy=False)
        self.last_replacement = {
            "old_speech_id": old_speech_id,
            "new_speech_id": None,
            "old_generation": old_candidate.workspace.generation if old_candidate else None,
            "new_generation": self.generation,
            "reason": "replaced",
        }
        source_timings = getattr(self.controller, "_turn_timings", {}).get(turn_id)
        if old_candidate is not None and isinstance(source_timings, dict):
            source_timings["replacement_count"] = int(source_timings.get("replacement_count", 0) or 0) + 1
        if old_candidate is not None:
            old_candidate.workspace.timings["replacement_detected"] = time.monotonic()
            self.controller._track(asyncio.create_task(self._emit_handle_progress(
                old_candidate, "replacement_detected", reason="replaced", new_generation=self.generation)))
        try:
            handle = await self.begin(identity, turn_id, emotion=emotion, kind="formal",
                                      controls=controls, control_epoch=control_epoch,
                                      control_profile=control_profile, _control_base=control_base,
                                      _generation_advanced=True, _fresh_session=True,
                                      _expected_generation=replacement_generation, _prepared_handle=successor)
        except BaseException:
            stop = getattr(self.player, "request_stop_and_snapshot", None)
            if callable(stop):
                self.controller._track(stop(successor.workspace.playback_key))
            raise
        if handle is None or handle.reason or handle.workspace.generation != self.generation:
            stop = getattr(self.player, "request_stop_and_snapshot", None)
            if callable(stop):
                self.controller._track(stop(successor.workspace.playback_key))
            return None
        self.last_replacement["new_speech_id"] = handle.speech_id
        handle.workspace.timings["replacement_detected"] = time.monotonic()
        if old_candidate is not None:
            await self.runtime.emit("speech.replaced", {
                # Keep the old ``speech_id`` correlation field compatible;
                # consumers that understand replacement can use both IDs.
                "speech_id": old_speech_id,
                "old_speech_id": old_speech_id,
                "new_speech_id": handle.speech_id,
                "conversation_id": handle.identity[0],
                "turn_id": turn_id,
                "old_generation": old_candidate.workspace.generation,
                "new_generation": handle.workspace.generation,
                "output_generation": handle.workspace.generation,
                "reason": "replaced",
                "event": "speech.replaced",
                "provider": handle.tts_backend,
                "old_provider": old_candidate.tts_backend,
                "status": "replaced",
            })
        return handle

    async def _activate(self, h):
        """Give one generation immediate ownership of TTS/player state."""
        if h.reason or h.task.done():
            return
        try:
            self._pending.remove(h)
        except ValueError:
            pass
        self.handle = h
        self.state.clear_current()
        prepare = getattr(h.tts_client, "prepare_emotion", None)
        prepare_controls = getattr(h.tts_client, "prepare_speech_controls", None)
        if callable(prepare_controls):
            await prepare_controls(self._handle_controls(h), detach_active=h.force_fresh_tts_session)
        if prepare is not None and not getattr(h.tts_client, "supports_speech_controls", False):
            h.emotion_applied = await call_tts_hook(
                prepare, h.emotion_requested, detach_active=h.force_fresh_tts_session,
            )
        # A barge-in/reset may have cancelled this handle while an emotion
        # provider yielded.  Do not revive its TTS permission afterwards.
        if h.reason or h.task.done():
            was_active = self.handle is h
            if was_active:
                self.handle = None
            self._handles_by_token.pop(h.workspace.token, None)
            return
        self._delivery_resolvers[h.speech_id] = DeliveryResolver()
        h.started.set()

    async def _wait_then_run(self, h):
        await h.started.wait()
        # production_ready（生产许可）独立于端点控制的播放许可。
        await h.production_ready.wait()
        await self._run(h)

    def release_held(self, *, reason: str = "explicit"):
        """Grant playback to the latest candidate; reason（放行原因）is recorded with TTS_RELEASED（待播语音放行事件）。"""
        self._playback_hold = False
        self._playback_release.set()
        candidates = ([self.handle] if self.handle else []) + list(self._pending)
        for h in candidates:
            if h and h.state == "SUSPENDED":
                continue
            if (h and not h.reason and not h.task.done()
                    and not h.workspace.playback_started):
                resume = getattr(self.player, "resume", None) if self.player is not None else None
                if callable(resume) and getattr(h, "player_held", False):
                    if resume(h.workspace.playback_key) is False:
                        # playback_resume_failed（播放器恢复失败）：不能发布成功释放，
                        # 也不能重新授权已失效的代次，让该事务按取消路径结算。
                        h.player_held = False
                        self._schedule_output_event(
                            h, "TTS_RESUME_FAILED", "tts_resume_failed",
                            reason="playback_resume_failed",
                        )
                        self._schedule_confirmed_cancel(h, "playback_resume_failed")
                        return None
                    h.player_held = False
                hold_started = h.workspace.timings.get("playback_hold_started")
                if hold_started is not None and "playback_hold_released" not in h.workspace.timings:
                    released_at = time.monotonic()
                    h.workspace.timings.setdefault("playback_hold_released", released_at)
                    self._schedule_output_event(
                        h, "TTS_RELEASED", "tts_hold_released",
                        reason=reason,
                        hold_ms=round((released_at - hold_started) * 1000),
                    )
                h.state = "READY"
                h.playback_ready.set()
                if h is not self.handle:
                    # Held candidates have no provider state yet; activation
                    # is immediate and does not wait for a retired task.
                    self.loop.create_task(self._activate(h), name=f"speech-activate-{h.speech_id}")
                return h.speech_id
        return None

    def suspend_pending(self):
        """暂停新正文提交；已锁定音频可结束，尚未起播时关闭设备许可。"""
        candidates = ([self.handle] if self.handle else []) + list(self._pending)
        for h in candidates:
            if h and not h.reason and not h.task.done():
                h.state = "SUSPENDED"
                h.production_ready.clear()
                if not h.workspace.playback_started:
                    h.playback_ready.clear()
                    hold = getattr(self.player, "hold", None) if self.player is not None else None
                    if callable(hold):
                        h.player_held = hold(h.workspace.playback_key) is not False
                return h.speech_id
        return None

    def resume_pending(self):
        """resume_pending（恢复生产）：显式暂停恢复后仍遵守端点播放许可。"""
        for h in ([self.handle] if self.handle else []) + list(self._pending):
            if h and not h.reason and h.state == "SUSPENDED":
                h.state = "READY" if h.workspace.playback_started else "HELD"
                h.production_ready.set()
                if not self._playback_hold:
                    self.release_held()
                return h.speech_id
        return None

    async def enqueue_text(self, identity, turn_id, text, *, emotion="calm", kind="formal"):
        h = await self.begin(identity, turn_id, emotion=emotion, kind=kind)
        if h is None:
            return None
        await h.feed(text)
        await h.finish()
        return h

    def cancel_all(self, reason, *, replacement=None, _stop_now=True, _abort_legacy=True):
        """Explicitly cancel the current output scope.

        This is deliberately not a semantic invalidation hook: transcript
        revisions and tool results never call it.  Only stop/barged-in/
        replacement/transport cleanup paths may cancel output.
        """
        # A transport/lifecycle failure must not leave the permission event
        # closed after all handles have been cancelled. ``replaced`` and
        # confirmed ``interrupted`` deliberately retain the hold while the
        # user may still be speaking, so a successor remains deferred until
        # the normal speech-ended callback releases it.
        lifecycle_cancel = reason in {
            "input_unavailable", "stopped", "reset", "failed", "fatal_error", "scope_closed",
        }
        self._invalidate_revision_window()
        if reason != "replaced" and _abort_legacy:
            abort = getattr(self.player, "abort_replacement", None)
            if callable(abort):
                abort(reason)
        if lifecycle_cancel:
            self._playback_hold = False
            self._playback_release.set()
        items = ([self.handle] if self.handle else []) + list(self._pending)
        if lifecycle_cancel:
            # ``hold_unplayed`` may have armed a pending handle before it was
            # ever activated.  Such a handle is not the active player owner,
            # so the normal active snapshot branch below cannot clear its
            # player hold.  Resume those keys explicitly during teardown.
            resume = getattr(self.player, "resume", None) if self.player is not None else None
            if callable(resume):
                for h in items:
                    if h is not None:
                        resume(h.workspace.playback_key)
        for h in items:
            if not h or h.task.done() or h.reason:
                continue
            h.continuation_tail = ""
            h.continuation_tickets.clear()
            h.continuation_signal.set()
            if reason == "passive_quiet" and h.finished and h.envelope_validated and not h.run_started:
                self.runtime.defer_speech(h.speech_id, h.text)
            self._capture_revoked_delivery(h, reason)
            h.reason = reason
            h.production_ready.set()
            h.playback_ready.set()
            h.workspace.timings.setdefault("preemption_requested", time.monotonic())
            if h is not self.handle:
                h.task.cancel()
                continue
            logger.info(
                "episode.speech_cancelled speech_id=%s episode_id=%s step=%s request_seq=%s reason=%s playback_started=%s",
                h.speech_id, h.identity[0], h.identity[1], h.workspace.generation, reason,
            h.workspace.playback_started,
            )
            ticket = replacement if isinstance(replacement, PlaybackReplacementTicket) else None
            if self.player and ticket is not None and ticket.old_key == h.workspace.playback_key:
                h.playback_ticket = ticket
                h.snapshot = ticket.snapshot
            elif self.player and _stop_now:
                h.snapshot = self.player.stop_and_snapshot(h.workspace.playback_key)
            local_event = "local_playback_revoked" if h.playback_ticket is not None or not _stop_now else "local_playback_stopped"
            h.workspace.timings[local_event] = time.monotonic()
            if self.loop and not self.loop.is_closed():
                self.loop.call_soon_threadsafe(
                    lambda h=h, reason=reason, event=local_event: self.controller._track(asyncio.create_task(
                        self._emit_handle_progress(h, event, reason=reason)
                    ))
                )
            if reason == "interrupted":
                self._settle_interruption(h)
            h.task.cancel()

    async def _confirm_playback_stop(self, h):
        """Wait for the fixed output device to confirm a stop and snapshot."""
        if self.player is None:
            return None
        if h.playback_settlement_task is None:
            if h.playback_hard_stop_task is not None:
                h.playback_settlement_task = h.playback_hard_stop_task
            else:
                request = getattr(self.player, "request_stop_and_snapshot", None)
                stop = getattr(self.player, "stop_and_snapshot_confirmed", None)
                if callable(request):
                    h.playback_settlement_task = request(h.workspace.playback_key)
                    h.playback_terminal_future = getattr(h.playback_settlement_task, "playback_terminal", None)
                elif callable(stop):
                    h.playback_settlement_task = asyncio.create_task(
                        stop(h.workspace.playback_key), name=f"playback-stop-{h.speech_id[:8]}")
                else:
                    h.playback_outcome_unknown = True
                    h.playback_error = "confirmed_stop_unavailable"
                    return None
        try:
            if h.interruption_fade or h.playback_hard_stop_requested.is_set():
                _, h.snapshot = await self._await_playback_settlement(h, h.playback_settlement_task)
            else:
                h.snapshot = await asyncio.shield(h.playback_settlement_task)
            h.workspace.timings.setdefault("local_playback_stopped", time.monotonic())
            if h.reason == 'interrupted':
                read = h.snapshot.get if isinstance(h.snapshot, dict) else lambda key, default=None: getattr(h.snapshot, key, default)
                stopped = read('output_estimated_ms')
                h.workspace.timings['stop_position_ms'] = stopped
                h.workspace.timings['stop_position_precision'] = read('precision', 'unknown')
                logger.info('delivery.interruption_positions speech_id=%s playback_key=%s opening_ms=%s opening_precision=%s stop_ms=%s stop_precision=%s',
                            h.speech_id, h.workspace.playback_key,
                            h.workspace.timings.get('opening_position_ms'), h.workspace.timings.get('opening_position_precision'),
                            stopped, read('precision', 'unknown'))
            return h.snapshot
        except PlaybackOutcomeUnknown as exc:
            h.playback_outcome_unknown = True
            h.playback_error = str(exc)[:200]
            return None
        except Exception as exc:  # 传输超时等失败同样不能解释为停止成功。
            h.playback_outcome_unknown = True
            h.playback_error = f"{type(exc).__name__}: {str(exc)[:160]}"
            logger.warning("episode.playback_stop_unconfirmed speech_id=%s error=%s",
                           h.speech_id, h.playback_error)
            return None

    async def _await_playback_settlement(self, h, settlement_task):
        # A reset must not wait for a delayed prepare/wait transaction once the
        # fixed old-key hard-stop has supplied its own physical device receipt.
        aborted = asyncio.create_task(h.playback_hard_stop_requested.wait())
        try:
            await asyncio.wait((settlement_task, aborted),
                               return_when=asyncio.FIRST_COMPLETED)
            hard_stopped = h.playback_hard_stop_requested.is_set()
            task = h.playback_hard_stop_task if hard_stopped else settlement_task
            return hard_stopped, await asyncio.shield(task)
        finally:
            aborted.cancel()
            await asyncio.gather(aborted, return_exceptions=True)

    async def _before_tts_session_close(self, ws, session):
        # Direct clients couple provider cancellation/authorization revocation
        # with their physical output. Keep that cleanup behind the same old-key
        # fade receipt; this runs in output cleanup, never on the input loop.
        h = self._handle_for_workspace(ws)
        if h is None or not getattr(session, "direct_playback", False):
            return
        if h.interruption_fade or h.playback_hard_stop_requested.is_set():
            await self._confirm_playback_stop(h)
        elif h.reason == "replaced":
            if h.playback_ticket is not None:
                await self._settle_replacement_ticket(h)
            elif h.playback_settlement_task is not None:
                await self._confirm_playback_stop(h)

    def _request_hard_playback_stop(self, h, reason):
        h.playback_hard_stop_reason = reason
        if self._has_pending_device_tail(h):
            # A stop snapshot proves physical silence, but an outstanding fade
            # receipt has not supplied its final attenuated delivery range.
            h.playback_outcome_unknown = True
            h.playback_error = h.playback_error or "replacement_hard_stop_before_receipt"
        if h.playback_hard_stop_task is None:
            request = getattr(self.player, "request_stop_and_snapshot", None)
            if callable(request):
                h.playback_hard_stop_task = request(h.workspace.playback_key)
                h.playback_terminal_future = getattr(h.playback_hard_stop_task, "playback_terminal", None)
            else:
                async def stop_old_key():
                    stop = getattr(self.player, "stop_and_snapshot_confirmed", None)
                    if not callable(stop):
                        raise PlaybackOutcomeUnknown("固定输出设备没有可用的停止确认入口。")
                    return await stop(h.workspace.playback_key)
                h.playback_hard_stop_task = asyncio.create_task(
                    stop_old_key(), name=f"playback-hard-stop-{h.speech_id[:8]}")
            self.controller._track(h.playback_hard_stop_task)
        h.playback_hard_stop_requested.set()
        return h.playback_hard_stop_task

    @staticmethod
    def _has_pending_device_tail(h):
        return bool(h.playback_result is None and (
            h.playback_ticket is not None
            or (h.interruption_fade or h.reason == "replaced") and h.playback_settlement_task is not None
            and not h.playback_settlement_task.done())
            or h.playback_hard_stop_task is not None and not h.playback_hard_stop_task.done())

    def _reserve_interruption_fade(self, h):
        request = getattr(self.player, "request_stop_and_snapshot", None)
        if (callable(request) and h.workspace.playback_started
                and h.playback_settlement_task is None):
            self._capture_revoked_delivery(h, "interrupted")
            h.interruption_fade = True
            h.workspace.timings["interruption_fade_requested"] = time.monotonic()
            terminal = request(h.workspace.playback_key, fade_ms=_INTERRUPTION_FADE_MS)
            h.playback_terminal_future = getattr(terminal, "playback_terminal", None)
            async def settle_stop():
                try:
                    return await asyncio.shield(terminal)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    h.playback_outcome_unknown = True
                    h.playback_error = f"interruption_fade: {type(exc).__name__}: {str(exc)[:120]}"
                    raise  # Preserve unknown; an observation timeout is not another stop request.
            h.playback_settlement_task = asyncio.create_task(
                settle_stop(), name=f"interruption-stop-{h.speech_id[:8]}")
            self.controller._track(h.playback_settlement_task)
            return

    async def _settle_replacement_ticket(self, h, *, abort_reason=None):
        """Resolve a replacement by its public ID; never pass a player object across IPC."""
        if h.playback_result is not None:
            return h.playback_result
        ticket = h.playback_ticket
        if ticket is None or self.player is None:
            return None
        if h.playback_ticket_settlement_task is None:
            method = (getattr(self.player, "abort_replacement_transaction", None) if abort_reason is not None
                      else getattr(self.player, "wait_replacement_transaction", None))
            if not callable(method):
                h.playback_outcome_unknown = True
                h.playback_error = "replacement_receipt_unavailable"
                return None
            async def resolve_ticket():
                result = (await method(ticket, abort_reason) if abort_reason is not None
                          else await method(ticket))
                self._record_replacement_result(h, result)
                return result
            h.playback_ticket_settlement_task = asyncio.create_task(
                resolve_ticket(), name=f"playback-replacement-{ticket.replacement_id[:8]}")
            self.controller._track(h.playback_ticket_settlement_task)
        try:
            hard_stopped, result = await self._await_playback_settlement(h, h.playback_ticket_settlement_task)
            if hard_stopped:
                h.snapshot = result
                h.workspace.timings.setdefault("local_playback_stopped", time.monotonic())
                return None
            return result
        except PlaybackOutcomeUnknown as exc:
            h.playback_outcome_unknown = True
            h.playback_error = str(exc)[:200]
            return None
        except Exception as exc:
            h.playback_outcome_unknown = True
            h.playback_error = f"{type(exc).__name__}: {str(exc)[:160]}"
            logger.warning("episode.playback_replacement_unconfirmed speech_id=%s error=%s",
                           h.speech_id, h.playback_error)
            return None

    @staticmethod
    def _record_replacement_result(h, result):
        h.playback_result = result
        if not h.playback_hard_stop_requested.is_set():
            h.snapshot = result.snapshot
        h.workspace.timings["replacement_duration_ms"] = result.duration_ms
        h.workspace.timings["replacement_device_started_at_us"] = result.started_device_time_us
        h.workspace.timings["replacement_device_finished_at_us"] = result.finished_device_time_us
        h.workspace.timings["replacement_events_device_time_us"] = dict(result.events_device_time_us)
        h.workspace.timings.setdefault("local_playback_stopped", time.monotonic())

    def _observe_late_delivery(self, h, record):
        """Keep only original speech text/alignment while its receipt is still observable."""
        future = h.playback_terminal_future
        self._unresolved_stops[h.speech_id] = (h.workspace.playback_key, future)
        if len(self._unresolved_stops) > 64:
            self._unresolved_stops.popitem(last=False)
        resolver = self._delivery_resolvers.get(h.speech_id)
        if future is None or resolver is None:
            return
        owner_ref = weakref.ref(self)
        captured = {name: record[name] for name in (
            "speech_id", "conversation_id", "request_id", "turn_id", "output_generation", "text", "status",
            "occurred_at", "kind", "provider", "envelope_validated", "owner_scope", "user_response", "tts_text_chars",
        ) if name in record}
        overlap = h.overlap_start_ms
        fade_start = h.interruption_fade_start_ms if h.interruption_fade else None
        notified = False

        def received(receipt):
            nonlocal notified
            if notified:
                return
            if receipt.cancelled():
                return
            try:
                result = getattr(receipt, "playback_resolution", None) or receipt.result()
            except Exception:
                return  # Retired connection/receipt evidence stays unknown.
            if result.wire.get("outcome") != "applied":
                return
            owner = owner_ref()
            runtime = owner.runtime if owner is not None else None
            if (runtime is None or getattr(runtime, "closed", False)
                    or getattr(runtime, "episode_id", captured["conversation_id"]) != captured["conversation_id"]):
                return
            if captured["status"] == "interrupted":
                # Decorative output has no second business terminal or history update.
                notified = True
                owner._unresolved_stops.pop(captured["speech_id"], None)
                return
            fact = result.fact
            snapshot = fact.snapshot if isinstance(fact, PlaybackReplacementResult) else fact
            attenuated = fact.attenuated_range_ms if isinstance(fact, PlaybackReplacementResult) else None
            if attenuated is None and fade_start is not None:
                attenuated = (fade_start, snapshot.output_estimated_ms)
            delivery = resolver.resolve(snapshot, captured["text"], submitted_chars=captured.get("tts_text_chars"),
                                        overlap_start_ms=overlap,
                                        attenuated_range_ms=attenuated)
            delivery["termination"] = captured["status"]
            owner.controller._add_playback_delivery_fields(delivery, snapshot)
            confirmed = {**captured, "delivery": delivery, "late_delivery": True}
            notified = True
            for output in getattr(runtime, "outputs", ()):
                if (output.get("speech_id") == captured["speech_id"]
                        and output.get("conversation_id") == captured["conversation_id"]):
                    output.update(delivery=dict(delivery), late_delivery=True)
                    break
            if owner.handle is None and owner.generation == captured["output_generation"]:
                owner.record_delivery(confirmed)
            # Reuse the existing delivery event. The controller deliberately
            # omits turn, silence and model scheduling for this old-owner fact.
            async def publish():
                await runtime.emit("speech.completed", confirmed)
                if delivery.get("status") != "unknown":
                    owner._unresolved_stops.pop(captured["speech_id"], None)
            owner.controller._track(asyncio.create_task(publish(), name=f"late-delivery-{captured['speech_id'][:8]}"))

        future.playback_observer = received
        future.add_done_callback(received)

    def _request_unresolved_stops(self, reason):
        """Only a new lifecycle intent may stop an unconfirmed captured owner."""
        if reason not in {"reset", "stopped", "session_closed", "scope_closed", "input_unavailable"}:
            return []
        tasks = []
        for key, original in tuple(getattr(self, "_unresolved_stops", {}).values()):
            # Never resolve a retired remote key via today's player routing:
            # that could turn an old remote outcome into a local fake success.
            owner_ref = getattr(original, "playback_owner", None)
            remote = owner_ref() if owner_ref is not None else None
            if owner_ref is not None:
                if remote is None or remote._closed:
                    continue
                terminal = remote.request_stop_and_snapshot(key)
            else:
                request = getattr(self.player, "request_stop_and_snapshot", None)
                if not callable(request):
                    continue
                terminal = request(key)
            actual = getattr(terminal, "playback_terminal", None)
            observe = getattr(original, "playback_observer", None)
            if actual is not None and observe is not None:
                actual.playback_observer = observe
                actual.add_done_callback(observe)
            tasks.append(terminal)
        return tasks

    def request_cancel_all(self, reason, *, replacement: PlaybackReplacementTicket | None = None):
        """Revoke output now; settle the captured device owners off the input path."""
        items = ([self.handle] if self.handle else []) + list(self._pending)
        active = [h for h in items if h is not None and h is self.handle and not h.task.done() and not h.reason]
        fading = [h for h in self._handles_by_token.values() if self._has_pending_device_tail(h)]
        if reason == "interrupted":
            for h in active:
                self._reserve_interruption_fade(h)
        elif reason != "replaced":
            for h in [*active, *(h for h in fading if h not in active)]:
                self._capture_revoked_delivery(h, reason)
                self._request_hard_playback_stop(h, reason)
                if h not in active:
                    active.append(h)
        self.cancel_all(reason, replacement=replacement, _stop_now=False, _abort_legacy=False)
        unresolved = self._request_unresolved_stops(reason)
        if reason == "interrupted" and not active:
            return next((h.delivery_settlement_task for h in fading
                         if h.delivery_settlement_task is not None), None)

        async def settle():
            for h in active:
                if h.interruption_fade or h.playback_hard_stop_requested.is_set():
                    await self._confirm_playback_stop(h)
                elif h.playback_ticket is not None:
                    if reason == "replaced":
                        continue  # prepare_replace already confirms revocation; fade settles independently.
                    if await self._settle_replacement_ticket(h, abort_reason=reason) is None:
                        await self._confirm_playback_stop(h)
                else:
                    await self._confirm_playback_stop(h)
            if unresolved:
                await asyncio.gather(*unresolved, return_exceptions=True)
            return next((h.snapshot for h in active if h.snapshot is not None), None)

        task = asyncio.create_task(settle(), name=f"output-stop-{reason[:24]}")
        self._cancel_receipts.add(task)
        task.add_done_callback(self._cancel_receipts.discard)
        self.controller._track(task)
        if reason == "interrupted":
            settled = next((h.delivery_settlement_task for h in [*active, *fading]
                            if h.delivery_settlement_task is not None), None)
            return settled  # No running speech owner means no business settlement to join.
        return task

    async def cancel_all_confirmed(self, reason, *, replacement: PlaybackReplacementTicket | None = None):
        """Interruption waits only for local settlement; lifecycle stops retain device receipts."""
        task = self.request_cancel_all(reason, replacement=replacement)
        return await asyncio.shield(task) if task is not None else None

    def cancel(self, speech_id, reason="cancelled", *, _stop_now=True, _abort_legacy=True):
        """Cancel exactly one queued or active speech item.

        Cancelling by ID prevents withdrawal of an old queued candidate from
        invalidating a later response in the same FIFO queue.
        """
        if not isinstance(speech_id, str) or not speech_id:
            return False
        fading = next((h for h in self._handles_by_token.values()
                       if h.speech_id == speech_id and self._has_pending_device_tail(h)), None)
        if fading is not None:
            if reason not in {"interrupted", "replaced"}:
                self._request_hard_playback_stop(fading, reason)
            return True
        window = self._continuation_handle
        if window is not None and window.speech_id == speech_id:
            self._invalidate_revision_window()
            if window.task.done():
                return True
        items = ([self.handle] if self.handle else []) + list(self._pending)
        for h in items:
            if h is None or h.speech_id != speech_id or h.task.done() or h.reason:
                continue
            h.continuation_tail = ""
            h.continuation_tickets.clear()
            h.continuation_signal.set()
            self._capture_revoked_delivery(h, reason)
            h.reason = reason
            abort = getattr(self.player, "abort_replacement", None)
            if h is self.handle and callable(abort) and _abort_legacy:
                abort(reason)
            h.production_ready.set()
            h.playback_ready.set()
            if h is self.handle:
                if self.player and _stop_now:
                    h.snapshot = self.player.stop_and_snapshot(h.workspace.playback_key)
                local_event = "local_playback_stopped" if _stop_now else "local_playback_revoked"
                h.workspace.timings[local_event] = time.monotonic()
                if self.loop and not self.loop.is_closed():
                    self.loop.call_soon_threadsafe(
                        lambda h=h, reason=reason, event=local_event: self.controller._track(asyncio.create_task(
                            self._emit_handle_progress(h, event, reason=reason)
                        ))
                    )
            if reason == "interrupted":
                self._settle_interruption(h)
            h.task.cancel()
            return True
        return False

    def request_cancel(self, speech_id, reason="cancelled"):
        """Revoke one captured speech owner without waiting on the microphone path."""
        items = ([self.handle] if self.handle else []) + list(self._pending) + list(self._handles_by_token.values())
        target = next((h for h in items if h is not None and h.speech_id == speech_id
                       and (not h.task.done() and not h.reason
                            or self._has_pending_device_tail(h))), None)
        was_active = target is not None and target is self.handle
        if was_active:
            self._capture_revoked_delivery(target, reason)
        accepted = self.cancel(speech_id, reason, _stop_now=False, _abort_legacy=False)
        if was_active and accepted:
            if reason == "interrupted":
                self._reserve_interruption_fade(target)
            else:
                self._request_hard_playback_stop(target, reason)
        if reason == "interrupted" and not accepted:
            return target.delivery_settlement_task if target is not None else None

        async def settle():
            if not accepted or target is None:
                return accepted
            if target.interruption_fade or target.playback_hard_stop_requested.is_set():
                await self._confirm_playback_stop(target)
            elif target.playback_ticket is not None:
                if await self._settle_replacement_ticket(target, abort_reason=reason) is None:
                    await self._confirm_playback_stop(target)
            elif was_active:
                await self._confirm_playback_stop(target)
            return accepted

        task = asyncio.create_task(settle(), name=f"speech-stop-{speech_id}")
        self._cancel_receipts.add(task)
        task.add_done_callback(self._cancel_receipts.discard)
        self.controller._track(task)
        if reason == "interrupted":
            return target.delivery_settlement_task if target is not None else None
        return task

    async def cancel_confirmed(self, speech_id, reason="cancelled"):
        """Join one cancellation; an interruption is settled before its decorative tail."""
        task = self.request_cancel(speech_id, reason)
        return await asyncio.shield(task) if task is not None else None

    def _schedule_confirmed_cancel(self, h, reason):
        """Revoke synchronously, then collect the device receipt on the owner loop."""
        accepted = self.cancel(h.speech_id, reason, _stop_now=False, _abort_legacy=False)
        if not accepted or self.loop is None or self.loop.is_closed():
            return accepted
        async def settle():
            if h.interruption_fade or h.playback_hard_stop_requested.is_set():
                await self._confirm_playback_stop(h)
            elif h.playback_ticket is not None:
                if await self._settle_replacement_ticket(h, abort_reason=reason) is None:
                    await self._confirm_playback_stop(h)
            elif h is self.handle:
                await self._confirm_playback_stop(h)
        self.loop.call_soon_threadsafe(lambda: self.controller._track(asyncio.create_task(
            settle(), name=f"speech-cancel-receipt-{h.speech_id[:8]}")))
        return accepted

    @staticmethod
    def _playback_completed_fact(h, snapshot):
        """窗口、调度通知和最终送达共用同一设备输出完成事实。"""
        read = snapshot.get if isinstance(snapshot, dict) else lambda key: getattr(snapshot, key, None)
        direct_samples = int(h.workspace.timings.get("tts_client_output_samples") or 0)
        direct_key = read("playback_key") == h.workspace.playback_key
        return bool(
            not h.reason
            and h.text
            and h.workspace.timings.get("tts_text_sent")
            and (int(h.workspace.timings.get("tts_audio_bytes") or 0) > 0
                 or direct_samples > 0 and direct_key)
            and h.workspace.timings.get("playback_output_complete") is True
            and bool(read("started"))
            and int(read("buffered_ms") or 0) == 0
            and int(read("enqueued_ms") or 0) > 0
            and int(read("output_estimated_ms") or 0) >= int(read("enqueued_ms") or 0)
        )

    def _record_playback_completion(self, h):
        """Publish the device fact before asynchronous stream/telemetry cleanup."""
        snapshot = h.snapshot
        progress = getattr(self.player, "progress", None)
        if snapshot is None and callable(progress):
            snapshot = progress(h.workspace.playback_key)
        if not self._playback_completed_fact(h, snapshot):
            return
        timings = h.workspace.timings
        completed_at = timings.get("playback_output_completed_at")
        if not isinstance(completed_at, (int, float)) or completed_at <= 0:
            completed_at = time.monotonic()
            timings["playback_output_completed_at"] = completed_at
        h.confirmed_playback_end = completed_at
        if (self.handle is h and h.input_activation is not None
                and self.state.current.get("tts_status") != "DEGRADED"):
            self._next_playback_start = None
            self.short_reply_anchor = (h.input_activation, completed_at)
        return completed_at

    async def _notify_playback_completed(self, h):
        """在播放器输出完成时通知 Agent（代理），先于历史结算。"""
        if h.reason or h.workspace.timings.get("playback_completion_notified"):
            return
        completed_at = h.confirmed_playback_end or self._record_playback_completion(h)
        if completed_at is None:
            return
        h.workspace.timings["playback_completion_notified"] = completed_at
        self._open_revision_window(h, completed_at)
        callback = getattr(self.runtime, "playback_completed", None)
        if not callable(callback):
            return
        try:
            result = callback(
                turn_id=h.turn_id,
                speech_id=h.speech_id,
                conversation_id=h.identity[0],
                request_id=h.identity[1],
                output_generation=h.workspace.generation,
                playback_completed_at=completed_at,
                wall_time=time.time(),
            )
            if asyncio.iscoroutine(result):
                await result
        except Exception:
            # The scheduling diagnostic must never turn a successfully played
            # response into a failed speech transaction.
            logger.exception(
                "episode.playback_completion_callback_failed speech_id=%s turn_id=%s",
                h.speech_id, h.turn_id,
            )

    async def _run(self, h):
        h.run_started = True
        # Record completion even if cancellation occurs before the first delta.
        try:
            if not self._valid(h.workspace.token):
                h.reason = h.reason or "scope_closed"
                return
            source_timings = getattr(self.controller, "_turn_timings", {}).get(h.turn_id)
            _refresh_input_timings(h, source_timings)
            await self._play_stream(h.workspace, h.workspace.token, h.stream(),
                                    speech_id=h.speech_id, handle=h)
            await self._notify_playback_completed(h)
            # A host-synthesised zero-PCM Bidi transaction cannot have delivered
            # text. Direct clients intentionally return no PCM to the host and
            # own their device output evidence, so never replay those keys.
            # One host replay avoids making the user repeat a request
            # after a cancelled/non-reusable MiniMax session.  Never retry
            # once any PCM was returned: that could duplicate audible speech.
            if (
                h.tts_backend == "minimax"
                and not getattr(h.tts_client, "direct_playback", False)
                and h.text
                and h.workspace.timings.get("tts_text_sent")
                and h.workspace.timings.get("tts_audio_bytes", 0) == 0
                and self._valid(h.workspace.token)
            ):
                await self.runtime.log(
                    "TTS_EMPTY_AUDIO",
                    identity=h.identity,
                    turn_id=h.turn_id,
                    speech_id=h.speech_id,
                    attempt=1,
                )
                logger.warning(
                    "episode.speech_retry_empty_audio speech_id=%s turn_id=%s",
                    h.speech_id,
                    h.turn_id,
                )
                self._delivery_resolvers[h.speech_id] = DeliveryResolver()
                self.state.clear_current()

                async def replay():
                    yield h.text

                await self._play_stream(h.workspace, h.workspace.token, replay(),
                                        speech_id=h.speech_id, handle=h)
                await self._notify_playback_completed(h)
                if h.workspace.timings.get("tts_text_sent") and h.workspace.timings.get("tts_audio_bytes", 0) == 0:
                    await self.runtime.log(
                        "TTS_EMPTY_AUDIO_RETRY_FAILED",
                        identity=h.identity,
                        turn_id=h.turn_id,
                        speech_id=h.speech_id,
                        attempt=2,
                    )
            if getattr(h.tts_client, "emotion_status", None) == "unsupported":
                h.emotion_applied = getattr(h.tts_client, "applied_emotion", "calm")
                await self.runtime.log("TTS_EMOTION_UNSUPPORTED", identity=h.identity, turn_id=h.turn_id,
                                       speech_id=h.speech_id,
                                       error=getattr(h.tts_client, "emotion_error", None))
            provider_missing = h.tts_client is None and (self.tts is None or hasattr(self.tts, "bind"))
            if self.state.current.get("tts_status") == "DEGRADED" or provider_missing or self.player is None:
                h.reason = "failed"
            # PCM（原始音频采样）队列及设备尾部已经输出完毕。
            # 在交接前冻结播放快照，防止下一代输出覆盖上一句的送达事实。
            if not h.reason and h.snapshot is None and self.player is not None:
                await self._confirm_playback_stop(h)
                h.workspace.timings["playback_snapshot_frozen"] = time.monotonic()
        except asyncio.CancelledError:
            h.reason = h.reason or "stopped"
        except PassiveQuietSuppressed:
            h.reason = "passive_quiet"
        except Exception as exc:
            h.reason = "failed"
            await self.runtime.log("SPEECH_ERROR", identity=h.identity, turn_id=h.turn_id,
                                   speech_id=h.speech_id, error=str(exc)[:300])
        finally:
            # 播放完成后立即结算，已排队的续句无需等待固定宽限期。
            # delivered（已送达文字边界）与 last_completed_speech（最近完成语音）
            # 会在释放旧句柄前保存，迟到的续句仍可剥离已播放前缀。
            # Session ownership is transaction-scoped.  At this point
            # ``self._tts_session`` may already belong to a replacement.
            session = h.tts_session
            await self._before_tts_session_close(h.workspace, session)
            if session is not None and h.reason:
                try:
                    cancel = getattr(session, "cancel", None)
                    if cancel:
                        await asyncio.wait_for(cancel(timeout_seconds=2.0), 2.5)
                    # A successfully cancelled MiniMax Bidi generation is
                    # intentionally not reusable.  Closing it here prevents
                    # a detached socket from being retained by the client.
                    if not getattr(session, "reusable", False):
                        await session.close()
                except Exception:
                    await session.close()
                finally:
                    h.workspace.timings["old_provider_cancelled"] = time.monotonic()
                    await self._emit_handle_progress(h, "old_provider_cancelled", reason=h.reason)
                    if self.handle is h and self._tts_session is session:
                        self._tts_session = None
            if h.playback_ticket is not None and h.playback_result is None:
                result = await self._settle_replacement_ticket(
                    h, abort_reason=h.reason if h.reason and h.reason != "replaced"
                    and not h.interruption_fade else None)
                if result is not None:
                    await self._emit_handle_progress(h, "replacement_transition_completed",
                        replacement_id=result.replacement_id,
                        reason=result.reason,
                        transition_ms=round(result.duration_ms, 2),
                        transition_events_device_time_us=dict(result.events_device_time_us))
            if h.snapshot is None and self.player and not h.playback_outcome_unknown:
                await self._confirm_playback_stop(h)
            if h.delivery_settlement_task is not None:
                record = await asyncio.shield(h.delivery_settlement_task)
                if h.playback_outcome_unknown:
                    self._observe_late_delivery(h, record)
            else:
                if h.playback_outcome_unknown:
                    sent_text = h.text[:max(0, min(len(h.text), h.sent_chars))].strip() or h.text.strip()
                    delivery = {
                        "status": "unknown",
                        "heard_text": "",
                        "uncertain_text": sent_text,
                        "unheard_text": "",
                        "precision": "unknown",
                        "played_ms": getattr(h.snapshot, "output_estimated_ms", 0),
                        "reason": "playback_stop_unconfirmed",
                        "playback_error": h.playback_error,
                    }
                else:
                    attenuated = h.playback_result.attenuated_range_ms if h.playback_result is not None else None
                    if h.interruption_fade and attenuated is None and h.interruption_fade_start_ms is not None:
                        read = h.snapshot.get if isinstance(h.snapshot, dict) else lambda key, default=0: getattr(h.snapshot, key, default)
                        attenuated = (h.interruption_fade_start_ms, int(read("output_estimated_ms", 0) or 0))
                    delivery = self._delivery_resolvers[h.speech_id].resolve(
                        h.snapshot or {"started": False}, h.text, submitted_chars=h.sent_chars,
                        overlap_start_ms=h.overlap_start_ms,
                        attenuated_range_ms=attenuated)
                await self._settle_output(h, delivery)

    async def _settle_output(self, h, delivery):
        """Publish one frozen business completion through the original ledger event."""
        was_active = self.handle is h
        delivery["termination"] = h.reason or "completed"
        if h.reason == 'interrupted':
            delivery.update(opening_position_ms=h.workspace.timings.get('opening_position_ms'),
                            opening_position_precision=h.workspace.timings.get('opening_position_precision', 'unknown'),
                            stop_position_ms=h.workspace.timings.get('stop_position_ms'))
        snapshot = h.revoked_snapshot if h.reason == "interrupted" else h.snapshot
        if snapshot:
            self.controller._add_playback_delivery_fields(delivery, snapshot)
        playback_complete = self._playback_completed_fact(h, snapshot)
        if playback_complete:
            provider_status = str(delivery.get("status") or "none")
            delivery.update({
                "status": "full",
                "termination": "completed",
                "heard_text": h.text,
                "uncertain_text": "",
                "unheard_text": "",
                "precision": "playback_complete",
                "reason": "completed_playback_authoritative",
            })
            if provider_status != "full":
                diagnostic = self._delivery_resolvers[h.speech_id].diagnostics
                logger.info(
                    "delivery.reconciled speech_id=%s provider_status=%s final_status=full "
                    "reason=completed_playback_authoritative played_ms=%s enqueued_ms=%s "
                    "provider_span_count=%s provider_min_ms=%s provider_max_ms=%s",
                    h.speech_id, provider_status,
                    getattr(snapshot, "output_estimated_ms", None),
                    getattr(snapshot, "enqueued_ms", None),
                    diagnostic["provider_span_count"], diagnostic["provider_min_ms"],
                    diagnostic["provider_max_ms"],
                )
                await self.runtime.log(
                    "DELIVERY_RECONCILED", identity=h.identity, turn_id=h.turn_id,
                    speech_id=h.speech_id, provider_status=provider_status,
                    final_status="full", reason="completed_playback_authoritative",
                    played_ms=getattr(snapshot, "output_estimated_ms", None),
                    enqueued_ms=getattr(snapshot, "enqueued_ms", None), **diagnostic,
                )
        if h.reason == "passive_quiet" and h.finished and h.envelope_validated:
            heard = str(delivery.get("heard_text") or "")
            self.runtime.defer_speech(h.speech_id, h.text[len(heard):], heard_text=heard)
        source_timings = getattr(self.controller, "_turn_timings", {}).get(h.turn_id)
        _refresh_input_timings(h, source_timings)
        timings = h.workspace.timings
        # Output completion is the final boundary for a speech-bearing
        # turn.  The Episode controller may have recorded an earlier
        # provisional completion when it committed the input, so update
        # the shared timestamp before emitting the settled record.
        self._measure_first_playback(h, settled=True)
        completed_at = time.monotonic()
        timings["completed"] = completed_at
        if isinstance(source_timings, dict) and h.request_metadata.get("user_response", True):
            source_timings["completed"] = completed_at
        input_finished_at = self.runtime.input_finished_at.get(h.turn_id)
        input_to_playback = None
        if h.request_metadata.get("user_response", True):
            input_to_playback = request_audit.interval(input_finished_at, timings.get("playback"))
        def elapsed(a, b):
            return request_audit.interval(timings.get(a), timings.get(b))
        def since_turn(key):
            return request_audit.interval(timings.get("turn_started"), timings.get(key))
        turn_latency = {
            "turn_id": h.turn_id,
            "input_id": h.turn_id,
            "speech_id": h.speech_id,
            "asr_first_text_ms": since_turn("asr_first_text"),
            "speech_end_confirmation_ms": elapsed("last_speech", "endpoint_accepted"),
            "asr_final_ms": since_turn("asr_final"),
            "finalized_ms": since_turn("commit"),
            "llm_first_token_ms": since_turn("first_token"),
            "speak_requested_ms": since_turn("speak_requested"),
            "tts_first_audio_ms": since_turn("first_audio"),
            "player_first_pcm_submitted_ms": since_turn("first_pcm_submitted"),
            "refinement_ms": timings.get("paraformer_refine_ms", timings.get("sensevoice_refine_ms")),
            "prewarm_status": timings.get("tts_prewarm_status"),
            "prewarm_used": bool(timings.get("tts_prewarm_used")),
            "replacement_count": int(timings.get("replacement_count", 0) or 0),
            "llm_request_to_first_speech_text_ms": timings.get("llm_request_to_first_speech_text_ms"),
            "first_speech_text_to_json_finish_ms": timings.get("first_speech_text_to_json_finish_ms"),
            "speech_started_before_envelope_commit": bool(timings.get("speech_started_before_envelope_commit")),
            "partial_speech_protocol_error": bool(timings.get("partial_speech_protocol_error")),
            "partial_speech_tool_recovery": bool(timings.get("partial_speech_tool_recovery")),
        }
        # The input workspace may already be retired when playback ends.
        # Start from the controller's finalized-turn snapshot so the
        # output-owned record still contains one complete latency view.
        settled_latency = {
            "wake_detection_ms": None,
            "asr_first_text_ms": since_turn("asr_first_text"),
            "speech_end_to_playback_ms": elapsed("last_speech", "playback"),
            "first_segment_ms": since_turn("first_segment"),
            "smart_turn_ms": timings.get("smart_turn_ms"),
            "sensevoice_refine_ms": timings.get("paraformer_refine_ms", timings.get("sensevoice_refine_ms")),
        }
        settled_latency.update({
            "speaker_wait_ms": elapsed("turn_started", "speaker_admitted"),
            "speaker_inference_ms": elapsed("speaker_inference_started", "speaker_inference_completed"),
            "wake_to_cue_first_pcm_ms": elapsed("wake_detected", "wake_cue_first_pcm"),  # 命中到提示音首帧。
            "wake_to_llm_request_ms": elapsed("wake_detected", "llm_request"),  # 命中到模型请求。
            "wake_to_asr_ready_ms": elapsed("wake_detected", "wake_asr_ready"),  # 命中到识别服务就绪。
            "wake_to_buffer_drained_ms": elapsed("wake_detected", "wake_buffer_drained"),  # 命中到缓存回放完成。
            "wake_to_tts_prewarm_ms": elapsed("wake_detected", "tts_prewarm_requested"),  # 命中到合成预热请求。
            "wake_to_confirmation_first_pcm_ms": elapsed("wake_detected", "first_pcm_submitted"),  # 命中到确认语首帧。
            "llm_first_token_ms": elapsed("llm_request", "first_token"),
            "llm_request_to_first_tts_text_ms": elapsed("llm_request", "first_tts_text"),
            "tts_text_to_first_audio_ms": elapsed("first_tts_text", "first_audio"),
            "first_audio_to_playback_ms": elapsed("first_audio", "playback"),
            "input_end_to_playback_ms": input_to_playback,
            "asr_final_to_commit_ms": elapsed("asr_final", "commit"),
            "speech_end_confirmation_ms": elapsed("last_speech", "endpoint_accepted"),
            "refine_to_redecision_ms": elapsed("refinement_completed", "refinement_redecision_started"),
            "tts_prewarm_requested_ms": since_turn("tts_prewarm_requested"),
            "speech_end_to_first_pcm_ms": elapsed("last_speech", "first_pcm_submitted"),
            "first_pcm_to_player_submit_ms": elapsed("first_audio", "first_pcm_submitted"),
            "agent_request_to_speak_ms": elapsed("llm_request", "speak_requested"),
            "refine_duration_ms": timings.get("paraformer_refine_ms", timings.get("sensevoice_refine_ms")),
            "tts_prewarm_ready_ms": elapsed("tts_prewarm_requested", "tts_prewarm_ready"),
            "tts_checkout_ms": elapsed("tts_prewarm_requested", "tts_prewarm_checkout"),
            "tts_cold_start_ms": elapsed("tts_session_start", "tts_session_ready")
            if not timings.get("tts_prewarm_used") else None,
            "replacement_count": int(timings.get("replacement_count", 0) or 0),
            "llm_request_to_first_speech_text_ms": timings.get("llm_request_to_first_speech_text_ms"),
            "llm_request_to_speak_queued_ms": (
                elapsed("llm_request", "speak_queued") if "speak_queued" in timings else None
            ),
            "first_speech_text_to_json_finish_ms": timings.get("first_speech_text_to_json_finish_ms"),
            "speech_started_before_envelope_commit": bool(timings.get("speech_started_before_envelope_commit")),
            "partial_speech_protocol_error": bool(timings.get("partial_speech_protocol_error")),
            "partial_speech_tool_recovery": bool(timings.get("partial_speech_tool_recovery")),
            "turn_total_ms": since_turn("completed"),
        })
        record = {**h.request_metadata, "speech_id": h.speech_id, "conversation_id": h.identity[0],
                   "request_id": h.identity[1], "trace_id": h.identity[1],
                   # Compatibility aliases are correlation-only; no
                   # semantic version participates in delivery.
                   "episode_id": h.identity[0], "agent_step_id": h.identity[1],
                   "input_id": h.turn_id,
                   "turn_id": h.turn_id, "output_generation": h.workspace.generation, "text": h.text,
                   "kind": h.kind, "queued_at": h.queued_at,
                   "occurred_at": h.playback_occurred_at,
                   "envelope_validated": h.envelope_validated,
                  "emotion_requested": h.emotion_requested, "emotion_applied": h.emotion_applied,
                  "emotion_transport": getattr(h.tts_client, "emotion_transport", "voice_setting"),
                  "emotion_status": getattr(h.tts_client, "emotion_status", "applied"),
                  "provider": h.tts_backend,
                   "status": h.reason or "completed", "delivery": delivery,
                   # How much of ``text`` the provider actually received.
                   # A replacement or a barge-in can stop a transaction
                   # before the whole answer was synthesised, and the
                   # delivery frontier must never claim that audio.
                   "tts_text_chars": int(getattr(h, "sent_chars", len(h.text)) or 0),
                   "turn_latency": turn_latency,
                    "latency": {**settled_latency,
                                 "queue_to_playback_ms": request_audit.interval(h.queued_at, timings.get("playback"))}}
        request_audit.write_record("speech_metrics", **h.request_metadata,
            conversation_id=h.identity[0], request_id=h.identity[1], turn_id=h.turn_id,
            speech_id=h.speech_id, status=record["status"], latency=record["latency"],
            milestones={key: value for key, value in timings.items() if type(value) in {int, float, bool}})
        if h.revision_source_turn_id is not None:
            record["revision_source_turn_id"] = h.revision_source_turn_id  # 最近修订来源轮次。
            record["revision_request_id"] = h.revision_request_id  # 最近修订来源请求。
        completed_speech = {
            "speech_id": h.speech_id,
            "conversation_id": h.identity[0],
            "turn_id": h.turn_id,
            "output_generation": h.workspace.generation,
            "text": h.text,
            "heard_text": str(delivery.get("heard_text") or ""),
            "delivery_status": delivery.get("status"),
            "termination": delivery.get("termination"),
            "status": record["status"],
        }
        if (self.last_completed_speech is None or h.workspace.generation >=
                self.last_completed_speech.get("output_generation", -1)):
            self.last_completed_speech = completed_speech
        self.record_delivery(record)
        logger.info(
            "episode.speech_final speech_id=%s conversation_id=%s request_id=%s turn_id=%s "
            "status=%s delivery=%s tts_text_sent=%s tts_audio_bytes=%s playback_started=%s "
            "text_chars=%s heard_chars=%s uncertain_chars=%s unheard_chars=%s termination=%s precision=%s",
            h.speech_id, h.identity[0], h.identity[1], h.turn_id,
            record["status"], delivery.get("status"), timings.get("tts_text_sent"),
            timings.get("tts_audio_bytes"), h.workspace.playback_started,
            len(h.text), len(str(delivery.get("heard_text") or "")),
            len(str(delivery.get("uncertain_text") or "")), len(str(delivery.get("unheard_text") or "")),
            delivery.get("termination"), delivery.get("precision"),
        )
        self._settling_speech_ids.add(h.speech_id)
        logger.info(
            "speech.settling_started speech_id=%s turn_id=%s",
            h.speech_id, h.turn_id,
        )
        if self.handle is h:
            self.handle = None
        source_timings = getattr(self.controller, "_turn_timings", {}).get(h.turn_id)
        if (isinstance(source_timings, dict) and h.workspace.generation == self.generation
                and h.request_metadata.get("user_response", True)):
            source_timings.update(h.workspace.timings)
        try:
            await self.runtime.output_completed(record)
            h.delivery_committed = True
            await self.runtime.log(
                "SPEECH_SETTLING_STARTED", identity=h.identity, turn_id=h.turn_id,
                speech_id=h.speech_id,
            )
            if h.playback_outcome_unknown and h.reason != "interrupted":
                self._observe_late_delivery(h, record)
        finally:
            self._settling_speech_ids.discard(h.speech_id)
            settled = getattr(self.runtime, "output_transaction_settled", None)
            if callable(settled):
                try:
                    result = settled(record)
                    if asyncio.iscoroutine(result):
                        await result
                except Exception:
                    logger.exception(
                        "episode.output_settlement_callback_failed speech_id=%s turn_id=%s",
                        h.speech_id, h.turn_id,
                    )
            logger.info(
                "speech.settling_finished speech_id=%s turn_id=%s",
                h.speech_id, h.turn_id,
            )
            await self.runtime.log(
                "SPEECH_SETTLING_FINISHED", identity=h.identity, turn_id=h.turn_id,
                speech_id=h.speech_id,
            )
        # A verified same-prefix extension is intentionally held while
        # this generation drains.  Activate it only after the old player
        # key has been settled, so its normal ``allow`` call cannot clear
        # audible PCM from the preceding response.
        if was_active and not h.reason and not self._playback_hold:
            self.release_held()
        self._schedule_continuation(h)
        return record

    async def close(self):
        self._capabilities_closed = True
        if self._capability_task is not None:
            self._capability_task.cancel()
            await asyncio.gather(self._capability_task, return_exceptions=True)
        self._playback_hold = False
        self._playback_release.set()
        await self.cancel_all_confirmed("stopped")
        self.refresh_speech_controls("session_closed")
        if self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)
        if self._tts_session:
            await self._tts_session.close()
            self._tts_session = None
