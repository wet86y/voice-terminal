"""ScreenInputMixin（屏幕输入调度）：复用唯一心跳、请求恢复及聊天顺序。"""
from __future__ import annotations

import asyncio
from ..session.event_time import event_time


class ScreenInputMixin:
    async def _execute_observation_query(self, identity, action):
        """共用查询服务；召回不会消费信箱，也不会为了查询额外封图。"""
        if self.closed or self.input_scope_closed or identity[0] != self.episode_id:
            return
        from ..screen_observation.queries import interaction_query
        import hashlib
        import json
        query_id = hashlib.sha256((identity[1] + action.name + json.dumps(action.arguments, sort_keys=True)).encode()).hexdigest()
        if any(entry.kind == "event" and isinstance(entry.content, dict)
               and (entry.metadata.get("query_id") or entry.content.get("query_id")) == query_id
               for entry in self.ledger.entries):
            return
        try:
            if action.name == "screen_companion":
                service = getattr(self.ledger, "screen_observation", None)
                if service is None:
                    raise RuntimeError("持续观察服务不可用")
                result = await service.control(self, **action.arguments)
            elif action.name == "record_observation_point":
                service = getattr(self.ledger, "screen_observation", None)
                if service is None:
                    raise RuntimeError("持续观察服务不可用")
                result = service.record_point(voice_session_id=self.episode_id, **action.arguments)
                # 无变化的同名设置、重复移除或空清理不形成新的调度循环。
                if result.get("changed") is False:
                    return
                # 当前状态接口仍保留完整引用；历史与DSH（后台宿主）只保留语义确认。
                result = {"changed": True, "attention_points": [
                    {key: point[key] for key in ("point_key", "focus", "at", "matched_from", "matched_to") if key in point}
                    for point in result.get("attention_points", [])]}
            elif action.name == "recall_observation":
                service = getattr(self.ledger, "screen_observation", None)
                if service is None:
                    raise RuntimeError("持续观察服务不可用")
                result = service.query_observation(voice_session_id=self.episode_id, **action.arguments)
                # 台账仅记录轻量引用；实际图像在本次后续请求中取得周期租约。
                service.queue_recall(query_id, result["assets"])
                # 历史仅确认时间查询；原始字幕和图片都由本次请求尾部临时投影。
                result = {"cycle_id": result["cycle_id"], "next_offset": result.get("next_offset"),
                          "assets": [{"asset_id": row['asset_id'], **{key: event_time(row[key])
                                      for key in ('from', 'to')}}
                                     for row in result["assets"]]}
            else:
                self.ledger.model_context_messages()
                result = interaction_query(self.ledger._model_generation, **action.arguments)
        except (ValueError, TypeError, RuntimeError, KeyError, BufferError) as error:
            result = {"error": str(error)[:240]}
        if self.closed or self.input_scope_closed or identity[0] != self.episode_id:
            return
        if action.name == "record_observation_point":
            self.ledger.commit_semantic_event("观察记录点返回", {"tool": action.name, "result": result},
                metadata={"query_id": query_id})  # query_id（重试关联）不进入模型和后台历史。
        else:
            self.ledger.commit_semantic_event("历史查询返回", {"tool": action.name, "result": result, "query_id": query_id})
        self._wake("OBSERVATION_QUERY_READY")

    async def _execute_observation_actions(self, identity, actions):
        """同份决策的观察控制按顺序执行，避免开启和设置参照点并发竞态。"""
        for action in actions:
            await self._execute_observation_query(identity, action)

    def invalidate_screen_capture(self):
        service = getattr(self.ledger, "screen_capture", None)
        if service is not None:
            service.invalidate(source="llm", scope=getattr(self, "episode_id", None) or None)
        packet = self._screen_pending
        if packet is not None:
            self.ledger.update_screen_status(packet, "未发送")
        self._screen_pending = None
        active = getattr(self, "active_request", None) is not None
        for packet in self._screen_requests.values():
            if not active or packet is not self._screen_context_packet:
                self.ledger.update_screen_status(packet, "未发送")
        # 已冻结正文继续由请求收尾；清除派发槽不删除稳定历史中的图片。
        self._screen_requests.clear()
        if not active:
            self._screen_context_packet = None
        self.pending.discard("SCREEN_CAPTURE_READY")
        self.pending.discard("SCREEN_CAPTURE_FAILED")

    async def _capture_screen_action(self, identity, turn_id, target="desktop"):
        service = getattr(self.ledger, "screen_capture", None)
        if service is None or not service.available or self.input_scope_closed or self.closed:
            return
        generation = service.generation
        lease_generation = service.lease_generation("llm", identity[0])
        try:
            packet = (await service.grab(source="llm", scope=identity[0]) if target == "desktop"
                      else await service.grab_window(target))
            if (self.closed or self.input_scope_closed or generation != service.generation
                    or lease_generation != service.lease_generation("llm", identity[0])
                    or identity[0] != self.episode_id):
                return
            packet["activation_generation"] = generation  # activation_generation（捕获作用域代次）。
            capture_id = packet["capture_id"]
            existing = next((item for item in (
                self._screen_pending,
                self._screen_context_packet,
                *self._screen_requests.values(),
                self.ledger.live_screen_capture(capture_id),
            ) if item is not None and item.get("capture_id") == capture_id), None)
            if existing is not None:
                # 同一未消费图片可能已进入待发送槽或请求重试槽；复用原记录，不重复入账。
                if existing is self._screen_pending or existing is self._screen_context_packet or any(
                    item is existing for item in self._screen_requests.values()
                ):
                    return
                if any(row.get("speech_id") == capture_id and row.get("status") == "已发送"
                       for row in self.ledger.conversation.entries):
                    return
                if self._screen_pending is not None and self._screen_pending.get("capture_id") != capture_id:
                    self.ledger.update_screen_status(self._screen_pending, "已被新截图替代")
                self.ledger.update_screen_status(existing, "待发送")
                self._screen_pending = existing
                self._wake("SCREEN_CAPTURE_READY")
                return
            if self._screen_pending is not None:
                self.ledger.update_screen_status(self._screen_pending, "已被新截图替代")
            self._screen_pending = self.ledger.store_screen_capture(packet, identity[0], turn_id or "")
            upload = getattr(self.provider, "upload_images", None)
            if callable(upload):
                upload([{"type": "image", "data": item["base64"], "mime_type": item["mime_type"],
                         "attachment_id": item["attachment_id"]} for item in packet["attachments"]])
            self._wake("SCREEN_CAPTURE_READY")
        except (Exception, asyncio.TimeoutError) as exc:
            if (self.closed or self.input_scope_closed or generation != service.generation
                    or lease_generation != service.lease_generation("llm", identity[0])):
                return
            self._screen_error = "屏幕捕获失败：" + ("超过3秒" if isinstance(exc, asyncio.TimeoutError) else str(exc)[:200])
            await self.emit("error", {"code": "SCREEN_CAPTURE_FAILED", "message": self._screen_error, "recoverable": True})
            self._wake("SCREEN_CAPTURE_FAILED")

    def _prepare_screen_context(self, retry_key, kinds, recovery):
        if not self.ledger.screen_capture.config.enabled or self.input_scope_closed:
            self._screen_requests.clear()
            self._screen_context_packet = None
            return
        # 请求槽只追踪本次派发状态；既有图片始终由台账历史按原位置投影。
        self._screen_context_packet = self._screen_requests.get(retry_key) if recovery or "LLM_RETRY" in kinds else None
        if self._screen_context_packet is None and self._screen_pending is not None:
            service = self.ledger.screen_capture
            if service.config.enabled and not self.input_scope_closed:
                self._screen_context_packet = self._screen_pending
        if self._screen_context_packet is not None:
            # 冻结时原子提交到有序历史，后到文本不会越过这条观察消息。
            self.ledger.commit_screen_capture(self._screen_context_packet)

    def _claim_screen_context(self, retry_key):
        packet = self._screen_context_packet
        if packet is not None:
            self._screen_requests[retry_key] = packet
            if self._screen_pending is packet:
                self._screen_pending = None
                self.pending.discard("SCREEN_CAPTURE_READY")

    def _screen_accepted(self):
        packet = self._screen_context_packet
        if packet is not None:
            self.ledger.update_screen_status(packet, "已发送")
            self.ledger.screen_capture.consume(
                "llm", packet.get("conversation_id") or self.episode_id, packet["capture_id"]
            )

    def _settle_screen_context(self, retry_key, outcome):
        packet = self._screen_requests.pop(retry_key, None)
        accepted = packet is not None and any(row.get("speech_id") == packet["capture_id"] and row.get("status") == "已发送"
                                               for row in self.ledger.conversation.entries)
        if packet is not None and outcome != "completed" and not accepted:
            self.ledger.update_screen_status(packet, "发送失败")
        self._screen_context_packet = None
