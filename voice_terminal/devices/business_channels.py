"""设备长期控制与文件信道：复用正式业务分发和原文件票据。"""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
import json
import struct

from fastapi import HTTPException, WebSocket

from .file_transfer import MAX_CHUNK_BYTES, device_file_transfer_id
from .trust import _DEVICE_REQUEST_PATHS
from .business_send import SendBudget, SCREEN, SMALL, BULK, CREDIT_BATCH, DELIVERY_BYTES

PROTOCOL_VERSION = 2
WINDOW_BYTES = 1024 * 1024
MAX_STREAMS = 32
CONTROL_PATHS = _DEVICE_REQUEST_PATHS - {"/v1/file-transfer", "/v1/dsh-console"}
SCOPE_BINDING = "voice_terminal.business_channel"


async def file_io(function, *args, **kwargs):
    """磁盘操作完成后才允许取消方关闭同一读写句柄。"""
    work = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await asyncio.gather(work, return_exceptions=True)
        raise


class ChannelBinding:
    def __init__(self, runtime, device_id):
        self.runtime, self.device_id = runtime, device_id
        self.core = runtime.core_session_id
        self.key = runtime.device_trust_store.trusted_key(device_id)
        if self.key is None:
            raise HTTPException(401, "设备授权已经失效。")

    def authorize(self, request, method):
        if (method != "POST" or request.url.path not in CONTROL_PATHS
                or request.headers.get("x-voice-terminal-device-id") != self.device_id
                or request.headers.get("x-voice-terminal-core-session-id") != self.core):
            raise HTTPException(403, "长期控制信道请求超出原授权。")
        self.current()

    def current(self):
        if (self.runtime.core_session_id != self.core
                or self.runtime.device_trust_store.trusted_key(self.device_id) != self.key):
            raise HTTPException(401, "长期信道所属设备或核心已经失效。")


class PrioritySender:
    """唯一 writer；预算由 SSH 逻辑信道池隔离，流内元数据及短材料先发。"""
    def __init__(self, websocket, budget=None):
        self.websocket = websocket
        self.credit = WINDOW_BYTES
        self.items = []
        self.changed = asyncio.Event()
        self.closed = False
        self.sequence = 0
        self.budget = budget or SendBudget()
        self.budget.listeners.add(self.changed)
        self.flights = deque()

    async def send(self, value, *, remaining=0, priority=BULK):
        if self.closed:
            raise RuntimeError("文件信道已经关闭。")
        done = asyncio.get_running_loop().create_future()
        self.sequence += 1
        row = (remaining, self.sequence, value, done, priority)
        self.items.append(row)
        self.changed.set()
        try:
            await done
        finally:
            if row in self.items:
                self.items.remove(row)
            self.changed.set()

    def post(self, value):
        """已消费容量交给 writer 后，业务取消不能撤走这份通知。"""
        if self.closed:
            raise RuntimeError("文件信道已经关闭。")
        self.sequence += 1
        self.items.append((0, self.sequence, value, None, SMALL))
        self.changed.set()

    def grant(self, size):
        if type(size) is not int or size <= 0 or self.credit + size > WINDOW_BYTES:
            raise ValueError("文件信道累计容量无效。")
        self.credit += size
        pending = size
        while pending:
            count, sent = self.flights[0]
            released = min(pending, count)
            self.budget.release(released, sent)
            pending -= released
            if count == released:
                self.flights.popleft()
            else:
                self.flights[0] = (count - released, sent)
        self.changed.set()

    async def run(self):
        try:
            while True:
                self.changed.clear()
                available = [row for row in self.items if (row[3] is None or not row[3].cancelled()) and (
                    not isinstance(row[2], bytes) or len(row[2]) - 24 <= self.credit)]
                if not available:
                    await self.changed.wait()
                    continue
                row = None
                sent = None
                for candidate in sorted(available, key=lambda item: (item[0], item[1])):
                    if isinstance(candidate[2], bytes):
                        sent = self.budget.try_reserve(candidate[4], len(candidate[2])-24)
                        if sent is None:
                            continue
                    row = candidate
                    break
                if row is None:
                    await self.changed.wait()
                    continue
                self.items.remove(row)
                _, _, value, done, priority = row
                try:
                    if isinstance(value, bytes):
                        size = len(value) - 24
                        self.flights.append((size, sent))
                        self.credit -= len(value) - 24
                        await self.websocket.send_bytes(value)
                    else:
                        await self.websocket.send_json(value)
                except BaseException:
                    if done is not None and not done.done():
                        done.set_exception(RuntimeError("文件信道写入失败。"))
                    raise
                if done is not None and not done.done():
                    done.set_result(None)
        finally:
            self.close()

    def close(self):
        self.closed = True
        self.budget.listeners.discard(self.changed)
        for _, _, _, done, _ in self.items:
            if done is not None and not done.done():
                done.set_exception(RuntimeError("文件信道已经关闭。"))
        self.items.clear()
        while self.flights:
            size, _ = self.flights.popleft()
            self.budget.release(size)
        self.changed.set()


@dataclass
class FileFlow:
    file: object
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(WINDOW_BYTES // MAX_CHUNK_BYTES))
    task: asyncio.Task | None = None
    error: Exception | None = None
    completion: dict | None = None
    identity: str | None = None
    priority: int | None = None


class FileChannel:
    def __init__(self, runtime, websocket, binding, connection, budget=None):
        self.runtime, self.websocket = runtime, websocket
        self.binding, self.connection = binding, connection
        self.sender = PrioritySender(websocket, budget)
        self.flows = {}
        self.received = 0
        self.released = 0
        self.requests = {}
        self.opening = set()
        self.cancelled_opening = set()
        self.retired = deque(maxlen=64)

    async def open_file(self, request):
        work = asyncio.create_task(asyncio.to_thread(
            self.runtime.device_file_transfer_store.open_stream,
            transfer_id=request["transfer_id"], device_id=self.binding.device_id,
            connection_generation=self.connection.connection_generation,
            executor_generation=self.connection.executor_generation,
            operation=request.get("operation"), maximum_bytes=request.get("maximum_bytes"),
            expected_sha256=request.get("expected_sha256")))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            result, = await asyncio.gather(work, return_exceptions=True)
            if not isinstance(result, BaseException):
                await file_io(result.abort)
            raise

    def current(self):
        if self.runtime.device_registry.connection(self.binding.device_id) != self.connection:
            raise ValueError("文件信道所属设备连接已经变化。")

    async def release(self, size, *, flush=False):
        self.received -= size
        self.released += size
        if self.released >= CREDIT_BATCH or flush and self.released:
            size, self.released = self.released, 0
            self.sender.post({"type": "credit", "bytes": size})

    async def consume(self, flow):
        while True:
            offset, raw = await flow.queue.get()
            try:
                if flow.error is None:
                    self.current()
                    if flow.file.memory is not None:
                        flow.file.write(offset, raw)
                    else:
                        await file_io(flow.file.write, offset, raw)
            except Exception as error:
                if flow.error is None:
                    flow.error = error
                    await self.sender.send({"type": "transfer.error", "transfer_id": flow.file.record.transfer_id,
                                            "error": str(error)[:240]})
            finally:
                flow.queue.task_done()
                await self.release(len(raw))
            if flow.completion is not None and (flow.error or flow.file.offset == flow.file.record.expected_bytes):
                await self.finish_delivery(flow)
                return

    async def produce(self, flow):
        try:
            while flow.file.offset < flow.file.record.bytes:
                self.current()
                offset, raw = await file_io(flow.file.read)
                await self.sender.send(bytes.fromhex(flow.file.record.transfer_id) + struct.pack("<Q", offset) + raw,
                                       remaining=flow.file.record.bytes - offset, priority=flow.priority)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            flow.error = error
            await self.sender.send({"type": "transfer.error", "transfer_id": flow.file.record.transfer_id,
                                    "error": str(error)[:240]})

    async def open_delivery(self, request):
        """交付头不要求回应；正文紧接其后，最终回应同时结算材料与任务结果。"""
        transfer = request["transfer_id"]
        try:
            self.current()
            self.binding.current()
            completion = request.get("completion")
            task = self.runtime.device_remote_sessions.material_task(self.binding.device_id, completion, transfer)
            result = completion["result"]
            if (task.operation not in {"screen.capture_file", "desktop.material", "file.sftp.upload"}
                    or not isinstance(result, dict) or result.get("transfer_id") != transfer
                    or type(result.get("bytes")) is not int or not 0 <= result["bytes"] <= DELIVERY_BYTES
                    or not isinstance(result.get("sha256"), str) or len(result["sha256"]) != 64
                    or any(char not in "0123456789abcdef" for char in result["sha256"])
                    or transfer in self.flows or len(self.flows) >= MAX_STREAMS
                    or transfer != device_file_transfer_id(self.connection, request.get("parent_request_id", ""))):
                raise ValueError("材料描述与原任务或交付范围不匹配。")
            opening = dict(request, operation="file.sftp.upload", maximum_bytes=result["bytes"])
            # 每份材料只准备一次原票据；共享索引及兼容磁盘工作不会占住事件循环。
            file = await self.open_file(opening)
            flow = FileFlow(file, completion=completion, identity=request["id"])
            self.flows[transfer] = flow
            flow.task = asyncio.create_task(self.consume(flow) if result["bytes"] else self.finish_delivery(flow))
            self.requests[request["id"]] = flow.task
            flow.task.add_done_callback(lambda _, key=request["id"]: self.requests.pop(key, None))
        except Exception as error:
            self.retired.append(transfer)
            await self.sender.send({"id": request["id"], "status": 409, "body": {"detail": str(error)[:240]}})

    async def finish_delivery(self, flow):
        completion, identity = flow.completion, flow.identity
        transfer = flow.file.record.transfer_id
        try:
            if flow.error:
                raise flow.error
            result = completion["result"]
            await file_io(flow.file.finish, result["bytes"], result["sha256"])
            flow.task = None  # 当前消费任务负责收尾，不能取消／等待自己。
            await self.retire(transfer, abort=False)
            # 复用被合并的独立结果提交边界：在异步收尾后读取当前授权及材料作用域。
            self.current()
            self.binding.current()
            if flow.file.record.close_requested:
                raise ValueError("原材料作用域已撤销。")
            receipt = await self.runtime.complete_remote_device_task(
                device_id=self.binding.device_id,
                **{key: value for key, value in completion.items() if key != "protocol_version"})
            await self.sender.send({"id": identity, "status": 200, "body": {"result": receipt,
                "task_id": completion["task_id"], "transfer_id": transfer,
                "bytes": result["bytes"], "sha256": result["sha256"]}})
        except Exception as error:
            flow.task = None
            with suppress(Exception):
                await self.retire(transfer, abort=True)
            await self.sender.send({"id": identity, "status": 409, "body": {"detail": str(error)[:240]}})

    async def call(self, request):
        identity = request["id"]
        opening = False
        created = False
        try:
            self.current()
            self.binding.current()
            action, transfer = request.get("action"), request.get("transfer_id")
            if action in {"begin", "receive"}:
                if len(self.flows) + len(self.opening) >= MAX_STREAMS or transfer in self.flows or transfer in self.opening:
                    raise ValueError("文件信道在途票据已满或重复。")
                parent = request.get("parent_request_id")
                if (not isinstance(parent, str) or not 0 < len(parent) <= 128
                        or transfer != device_file_transfer_id(self.connection, parent)):
                    raise ValueError("文件流没有匹配原业务请求。")
                self.opening.add(transfer)
                opening = True
                file = await self.open_file(request)
                if transfer in self.cancelled_opening:
                    await file_io(file.abort)
                    raise ValueError("原文件流在准备期间已取消。")
                flow = FileFlow(file)
                if file.channel["operation"] == "file.sftp.download":
                    flow.priority = SMALL if file.record.bytes <= 256 * 1024 else BULK
                    self.sender.budget.activate(flow.priority)
                self.flows[transfer] = flow
                created = True
                if file.channel["operation"] == "file.sftp.download":
                    flow.task = asyncio.create_task(self.produce(flow))
                elif not file.channel["ready"]:
                    flow.task = asyncio.create_task(self.consume(flow))
                if action == "receive":
                    await self.sender.send({"id": identity, "type": "file.description", "body": file.channel})
                else:
                    await self.sender.send({"id": identity, "status": 200, "body": file.channel})
                return
            if action == "cancel" and transfer in self.opening and transfer not in self.flows:
                self.cancelled_opening.add(transfer)
                await self.sender.send({"id": identity, "status": 200, "body": {"cancelled": True}})
                return
            flow = self.flows.get(transfer)
            if flow is None:
                raise ValueError("文件流票据不存在。")
            if action == "received":
                completion = request.get("completion")
                task = self.runtime.device_remote_sessions.material_task(self.binding.device_id, completion, transfer)
                if (task.operation != "file.sftp.download" or flow.file.channel["operation"] != "file.sftp.download"
                        or not isinstance(completion["result"], dict)
                        or completion["result"].get("transfer_id") != transfer
                        or flow.file.record.bytes > DELIVERY_BYTES):
                    raise ValueError("文件完成交付没有匹配原下载任务。")
                if flow.task is not None:
                    await flow.task
                flow.completion, flow.identity = completion, identity
                await self.finish_delivery(flow)
                return
            if action == "finish":
                if flow.file.channel["operation"] == "file.sftp.upload":
                    await flow.queue.join()
                    await self.release(0, flush=True)
                elif flow.task is not None:
                    await flow.task
                if flow.error:
                    raise flow.error
                result = await file_io(flow.file.finish, request.get("bytes"), request.get("sha256"))
            elif action == "cancel":
                result = {"cancelled": True}
            else:
                raise ValueError("文件流操作未登记。")
            await self.retire(transfer, abort=action == "cancel")
            await self.sender.send({"id": identity, "status": 200, "body": result})
        except Exception as error:
            if (created or request["action"] != "begin") and request["transfer_id"] in self.flows:
                with suppress(Exception):
                    await self.retire(request["transfer_id"], abort=True)
            with suppress(Exception):  # writer 失败已由信道所有者收尾，不再产生第二份发送错误。
                await self.sender.send({"id": identity, "status": 409, "body": {"detail": str(error)[:240]}})
        finally:
            if opening:
                self.opening.discard(request["transfer_id"])
                self.cancelled_opening.discard(request["transfer_id"])

    async def retire(self, transfer, *, abort):
        flow = self.flows.pop(transfer, None)
        if flow is None:
            return
        self.retired.append(transfer)
        if flow.task:
            flow.task.cancel()
            await asyncio.gather(flow.task, return_exceptions=True)
        if flow.priority is not None:
            self.sender.budget.deactivate(flow.priority)
        while not flow.queue.empty():
            _, raw = flow.queue.get_nowait()
            flow.queue.task_done()
            self.received -= len(raw)
            self.released += len(raw)
        await file_io(flow.file.abort if abort else flow.file.close)
        await self.release(0, flush=True)

    async def receive(self):
        while True:
            message = await self.websocket.receive()
            if message["type"] == "websocket.disconnect":
                break
            if message.get("bytes") is not None:
                raw = message["bytes"]
                if not 24 < len(raw) <= 24 + MAX_CHUNK_BYTES:
                    raise ValueError("文件流数据帧长度无效。")
                transfer, offset = raw[:16].hex(), struct.unpack_from("<Q", raw, 16)[0]
                flow = self.flows.get(transfer)
                if self.received + len(raw) - 24 > WINDOW_BYTES:
                    raise ValueError("文件信道超过接收容量。")
                self.received += len(raw) - 24
                if flow is None and transfer in self.retired:
                    await self.release(len(raw) - 24, flush=True)
                    continue
                if flow is None or flow.file.channel["operation"] != "file.sftp.upload" or flow.file.channel["ready"]:
                    raise ValueError("文件流数据不属于当前上传票据。")
                flow.queue.put_nowait((offset, raw[24:]))
            else:
                raw = message.get("text", "")
                if len(raw.encode("utf-8")) > 256 * 1024:
                    raise ValueError("文件流元数据超过原上限。")
                request = json.loads(raw)
                if not isinstance(request, dict):
                    raise ValueError("文件流元数据必须是对象。")
                if request.get("type") == "credit":
                    self.sender.grant(request.get("bytes"))
                    continue
                identity = request.get("id")
                if (not isinstance(identity, str) or not 0 < len(identity) <= 128
                        or identity in self.requests or len(self.requests) >= 64):
                    raise ValueError("文件流请求编号或并发数量无效。")
                transfer = request.get("transfer_id")
                if (request.get("action") not in {"begin", "finish", "cancel", "deliver", "receive", "received"}
                        or not isinstance(transfer, str) or len(transfer) != 32
                        or any(char not in "0123456789abcdef" for char in transfer)):
                    raise ValueError("文件流操作或票据编号无效。")
                if request["action"] == "deliver":
                    if set(request) != {"id", "action", "transfer_id", "parent_request_id", "completion"}:
                        raise ValueError("材料交付头字段无效。")
                    await self.open_delivery(request)
                    continue
                if request["action"] == "received" and set(request) != {"id", "action", "transfer_id", "completion"}:
                    raise ValueError("文件完成交付字段无效。")
                if request["action"] != "received" and len(raw.encode("utf-8")) > 4096:
                    raise ValueError("普通文件流元数据超过原上限。")
                if request["action"] == "finish" and (
                        type(request.get("bytes")) is not int or request["bytes"] < 0
                        or not isinstance(request.get("sha256"), str) or len(request["sha256"]) != 64
                        or any(char not in "0123456789abcdef" for char in request["sha256"])):
                    raise ValueError("文件流完成声明无效。")
                task = asyncio.create_task(self.call(request))
                self.requests[identity] = task
                task.add_done_callback(lambda _, key=identity: self.requests.pop(key, None))

    async def run(self):
        try:
            async with asyncio.TaskGroup() as group:
                writing = group.create_task(self.sender.run())
                try:
                    await self.sender.send({"type": "ready", "protocol_version": PROTOCOL_VERSION,
                                            "window_bytes": WINDOW_BYTES, "core_session_id": self.binding.core})
                    await self.receive()
                finally:
                    writing.cancel()
        finally:
            # 单侧网络失败即结束该逻辑信道，唤醒发送等待并释放原票据句柄。
            self.sender.close()
            tasks = list(self.requests.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for transfer in list(self.flows):
                with suppress(Exception):
                    await self.retire(transfer, abort=True)



def register_business_channels(app, runtime, require_gateway, authorize):
    from weakref import WeakValueDictionary
    file_budgets = WeakValueDictionary()
    async def open_channel(websocket, *, files):
        require_gateway(websocket)
        payload = dict(websocket.query_params)
        expected = {"protocol_version", "connection_generation", "executor_generation"} if files else {"protocol_version"}
        if set(payload) != expected or len(payload) != len(websocket.query_params.multi_items()):
            raise ValueError("长期信道握手字段无效。")
        payload = {key: int(value) for key, value in payload.items()}
        if payload["protocol_version"] != PROTOCOL_VERSION:
            raise ValueError("长期信道版本不匹配，请同步更新两端。")
        try:
            authorize(runtime, websocket, payload, method="GET")
            binding = ChannelBinding(runtime, websocket.headers.get("x-voice-terminal-device-id", ""))
            if websocket.headers.get("x-voice-terminal-core-session-id") != binding.core:
                raise HTTPException(401, "长期信道核心实例无效。")
        except HTTPException as error:
            # 保留原业务拒绝的状态，不能把“尚未配对”混为网络故障；不分配业务流。
            await websocket.accept()
            await websocket.send_json({"type": "rejected", "status": error.status_code,
                                       "body": {"detail": error.detail}})
            await websocket.close(code=1008)
            return None, payload
        return binding, payload

    @app.websocket("/v2/files")
    async def files(websocket: WebSocket):
        try:
            binding, payload = await open_channel(websocket, files=True)
            if binding is None:
                return
            connection = runtime.device_registry.connection(binding.device_id)
            if (connection is None or not connection.connected or "file_transfer" not in connection.capabilities
                    or payload["connection_generation"] != connection.connection_generation
                    or payload["executor_generation"] != connection.executor_generation):
                raise ValueError("文件信道不属于当前设备执行器。")
            await websocket.accept()
            key = (binding.device_id, connection.connection_generation, connection.executor_generation)
            budget = file_budgets.get(key)
            if budget is None:
                budget = SendBudget()
                file_budgets[key] = budget
            await FileChannel(runtime, websocket, binding, connection, budget).run()
        except Exception:
            with suppress(RuntimeError):
                await websocket.close(code=1008)

    @app.websocket("/v2/control")
    async def control(websocket: WebSocket):
        pending = {}
        try:
            import httpx
            binding, _ = await open_channel(websocket, files=False)
            if binding is None:
                return
            await websocket.accept()
            lock = asyncio.Lock()

            async def send(value):
                async with lock:
                    await websocket.send_json(value)

            async def bound_app(scope, receive, send):
                # ASGI 私有作用域只能由本已认证连接注入；业务仍经过正式注册处理器。
                scope[SCOPE_BINDING] = binding
                scope["server"] = websocket.scope["server"]
                await app(scope, receive, send)

            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=bound_app),
                    base_url="http://127.0.0.1", headers={"x-voice-terminal-device-id": binding.device_id,
                    "x-voice-terminal-core-session-id": binding.core}) as client:
                async def call(request):
                    try:
                        path = request.get("path")
                        if path not in CONTROL_PATHS or not isinstance(request.get("body"), dict):
                            raise ValueError("控制操作未登记。")
                        response = await client.post(path, json=request["body"])
                        body = response.json()
                        await send({"id": request["id"], "status": response.status_code, "body": body})
                    except Exception as error:
                        with suppress(Exception):
                            await send({"id": request["id"], "status": 503, "body": {"detail": str(error)[:240]}})

                await send({"type": "ready", "protocol_version": PROTOCOL_VERSION, "core_session_id": binding.core})
                while True:
                    raw = await websocket.receive_text()
                    if len(raw.encode("utf-8")) > 1024 * 1024 + 4096:
                        raise ValueError("控制请求超过大小上限。")
                    request = json.loads(raw)
                    if not isinstance(request, dict):
                        raise ValueError("控制请求必须是对象。")
                    identity = request.get("id")
                    if (not isinstance(identity, str) or not 0 < len(identity) <= 128
                            or identity in pending or len(pending) >= 64):
                        raise ValueError("控制请求编号或并发数量无效。")
                    task = asyncio.create_task(call(request))
                    pending[identity] = task
                    task.add_done_callback(lambda _, key=identity: pending.pop(key, None))
        except Exception:
            pass
        finally:
            tasks = list(pending.values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with suppress(RuntimeError):
                await websocket.close(code=1008)
