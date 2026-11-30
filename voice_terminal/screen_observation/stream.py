"""观察长期通道：独立图像/音频窗口、分块及累计接收水位。"""
from __future__ import annotations

import asyncio
import json
import struct
from copy import deepcopy

PROTOCOL_VERSION = 1
CHUNK_BYTES = 64 * 1024
MAX_HEADER_BYTES = 16 * 1024
MAX_IMAGE_BYTES = 2 * 1024 ** 2
MAX_AUDIO_BYTES = 96_000
LANE_WINDOW = 2


def decode_packet(raw: bytes):
    if len(raw) < 6:
        raise ValueError("观察流帧被截断")
    size, = struct.unpack_from("<I", raw)
    if not 2 <= size <= MAX_HEADER_BYTES or len(raw) < size + 4:
        raise ValueError("观察流控制头长度无效")
    header = json.loads(raw[4:4 + size])
    payload = raw[4 + size:]
    if not isinstance(header, dict) or len(payload) > CHUNK_BYTES:
        raise ValueError("观察流分块超过边界")
    return header, payload


class MaterialDecoder:
    """每路只有一个组装对象；两路可交错，完整性校验由既有材料库完成。"""
    def __init__(self, cycle_id, *, window=None):
        self.cycle_id, self.window = cycle_id, window
        self._parts = {}
        self.received = {"image": 0, "audio": 0}

    def accept(self, header, payload):
        kind = header.get("kind")
        if kind not in {"image", "audio"}:
            raise ValueError("观察流材料类型无效")
        sequence, offset, total = (header.get(k) for k in ("sequence", "offset", "total"))
        maximum = MAX_IMAGE_BYTES if kind == "image" else MAX_AUDIO_BYTES
        if (type(sequence) is not int or not 0 < sequence <= 2 ** 53 - 1
                or type(offset) is not int or type(total) is not int
                or not 0 < total <= maximum or not 0 <= offset < total
                or not payload or len(payload) > CHUNK_BYTES or offset + len(payload) > total):
            raise ValueError("观察流材料范围无效")
        if sequence <= self.received[kind]:
            return None
        if offset == 0:
            if kind in self._parts:
                raise ValueError("观察流材料尚未结束")
            metadata = header.get("metadata")
            if not isinstance(metadata, dict) or metadata.get("cycle_id") != self.cycle_id:
                raise ValueError("观察流材料不属于当前周期")
            if kind == "image":
                frames = metadata.get("frames")
                if (metadata.get("bytes") != total or not isinstance(frames, list)
                        or not 1 <= len(frames) <= 4):
                    raise ValueError("观察图像大小或代表帧无效")
                previous = self.received[kind]
                for frame in frames:
                    seq, at = frame.get("sequence"), frame.get("device_time_us")
                    if (type(seq) is not int or not previous < seq <= sequence
                            or type(at) is not int or not 0 <= at <= 2 ** 53 - 1
                            or frame.get("segment_id") != metadata.get("segment_id")):
                        raise ValueError("观察代表帧归属或设备时刻无效")
                    previous = seq
                if previous != sequence:
                    raise ValueError("观察图像接收水位无效")
            else:
                first, last = metadata.get("device_from_us"), metadata.get("device_to_us")
                endpoint = metadata.get("endpoint")
                if (metadata.get("sequence") != sequence or total % 2
                        or type(first) is not int or type(last) is not int
                        or not 0 < first < last <= 2 ** 53 - 1 or last - first > 4_000_000
                        or type(metadata.get("discontinuity_before")) is not bool
                        or not isinstance(endpoint, dict)):
                    raise ValueError("程序音设备范围无效")
                if self.window is not None:
                    if endpoint != {"kind": "process_tree", "id": str(self.window["process_id"])}:
                        raise ValueError("程序音来源与指定窗口不符")
                elif endpoint.get("kind") not in {"device_mix", "output_endpoint"}:
                    raise ValueError("程序音来源与整屏观察不符")
            self._parts[kind] = (sequence, total, deepcopy(metadata), bytearray())
        pending = self._parts.get(kind)
        if pending is None or pending[0] != sequence or pending[1] != total or len(pending[3]) != offset:
            raise ValueError("观察流分块不连续")
        pending[3].extend(payload)
        if len(pending[3]) != total:
            return None
        self._parts.pop(kind)
        self.received[kind] = sequence
        return kind, sequence, pending[2], bytes(pending[3])

    def reconnect(self, received):
        self._parts.clear()
        self.received = dict(received)


class ObservationStream:
    """传输与材料接管分开；慢图片入库不会占用音频收件队列。"""
    streaming = True

    def __init__(self, *, window=None):
        self.window = window
        self.cycle_id = None
        self.received = {"image": 0, "audio": 0}
        self._queues = {kind: asyncio.Queue(LANE_WINDOW) for kind in self.received}
        self._consumer_tasks = []
        self._closed = False
        self._ready = asyncio.Event()
        self._activated = False
        self._decoder = None
        self._cycle = None
        self.state = {}

    def bind(self, cycle):
        self._cycle = cycle

    def activate_receivers(self):
        self._activated = True
        self._ready.set()
        if self.state:
            self._cycle.receive_state(self.state)

    def start_receivers(self, cycle_id):
        self.cycle_id = cycle_id
        self._decoder = MaterialDecoder(cycle_id, window=self.window)
        self._consumer_tasks = [asyncio.create_task(self._consume(kind),
            name=f"observation-{kind}-receive") for kind in self._queues]

    async def ingest(self, header, payload=b""):
        if self._closed:
            return
        if header.get("kind") == "state":
            value = header.get("state")
            if not isinstance(value, dict) or value.get("cycle_id") != self.cycle_id:
                raise ValueError("观察状态不属于当前周期")
            self.state.update(value)
            if self._cycle is not None and self._ready.is_set():
                self._cycle.receive_state(value)
            return
        material = self._decoder.accept(header, payload)
        if material is not None:
            self._queues[material[0]].put_nowait(material)

    async def _consume(self, kind):
        try:
            await self._ready.wait()
            while not self._closed:
                _, sequence, metadata, payload = await self._queues[kind].get()
                while not self._closed:
                    await self._ready.wait()
                    capacity_revision = self._cycle.archive.storage.capacity_revision
                    try:
                        if kind == "image":
                            await self._cycle.receive_image(sequence, metadata, payload)
                        elif self._cycle.audio is not None:
                            await self._cycle.audio.receive(metadata, payload)
                        break
                    except BufferError:
                        # 额度因音频消费而释放；复用材料接管通知，不另建重试轮询。
                        self._cycle.capacity_available.clear()
                        self._cycle.state[f"{kind}_receive_state"] = "capacity"
                        if capacity_revision != self._cycle.archive.storage.capacity_revision:
                            continue
                        await self._cycle.capacity_available.wait()
                if not self._closed:
                    self._cycle.state.pop(f"{kind}_receive_state", None)
                    self.received[kind] = sequence
                    await self.send_ack()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if not self._closed:
                self.state["error"] = str(error)[:240]
                self._cycle.receive_state({f"{kind}_error": self.state["error"]})

    async def stop_receivers(self):
        self._closed = True
        for task in self._consumer_tasks:
            task.cancel()
        await asyncio.gather(*self._consumer_tasks, return_exceptions=True)
        self._consumer_tasks.clear()


class ObservationStreamHub:
    def __init__(self):
        self._streams = {}

    def register(self, transport):
        key = transport.device_id, transport.cycle_id
        if key in self._streams:
            raise RuntimeError("观察传输周期已经登记")
        self._streams[key] = transport

    def find(self, device_id, cycle_id):
        return self._streams.get((device_id, cycle_id))

    def unregister(self, transport):
        key = transport.device_id, transport.cycle_id
        if self._streams.get(key) is transport:
            self._streams.pop(key)
