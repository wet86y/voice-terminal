"""周期临时图片库。图片不进入持久 SessionLedger（会话台账）。"""
from __future__ import annotations

import hashlib
import json
import math
import struct
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from threading import RLock
from .storage import ObservationStorage


class ObservationExpired(RuntimeError):
    """观察周期已经结束。"""


class ObservationReadLease:
    """读取租约：只冻结元数据和目录寿命，不把整批图片同时读入内存。"""
    def __init__(self, archive, rows):
        self.archive, self.rows, self.closed = archive, rows, False

    def read(self, asset_id):
        if self.closed:
            raise ObservationExpired("观察读取租约已释放")
        row = self.rows[asset_id]
        return deepcopy(row), self.archive._read_verified(row)


def timestamp(value: str | float) -> float:
    """完整时区时间或内部Unix（纪元秒）时间；不接受无时区字符串。"""
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("查询时间必须携带时区")
        value = parsed.timestamp()
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        raise ValueError("查询时间无效")
    return float(value)


class ObservationArchive:
    """单周期档案；关闭立即禁止新读取，在途租约释放后删除原件。"""

    def __init__(self, root: Path, cycle_id: str, *, capacity_bytes: int = 1024 ** 3,
                 storage=None, memory_seconds=600, memory_bytes=50 * 1024 ** 2):
        if not cycle_id or capacity_bytes <= 0:
            raise ValueError("周期标识与容量必须有效")
        self.storage = storage or ObservationStorage(root, memory_seconds=memory_seconds,
            memory_bytes=memory_bytes, capacity_bytes=capacity_bytes)
        self.storage.attach()
        self.path = self.storage.path
        self.cycle_id = cycle_id
        self.capacity_bytes = capacity_bytes
        self._rows: dict[str, dict] = {}
        self._transcripts: dict[tuple[str, int], dict] = {}  # 仅时间及存储键；字幕正文随成品分层迁移。
        self._bytes = 0
        self._leases = 0
        self._external_allocations = {}  # _external_allocations（同端DSH副本/编码的保守预算）。
        self._closed = False
        self._collected = False
        self._lock = RLock()
        self._publish_status()

    def add(self, metadata: dict, data: bytes) -> dict:
        with self._lock:
            self._ensure_open()
            row = deepcopy(metadata)
            asset_id = row.get("asset_id")
            if (not isinstance(asset_id, str) or not asset_id or len(asset_id) > 128
                    or row.get("cycle_id") != self.cycle_id):
                raise ValueError("拼图身份不属于当前周期")
            start, end = timestamp(row["from"]), timestamp(row["to"])
            frames = row.get("frames")
            if not isinstance(frames, list) or not 1 <= len(frames) <= 4 or start > end:
                raise ValueError("拼图时间范围或帧数无效")
            times = [timestamp(frame["captured_at"]) for frame in frames]
            if min(times) != start or max(times) != end:
                raise ValueError("拼图时间范围必须来自真实帧时间")
            if (not isinstance(data, bytes) or len(data) < 45
                    or not data.startswith(b"\x89PNG\r\n\x1a\n") or data[12:16] != b"IHDR"):
                raise ValueError("周期库只接收PNG（无损图片）成品")
            width, height = struct.unpack(">II", data[16:24])
            if (not 1 <= width <= 4096 or not 1 <= height <= 4096
                    or row.get("width") != width or row.get("height") != height):
                raise ValueError("拼图尺寸无效或与声明不符")
            digest = hashlib.sha256(data).hexdigest()
            if row.get("sha256") != digest or row.get("bytes") != len(data):
                raise ValueError("拼图长度或内容摘要不匹配")
            row.pop("data", None)
            if asset_id in self._rows:
                if self._rows[asset_id] != row:
                    raise ValueError("拼图标识发生内容冲突")
                return deepcopy(row)
            if self._bytes + self._external_bytes() + len(data) > self.capacity_bytes:
                raise BufferError("观察周期临时库已满，暂停新增采集")
            self.storage.put(self._image_key(row), data, end)
            self._rows[asset_id] = row
            self._bytes += len(data)
            self._publish_status()
            return deepcopy(row)

    def _external_bytes(self):
        return sum(sum(assets.values()) for assets in self._external_allocations.values())

    def reserve_external(self, owner, asset_ids):
        """DSH原件与编码共享本端周期预算；重复读取同一资产不重复预留。"""
        with self._lock:
            self._ensure_open()
            previous = self._external_allocations.get(owner, {})
            updated = dict(previous)
            for identity in asset_ids:
                row = self._rows[identity]
                # 原始编码、处理中像素和一份请求变体均预留；本地适配器不得超过该信用额度。
                pixels = max(row["width"] * row["height"] * 4, 798 * 450 * 4)
                updated[identity] = row["bytes"] + 2 * (pixels + 4096)
            added = sum(updated.values()) - sum(previous.values())
            if self._bytes + self._external_bytes() + added > self.capacity_bytes:
                raise BufferError("本端周期图预算不足，已保留原件；DSH副本与周期库共享容量")
            self._external_allocations[owner] = updated
            try:
                self.storage.reserve_external((self.cycle_id, owner), sum(updated.values()))
            except BaseException:
                self._external_allocations[owner] = previous
                raise
            self._publish_status()
            return sum(updated.values())

    def _ensure_open(self):
        if self._closed:
            raise ObservationExpired("观察周期已失效")

    def add_batch(self, rows: list[tuple[dict, bytes]]) -> list[dict]:
        """整批提交；容量或校验失败不能留下半批可查询材料。"""
        with self._lock:
            self._ensure_open()
            before, previous_bytes = dict(self._rows), self._bytes
            try:
                with self.storage.transaction():
                    return [self.add(metadata, data) for metadata, data in rows]
            except BaseException:
                self._rows, self._bytes = before, previous_bytes
                self._publish_status()
                raise

    def _image_key(self, row):
        return f"image:{self.cycle_id}:{row['asset_id']}"

    def add_transcript(self, row, *, replacing_audio=None):
        """add_transcript（保存识别成品）：正文不留在独立的无限内存列表中。"""
        with self._lock:
            self._ensure_open()
            row = deepcopy(row)
            capture = row.get("capture_cycle_id", row.get("cycle_id", self.cycle_id))
            row["capture_cycle_id"], row["cycle_id"] = capture, self.cycle_id
            sequence = (capture, row["sequence"])
            key = f"text:{self.cycle_id}:{capture}:{row['sequence']}"
            data = json.dumps(row, ensure_ascii=False, sort_keys=True).encode("utf-8")
            self.storage.put(key, data, timestamp(row["to"]), replacing_audio=replacing_audio)
            self._transcripts[sequence] = {"key": key, "from": row["from"], "to": row["to"]}
            if replacing_audio is not None:
                self.storage.release_audio(replacing_audio)
            self._publish_status()

    def transcripts(self, first, last):
        with self._lock:
            self._ensure_open()
            return [json.loads(self.storage.get(row["key"]))
                    for row in sorted(self._transcripts.values(), key=lambda value: (value["from"], value["key"]))
                    if row["from"] <= last and row["to"] >= first]

    def transcript_keys(self, first, last, capture):
        with self._lock:
            self._ensure_open()
            return {key for key, row in self._transcripts.items() if key[0] == capture
                    and row["from"] <= last and row["to"] >= first}

    @contextmanager
    def lease(self, asset_ids: list[str]):
        """lease（冻结读取租约）：关闭后仅已取得的请求可读完。"""
        with self.pin(asset_ids) as held:
            yield [held.read(asset_id) for asset_id in asset_ids]

    @contextmanager
    def pin(self, asset_ids: list[str]):
        """pin（请求级冻结）：已经取得的跨进程读取可在周期结束后完成。"""
        with self._lock:
            self._ensure_open()
            rows = {asset_id: deepcopy(self._rows[asset_id]) for asset_id in asset_ids}
            self._leases += 1
            self._publish_status()
            held = ObservationReadLease(self, rows)
        try:
            yield held
        finally:
            with self._lock:
                held.closed = True
                self._leases -= 1
                self._collect()
                self._publish_status()

    def _read_verified(self, row: dict) -> bytes:
        data = self.storage.get(self._image_key(row))
        if len(data) != row["bytes"] or hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise ValueError("周期图片损坏")
        return data

    def query(self, *, at=None, start=None, end=None, offset=0, limit=8) -> dict:
        with self._lock:
            self._ensure_open()
            if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 8:
                raise ValueError("分页参数无效")
            rows = sorted(self._rows.values(), key=lambda r: (r["from"], r["to"], r["asset_id"]))
            if at is not None:
                if start is not None or end is not None or offset:
                    raise ValueError("时间点与区间查询不得混用")
                point = timestamp(at)
                distance = lambda row: max(row["from"] - point, point - row["to"], 0)
                nearest = lambda row: min(abs(timestamp(f["captured_at"]) - point) for f in row["frames"])
                selected = sorted(rows, key=lambda row: (distance(row), nearest(row), row["from"], row["asset_id"]))[:1]
                return {"assets": [{**deepcopy(row), "match_distance_seconds": distance(row)} for row in selected], "next_offset": None}
            first, last = timestamp(start), timestamp(end)
            if first > last:
                raise ValueError("查询区间倒置")
            matching = [row for row in rows if row["from"] <= last and row["to"] >= first]
            return {"assets": deepcopy(matching[offset:offset + limit]), "next_offset": offset + limit if offset + limit < len(matching) else None}

    def invalidate(self):
        """立即禁止新读取；实际回收由后台 close 或最后一个读取租约完成。"""
        self._closed = True
        self._status_snapshot = {**self._status_snapshot, "closed": True}

    def close(self):
        self.invalidate()
        with self._lock:
            self._collect()
            self._publish_status()

    def _collect(self):
        if self._closed and not self._leases and not self._collected:
            self._collected = True
            self._rows.clear()
            self._transcripts.clear()
            self._bytes = 0
            self._external_allocations.clear()
            self.storage.detach()

    def _publish_status(self):
        self._status_snapshot = {"cycle_id": self.cycle_id, "closed": self._closed, "assets": len(self._rows),
                    "bytes": self._bytes, "external_reserved_bytes": self._external_bytes(), "leases": self._leases,
                    "transcripts": len(self._transcripts)}

    def status(self):
        return {**self._status_snapshot, **self.storage.status()}
