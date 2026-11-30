"""只在隔离 SSH 夹具注册性能控制；业务执行仍走正式设备路由与文件票据。"""
import asyncio
import hashlib
import time
from contextlib import suppress

from fastapi import HTTPException


def install(app, runtime, root, device_id):
    from voice_terminal.devices.file_transfer import device_file_transfer_id
    from voice_terminal.devices.screen import ScreenCaptureRouter, prepare_screen_codecs
    from voice_terminal.screen_capture import ScreenCaptureConfig, ScreenCaptureService

    screen = ScreenCaptureRouter(ScreenCaptureService(ScreenCaptureConfig(enabled=True)),
                                 runtime.device_registry, runtime.device_router,
                                 runtime.device_file_transfer_store)
    store = runtime.device_file_transfer_store
    bulk_path = root / "latency-bulk.bin"
    bulk_size = 16 * 1024 * 1024
    bulk_hash = hashlib.sha256(b"b" * bulk_size).hexdigest()
    state = {"workers": [], "stop": False, "bulk_completed": 0, "bulk_bytes": 0}

    def connection():
        value = runtime.device_registry.connection(device_id)
        if value is None or not value.connected:
            raise HTTPException(409, "模拟客户端尚未登记")
        return value

    async def prepare():
        if not bulk_path.exists():
            await asyncio.to_thread(bulk_path.write_bytes, b"b" * bulk_size)
        return {"source": str(bulk_path), "bulk_bytes": bulk_size}

    async def prepare_codecs():
        await asyncio.to_thread(prepare_screen_codecs)
        return {"prepared": True}

    async def capture(label: str):
        current = connection()
        started = time.perf_counter()
        packet = await screen.grab(source="dsh", scope=label, device_id=device_id, binary=True)
        elapsed_ms = (time.perf_counter() - started) * 1000
        screen.consume("dsh", label, packet["capture_id"])
        record = runtime.device_task_journal.get(packet["capture_id"])
        assert record.status == "succeeded"
        result = {"label": label, "elapsed_ms": elapsed_ms, "product_elapsed_ms": packet["elapsed_ms"],
                  "wall_ms": (time.perf_counter() - started) * 1000,
                  "bytes": sum(row["bytes"] for row in packet["attachments"]),
                  "capture_id": packet["capture_id"],
                  "connection_generation": current.connection_generation,
                  "client": record.result["simulation_stages_ms"],
                  "images": [{key: row[key] for key in ("role", "width", "height", "bytes", "sha256")}
                             for row in packet["attachments"]]}
        return result

    async def download(label: str, size: int = 65536):
        import base64
        if size not in (65536, 262144, 10 * 1024 * 1024):
            raise HTTPException(422, "只测固定下载尺寸")
        current = connection()
        binding = dict(device_id=device_id, connection_generation=current.connection_generation,
                       executor_generation=current.executor_generation,
                       transfer_id=device_file_transfer_id(current, label))
        raw = b"d" * size
        digest = hashlib.sha256(raw).hexdigest()
        target = root / f"{label}.download"
        store.prepare_core_upload(**binding, expected_bytes=size, expected_sha256=digest, target_path=str(target))
        for offset in range(0, size, 65536):
            store.append_core_chunk(**binding, offset=offset, data_base64=base64.b64encode(raw[offset:offset+65536]).decode())
        store.finish_core_upload(**binding, expected_bytes=size, expected_sha256=digest)
        started = time.perf_counter()
        try:
            record = await runtime.device_router.execute(request_id=label, device_id=device_id,
                operation="file.sftp.download", arguments={"local_path":str(target), "parent_request_id":label,
                    "transfer_id":binding["transfer_id"], "sha256":digest, "maximum_bytes":size},
                expected_connection=current, timeout_seconds=30)
            elapsed_ms = (time.perf_counter()-started)*1000
            assert record.status == "succeeded", record.result
            assert record.result["bytes"] == size and record.result["sha256"] == digest
            assert await asyncio.to_thread(target.read_bytes) == raw
            target.unlink()
            return {"label":label,"bytes":size,"elapsed_ms":elapsed_ms,"sha256":digest}
        finally:
            store.close(**binding)

    async def small_file(label: str, size: int = 65536):
        if size not in (65536, 262144):
            raise HTTPException(422, "只测固定小文件尺寸")
        current = connection()
        binding = dict(device_id=device_id, connection_generation=current.connection_generation,
                       executor_generation=current.executor_generation,
                       transfer_id=device_file_transfer_id(current, label))
        store.prepare_screen_upload(**binding)
        started = time.perf_counter()
        try:
            record = await runtime.device_router.execute(request_id=label, device_id=device_id,
                operation="file.sftp.upload", arguments={"simulation_bytes": size,
                    "transfer_id": binding["transfer_id"]}, expected_connection=current, timeout_seconds=30)
            assert record.status == "succeeded"
            raw = await store.consume_screen_material(**binding,
                expected_bytes=size, expected_sha256=record.result["sha256"])
            assert raw == b"s" * size
            return {"label": label, "bytes": size, "elapsed_ms": (time.perf_counter() - started) * 1000}
        finally:
            from voice_terminal.devices.file_transfer import DeviceFileTransferError
            with suppress(DeviceFileTransferError):  # 成功消费已按原合同关闭票据。
                store.close(**binding)

    async def bulk_worker(label, index):
        sequence = 0
        while not state["stop"]:
            sequence += 1
            current = connection()
            parent = f"{label}-bulk-{index}-{sequence}"
            binding = dict(device_id=device_id, connection_generation=current.connection_generation,
                           executor_generation=current.executor_generation,
                           transfer_id=device_file_transfer_id(current, parent))
            store.prepare_device_upload(**binding, expected_bytes=bulk_size)
            try:
                record = await runtime.device_router.execute(request_id=parent, device_id=device_id,
                    operation="file.sftp.upload", arguments={"path": str(bulk_path),
                        "transfer_id": binding["transfer_id"], "maximum_bytes": bulk_size},
                    expected_connection=current, timeout_seconds=90)
                assert record.status == "succeeded", record.result
                verified = await asyncio.to_thread(store.verify_device_upload, **binding,
                    expected_bytes=bulk_size, expected_sha256=bulk_hash)
                assert verified["state"] == "ready"
                state["bulk_completed"] += 1
                state["bulk_bytes"] += bulk_size
            finally:
                store.close(**binding)

    async def start_bulk(label: str):
        if state["workers"]:
            raise HTTPException(409, "上一轮负载尚未结束")
        state.update(stop=False, bulk_completed=0, bulk_bytes=0)
        state["workers"] = [asyncio.create_task(bulk_worker(label, i)) for i in range(3)]
        return {"workers": 3}

    async def stop_bulk():
        state["stop"] = True
        workers, state["workers"] = state["workers"], []
        results = await asyncio.gather(*workers, return_exceptions=True)
        errors = [str(value) for value in results if isinstance(value, BaseException)]
        if errors:
            raise HTTPException(500, "; ".join(errors))
        return {"completed": state["bulk_completed"], "bytes": state["bulk_bytes"]}

    async def close():
        state["stop"] = True
        for task in state["workers"]:
            task.cancel()
        await asyncio.gather(*state["workers"], return_exceptions=True)

    app.add_api_route("/__test__/latency/prepare", prepare, methods=["POST"])
    app.add_api_route("/__test__/latency/codecs", prepare_codecs, methods=["POST"])
    app.add_api_route("/__test__/latency/capture/{label}", capture, methods=["POST"])
    app.add_api_route("/__test__/latency/small/{label}", small_file, methods=["POST"])
    app.add_api_route("/__test__/latency/download/{label}", download, methods=["POST"])
    app.add_api_route("/__test__/latency/bulk/{label}", start_bulk, methods=["POST"])
    app.add_api_route("/__test__/latency/bulk-stop", stop_bulk, methods=["POST"])
    return close
