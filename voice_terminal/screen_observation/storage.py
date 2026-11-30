"""观察成品分层存储：近期仅在内存，迁出后仅在本回合临时磁盘流。"""
from __future__ import annotations

import hashlib
import heapq
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from threading import RLock


class ObservationStorage:
    """图片、字幕与待识别音频共享预算；音频优先取得可借用的热内存。"""

    def __init__(self, root: Path, *, memory_seconds=600, memory_bytes=50 * 1024 ** 2,
                 capacity_bytes=1024 ** 3, clock=time.time, audio_memory_bytes=15 * 1024 ** 2):
        if memory_seconds < 0 or memory_bytes < 0 or capacity_bytes <= 0:
            raise ValueError("观察存储时长和容量无效")
        self._directory = tempfile.TemporaryDirectory(prefix="observation-", dir=root.resolve(strict=True))
        self.path = Path(self._directory.name)
        # 删除随句柄关闭；异常退出也由操作系统释放冷材料。
        self._stream = tempfile.TemporaryFile(mode="w+b", dir=self.path, prefix="materials-")
        self.memory_seconds, self.memory_limit = memory_seconds, memory_bytes
        self.audio_memory_limit = min(memory_bytes, max(0, audio_memory_bytes))
        self.capacity_bytes, self.clock = capacity_bytes, clock
        self._hot: dict[str, bytes] = {}
        self._cold: dict[str, tuple[int, int]] = {}
        self._times: dict[str, float] = {}
        self._sizes: dict[str, int] = {}
        self._digests: dict[str, str] = {}
        self._external: dict[tuple, int] = {}
        self._audio: dict[str, tuple[bytes | object, int, str]] = {}
        self._audio_memory_bytes = self._audio_bytes = 0
        self.capacity_revision = 0
        self.capacity_listeners = set()
        self._memory_bytes = self._bytes = self._owners = 0
        self._age = []  # 最早采集时间堆，正常写入不扫描整个回合索引。
        self._undo = []  # 仅当前事务的回滚动作，不复制整库索引。
        self._depth = 0
        self.closed = False
        self._lock = RLock()
        self._publish_status()

    def attach(self):
        with self._lock:
            self._ensure_open()
            self._owners += 1

    def detach(self):
        with self._lock:
            self._owners -= 1
            if self._owners == 0:
                self.closed = True
                self._hot.clear()
                self._cold.clear()
                self._times.clear()
                self._sizes.clear()
                self._digests.clear()
                self._external.clear()
                for value, _, _ in self._audio.values():
                    if not isinstance(value, bytes):
                        value.close()
                self._audio.clear()
                self._audio_memory_bytes = self._audio_bytes = 0
                self._age.clear()
                self._memory_bytes = self._bytes = 0
                self._stream.close()
                self._directory.cleanup()
                self._publish_status()

    def _ensure_open(self):
        if self.closed:
            raise RuntimeError("观察回合存储已关闭")

    @contextmanager
    def transaction(self):
        """transaction（原子迁移）：写盘失败恢复原内存、索引及磁盘长度。"""
        with self._lock:
            self._ensure_open()
            checkpoint = len(self._undo)
            counters = self._memory_bytes, self._bytes
            self._depth += 1
            self._stream.seek(0, 2)
            length = self._stream.tell()
            try:
                yield
            except BaseException:
                for action, key, value in reversed(self._undo[checkpoint:]):
                    if action == "insert":
                        for mapping in (self._hot, self._cold, self._times, self._sizes, self._digests):
                            mapping.pop(key, None)
                    elif action == "spill":
                        self._cold.pop(key, None)
                        self._hot[key] = value
                    elif action == "push":
                        self._age.remove(value)
                        heapq.heapify(self._age)
                    else:
                        heapq.heappush(self._age, value)
                del self._undo[checkpoint:]
                self._memory_bytes, self._bytes = counters
                self._stream.truncate(length)
                raise
            finally:
                self._depth -= 1
                if self._depth == 0:
                    self._undo.clear()
                    self._publish_status()

    def put(self, key: str, data: bytes, captured_at: float, *, replacing_audio=None):
        with self.transaction():
            digest = hashlib.sha256(data).hexdigest()
            if key in self._sizes:
                if self._sizes[key] != len(data) or self._digests[key] != digest:
                    raise ValueError("观察材料身份发生内容冲突")
                return
            credit = self._audio.get(replacing_audio, (None, 0, None))[1]
            if self._bytes - credit + sum(self._external.values()) + len(data) > self.capacity_bytes:
                raise BufferError("观察回合归档容量已满，已保留现有材料")
            self._undo.append(("insert", key, None))
            self._hot[key] = data
            self._times[key], self._sizes[key], self._digests[key] = captured_at, len(data), digest
            self._bytes += len(data)
            self._memory_bytes += len(data)
            age = (captured_at, key)
            self._undo.append(("push", key, age))
            heapq.heappush(self._age, age)
            audio = self._audio.get(replacing_audio)
            self._maintain(memory_credit=audio[1] if audio and isinstance(audio[0], bytes) else 0)

    def put_audio(self, key: str, data: bytes):
        """只有未识别原件进入此队列；冷片段独占临时句柄，消费即释放磁盘。"""
        with self._lock:
            self._ensure_open()
            digest = hashlib.sha256(data).hexdigest()
            previous = self._audio.get(key)
            if previous is not None:
                if previous[1:] != (len(data), digest):
                    raise ValueError("程序音材料身份发生内容冲突")
                return
            if self._bytes + sum(self._external.values()) + len(data) > self.capacity_bytes:
                raise BufferError("观察回合归档容量已满，已保留现有材料")
            hot = self._audio_memory_bytes + len(data) <= self.audio_memory_limit
            value = data
            if not hot:
                value = tempfile.TemporaryFile(mode="w+b", dir=self.path, prefix="audio-")
                try:
                    if value.write(data) != len(data):
                        raise OSError("程序音暂存写入不完整")
                    value.flush()
                except BaseException:
                    value.close()
                    raise
            else:
                # 先给本次音频预留额度，再按原规则迁冷图片；失败保持原片段可重试。
                self._memory_bytes += len(data)
                try:
                    self.maintain()
                except BaseException:
                    self._memory_bytes -= len(data)
                    self._publish_status()
                    raise
                self._audio_memory_bytes += len(data)
            self._audio[key] = (value, len(data), digest)
            self._audio_bytes += len(data)
            self._bytes += len(data)
            self._publish_status()

    def get_audio(self, key: str) -> bytes:
        with self._lock:
            self._ensure_open()
            value, size, digest = self._audio[key]
            if isinstance(value, bytes):
                return value
            value.seek(0)
            data = value.read(size)
            if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                raise ValueError("程序音暂存材料损坏")
            return data

    def release_audio(self, key: str):
        with self._lock:
            record = self._audio.pop(key, None)
            if record is None:
                return
            value, size, _ = record
            if isinstance(value, bytes):
                self._audio_memory_bytes -= size
                self._memory_bytes -= size
            else:
                value.close()
            self._audio_bytes -= size
            self._bytes -= size
            self._publish_status()
            self._capacity_released()

    def _capacity_released(self):
        self.capacity_revision += 1
        for callback in tuple(self.capacity_listeners):
            callback()

    def _maintain(self, *, memory_credit=0):
        cutoff = self.clock() - self.memory_seconds
        while self._age:
            captured_at, key = self._age[0]
            if captured_at > cutoff and self._memory_bytes - memory_credit <= self.memory_limit:
                break
            age = heapq.heappop(self._age)
            self._undo.append(("pop", key, age))
            data = self._hot[key]
            self._stream.seek(0, 2)
            offset = self._stream.tell()
            if self._stream.write(data) != len(data):
                raise OSError("观察材料迁移写入不完整")
            self._stream.flush()
            self._stream.seek(offset)
            if hashlib.sha256(self._stream.read(len(data))).hexdigest() != self._digests[key]:
                raise OSError("观察材料迁移校验失败")
            self._cold[key] = (offset, len(data))
            self._undo.append(("spill", key, data))
            del self._hot[key]
            self._memory_bytes -= len(data)

    def maintain(self):
        with self.transaction():
            self._maintain()

    def get(self, key: str) -> bytes:
        with self._lock:
            self._ensure_open()
            if key in self._hot:
                return self._hot[key]
            offset, length = self._cold[key]
            self._stream.seek(offset)
            data = self._stream.read(length)
            if len(data) != length or hashlib.sha256(data).hexdigest() != self._digests[key]:
                raise ValueError("观察磁盘材料损坏")
            return data

    def reserve_external(self, owner, size):
        with self._lock:
            self._ensure_open()
            added = size - self._external.get(owner, 0)
            if self._bytes + sum(self._external.values()) + added > self.capacity_bytes:
                raise BufferError("观察回合外部图片预算已满")
            self._external[owner] = size
            self._publish_status()
            if added < 0:
                self._capacity_released()

    def _publish_status(self):
        self._status_snapshot = {"memory_bytes": self._memory_bytes, "disk_bytes": self._bytes - self._memory_bytes,
                    "memory_items": len(self._hot), "disk_items": len(self._cold),
                    "memory_limit_bytes": self.memory_limit, "memory_window_seconds": self.memory_seconds,
                    "capacity_bytes": self.capacity_bytes, "material_bytes": self._bytes,
                    "audio_memory_limit_bytes": self.audio_memory_limit,
                    "audio_memory_bytes": self._audio_memory_bytes,
                    "audio_pending_bytes": self._audio_bytes, "audio_items": len(self._audio),
                    "external_reserved_bytes": sum(self._external.values())}

    def status(self):
        """主语音只复制上次写事务发布的标量，不等待迁冷或音频临时盘锁。"""
        return dict(self._status_snapshot)
