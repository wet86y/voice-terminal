"""观察事务验证：后到帧、接收重试、周期失效和临时历史。"""
import asyncio
import hashlib
import struct
import zlib

import pytest

from voice_terminal.screen_observation.coordinator import ObservationCycle
from voice_terminal.screen_observation.archive import ObservationExpired
from voice_terminal.session.ledger import SessionLedger


def material(sequence):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    data = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    data += chunk(b"IDAT", zlib.compress(bytes([0, sequence, 0, 0]))) + chunk(b"IEND", b"")
    return {"asset_id": str(sequence), "cycle_id": "cycle", "segment_id": "segment",
        "from": float(sequence), "to": float(sequence), "width": 1, "height": 1,
        "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        "frames": [{"sequence": sequence, "captured_at": sequence}]}, data


from voice_terminal.screen_observation.stream import ObservationStream

class Transport(ObservationStream):
    """正式推流接口的内存夹具；不模拟已退役的文件交付。"""
    def __init__(self):
        super().__init__()
        self.sequence, self.calls, self.gate = 1, [], None
        self.fail_ack = False
    async def open(self, cycle):
        self.start_receivers(cycle)
        return {"state": "running", "cycle_id": cycle}
    async def request(self, operation, **arguments):
        self.calls.append((operation, arguments))
        return {"sequence":self.sequence, "major_through":0,
                "device_time_us":1_000_000}
    async def push(self, sequence=None):
        sequence = self.sequence if sequence is None else sequence
        self._cycle.receive_state({"sequence":sequence})
        if self.gate:
            await self.gate.wait()
        await self._cycle.receive_image(sequence, *material(sequence))
    async def send_ack(self):
        self.calls.append(("ack", dict(self.received)))
        if self.fail_ack:
            self.fail_ack = False
            raise OSError("合成回执丢失")
    def abort(self):
        self._closed = True
    async def close(self):
        self.calls.append(("close", {}))
        await self.stop_receivers()


def test_image_ingest_and_encoding_start_independently_and_ready_memory_is_accounted(tmp_path, monkeypatch):
    import threading
    from voice_terminal.providers import request_encoding

    async def run():
        cycle = ObservationCycle(tmp_path, Transport(), SessionLedger().secondary_mailbox,
                                 device_id="local", cycle_id="cycle")
        entered, encoding = threading.Event(), threading.Event()
        original_add, original_encode = cycle.archive.add, request_encoding.prepare_image

        def add(*args):
            entered.set()
            assert encoding.wait(1), "入库不能串行挡住同一原件的编码"
            return original_add(*args)

        def encode(*args):
            assert entered.wait(1)
            encoding.set()
            return original_encode(*args)

        monkeypatch.setattr(cycle.archive, "add", add)
        monkeypatch.setattr(request_encoding, "prepare_image", encode)
        await cycle.start()
        try:
            await cycle.transport.push()
            image = cycle._encoded["1"]
            assert cycle.ready_through == 1
            assert cycle._encoded_bytes == image.prepared_bytes == len(image) + len(image.encoded_url)
            cycle.consume("stream-cycle-1")
            assert cycle._encoded_bytes == 0 and not cycle._encoded
        finally:
            await cycle.close()
    asyncio.run(run())


def test_receive_retry_is_idempotent_and_later_frames_remain_pending(tmp_path):
    async def run():
        ledger, transport = SessionLedger(), Transport()
        cycle = ObservationCycle(tmp_path, transport, ledger.secondary_mailbox, device_id="local",cycle_id="cycle")
        major=[];cycle.on_major=lambda:major.append(cycle.ready_through)
        await cycle.start()
        try:
            cycle.major_through=1
            await transport.push()
            await transport.push()  # 累计确认丢失后同一材料重传，原图和信箱不重复。
            assert cycle.archive.status()["assets"]==1 and major==[1]
            frozen=ledger.secondary_mailbox.snapshot()
            transport.sequence=2;await transport.push()
            ledger.secondary_mailbox.consume(frozen);cycle.consume("stream-cycle-1")
            assert next(iter(ledger.secondary_mailbox.snapshot().values()))["payload"]["through_seq"]==2
            assert cycle.consumed_through==1 and cycle.received_through==2
        finally:
            await cycle.close()
        assert not ledger.secondary_mailbox.snapshot()
        with pytest.raises(ObservationExpired):cycle.query(at=1)
    asyncio.run(run())


def test_cycle_invalidation_prevents_late_material_from_resurrecting_archive(tmp_path):
    async def run():
        ledger,transport=SessionLedger(),Transport();transport.gate=asyncio.Event()
        cycle=ObservationCycle(tmp_path,transport,ledger.secondary_mailbox,device_id="local",cycle_id="cycle")
        await cycle.start()
        pending=asyncio.create_task(transport.push())
        await asyncio.sleep(0);cycle.invalidate();transport.gate.set()
        with pytest.raises(ObservationExpired):await pending
        assert cycle.archive.status()["closed"]
        await cycle.close()
        assert not cycle.archive.path.exists()
    asyncio.run(run())


def test_background_maintenance_never_polls_or_pulls_material(tmp_path):
    async def run():
        ledger,transport=SessionLedger(),Transport()
        cycle=ObservationCycle(tmp_path,transport,ledger.secondary_mailbox,device_id="local",cycle_id="cycle")
        await cycle.start();cycle.schedule_poll();await cycle._polling
        assert transport.calls==[] and cycle.received_through==0
        await transport.push(64)
        assert cycle.received_through==64 and cycle.consumed_through==0
        assert not cycle.pending_batches()[0]["projected"]
        assert next(iter(ledger.secondary_mailbox.snapshot().values()))["payload"]["through_seq"]==64
        await cycle.close()
    asyncio.run(run())


def test_gap_increment_updates_open_range_and_preserves_previous_ranges(tmp_path):
    async def run():
        cycle=ObservationCycle(tmp_path,Transport(),SessionLedger().secondary_mailbox,device_id="local",cycle_id="cycle")
        await cycle.start()
        for gaps in ([{"gap_id":1,"from":2.,"to":None,"reason":"manual"}],
            [{"gap_id":1,"from":2.,"to":3.,"reason":"manual"},{"gap_id":2,"from":8.,"to":None,"reason":"capture_error"}],
            [{"gap_id":2,"from":8.,"to":9.,"reason":"capture_error"}]):
            cycle.receive_state({"gap_ranges":gaps,"gaps":2})
        assert cycle._gap_after==3
        assert cycle.query(start=1.,end=4.)["capture_gaps"]==[{"gap_id":1,"from":2.,"to":3.,"reason":"manual"}]
        assert len(cycle.query(at=8.)["capture_gaps"])==2
        await cycle.close()
    asyncio.run(run())


def test_stream_capture_recovery_clears_error_and_preserves_gap_history(tmp_path):
    async def run():
        ledger, transport = SessionLedger(), Transport()
        cycle = ObservationCycle(tmp_path, transport, ledger.secondary_mailbox,
                                 device_id="local", cycle_id="cycle")
        await cycle.start()
        try:
            gap = {"gap_id": 1, "from": 2., "to": None, "reason": "capture_unavailable"}
            await transport.ingest({"kind": "state", "state": {
                "cycle_id": "cycle", "state": "running", "error": "目标窗口捕获失败",
                "gap_ranges": [gap], "gaps": 1}})
            assert transport.state["error"] == cycle.status()["error"] == "目标窗口捕获失败"

            await transport.ingest({"kind": "state", "state": {
                "cycle_id": "cycle", "state": "running", "error": None,
                "gap_ranges": [{**gap, "to": 3.}], "gaps": 1}})
            assert transport.state["error"] is None and cycle.status()["error"] is None
            assert cycle.status()["state"] == "running"
            assert cycle.query(start=1., end=4.)["capture_gaps"] == [{**gap, "to": 3.}]
            assert cycle.sequence == cycle.received_through == cycle.ready_through == 0
            assert cycle.archive.status()["assets"] == 0 and not ledger.secondary_mailbox.snapshot()
        finally:
            await cycle.close()
    asyncio.run(run())


@pytest.mark.parametrize("retry_sequence", [1,2])
def test_unreceived_material_cannot_advance_watermark_on_capacity_failure(tmp_path,retry_sequence):
    async def run():
        ledger,transport=SessionLedger(),Transport()
        cycle=ObservationCycle(tmp_path,transport,ledger.secondary_mailbox,device_id="local",cycle_id="cycle",capacity_bytes=1)
        await cycle.start()
        with pytest.raises(BufferError):await transport.push()
        assert cycle.received_through==cycle.consumed_through==0
        assert not ledger.secondary_mailbox.snapshot() and cycle.archive.status()["assets"]==0
        cycle.archive.capacity_bytes=cycle.archive.storage.capacity_bytes=1024**2
        await transport.push(1)
        if retry_sequence==2:await transport.push(2)
        assert cycle.received_through==retry_sequence and cycle.consumed_through==0
        assert [row["asset_id"] for batch in cycle.pending_batches() for row in batch["assets"]]==[str(i)for i in range(1,retry_sequence+1)]
        await cycle.close()
    asyncio.run(run())
