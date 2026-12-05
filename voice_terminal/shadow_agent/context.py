"""Authoritative, Shadow-specific context projection."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from .contracts import ShadowContextFrame, ShadowContextSnapshot, ShadowContextUpdate
from ..custom_instructions import shadow_projection


class ShadowContextProjector:
    """Expose semantic session facts without the voice runtime prompt/tail.

    The environment frame stays stable between explicit product-setting or
    handoff updates; those updates also publish a revision for connected
    backends.  The ledger owns the monotonic input revision and deliberately
    excludes Shadow-origin events.
    """

    def __init__(self, ledger: Any, *, user_profile: str = "", continuity_document: str = "",
                 custom_instructions: list[dict[str, str]] | None = None) -> None:
        self.ledger = ledger
        now = datetime.now().astimezone()
        self._continuity_document = str(continuity_document or "").strip()
        environment = {
            "date": now.date().isoformat(),
            "timezone": str(now.tzinfo),
            "user_profile": str(user_profile or "").strip(),
        }
        if self._continuity_document:
            environment["continuity_document"] = self._continuity_document
        if custom_instructions:
            environment["custom_instructions"] = [dict(item) for item in custom_instructions]
        self._environment = ShadowContextFrame(
            revision=0, origin="runtime", kind="session_environment",
            content=environment,
        )

    def set_continuity_document(self, value: str) -> None:
        """Refresh the current handoff note and publish its Shadow revision."""
        text = str(value or "").strip()
        if text == self._continuity_document:
            return
        self._continuity_document = text
        content = dict(self._environment.content)
        if text:
            content["continuity_document"] = text
        else:
            content.pop("continuity_document", None)
        self._environment = ShadowContextFrame(
            revision=0, origin="runtime", kind="session_environment", content=content,
        )
        commit = getattr(self.ledger, "commit_runtime_context", None)
        if callable(commit):
            commit("continuity_document", {"document": text})

    def set_product_context(self, user_profile: str, instructions: list[dict]) -> None:
        """set_product_context（设置上下文）：修改当前环境并向已连接后台发布修订。"""
        profile = str(user_profile or "").strip()
        rules = shadow_projection(instructions)
        content = dict(self._environment.content)
        if content.get("user_profile", "") == profile and content.get("custom_instructions", []) == rules:
            return
        content["user_profile"] = profile
        if rules:
            content["custom_instructions"] = rules
        else:
            content.pop("custom_instructions", None)
        self._environment = ShadowContextFrame(
            revision=0, origin="runtime", kind="session_environment", content=content,
        )
        self.ledger.commit_runtime_context("product_settings", {
            "user_profile": profile,  # 用户资料：替换此前已保存资料。
            "custom_instructions": rules,  # 自定义指令：完整列表，空列表表示清除。
        })

    def environment_snapshot(self) -> dict[str, Any]:
        """environment_snapshot（固定会话环境）：随当前语音会话保存。"""
        return dict(self._environment.content)

    def restore_environment(self, content: dict[str, Any]) -> None:
        """restore_environment（恢复固定环境）：重启不改变既有上下文前缀。"""
        self._environment = ShadowContextFrame(revision=0, origin="runtime", kind="session_environment", content=dict(content))
        self._continuity_document = str(content.get("continuity_document") or "")

    @property
    def shadow_input_revision(self) -> int:
        return int(self.ledger.shadow_input_revision)

    @property
    def shadow_context_epoch(self) -> int:
        return self.ledger.shadow_context_epoch

    def shadow_context_snapshot(self) -> ShadowContextSnapshot:
        snapshot = self.ledger.shadow_context_snapshot()
        return ShadowContextSnapshot(
            epoch=snapshot.epoch, revision=snapshot.revision,
            frames=(self._environment, *snapshot.frames),
        )

    def research_context_snapshot(self) -> ShadowContextSnapshot:
        """research_context_snapshot（研究快照）：环境和完整已提交事实。"""
        return self.shadow_context_snapshot()

    def shadow_context_update(
        self, since_revision: int, *, epoch: int,
    ) -> ShadowContextUpdate | ShadowContextSnapshot:
        visible = self.shadow_input_revision
        if epoch == self.shadow_context_epoch and since_revision >= visible:
            return ShadowContextUpdate(
                epoch=epoch,
                from_revision=since_revision,
                to_revision=since_revision,
                frames=(),
            )
        update = self.ledger.shadow_context_update(since_revision, epoch=epoch)
        if isinstance(update, ShadowContextSnapshot):
            return ShadowContextSnapshot(
                epoch=update.epoch, revision=update.revision,
                frames=(self._environment, *update.frames),
            )
        return update

    def shadow_compaction_snapshot(self, *, recent_interactions: int = 10) -> ShadowContextSnapshot:
        """Keep recent dialogue verbatim; older semantics live in the model summary."""
        snapshot = self.ledger.shadow_context_snapshot()
        frames = list(snapshot.frames)
        interaction_indexes = [
            index for index, frame in enumerate(frames)
            if frame.origin in {"user", "main_agent"}
        ]
        keep_count = max(1, recent_interactions * 2)
        start = interaction_indexes[-keep_count] if len(interaction_indexes) > keep_count else 0
        return ShadowContextSnapshot(
            epoch=snapshot.epoch, revision=snapshot.revision,
            frames=(self._environment, *frames[start:]),
        )

    def set_shadow_runtime_state(self, *, available: bool | None = None, active: bool | None = None,
                                 activation_id: str | None = None) -> None:
        setter = getattr(self.ledger, "set_shadow_runtime_state", None)
        if callable(setter):
            setter(available=available, active=active, activation_id=activation_id)
