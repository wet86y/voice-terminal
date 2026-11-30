"""CycleFiles（周期云端附件）：上传复用、请求租约和只含标识的回收日志。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Awaitable, Callable

from ..paths import atomic_json
from .archive import ObservationExpired


class CycleFiles:
    def __init__(self, root: Path, scope: str, *,
                 upload: Callable[[bytes, str], Awaitable[dict]],
                 delete: Callable[[str], Awaitable[None]]):
        root.mkdir(parents=True, exist_ok=True)
        self.scope = scope
        self.path = root / ("cloud-files-" + hashlib.sha256(scope.encode()).hexdigest() + ".json")
        self.upload, self.delete = upload, delete
        self.active: set[str] = set()
        self.retired: set[str] = set()
        self.leases: dict[str, int] = {}
        self.records: dict[str, dict] = {}
        self.cache: dict[tuple, dict] = {}
        self.locks: dict[tuple, asyncio.Lock] = {}
        self.tasks: set[asyncio.Task] = set()
        self.last_error: str | None = None
        self._draining = asyncio.Lock()
        self._saving = asyncio.Lock()
        self._cleanup_requested = False
        if self.path.exists():
            value = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(value, dict) or value.get("version") != 1 or value.get("scope") != scope or not isinstance(value.get("files"), list):
                raise ValueError("云端附件回收日志无效，保留原文件")
            for row in value["files"]:
                if (not isinstance(row, dict) or not self._valid_id(row.get("file_id"))
                        or set(row) != {"file_id", "expires_at", "cycle_id", "digest", "media_type"}
                        or not isinstance(row.get("cycle_id"), str) or not row["cycle_id"]
                        or isinstance(row.get("expires_at"), bool)
                        or not isinstance(row.get("expires_at"), (int, float))
                        or not math.isfinite(row["expires_at"])
                        or not isinstance(row.get("digest"), str) or re.fullmatch(r"[0-9a-f]{64}", row["digest"]) is None
                        or row.get("media_type") not in {"image/png", "image/jpeg"}):
                    raise ValueError("云端附件回收项无效，保留原文件")
                self.records[row["file_id"]] = row
                self.retired.add(row["cycle_id"])

    @staticmethod
    def _valid_id(value):
        return isinstance(value, str) and re.fullmatch(r"file-api-[A-Za-z0-9_-]{1,128}", value) is not None

    def start_cycle(self, cycle_id: str):
        if not isinstance(cycle_id, str) or not cycle_id or len(cycle_id) > 128 or cycle_id in self.retired:
            raise ValueError("周期标识无效或已退役")
        self.active.add(cycle_id)

    @contextmanager
    def lease(self, cycle_id: str):
        if cycle_id not in self.active:
            raise ObservationExpired("观察周期已失效，不能建立新的附件引用")
        self.leases[cycle_id] = self.leases.get(cycle_id, 0) + 1
        try:
            yield
        finally:
            self.leases[cycle_id] -= 1
            if not self.leases[cycle_id]:
                self.leases.pop(cycle_id)
                if cycle_id in self.retired:
                    self._schedule()

    async def resolve(self, cycle_id: str, data: bytes, media_type: str) -> str:
        if not self.leases.get(cycle_id):
            raise ObservationExpired("图片准备必须持有冻结请求租约")
        if not isinstance(data, bytes) or not data or media_type not in {"image/png", "image/jpeg"}:
            raise ValueError("观察附件数据无效")
        key = (cycle_id, hashlib.sha256(data).hexdigest(), media_type)
        lock = self.locks.setdefault(key, asyncio.Lock())
        async with lock:
            row = self.cache.get(key)
            if row is None or row["expires_at"] <= time.time():
                value = await self.upload(data, media_type)
                if not self._valid_id(value.get("id")):
                    raise ValueError("官方附件接口未返回有效标识")
                expires = value.get("expires_at")
                if isinstance(expires, bool) or not isinstance(expires, (float, int)) or not math.isfinite(expires) or expires <= time.time():
                    expires = time.time() + 604800
                row = {"file_id": value["id"], "expires_at": expires, "cycle_id": cycle_id,
                       "digest": key[1], "media_type": media_type}
                self.records[row["file_id"]] = row
                # 后台上传者持久登记后发布引用；命中缓存不重复落盘。
                await self._save()
                self.cache[key] = row
            return row["file_id"]

    def invalidate(self, file_ids: set[str]):
        """传输引用失效后允许重传，原有云端收据仍归当前周期回收。"""
        self.cache = {key: row for key, row in self.cache.items() if row["file_id"] not in file_ids}

    def retire_cycle(self, cycle_id: str):
        self.active.discard(cycle_id)
        self.retired.add(cycle_id)
        self._schedule()

    def _schedule(self):
        self._cleanup_requested = True
        if self.tasks:
            return
        async def run():
            while self._cleanup_requested:
                self._cleanup_requested = False
                await self.drain()
        task = asyncio.create_task(run(), name="observation-cloud-cleanup")
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def schedule_cleanup(self):
        self._schedule()

    async def _save(self):
        async with self._saving:
            value = {"version": 1, "scope": self.scope, "files": list(self.records.values())}
            await asyncio.to_thread(atomic_json, self.path, value)

    async def drain(self):
        async with self._draining:
            for file_id, row in list(self.records.items()):
                cycle = row["cycle_id"]
                if cycle in self.active or self.leases.get(cycle):
                    continue
                succeeded = row["expires_at"] <= time.time()
                if not succeeded:
                    for attempt in range(3):
                        try:
                            await self.delete(file_id)
                            succeeded = True
                            break
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            self.last_error = type(exc).__name__
                            if attempt < 2:
                                await asyncio.sleep(.8 * 2 ** attempt)
                if succeeded:
                    self.records.pop(file_id, None)
            try:
                await self._save()
            except Exception as exc:
                self.last_error = type(exc).__name__
            live = set(self.records)
            self.cache = {key: row for key, row in self.cache.items() if row["file_id"] in live}
            self.locks = {key: lock for key, lock in self.locks.items() if key[0] in self.active or self.leases.get(key[0])}

    async def flush(self):
        """等待已安排的回收任务；活动请求不在此等待。"""
        while self.tasks:
            await asyncio.gather(*tuple(self.tasks), return_exceptions=True)
