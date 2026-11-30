"""Request-correlated, full-fidelity LLM request and outcome diagnostics."""
from __future__ import annotations

import hashlib
import json
import logging
import time
from copy import deepcopy
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Mapping, Sequence

from ..session.context_frames import ContextFrame
from .. import request_audit


logger = logging.getLogger("voice_terminal.llm_context_audit")


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def projection_metrics(messages) -> dict:
    """关闭完整正文诊断时仍保留轻量的文本、图片及分层计数。"""
    lanes, history, images = {}, {"interaction": 0, "observation": 0, "system": 0}, 0
    for message in messages:
        lane = ContextFrame.lane_of(message).value
        content = message.get("content") or ""
        if isinstance(content, list):
            chars = sum(len(part["text"]) for part in content if isinstance(part, dict)
                        and part.get("type") in {"text", "input_text", "output_text"} and isinstance(part.get("text"), str))
            images += sum(part.get("type") == "image" for part in content if isinstance(part, dict))
        else:
            chars = len(content) if isinstance(content, str) else 0
        lanes[lane] = lanes.get(lane, 0) + chars
        if lane == "history":
            kind = ("observation" if message.get("context_kind") == "observation" else
                    "interaction" if message.get("role") in {"user", "assistant"} else "system")
            history[kind] += chars
    return {"lane_text_chars": lanes, "history_text_chars": history, "image_count": images}


def _request_payload(provider: Any, messages, schema, reasoning_effort: str) -> dict[str, Any]:
    """生成同一份 wire payload（线上请求正文），供轻量摘要与完整诊断共用。"""
    frozen_messages = [dict(message) for message in messages]
    if (getattr(provider, "transport", "chat_completions") == "responses"
            and callable(getattr(provider, "_responses_payload", None))):
        return provider._responses_payload(
            frozen_messages, model=str(getattr(provider, "model", "")), schema=schema,
            schema_name="voice_decision_v06", reasoning_effort=reasoning_effort,
            max_output_tokens=int(getattr(provider, "max_output_tokens", 8192)),
        )
    return {"model": str(getattr(provider, "model", "")), "messages": frozen_messages,
            "json_mode": True, "schema": dict(schema), "reasoning_effort": reasoning_effort}


def build_context_snapshot(
    provider: Any,
    messages: Sequence[Mapping[str, Any]],
    schema: Mapping[str, Any],
    *,
    conversation_id: str | None,
    request_id: str | None,
    turn_id: str | None,
    events: Sequence[str],
    mode: str,
    dispatch_kind: str = "normal",
    prompt_kind: str = "normal",
    scheduler_generation: int | None = None,
    window_index: int | None = None,
    system_check_id: str | None = None,
    owner_scope: str | None = None,
    reasoning_effort: str,
    context_compaction: Mapping[str, Any],
    context_token_estimate: int,
    request_metadata: Mapping[str, Any] | None = None,
    captured_at: float | None = None,
) -> dict[str, Any]:
    """Build the exact header-free body plus a comparison manifest."""

    frozen_messages = [dict(message) for message in messages]
    transport = str(getattr(provider, "transport", "chat_completions"))
    wire_payload = _request_payload(provider, frozen_messages, schema, reasoning_effort)
    manifest = []
    lane_chars: dict[str, int] = {}
    lane_text_chars: dict[str, int] = {}  # 只计模型实际文本，不计图片元数据或列表表示。
    history_text_chars = {"interaction": 0, "observation": 0, "system": 0}
    image_count = 0
    for index, message in enumerate(frozen_messages):
        content = str(message.get("content") or "")
        lane = ContextFrame.lane_of(message).value
        lane_chars[lane] = lane_chars.get(lane, 0) + len(content)
        raw_content = message.get("content") or ""
        text = (raw_content if isinstance(raw_content, str) else
                "".join(part.get("text", "") for part in raw_content
                        if isinstance(part, dict) and part.get("type") in {"text", "input_text", "output_text"}))
        lane_text_chars[lane] = lane_text_chars.get(lane, 0) + len(text)
        if isinstance(raw_content, list):
            image_count += sum(part.get("type") == "image" for part in raw_content if isinstance(part, dict))
        if lane == "history":
            kind = ("observation" if message.get("context_kind") == "observation" else
                    "interaction" if message.get("role") in {"user", "assistant"} else "system")
            history_text_chars[kind] += len(text)
        manifest.append({
            "index": index,
            "role": str(message.get("role") or ""),
            "lane": lane,
            "chars": len(content),
            "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        })
    wire_serialized = _canonical(wire_payload)
    from ..screen_capture import image_summary
    safe_messages = image_summary(frozen_messages)
    safe_wire = image_summary(wire_payload)
    audit = request_audit.current()
    metadata = request_metadata if request_metadata is not None else audit.metadata() if audit is not None else {}
    return {
        "record_type": "request_context",
        "version": 3,
        "at": time.time() if captured_at is None else captured_at,
        "contains_conversation_content": True,
        "conversation_id": conversation_id,
        "request_id": request_id,
        "turn_id": turn_id,
        "events": list(events),
        "mode": mode,
        "dispatch_kind": dispatch_kind,
        "prompt_kind": prompt_kind,
        "scheduler_generation": scheduler_generation,
        "window_index": window_index,
        "system_check_id": system_check_id,
        "owner_scope": owner_scope,
        "transport": transport,
        "reasoning_effort": reasoning_effort,
        "messages": safe_messages,
        "schema": dict(schema),
        "wire_payload": safe_wire,
        "wire_sha256": hashlib.sha256(wire_serialized.encode("utf-8")).hexdigest(),
        "wire_bytes": len(wire_serialized.encode("utf-8")),
        "schema_sha256": _digest(schema),
        "message_count": len(frozen_messages),
        "lane_chars": lane_chars,
        "lane_text_chars": lane_text_chars,
        "history_text_chars": history_text_chars,
        "image_count": image_count,
        **{key: metadata[key] for key in ("request_attempt_id", "response_scope", "user_response") if key in metadata},
        "metric_labels": {"lane_chars": "兼容字符数（包含多模态列表表示）",
            "lane_text_chars": "各层实际文本字符数（排除图片元数据）",
            "history_text_chars": "历史实际文本字符数", "interaction": "用户与助手交互正文",
            "observation": "观察说明正文", "system": "系统语义事实", "image_count": "实际图片内容块数量",
            "request_attempt_id": "本次派发编号", "response_scope": "响应归属", "user_response": "是否属于用户回复"},
        "context_token_estimate": context_token_estimate,
        "context_compaction": dict(context_compaction),
        "message_manifest": manifest,
    }


def capture_context_snapshot(provider, messages, schema, *, _write_record=None, **metadata) -> str | None:
    """Append one exact context record and return its wire digest."""

    try:
        audit = request_audit.current()
        if audit is not None:
            audit.context.update(projection_metrics(messages),
                                 context_token_estimate=metadata.get("context_token_estimate"))
        if not logger.isEnabledFor(logging.INFO):
            # 关闭完整诊断时仍保留现有事件的请求摘要；不生成逐消息清单和脱敏副本。
            serialized = _canonical(_request_payload(provider, messages, schema, metadata["reasoning_effort"]))
            if audit is not None:
                audit.context["wire_bytes"] = len(serialized.encode("utf-8"))
            return hashlib.sha256(serialized.encode("utf-8")).hexdigest()
        record = build_context_snapshot(provider, messages, schema, **metadata)
        if audit is not None:
            audit.context["wire_bytes"] = record["wire_bytes"]
        (_write_record or logger.info)(_canonical(record))
        return str(record["wire_sha256"])
    except Exception as exc:
        logging.getLogger(__name__).warning("llm.context_audit_failed error=%s", str(exc)[:300])
        return None


def capture_request_outcome(
    *,
    conversation_id: str | None,
    request_id: str | None,
    turn_id: str | None,
    wire_sha256: str | None,
    outcome: str,
    details: Mapping[str, Any] | None = None,
    request_metadata: Mapping[str, Any] | None = None,
    captured_at: float | None = None,
    _write_record=None,
) -> None:
    """Append a full-fidelity terminal record correlated to one request."""

    if not logger.isEnabledFor(logging.INFO):
        return
    try:
        record = {
            "record_type": "request_outcome",
            "version": 2,
            "at": time.time() if captured_at is None else captured_at,
            "contains_conversation_content": True,
            "conversation_id": conversation_id,
            "request_id": request_id,
            "turn_id": turn_id,
            "wire_sha256": wire_sha256,
            "outcome": outcome,
            "details": dict(details or {}),
            **{key: value for key, value in (request_metadata or {}).items()
               if key in {"request_attempt_id", "response_scope", "user_response"}},
        }
        (_write_record or logger.info)(_canonical(record))
    except Exception as exc:
        logging.getLogger(__name__).warning("llm.outcome_audit_failed error=%s", str(exc)[:300])


@dataclass
class QueuedContextAudit:
    """每次派发独立持有摘要；终态在同一队列中读取，重试或重置不串档。"""
    metadata: dict
    request_metadata: dict
    queued: bool = False
    wire_sha256: str | None = None

    def record_outcome(self, outcome: str, details: Mapping[str, Any]) -> None:
        if not logger.isEnabledFor(logging.INFO):
            return
        try:
            from ..logging_setup import enqueue_context_audit
            frozen_details, captured_at = deepcopy(details), time.time()
            enqueue_context_audit(lambda write: capture_request_outcome(
                conversation_id=self.metadata["conversation_id"], request_id=self.metadata["request_id"],
                turn_id=self.metadata["turn_id"], wire_sha256=self.wire_sha256, outcome=outcome,
                details=frozen_details, request_metadata=self.request_metadata, captured_at=captured_at,
                _write_record=write))
        except Exception as exc:
            logging.getLogger(__name__).warning("llm.outcome_audit_failed error=%s", str(exc)[:300])


def queue_context_snapshot(provider, messages, schema, **metadata) -> QueuedContextAudit:
    """消费确认后只固定结构与身份；大字符串复用引用，序列化和哈希全部留给后台。"""
    audit = request_audit.current()
    capture = QueuedContextAudit(dict(metadata), audit.metadata() if audit is not None else {})
    if not logger.isEnabledFor(logging.INFO):
        return capture
    try:
        from ..logging_setup import enqueue_context_audit
        frozen_messages, frozen_schema = deepcopy(messages), deepcopy(schema)
        frozen_metadata = deepcopy(metadata)
        frozen_metadata.update(request_metadata=capture.request_metadata, captured_at=time.time())
        # 不把凭据、HTTP 客户端或运行期可变配置交给留档线程。
        frozen_provider = SimpleNamespace(model=str(getattr(provider, "model", "")),
            transport=str(getattr(provider, "transport", "chat_completions")),
            max_output_tokens=int(getattr(provider, "max_output_tokens", 8192)),
            _responses_payload=getattr(provider, "_responses_payload", None))

        def prepare(write):
            capture.wire_sha256 = capture_context_snapshot(frozen_provider, frozen_messages, frozen_schema,
                _write_record=write, **frozen_metadata)

        capture.queued = enqueue_context_audit(prepare)
    except Exception as exc:
        logging.getLogger(__name__).warning("llm.context_audit_failed error=%s", str(exc)[:300])
    return capture
