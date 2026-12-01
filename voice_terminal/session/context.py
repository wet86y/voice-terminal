"""Semantic, model-facing projection of the session ledger."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import json
from typing import Any

from .ledger import SessionLedger
from .context_frames import ContextFrame, ContextLane


CURRENT_USER_INPUT_TYPE = "current_user_input"
VOICE_REQUEST_CONTEXT_TYPE = "voice_request_context"
SPEECH_QUEUE_TASK_KIND = "speech_queue_task"  # 本次语音队列决策任务。
OUTPUT_CONSTRAINT_KIND = "output_constraint"
REQUEST_SYSTEM_CONTEXT_KINDS = frozenset({
    "speech_controls",  # speech_controls（当前语音调节能力说明）；参数事实在运行快照中独立提供。
    "minor_protocol_feedback",
    "immediate_recovery",
    "deferred_recovery",
    "floating_display",  # 本次请求的正式悬浮展示能力和简短回执。
    "reasoning_mode",  # reasoning_mode（本次推理模式提示）：与冻结的接口推理强度一致。
    "pending_tools",
    "final_silence",
    "kws_wake",  # kws_wake（唤醒确认）：保留本次场景类型。
    "secondary_mailbox",  # 二等信箱专用评估提示。
    "secondary_update",  # 本次请求携带的最新进度来源。
    "continuity_document",  # 会话衔接背景，不能覆盖最新用户表达。
    "scheduled_wake",  # 用户先前设置的定时唤醒事件。
    "instruction_candidates",
    "system_context",
})
SPEECH_QUEUE_TASK = ('【本次任务】本轮有用户更新时，从本轮交流材料或runtime.user_request_reference所指的交流记录确定要处理的请求；无引用时使用交流历史最新用户表达；'
    '观察历史提供证据，不代表用户刚提出的请求。不同用户轮次再次明确要求设点、移除或召回时，'
    '重新处理本轮请求，旧工具回执不表示本轮已执行；同轮转写更新仍按队列合同避免重复。'
    '贯通两类证据判断所问时点，按固定队列合同选择语音状态，并独立决定动作、观察发现和本次展示。')
FINAL_OUTPUT_CONSTRAINT = (
    "输出约束：最终 output_text 必须且只能是一个符合 voice_decision_v06 的完整 JSON 对象。"
    "首个非空白字符必须是 {，末个非空白字符必须是 }。禁止输出解释、道歉、开场白、"
    "Markdown、代码围栏或 JSON 之外的任何文字。"
)


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def wrap_current_user_input(content: str) -> str:
    """Wrap volatile user text without changing any of its content."""

    return _canonical_json({
        "type": CURRENT_USER_INPUT_TYPE,
        "version": 1,
        "content": content,
    })


def consolidate_request_tail(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Separate request facts, then place the native snapshot beside the task."""

    prefix: list[dict[str, str]] = []
    current_users: list[dict[str, Any]] = []
    system_frames: list[dict[str, str]] = []
    image_frames = []  # image_frames（独立截屏结果）。
    snapshot: dict[str, Any] | None = None
    tail_started = False
    for raw in messages:
        frame = dict(raw)
        lane = ContextFrame.lane_of(frame)
        if lane != ContextLane.REQUEST_TAIL:
            if tail_started:
                raise RuntimeError("non-tail frame cannot follow request tail")
            prefix.append(frame)
            continue
        tail_started = True
        role = str(frame.get("role") or "")
        kind = ContextFrame.kind_of(frame)
        if role == "user" and kind in {"screen_capture", "observation"}:
            image_frames.append(frame)
            continue
        content = str(frame.get("content") or "")
        if role == "user":
            if system_frames or snapshot is not None:
                raise RuntimeError("current user input must precede request system context")
            current_users.append(frame)
            continue
        if role != "system":
            raise RuntimeError("request tail supports only user and system frames")
        if kind in {VOICE_REQUEST_CONTEXT_TYPE, SPEECH_QUEUE_TASK_KIND, OUTPUT_CONSTRAINT_KIND}:
            raise RuntimeError("request tail was already consolidated")
        if kind == "runtime_state":
            if snapshot is not None:
                raise RuntimeError("request tail may contain only one runtime snapshot")
            # runtime_state（运行状态）是完整 JSON（结构化数据），不再作为字符串嵌套。
            try:
                snapshot = json.loads(content.removeprefix("当前轮运行状态："))
            except (TypeError, ValueError) as exc:
                raise RuntimeError("runtime snapshot must be valid JSON") from exc
            if not isinstance(snapshot, dict):
                raise RuntimeError("runtime snapshot must be an object")
        else:
            system_frames.append(ContextFrame.make(
                ContextLane.REQUEST_TAIL, "system", content,
                context_kind=kind if kind in REQUEST_SYSTEM_CONTEXT_KINDS else "system_context",
            ))
    if len(current_users) > 1:
        raise RuntimeError("request tail may contain at most one current user input")

    result = list(prefix)
    if current_users:
        current = current_users[0]
        result.append(ContextFrame.make(
            ContextLane.REQUEST_TAIL,
            "user",
            wrap_current_user_input(str(current.get("content") or "")),
            context_kind=CURRENT_USER_INPUT_TYPE,
        ))
    # 两类本轮图片材料分别排列；来源标签保留在模型实际可见正文中。
    result.extend(frame for frame in image_frames if ContextFrame.kind_of(frame) == 'screen_capture')
    result.extend(frame for frame in image_frames if ContextFrame.kind_of(frame) == 'observation')
    result.extend(system_frames)
    result.append(ContextFrame.make(
        ContextLane.REQUEST_TAIL,
        "system",
        _canonical_json({
            "type": VOICE_REQUEST_CONTEXT_TYPE,
            "version": 2,  # 第2版输入封装；输出协议仍为 voice_decision_v06（语音决策结构）。
            **(snapshot or {}),
        }),
        context_kind=VOICE_REQUEST_CONTEXT_TYPE,
    ))
    result.append(ContextFrame.make(
        ContextLane.REQUEST_TAIL, "system", SPEECH_QUEUE_TASK,
        context_kind=SPEECH_QUEUE_TASK_KIND,
    ))
    result.append(ContextFrame.make(
        ContextLane.REQUEST_TAIL,
        "system",
        FINAL_OUTPUT_CONSTRAINT,
        context_kind=OUTPUT_CONSTRAINT_KIND,
    ))
    return result


@dataclass(frozen=True)
class CurrentInput:
    text: str = ""
    finalized: bool = False
    user_speaking: bool | None = None
    recent_events: tuple[str, ...] = field(default_factory=tuple)
    # ``text`` remains the backwards-compatible primary transcript field.
    # These explicit fields let the Agent distinguish the fast Paraformer
    # commit from a later SenseVoice supplement without exposing runtime IDs.
    primary_transcript: str = ""
    refined_transcript: str = ""
    refinement_available: bool = False
    # Final and refined transcripts are revisions of this same user turn.
    # The dictionaries intentionally contain semantic transcript evidence
    # only; runtime correlation IDs remain local.
    transcript_updates: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    # Internal correlation only.  It is deliberately never rendered into a
    # model-facing message, but lets the projector avoid duplicating a turn
    # that the controller has already committed to the ledger.
    turn_id: str = ""
    speaker_summary: dict[str, Any] = field(default_factory=dict)  # 同轮声纹摘要，不拼入用户原话。


class LLMContextProjector:
    """Expose semantic facts only; runtime IDs and playback state never cross."""

    @staticmethod
    def _refinement_cues(value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            return []
        cues = []
        for segment in value[:32]:
            if not isinstance(segment, dict):
                continue
            emotion = segment.get("emotion")
            emotion = emotion if isinstance(emotion, str) and emotion not in {"", "unknown"} else None
            raw_events = segment.get("events")
            events = (
                [item for item in raw_events[:8]
                 if isinstance(item, str) and item and item != "Speech"]
                if isinstance(raw_events, list) else []
            )
            if not emotion and not events:
                continue
            cue: dict[str, Any] = {}
            for key in ("start_ms", "end_ms"):
                boundary = segment.get(key)
                if type(boundary) is int and boundary >= 0:
                    cue[key] = boundary
            if emotion:
                cue["emotion"] = emotion[:32]
            if events:
                cue["events"] = [item[:32] for item in events]
            cues.append(cue)
        return cues

    @staticmethod
    def current_session_time() -> str:
        """Render wall-clock time as a conversational fact, never an epoch value.

        The Agent needs a human-interpretable time for requests such as
        "今天几点" or "明天", whereas request timing, scheduler timestamps and
        provider latency are operational data.  Keep those two concerns apart.
        ``astimezone`` deliberately uses the host's configured local zone: the
        voice terminal and its user therefore share the same calendar day.
        """

        now = datetime.now().astimezone()
        weekdays = "一二三四五六日"
        offset = now.strftime("%z")
        offset = f"UTC{offset[:3]}:{offset[3:]}" if len(offset) == 5 else "本地时区"
        zone = now.tzname() or "本地时区"
        return (
            f"当前会话时间：{now:%Y年%m月%d日 %H:%M:%S}，"
            f"星期{weekdays[now.weekday()]}，{zone}（{offset}）。"
        )

    @staticmethod
    def runtime_tail(
        *, current: CurrentInput, speak_state: dict[str, Any],
        calendar_epoch: str | None = None, shadow: dict[str, Any] | None = None,
        tool_availability: dict[str, str] | None = None,
        voice_emotion: str | None = None, secondary_items: list[dict] | None = None,
        listening_request: dict | None = None,
        speech_controls: dict[str, str | float] | None = None,
        reference_materials: dict[str, Any] | None = None,
        approvals: dict[str, Any] | None = None,
        screen_companion: dict[str, Any] | None = None,
        pending_context: list[str] | None = None,
        user_reference: dict[str, Any] | None = None,
    ) -> str:
        """Create the only volatile model context block for one request."""

        now = datetime.now().astimezone()
        speech = dict(speak_state)
        parts = speech.pop("text_parts", {})
        if isinstance(parts, dict):
            # 本地仍保留四段权威边界，模型直接读取完整锁定文本和可改文本。
            speech["locked_text"] = "".join(
                str(parts.get(key) or "")
                for key in ("committed_prefix", "current_clause", "prefetched_clause")
            )
            speech["editable_text"] = str(parts.get("revisable_tail") or "")
        payload: dict[str, Any] = {
            "runtime": {
                "clock": {"local_time": now.isoformat(timespec="milliseconds"), "precision": "millisecond"},
                "user_update_this_request": any(event in current.recent_events for event in
                    ('USER_INPUT_TEXT', 'USER_INPUT_FINALIZED', 'USER_INPUT_REFINED', 'USER_SPEECH_ENDED')),
            },
            "speech": speech,
        }
        if pending_context:
            payload["runtime"]["pending_context"] = list(pending_context)
        if user_reference:
            payload['runtime']['user_request_reference'] = user_reference
        if approvals is not None:
            payload["approvals"] = approvals
        if reference_materials is not None:
            payload["reference_materials"] = reference_materials  # 被动摘要资料，只在请求尾部携带。
        if speech_controls:
            # speech_controls（当前会话有效语音参数）：仅含非默认值，播放空闲时也保留。
            payload["runtime"]["speech_controls"] = dict(speech_controls)
        if tool_availability is not None:
            payload["tool_availability"] = dict(tool_availability)
        if screen_companion is not None:
            # screen_companion（本轮陪伴状态）只在请求尾部更新，不累计进模型历史。
            payload['runtime']['screen_companion'] = {key: screen_companion[key] for key in
                ('enabled', 'requested', 'state', 'cycle_id', 'device_id', 'pause_reason', 'error', 'attention_points', 'window', 'region', 'monitor_id') if key in screen_companion}
            if 'attention_points' in screen_companion:
                payload['runtime']['screen_companion']['attention_points'] = [
                    {key: value for key, value in point.items() if key != 'reference'}
                    for point in screen_companion['attention_points']]
        if calendar_epoch:
            payload["runtime"]["calendar_epoch"] = calendar_epoch
        if voice_emotion:
            payload["runtime"]["voice_emotion"] = voice_emotion  # 语音情绪背景标签。
        if current.speaker_summary:
            payload["runtime"]["speaker_summary"] = current.speaker_summary
        if secondary_items:
            if shadow and shadow.get("activity_observation"):
                # DSH's five-slot snapshot stays readable after consumption.
                # Its pending events only announce a change, avoiding a second body.
                secondary_items = [
                    {**row, "payload": {"text": "DSH 当前进度有更新，参见 shadow.activity_observation。"}}
                    if row.get("kind") == "shadow_progress" and row.get("source") in {"agent", "observer"}
                    else row for row in secondary_items
                ]
            payload["runtime"]["secondary_items"] = secondary_items  # 本次冻结的通用二等条目。
        if listening_request is not None:
            payload["runtime"]["listening_request"] = dict(listening_request)  # 持续倾听余额及已注入状态。
        if shadow is not None:
            payload["shadow"] = {
                "available": bool(shadow.get("available")),
                "active": bool(shadow.get("active")),
                "user_input_required": bool(shadow.get("user_input_required")),
            }
            information = shadow.get("information")
            if isinstance(information, dict) and str(information.get("text") or "").strip():
                payload["shadow"]["information"] = {
                    "text": str(information.get("text") or "")[:2000],
                    "source": str(information.get("source") or "agent"),
                }
            observation = shadow.get("activity_observation")
            if observation:
                payload["shadow"]["activity_observation"] = observation
        if current.finalized:
            payload["runtime"]["input_status"] = "finalized"
        elif current.user_speaking is True:
            payload["runtime"]["input_status"] = "speaking"
        available = []
        for update in current.transcript_updates:
            if not isinstance(update, dict) or not str(update.get("text") or "").strip():
                continue
            item = {
                key: update[key]
                for key in ("kind", "source", "text", "revision", "streamed_text")
                if key in update
            }
            if update.get("kind") == "refinement" and "USER_INPUT_REFINED" in current.recent_events:
                cues = LLMContextProjector._refinement_cues(update.get("audio_cues"))
                if cues:
                    item["audio_cues"] = cues
            available.append(item)
        triggered_by: list[str] = []
        if "USER_INPUT_FINALIZED" in current.recent_events:
            triggered_by.append("asr_final")
        if "USER_INPUT_REFINED" in current.recent_events:
            triggered_by.append("refinement")
        if available:
            payload["runtime"]["transcript_updates"] = {
                "same_user_turn": True,
                "available": available,
                "triggered_by": triggered_by,
            }
        return "当前轮运行状态：" + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    def project(self, ledger: SessionLedger, current: CurrentInput) -> list[dict[str, Any]]:
        primary = (current.primary_transcript or current.text or "").strip()
        messages = ledger.model_context_messages()
        committed = bool(current.turn_id) and ledger.has_input(current.turn_id)
        # Finalization commits the durable user entry before the asynchronous
        # Agent runner renders its context.  Do not append the same turn a
        # second time here.  Identity is required: text de-duplication would
        # incorrectly erase a user who repeats an earlier utterance.
        if primary and not committed:
            # An uncommitted ASR candidate is current-request material. Once
            # finalized it enters the ledger and becomes an append-only frame.
            updates = list(current.transcript_updates)
            if updates:
                transcript = {
                    str(update.get("kind")): str(update.get("text") or "").strip()
                    for update in updates
                    if isinstance(update, dict)
                    and update.get("kind") in {"asr_final", "refinement"}
                    and str(update.get("text") or "").strip()
                }
                content = "本轮用户识别材料：" + json.dumps(
                    transcript, ensure_ascii=False, separators=(",", ":"),
                )
            else:
                content = primary
            messages.append(ContextFrame.make(
                ContextLane.REQUEST_TAIL, "user", content,
                context_kind=CURRENT_USER_INPUT_TYPE,
            ))
        return messages
