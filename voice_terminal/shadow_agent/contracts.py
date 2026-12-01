"""Contracts for the session-scoped single Shadow Agent runtime."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal


ShadowEventKind = Literal[
    "progress", "information", "input_required", "result", "no_action", "failed",
]
ShadowInformationSource = Literal["agent", "observer"]
ContextOrigin = Literal["user", "main_agent", "external_system", "runtime"]
WakeResult = Literal["started", "coalesced", "already_current", "unavailable"]


@dataclass(frozen=True)
class ShadowContextFrame:
    revision: int
    origin: ContextOrigin
    kind: str
    content: Any


@dataclass(frozen=True)
class ShadowContextSnapshot:
    epoch: int
    revision: int
    frames: tuple[ShadowContextFrame, ...]


@dataclass(frozen=True)
class ShadowContextUpdate:
    epoch: int
    from_revision: int
    to_revision: int
    frames: tuple[ShadowContextFrame, ...]


@dataclass(frozen=True)
class ShadowEvent:
    event_id: str  # 事件标识：用于 Bridge 回调幂等去重。
    kind: ShadowEventKind  # 事件类型：区分界面进度、可替换信息及终态语义。
    text: str  # 文本正文：按事件类型采用相应长度上限。
    based_on_context_revision: int  # 上下文修订号：表示事件依据的权威输入版本。
    activation_id: str = ""  # 激活标识：将事件限制在一次有效任务激活内。
    source: ShadowInformationSource = "agent"  # 来源：根 Agent 或状态观察器。
    options: tuple[str, ...] = ()  # 选项列表：仅供需要用户输入的终态使用。
    failure_code: str | None = None  # 失败代码：仅供失败终态记录。
    infrastructure: bool = False  # 基础设施标记：指示失败是否属于基础设施故障。


@dataclass(frozen=True)
class DurableVoiceEvent:
    """A persisted ordinary DSH event, independent of Shadow activation state."""

    event_id: str  # 事件标识：用于持久信箱的幂等确认。
    text: str  # 事件文本：独立投递给语音主线的正文。
    source_session_id: str  # 来源会话标识：记录生成该持久事件的 DSH 会话。
    payload: dict[str, Any] = field(default_factory=dict)  # 附加数据：只属于持久语音事件，不属于 Bridge 终态。


def parse_shadow_wake(value: Any) -> bool:
    if not isinstance(value, dict) or set(value) != {"request"} or value["request"] is not True:
        raise ValueError('request_shadow requires exactly {"request": true}')
    return True


def request_shadow_action_definition() -> dict[str, Any]:
    return {
        "name": "request_shadow",
        "description": (
            "请求同一助手的后台执行环节读取最新完整会话上下文并执行用户要求。"
            "实际操作、外部资料查询和所有定时任务的创建、查询、修改、取消必须调用本动作；"
            "缺少参数也先请求后台，不因语音端工具少而拒绝。"
            "后台正在工作时，新的操作、补充、修改、撤销或必要答复仍须调用。"
            "只传固定请求标记，不传任务文本；调用此动作不表示当前必须向用户说话，也不表示任务已经完成；"
            "同一份模型输出最多调用一次，可与其他不同动作一起使用。"
            "语音状态仍按 speak（新播报）、revision（尾巴修订）、cancel（取消）或 wait（等待）规则选择。"
        ),
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "required": ["request"],
            "properties": {"request": {
                "type": "boolean", "const": True,
                "description": "request（请求标记）：必须为 true（启用），请求同一助手的后台执行环节处理用户原话。",
            }},
        },
    }
