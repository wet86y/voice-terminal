"""客户端观察传输：私有原生进程控制及有界二进制拼图包校验。"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import struct
from pathlib import Path
from uuid import uuid4
from starlette.websockets import WebSocketDisconnect
from .stream import ObservationStream, decode_packet, MAX_HEADER_BYTES, CHUNK_BYTES

class ObservationOperationError(RuntimeError):
    """已正确分帧的业务失败；保留宿主、确认帧及冻结范围以供有界重试。"""
    retryable = True


def _open_selection(window, region, monitor_id):
    selection = {key: value for key, value in (
        ("window", window), ("region", region), ("monitor_id", monitor_id)) if value is not None}
    if region is not None or monitor_id is not None:
        return "open_region", selection
    return ("open_window" if window is not None else "open"), selection


class NativeObservationTransport(ObservationStream):
    """本机私有长期管道；一次启动认证，持续收件与控制回执分别分派。"""
    def __init__(self, executable, root, *, window=None, region=None, monitor_id=None):
        super().__init__(window=window)
        self.executable = Path(executable).resolve(strict=True)
        self.root = Path(root).resolve(strict=True)
        self._open_operation, self._selection = _open_selection(window, region, monitor_id)
        self.process = None
        self._reader_task = None
        self._write_lock = asyncio.Lock()
        self._waiters = {}

    async def open(self, cycle_id):
        if self.process is not None:
            raise RuntimeError("本机观察周期仍在运行")
        self.start_receivers(cycle_id)
        token = secrets.token_hex(32)
        self.process = await asyncio.create_subprocess_exec(
            str(self.executable), "--screen-observation-worker",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=dict(os.environ, VOICE_OBSERVATION_TOKEN=token),
            creationflags=0x08000000 if os.name == "nt" else 0)
        self._reader_task = asyncio.create_task(self._read())
        try:
            return await self.request(self._open_operation, token=token, capture_audio=True, **self._selection)
        except BaseException:
            await self.close()
            raise

    async def _read(self):
        try:
            while True:
                prefix = await self.process.stdout.readexactly(4)
                size, = struct.unpack("<I", prefix)
                if not 2 <= size <= MAX_HEADER_BYTES:
                    raise ValueError("观察流控制头长度无效")
                raw = await self.process.stdout.readexactly(size)
                header = json.loads(raw)
                payload_size = header.get("payload_bytes", 0)
                if type(payload_size) is not int or not 0 <= payload_size <= CHUNK_BYTES:
                    raise ValueError("观察流分块长度无效")
                payload = await self.process.stdout.readexactly(payload_size)
                if header.get("kind") == "reply":
                    self._reply(header)
                else:
                    await self.ingest(header, payload)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if not self._closed:
                self.state["error"] = str(error)[:240]
                self._cycle.receive_state({"error": self.state["error"]})
            for waiter in self._waiters.values():
                if not waiter.done():
                    waiter.set_exception(RuntimeError("本机观察通道已经结束"))

    def _reply(self, header):
        waiter = self._waiters.get(header.get("request_id"))
        if waiter is not None and not waiter.done():
            if header.get("ok") is True and isinstance(header.get("result"), dict):
                waiter.set_result(header["result"])
            else:
                waiter.set_exception(ObservationOperationError(str(header.get("error", "观察操作失败"))))

    async def _send(self, header):
        if self._closed or self.process is None or self.process.returncode is not None:
            raise RuntimeError("本机观察通道已经结束")
        raw = json.dumps({**header, "cycle_id": self.cycle_id}, separators=(",", ":")).encode()
        if len(raw) > MAX_HEADER_BYTES:
            raise ValueError("观察控制头超限")
        async with self._write_lock:
            self.process.stdin.write(struct.pack("<I", len(raw)) + raw)
            await self.process.stdin.drain()

    async def request(self, operation, **arguments):
        request_id = uuid4().hex
        waiter = self._waiters[request_id] = asyncio.get_running_loop().create_future()
        try:
            await self._send({**arguments, "operation": operation, "request_id": request_id})
            return await asyncio.wait_for(waiter, 25)
        finally:
            self._waiters.pop(request_id, None)

    async def send_ack(self):
        await self._send({"operation": "ack", **self.received})

    def abort(self):
        self._closed = True
        if self.process is not None and self.process.stdin is not None:
            self.process.stdin.close()

    async def close(self):
        self.abort()
        await self.stop_receivers()
        if self.process is not None:
            try:
                await asyncio.wait_for(self.process.wait(), 3)
            except asyncio.TimeoutError:
                if self.process.returncode is None:
                    self.process.kill()
                await self.process.wait()
        if self._reader_task is not None:
            self._reader_task.cancel()
            await asyncio.gather(self._reader_task, return_exceptions=True)
        self.process = None


class RemoteObservationTransport(ObservationStream):
    """远端独立观察长连接；任务通道仅负责一次开启，材料不经过文件交付。"""
    def __init__(self, remote, hub, registry, device_id, connection, *, lease=None,
                 window=None, region=None, monitor_id=None):
        super().__init__(window=window)
        self.remote, self.hub, self.registry = remote, hub, registry
        self.device_id, self.connection, self.lease = device_id, connection, lease
        self._open_operation, self._selection = _open_selection(window, region, monitor_id)
        self._socket = None
        self._connected = asyncio.Event()
        self._write_lock = asyncio.Lock()
        self._waiters = {}

    def ensure_current(self):
        if (self._closed or self.registry.connection(self.device_id) != self.connection
                or not self.connection.connected
                or self.lease is not None and self.registry.interaction_snapshot()[1] != self.lease):
            raise RuntimeError("观察目标连接或交互归属已变化")

    async def open(self, cycle_id):
        self.start_receivers(cycle_id)
        self.hub.register(self)
        try:
            self.ensure_current()
            record = await self.remote.execute(request_id=uuid4().hex, device_id=self.device_id,
                operation="observation.control", arguments={**self._selection,
                    "operation": self._open_operation, "cycle_id": cycle_id, "capture_audio": True,
                    "stream_protocol": 1}, timeout_seconds=45., expected_connection=self.connection)
            self.ensure_current()
            if record.status != "succeeded" or not isinstance(record.result, dict):
                raise RuntimeError("远端观察启动失败")
            if record.result.get("stream_protocol") != 1:
                # 旧客户端只会启动文件模式。沿原启动任务清理该周期，不等待不存在的流。
                await self.remote.execute(request_id=uuid4().hex, device_id=self.device_id,
                    operation="observation.control", arguments={"operation": "stop", "cycle_id": cycle_id},
                    timeout_seconds=10., expected_connection=self.connection)
                raise RuntimeError("当前客户端不支持观察长期传输，请同步更新两端")
            self.state.update(record.result)
            return record.result
        except BaseException:
            await self.close()
            raise

    async def attach(self, websocket):
        self.ensure_current()
        reconnect = self._activated
        self._ready.clear()
        previous = self._socket
        self._socket = websocket
        if previous is not None:
            try:
                await previous.close(code=1000)
            except (RuntimeError, WebSocketDisconnect):
                pass
        self._decoder.reconnect({kind: max(self.received[kind], self._decoder.received[kind])
                                 for kind in self.received})
        # 消费者仍持有的条目不因重连重复入库，重连只归还已确认的接收水位。
        await websocket.accept()
        await self._send({"type": "observation.ready", "protocol_version": 1,
            "cycle_id": self.cycle_id, "window": 2, **self.received})
        self._connected.set()
        sync = None
        if reconnect:
            async def synchronize():
                try:
                    await self._cycle.clock.synchronize(self)
                    if self._socket is websocket and not self._closed:
                        self.activate_receivers()
                except (OSError, RuntimeError, ValueError, TimeoutError) as error:
                    self.state["error"] = str(error)[:240]
                    await websocket.close(code=1011)
            sync = asyncio.create_task(synchronize(), name="observation-reconnect-clock")
        try:
            while not self._closed and self._socket is websocket:
                message = await websocket.receive()
                if self._socket is not websocket or self._closed:
                    break
                if message["type"] == "websocket.disconnect":
                    break
                if message.get("bytes") is not None:
                    header, payload = decode_packet(message["bytes"])
                    if header.get("offset") == 0:
                        self.ensure_current()
                    await self.ingest(header, payload)
                elif message.get("text") is not None:
                    header = json.loads(message["text"])
                    if header.get("type") != "reply":
                        raise ValueError("观察通道控制回执无效")
                    waiter = self._waiters.get(header.get("request_id"))
                    if waiter is not None and not waiter.done():
                        if header.get("ok") is True and isinstance(header.get("result"), dict):
                            waiter.set_result(header["result"])
                        else:
                            waiter.set_exception(ObservationOperationError(str(header.get("error", "观察操作失败"))))
        finally:
            if sync is not None:
                sync.cancel()
                await asyncio.gather(sync, return_exceptions=True)
            if self._socket is websocket:
                self._socket = None
                self._connected.clear()
                for waiter in self._waiters.values():
                    if not waiter.done():
                        waiter.set_exception(RuntimeError("观察长期通道已经断开"))

    async def _send(self, value):
        socket = self._socket
        if socket is None:
            raise RuntimeError("观察长期通道尚未连接")
        async with self._write_lock:
            await socket.send_json(value)

    async def request(self, operation, **arguments):
        self.ensure_current()
        request_id = uuid4().hex
        waiter = self._waiters[request_id] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(25):
                await self._connected.wait()
                await self._send({**arguments, "type": "control", "operation": operation,
                    "cycle_id": self.cycle_id, "request_id": request_id})
                return await waiter
        finally:
            self._waiters.pop(request_id, None)

    async def send_ack(self):
        if self._socket is not None:
            try:
                await self._send({"type": "ack", "cycle_id": self.cycle_id, **self.received})
            except (OSError, RuntimeError, WebSocketDisconnect):
                pass  # 接管水位已经发布，重连ready回执会携带同一个累计水位。

    def abort(self):
        if self._closed:
            return
        self._closed = True
        self._connected.set()
        self._abort_task = asyncio.create_task(self._stop_socket())

    async def _stop_socket(self):
        if self._socket is not None:
            try:
                await self._send({"type": "control", "cycle_id": self.cycle_id, "operation": "stop"})
                await self._socket.close(code=1000)
            except Exception:
                pass

    async def close(self):
        self.abort()
        self.hub.unregister(self)
        await self.stop_receivers()
        task = getattr(self, "_abort_task", None)
        if task is not None:
            await task
