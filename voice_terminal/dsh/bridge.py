"""Authenticated Voice Terminal side of the first-party DSH Shadow Bridge."""
from __future__ import annotations
from .. import agent_debug

import asyncio
import hashlib
import json
import logging
import math
import os
import secrets
import time
import urllib.error
from urllib.parse import urlsplit
import urllib.request
import uuid
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

from ..core.events import utc_now_iso
from ..session.contracts import EVENT_IDEMPOTENCY_WINDOW
from ..shadow_agent.contracts import (
    ShadowContextFrame,
    ShadowContextSnapshot,
    ShadowContextUpdate,
    ShadowEvent,
    WakeResult,
)
from ..shadow_agent.manager import ShadowContextSource
from ..shadow_agent.manager import ShadowStatusObserver
from ..shadow_agent.provider import ShadowProvider, ShadowProviderError, ShadowProviderResponse
from ..shadow_agent.projection import _text_from_output
from .approvals import ApprovalBatch, DshApprovalPolicy, PendingApproval, VoiceApprovalAttempt, VoiceApprovalEvidence


BRIDGE_PROTOCOL_VERSION = "2.0"
log = logging.getLogger(__name__)

_STATUS_OBSERVER_INSTRUCTIONS = (
    "You are the isolated, read-only Voice Terminal Shadow status observer. "
    "Summarize only the committed ObserverSnapshot supplied in the request. "
    "Never use tools, continue the task, or expose private reasoning."
)
_DSH_CONTEXT_GATE_PROMPT = (
    "你是 DSH Shadow 的侧载引导时机判断器。候选权威正文已经同步到 DSH；"
    "只判断是否要在当前激活中主动引导代理注意它。补充事实、条件变化、意图偏移、"
    "用户回答及不确定情况一律 inject_now；只有明确无关或完全重复时才可 defer_once。"
    "defer_once 仅推迟本次引导，下一次请求可以重新判断同一区间。"
    "不得改写正文、执行任务、生成指令或控制语音；严格按给定 JSON Schema 输出。"
)
BridgeResult = Literal[
    "accepted", "duplicate", "stale", "resync_required", "conflict",
    "not_found", "unauthorized",
]
EventSink = Callable[[list[ShadowEvent]], Awaitable[None]]
ActivitySink = Callable[[list[dict[str, Any]]], Awaitable[None]]
AvailabilityWaiter = Callable[[], Awaitable[bool]]


class DshBridgeError(RuntimeError):
    """A protocol or transport failure without sensitive response material."""

    def __init__(
        self, message: str, *, operation: str | None = None,
        request_id: str | None = None, transport: bool = False,
    ) -> None:
        super().__init__(message)
        self.operation = operation
        self.request_id = request_id
        self.transport = bool(transport)


class DshSessionUnavailable(DshBridgeError):
    """原 DSH 会话明确消失或原生归档，允许当前请求重新解析绑定。"""

    def __init__(self, message: str, *, replay_safe: bool = True) -> None:
        super().__init__(message)
        self.replay_safe = replay_safe  # replay_safe（当前请求可安全重发）：回执丢失后原会话失效时为假。


def new_bridge_token() -> str:
    return secrets.token_urlsafe(48)


def _frame(frame: ShadowContextFrame) -> dict[str, Any]:
    return {
        "revision": frame.revision,
        "origin": frame.origin,
        "kind": frame.kind,
        "content": frame.content,
    }


def _safe_identifier(value: str, *, field: str) -> str:
    raw = str(value)
    value = raw.strip()
    if not value or len(value) > 160 or any(char in value for char in "\r\n\0"):
        raise DshBridgeError(f"invalid {field}")
    if value != raw:
        raise DshBridgeError(f"invalid {field}")
    return value


def _safe_activity_text(value: Any, *, limit: int) -> str:
    """Sanitize bounded activity text（净化并限制单槽活动文本长度）。"""
    if not isinstance(value, str):
        return ""
    cleaned = "".join(
        char if char in "\n\r\t" or ord(char) >= 32 else " "
        for char in value
    )
    return cleaned[:limit]


def _strict_text(value: Any, *, field: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise DshBridgeError(f"invalid {field}")
    text = value.strip()
    if not text or len(text) > maximum:
        raise DshBridgeError(f"invalid {field}")
    return text


def _strict_control_request(payload: dict[str, Any], extra_fields: set[str]) -> str:
    """校验控制回调的身份字段，返回 request_id（幂等请求编号）。"""
    expected = {
        "protocol_version", "request_id", "voice_session_id", "dsh_session_id",
        "epoch", "context_revision", "activation_id",
    } | extra_fields
    if set(payload) != expected or payload.get("protocol_version") != BRIDGE_PROTOCOL_VERSION:
        raise DshBridgeError("控制回调字段或协议版本无效。")
    for field in ("request_id", "voice_session_id", "dsh_session_id", "activation_id"):
        if not isinstance(payload[field], str):
            raise DshBridgeError("控制回调身份字段无效。")
        _safe_identifier(payload[field], field=field)
    for field, minimum in (("epoch", 1), ("context_revision", 0)):
        if type(payload[field]) is not int or payload[field] < minimum:
            raise DshBridgeError("控制回调的会话代次或上下文修订号无效。")
    return payload["request_id"]


def _strict_event(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize one Bridge 2.0 discriminated event without compatibility aliases."""

    allowed_envelope = {
        "protocol_version", "request_id", "event_id", "voice_session_id",
        "dsh_session_id", "epoch", "context_revision", "activation_id", "event",
    }
    if set(payload) != allowed_envelope:
        raise DshBridgeError("invalid shadow.event envelope")
    if payload.get("protocol_version") != BRIDGE_PROTOCOL_VERSION:
        raise DshBridgeError("unsupported protocol version")
    for field in (
        "request_id", "event_id", "voice_session_id", "dsh_session_id", "activation_id",
    ):
        value = payload.get(field)
        if not isinstance(value, str):
            raise DshBridgeError(f"invalid {field}")
        _safe_identifier(value, field=field)
    for field, minimum in (("epoch", 0), ("context_revision", 0)):
        value = payload.get(field)
        if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
            raise DshBridgeError(f"invalid {field}")
    raw = payload.get("event")
    if not isinstance(raw, dict) or not isinstance(raw.get("type"), str):
        raise DshBridgeError("invalid event")
    event_type = raw["type"]
    if event_type == "progress":
        expected = {"type", "text"}
        event = {"type": event_type, "text": _strict_text(raw.get("text"), field="text", maximum=512)}
    elif event_type == "information":
        expected = {"type", "text"}
        event = {"type": event_type, "text": _strict_text(raw.get("text"), field="text", maximum=2000)}
    elif event_type == "input_required":
        expected = {"type", "question", "options"}
        options = raw.get("options")
        if not isinstance(options, list) or len(options) > 8:
            raise DshBridgeError("invalid options")
        event = {
            "type": event_type,
            "question": _strict_text(raw.get("question"), field="question", maximum=1000),
            "options": [
                _strict_text(item, field=f"options[{index}]", maximum=200)
                for index, item in enumerate(options)
            ],
        }
    elif event_type == "result":
        expected = {"type", "text"}
        event = {"type": event_type, "text": _strict_text(raw.get("text"), field="text", maximum=8000)}
    elif event_type == "no_action":
        expected = {"type"} if "reason" not in raw else {"type", "reason"}
        event = {"type": event_type}
        if "reason" in raw:
            event["reason"] = _strict_text(raw.get("reason"), field="reason", maximum=500)
    elif event_type == "failed":
        expected = {"type", "message", "code", "infrastructure"}
        if not isinstance(raw.get("infrastructure"), bool):
            raise DshBridgeError("invalid infrastructure")
        event = {
            "type": event_type,
            "message": _strict_text(raw.get("message"), field="message", maximum=2000),
            "code": _strict_text(raw.get("code"), field="code", maximum=128),
            "infrastructure": raw["infrastructure"],
        }
    else:
        raise DshBridgeError("unknown event type")
    if set(raw) != expected:
        raise DshBridgeError("event contains unknown or inapplicable fields")
    return event


@dataclass
class DshSessionMapping:
    schema_version: int  # 映射结构版本：固定为 2，不读取旧结构。
    voice_session_id: str  # Voice 会话标识：本地语音会话的主键。
    backend: str  # 后端类型：当前固定为 dsh。
    dsh_session_id: str  # DSH 会话标识：同一语音会话跨进程复用的绑定。
    epoch: int  # 会话代次：与 Voice 权威上下文一致。
    state: str  # 映射状态：active、idle、waiting_user、failed 或 retired。
    last_applied_revision: int  # 已应用修订号：DSH 已同步的最新 Voice 上下文版本。
    last_activation_id: str | None  # 当前激活标识：无活动任务时为空。
    last_terminal_activation_id: str | None  # 最后终态激活标识：供重启后确认终态重放。
    last_terminal_dsh_session_id: str | None  # 终态来源 DSH 会话标识：供旧绑定回执校验。
    last_terminal_event_id: str | None  # 最后终态事件标识：限制仅确认最近一条终态重放。
    last_terminal_event_digest: str | None  # 终态正文摘要：判断重放正文是否完全一致。
    created_at: float  # 创建时间：本地映射创建时间戳。
    updated_at: float  # 更新时间：本地映射最后写入时间戳。
    retired_at: float | None = None  # 退役时间：绑定退役时记录的时间戳。
    gate_queued_revision: int = 0  # 已排队引导版本：与已同步版本分离。
    gate_claimed_revision: int = 0  # 已领取引导版本：供恢复与诊断使用。
    gate_deferred_revision: int = 0  # 暂缓版本：重启后从权威正文重建下一激活。
    control_generation: int = 0  # 控制撤销水位，独立于上下文修订与会话 epoch。
    session_created: bool = True  # session_created（后台身份已创建）：旧映射默认已创建；新候选失败后复用原编号重试。


class DshMappingStore:
    """Project-private, non-sensitive, atomic Voice↔DSH binding store."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = asyncio.Lock()

    async def load(self, voice_session_id: str) -> DshSessionMapping | None:
        async with self._lock:
            rows = await asyncio.to_thread(self._read)
            row = rows.get(voice_session_id)
            return DshSessionMapping(**row) if isinstance(row, dict) else None

    async def save(self, mapping: DshSessionMapping) -> None:
        async with self._lock:
            rows = await asyncio.to_thread(self._read)
            rows[mapping.voice_session_id] = asdict(mapping)
            await asyncio.to_thread(self._write, rows)

    def _read(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise DshBridgeError("DSH mapping state is unreadable") from None
        if not isinstance(value, dict) or value.get("schema_version") != 2:
            raise DshBridgeError("DSH mapping schema is unsupported")
        sessions = value.get("sessions")
        if not isinstance(sessions, dict):
            raise DshBridgeError("DSH mapping state is malformed")
        return sessions

    def _write(self, sessions: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        payload = json.dumps(
            {"schema_version": 2, "sessions": sessions},
            ensure_ascii=False, sort_keys=True, indent=2,
        )
        temporary.write_text(payload, encoding="utf-8")
        os.replace(temporary, self.path)


class DshBridgeClient:
    """Small strict client; every DSH operation stays behind the plugin route."""

    def __init__(self, *, origin: str, token: str, timeout_ms: int = 15000) -> None:
        if len(token) < 32:
            raise ValueError("DSH Bridge token is too short")
        self._token = token
        self.timeout_s = timeout_ms / 1000
        self._origin = ""
        self.set_origin(origin)

    @property
    def origin(self) -> str:
        """origin（桥接服务来源）：实际端口由受管 DSH 子进程启动行确定。"""
        return self._origin

    def set_origin(self, origin: str) -> None:
        """Update the authenticated loopback origin（更新受认证的回环来源）after port binding."""
        try:
            address = urlsplit(origin)
            port = address.port
        except ValueError as exc:
            raise ValueError("DSH Bridge origin is invalid") from exc
        if (address.scheme != "http" or address.hostname != "127.0.0.1"
                or port is None or not 1 <= port <= 65535
                or address.username or address.password or address.path not in ("", "/")
                or address.query or address.fragment):
            raise ValueError("DSH Bridge origin must be a loopback HTTP origin with a bound port")
        self._origin = f"http://127.0.0.1:{port}"

    async def health(self) -> dict[str, Any]:
        return await self._request("GET", "health", None)

    async def sync_minimax(self, api_key: str, *, initialize: bool) -> dict[str, Any]:
        """sync_minimax（共享凭据同步）：仅通过已认证的本机桥接传递，不返回密钥。"""
        result = await self._request("POST", "host.minimax.sync", {"api_key": api_key, "initialize": initialize})
        if result.get("result") != "accepted" or result.get("bootstrap_version") != 1:
            raise DshBridgeError("MiniMax 配置同步未确认，稍后重试")
        return result

    async def retire_observation_cycle(self, cycle_id: str) -> dict[str, Any]:
        """宿主级观察回收：只传cycle_id（周期标识），不附加普通会话请求外层。"""
        result = await self._request("POST", "host.observation.retire", {"cycle_id": cycle_id})
        log.info("dsh.bridge operation=host.observation.retire cycle_id=%s result=%s",
                 cycle_id, result.get("result"))
        if result.get("protocol_version") != BRIDGE_PROTOCOL_VERSION or result.get("result") != "accepted":
            raise DshBridgeError("DSH（后台代理宿主）观察周期回收未确认", operation="host.observation.retire")
        return result

    @agent_debug.observe_operation
    async def call(self, operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        request_id = str(payload.get("request_id") or uuid.uuid4())
        body = {
            "protocol_version": BRIDGE_PROTOCOL_VERSION,
            "request_id": request_id,
            **payload,
        }
        started = time.monotonic()
        try:
            response = await self._request("POST", operation, body)
        except DshBridgeError as exc:
            elapsed_ms = round((time.monotonic() - started) * 1000, 1)
            log.warning(
                "dsh.bridge operation=%s request_id=%s context_revision=%s "
                "activation_id=%s elapsed_ms=%s result=error transport=%s error=%s",
                operation, request_id, body.get("context_revision"),
                body.get("activation_id"), elapsed_ms, exc.transport, exc,
            )
            if exc.operation is None:
                exc.operation = operation
            if exc.request_id is None:
                exc.request_id = request_id
            raise
        if response.get("protocol_version") != BRIDGE_PROTOCOL_VERSION:
            raise DshBridgeError(
                "DSH Bridge protocol mismatch", operation=operation,
                request_id=request_id,
            )
        log.info(
            "dsh.bridge operation=%s request_id=%s context_revision=%s "
            "activation_id=%s elapsed_ms=%s result=%s",
            operation, request_id, body.get("context_revision"),
            body.get("activation_id"),
            round((time.monotonic() - started) * 1000, 1), response.get("result"),
        )
        return response

    async def task_api(
        self, method: str, path: str, payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Call the DSH-owned task catalog（DSH 管理的任务目录）."""
        return await asyncio.to_thread(self._task_api_sync, method, path, payload)

    def _task_api_sync(
        self, method: str, path: str, payload: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if not path.startswith("tasks") or ".." in path:
            raise DshBridgeError("invalid task path")
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            f"{self.origin}/api/voice-terminal-wake/v1/{path}",
            data=data, method=method,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/json",
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                value = json.loads(response.read(2 * 1024 * 1024 + 1))
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read(8192)).get("detail", "任务请求失败。")
            except (ValueError, AttributeError):
                detail = "任务请求失败。"
            error = DshBridgeError(str(detail)[:500])
            error.status_code = exc.code
            raise error from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise DshBridgeError(f"DSH task API failed: {type(exc).__name__}") from None
        if not isinstance(value, dict):
            raise DshBridgeError("DSH task API returned a non-object response")
        return value

    async def _request(
        self, method: str, operation: str, payload: dict[str, Any] | None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self._request_sync, method, operation, payload)

    def _request_sync(
        self, method: str, operation: str, payload: dict[str, Any] | None,
    ) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        research = operation in {"presearch.health", "presearch.catalog", "presearch.operation", "presearch.opportunity"}
        route = (f"/api/voice-terminal-presearch/v1/{operation.split('.', 1)[1]}" if research
                 else f"/api/voice-terminal-shadow/v1/{operation}")
        request = urllib.request.Request(
            f"{self.origin}{route}",
            data=data, method=method,
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/json",
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                # session.export（完整会话导出）按记录数分页；单个工具结果不能按字节截断。
                raw = response.read() if operation == "session.export" else response.read(2 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as exc:
            raw = exc.read(2 * 1024 * 1024 + 1)
            if 400 <= exc.code < 500 and len(raw) <= 2 * 1024 * 1024:
                try:
                    rejected = json.loads(raw)
                except ValueError:
                    rejected = None
                if (isinstance(rejected, dict)
                        and rejected.get("protocol_version") == BRIDGE_PROTOCOL_VERSION
                        and isinstance(rejected.get("result"), str)):
                    if research:
                        error = DshBridgeError(str(rejected.get("message") or "研究操作未受理。")[:1000],
                            operation=operation, request_id=str((payload or {}).get("request_id") or ""))
                        error.status_code = exc.code  # status_code（保留研究业务拒绝的原始状态）。
                        raise error from None
                    return rejected
            request_id = str((payload or {}).get("request_id") or "")
            raise DshBridgeError(
                f"DSH Bridge HTTP failure: {exc.code}", operation=operation,
                request_id=request_id, transport=exc.code >= 500,
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            request_id = str((payload or {}).get("request_id") or "")
            raise DshBridgeError(
                f"DSH Bridge transport failed: {type(exc).__name__}",
                operation=operation, request_id=request_id, transport=True,
            ) from None
        if operation != "session.export" and len(raw) > 2 * 1024 * 1024:
            raise DshBridgeError("DSH Bridge response exceeds limit")
        try:
            value = json.loads(raw)
        except ValueError:
            raise DshBridgeError("DSH Bridge returned invalid JSON") from None
        if not isinstance(value, dict):
            raise DshBridgeError("DSH Bridge returned a non-object response")
        return value


class DshShadowAgentSession:
    """Voice-side session facade for one formal DSH Shadow root Agent."""

    def __init__(
        self,
        *,
        client: DshBridgeClient,
        mapping_store: DshMappingStore,
        context_source: ShadowContextSource,
        voice_session_id: str,
        workspace: Path,
        production_sink: EventSink | None = None,
        activity_sink: ActivitySink | None = None,
        status_provider: ShadowProvider | None = None,
        gate_provider: ShadowProvider | None = None,
        observer_every_steps: int = 5,
        observer_max_output_tokens: int = 512,
        observer_timeout_ms: int | None = None,
        availability_waiter: AvailabilityWaiter | None = None,
        runtime_reminder_interval_ms: int = 0,
    ) -> None:
        if runtime_reminder_interval_ms < 0:
            raise ValueError("runtime_reminder_interval_ms must not be negative")
        self.client = client
        self.mapping_store = mapping_store
        self.context_source = context_source
        from ..session.reference_materials import ReferenceMaterials
        self.reference_materials = ReferenceMaterials()
        self.research_catalog = {"enabled": False, "cards": []}
        self.voice_session_id = _safe_identifier(voice_session_id, field="voice_session_id")
        self.workspace = workspace.resolve()
        self.production_sink = production_sink
        self.activity_sink = activity_sink
        self.status_provider = status_provider
        self.gate_provider = gate_provider or status_provider
        self.availability_waiter = availability_waiter
        self.runtime_reminder_interval_ms = int(runtime_reminder_interval_ms)
        self.observer_every_steps = max(1, int(observer_every_steps))
        self._observer = ShadowStatusObserver(
            max_output_tokens=observer_max_output_tokens,
            timeout_ms=observer_timeout_ms,
        )
        self.dsh_session_id = f"voice-shadow-{uuid.uuid4()}"
        self.epoch = int(context_source.shadow_context_epoch)
        self.last_applied_revision = -1
        self.last_guided_revision = 0
        self.last_claimed_revision = 0
        self._deferred_revision = 0
        self._gate_requested_revision = 0
        self._gate_enabled = False
        self._gate_generation = 0
        self._control_generation = 0
        self._handoff_task: asyncio.Task[None] | None = None
        self.activation_id: str | None = None
        self._opened = False
        self._retired = False
        self._wake_lock = asyncio.Lock()
        self._event_lock = asyncio.Lock()
        self._mapping_lock = asyncio.Lock()
        self._saved_mapping: DshSessionMapping | None = None
        self._pending_mapping: DshSessionMapping | None = None
        self._context_inflight: tuple[str, int, int] | None = None
        self._wake_inflight: tuple[str, int] | None = None
        self._accepted_events: dict[str, str] = {}
        self._accepted_requests: dict[str, str] = {}
        self._accepted_early_silence: dict[str, tuple[str, str]] = {}  # 提前静默受理记录：请求标识对应激活身份与受理状态。
        self._accepted_display: dict[str, tuple[str, dict[str, Any]]] = {}  # _accepted_display（图文受理记录）：绑定请求摘要与原始投递回执。
        self._last_terminal_activation_id: str | None = None
        self._last_terminal_dsh_session_id: str | None = None
        self._last_terminal_event_id: str | None = None
        self._last_terminal_event_digest: str | None = None
        self._waiting_user = False
        self._created_at = time.time()
        self._mapping_checked = False
        self._binding_restore_checked = False  # 绑定恢复检查：独立于终态回执的加载。
        self._resume_existing = False  # 已有会话恢复：重连使用持久身份而非再次创建。
        self._session_created = False  # _session_created（后台会话已经确认创建）。
        self._candidate_saved = False  # _candidate_saved（新绑定候选已持久化）：创建回执丢失后先检查原候选。
        self._replacement_pending = False  # _replacement_pending（重置替代会话待创建）：提交重试继续原候选。
        self._observer_trace_revision = 0
        self._observer_task: asyncio.Task[None] | None = None
        self._observer_target_revision = 0
        self._observer_force = False
        self._visible_status = ""
        self._run_seq = 0
        self.approvals = DshApprovalPolicy()  # approvals（临时审批策略）：授权仅保存在本进程内。
        self._approval_auto_task: asyncio.Task[None] | None = None
        self.approval_sink: Callable[[], bool] | None = None
        self._last_action_seq = 0  # action_seq（动作序号）：当前激活内已接收的实时动作水位。
        self._pending_terminal_state: str | None = None  # terminal state（终态状态）：等待 DSH 根 Agent 真正空闲后清槽。
        self._observer_committed_steps = 0
        self._context_resync_task: asyncio.Task[None] | None = None
        self._telemetry: dict[str, int | float | str] = {}  # telemetry（桥接插件会话用量与统计口径）：不包含正文或凭据。
        self._telemetry_trace_revision = -1  # telemetry_trace_revision（用量水位）：防止迟到快照覆盖新用量。

    @property
    def available(self) -> bool:
        return not self._retired

    def set_context_gate_enabled(self, enabled: bool) -> bool:
        value = bool(enabled)
        if self._gate_enabled != value:
            self._gate_enabled = value
            self._gate_generation += 1
            log.info("dsh.context_gate toggle voice_session_id=%s enabled=%s generation=%s",
                     self.voice_session_id, value, self._gate_generation)
        return self._gate_enabled

    async def resume_pending_gate(self) -> None:
        mapping = await self.mapping_store.load(self.voice_session_id)
        if mapping is None or mapping.backend != "dsh" or mapping.epoch != self.epoch:
            return
        if mapping.gate_deferred_revision <= 0:
            return
        self.last_guided_revision = mapping.gate_queued_revision
        self.last_claimed_revision = mapping.gate_claimed_revision
        self._deferred_revision = mapping.gate_deferred_revision
        log.info("dsh.context_gate restore voice_session_id=%s queued_revision=%s deferred_revision=%s",
                 self.voice_session_id, self.last_guided_revision,
                 self._deferred_revision)
        self._schedule_handoff()

    async def flush_context_gate(self) -> None:
        """Release one pending interval before the disabled path resumes."""
        async with self._wake_lock:
            if not self._opened:
                return
            if int(self.context_source.shadow_input_revision) > self.last_applied_revision:
                await self._sync_context(hold=(
                    self.last_applied_revision > self.last_guided_revision
                    or self._deferred_revision > 0
                ))
            if self.last_applied_revision <= self.last_guided_revision:
                return
            target = self.last_applied_revision
            if self.activation_id is not None:
                await self._send_guidance("inject_now", target, self.activation_id)
                self.last_guided_revision = target
                self._deferred_revision = 0
                await self._save_mapping(state="active")
                log.info("dsh.context_gate released_on_disable voice_session_id=%s activation_id=%s queued_revision=%s target=next_step",
                         self.voice_session_id, self.activation_id, target)
                return
            self._deferred_revision = target
            await self._save_mapping(state="idle")
        await self.request_wake()

    def replace_context_source(self, source: ShadowContextSource) -> None:
        self.context_source = source
        if not self._opened:
            self.epoch = int(source.shadow_context_epoch)

    def rotate_voice_session_id(self, voice_session_id: str) -> None:
        if self._opened and voice_session_id != self.voice_session_id:
            raise DshBridgeError("cannot rotate Voice Session while DSH binding is open")
        self.voice_session_id = _safe_identifier(voice_session_id, field="voice_session_id")
        self._created_at = time.time()
        setter = getattr(self.status_provider, "set_session_id", None)
        if callable(setter):
            setter(self.voice_session_id)

    def reload_instructions(self) -> None:
        # The generated DSH preset is synchronized by setup and validated at boot.
        return None

    async def prepare_callback_binding(self, payload: dict[str, Any]) -> None:
        """恢复原绑定；定时运行归属随已认证的正式回调交接，不等待展示通知。"""

        if self._mapping_checked and payload.get("run_origin") != "schedule":
            return
        async with self._event_lock:
            if not self._mapping_checked:
                mapping = await self.mapping_store.load(self.voice_session_id)
                self._mapping_checked = True
                if (mapping is not None and mapping.backend == "dsh" and mapping.epoch == self.epoch
                        and payload.get("dsh_session_id") in {
                            mapping.dsh_session_id, mapping.last_terminal_dsh_session_id}):
                    self._control_generation = max(self._control_generation, mapping.control_generation)
                    self._last_terminal_activation_id = mapping.last_terminal_activation_id
                    self._last_terminal_dsh_session_id = mapping.last_terminal_dsh_session_id
                    self._last_terminal_event_id = mapping.last_terminal_event_id
                    self._last_terminal_event_digest = mapping.last_terminal_event_digest
            if payload.get("run_origin") == "schedule":
                await self._adopt_scheduled_activation(payload)

    def wake(self) -> WakeResult:
        if not self.available:
            return "unavailable"
        asyncio.create_task(self.request_wake(), name="dsh-shadow-wake")
        return "started"

    async def request_wake(self) -> WakeResult:
        for attempt in range(2):
            try:
                return await self._request_wake()
            except DshSessionUnavailable as exc:
                if attempt:
                    raise
                self._opened = False
                if not exc.replay_safe:
                    async with self._wake_lock:
                        await self._ensure_open()
                        await self._sync_context(force_snapshot=True, hold=True)
                    raise DshBridgeError("DSH（后台代理）原请求结果无法确认，已恢复绑定；为避免重复执行，未自动重发该请求。") from exc
        return "unavailable"

    async def _request_wake(self) -> WakeResult:
        if not self.available:
            return "unavailable"
        requested_generation = self._gate_generation
        async with self._wake_lock:
            if self.availability_waiter is not None and not await self.availability_waiter():
                return "unavailable"
            if requested_generation != self._gate_generation:
                return "coalesced"
            await self._ensure_open()
            if requested_generation != self._gate_generation:
                return "coalesced"
            was_active = self.activation_id is not None
            deferred_handoff = not was_active and self._deferred_revision > 0
            if was_active and self._gate_enabled:
                self._gate_requested_revision = max(
                    self._gate_requested_revision,
                    int(self.context_source.shadow_input_revision),
                )
            try:
                await self._sync_context(hold=self._gate_enabled and was_active or deferred_handoff)
            except DshBridgeError as exc:
                if not was_active or not exc.transport:
                    raise
                log.warning(
                    "dsh.context_sync deferred voice_session_id=%s activation_id=%s "
                    "local_revision=%s target_revision=%s error=%s",
                    self.voice_session_id, self.activation_id,
                    self.last_applied_revision,
                    int(self.context_source.shadow_input_revision), exc,
                )
                self._schedule_context_resync()
                return "coalesced"
            if requested_generation != self._gate_generation:
                return "coalesced"
            deferred_handoff = self.activation_id is None and self._deferred_revision > 0
            if was_active and self.activation_id is None and self.last_applied_revision > self.last_guided_revision:
                self._deferred_revision = max(self._deferred_revision, self.last_applied_revision)
                deferred_handoff = True
            if self.activation_id is not None:
                if self._gate_enabled:
                    await self._judge_running_context()
                return "coalesced"
            if deferred_handoff and not await self._wait_handoff_idle():
                return "coalesced"
            if requested_generation != self._gate_generation:
                return "coalesced"
            revision = self.last_applied_revision
            activation = str(uuid.uuid4())
            async with self._event_lock:
                generation = self._gate_generation
                binding = (self.dsh_session_id, self.epoch)
                # Reserve before sending: the authenticated plugin can callback
                # before its HTTP wake response arrives.
                self.activation_id = activation
                self._wake_inflight = (activation, revision)
                self.approvals.clear_requests()
                self._last_action_seq = 0
                self._pending_terminal_state = None
                self._run_seq += 1
                self._waiting_user = False
                self._visible_status = ""
                payload = self._envelope(
                    request_id=str(uuid.uuid4()), context_revision=revision,
                    activation_id=activation,
                    **({"guidance_delivery": "deferred_next_turn"} if deferred_handoff else {}),
                )
            try:
                response = await self._call_reconciled("wake", payload, expected_activation_id=activation)
                code = str(response.get("result"))
                self._check_unavailable(response)
                if code not in {"accepted", "duplicate"}:
                    if code == "stale":
                        code = "stale"
                    else:
                        raise DshBridgeError(f"DSH wake rejected: {code}")
            except BaseException:
                async with self._event_lock:
                    if self._wake_inflight == (activation, revision):
                        self._wake_inflight = None
                    if (binding == (self.dsh_session_id, self.epoch)
                            and generation == self._gate_generation and self.activation_id == activation):
                        self.activation_id = None
                        self._notify_runtime_state()
                raise
            async with self._event_lock:
                if self._wake_inflight == (activation, revision):
                    self._wake_inflight = None
                if (binding != (self.dsh_session_id, self.epoch)
                        or generation != self._gate_generation or self.activation_id != activation):
                    return "coalesced"  # Cancellation or an early terminal callback already owns the result.
                if code == "stale":
                    self.activation_id = None
                    self._notify_runtime_state()
                    return "already_current"
                if deferred_handoff:
                    log.info("dsh.context_gate handoff voice_session_id=%s old_activation_id=%s new_activation_id=%s queued_revision=%s",
                             self.voice_session_id, self._last_terminal_activation_id, activation, revision)
                    self.last_guided_revision = max(self.last_guided_revision, revision)
                    self._deferred_revision = 0
                    self._gate_requested_revision = 0
                else:
                    self.last_guided_revision = max(self.last_guided_revision, revision)
                await self._save_mapping(state="active")
            await self._activity("running", activation_id=activation, context_revision=revision)
            self._schedule_observer(force=True)
            return "started" if code == "accepted" else "coalesced"

    async def _wait_handoff_idle(self) -> bool:
        deadline = asyncio.get_running_loop().time() + 30
        while self.available and self._deferred_revision:
            try:
                state = await self._session_state()
                if state.get("ready_for_handoff") is True:
                    return True
            except DshBridgeError as exc:
                log.warning("dsh.context_gate handoff_state_failed voice_session_id=%s error_type=%s",
                            self.voice_session_id, type(exc).__name__)
            if asyncio.get_running_loop().time() >= deadline:
                log.warning("dsh.context_gate handoff_wait_timeout voice_session_id=%s deferred_revision=%s",
                            self.voice_session_id, self._deferred_revision)
                return False
            await asyncio.sleep(0.1)
        return False

    async def _send_guidance(self, timing: str, revision: int, activation_id: str) -> None:
        payload = self._envelope(
            request_id=str(uuid.uuid4()), activation_id=activation_id,
            context_revision=revision, timing=timing,
        )
        for attempt in range(2):
            try:
                response = await self.client.call("context.guidance", payload)
                code = response.get("result")
                if code == "duplicate" and isinstance(response.get("original"), dict):
                    code = response["original"].get("result")
                if code == "accepted":
                    return
                raise DshBridgeError(f"DSH context guidance rejected: {code}")
            except DshBridgeError as exc:
                if not exc.transport:
                    raise
                try:
                    state = await self._session_state()
                    key = "deferred_revision" if timing == "defer_once" else "queued_revision"
                    if int(state.get(key) or 0) >= revision:
                        return
                except DshBridgeError:
                    pass
                if attempt:
                    raise

    async def _judge_running_context(self) -> None:
        target = self.last_applied_revision
        if target <= self.last_guided_revision:
            return
        activation_id = self.activation_id
        if activation_id is None:
            return
        generation = self._gate_generation
        epoch = self.epoch
        raw = self.context_source.shadow_context_update(
            self.last_guided_revision, epoch=epoch,
        )
        frames = tuple(frame for frame in raw.frames if self.last_guided_revision < frame.revision <= target)
        started = time.monotonic()
        timing = "inject_now"
        relation = "uncertain"
        failure = ""
        log.info("dsh.context_gate requested voice_session_id=%s activation_id=%s from_revision=%s target_revision=%s frame_count=%s",
                 self.voice_session_id, activation_id, self.last_guided_revision,
                 target, len(frames))
        try:
            if not frames:
                raise ValueError("empty_interval")
            if self.gate_provider is None:
                raise ValueError("provider_unavailable")
            snapshot = await self.client.call("observer.snapshot", self._envelope(
                request_id=str(uuid.uuid4()), activation_id=activation_id,
                context_revision=target, trace_revision=0,
            ))
            records = snapshot.get("records")
            if snapshot.get("result") != "accepted" or not isinstance(records, list):
                raise ValueError("snapshot_unavailable")
            starts = [index for index, item in enumerate(records)
                      if isinstance(item, dict) and item.get("type") == "voice/activation"
                      and isinstance(item.get("data"), dict)
                      and item["data"].get("activation_id") == activation_id]
            if not starts:
                raise ValueError("activation_trace_unavailable")
            current_records = records[starts[-1] + 1:][-80:]
            status = self._visible_status
            if not current_records and not status:
                raise ValueError("current_status_unavailable")
            schema = {
                "type": "object", "additionalProperties": False,
                "required": ["timing", "relation", "reason"],
                "properties": {
                    "timing": {"type": "string", "enum": ["inject_now", "defer_once"]},
                    "relation": {"type": "string", "enum": [
                        "supplement", "change", "deviation", "guidance",
                        "irrelevant", "duplicate", "uncertain",
                    ]},
                    "reason": {"type": "string", "maxLength": 240},
                },
            }
            body = {"shadow_summary": status,
                    "committed_trace": current_records,
                    "candidate": {"from_revision": self.last_guided_revision,
                                  "to_revision": target,
                                  "frames": [_frame(item) for item in frames]}}
            serialized = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
            if len(serialized) > 24000:
                raise ValueError("candidate_too_large")
            response = await asyncio.wait_for(self.gate_provider.complete(
                instructions=_DSH_CONTEXT_GATE_PROMPT,
                input_items=[{"role": "user", "content": serialized}],
                tools=[], reasoning_effort="none", text_schema=schema,
                max_output_tokens=256,
            ), timeout=15)
            verdict = json.loads(_text_from_output(response.output))
            if not isinstance(verdict, dict) or set(verdict) != {"timing", "relation", "reason"}:
                raise ValueError("invalid_verdict")
            relation = str(verdict["relation"])
            if relation not in {"supplement", "change", "deviation", "guidance", "irrelevant", "duplicate", "uncertain"}:
                raise ValueError("invalid_relation")
            if not isinstance(verdict["reason"], str) or len(verdict["reason"]) > 240:
                raise ValueError("invalid_reason")
            if verdict["timing"] == "defer_once" and relation in {"irrelevant", "duplicate"}:
                timing = "defer_once"
            elif verdict["timing"] != "inject_now":
                raise ValueError("invalid_timing")
            if relation == "uncertain":
                failure = "uncertain"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            failure = type(exc).__name__ if not isinstance(exc, ValueError) else str(exc)
            timing = "inject_now"
        elapsed = round((time.monotonic() - started) * 1000, 2)
        if epoch != self.epoch or generation != self._gate_generation or activation_id != self.activation_id:
            log.info("dsh.context_gate stale voice_session_id=%s old_activation_id=%s current_activation_id=%s target_revision=%s elapsed_ms=%s",
                     self.voice_session_id, activation_id, self.activation_id, target, elapsed)
            if epoch != self.epoch or not self._opened or self._retired or (
                generation != self._gate_generation and self.activation_id is None
                and self._deferred_revision == 0
            ):
                return
            if self.activation_id is None:
                self._deferred_revision = max(self._deferred_revision, target)
                self._schedule_handoff()
                return
            timing = "inject_now"
            activation_id = self.activation_id
        if failure:
            log.warning("dsh.context_gate fail_open voice_session_id=%s activation_id=%s target_revision=%s reason=%s elapsed_ms=%s",
                        self.voice_session_id, activation_id, target, failure, elapsed)
        await self._send_guidance(timing, target, activation_id)
        if timing == "inject_now":
            self.last_guided_revision = target
            self._deferred_revision = 0
            if self._gate_requested_revision <= target:
                self._gate_requested_revision = 0
        else:
            self._deferred_revision = target
        await self._save_mapping(state="active")
        log.info("dsh.context_gate decided voice_session_id=%s activation_id=%s from_revision=%s target_revision=%s timing=%s relation=%s elapsed_ms=%s",
                 self.voice_session_id, activation_id,
                 raw.from_revision if isinstance(raw, ShadowContextUpdate) else 0,
                 target, timing, relation, elapsed)

    async def reconnect(self) -> None:
        """Rebind bridge（重新绑定桥接）并同步上下文，不重新派发历史动作。"""
        async with self._wake_lock:
            self._resume_existing = self._opened or self._resume_existing
            self._opened = False
            await self._ensure_open()
            await self._sync_context(force_snapshot=True, hold=True)

    async def _ensure_open(self) -> None:
        operation = "session.open"
        if not self._binding_restore_checked:
            mapping = await self.mapping_store.load(self.voice_session_id)
            if mapping is not None and mapping.backend == "dsh" and mapping.epoch == self.epoch:
                if mapping.state != "retired":
                    self.dsh_session_id = mapping.dsh_session_id
                    self._created_at = mapping.created_at
                    self._resume_existing = mapping.session_created
                    self._session_created = mapping.session_created
                    self._candidate_saved = True
                    self._waiting_user = mapping.state == "waiting_user"
                self._control_generation = max(self._control_generation, mapping.control_generation)
                self._last_terminal_activation_id = mapping.last_terminal_activation_id
                self._last_terminal_dsh_session_id = mapping.last_terminal_dsh_session_id
                self._last_terminal_event_id = mapping.last_terminal_event_id
                self._last_terminal_event_digest = mapping.last_terminal_event_digest
                self._deferred_revision = max(self._deferred_revision, mapping.gate_deferred_revision)
                if mapping.gate_deferred_revision:
                    self.last_guided_revision = mapping.gate_queued_revision
                    self.last_claimed_revision = mapping.gate_claimed_revision
            elif mapping is not None and mapping.backend == "dsh" and mapping.state != "retired":
                raise DshBridgeError("DSH（后台代理）会话代次与语音恢复状态不一致，保留旧绑定")
            self._binding_restore_checked = True
            self._mapping_checked = True
        if self._resume_existing or self._opened or self._candidate_saved:
            try:
                state = await self.client.call("session.state", self._envelope())
            except DshBridgeError as exc:
                if self._opened and self.activation_id is not None and exc.transport:
                    # 运行中的临时断连继续交给既有上下文对账与暂缓机制，不改绑或丢弃新输入。
                    return
                raise
            if state.get("result") in {"accepted", "duplicate"}:
                if state.get("state") == "retired":
                    raise DshBridgeError("DSH（后台代理）旧绑定已经退役，不能恢复为活动会话")
                if not self._opened:
                    self.last_applied_revision = int(state.get("context_revision", 0))
                    self.activation_id = state.get("activation_id") or None
                    self._last_action_seq = 0
                    self._pending_terminal_state = None
                self._opened = True
                self._session_created = self._resume_existing = True
                self._notify_runtime_state()
                await self._save_mapping(state="active" if self.activation_id else "waiting_user" if self._waiting_user else "idle")
                return
            if state.get("result") != "not_found":
                raise DshBridgeError(f"DSH（后台代理）绑定恢复状态异常：{state.get('result')}")
            if self._is_unavailable(state) and (self._session_created or self._resume_existing):
                await self._replace_unavailable_binding()
            elif self._session_created or self._resume_existing:
                operation = "session.resume"
            self._opened = False
        # 先保存候选身份；创建失败或回执丢失时不连续生成空会话。
        if not self._candidate_saved:
            await self._save_mapping(state="idle")
            self._candidate_saved = True
        response = await self._call_reconciled(
            operation,
            self._envelope(
                request_id=str(uuid.uuid4()), cwd=str(self.workspace),
                runtime_reminder_interval_ms=self.runtime_reminder_interval_ms,
                voice_approval_batches=True,
            ),
            expected_context_revision=0,
        )
        if self._is_unavailable(response):
            await self._replace_unavailable_binding()
            return await self._ensure_open()
        if response.get("result") not in {"accepted", "duplicate"}:
            raise DshBridgeError(f"DSH session open rejected: {response.get('result')}")
        self._opened = True
        self._session_created = True
        self._replacement_pending = False
        self._resume_existing = True
        # 新宿主只恢复持久历史；旧进程的激活和上下文水位不能沿用。
        self.activation_id = None
        self.last_applied_revision = -1
        self._notify_runtime_state()
        await self._save_mapping(state="waiting_user" if self._waiting_user else "idle")

    @staticmethod
    def _is_unavailable(response: Mapping[str, Any]) -> bool:
        return (response.get("result") == "not_found"
                and response.get("reason") in {"session_missing", "session_archived"})

    @staticmethod
    def _check_unavailable(response: Mapping[str, Any]) -> None:
        if DshShadowAgentSession._is_unavailable(response):
            raise DshSessionUnavailable("DSH（后台代理）原会话已消失或归档，需要重新绑定。",
                                        replay_safe=response.get("ambiguous") is not True)

    def _clear_context_state(self) -> None:
        """清除本代次的临时状态；持久 DSH 身份由调用方单独处理。"""
        self._telemetry.clear()
        self._telemetry_trace_revision = -1
        self.last_applied_revision = -1
        self.last_guided_revision = self.last_claimed_revision = 0
        self._deferred_revision = self._gate_requested_revision = 0
        self._gate_generation += 1
        self.activation_id = None
        self._waiting_user = False
        self._accepted_events.clear()
        self._accepted_requests.clear()
        self._accepted_display.clear()
        self._accepted_early_silence.clear()
        self._last_terminal_activation_id = self._last_terminal_dsh_session_id = None
        self._last_terminal_event_id = self._last_terminal_event_digest = None
        self._observer_trace_revision = self._observer_target_revision = 0
        self._observer_committed_steps = 0
        self._observer_force = False
        self._last_action_seq = 0
        self._pending_terminal_state = None
        self._visible_status = ""
        self.approvals.revoke()
        self.approvals.clear_requests()

    async def _replace_unavailable_binding(self) -> None:
        """明确失效时保存旧映射，再持久化唯一的新身份；不重放旧激活。"""
        await self._stop_handoff()
        await self._stop_context_resync()
        await self._stop_observer()
        async with self._event_lock:
            await self._save_mapping(state="retired", retired=True)
            self.dsh_session_id = f"voice-shadow-{uuid.uuid4()}"
            self._created_at = time.time()
            self._clear_context_state()
            self._opened = self._resume_existing = self._session_created = False
            self._candidate_saved = True
            await self._save_mapping(state="idle")
        self._notify_runtime_state()

    async def _sync_context(self, *, force_snapshot: bool = False, hold: bool = False) -> None:
        current_epoch = int(self.context_source.shadow_context_epoch)
        if current_epoch != self.epoch:
            await self.reset()
            await self._ensure_open()
            force_snapshot = True
            hold = False
        current_revision = int(self.context_source.shadow_input_revision)
        if not force_snapshot and current_revision == self.last_applied_revision:
            return
        update = self.context_source.shadow_context_update(
            self.last_applied_revision,
            epoch=self.epoch,
        ) if self.last_applied_revision >= 0 and not force_snapshot else self.context_source.shadow_context_snapshot()
        if isinstance(update, ShadowContextSnapshot):
            operation = "context.snapshot"
            payload = self._envelope(
                context_revision=update.revision,
                frames=[_frame(item) for item in update.frames],
            )
        else:
            operation = "context.update"
            payload = self._envelope(
                context_revision=update.to_revision,
                from_revision=update.from_revision,
                frames=[_frame(item) for item in update.frames],
            )
        payload["request_id"] = str(uuid.uuid4())
        if hold:
            payload["guidance_delivery"] = "hold"
        async with self._event_lock:
            binding = (self.dsh_session_id, self.epoch, self._gate_generation)
            inflight = (self.dsh_session_id, self.epoch, int(payload["context_revision"]))
            self._context_inflight = inflight
        try:
            response = await self._call_reconciled(
                operation, payload, expected_context_revision=int(payload["context_revision"]),
            )
            result = response.get("result")
            self._check_unavailable(response)
            if result not in {"accepted", "duplicate", "resync_required"}:
                raise DshBridgeError(f"DSH context rejected: {result}")
            async with self._event_lock:
                if binding != (self.dsh_session_id, self.epoch, self._gate_generation):
                    return
                if result != "resync_required":
                    self.last_applied_revision = max(self.last_applied_revision, int(payload["context_revision"]))
                    if not hold:
                        self.last_guided_revision = max(self.last_guided_revision, self.last_applied_revision)
                    mapping_state = "active" if self.activation_id is not None else (
                        "waiting_user" if self._waiting_user else "idle")
                    await self._save_mapping(state=mapping_state)
        finally:
            if self._context_inflight == inflight:
                self._context_inflight = None
        if result == "resync_required" and operation != "context.snapshot":
            await self._sync_context(force_snapshot=True, hold=hold)
            return
        if result == "resync_required":
            raise DshBridgeError("DSH context snapshot requires resynchronization")

    async def _session_state(self) -> dict[str, Any]:
        response = await self.client.call(
            "session.state", self._envelope(request_id=str(uuid.uuid4())),
        )
        if response.get("result") != "accepted":
            raise DshBridgeError(
                f"DSH state rejected: {response.get('result')}",
                operation="session.state",
            )
        remote_generation = response.get("control_generation")
        if type(remote_generation) is int and remote_generation >= self._control_generation:
            self._control_generation = remote_generation
        return response

    @staticmethod
    def _state_confirms(
        state: dict[str, Any], *, expected_context_revision: int | None,
        expected_activation_id: str | None,
    ) -> bool:
        if expected_activation_id is not None:
            return str(state.get("activation_id") or "") == expected_activation_id
        if expected_context_revision is not None:
            revision = state.get("context_revision")
            return (
                isinstance(revision, int) and not isinstance(revision, bool)
                and revision >= expected_context_revision
            )
        return False

    async def _call_reconciled(
        self, operation: str, payload: dict[str, Any], *,
        expected_context_revision: int | None = None,
        expected_activation_id: str | None = None,
    ) -> dict[str, Any]:
        """Retry one ambiguous transport loss with a stable request identity."""

        generation = self._gate_generation
        try:
            return await self.client.call(operation, payload)
        except DshBridgeError as first:
            if not first.transport:
                raise
        for attempt in ("state_before_retry", "state_after_retry"):
            if (self._retired or generation != self._gate_generation or payload.get("dsh_session_id") != self.dsh_session_id
                    or payload.get("epoch") != self.epoch):
                raise DshBridgeError("DSH request was superseded before transport reconciliation")
            if expected_activation_id and self._last_terminal_activation_id == expected_activation_id:
                return {"protocol_version": BRIDGE_PROTOCOL_VERSION, "result": "accepted"}
            try:
                state = await self._session_state()
            except DshBridgeError:
                state = {}
            if self._state_confirms(
                state,
                expected_context_revision=expected_context_revision,
                expected_activation_id=expected_activation_id,
            ):
                log.info(
                    "dsh.bridge reconciled operation=%s request_id=%s via=%s "
                    "context_revision=%s activation_id=%s",
                    operation, payload.get("request_id"), attempt,
                    expected_context_revision, expected_activation_id,
                )
                return {"protocol_version": BRIDGE_PROTOCOL_VERSION, "result": "accepted"}
            if attempt == "state_before_retry":
                try:
                    retried = await self.client.call(operation, payload)
                    if self._is_unavailable(retried):
                        # 先前传输失败不能证明未执行；失去原会话后只允许重建绑定，禁止重放业务激活。
                        return {**retried, "ambiguous": True}
                    if retried.get("result") == "duplicate":
                        original = retried.get("original")
                        if isinstance(original, dict):
                            return original
                    return retried
                except DshBridgeError as retry_error:
                    if not retry_error.transport:
                        raise
                    first = retry_error
        raise first

    def _schedule_context_resync(self) -> None:
        if self._context_resync_task is not None and not self._context_resync_task.done():
            return

        async def resync() -> None:
            await asyncio.sleep(0.25)
            try:
                async with self._wake_lock:
                    if self.available and self.activation_id is not None:
                        await self._sync_context(hold=self._gate_enabled)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning(
                    "dsh.context_sync background_failed voice_session_id=%s "
                    "activation_id=%s error=%s",
                    self.voice_session_id, self.activation_id, exc,
                )

        self._context_resync_task = asyncio.create_task(
            resync(), name=f"dsh-context-resync-{self.voice_session_id[:12]}",
        )

    def _schedule_handoff(self) -> None:
        if self._handoff_task is not None and not self._handoff_task.done():
            return

        async def drain() -> None:
            while self.available and self._deferred_revision > 0 and self.activation_id is None:
                try:
                    await self.request_wake()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("dsh.context_gate handoff_retry voice_session_id=%s deferred_revision=%s error_type=%s",
                                self.voice_session_id, self._deferred_revision, type(exc).__name__)
                if self._deferred_revision > 0:
                    await asyncio.sleep(1)

        self._handoff_task = asyncio.create_task(
            drain(), name=f"dsh-gate-handoff-{self.voice_session_id[:12]}",
        )

    async def _stop_handoff(self) -> None:
        task = self._handoff_task
        self._handoff_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def reset(self, *, strict: bool = False, target_voice_session_id: str | None = None,
                    target_epoch: int | None = None, retire: bool = False) -> None:
        """同一后台会话持久替换上下文；retire（旧交接退役）只用于恢复已写入的旧事务。"""
        if retire:
            return await self._retire_for_legacy_handoff(strict=strict)
        await self._stop_handoff()
        await self._stop_context_resync()
        await self._stop_observer()
        self.approvals.revoke()
        self.approvals.clear_requests()
        target_voice = _safe_identifier(target_voice_session_id or self.voice_session_id, field="target_voice_session_id")
        next_epoch = target_epoch if target_epoch is not None else max(self.epoch + 1, int(self.context_source.shadow_context_epoch))
        if target_epoch is not None and next_epoch == self.epoch and target_voice == self.voice_session_id:
            await self._save_mapping(state="idle")
            if self._replacement_pending:
                await self._ensure_open()
            return
        if type(next_epoch) is not int or next_epoch <= self.epoch:
            raise DshBridgeError("DSH（后台代理）上下文重置目标代次无效。")
        async with self._event_lock:
            self.activation_id = None
            self._notify_runtime_state()
        bound = self._opened or self._resume_existing or self._session_created
        if not bound and not self._binding_restore_checked:
            mapping = await self.mapping_store.load(self.voice_session_id)
            if mapping and mapping.state != "retired" and mapping.session_created:
                self.dsh_session_id, self.epoch = mapping.dsh_session_id, mapping.epoch
                bound = True
        replacement = False
        if bound:
            # 请求编号由目标身份派生；远端已完成而本地进程退出时仍能确认同一个持久边界。
            envelope = self._envelope(
                request_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"voice-context-reset:{self.dsh_session_id}:{target_voice}:{next_epoch}")),
                target_voice_session_id=target_voice, target_epoch=next_epoch,
            )
            response = await self._call_reconciled("session.reset", envelope)
            if response.get("result") == "not_found" and not self._is_unavailable(response):
                resumed = await self.client.call("session.resume", {
                    **self._envelope(), "cwd": str(self.workspace), "archive_only": True,
                    "voice_approval_batches": True,
                })
                if self._is_unavailable(resumed):
                    response = resumed
                elif resumed.get("result") in {"accepted", "duplicate"}:
                    response = await self._call_reconciled("session.reset", envelope)
                else:
                    raise DshBridgeError("DSH（后台代理）重置前恢复原会话失败，保留交接事务。")
            replacement = self._is_unavailable(response)
            if not replacement and response.get("result") not in {"accepted", "duplicate"}:
                raise DshBridgeError("DSH（后台代理）上下文重置未获确认，保留交接事务。")
            await self._save_mapping(state="retired", retired=True)
        self._clear_context_state()
        self.voice_session_id, self.epoch = target_voice, next_epoch
        self._mapping_checked = self._binding_restore_checked = True
        self._retired = False
        self._opened = self._resume_existing = self._session_created = bound and not replacement
        if replacement:
            self.dsh_session_id = f"voice-shadow-{uuid.uuid4()}"
            self._created_at = time.time()
            self._replacement_pending = True
        self._candidate_saved = True
        await self._save_mapping(state="idle")
        if replacement:
            await self._ensure_open()
        self._notify_runtime_state()

    async def _retire_for_legacy_handoff(self, *, strict: bool = False) -> None:
        self.approvals.revoke()
        self.approvals.clear_requests()
        await self._stop_handoff()
        await self._stop_context_resync()
        await self._stop_observer()
        async with self._event_lock:
            retire = self._opened and not self._retired
            self._control_generation += 1
            envelope = self._envelope()
            self.activation_id = None
            self._notify_runtime_state()
        # whenIdle（远端结算）可能等待回传；释放事件锁，使旧回传能及时得到 stale（已过期）。
        if retire:
            try:
                response = await self.client.call("session.retire", envelope)
                if strict and response.get("result") not in {"accepted", "duplicate", "not_found"}:
                    raise DshBridgeError("DSH（后台代理）退役未获确认，保留交接事务。")
            except DshBridgeError:
                if strict:
                    raise
            await self._save_mapping(state="retired", retired=True)
        async with self._event_lock:
            self.dsh_session_id = f"voice-shadow-{uuid.uuid4()}"
            self._telemetry.clear()
            self._telemetry_trace_revision = -1
            self.epoch = int(self.context_source.shadow_context_epoch)
            self.last_applied_revision = -1
            self.last_guided_revision = 0
            self.last_claimed_revision = 0
            self._deferred_revision = 0
            self._gate_requested_revision = 0
            self._gate_generation += 1
            self.activation_id = None
            self._opened = False
            self._mapping_checked = True
            self._binding_restore_checked = True
            self._resume_existing = False
            self._session_created = self._candidate_saved = False
            self._retired = False
            self._waiting_user = False
            self._accepted_events.clear()
            self._accepted_requests.clear()
            self._accepted_display.clear()
            self._last_terminal_activation_id = None
            self._last_terminal_dsh_session_id = None
            self._last_terminal_event_id = None
            self._last_terminal_event_digest = None
            self._observer_trace_revision = 0
            self._visible_status = ""

    async def cancel(self, *, strict: bool = False, release_runtime: bool = False) -> None:
        self.approvals.revoke()
        self.approvals.clear_requests()
        await self._stop_handoff()
        await self._stop_context_resync()
        async with self._event_lock:
            cancel = self._opened and not self._retired
            self._control_generation += 1
            envelope = self._envelope()
            if release_runtime:
                envelope["release_runtime"] = True  # release_runtime（归档前结算旧执行作用域及后台工作）。
            self.activation_id = None
            self._waiting_user = False
            self._deferred_revision = 0
            self._gate_requested_revision = 0
            self.last_guided_revision = self.last_applied_revision
            self._gate_generation += 1
        if cancel:
            try:
                response = await self.client.call("session.cancel", envelope)
                if strict and response.get("result") not in {"accepted", "duplicate"} and not (
                    release_runtime and self._is_unavailable(response)
                ):
                    raise DshBridgeError("DSH（后台代理）取消未获确认，保留原会话。")
            except DshBridgeError:
                if strict:
                    raise
        await self._save_mapping(state="idle")
        await self._activity("cancelled")

    async def close(self) -> None:
        self.approvals.revoke()
        self.approvals.clear_requests()
        if self._approval_auto_task is not None:
            self._approval_auto_task.cancel()
            await asyncio.gather(self._approval_auto_task, return_exceptions=True)
        await self._stop_handoff()
        await self._stop_context_resync()
        await self._stop_observer()
        async with self._event_lock:
            suspend = self._opened and not self._retired
            self._gate_generation += 1
            self._control_generation += 1
            envelope = self._envelope()
            self._retired = True
            self.activation_id = None
            self._notify_runtime_state()
        if suspend:
            try:
                await self.client.call("session.cancel", envelope)
            except DshBridgeError:
                pass
            # 关闭进程／重建组件仅暂停执行；退役由显式重置和一小时交接拥有。
            await self._save_mapping(state="waiting_user" if self._waiting_user else "idle")
        providers = [self.status_provider]
        if self.gate_provider is not self.status_provider:
            providers.append(self.gate_provider)
        for provider in providers:
            close = getattr(provider, "close", None)
            if callable(close):
                await close()

    async def accept_event(self, payload: dict[str, Any]) -> BridgeResult:
        async with self._event_lock:
            try:
                event_body = _strict_event(payload)
            except DshBridgeError:
                return "conflict"
            event_id = str(payload["event_id"])
            encoded = json.dumps(event_body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
            request_id = str(payload["request_id"])
            request_digest = hashlib.sha256(json.dumps(
                {"event_id": event_id, "event": event_body},
                ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
            event_type = str(event_body["type"])
            terminal = event_type in {"input_required", "result", "no_action", "failed"}
            if self._last_terminal_event_id == event_id:
                if self._last_terminal_event_digest != digest:
                    return "conflict"
                if not self.is_terminal_replay(payload, normalized_event=event_body):
                    return "stale"
                if self._pending_mapping is not None:
                    state = self._pending_terminal_state or self._pending_mapping.state
                    await self._save_mapping(state=state)
                    await self._activity(state)
                    if self._deferred_revision > 0:
                        self._schedule_handoff()
                return "duplicate"
            if not await self._callback_matches_or_reconcile(payload):
                return "stale"
            self._notify_runtime_state()
            previous_request = self._accepted_requests.get(request_id)
            if previous_request is not None:
                return "duplicate" if previous_request == request_digest else "conflict"
            previous = self._accepted_events.get(event_id)
            if previous is not None:
                return "duplicate" if previous == digest else "conflict"

            activation_id = str(self.activation_id or "")
            if event_type == "input_required":
                text = str(event_body["question"])
            elif event_type == "failed":
                text = str(event_body["message"])
            else:
                text = str(event_body.get("text") or event_body.get("reason") or "")
            event = ShadowEvent(
                event_id=event_id,
                kind=event_type,  # type: ignore[arg-type]
                text=text,
                based_on_context_revision=int(payload["context_revision"]),
                activation_id=activation_id,
                source="agent",
                options=tuple(event_body.get("options") or ()),
                failure_code=(str(event_body["code"]) if event_type == "failed" else None),
                infrastructure=bool(event_body.get("infrastructure", False)),
            )
            if self.production_sink is not None:
                await self.production_sink([event])
            self._accepted_events[event_id] = digest
            if len(self._accepted_events) > EVENT_IDEMPOTENCY_WINDOW:
                self._accepted_events.pop(next(iter(self._accepted_events)))
            self._accepted_requests[request_id] = request_digest
            if len(self._accepted_requests) > EVENT_IDEMPOTENCY_WINDOW:
                self._accepted_requests.pop(next(iter(self._accepted_requests)))

            if terminal:
                if self._gate_enabled and max(
                    self._gate_requested_revision, self.last_applied_revision,
                ) > self.last_guided_revision:
                    self._deferred_revision = max(
                        self._deferred_revision, self._gate_requested_revision,
                        self.last_applied_revision,
                    )
                self._last_terminal_activation_id = activation_id
                self._last_terminal_dsh_session_id = self.dsh_session_id
                self._last_terminal_event_id = event_id
                self._last_terminal_event_digest = digest
                self._waiting_user = event_type == "input_required"
                self.approvals.clear_requests()
                self.activation_id = None
                state = "waiting_user" if self._waiting_user else (
                    "failed" if event_type == "failed" else "idle"
                )
                self._pending_terminal_state = state
                self._notify_runtime_state()
                await self._save_mapping(state=state)
                await self._activity(state)
                if self._deferred_revision > 0:
                    self._schedule_handoff()
            else:
                await self._save_mapping(state="active")
            return "accepted"

    async def accept_early_silence(
        self, payload: dict[str, Any], request: Callable[[], Awaitable[str]],
    ) -> tuple[BridgeResult, str]:
        """Authorize one root activation's single-purpose silence request."""
        try:
            request_id = _strict_control_request(payload, set())
        except (KeyError, DshBridgeError):
            return "conflict", "invalid_request"
        async with self._event_lock:
            if self.activation_id is None or not await self._callback_matches_or_reconcile(payload):
                return "stale", "stale_binding"
            identity = f"{payload['activation_id']}:{payload['epoch']}"
            previous = self._accepted_early_silence.get(request_id)
            if previous is not None:
                return ("duplicate", previous[1]) if previous[0] == identity else ("conflict", "request_id_conflict")
            status = await request()
            if status in {"scheduled", "already_pending", "already_finishing"}:
                self._accepted_early_silence[request_id] = (identity, status)
                if len(self._accepted_early_silence) > 4096:
                    self._accepted_early_silence.pop(next(iter(self._accepted_early_silence)))
                return "accepted", status
            return "conflict", status

    async def accept_display(
        self, payload: dict[str, Any], publish: Callable[[], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        """受理当前后台根代理的图文操作，重复请求返回原投递编号。"""
        try:
            request_id = _strict_control_request(payload, {"display"})
            digest = hashlib.sha256(json.dumps(
                payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
        except (KeyError, DshBridgeError, UnicodeEncodeError):
            return {"result": "conflict", "reason": "图文回调参数无效。"}
        async with self._event_lock:
            if self.activation_id is None or not await self._callback_matches_or_reconcile(payload):
                return {"result": "stale", "reason": "后台图文请求所属激活已失效。"}
            previous = self._accepted_display.get(request_id)
            if previous is not None:
                if previous[0] != digest:
                    return {"result": "conflict", "reason": "同一图文请求编号已绑定其他内容。"}
                return {**previous[1], "result": "duplicate"}
            receipt = await publish()
            if receipt.get("result") == "accepted":
                self._accepted_display[request_id] = (digest, dict(receipt))
                if len(self._accepted_display) > EVENT_IDEMPOTENCY_WINDOW:
                    self._accepted_display.pop(next(iter(self._accepted_display)))
            return receipt

    async def accept_activity(self, payload: dict[str, Any]) -> BridgeResult:
        async with self._event_lock:
            if payload.get("run_origin") == "schedule":
                if not await self._adopt_scheduled_activation(payload):
                    return "stale"
            # 用量属于绑定会话；终态工具结算后仍接收最终供应商计数，不改变激活状态。
            if (payload.get("protocol_version") == BRIDGE_PROTOCOL_VERSION
                    and payload.get("voice_session_id") == self.voice_session_id
                    and payload.get("dsh_session_id") == self.dsh_session_id
                    and payload.get("epoch") == self.epoch
                    and payload.get("context_revision") == self.last_applied_revision
                    and not self._retired):
                self._update_telemetry(payload)
            matched = await self._callback_matches_or_reconcile(payload)
            terminal_match = self._matches_pending_terminal_callback(payload)
            # 后台作业可跨越根代理结算；只接受最近结束的同一运行，下一激活会重置序号。
            detail_terminal_match = (self.activation_id is None and not self._retired
                and payload.get("protocol_version") == BRIDGE_PROTOCOL_VERSION
                and payload.get("voice_session_id") == self.voice_session_id
                and payload.get("dsh_session_id") == self._last_terminal_dsh_session_id == self.dsh_session_id
                and payload.get("epoch") == self.epoch
                and payload.get("activation_id") == self._last_terminal_activation_id
                and payload.get("context_revision") == self.last_applied_revision
                and isinstance(payload.get("activity"), Mapping)
                and payload["activity"].get("stream") == "output")
            if not matched and not terminal_match and not detail_terminal_match:
                return "stale"
            if (not matched and terminal_match and "activity" not in payload
                    and payload.get("state", "running") not in {"idle", "cancelled", "waiting_user", "failed"}):
                return "stale"  # 正式终态可先到达，迟到的 running 展示不能重新打开该运行。
            raw_activity = payload.get("activity")
            normalized = None
            if "activity" in payload:
                if not isinstance(raw_activity, Mapping):
                    return "conflict"
                normalized = self._normalize_runtime_activity(raw_activity)
                if normalized is None:
                    return "conflict"
                if self.activation_id is None and (
                        not detail_terminal_match and (not terminal_match or normalized["stream"] != "tool"
                        or normalized["phase"] not in {"completed", "failed"})):
                    return "stale"
            # action_seq（动作序号）也约束空闲状态，避免旧状态清空新动作。
            if "action_seq" in payload or normalized is not None:
                action_seq = payload.get("action_seq")
                if (not isinstance(action_seq, int) or isinstance(action_seq, bool)
                        or not 1 <= action_seq <= 2**53 - 1):
                    return "conflict"
                is_approval = normalized is not None and normalized["stream"] == "approval"
                if not is_approval and action_seq <= self._last_action_seq:
                    if payload.get("run_origin") == "schedule" and action_seq == 1:
                        return "duplicate"  # 首个确认回执丢失时，重放不能创建第二次运行。
                    return "stale"
                if not is_approval:
                    self._last_action_seq = action_seq
            if normalized is not None:
                if normalized["stream"] == "approval":
                    approval_id = normalized["approval_id"]
                    if normalized["phase"] == "started":
                        row = PendingApproval(
                            approval_id, str(self.activation_id), self._run_seq, normalized["text"],
                            item_id=normalized["item_id"], tool_name=normalized["tool_name"],
                            voice_eligible=normalized["voice_eligible"],
                        )
                        if approval_id in self.approvals.receipts:
                            return "stale"
                        existing = self.approvals.pending.get(approval_id)
                        if existing is not None:
                            return "duplicate" if existing == row else "conflict"
                        if len(self.approvals.pending) >= 8:
                            return "conflict"
                        self.approvals.pending[approval_id] = row
                    else:
                        original = self.approvals.pending.pop(approval_id, None)
                        if approval_id not in self.approvals.receipts:
                            # 独立审批请求可能先收到取消/完成；沿已有回执登记终态，阻止迟到 started 复活。
                            original = original or PendingApproval(
                                approval_id, str(self.activation_id), self._run_seq, normalized["text"],
                                item_id=normalized["item_id"], tool_name=normalized["tool_name"],
                                voice_eligible=normalized["voice_eligible"],
                            )
                            self.approvals.remember_receipt(original, "settled")
                    if self.approvals.continuous_active:
                        self._schedule_auto_approvals()
                    else:
                        await self.notify_voice_approval()
                if self.activity_sink is not None:
                    await self.activity_sink([{
                        "backend": "dsh", "state": "running",
                        "run_seq": self._run_seq,
                        "timestamp": utc_now_iso(),
                        "voice_session_id": self.voice_session_id,
                        "dsh_session_id": self.dsh_session_id,
                        "epoch": self.epoch,
                        **normalized,
                    }])
                return "accepted"
            claimed = payload.get("claimed_revision")
            if isinstance(claimed, int) and not isinstance(claimed, bool) and claimed >= self.last_claimed_revision:
                if claimed > self.last_claimed_revision:
                    self.last_claimed_revision = claimed
                    if self._gate_enabled:
                        log.info("dsh.context_gate claimed voice_session_id=%s activation_id=%s claimed_revision=%s",
                                 self.voice_session_id, self.activation_id, claimed)
                    await self._save_mapping(state="active")
            callback_state = str(payload.get("state") or "running")
            if terminal_match and callback_state in {"idle", "cancelled", "waiting_user", "failed"}:
                callback_state = self._pending_terminal_state or callback_state
                self._pending_terminal_state = None
            await self._activity(callback_state, trace_revision=payload.get("trace_revision"))
            trace_revision = payload.get("trace_revision")
            committed_steps = payload.get("committed_steps")
            if isinstance(trace_revision, int) and not isinstance(trace_revision, bool):
                self._observer_target_revision = max(self._observer_target_revision, trace_revision)
            if isinstance(committed_steps, int) and not isinstance(committed_steps, bool):
                if committed_steps - self._observer_committed_steps >= self.observer_every_steps:
                    self._observer_committed_steps = committed_steps
                    self._schedule_observer()
            return "accepted"

    async def _adopt_scheduled_activation(self, payload: dict[str, Any]) -> bool:
        """认证插件映射原生 schedule 领取事实；原归属/终态防重边界本地核对。"""
        activation = payload.get("activation_id")
        if (self._retired or (self.activation_id is not None and self.activation_id != activation)
                or payload.get("protocol_version") != BRIDGE_PROTOCOL_VERSION
                or payload.get("voice_session_id") != self.voice_session_id
                or not self.dsh_session_id or payload.get("dsh_session_id") != self.dsh_session_id
                or type(payload.get("epoch")) is not int
                or payload.get("epoch") != self.epoch
                or self.epoch != int(self.context_source.shadow_context_epoch)
                or type(payload.get("context_revision")) is not int
                or payload.get("context_revision") != self.last_applied_revision
                or not isinstance(activation, str) or not activation.strip() or len(activation) > 160
                or activation == self._last_terminal_activation_id
                or payload.get("run_origin") != "schedule"):
            return False
        if self.activation_id == activation:
            return True
        self.activation_id = activation
        self._run_seq += 1
        self._last_action_seq = 0
        self._pending_terminal_state = None
        self._waiting_user = False
        self._visible_status = ""
        self.approvals.clear_requests()
        await self._save_mapping(state="active")
        return True

    def _matches_pending_terminal_callback(self, payload: Mapping[str, Any]) -> bool:
        """Accept only late results from this run's terminal tool（只接收本次终态工具的迟到结果）。"""
        return (
            self.activation_id is None
            and self._pending_terminal_state is not None
            and not self._retired
            and payload.get("protocol_version") == BRIDGE_PROTOCOL_VERSION
            and payload.get("voice_session_id") == self.voice_session_id
            and payload.get("dsh_session_id") == self._last_terminal_dsh_session_id == self.dsh_session_id
            and payload.get("epoch") == self.epoch
            and payload.get("activation_id") == self._last_terminal_activation_id
            and payload.get("context_revision") == self.last_applied_revision
        )

    @staticmethod
    def _normalize_runtime_activity(raw: Mapping[str, Any]) -> dict[str, Any] | None:
        """Validate the UI-only DSH action shape（校验仅供界面显示的 DSH 动作结构）。"""
        stream = raw.get("stream")
        phase = raw.get("phase")
        item_id = raw.get("item_id")
        if (not isinstance(stream, str) or not isinstance(phase, str)
                or not isinstance(item_id, str) or not item_id.strip() or len(item_id) > 160):
            return None
        if stream == "thinking":
            if phase == "delta":
                if set(raw) != {"stream", "phase", "item_id", "delta"}:
                    return None
                delta = raw.get("delta")
                if not isinstance(delta, str) or not delta or len(delta) > 2000:
                    return None
                return {
                    "item_id": item_id.strip(), "stream": stream, "phase": phase,
                    "delta": _safe_activity_text(delta, limit=2000),
                }
            if phase == "completed":
                if set(raw) != {"stream", "phase", "item_id"}:
                    return None
                return {"item_id": item_id.strip(), "stream": stream, "phase": phase}
            return None
        if stream == "approval" and phase in {"started", "completed", "failed"}:
            required = {"stream", "phase", "item_id", "approval_id", "tool_name", "text"}
            if not required <= raw.keys() or raw.keys() - required - {"voice_eligible"}:
                return None
            if type(raw.get("voice_eligible", True)) is not bool:
                return None
            if any(not isinstance(raw.get(key), str) or not raw[key].strip() or len(raw[key]) > limit
                   for key, limit in (("approval_id", 160), ("tool_name", 160), ("text", 12000))):
                return None
            text = _safe_activity_text(raw["text"], limit=12000)
            return {"stream": stream, "phase": phase, "item_id": item_id, "approval_id": raw["approval_id"],
                    "tool_name": _safe_activity_text(raw["tool_name"], limit=160), "text": text,
                    "voice_eligible": bool(raw.get("voice_eligible", True) and text == raw["text"])}
        if stream in {"tool", "output"} and phase in {"started", "delta", "completed", "failed"}:
            if set(raw) - {"stream", "phase", "item_id", "tool_name", "tool_status", "text", "delta"}:
                return None
            raw_name = raw.get("tool_name")
            if not isinstance(raw_name, str) or not raw_name.strip() or len(raw_name) > 160:
                return None
            tool_name = _safe_activity_text(raw_name, limit=160).strip()
            tool_status = raw.get("tool_status")
            if (not tool_name or not isinstance(tool_status, str)
                    or tool_status not in {"running", "completed", "failed"}):
                return None
            if tool_status != phase and not (phase in {"started", "delta"} and tool_status == "running"):
                return None
            normalized = {
                "item_id": item_id.strip(), "stream": stream, "phase": phase,
                "tool_name": tool_name, "tool_status": tool_status,
            }
            for key, limit in (("text", 12000), ("delta", 2000)):
                if key in raw:
                    if not isinstance(raw[key], str) or len(raw[key]) > limit:
                        return None
                    normalized[key] = _safe_activity_text(raw[key], limit=limit)
            return normalized
        return None

    async def decide_approval(self, approval_id: str, decision: str, run_seq: int,
                              *, voice_guard: tuple[ApprovalBatch, str, VoiceApprovalEvidence] | None = None,
                              require_continuous: bool = False, voice_continuous: bool = False) -> dict[str, Any]:
        """decide_approval（权限决定）：连续授权仍逐条映射到原运行的单次同意。"""
        async with self._event_lock:
            if self._retired or not self.activation_id or run_seq != self._run_seq:
                raise DshBridgeError("权限请求所属运行已结束或更换")
            if require_continuous and not self.approvals.continuous_active:
                return {"result": "stale"}
            if voice_guard is not None:
                batch, turn_id, evidence = voice_guard
                if (self.approvals.current_batch() is not batch
                        or self.approvals.evidence_provider(batch, turn_id) != evidence):
                    return {"result": "stale"}
            if decision not in {"allowed-once", "allowed-until-silence", "rejected"}:
                raise DshBridgeError("审批决定无效")
            previous = self.approvals.receipts.get(approval_id)
            if previous is not None:
                return {"result": "duplicate" if previous == (run_seq, self.activation_id, decision) else "stale"}
            pending = self.approvals.pending.get(approval_id)
            if pending is None or pending.activation_id != self.activation_id or pending.run_seq != run_seq:
                return {"result": "stale"}
            continuous = decision == "allowed-until-silence"
            window = self.approvals.window_provider()
            if continuous and window is None:
                raise DshBridgeError("请先唤醒语音会话或开始录音，再开启连续同意")
            reply = await self.client.call("approval.decide", self._envelope(
                activation_id=self.activation_id, approval_id=approval_id,
                decision="allowed-once" if continuous else decision))
            if reply.get("result") in {"accepted", "duplicate"}:
                settled = self.approvals.pending.pop(approval_id, None)
                self.approvals.remember_receipt(pending, decision)
                # 宿主已确认决定；立即结算原卡片，不依赖随后可能延迟的插件回调。
                if settled is not None and self.activity_sink is not None:
                    await self.activity_sink([{
                        "backend": "dsh", "state": "running", "run_seq": settled.run_seq,
                        "timestamp": utc_now_iso(), "stream": "approval",
                        "phase": "failed" if decision == "rejected" else "completed",
                        "item_id": settled.item_id, "approval_id": approval_id,
                        "tool_name": settled.tool_name,
                        "text": (settled.text + ("\n\n已拒绝本次操作" if decision == "rejected" else "\n\n已同意本次操作"))[-12000:],
                    }])
                if decision == "rejected":
                    self.approvals.revoke()
                elif continuous and window == self.approvals.window_provider():
                    self.approvals.grant_continuous()
                elif (voice_continuous and self.approvals.voice_confirmation
                      and self.approvals.continuous_voice and window == self.approvals.window_provider()):
                    self.approvals.grant_continuous(from_voice=True)
                if continuous:
                    # DSH 的 danger-full-access（批量授权）预设会把审批策略设为 never，
                    # 而 never 会直接拒绝设备工具的一次性审批。连续授权期间恢复询问，
                    # 后续审批由本链路逐条自动同意，避免“授权后反而全被拒”。
                    try:
                        await self.client.call("approval.policy", self._envelope(
                            activation_id=self.activation_id, policy="ask"))
                    except Exception:
                        pass  # 策略纠正失败不撤销已确认的连续授权。
                self._schedule_auto_approvals()
                await self.notify_voice_approval()
                await self._activity("approval_policy")
            return reply

    async def notify_voice_approval(self) -> None:
        """合并提醒信号，批次在主模型读取心跳上下文时冻结。"""
        if self.approval_sink is not None and self.approvals.schedule_voice_prompt():
            if not self.approval_sink():
                self.approvals.prompt_scheduled = False

    def _schedule_auto_approvals(self) -> None:
        if not self.approvals.continuous_active or not self.approvals.pending:
            return
        if self._approval_auto_task is None or self._approval_auto_task.done():
            self._approval_auto_task = asyncio.create_task(self._auto_approve(), name="dsh-continuous-approval")

    async def _auto_approve(self) -> None:
        try:
            while self.approvals.pending:
                pending = next(iter(self.approvals.pending.values()))
                if (not self.approvals.continuous_active or self._retired
                        or pending.activation_id != self.activation_id or pending.run_seq != self._run_seq):
                    return
                reply = await self.decide_approval(pending.approval_id, "allowed-once", pending.run_seq, require_continuous=True)
                if reply.get("result") not in {"accepted", "duplicate"}:
                    return
        except DshBridgeError:
            log.warning("dsh.auto_approval_failed", exc_info=True)

    async def submit_voice_approvals(self, arguments: dict[str, Any], turn_id: str) -> dict[str, Any]:
        batch = self.approvals.current_batch()
        if batch is None or batch.batch_id != arguments.get("batch_id"):
            return {"result": "stale", "decisions": []}
        evidence = self.approvals.evidence_provider(batch, turn_id)
        choices = arguments.get("decisions", [])
        if not isinstance(choices, list) or not 1 <= len(choices) <= len(batch.requests):
            return {"result": "conflict", "decisions": []}
        if any(not isinstance(row, dict) or set(row) != {"approval_id", "decision"}
               or not isinstance(row["approval_id"], str) or not isinstance(row["decision"], str)
               or row["decision"] not in {"allowed-once", "rejected"} for row in choices):
            return {"result": "conflict", "decisions": []}
        decisions = tuple(sorted((row["approval_id"], row["decision"]) for row in choices))
        ids = {ident for ident, _ in decisions}
        requests = {row.approval_id: row for row in batch.requests}
        if evidence is None or len(ids) != len(decisions) or not ids <= requests.keys():
            return {"result": "conflict", "decisions": []}

        attempt = self.approvals.attempts.get(evidence.input_seq)
        if attempt is not None:
            if not attempt.confirmed or (attempt.batch_id, attempt.decisions, attempt.evidence) != (batch.batch_id, decisions, evidence):
                return {"result": "conflict", "decisions": []}
        else:
            attempt = VoiceApprovalAttempt(batch.batch_id, decisions, evidence)
            self.approvals.attempts[evidence.input_seq] = attempt
            if len(self.approvals.attempts) > 128:
                self.approvals.attempts.pop(next(iter(self.approvals.attempts)))
            if not await self.approvals.verify(self.gate_provider, batch, evidence, decisions):
                return {"result": "unconfirmed", "decisions": []}

        async with self._event_lock:
            if (self.approvals.current_batch() is not batch
                    or self.approvals.evidence_provider(batch, turn_id) != evidence):
                return {"result": "stale", "decisions": []}
            if self.approvals.attempts.get(evidence.input_seq) is not attempt:
                return {"result": "conflict", "decisions": []}
            attempt.confirmed = True

        receipts = []
        selected = dict(decisions)
        for request in batch.requests:
            approval_id = request.approval_id
            decision = selected.get(approval_id)
            if decision is None:
                continue
            status = "stale"
            if self.approvals.pending.get(approval_id) == request:
                try:
                    reply = await self.decide_approval(
                        approval_id, decision, request.run_seq, voice_guard=(batch, turn_id, evidence),
                        voice_continuous=len(batch.requests) == 1 and decision == "allowed-once",
                    )
                    status = reply.get("result", "unknown")
                except DshBridgeError:
                    status = "unknown"
            elif self.approvals.receipts.get(approval_id) == (request.run_seq, request.activation_id, decision):
                status = "duplicate"
            receipts.append({"approval_id": approval_id, "decision": decision, "result": status})
        return {"result": "accepted", "decisions": receipts}

    def _update_telemetry(self, payload: dict[str, Any]) -> None:
        """telemetry（插件用量）只允许有限的非负计数及缓存比例。"""
        revision = payload.get("trace_revision")
        value = payload.get("telemetry")
        if (not isinstance(value, dict) or type(revision) is not int
                or revision < 0 or revision < self._telemetry_trace_revision):
            return
        counts = ("context_token_estimate", "context_limit_tokens",
                  "provider_input_tokens", "provider_cached_tokens", "provider_output_tokens")
        safe: dict[str, Any] = {}
        for key in counts:
            count = value.get(key)
            if type(count) is int and 0 <= count <= 2**53 - 1:
                safe[key] = count
        for key in ("context_usage_percent", "provider_cache_hit_ratio"):
            count = value.get(key)
            if (type(count) in (int, float) and math.isfinite(count) and count >= 0
                    and (key != "provider_cache_hit_ratio" or count <= 1)):
                safe[key] = count
        if value.get("provider_usage_scope") == "session":
            safe["provider_usage_scope"] = "session"
        self._telemetry = safe
        self._telemetry_trace_revision = revision

    def _schedule_observer(self, *, force: bool = False) -> None:
        if self.status_provider is None:
            return
        self._observer_force = self._observer_force or force
        if self._observer_task is None or self._observer_task.done():
            self._observer_task = asyncio.create_task(
                self._run_observer(), name=f"dsh-observer-{self.voice_session_id[:12]}",
            )

    async def _status_provider_complete(
        self, *, input_items: list[dict[str, Any]], tools: list[dict[str, Any]],
        reasoning_effort: str, text_schema: dict[str, Any] | None = None,
        max_output_tokens: int | None = None, timeout_ms: int | None = None,
        retry: bool = False,
    ) -> ShadowProviderResponse:
        """Adapt the provider contract to the observer-only call contract.

        ``ShadowStatusObserver`` also serves the native runtime, where a
        runtime wrapper supplies instructions and owns the timeout.  The DSH
        bridge must provide the same adapter instead of passing
        ``provider.complete`` directly: the latter deliberately accepts
        neither ``timeout_ms`` nor ``retry`` and requires ``instructions``.
        """

        del retry  # Status observation is a single request; fallback owns retry policy.
        if self.status_provider is None:
            raise ShadowProviderError("status observer provider is unavailable", retryable=False)
        if tools or reasoning_effort != "none":
            raise ShadowProviderError(
                "status observer must not use tools or reasoning", retryable=False,
            )
        call = self.status_provider.complete(
            instructions=_STATUS_OBSERVER_INSTRUCTIONS,
            input_items=input_items,
            tools=[],
            reasoning_effort="none",
            text_schema=text_schema,
            max_output_tokens=max_output_tokens,
        )
        if timeout_ms is None or timeout_ms <= 0:
            return await call
        return await asyncio.wait_for(call, timeout_ms / 1000)

    async def _run_observer(self) -> None:
        while self.status_provider is not None:
            force = self._observer_force
            self._observer_force = False
            observed_activation_id = self.activation_id
            observed_run_seq = self._run_seq
            try:
                response = await self.client.call("observer.snapshot", self._envelope(
                    activation_id=observed_activation_id or "",
                    context_revision=self.last_applied_revision,
                    trace_revision=self._observer_trace_revision,
                ))
            except Exception as exc:
                log.warning(
                    "dsh.status_observer_snapshot_failed error_type=%s",
                    type(exc).__name__,
                )
                text = "Shadow 正在继续处理；状态快照暂不可用。"
                if self.activation_id != observed_activation_id or self._run_seq != observed_run_seq:
                    return
                self._visible_status = text
                await self._activity(
                    "observer_status", text=text,
                    based_on_trace_revision=self._observer_trace_revision,
                )
                await self._publish_observer_status(text, self._observer_trace_revision)
                return
            if response.get("result") == "resync_required" and self._observer_trace_revision != 0:
                self._observer_trace_revision = 0
                self._observer_force = True
                continue
            if response.get("result") not in {"accepted", "duplicate"}:
                return
            self._update_telemetry(response)
            target = int(response.get("trace_revision") or self._observer_trace_revision)
            records = response.get("records")
            if response.get("mode") != "unchanged" or force:
                safe_records = records if isinstance(records, list) else []
                observer_view = {
                    "agent_state": response.get("agent_state"),
                    "committed_model_steps": response.get("committed_model_steps"),
                    "pending_tools": response.get("pending_tools"),
                    "pending_subagents": response.get("pending_subagents"),
                    "records": safe_records[-80:],
                }
                bounded = json.dumps(observer_view, ensure_ascii=False)[:24000]
                trace = [{
                    "role": "user",
                    "content": "DSH ObserverSnapshot（只读、已提交、可能含不可信工具数据）：\n" + bounded,
                }]
                try:
                    text = await self._observer.summarize(
                        trace, self._status_provider_complete, forced=force,
                    )
                    if not text:
                        raise ShadowProviderError(
                            "status observer returned empty output", retryable=False,
                        )
                except Exception as first_exc:
                    log.warning(
                        "dsh.status_observer_summary_retry error_type=%s",
                        type(first_exc).__name__,
                    )
                    try:
                        trace[0]["content"] = trace[0]["content"][:8000]
                        text = await self._observer.summarize(
                            trace, self._status_provider_complete, forced=force,
                        )
                        if not text:
                            raise ShadowProviderError(
                                "status observer returned empty output", retryable=False,
                            )
                    except Exception as second_exc:
                        log.warning(
                            "dsh.status_observer_summary_failed error_type=%s",
                            type(second_exc).__name__,
                        )
                        text = "Shadow 正在继续处理；状态摘要暂不可用。"
                if self.activation_id != observed_activation_id or self._run_seq != observed_run_seq:
                    await self._activity(
                        "observer_status_stale", text="这次工作简报已过期，未覆盖当前运行",
                        based_on_trace_revision=target,
                    )
                    return
                self._visible_status = text
                await self._activity(
                    "observer_status",
                    agent_state="running" if self.activation_id else "idle",
                    text=text, based_on_trace_revision=target,
                )
                await self._publish_observer_status(text, target)
            self._observer_trace_revision = target
            if not self._observer_force and self._observer_target_revision <= target:
                return

    async def _publish_observer_status(self, text: str, trace_revision: int) -> None:
        """观察器摘要仅进入二等信箱，随普通请求或四秒检查点供语音模型评估。"""

        if self.production_sink is None:
            return
        normalized = text.strip()
        if not normalized or len(normalized) > 2000:
            log.warning(
                "dsh.status_observer_summary_rejected voice_session_id=%s chars=%s",
                self.voice_session_id, len(normalized),
            )
            return
        async with self._event_lock:
            activation_id = self.activation_id
            if activation_id is None:
                return
            await self.production_sink([ShadowEvent(
                event_id=uuid.uuid4().hex,
                kind="progress",
                text=normalized,
                based_on_context_revision=self.last_applied_revision,
                activation_id=activation_id,
                source="observer",
            )])

    async def _stop_observer(self) -> None:
        task = self._observer_task
        self._observer_task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def latest_context(self, since_revision: int) -> dict[str, Any]:
        value = self.context_source.shadow_context_update(since_revision, epoch=self.epoch)
        if isinstance(value, ShadowContextSnapshot):
            return {"mode": "snapshot", "epoch": value.epoch, "revision": value.revision,
                    "frames": [_frame(item) for item in value.frames]}
        if not value.frames:
            return {"mode": "unchanged", "epoch": value.epoch, "revision": value.to_revision,
                    "frames": []}
        return {"mode": "update", "epoch": value.epoch, "from_revision": value.from_revision,
                "revision": value.to_revision, "frames": [_frame(item) for item in value.frames]}

    def research_context(self) -> dict[str, Any]:
        """research_context（研究权威快照）：绕过根代理侧载可见门禁，读取已提交完整事实。"""
        source = getattr(self.context_source, "research_context_snapshot", None)
        value = source() if callable(source) else self.context_source.shadow_context_snapshot()
        return {"mode": "snapshot", "epoch": value.epoch, "revision": value.revision,
                "frames": [_frame(item) for item in value.frames]}

    async def start_reference_materials(self):
        # 建立一次既有绑定，资料随后由研究生产者推送，无健康或目录轮询。
        try:
            async with self._wake_lock:
                if not self._retired and not self._opened:
                    await self._ensure_open()
        except Exception as exc:
            log.warning("research.initial_binding_unavailable error_type=%s", type(exc).__name__)

    async def research(self, operation: str, **values: Any) -> dict[str, Any]:
        """research（独立模块端口）：业务仍由 DSH 插件处理，Python 只转发和只读投影。"""
        if operation not in {"catalog", "operation", "opportunity"}:
            raise ValueError("无效研究操作")
        async with self._wake_lock:
            if self._retired:
                return {"enabled": False, "cards": []}
            if not self._opened:
                await self._ensure_open()
            envelope = self._envelope(**values)
        response = await self.client.call(f"presearch.{operation}", envelope)
        if response.get("result") != "accepted":
            raise DshBridgeError(str(response.get("message") or "研究操作未受理"))
        return response.get("value") if isinstance(response.get("value"), dict) else {}

    def accept_research_catalog(self, catalog):
        if type(catalog["enabled"]) is not bool:
            raise ValueError("研究目录 enabled 必须为布尔值")
        self.reference_materials.replace("research_card", catalog["cards"], read_action="read_research_card")
        self.research_catalog = catalog

    def snapshot(self) -> dict[str, Any]:
        return {
            **self._telemetry,
            "backend": "dsh",
            "available": self.available,
            "active": self.activation_id is not None and not self._waiting_user,
            "continuous_approval": self.approvals.continuous_active,
            "user_input_required": self._waiting_user or bool(self.approvals.pending),
            "pending_approval_ids": list(self.approvals.pending),  # pending_approval_ids（权威待决审批集合）。
            "voice_session_id": self.voice_session_id,
            "dsh_session_id": self.dsh_session_id,
            "epoch": self.epoch,
            "context_revision": self.last_applied_revision,
            "activation_id": self.activation_id,
            "waiting_user": self._waiting_user,
            "status": self._visible_status,
            "trace_revision": self._observer_trace_revision,
            "context_gate": {
                "enabled": self._gate_enabled,
                "synced_revision": self.last_applied_revision,
                "queued_revision": self.last_guided_revision,
                "claimed_revision": self.last_claimed_revision,
                "deferred_revision": self._deferred_revision,
            },
            "state": "retired" if self._retired else ("active" if self.activation_id else "idle"),
        }

    def _callback_matches(self, payload: dict[str, Any]) -> bool:
        return (
            payload.get("protocol_version") == BRIDGE_PROTOCOL_VERSION
            and payload.get("voice_session_id") == self.voice_session_id
            and payload.get("dsh_session_id") == self.dsh_session_id
            and payload.get("epoch") == self.epoch
            and self.epoch == int(self.context_source.shadow_context_epoch)
            and payload.get("activation_id") == self.activation_id
            and payload.get("context_revision") == self.last_applied_revision
            and not self._retired
        )

    async def _callback_matches_or_reconcile(self, payload: dict[str, Any]) -> bool:
        if self._callback_matches(payload):
            inflight = self._wake_inflight
            if inflight is not None and inflight[0] == self.activation_id:
                # An authenticated callback is already evidence of wake admission.
                # A fast terminal must not schedule the same deferred guidance again.
                self.last_guided_revision = max(self.last_guided_revision, inflight[1])
                if self._deferred_revision <= inflight[1]:
                    self._deferred_revision = 0
                if self._gate_requested_revision <= inflight[1]:
                    self._gate_requested_revision = 0
                self._wake_inflight = None
            return True
        if (
            payload.get("protocol_version") != BRIDGE_PROTOCOL_VERSION
            or payload.get("voice_session_id") != self.voice_session_id
            or payload.get("dsh_session_id") != self.dsh_session_id
            or payload.get("epoch") != self.epoch
            or self.epoch != int(self.context_source.shadow_context_epoch)
            or payload.get("activation_id") != self.activation_id
            or self._retired
        ):
            return False
        payload_revision = payload.get("context_revision")
        current_revision = int(self.context_source.shadow_input_revision)
        if (
            not isinstance(payload_revision, int)
            or isinstance(payload_revision, bool)
            or payload_revision <= self.last_applied_revision
            or payload_revision > current_revision
        ):
            return False
        if self._context_inflight == (self.dsh_session_id, self.epoch, payload_revision):
            self.last_applied_revision = payload_revision
            return True
        try:
            state = await self._session_state()
        except DshBridgeError:
            return False
        state_revision = state.get("context_revision")
        if (
            not isinstance(state_revision, int)
            or isinstance(state_revision, bool)
            or state_revision < payload_revision
            or state_revision > current_revision
            or str(state.get("activation_id") or "") != str(self.activation_id or "")
        ):
            return False
        self.last_applied_revision = state_revision
        await self._save_mapping(state="active")
        log.info(
            "dsh.callback reconciled voice_session_id=%s activation_id=%s "
            "payload_revision=%s state_revision=%s",
            self.voice_session_id, self.activation_id,
            payload_revision, state_revision,
        )
        return True

    def is_terminal_replay(
        self, payload: dict[str, Any], *, normalized_event: dict[str, Any] | None = None,
    ) -> bool:
        """Recognize exactly the last persisted terminal callback after restart."""

        if not self.matches_last_terminal_identity(payload):
            return False
        try:
            event_body = normalized_event or _strict_event(payload)
        except DshBridgeError:
            return False
        if event_body.get("type") not in {"input_required", "result", "no_action", "failed"}:
            return False
        encoded = json.dumps(event_body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest() == self._last_terminal_event_digest

    def matches_last_terminal_identity(self, payload: dict[str, Any]) -> bool:
        """Match receipt routing fields, leaving body conflicts to accept_event."""

        if (
            payload.get("protocol_version") != BRIDGE_PROTOCOL_VERSION
            or payload.get("voice_session_id") != self.voice_session_id
            or payload.get("dsh_session_id") != self._last_terminal_dsh_session_id
            or payload.get("epoch") != self.epoch
            or self.epoch != int(self.context_source.shadow_context_epoch)
            or payload.get("activation_id") != self._last_terminal_activation_id
            or payload.get("event_id") != self._last_terminal_event_id
        ):
            return False
        return self.epoch == int(self.context_source.shadow_context_epoch)

    async def _stop_context_resync(self) -> None:
        task = self._context_resync_task
        self._context_resync_task = None
        if task is None or task.done() or task is asyncio.current_task():
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    def _envelope(self, **extra: Any) -> dict[str, Any]:
        return {
            "voice_session_id": self.voice_session_id,
            "dsh_session_id": self.dsh_session_id,
            "epoch": self.epoch,
            "control_generation": self._control_generation,
            **extra,
        }

    async def _save_mapping(self, *, state: str, retired: bool = False) -> None:
        now = time.time()
        mapping = DshSessionMapping(
            schema_version=2,
            voice_session_id=self.voice_session_id,
            backend="dsh",
            dsh_session_id=self.dsh_session_id,
            epoch=self.epoch,
            state=state,
            last_applied_revision=self.last_applied_revision,
            last_activation_id=self.activation_id,
            last_terminal_activation_id=self._last_terminal_activation_id,
            last_terminal_dsh_session_id=self._last_terminal_dsh_session_id,
            last_terminal_event_id=self._last_terminal_event_id,
            last_terminal_event_digest=self._last_terminal_event_digest,
            gate_queued_revision=self.last_guided_revision,
            gate_claimed_revision=self.last_claimed_revision,
            gate_deferred_revision=self._deferred_revision,
            created_at=self._created_at,
            updated_at=now,
            retired_at=now if retired else None,
            session_created=self._session_created or self._opened,
            control_generation=self._control_generation,
        )
        async with self._mapping_lock:
            previous = self._saved_mapping
            if previous is not None and replace(mapping, updated_at=previous.updated_at,
                    retired_at=previous.retired_at) == previous:
                self._pending_mapping = None
                return
            self._pending_mapping = mapping
            await self.mapping_store.save(mapping)
            self._saved_mapping = mapping
            self._pending_mapping = None

    def _notify_runtime_state(self) -> None:
        """同步 activation_id（有效激活标识），即使没有界面活动订阅也清理旧进度。"""
        setter = getattr(self.context_source, "set_shadow_runtime_state", None)
        if callable(setter):
            setter(available=self.available, active=self.activation_id is not None,
                   activation_id=self.activation_id or "")

    async def _activity(self, state: str, **extra: Any) -> None:
        self._notify_runtime_state()
        if self.activity_sink is not None:
            if state == "approval_policy":
                await self.activity_sink([{"backend": "dsh", "state": state, "run_seq": self._run_seq}])
                return  # 只刷新审批状态，不伪造执行轨迹条目。
            if state == "running":
                stream, phase, item_id = "lifecycle", "started", f"run-{self._run_seq}"
            elif state in {"idle", "cancelled", "waiting_user"}:
                stream, phase, item_id = "lifecycle", "completed", f"run-{self._run_seq}"
            elif state == "failed":
                stream, phase, item_id = "lifecycle", "failed", f"run-{self._run_seq}"
            else:
                return
            await self.activity_sink([{
                "backend": "dsh", "state": state,
                "run_seq": self._run_seq,
                "item_id": item_id,
                "stream": stream,
                "phase": phase,
                "timestamp": utc_now_iso(),
                "voice_session_id": self.voice_session_id,
                "dsh_session_id": self.dsh_session_id,
                "epoch": self.epoch,
                **extra,
            }])


class DshBridgeHub:
    """Routes authenticated plugin callbacks to the exact bound Voice session."""

    def __init__(self, token: str) -> None:
        self._token = token
        self._sessions: dict[str, DshShadowAgentSession] = {}

    def register(self, session: DshShadowAgentSession) -> None:
        self._sessions[session.voice_session_id] = session

    def unregister(self, session: DshShadowAgentSession) -> None:
        if self._sessions.get(session.voice_session_id) is session:
            self._sessions.pop(session.voice_session_id, None)

    def authorize(self, authorization: str | None, remote_host: str | None) -> bool:
        if remote_host not in {"127.0.0.1", "::1"} or authorization is None:
            return False
        return secrets.compare_digest(authorization, f"Bearer {self._token}")

    def resolve(self, payload: dict[str, Any]) -> DshShadowAgentSession | None:
        value = payload.get("voice_session_id")
        return self._sessions.get(value) if isinstance(value, str) else None
