"""Voice-facing catalog for Shadow, approvals, and session actions."""
from __future__ import annotations

from voice_terminal.dsh.approvals import APPROVAL_ACTION
from voice_terminal.shadow_agent.contracts import request_shadow_action_definition
from .listening import LISTENING_ACTION
from copy import deepcopy
import asyncio
from voice_terminal.session.reference_materials import ReferenceMaterials


class VoiceShadowRegistry:
    """Publish action definitions for the capabilities attached to this session."""

    def __init__(self, *, available: bool, capture_service=None, supports_images=False, research_port=None, observation_service=None, device_materials=None) -> None:
        self.available = available
        self.capture_service = capture_service
        self.supports_images = supports_images
        self.research_port = research_port  # research_port（独立研究模块转发端口）。
        self.device_materials = device_materials
        self.reference_materials = (device_materials.references if device_materials is not None else
                                    research_port.reference_materials if research_port is not None else ReferenceMaterials())
        self._research_task = None
        self.approval_context = None
        self.approval_resolver = None
        self.observation_service = observation_service

    def begin_turn(self, _episode_id: str) -> None:
        if self.research_port is not None and self._research_task is None:
            self._research_task = asyncio.create_task(self.research_port.start_reference_materials(), name="research-initial-snapshot")

    def cancel_turn(self, _episode_id: str) -> None:
        return None

    def close(self) -> None:
        if self.device_materials is not None:
            self.device_materials.close()
        if self._research_task is not None:
            self._research_task.cancel()

    def action_definitions(self) -> list[dict]:
        result = [request_shadow_action_definition()] if self.available else []
        result.append(deepcopy(LISTENING_ACTION))
        if self.approval_resolver is not None:
            result.append(deepcopy(APPROVAL_ACTION))
        if self.available or self.device_materials is not None:
            result.append({"name": "read_research_card", "description": "按 reference_materials（资料槽）中的编号和修订读取一页额外正文。仅在摘要不足且 has_body=true（有正文）时按需读取。结果进入历史，就绪后自动安排一次后续评估，无需为阅读另加 continue_listening（持续倾听）。只读取已有卡片，创建和管理交给后台；取得正文后再据实回答。",
                "parameters": {"type": "object", "properties": {
                    "id": {"type": "string", "minLength": 1, "maxLength": 200, "description": "id（卡片编号）：来自研究目录。"},
                    "revision": {"type": "integer", "minimum": 1, "description": "revision（目录修订号）：分页时保持一致。"},
                    "offset": {"type": "integer", "minimum": 0, "description": "offset（正文起点）：首次为0。"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 2500, "description": "limit（本页字符数）：最多2500。"}},
                    "required": ["id", "revision", "offset", "limit"], "additionalProperties": False}})
        if self.device_materials is not None:
            from ..devices.materials import SECTIONS
            reader = result[-1]
            card = reader["parameters"]
            device = {"type": "object", "additionalProperties": False, "properties": {
                "source": {"type": "string", "const": "device"},
                "id": {"type": "string", "description": "资料槽中的设备编号"},
                "section": {"type": "string", "enum": list(SECTIONS)},
                "offset": {"type": "integer", "minimum": 0, "description": "本页起始条目，首次为0"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 2500, "description": "设备资料本页条目数，读取最近一条剪贴板文本时用1"},
                "revision": {"type": "integer", "minimum": 0, "description": "首页填0，续页沿用返回的修订"}},
                "required": ["source", "id", "section", "offset", "limit", "revision"]}
            explicit_card = {**card, "properties": {**card["properties"], "source": {"type": "string", "const": "research_card"}},
                             "required": [*card["required"], "source"]}
            reader["parameters"] = {"anyOf": [card, explicit_card, device]}
            reader["description"] = "阅读被动资料槽。调研卡按编号及修订分页；设备使用source=device读取指定分项，光标返回同次截图和坐标。"
        if self.supports_images:
            request = {"request": {"type": "boolean", "const": True, "description": "请求执行标记，固定为真"}}
            target = {"target": {"type": "string", "minLength": 1, "maxLength": 512, "description": "desktop（全局）或唯一完整窗口标题"}}
            result.append({"name": "capture_screen", "description": "默认截取鼠标所在屏幕的同帧全局图与局部图，指定唯一完整窗口标题时返回该窗口原图。",
                "parameters": {"anyOf": [{"type": "object", "properties": fields, "required": list(fields),
                                         "additionalProperties": False} for fields in (request, {**request, **target})]}})
        if self.observation_service is not None:
            from ..screen_observation.queries import action_definitions
            result.extend(action_definitions())
        return result

    def service_status(self, name: str) -> str:
        if name == "resolve_approvals":
            return "READY" if self.approval_resolver is not None else "DISABLED"
        if name == "read_research_card":
            return "READY" if self.device_materials is not None or self.research_catalog.get("enabled") else "DISABLED"
        if name == "screen_companion":
            return "READY" if self.observation_service is not None and self.observation_service.enabled and self.supports_images else "DISABLED"
        if name == "read_interaction_originals":
            return "READY" if self.observation_service is not None else "DISABLED"
        if name in {"recall_observation", "record_observation_point"}:
            return "READY" if (self.observation_service is not None and self.observation_service.has_materials
                               and self.supports_images) else "DISABLED"
        if name == "continue_listening":
            return "READY"
        if name == "capture_screen":
            return "READY" if self.supports_images and self.capture_service and self.capture_service.available else "DISABLED"
        return "READY" if name == "request_shadow" and self.available else "DISABLED"

    @property
    def research_catalog(self):
        return self.research_port.research_catalog if self.research_port is not None else {"enabled": False, "cards": []}

    def shadow_observation_snapshot(self) -> dict | None:
        """Read the bound DSH producer’s ready view."""
        reader = getattr(self.research_port, "activity_observation_snapshot", None)
        return reader() if callable(reader) else None

    async def read_research(self, arguments: dict, request_id: str) -> dict:
        if self.research_port is None:
            raise RuntimeError("研究模块不可用")
        return await self.research_port.research("operation", request_id=request_id,
                                                 input={"action": "read", **{k: v for k, v in arguments.items() if k != "source"}})

    async def research_opportunity(self, request_id: str, reason: str, *, silent: bool = False) -> None:
        if self.research_port is not None:
            await self.research_port.research("opportunity", request_id=request_id, reason=reason, silent=silent)
