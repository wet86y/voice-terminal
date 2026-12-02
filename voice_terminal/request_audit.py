"""请求诊断：只记录关联标识、计数和时钟，不保存正文、图片或凭据。"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import logging
import math
import os
import time
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING:
    from .core.response_latency import ResponseTrigger

logger = logging.getLogger("voice_terminal.request_audit")
_current: ContextVar[RequestAudit | None] = ContextVar("request_audit", default=None)
_attempt: ContextVar[ModelAttempt | None] = ContextVar("model_attempt_audit", default=None)

FIELD_LABELS = {
    "record_type": "记录类型", "version": "记录版本", "at": "墙钟时间戳秒",
    "at_monotonic": "本机单调时钟秒", "pid": "进程编号",
    "contains_conversation_content": "是否包含交互正文", "conversation_id": "逻辑会话编号",
    "request_id": "逻辑请求编号", "request_attempt_id": "本次派发编号",
    "provider_attempt_id": "供应方实际调用编号", "source_request_id": "来源逻辑请求编号",
    "turn_id": "来源输入轮次", "response_scope": "响应归属", "user_response": "是否属于用户回复",
    "events": "触发事件", "prompt_kind": "请求场景", "provider": "供应方",
    "model": "模型名称", "transport": "接口协议", "cycle_ids": "涉及的观察周期编号",
    "epoch": "来源上下文代次", "through_seq": "冻结历史水位", "status": "结束状态",
    "error_type": "异常类型", "http_status": "供应方网络状态码",
    "usage": "官方用量", "usage_status": "官方用量完整性", "input_tokens": "输入令牌总量",
    "cached_tokens": "缓存命中输入令牌", "cache_miss_tokens": "缓存未命中输入令牌",
    "output_tokens": "输出令牌总量（包含推理）", "reasoning_tokens": "输出中的推理令牌（不重复计费）",
    "total_tokens": "输入输出令牌总量", "derived_fields": "由官方字段推导的指标",
    "phases": "分阶段累计耗时", "milestones": "单调时钟关键时点", "counters": "请求累计计数",
    "elapsed_ms": "耗时毫秒", "count": "次数", "failed": "失败次数",
    "max_ms": "最大单次耗时毫秒", "started": "开始单调时钟秒", "finished": "完成单调时钟秒",
    "request_started": "本次准备开始", "dispatch": "调度派发时刻", "model_started": "实际模型调用开始",
    "context_ready": "请求上下文已装配", "assembly_ms": "派发到装配完成毫秒",
    "first_token": "模型首个令牌", "first_content": "模型首段输出正文",
    "http_accepted": "收到模型响应头", "completed": "本次准备和推理结束",
    "scheduler_wait_ms": "派发前调度等待毫秒", "first_token_ms": "实际调用到模型首令牌毫秒",
    "first_content_ms": "实际调用到模型首正文毫秒", "model_ms": "实际模型调用完整耗时毫秒",
    "request_total_ms": "本次准备和推理总耗时毫秒", "phase_status": "阶段结束状态",
    "observation_freeze": "观察就绪版本选择", "image_projection": "就绪图片传输形式投影",
    "image_upload": "图片实际上传（累计，各并发任务可能重叠）",
    "image_upload_wait": "图片上传并发槽等待（累计）", "context_build": "干净上下文构建",
    "context_capture": "请求上下文审计捕获（旧版同步阶段）",
    "context_audit_enqueue": "固定本次上下文并入队后台留档",
    "assembly_trace_publish": "请求发出前的控制诊断与状态快照发布（累计）", "context_publish": "上下文通知发布",
    "heartbeat_scheduled": "本次派发前最近心跳的预定时刻", "heartbeat_delivered": "最近心跳被处理时刻",
    "heartbeat_delay_ms": "最近心跳从预定到处理毫秒", "heartbeat_sequence": "最近心跳序号",
    "image_references": "本次图片引用总数", "image_upload_attempts": "实际图片上传尝试数",
    "image_upload_successes": "实际图片上传成功数", "image_upload_bytes": "尝试上传图片原件字节数",
    "model_attempts": "实际模型调用次数", "pending_secondary": "待消费二等信箱条目数",
    "field_labels": "字段中文说明", "value_labels": "枚举中文说明",
    "bytes": "材料字节数", "images": "图片数量", "sequence": "确认帧序号",
    "major_through": "重大变化确认水位", "consumed_through": "模型已消费水位",
    "received_through": "原件已接收水位", "device_id": "观察设备编号",
    "selection_reasons": "上游筛帧原因", "frame_count": "代表帧数量",
    "capture_from": "最早采集时间戳秒", "capture_to": "最晚采集时间戳秒",
    "request_sent": "是否已发起供应方网络调用", "context": "本次模型上下文计量",
    "context_token_estimate": "同代次最近就绪的软预算（官方用量优先，非本次预检）",
    "image_count": "图片内容块数量", "wire_bytes": "请求正文字节数",
    "lane_text_chars": "各层实际文本字符数", "history_text_chars": "历史实际文本字符数",
    "interaction": "用户和助手交互正文", "observation": "观察说明正文", "system": "系统语义事实",
    "history": "累计历史", "summary": "历史摘要", "static_instructions": "固定顶层指令",
    "request_tail": "当前新增参数及底部约束", "speech_id": "播报事务编号", "latency": "分阶段延迟毫秒",
    "submission_id": "本次合成提交编号", "unicode_chars": "原文字符数", "han_chars": "汉字数量",
    "billing_characters_estimate": "计费字符估算（不是官方扣费回执）",
    "input_end_to_playback_ms": "用户输入结束到首播报毫秒（只适用于用户回复）",
    "llm_first_token_ms": "模型请求到模型首令牌毫秒",
    "llm_request_to_first_tts_text_ms": "模型请求到首合成文字毫秒",
    "tts_text_to_first_audio_ms": "首合成文字到合成首音毫秒",
    "queue_to_playback_ms": "本次播报排队到首播放毫秒",
    "first_audio_to_playback_ms": "合成首音到播放毫秒",
    "speech_end_to_first_pcm_ms": "用户实际发声结束到播放器首帧毫秒",
    "tts_checkout_ms": "预热请求到实例领取毫秒（包含等待模型的时间）",
    "start": "采集段起始帧次数", "cut": "上游确认切换帧次数",
    "mark": "上游变化积分代表帧次数", "floor": "上游保底代表帧次数", "other": "其他选择原因次数",
}
VALUE_LABELS = {
    "user": "用户请求", "observation": "主动屏幕观察", "system_check": "系统检查",
    "background": "其他后台结果", "wake": "关键词唤醒", "compaction": "后台上下文压缩",
    "complete": "用量完整", "partial": "用量不完整", "missing": "供应方未报告用量",
    "completed": "正常完成", "failed": "失败", "cancelled": "取消或关闭",
    "abandoned": "未取得完整完成回执", "confirmed": "确认帧水位更新",
    "consumed": "已由模型请求消费", "received": "原件已接收入库",
    "request_usage": "模型实际调用用量", "request_metrics": "派发准备与模型计时",
    "request_started": "供应方调用开始（与用量回执配对）",
    "speech_metrics": "独立播报计时", "tts_submission": "合成文本提交计量",
    "observation_batch": "观察批次入库或消费", "observation_ready": "代表帧确认水位",
    "submitted": "发送成功但尚非扣费回执", "unconfirmed": "发送结果未确认，费用未知",
    "USER_INPUT_FINALIZED": "用户输入定稿", "USER_SEGMENT_UPDATED": "用户分段更新",
    "USER_INPUT_REFINED": "用户识别精修", "SCREEN_OBSERVATION_READY": "屏幕重大变化确认",
    "SYSTEM_CHECK": "系统检查", "LLM_RETRY": "模型传输重试", "EXCEPTION_RECOVERY": "模型协议恢复",
    "SCREEN_CAPTURE_READY": "按需截图就绪", "OBSERVATION_QUERY_READY": "观察召回结果就绪",
    "normal": "普通调度", "context_summary": "上下文摘要", "secondary_mailbox": "二等信箱检查",
    "final_silence": "最终静默检查", "responses": "结构化响应接口", "chat_completions": "聊天补全接口",
    "deepseek": "深度求索", "minimax": "在线语音合成供应方",
}


def write_record(record_type: str, **fields) -> None:
    """诊断失败不改变语音结果；调用方只传计数、标识和枚举。"""
    if not logger.isEnabledFor(logging.INFO):
        return
    try:
        record = {"record_type": record_type, "version": 1, "at": time.time(),
                  "at_monotonic": time.monotonic(), "pid": os.getpid(),
                  "contains_conversation_content": False, **fields}
        keys, values = set(), set()
        def visit(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    keys.add(key)
                    visit(item)
            elif isinstance(value, (tuple, list)):
                for item in value:
                    visit(item)
            elif isinstance(value, str):
                values.add(value)
        visit(record)
        # 已有输入和播放计时共用同一份中文释义，避免各诊断通道产生不同单位。
        from .speaker.audit import LABELS as timing_labels
        record["field_labels"] = {key: FIELD_LABELS.get(key, timing_labels.get(key, f"{key}（请求诊断字段）")) for key in sorted(keys)}
        record["value_labels"] = {key: value for key, value in VALUE_LABELS.items() if key in values}
        logger.info(json.dumps(record, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    except Exception:
        logging.getLogger(__name__).warning("request.audit_write_failed（请求诊断写入失败）")


def normalize_usage(value) -> dict:
    """只保留官方数值；缺失保持空值，推理是输出的子集。"""
    value = value if isinstance(value, dict) else {}
    def number(*candidates):
        return next((item for item in candidates if type(item) is int and item >= 0), None)
    inputs = value.get("input_tokens_details") or value.get("prompt_tokens_details") or {}
    outputs = value.get("output_tokens_details") or value.get("completion_tokens_details") or {}
    inputs = inputs if isinstance(inputs, dict) else {}
    outputs = outputs if isinstance(outputs, dict) else {}
    result = {
        "input_tokens": number(value.get("input_tokens"), value.get("prompt_tokens")),
        "cached_tokens": number(value.get("cached_tokens"), inputs.get("cached_tokens"), value.get("prompt_cache_hit_tokens")),
        "cache_miss_tokens": number(value.get("cache_miss_tokens"), value.get("prompt_cache_miss_tokens")),
        "output_tokens": number(value.get("output_tokens"), value.get("completion_tokens")),
        "reasoning_tokens": number(outputs.get("reasoning_tokens"), value.get("reasoning_tokens")),
        "total_tokens": number(value.get("total_tokens")),
        "derived_fields": [],
    }
    if result["cache_miss_tokens"] is None and result["input_tokens"] is not None and result["cached_tokens"] is not None:
        if result["cached_tokens"] <= result["input_tokens"]:
            result["cache_miss_tokens"] = result["input_tokens"] - result["cached_tokens"]
            result["derived_fields"].append("cache_miss_tokens")
    if result["total_tokens"] is None and result["input_tokens"] is not None and result["output_tokens"] is not None:
        result["total_tokens"] = result["input_tokens"] + result["output_tokens"]
        result["derived_fields"].append("total_tokens")
    return result


def response_scope(events, prompt_kind="normal") -> str:
    if prompt_kind in {"secondary_mailbox", "final_silence"}:
        return "system_check"
    if set(events).intersection({"USER_SEGMENT_UPDATED", "USER_INPUT_FINALIZED", "USER_INPUT_REFINED", "USER_INPUT_RELEASED_BATCH"}):
        return "user"
    if "SCREEN_OBSERVATION_READY" in events:
        return "observation"
    return "wake" if prompt_kind == "kws_wake" else "background"


def current() -> RequestAudit | None:
    return _current.get()


def current_attempt() -> ModelAttempt | None:
    return _attempt.get()


def interval(start, end):
    """未知或时序不成立时返回空值，不制造负数或伪零值。"""
    if (isinstance(start, (int, float)) and isinstance(end, (int, float))
            and math.isfinite(start) and math.isfinite(end) and end >= start):
        return round((end - start) * 1000, 3)
    return None


@dataclass
class RequestAudit:
    """request_attempt_id（本次派发编号）区分共用逻辑请求编号的重试。"""
    conversation_id: str | None
    request_id: str | None
    turn_id: str | None
    response_scope: str
    events: tuple = ()
    prompt_kind: str = "normal"
    request_attempt_id: str = field(default_factory=lambda: uuid4().hex)
    source_request_id: str | None = None
    milestones: dict = field(default_factory=lambda: {"request_started": time.monotonic()})
    phases: dict = field(default_factory=dict)
    counters: dict = field(default_factory=dict)
    context: dict = field(default_factory=dict)
    cycle_ids: set = field(default_factory=set)
    attempt: ModelAttempt | None = None
    finished: bool = False
    assembly_started_perf: float | None = field(default=None, repr=False)
    response_trigger: ResponseTrigger | None = field(default=None, repr=False)  # Excluded from metadata and disk records.

    def metadata(self):
        return {"conversation_id": self.conversation_id, "request_id": self.request_id,
                "request_attempt_id": self.request_attempt_id, "turn_id": self.turn_id,
                "response_scope": self.response_scope, "user_response": self.response_scope == "user",
                "events": list(self.events), "prompt_kind": self.prompt_kind,
                "source_request_id": self.source_request_id}

    def count(self, key, amount=1):
        self.counters[key] = self.counters.get(key, 0) + amount

    @contextmanager
    def phase(self, name):
        started, started_perf, failed = time.monotonic(), time.perf_counter(), False
        try:
            yield
        except BaseException:
            failed = True
            raise
        finally:
            finished = time.monotonic()
            elapsed = round((time.perf_counter() - started_perf) * 1000, 3)
            row = self.phases.setdefault(name, {"count": 0, "elapsed_ms": 0, "max_ms": 0, "failed": 0,
                                                "started": started, "finished": finished})
            row.update(count=row["count"] + 1, elapsed_ms=round(row["elapsed_ms"] + elapsed, 3),
                       max_ms=max(row["max_ms"], elapsed), failed=row["failed"] + int(failed), finished=finished)

    def timing_snapshot(self):
        attempt = self.attempt
        return {**self.metadata(), "provider_attempt_id": attempt.identifier if attempt else None,
                "response_trigger": self.response_trigger,
                "timings": {"llm_request": attempt.started if attempt else self.milestones.get("model_started"),
                            "first_token": attempt.first_token if attempt else self.milestones.get("first_token")}}

    def finish(self, status, error_type=None):
        if self.finished:
            return
        self.finished = True
        self.milestones["completed"] = time.monotonic()
        write_record("request_metrics", **self.metadata(), status=status, error_type=error_type,
                     milestones=self.milestones, phases=self.phases, counters=self.counters, context=self.context,
                     cycle_ids=sorted(self.cycle_ids),
                     request_total_ms=interval(self.milestones["request_started"], self.milestones["completed"]))


@contextmanager
def bind(audit):
    token = _current.set(audit)
    try:
        yield audit
    finally:
        _current.reset(token)


@contextmanager
def phase(name):
    audit = current()
    if audit is None:
        yield
    else:
        with audit.phase(name):
            yield


class ModelAttempt:
    """每次实际模型调用只写一份用量记录，包含失败和未报告用量的调用。"""
    def __init__(self, provider, transport):
        self.audit = current()
        self.identifier = uuid4().hex
        self.provider, self.model, self.transport = provider.provider, provider.model, transport
        self.started = None
        self.request_sent = False
        self.first_token = self.first_content = self.accepted_at = self.http_status = None
        self.usage = normalize_usage(None)
        self.official_usage_seen = False
        self.completed = False
        if self.audit is not None:
            self.audit.attempt = self

    def sent(self):
        if self.request_sent:
            return
        self.started = time.monotonic()
        self.request_sent = True
        if self.audit is not None:
            self.audit.count("model_attempts")
            self.audit.milestones["model_started"] = self.started
        metadata = self.audit.metadata() if self.audit else {}
        write_record("request_started", **metadata, provider_attempt_id=self.identifier,
            cycle_ids=sorted(self.audit.cycle_ids) if self.audit else [],
            provider=self.provider, model=self.model, transport=self.transport, request_sent=True,
            milestones={"model_started": self.started})

    def observe(self, event):
        kind = event.get("type")
        if kind in {"content", "reasoning"} and event.get("text"):
            if self.first_token is None:
                self.first_token = time.monotonic()
            if kind == "content":
                if self.first_content is None:
                    self.first_content = time.monotonic()
        elif kind == "usage":
            # 协议解析器已保存原始官方数值时，不让兼容字段覆盖“由谁推导”的来源。
            if not self.official_usage_seen:
                self.note_usage(event.get("usage"))
        elif kind == "finish":
            self.completed = True

    def note_usage(self, usage):
        self.usage = normalize_usage(usage)
        self.official_usage_seen = True

    def finish(self, status, error_type=None):
        metadata = self.audit.metadata() if self.audit else {}
        metadata["cycle_ids"] = sorted(self.audit.cycle_ids) if self.audit else []
        known = [self.usage[key] for key in ("input_tokens", "cached_tokens", "cache_miss_tokens", "output_tokens")]
        completeness = "complete" if all(item is not None for item in known) else "partial" if any(item is not None for item in known) else "missing"
        finished = time.monotonic()
        write_record("request_usage", **metadata, provider_attempt_id=self.identifier,
                     provider=self.provider, model=self.model, transport=self.transport,
                     status=status, error_type=error_type, http_status=self.http_status, request_sent=self.request_sent,
                     usage=self.usage, usage_status=completeness,
                     milestones={"model_started": self.started, "http_accepted": self.accepted_at,
                                 "first_token": self.first_token, "first_content": self.first_content, "completed": finished},
                     first_token_ms=interval(self.started, self.first_token),
                     first_content_ms=interval(self.started, self.first_content), model_ms=interval(self.started, finished))


@contextmanager
def model_attempt(provider, transport):
    attempt = ModelAttempt(provider, transport)
    token = _attempt.set(attempt)
    status, error = "abandoned", None
    try:
        yield attempt
        status = "completed" if attempt.completed else "abandoned"
    except BaseException as exc:
        error = type(exc).__name__
        status = ("completed" if attempt.completed else "cancelled") if error == "GeneratorExit" else (
            "cancelled" if error == "CancelledError" else "failed")
        raise
    finally:
        attempt.finish(status, error)
        _attempt.reset(token)
