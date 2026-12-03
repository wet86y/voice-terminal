"""跨窗口衔接文档（continuity document）和静默会话整理器。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)

CONTINUITY_MAX_CHARS = 6000
CONTINUITY_IDLE_SECONDS = 60 * 60


class ContinuityManager:
    """保留既有交接文档，调度一小时静默压缩。"""

    def __init__(
        self,
        path: Path,
        *,
        on_idle: Callable[[], Awaitable[None]],
        on_document_changed: Callable[[str], None] | None = None,
        idle_seconds: float = CONTINUITY_IDLE_SECONDS,
        max_document_chars: int = CONTINUITY_MAX_CHARS,
    ) -> None:
        self.path = path
        self.on_idle = on_idle
        self.on_document_changed = on_document_changed
        self._dispatches: set[asyncio.Task] = set()
        self.idle_seconds = max(0.0, float(idle_seconds))
        self.max_document_chars = max_document_chars
        self.document = self._read_document()
        self._idle_task: asyncio.Task | None = None

    def _read_document(self) -> str:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return ""
        except (OSError, ValueError) as exc:
            logger.warning("continuity.document_read_failed error=%s", type(exc).__name__)
            return ""
        text = value.get("document") if isinstance(value, dict) else ""
        return text if isinstance(text, str) else ""

    def _bounded(self, value: str) -> str:
        text = "\n".join(line.rstrip() for line in str(value or "").splitlines()).strip()
        if len(text) > self.max_document_chars:
            raise ValueError("交接文档超限，保留原文档等待压缩重试。")
        return text

    def user_started(self) -> None:
        """活动撤销未到期的静默计时，已分发的候选由会话检查点接管。"""
        if self._idle_task is not None:
            self._idle_task.cancel()
            self._idle_task = None

    def arm(self, anchor_wall_time: float) -> None:
        self.user_started()
        self._idle_task = asyncio.create_task(self._wait_then_dispatch(anchor_wall_time), name="session-idle-compaction")

    async def _wait_then_dispatch(self, anchor: float) -> None:
        await asyncio.sleep(max(0.0, anchor + self.idle_seconds - time.time()))
        task = asyncio.current_task()
        self._idle_task = None
        self._dispatches.add(task)
        try:
            await self.on_idle()
        except Exception:
            logger.exception("session.idle_compaction_dispatch_failed")
        finally:
            self._dispatches.discard(task)

    def _replace_document(self, text: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
        payload = json.dumps({"schema_version": 1, "document": text}, ensure_ascii=False, indent=2)
        try:
            with temporary.open("w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            temporary.unlink(missing_ok=True)
        self.document = text
        if self.on_document_changed is not None:
            self.on_document_changed(text)

    async def close(self) -> None:
        self.user_started()
        for task in self._dispatches:
            task.cancel()
        if self._dispatches:
            await asyncio.gather(*self._dispatches, return_exceptions=True)
