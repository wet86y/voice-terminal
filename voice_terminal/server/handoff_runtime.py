"""会话交接事务（handoff transaction）与被动静默运行策略。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
import json
import logging
import time
from pathlib import Path
from uuid import uuid4

from ..handoff import (ContinuityOrganizer, OrganizedHandoff, PairedArchive,
                       PairedArchiveStore, PendingTransferStore, RecordView, atomic_json, stable_id)
from ..quiet_hours import QuietHoursConfig, QuietHoursPolicy
from ..shadow_agent.provider import DeepSeekResponsesShadowProvider
from ..core.events import event
from ..dsh import DshShadowAgentSession

logger = logging.getLogger(__name__)


class HandoffRuntimeMixin:
    def _on_passive_playback_blocked(self, playback_key: str) -> None:
        """设备线程仅通知；由事件循环停止对应语音事务，保留实际播放前缀。"""
        output = getattr(self.controller, "output", None)
        loop = getattr(output, "loop", None)
        if loop is None or loop.is_closed():
            return
        async def suppress():
            for handle in list(output._handles_by_token.values()):
                if handle.workspace.playback_key == playback_key:
                    await output.cancel_confirmed(handle.speech_id, "passive_quiet")
        loop.call_soon_threadsafe(lambda: asyncio.create_task(suppress(), name="quiet-playback-cancel"))

    async def _handoff_failed(self, exc: Exception) -> None:
        await self.bus.publish(event("error", code="HANDOFF_ORGANIZER_FAILED",
            message=f"高强度交接整理失败（{type(exc).__name__}），原会话、归档及待传达材料已保留。",
            recoverable=True))

    def _init_handoff(self) -> None:
        root = self.paths.history
        self.pending_transfer = PendingTransferStore(root / "pending-transfer.json")
        self.pending_transfer.recover_captures()
        self.paired_archives = PairedArchiveStore(root / "archives")
        self._archive_backlog_path = root / "archive-backlog.json"
        try:
            catalog = json.loads(self._archive_backlog_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            catalog = {"pending": [], "consumed": []}
        if isinstance(catalog, list):  # 兼容首次开发版本的待整理归档列表。
            catalog = {"pending": catalog, "consumed": []}
        self._archive_backlog = list(catalog["pending"])
        self._archive_consumed = list(catalog["consumed"])
        # 文件夹提交后、目录清单写入前发生重启：扫描完整归档，补回待整理材料。
        for directory in self.paired_archives.root.glob("*"):
            if (not directory.name.startswith(".") and (directory / "manifest.json").is_file()
                    and directory.name not in self._archive_consumed
                    and directory.name not in self._archive_backlog):
                self._archive_backlog.append(directory.name)
        atomic_json(self._archive_backlog_path,
                    {"pending": self._archive_backlog, "consumed": self._archive_consumed})
        self.quiet_policy = QuietHoursPolicy(self.config.quiet_hours)
        self._quiet_clock_task = None
        self._capture_retries: dict[str, dict] = {}
        self._append_retries: dict[str, dict] = {}

    def _capture_deferred(self, source_id: str, text: str, *, heard_text: str = "") -> str:
        voice_id = self.conversation.conversation_id
        entry_id = stable_id(voice_id, source_id)
        arguments = {"voice_session_id": voice_id, "source_ref": source_id, "heard_text": heard_text}
        try:
            self.pending_transfer.capture(entry_id, text, **arguments)
        except OSError:
            self._capture_retries[entry_id] = {"text": text, **arguments}
            raise
        return entry_id

    def _append_deferred(self, entry_id: str, text: str, unorganized: bool) -> None:
        item = {"text": text, "voice_session_id": self.conversation.conversation_id,
                "source_ref": entry_id, "unorganized": unorganized}
        try:
            self.pending_transfer.append(entry_id, **item)
        except OSError:
            self._append_retries[entry_id] = item

    def _flush_deferred_storage(self) -> None:
        for entry_id, item in list(self._capture_retries.items()):
            self.pending_transfer.capture(entry_id, **item)
            self.pending_transfer.append(entry_id, item["text"], voice_session_id=item["voice_session_id"],
                                         source_ref=item["source_ref"], unorganized=True)
            del self._capture_retries[entry_id]
        for entry_id, item in list(self._append_retries.items()):
            self.pending_transfer.append(entry_id, **item)
            del self._append_retries[entry_id]

    async def apply_quiet_hours(self, settings: dict) -> None:
        quiet = QuietHoursConfig(**settings)
        if quiet.enabled and not self.config.wake.enabled:
            raise ValueError("开启被动静默时间需要先开启 KWS（关键词唤醒）。")
        self.config = replace(self.config, quiet_hours=quiet)
        self.quiet_policy.config = quiet
        await self._refresh_quiet_policy()

    async def _refresh_quiet_policy(self) -> None:
        if not self.state.listening and self.quiet_policy.user_interaction:
            episode = getattr(self.controller, "episode", None)
            output = getattr(self.controller, "output", None)
            if not getattr(episode, "active_request", None) and not getattr(output, "busy", False):
                self.quiet_policy.user_interaction = False
        snapshot = self.quiet_policy.snapshot()
        previous = self.state.current.get("quiet_hours")
        if snapshot != previous:
            self.state.current["quiet_hours"] = snapshot
            if snapshot["passive_quiet"]:
                output = getattr(self.controller, "output", None)
                if output is not None:
                    await output.cancel_all_confirmed("passive_quiet")
            await self.bus.publish(self.snapshot())

    async def _quiet_clock(self) -> None:
        while True:
            try:
                await self._refresh_quiet_policy()
                self._flush_deferred_storage()
            except OSError:
                logger.warning("handoff.storage_retry_pending captures=%d entries=%d",
                               len(self._capture_retries), len(self._append_retries))
            await asyncio.sleep(.25)

    async def _export_paired_archive(self, snapshot: list[dict]) -> PairedArchive:
        self._flush_deferred_storage()
        # 已取消的主模型可能尚未来得及整理队列；归档前将已落盘原文明确纳入槽位快照。
        self.pending_transfer.recover_captures()
        await self._prepare_archive_session()
        session = self.shadow_session
        dsh_id, rows, record_start = "", [], 0
        cwd = str(getattr(session, "workspace", self._project_root))
        unavailable = getattr(self, "_dsh_archive_unavailable", None)
        if unavailable:
            dsh_id = unavailable["dsh_session_id"]
            rows = [{"type": "voice-terminal/session-unavailable", "data": unavailable}]
        elif session is not None and getattr(session, "_opened", False):
            if not self._cleanup_in_progress:
                state = await session.client.call("session.state", session._envelope(request_id=str(uuid4()), archive_only=True))
                if state.get("result") != "accepted" or state.get("ready_for_handoff") is not True:
                    raise RuntimeError("DSH（后台代理）尚未共同静默，保留原材料等待重新整理。")
            dsh_id = session.dsh_session_id
            offset, total = 0, None
            export_id = str(uuid4())
            while True:
                response = await session.client.call("session.export", session._envelope(
                    request_id=str(uuid4()), export_id=export_id, offset=offset, limit=500, total=total))
                if response.get("result") != "accepted" or not isinstance(response.get("records"), list):
                    raise RuntimeError("DSH（后台代理）完整会话导出失败，保留原会话。")
                rows.extend(response["records"])
                received_start = response.get("record_start", 0)
                if type(received_start) is not int or received_start < 0 or (total is not None and record_start != received_start):
                    raise RuntimeError("DSH（后台代理）分段归档起始水位不一致。")
                record_start = received_start
                received_total = response.get("total")
                if (type(received_total) is not int or received_total < len(rows)
                        or (total is not None and total != received_total)):
                    raise RuntimeError("DSH（后台代理）归档记录范围不一致。")
                total = received_total
                next_offset = response.get("next_offset")
                if next_offset is None:
                    if len(rows) != total:
                        raise RuntimeError("DSH（后台代理）归档记录不完整。")
                    break
                if not isinstance(next_offset, int) or next_offset <= offset:
                    raise RuntimeError("DSH（后台代理）归档分页没有推进。")
                offset = next_offset
        elif session is not None and not hasattr(session, "_opened"):
            # Native shadow（内置后台代理）保留全部已提交记录。
            runtime = getattr(session, "runtime", None)
            if runtime is not None:
                rows = RecordView((getattr(runtime, "archival_trace", []),
                    lambda item: {"type": "assistant/message", "data": item}))
        if self.paired_archives.streaming:
            records = RecordView((snapshot, lambda item: item),
                (self.history.entries, lambda entry: {"kind": entry.kind, "content": entry.content,
                                                      "metadata": entry.metadata}),
                (self.history.delivery_records, lambda item: item))
        else:
            records = snapshot + [{"kind": entry.kind, "content": entry.content,
                                   "metadata": entry.metadata} for entry in self.history.entries]
            records.extend(self.history.delivery_records)
        records = RecordView((records, lambda row: row),
            (self.history.image_records, lambda packet: {"kind": "screen_capture", **packet}))
        archive = self.paired_archives.save(
            voice_session_id=self.conversation.conversation_id, dsh_session_id=dsh_id, cwd=cwd,
            voice_records=records, dsh_records=rows,
            captures=self.pending_transfer.captures(self.conversation.conversation_id), dsh_record_start=record_start)
        self.paired_archives.require_complete(archive.directory)
        self.history.clear_screen_files()
        if archive.archive_id not in self._archive_backlog:
            backlog = [*self._archive_backlog, archive.archive_id]
            atomic_json(self._archive_backlog_path, {"pending": backlog, "consumed": self._archive_consumed})
            self._archive_backlog = backlog
        return archive

    async def _prepare_archive_session(self) -> None:
        """恢复既有 DSH 记录用于导出，不创建空会话或启动旧任务。"""
        session = self.shadow_session
        self._dsh_archive_unavailable = None
        if not isinstance(session, DshShadowAgentSession):
            return
        if session._opened:
            envelope = session._envelope(request_id=str(uuid4()))
        else:
            mapping = await session.mapping_store.load(self.conversation.conversation_id)
            if mapping is None or mapping.state == "retired" or not mapping.session_created:
                return
            envelope = {"voice_session_id": mapping.voice_session_id, "dsh_session_id": mapping.dsh_session_id,
                        "epoch": mapping.epoch, "request_id": str(uuid4())}
        envelope["archive_only"] = True
        response = await session.client.call("session.state", envelope)
        if response.get("result") == "not_found" and not session._is_unavailable(response):
            response = await session.client.call("session.resume", {**envelope, "request_id": str(uuid4()),
                "cwd": str(session.workspace), "archive_only": True})
        if session._is_unavailable(response):
            self._dsh_archive_unavailable = {"dsh_session_id": envelope["dsh_session_id"],
                "reason": response["reason"], "message": "原后台记录已不可用；本归档保留现有语音材料，不将缺失记录视为空会话。"}
            return
        if response.get("result") not in {"accepted", "duplicate"}:
            raise RuntimeError("DSH（后台代理）既有会话恢复失败，不能将其视为空会话。")
        self.dsh.bridge_hub.unregister(session)
        session.dsh_session_id, session.epoch = envelope["dsh_session_id"], envelope["epoch"]
        session._opened, session._mapping_checked = True, True
        session._session_created = True
        self.history._shadow_context_epoch = envelope["epoch"]
        self.dsh.bridge_hub.register(session)

    async def _organize_archive(self, archive: PairedArchive, previous: str, entries: list[dict]) -> OrganizedHandoff:
        cfg = self.config.continuity
        provider_cfg = cfg.provider or self.config.shadow_agent.provider
        key = self._api_key(provider_cfg.api_key_env)
        if not key:
            raise RuntimeError(f"未配置交接整理模型凭据 {provider_cfg.api_key_env}")
        provider = DeepSeekResponsesShadowProvider(
            base_url=provider_cfg.base_url, model=provider_cfg.model, api_key=key,
            timeout_ms=provider_cfg.timeout_ms)
        archive_ids = tuple(self._archive_backlog)
        archives = []  # archives（按归档顺序读取的完整快照）。
        for archive_id in archive_ids:
            if archive_id == archive.archive_id:
                continue
            directory = self.paired_archives.root / archive_id
            self.paired_archives.require_complete(directory)
            raw = json.loads((directory / "source.json").read_text(encoding="utf-8"))
            archives.append(PairedArchive(archive_id, directory, raw["voice"],
                                          self.paired_archives.filter_dsh(raw["dsh"])))
        archives.append(archive)
        material = self.paired_archives.organizer_material(archives)
        try:
            try:
                # organize_timeout_ms（整理整体期限）不继承后台任务的无期限策略。
                async with asyncio.timeout(cfg.organize_timeout_ms / 1000):
                    result = await ContinuityOrganizer(
                        provider, max_document_chars=cfg.max_document_chars,
                        max_output_tokens=cfg.max_output_tokens,
                        max_context_tokens=cfg.max_context_tokens).organize(material, previous, entries)
            except TimeoutError as exc:
                raise RuntimeError("上下文整理超过等待上限，已保留原会话、完整归档和待传达材料，可重试。") from exc
            return replace(result, archive=archive, related_archive_ids=archive_ids)
        finally:
            await provider.close()

    async def _summarize_continuity(self, snapshot: list[dict], previous_document: str) -> OrganizedHandoff:
        if self._handoff_marker.exists():
            marker = json.loads(self._handoff_marker.read_text(encoding="utf-8"))
            if marker.get("schema_version") == 2:
                if marker.get("phase") not in {"prepared", "document_saved", "consumed"}:
                    raise RuntimeError("交接恢复阶段无效，保留事务。")
                directory = Path(marker["archive"]["manifest_path"]).parent
                raw = json.loads((directory / "source.json").read_text(encoding="utf-8"))
                archive = PairedArchive(marker["archive"]["archive_id"], directory,
                    raw["voice"], self.paired_archives.filter_dsh(raw["dsh"]))
                return OrganizedHandoff(marker["document"], marker["extracted_items"],
                    marker["consumed_entry_ids"], archive, tuple(marker.get("related_archive_ids", [])))
        started = time.monotonic()
        logger.info("continuity.archive_started voice_session_id=%s snapshot_records=%s",
                    self.conversation.conversation_id, len(snapshot))
        archive = await self._export_paired_archive(snapshot)
        logger.info("continuity.archive_finished archive_id=%s elapsed_ms=%.1f backlog=%s",
                    archive.archive_id, (time.monotonic() - started) * 1000, len(self._archive_backlog))
        entries = self.pending_transfer.snapshot()
        return await self._organize_archive(archive, previous_document, entries)

    async def _commit_continuity_cleanup(self, result: OrganizedHandoff, generation: int) -> bool:
        async with self._session_lock:
            if (generation != self.continuity._generation or self._dsh_busy
                    or self._voice_silence_anchor is None):
                return False
            episode = getattr(self.controller, "episode", None)
            output = getattr(self.controller, "output", None)
            if getattr(episode, "active_request", None) or getattr(output, "busy", False):
                self.continuity.arm(time.time(), self._continuity_snapshot)
                return False
            session = self.shadow_session
            if isinstance(session, DshShadowAgentSession) and session._opened and not self._handoff_marker.exists():
                state = await session.client.call("session.state", session._envelope(request_id=str(uuid4())))
                manifest = json.loads((result.archive.directory / "manifest.json").read_text(encoding="utf-8"))
                missing = getattr(self, "_dsh_archive_unavailable", None)
                unavailable_unchanged = (missing and session._is_unavailable(state)
                    and missing["dsh_session_id"] == session.dsh_session_id and missing["reason"] == state.get("reason"))
                if not unavailable_unchanged and (state.get("result") != "accepted" or state.get("ready_for_handoff") is not True
                        or state.get("record_count") != manifest["dsh_record_count"]):
                    self.continuity.arm(time.time(), self._continuity_snapshot)
                    return False
                if generation != self.continuity._generation:
                    return False
            was_listening = bool(self.state.listening)
            try:
                if self.controller is not None:
                    await self.controller.stop_listening()
                if generation != self.continuity._generation:
                    return False
                if self._handoff_marker.exists():
                    await self._resume_handoff()
                else:
                    await self._commit_handoff(result)
                self._voice_silence_anchor = None
                return True
            finally:
                if was_listening and self.controller is not None and not self._handoff_marker.exists() and not getattr(getattr(self, "_runtime_operations", None), "holds", 0):
                    await self.controller.start_listening()

    async def _commit_handoff(self, result: OrganizedHandoff, *, cleared_voice_event_ids: list[str] | None = None) -> None:
        marker = {"schema_version": 2, "phase": "prepared",
                  "target_voice_session_id": f"conversation-{uuid4().hex}",
                  "target_dsh_session_id": getattr(self.shadow_session, "dsh_session_id", ""),
                  "reuse_dsh_session": True,  # reuse_dsh_session（保留后台会话）：旧事务缺省仍按原退役语义恢复。
                  "target_context_epoch": self.history.shadow_context_epoch + 1,  # target_context_epoch（提交目标代次）。
                  "voice_session_id": self.conversation.conversation_id,
                  "dsh_session_id": (getattr(self.shadow_session, "dsh_session_id", "")
                                     if getattr(self.shadow_session, "_opened", False) else ""),
                  "dsh_epoch": getattr(self.shadow_session, "epoch", 1),
                  "archive": result.archive.reference(), "document": result.document,
                  "extracted_items": result.extracted_items,
                  "related_archive_ids": list(result.related_archive_ids),
                  "consumed_entry_ids": result.consumed_entry_ids}
        if cleared_voice_event_ids:
            # cleared_voice_event_ids（归档后停止投递的旧后台会话事件）：纳入同一恢复事务。
            marker["cleared_voice_event_ids"] = cleared_voice_event_ids
        atomic_json(self._handoff_marker, marker)
        await self._resume_handoff()

    async def _resume_handoff(self) -> None:
        marker = json.loads(self._handoff_marker.read_text(encoding="utf-8"))
        self._cleanup_in_progress = True
        try:
            if marker.get("schema_version") == 2:
                if marker.get("phase") not in {"prepared", "document_saved", "consumed"}:
                    raise RuntimeError("交接恢复阶段无效，保留事务。")
                for path in ("voice_path", "dsh_path", "manifest_path"):
                    if not Path(marker["archive"][path]).is_file():
                        raise RuntimeError("交接归档文件缺失，保留事务等待恢复。")
                self.paired_archives.require_complete(Path(marker["archive"]["manifest_path"]).parent)
                for archive_id in marker.get("related_archive_ids", []):
                    self.paired_archives.require_complete(self.paired_archives.root / archive_id)
                new_ids = []
                for index, text in enumerate(marker["extracted_items"]):
                    entry_id = stable_id(marker["archive"]["archive_id"], str(index), text)
                    new_ids.append(entry_id)
                    self.pending_transfer.append(entry_id, text, voice_session_id=marker["voice_session_id"],
                        source_ref=marker["archive"]["manifest_path"])
                if marker["phase"] == "prepared":
                    self.continuity._replace_document(self.continuity._bounded(marker["document"]))
                    marker["phase"] = "document_saved"
                    atomic_json(self._handoff_marker, marker)
                elif (not self.continuity.path.is_file()
                      or self.continuity.document != marker["document"]):
                    self.continuity._replace_document(self.continuity._bounded(marker["document"]))
                self.pending_transfer.consume(marker["consumed_entry_ids"] + new_ids)
                marker["phase"] = "consumed"
                atomic_json(self._handoff_marker, marker)
                remaining = [item for item in self._archive_backlog
                             if item not in marker.get("related_archive_ids", [])]
                completed = list(dict.fromkeys([*self._archive_consumed, *marker.get("related_archive_ids", [])]))
                atomic_json(self._archive_backlog_path, {"pending": remaining, "consumed": completed})
                self._archive_backlog = remaining
                self._archive_consumed = completed
                for event_id in marker.get("cleared_voice_event_ids", []):
                    await self._voice_mailbox.acknowledge(event_id)
            if self.conversation.conversation_id == marker["voice_session_id"]:
                session = self.shadow_session
                target_mapping = (await session.mapping_store.load(marker["target_voice_session_id"])
                    if isinstance(session, DshShadowAgentSession) and marker.get("reuse_dsh_session") else None)
                if (target_mapping and target_mapping.epoch == marker.get("target_context_epoch")
                        and target_mapping.state != "retired"):
                    # 远端边界和新映射已提交、本地历史或身份尚未完成：接续同一候选而不再重置。
                    session.dsh_session_id, session.epoch = target_mapping.dsh_session_id, target_mapping.epoch
                    session.voice_session_id = target_mapping.voice_session_id
                    session._session_created = session._resume_existing = target_mapping.session_created
                    session._candidate_saved = session._binding_restore_checked = session._mapping_checked = True
                    session._replacement_pending = bool(marker.get("dsh_session_id")) and not target_mapping.session_created
                elif isinstance(session, DshShadowAgentSession) and not session._opened and marker.get("dsh_session_id"):
                    # 归档已提交：重启后按原身份幂等确认上下文边界，旧事务继续执行原退役。
                    session.dsh_session_id, session.epoch = marker["dsh_session_id"], marker.get("dsh_epoch", 1)
                    session._opened = True
                await self._rotate_session(_lock_held=True, _strict_shadow=True,
                    target_voice_session_id=marker.get("target_voice_session_id"),
                    target_dsh_session_id=marker.get("target_dsh_session_id"),
                    reuse_dsh_session=marker.get("reuse_dsh_session", False),
                    target_context_epoch=marker.get("target_context_epoch"))
            elif marker.get("schema_version") == 2:
                if self.conversation.conversation_id != marker["target_voice_session_id"]:
                    raise RuntimeError("交接恢复标识与当前会话不匹配，保留事务。")
                self._persist_voice_identity()
                session = self.shadow_session
                if session is not None and hasattr(session, "rotate_voice_session_id"):
                    if not session._opened:
                        mapping = await session.mapping_store.load(self.conversation.conversation_id)
                        session.dsh_session_id = mapping.dsh_session_id if mapping else marker["target_dsh_session_id"]
                    self.dsh.bridge_hub.unregister(session)
                    session.rotate_voice_session_id(self.conversation.conversation_id)
                    self.dsh.bridge_hub.register(session)
                if self.llm is not None:
                    self.llm.set_session_id(self.conversation.conversation_id)
                provider = getattr(getattr(self, "shadow_component", None), "provider", None)
                set_session = getattr(provider, "set_session_id", None)
                if callable(set_session):
                    set_session(self.conversation.conversation_id
                                if self.config.llm.provider == "opencode_go" else None)
                if self.controller is not None:
                    self.controller.set_reasoning_mode(self.reasoning_mode)
            self._handoff_marker.unlink(missing_ok=True)
        finally:
            self._cleanup_in_progress = False

    @asynccontextmanager
    async def _session_operation_scope(self, operation: str, *, _lock_held: bool = False):
        """session operation（手动会话操作）：完整事务期间向所有前端发布锁定状态。"""
        from .runtime_operations import runtime_operations
        runtime_operations(self).intent(False)  # 重置/清除撤销旧维护操作的自动恢复意图。
        if not _lock_held:
            async with self._session_lock:
                async with self._session_operation_scope(operation, _lock_held=True):
                    yield
            return
        from .runtime_operations import runtime_operation
        async with runtime_operation(self, "session", "重置会话" if operation == "reset" else "清除会话", phase="processing"):
            self._session_operation = operation  # _session_operation（正在执行的重置或清除）。
            try:
                await self.bus.publish(self.snapshot())
                yield
            finally:
                self._session_operation = None
                await self.bus.publish(self.snapshot())

    async def _settle_session_for_archive(self) -> None:
        """归档前沿用现有结算和取消逻辑，等待语音与后台记录稳定。"""
        if self.controller is not None:
            await self.controller.stop_listening()
            await self.controller.reset_session()
        await self._prepare_archive_session()
        if self.shadow_session is not None and not getattr(self, "_dsh_archive_unavailable", None):
            cancel = getattr(self.shadow_session, "cancel", None)
            if cancel is not None:
                if isinstance(self.shadow_session, DshShadowAgentSession):
                    await cancel(strict=True, release_runtime=True)
                else:
                    await cancel(strict=True)
            else:
                runtime = self.shadow_session.runtime
                tasks = [task for task in (runtime.runner, runtime.observer_task) if task is not None]
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                runtime.active = False

    async def reset_session(self, *, _lock_held: bool = False, _strict_shadow: bool = False) -> None:
        # Legacy embedding（旧嵌入调用）不创建新的私有存储。
        if not hasattr(self, "pending_transfer"):
            return await self._rotate_session(_lock_held=_lock_held, _strict_shadow=_strict_shadow)
        async with self._session_operation_scope("reset", _lock_held=_lock_held):
            await self._reset_session()

    async def _reset_session(self) -> None:
        if self._handoff_marker.exists():
            return await self._resume_handoff()
        self.continuity.user_started()
        self._cleanup_in_progress = True
        was_listening = bool(self.state.listening)
        try:
            await self._settle_session_for_archive()
            self.history.commit_semantic_event("manual_reset_boundary", {
                "text": "手动重置已结束本轮运行；已取消的工作不自动重跑，未完成事项需核对当前用户意图。"})
            self.quiet_policy.user_interaction = False
            result = await self._summarize_continuity(self._continuity_snapshot(), self.continuity.document)
            await self._commit_handoff(result)
        finally:
            self._cleanup_in_progress = False
            if was_listening and self.controller is not None and not self._handoff_marker.exists() and not getattr(getattr(self, "_runtime_operations", None), "holds", 0):
                self.controller.set_reasoning_mode(self.reasoning_mode)
                await self.controller.start_listening()

    async def clear_session(self) -> None:
        """clear session（清除会话）：完整归档后开启无旧衔接材料的新会话，跳过模型整理。"""
        async with self._session_operation_scope("clear"):
            if self._handoff_marker.exists():
                await self._resume_handoff()
            self.continuity.user_started()
            self._cleanup_in_progress = True
            was_listening = bool(self.state.listening)
            try:
                await self._settle_session_for_archive()
                self._flush_deferred_storage()
                self.pending_transfer.recover_captures()
                entries = self.pending_transfer.snapshot()  # entries（清除前的全部待传达材料）。
                dsh_id = getattr(self.shadow_session, "dsh_session_id", "")
                voice_events = [item for item in await self._voice_mailbox.pending()
                                if dsh_id and item.source_session_id == dsh_id]
                # 旧文档、私有槽位和后台信箱也先归档；后续自动整理不再读取这些材料。
                archived_context = {"kind": "cleared_session_context",
                    "continuity_document": self.continuity.document,  # continuity_document（旧衔接文档）。
                    "pending_transfers": entries,  # pending_transfers（旧待传达槽位）。
                    "voice_events": [asdict(item) for item in voice_events],  # voice_events（旧后台待投递事件）。
                    "related_archive_ids": list(self._archive_backlog)}  # related_archive_ids（旧待整理归档引用）。
                archive = await self._export_paired_archive([*self._continuity_snapshot(), archived_context])
                result = OrganizedHandoff("", [], [item["id"] for item in entries], archive,
                                          tuple(self._archive_backlog))
                await self._commit_handoff(result, cleared_voice_event_ids=[item.event_id for item in voice_events])
                self.quiet_policy.user_interaction = False
                self._voice_silence_anchor = None
            finally:
                self._cleanup_in_progress = False
                if was_listening and self.controller is not None and not self._handoff_marker.exists() and not getattr(getattr(self, "_runtime_operations", None), "holds", 0):
                    self.controller.set_reasoning_mode(self.reasoning_mode)
                    await self.controller.start_listening()
