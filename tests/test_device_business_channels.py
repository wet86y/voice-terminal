from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import struct
import threading
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tests import test_product_api as product_fixture
from voice_terminal.devices.business_channels import PrioritySender, WINDOW_BYTES
from voice_terminal.devices.file_transfer import (
    MAX_CHUNK_BYTES, DeviceFileTransferError, DeviceFileTransferStore, device_file_transfer_id,
)
from voice_terminal.devices.trust import device_request_proof_message


@pytest.fixture
def context():
    value = product_fixture.ProductApiTests()
    value.setUp()
    try:
        yield value
    finally:
        value.tearDown()


class Socket:
    def __init__(self, context):
        self.context = context
        self.incoming, self.outgoing = asyncio.Queue(), asyncio.Queue()
        self.task = None

    async def open(self, key, device, path, **query):
        query = {"protocol_version": 2, **query}
        response = await self.context._gateway_request("POST", "/v1/challenge", json={
            "protocol_version": 1, "device_id": device, "method": "GET", "path": path})
        assert response.status_code == 200, response.text
        challenge = response.json()
        stamp = time.time_ns() // 1_000_000
        proof = device_request_proof_message(method="GET", path=path, device_id=device,
            core_session_id=challenge["core_session_id"], challenge=challenge["challenge"], timestamp_ms=stamp, payload=query)
        headers = {"host": f"127.0.0.1:{self.context.gateway_port}", "x-voice-terminal-device-id": device,
            "x-voice-terminal-core-session-id": challenge["core_session_id"],
            "x-voice-terminal-challenge": challenge["challenge"], "x-voice-terminal-timestamp-ms": str(stamp),
            "x-voice-terminal-signature": base64.b64encode(key.sign(proof)).decode("ascii")}
        scope = {"type": "websocket", "asgi": {"version": "3.0", "spec_version": "2.4"}, "scheme": "ws",
            "root_path": "", "path": path, "raw_path": path.encode(),
            "query_string": "&".join(f"{name}={value}" for name, value in query.items()).encode(),
            "headers": [(name.encode(), value.encode()) for name, value in headers.items()],
            "client": ("127.0.0.1", 1234), "server": ("127.0.0.1", self.context.gateway_port), "subprotocols": []}
        await self.incoming.put({"type": "websocket.connect"})
        self.task = asyncio.create_task(self.context.app(scope, self.incoming.get, self.outgoing.put))
        assert (await asyncio.wait_for(self.outgoing.get(), 3))["type"] == "websocket.accept"
        ready = await self.receive()
        assert ready["type"] == "ready" and ready["protocol_version"] == 2

    async def send(self, value):
        await self.incoming.put({"type": "websocket.receive", "text": json.dumps(value)})

    async def data(self, transfer, offset, raw):
        await self.incoming.put({"type": "websocket.receive", "bytes": bytes.fromhex(transfer) + struct.pack("<Q", offset) + raw})

    async def receive(self):
        value = await asyncio.wait_for(self.outgoing.get(), 5)
        assert value["type"] == "websocket.send", value
        return value.get("bytes") if value.get("bytes") is not None else json.loads(value["text"])

    async def reply(self, identity):
        while True:
            value = await self.receive()
            if isinstance(value, dict) and value.get("id") == identity:
                return value

    async def close(self):
        await self.incoming.put({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.task, 5)


async def paired(context):
    key, device = Ed25519PrivateKey.generate(), "stream-device"
    context.runtime.device_trust_store.approve(device, context._ssh_public_key(key))
    connection = await context.runtime.open_remote_device_session(device, ["file_transfer", "desktop_control"])
    return key, device, connection


@pytest.mark.parametrize("section", ["cursor", "processes", "audio_outputs"])
def test_device_material_read_uses_paired_channel_and_no_action_journal(context, section):
    from io import BytesIO
    from PIL import Image
    from voice_terminal.devices.material_capture import sample

    async def scenario():
        key, device = Ed25519PrivateKey.generate(), "material-device"
        context.runtime.device_trust_store.approve(device, context._ssh_public_key(key))
        conn = await context.runtime.open_remote_device_session(device, ["file_transfer", "desktop_control", "desktop_materials", "screen_capture"])
        sock = Socket(context)
        await sock.open(key, device, "/v2/files", connection_generation=conn.connection_generation,
                        executor_generation=conn.executor_generation)
        read = asyncio.create_task(sample(context.runtime, conn, section, "voice", passive=False))
        try:
            task = await context.runtime.device_remote_sessions.poll(device, conn.connection_generation, conn.executor_generation, wait_ms=1000)
            assert task and task.operation == "desktop.material" and not task.arguments["passive"]
            facts = {"captured_at": 1701234567, "center_point": [-10, 45], "monitor_bounds": [-1280, 0, 0, 720],
                     "monitor_id": "fixture", "content_rect": [0, 0, 1280, 720], "image_point": [1270, 45], "width": 1280, "height": 720}
            if section == "cursor":
                stream = BytesIO()
                Image.new("RGB", (1280, 720)).save(stream, "JPEG")
                raw = stream.getvalue()
            elif section == "audio_outputs":
                endpoint = {"name": "扬声器", "endpoint_id": "render-B", "volume_percent": 37,
                            "muted": True, "default_roles": ["console", "multimedia"]}
                raw = json.dumps({"captured_at": facts["captured_at"], "items": [endpoint]}).encode()
            else:
                raw = json.dumps({"captured_at": facts["captured_at"], "items": [{"pid": 44, "name": "fixture"}]}).encode()
            transfer = task.arguments["transfer_id"]
            await sock.send({"id": "material", "action": "deliver", "transfer_id": transfer, "parent_request_id": task.task_id,
                "completion": {"protocol_version": 1, "task_id": task.task_id, "core_session_id": task.core_session_id,
                    "connection_generation": conn.connection_generation, "executor_generation": conn.executor_generation,
                    "sequence": task.sequence, "succeeded": True, "result": {"transfer_id": transfer, "bytes": len(raw),
                        "sha256": hashlib.sha256(raw).hexdigest(), "facts": facts}}})
            await sock.data(transfer, 0, raw)
            receipt = await sock.reply("material")
            assert receipt["status"] == 200, receipt
            result = await read
            assert result["captured_at"] == facts["captured_at"]
            if section == "cursor":
                assert result["bytes"] == raw and len(result["packet"]["attachments"]) == 1
            elif section == "audio_outputs":
                assert result["items"] == [endpoint]
            else:
                assert result["items"][0]["pid"] == 44
            assert context.runtime.device_task_journal.get(task.request_id) is None
        finally:
            read.cancel()
            await asyncio.gather(read, return_exceptions=True)
            await sock.close()
    asyncio.run(scenario())


def test_long_control_dispatches_fast_request_while_poll_is_waiting(context):
    async def scenario():
        key, device, connection = await paired(context)
        socket = Socket(context)
        await socket.open(key, device, "/v2/control")
        try:
            await socket.send({"id": "slow", "path": "/v1/session/poll", "body": {"protocol_version": 1,
                "connection_generation": connection.connection_generation, "executor_generation": connection.executor_generation,
                "wait_ms": 5000}})
            await socket.send({"id": "fast", "path": "/v1/status", "body": {"protocol_version": 1}})
            first = await socket.receive()
            assert first["id"] == "fast" and first["status"] == 200
            await socket.send({"id": "forbidden", "path": "/api/v1/product/snapshot", "body": {}})
            assert (await socket.reply("forbidden"))["status"] != 200
            context.runtime.device_trust_store.revoke(device)
            await socket.send({"id": "revoked", "path": "/v1/status", "body": {"protocol_version": 1}})
            assert (await socket.reply("revoked"))["status"] == 401
        finally:
            await socket.close()
    asyncio.run(scenario())


@pytest.mark.parametrize(("size", "memory"), [(65536, True), (1255000, True), (10 * 1024 * 1024, True),
                                              (65536, False), (10 * 1024 * 1024, False)])
def test_material_and_task_result_share_one_confirmation_and_memory_has_no_chunk_workers(context, monkeypatch, size, memory):
    from voice_terminal.devices import business_channels
    original = business_channels.file_io
    calls = []

    async def traced(function, *args, **kwargs):
        calls.append(function.__name__)
        return await original(function, *args, **kwargs)

    monkeypatch.setattr(business_channels, "file_io", traced)

    async def scenario():
        key, device, connection = await paired(context)
        socket = Socket(context)
        await socket.open(key, device, "/v2/files", connection_generation=connection.connection_generation,
                          executor_generation=connection.executor_generation)
        parent = f"material-{size}"
        transfer = device_file_transfer_id(connection, parent)
        binding = dict(transfer_id=transfer, device_id=device, connection_generation=connection.connection_generation,
                       executor_generation=connection.executor_generation)
        store = context.runtime.device_file_transfer_store
        if memory:
            store.prepare_screen_upload(**binding)
        else:
            store.prepare_device_upload(**binding, expected_bytes=size)
        execution = asyncio.create_task(context.runtime.device_router.execute(request_id=parent, device_id=device,
            operation="screen.capture_file" if memory else "file.sftp.upload",
            arguments={"transfer_id": transfer}, expected_connection=connection,
            timeout_seconds=10))
        try:
            task = await context.runtime.device_remote_sessions.poll(device, connection.connection_generation,
                connection.executor_generation, wait_ms=1000)
            assert task is not None
            raw = (bytes(range(251)) * ((size + 250) // 251))[:size]
            digest = hashlib.sha256(raw).hexdigest()
            result = {"transfer_id": transfer, "bytes": size, "sha256": digest}
            await socket.send({"id": "delivery", "action": "deliver", "transfer_id": transfer,
                "parent_request_id": parent, "completion": {"protocol_version": 1, "task_id": task.task_id,
                    "core_session_id": task.core_session_id, "connection_generation": connection.connection_generation,
                    "executor_generation": connection.executor_generation, "sequence": task.sequence,
                    "succeeded": True, "result": result}})
            # 没有 begin 回应；直接发送连续正文，途中只有传输层累计信用。
            outstanding = 0
            for offset in range(0, size, MAX_CHUNK_BYTES):
                chunk = raw[offset:offset + MAX_CHUNK_BYTES]
                if outstanding + len(chunk) > WINDOW_BYTES:
                    credit = await socket.receive()
                    assert credit["type"] == "credit"
                    outstanding -= credit["bytes"]
                await socket.data(transfer, offset, chunk)
                outstanding += len(chunk)
            acknowledgements = []
            while True:
                response = await socket.receive()
                if response.get("type") == "credit":
                    continue
                acknowledgements.append(response)
                break
            assert len(acknowledgements) == 1
            assert acknowledgements[0]["status"] == 200, acknowledgements
            assert acknowledgements[0]["body"]["result"] == "accepted"
            record = await execution
            assert record.status == "succeeded" and record.result == result
            assert calls.count("finish") == 1
            if memory:
                assert await store.consume_screen_material(**binding, expected_bytes=size, expected_sha256=digest) == raw
                assert "write" not in calls
                assert not list(store.root.glob("*.blob")) and not list(store.root.glob("*.partial"))
            else:
                verified = store.verify_device_upload(**binding, expected_bytes=size, expected_sha256=digest)
                assert verified["state"] == "ready"
                assert store._records[transfer].path.read_bytes() == raw
                assert calls.count("write") == (size + MAX_CHUNK_BYTES - 1) // MAX_CHUNK_BYTES
                store.close(**binding)
            # 即使交付确认丢失，原台账也只确认相同结果，不再要求材料重传或执行任务。
            assert await context.runtime.complete_remote_device_task(device_id=device,
                **{key: value for key, value in {"task_id": task.task_id, "core_session_id": task.core_session_id,
                    "connection_generation": connection.connection_generation, "executor_generation": connection.executor_generation,
                    "sequence": task.sequence, "succeeded": True, "result": result}.items()}) == "already_completed"
        finally:
            execution.cancel()
            await asyncio.gather(execution, return_exceptions=True)
            await socket.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["sequence", "task", "digest", "revoked", "cancelled", "extra",
                                   "revoked_during_finish", "cancelled_during_finish"])
def test_material_delivery_rejects_wrong_or_cancelled_task_without_success(context, fault, monkeypatch):
    async def scenario():
        key, device, connection = await paired(context)
        socket = Socket(context)
        await socket.open(key, device, "/v2/files", connection_generation=connection.connection_generation,
                          executor_generation=connection.executor_generation)
        parent = "fault-material"
        transfer = device_file_transfer_id(connection, parent)
        binding = dict(transfer_id=transfer, device_id=device, connection_generation=connection.connection_generation,
                       executor_generation=connection.executor_generation)
        store = context.runtime.device_file_transfer_store
        started, release = threading.Event(), threading.Event()
        if fault.endswith("during_finish"):
            from voice_terminal.devices.file_transfer import StreamingDeviceFile
            original_finish = StreamingDeviceFile.finish
            def delayed_finish(self, *args):
                result = original_finish(self, *args)
                started.set()
                assert release.wait(5)
                return result
            monkeypatch.setattr(StreamingDeviceFile, "finish", delayed_finish)
        store.prepare_screen_upload(**binding)
        execution = asyncio.create_task(context.runtime.device_router.execute(request_id=parent, device_id=device,
            operation="screen.capture_file", arguments={"transfer_id": transfer}, expected_connection=connection,
            timeout_seconds=10))
        try:
            task = await context.runtime.device_remote_sessions.poll(device, connection.connection_generation,
                connection.executor_generation, wait_ms=1000)
            raw = b"screen material"
            completion = {"protocol_version": 1, "task_id": task.task_id, "core_session_id": task.core_session_id,
                "connection_generation": connection.connection_generation, "executor_generation": connection.executor_generation,
                "sequence": task.sequence, "succeeded": True, "result": {"transfer_id": transfer, "bytes": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest()}}
            if fault == "sequence": completion["sequence"] += 1
            if fault == "task": completion["task_id"] = "someone-elses-task"
            if fault == "digest": completion["result"]["sha256"] = "0" * 64
            if fault == "extra": completion["unregistered"] = True
            if fault == "revoked": context.runtime.device_trust_store.revoke(device)
            if fault == "cancelled":
                execution.cancel()
                await asyncio.gather(execution, return_exceptions=True)
                # 屏幕路由撤销调用作用域时也撤销材料票据；普通任务超时仍允许原晚到回执结算。
                store.close(**binding)
            await socket.send({"id": "delivery", "action": "deliver", "transfer_id": transfer,
                "parent_request_id": parent, "completion": completion})
            await socket.data(transfer, 0, raw)
            if fault.endswith("during_finish"):
                assert await asyncio.to_thread(started.wait, 3)
                if fault.startswith("revoked"):
                    context.runtime.device_trust_store.revoke(device)
                else:
                    store.close(**binding)
                release.set()
            assert (await socket.reply("delivery"))["status"] == 409
            record = context.runtime.device_task_journal.get(parent)
            assert record.status != "succeeded"
        finally:
            release.set()
            execution.cancel()
            await asyncio.gather(execution, return_exceptions=True)
            await socket.close()
            with suppress(DeviceFileTransferError):
                store.close(**binding)
    from contextlib import suppress
    asyncio.run(scenario())


def test_stream_uploads_reuse_one_channel_and_screen_material_never_needs_a_file(context):
    async def scenario():
        key, device, connection = await paired(context)
        socket = Socket(context)
        await socket.open(key, device, "/v2/files", connection_generation=connection.connection_generation,
                          executor_generation=connection.executor_generation)
        store = context.runtime.device_file_transfer_store
        try:
            for index in range(2):
                parent = f"capture-{index}"
                transfer = device_file_transfer_id(connection, parent)
                binding = dict(transfer_id=transfer, device_id=device, connection_generation=connection.connection_generation,
                               executor_generation=connection.executor_generation)
                store.prepare_screen_upload(**binding)
                data = bytes(range(251)) * 5000
                digest = hashlib.sha256(data).hexdigest()
                await socket.send({"id": f"begin-{index}", "action": "begin", "transfer_id": transfer,
                    "parent_request_id": parent, "operation": "file.sftp.upload", "maximum_bytes": len(data)})
                assert (await socket.reply(f"begin-{index}"))["status"] == 200
                outstanding = 0
                for offset in range(0, len(data), MAX_CHUNK_BYTES):
                    raw = data[offset:offset + MAX_CHUNK_BYTES]
                    if outstanding + len(raw) > WINDOW_BYTES:
                        credit = await socket.receive()
                        assert credit["type"] == "credit"
                        outstanding -= credit["bytes"]
                    await socket.data(transfer, offset, raw)
                    outstanding += len(raw)
                await socket.send({"id": f"finish-{index}", "action": "finish", "transfer_id": transfer,
                                   "bytes": len(data), "sha256": digest})
                reply = await socket.reply(f"finish-{index}")
                assert reply["status"] == 200, reply
                assert store.consume_screen_upload(**binding, expected_bytes=len(data), expected_sha256=digest) == data
                assert not list(store.root.glob("*.blob")) and not list(store.root.glob("*.partial"))
        finally:
            await socket.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("bad_digest", [False, True])
def test_small_download_streams_description_then_confirms_file_and_task_together(context, bad_digest):
    async def scenario():
        key, device, connection = await paired(context)
        store = context.runtime.device_file_transfer_store
        parent = "download-task"
        transfer = device_file_transfer_id(connection, parent)
        binding = dict(transfer_id=transfer, device_id=device, connection_generation=connection.connection_generation,
                       executor_generation=connection.executor_generation)
        raw = bytes(range(251)) * 400
        digest = hashlib.sha256(raw).hexdigest()
        store.prepare_core_upload(**binding, expected_bytes=len(raw), expected_sha256=digest,
                                  target_path=str(context.root / "client-file"))
        for offset in range(0, len(raw), MAX_CHUNK_BYTES):
            store.append_core_chunk(**binding, offset=offset,
                data_base64=base64.b64encode(raw[offset:offset + MAX_CHUNK_BYTES]).decode())
        store.finish_core_upload(**binding, expected_bytes=len(raw), expected_sha256=digest)
        execution = asyncio.create_task(context.runtime.device_router.execute(request_id=parent, device_id=device,
            operation="file.sftp.download", arguments={"transfer_id": transfer}, expected_connection=connection,
            timeout_seconds=10))
        socket = Socket(context)
        await socket.open(key, device, "/v2/files", connection_generation=connection.connection_generation,
                          executor_generation=connection.executor_generation)
        try:
            task = await context.runtime.device_remote_sessions.poll(device, connection.connection_generation,
                connection.executor_generation, wait_ms=1000)
            await socket.send({"id": "description", "action": "receive", "transfer_id": transfer,
                "parent_request_id": parent, "operation": "file.sftp.download", "maximum_bytes": len(raw),
                "expected_sha256": digest})
            description = await socket.receive()
            assert description["type"] == "file.description" and "status" not in description
            assert description["body"]["total_bytes"] == len(raw)
            received = bytearray()
            while len(received) < len(raw):
                frame = await socket.receive()
                assert isinstance(frame, bytes) and frame[:16].hex() == transfer
                assert struct.unpack_from("<Q", frame, 16)[0] == len(received)
                received.extend(frame[24:])
            assert bytes(received) == raw
            assert context.runtime.device_task_journal.get(parent).status == "running"
            result = {"transfer_id": transfer, "path": f"transfer:{transfer}", "bytes": len(raw),
                      "sha256": "0" * 64 if bad_digest else digest}
            await socket.send({"id": "complete", "action": "received", "transfer_id": transfer,
                "completion": {"protocol_version": 1, "task_id": task.task_id, "core_session_id": task.core_session_id,
                    "connection_generation": connection.connection_generation, "executor_generation": connection.executor_generation,
                    "sequence": task.sequence, "succeeded": True, "result": result}})
            response = await socket.reply("complete")
            assert response["status"] == (409 if bad_digest else 200)
            if bad_digest:
                assert context.runtime.device_task_journal.get(parent).status != "succeeded"
            else:
                assert response["body"]["result"] == "accepted"
                record = await execution
                assert record.status == "succeeded" and record.result == result
            assert not store._records[transfer].streaming
        finally:
            execution.cancel()
            await asyncio.gather(execution, return_exceptions=True)
            await socket.close()
            store.close(**binding)
    asyncio.run(scenario())


def test_download_small_file_has_independent_capacity_when_bulk_window_is_full(context):
    async def scenario():
        key, device, connection = await paired(context)
        store = context.runtime.device_file_transfer_store
        socket = Socket(context)
        small_socket = Socket(context)
        await socket.open(key, device, "/v2/files", connection_generation=connection.connection_generation,
                          executor_generation=connection.executor_generation)
        await small_socket.open(key, device, "/v2/files", connection_generation=connection.connection_generation,
                                executor_generation=connection.executor_generation)
        try:
            transfers = []
            for parent, data in (("bulk", b"b" * (2 * WINDOW_BYTES)), ("small", b"s" * 1024)):
                transfer = device_file_transfer_id(connection, parent)
                digest = hashlib.sha256(data).hexdigest()
                binding = dict(transfer_id=transfer, device_id=device, connection_generation=connection.connection_generation,
                               executor_generation=connection.executor_generation)
                store.prepare_core_upload(**binding, expected_bytes=len(data), expected_sha256=digest,
                                          target_path=str(context.root / parent))
                for offset in range(0, len(data), MAX_CHUNK_BYTES):
                    store.append_core_chunk(**binding, offset=offset,
                        data_base64=base64.b64encode(data[offset:offset + MAX_CHUNK_BYTES]).decode())
                store.finish_core_upload(**binding, expected_bytes=len(data), expected_sha256=digest)
                transfers.append((transfer, parent, data, digest))
            bulk, small = transfers
            transfer, parent, data, digest = bulk
            await socket.send({"id": parent, "action": "begin", "transfer_id": transfer,
                "parent_request_id": parent, "operation": "file.sftp.download", "maximum_bytes": len(data), "expected_sha256": digest})
            assert (await socket.reply(parent))["status"] == 200
            bulk_bytes = 0
            while bulk_bytes < 512 * 1024:
                frame = await socket.receive()
                assert isinstance(frame, bytes) and frame[:16].hex() == bulk[0]
                bulk_bytes += len(frame) - 24
            # 大文件占满共享提前发送预算且不释放容量，小文件仍可进入保留预算。
            assert bulk_bytes == 512 * 1024 and bulk_bytes < len(bulk[2])
            transfer, parent, data, digest = small
            await small_socket.send({"id": parent, "action": "begin", "transfer_id": transfer,
                "parent_request_id": parent, "operation": "file.sftp.download", "maximum_bytes": len(data), "expected_sha256": digest})
            assert (await small_socket.reply(parent))["status"] == 200
            frame = await small_socket.receive()
            assert isinstance(frame, bytes) and frame[:16].hex() == small[0] and frame[24:] == small[2]
            await small_socket.send({"id": "small-done", "action": "finish", "transfer_id": small[0],
                               "bytes": len(small[2]), "sha256": small[3]})
            assert (await small_socket.reply("small-done"))["status"] == 200
        finally:
            await small_socket.close()
            await socket.close()
    asyncio.run(scenario())


def test_file_sender_prioritizes_small_file_at_next_slice_and_reports_writer_failure():
    async def scenario():
        class Writer:
            def __init__(self):
                self.started, self.release = asyncio.Event(), asyncio.Event()
                self.order = []

            async def send_bytes(self, value):
                self.order.append(value[:1])
                if len(self.order) == 1:
                    self.started.set()
                    await self.release.wait()

        writer = Writer()
        sender = PrioritySender(writer)
        work = asyncio.create_task(sender.run())
        first = asyncio.create_task(sender.send(b"a" * (24 + MAX_CHUNK_BYTES), remaining=100 * WINDOW_BYTES))
        await writer.started.wait()
        bulk = asyncio.create_task(sender.send(b"b" * (24 + MAX_CHUNK_BYTES), remaining=90 * WINDOW_BYTES))
        small = asyncio.create_task(sender.send(b"s" * (24 + 1024), remaining=1024))
        await asyncio.sleep(0)
        writer.release.set()
        await asyncio.gather(first, bulk, small)
        assert writer.order == [b"a", b"s", b"b"]
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)
        class FailedWriter:
            async def send_bytes(self, value):
                raise OSError("synthetic disconnect")
        failed = PrioritySender(FailedWriter())
        task = asyncio.create_task(failed.run())
        with pytest.raises(RuntimeError, match="写入失败"):
            await failed.send(b"x" * 25, remaining=1)
        assert isinstance((await asyncio.gather(task, return_exceptions=True))[0], OSError)
    asyncio.run(scenario())


def test_sender_keeps_metadata_and_small_frames_live_while_bulk_is_paused():
    from voice_terminal.devices.business_send import SendBudget, SCREEN, SMALL, BULK

    async def scenario():
        class Writer:
            def __init__(self): self.sent = []
            async def send_bytes(self, value): self.sent.append(value[:1])
            async def send_json(self, value): self.sent.append(value)

        writer, budget = Writer(), SendBudget()
        sender = PrioritySender(writer, budget)
        budget.activate(SCREEN)
        running = asyncio.create_task(sender.run())
        bulk = asyncio.create_task(sender.send(b"b" * 1024, remaining=1000000, priority=BULK))
        try:
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            await asyncio.wait_for(sender.send({"action": "cancel"}), 1)
            assert not bulk.done() and writer.sent == [{"action": "cancel"}]
            screen = asyncio.create_task(sender.send(b"s" * 1024, remaining=1000, priority=SCREEN))
            await asyncio.wait_for(screen, 1)
            assert not bulk.done() and writer.sent[-1] == b"s"
            budget.deactivate(SCREEN)
            await asyncio.wait_for(bulk, 1)
            assert writer.sent[-1] == b"b"
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
        assert budget.outstanding == 0 and not budget.listeners
    asyncio.run(scenario())


def test_bad_content_and_cancel_retire_only_the_original_flow(context):
    async def scenario():
        key, device, connection = await paired(context)
        store = context.runtime.device_file_transfer_store
        socket = Socket(context)
        await socket.open(key, device, "/v2/files", connection_generation=connection.connection_generation,
                          executor_generation=connection.executor_generation)
        bindings = {}
        try:
            for parent in ("bad", "cancelled", "good"):
                transfer = device_file_transfer_id(connection, parent)
                binding = dict(transfer_id=transfer, device_id=device, connection_generation=connection.connection_generation,
                               executor_generation=connection.executor_generation)
                bindings[parent] = binding
                store.prepare_device_upload(**binding, expected_bytes=4)
                await socket.send({"id": parent, "action": "begin", "transfer_id": transfer, "parent_request_id": parent,
                                   "operation": "file.sftp.upload", "maximum_bytes": 4})
                assert (await socket.reply(parent))["status"] == 200
            await socket.data(bindings["bad"]["transfer_id"], 0, b"bad!")
            await socket.send({"id": "bad-finish", "action": "finish", "transfer_id": bindings["bad"]["transfer_id"],
                               "bytes": 4, "sha256": "0" * 64})
            assert (await socket.reply("bad-finish"))["status"] == 409
            await socket.data(bindings["cancelled"]["transfer_id"], 0, b"no")
            await socket.send({"id": "cancel", "action": "cancel", "transfer_id": bindings["cancelled"]["transfer_id"]})
            assert (await socket.reply("cancel"))["status"] == 200
            await socket.data(bindings["cancelled"]["transfer_id"], 2, b"pe")  # 原连接上已在途的迟到帧。
            await socket.data(bindings["good"]["transfer_id"], 0, b"good")
            digest = hashlib.sha256(b"good").hexdigest()
            await socket.send({"id": "good-finish", "action": "finish", "transfer_id": bindings["good"]["transfer_id"],
                               "bytes": 4, "sha256": digest})
            assert (await socket.reply("good-finish"))["status"] == 200
            handle, size = store.open_staged_read(**bindings["good"])
            try:
                assert size == 4 and handle.read() == b"good"
            finally:
                store.finish_staged_read(handle, **bindings["good"])
            assert not list(store.root.glob("*.partial"))
        finally:
            await socket.close()
    asyncio.run(scenario())


def test_parent_close_defers_deletion_to_the_stream_owner(tmp_path):
    store = DeviceFileTransferStore(tmp_path)
    binding = dict(transfer_id="a" * 32, device_id="device", connection_generation=1, executor_generation=1)
    store.prepare_device_upload(**binding, expected_bytes=4)
    stream = store.open_stream(**binding, operation="file.sftp.upload", maximum_bytes=4)
    stream.write(0, b"ab")
    assert store.close(**binding)
    assert stream.handle is not None and not stream.handle.closed
    with pytest.raises(DeviceFileTransferError):
        stream.write(2, b"cd")
    stream.abort()
    assert not store._records and not list(store.root.iterdir())


def test_cancelling_while_the_file_handle_is_opening_does_not_leave_a_stream(context, monkeypatch):
    async def scenario():
        key, device, connection = await paired(context)
        socket = Socket(context)
        store = context.runtime.device_file_transfer_store
        binding = dict(transfer_id=device_file_transfer_id(connection, "opening"), device_id=device,
                       connection_generation=connection.connection_generation, executor_generation=connection.executor_generation)
        store.prepare_device_upload(**binding, expected_bytes=8)
        started, resume = threading.Event(), threading.Event()
        original = store.open_stream

        def opening(**arguments):
            result = original(**arguments)
            started.set()
            assert resume.wait(5)
            return result

        monkeypatch.setattr(store, "open_stream", opening)
        await socket.open(key, device, "/v2/files", connection_generation=connection.connection_generation,
                          executor_generation=connection.executor_generation)
        try:
            await socket.send({"id": "begin", "action": "begin", **binding, "parent_request_id": "opening",
                               "operation": "file.sftp.upload", "maximum_bytes": 8})
            assert await asyncio.to_thread(started.wait, 3)
            await socket.send({"id": "cancel", "action": "cancel", "transfer_id": binding["transfer_id"]})
            assert (await socket.reply("cancel"))["status"] == 200
            resume.set()
            assert (await socket.reply("begin"))["status"] == 409
            assert not store._records[binding["transfer_id"]].streaming
            assert not list(store.root.iterdir())
        finally:
            resume.set()
            await socket.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("metadata", [[], {"id": "invalid", "action": "finish", "transfer_id": []},
    {"id": "invalid", "action": "finish", "transfer_id": "a" * 32, "bytes": True, "sha256": "0" * 64}])
def test_malformed_file_metadata_closes_and_releases_owned_handles(context, metadata):
    async def scenario():
        key, device, connection = await paired(context)
        socket = Socket(context)
        store = context.runtime.device_file_transfer_store
        await socket.open(key, device, "/v2/files", connection_generation=connection.connection_generation,
                          executor_generation=connection.executor_generation)
        binding = dict(transfer_id=device_file_transfer_id(connection, "interrupted"), device_id=device,
                       connection_generation=connection.connection_generation, executor_generation=connection.executor_generation)
        store.prepare_device_upload(**binding, expected_bytes=8)
        await socket.send({"id": "begin", "action": "begin", **binding, "parent_request_id": "interrupted",
                           "operation": "file.sftp.upload", "maximum_bytes": 8})
        assert (await socket.reply("begin"))["status"] == 200
        await socket.data(binding["transfer_id"], 0, b"part")
        await socket.send(metadata)
        while True:
            message = await asyncio.wait_for(socket.outgoing.get(), 5)
            if message["type"] == "websocket.close":
                break
        await asyncio.wait_for(socket.task, 5)
        assert not store._records[binding["transfer_id"]].streaming
        assert not list(store.root.iterdir())
    asyncio.run(scenario())
