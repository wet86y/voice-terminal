"""Isolated Python device gateway（设备网关）for the Rust SSH task-channel integration test."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


class FixtureCapture:
    """FixtureCapture（媒体集成测试中的无硬件采集端口）。"""

    def __init__(self) -> None:
        self.running = False  # running（虚拟采集端口状态）。
        self.diagnostics: dict[str, object] = {}  # diagnostics（虚拟采集诊断快照）。

    async def start(self) -> None:
        self.running = True

    async def stop(self) -> None:
        self.running = False

    async def read_frame(self):
        await asyncio.Future()

    def pending_frame_count(self) -> int:
        return 0

    def read_pending_frame(self):
        raise asyncio.QueueEmpty

    def preroll(self, _milliseconds: int) -> bytes:
        return b""


class ClockResolutionYield:
    """ClockResolutionYield（测试专用调度间隔）：适配 Windows 粗粒度单调时钟分辨率。"""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        async def delayed_send(message) -> None:
            await send(message)
            if scope.get("type") == "websocket" and message.get("type") == "websocket.send":
                text = message.get("text")
                if isinstance(text, str):
                    try:
                        body = json.loads(text)
                    except ValueError:
                        return
                    if body.get("type") == "clock.sync.request":
                        await asyncio.sleep(0.02)

        await self.app(scope, receive, delayed_send)


class SessionPollCounter:
    """SessionPollCounter（只统计测试网关收到的任务轮询请求）。"""

    def __init__(self, app, state: dict[str, object]) -> None:
        self.app = app
        self.state = state

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") == "http" and scope.get("path") == "/v1/session/poll":
            self.state["session_poll_count"] = int(self.state.get("session_poll_count", 0)) + 1
        await self.app(scope, receive, send)


def load_product_api_tests():
    """Load the existing product API fixture without making tests a package."""
    path = ROOT / "tests" / "test_product_api.py"
    spec = importlib.util.spec_from_file_location("voice_terminal_product_api_fixture", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("无法加载产品 API 测试夹具。")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.ProductApiTests


async def main() -> None:
    device_id = os.environ["VOICE_DEVICE_E2E_ID"]
    public_key = os.environ["VOICE_DEVICE_E2E_PUBLIC_KEY"]
    gateway_port = int(os.environ.get("VOICE_DEVICE_E2E_GATEWAY_PORT", "18765"))
    control_port = int(os.environ.get("VOICE_DEVICE_E2E_CONTROL_PORT", "18766"))
    test_case = load_product_api_tests()("test_device_gateway_status_is_versioned_and_contains_no_private_snapshot")
    test_case.setUp()
    # 该回环测试只使用 ProductApiTests 自建的临时目录；此处模拟桌面原生信任写入，以覆盖旧版网关兼容接口。
    # 正式服务仍以只读 DeviceTrustStore（设备信任存储）视图运行，真实配对由 Rust（原生层）写入。
    assert test_case.runtime.device_trust_store is not None
    test_case.runtime.device_trust_store._read_only = False
    test_case.runtime.device_host_id = os.environ.get("VOICE_TERMINAL_HOST_ID")
    # 复用正式端口门禁，不替换路由鉴权或白名单实现。
    test_case.runtime._device_gateway_port = gateway_port
    control_app = FastAPI()
    state: dict[str, object] = {}
    from voice_terminal.audio.player import PcmPlayer
    from voice_terminal.devices.capture_router import SelectableCapturePort

    latency_close = None
    try:
        test_case.runtime.device_trust_store.approve(device_id, public_key, trusted_at_ms=1_000)
        # 可选双机执行验收仍用正式鉴权、绑定解析和业务处理器；仅资料与模型隔离。
        execution_token = os.environ.get("VOICE_DEVICE_E2E_BRIDGE_TOKEN")
        if execution_token:
            from voice_terminal.dsh.bridge import DshBridgeHub, DshMappingStore, DshShadowAgentSession
            test_case.runtime.dsh.bridge_hub = DshBridgeHub(execution_token)

            async def execution_binding(request: Request):
                payload = await request.json()
                from types import SimpleNamespace
                class Client:
                    async def call(self, _operation, _payload): return {"protocol_version": "2.0", "result": "accepted"}
                session = DshShadowAgentSession(client=Client(), mapping_store=DshMappingStore(test_case.root / "execution-mapping.json"),
                    context_source=SimpleNamespace(shadow_context_epoch=payload["epoch"]), voice_session_id=payload["voice_session_id"], workspace=test_case.root)
                session.dsh_session_id, session.epoch = payload["dsh_session_id"], payload["epoch"]
                session.activation_id, session.last_applied_revision = payload["activation_id"], payload.get("context_revision", 0)
                session._opened, session._run_seq = True, 1
                test_case.runtime.dsh.bridge_hub.register(session)
                return {"result": "accepted"}

            async def execution_snapshot(): return test_case.runtime.execution_snapshot()

            async def execution_diagnostics():
                hub = test_case.runtime.device_remote_sessions
                return {"sessions": [{"device":s.device_id,"queued":[t.task_id for t in s.queue],
                    "pending":[{"id":k,"operation":p.task.operation,"claimed":p.claimed,"done":p.future.done()} for k,p in s.pending.items()]}
                    for s in hub._sessions.values()], "router_same":hub.router is test_case.runtime.device_router,
                    "router_connections":list(test_case.runtime.device_router._connections)}

            async def execution_task(request: Request):
                payload = await request.json()
                if payload["operation"] not in {"execution.run", "execution.cancel", "file.stat", "file.read"}:
                    raise HTTPException(status_code=422, detail="验收只使用正式文件和执行操作。")
                task = await test_case.runtime.execute_device_task(request_id=payload["request_id"], device_id=device_id,
                    operation=payload["operation"], arguments=payload["arguments"], timeout_seconds=60)
                return {"status":task.status,"result":task.result}

            control_app.add_api_route("/__test__/execution-binding", execution_binding, methods=["POST"])
            control_app.add_api_route("/__test__/execution-snapshot", execution_snapshot, methods=["GET"])
            control_app.add_api_route("/__test__/execution-diagnostics", execution_diagnostics, methods=["GET"])
            control_app.add_api_route("/__test__/execution-task", execution_task, methods=["POST"])
        decoded_opus_frames: list[bytes] = []

        async def pairing_open() -> JSONResponse:
            """pairing_open（回环测试配对窗口）：撤销初始测试信任，验证未经批准不能执行业务。"""
            test_case.runtime.device_trust_store.revoke(device_id)
            code, _expires = test_case.runtime.device_pairing_manager.open_window(ttl_seconds=120)
            return JSONResponse({"pairing_code": code})

        async def pairing_approve() -> JSONResponse:
            """pairing_approve（测试主机明确批准）：仅批准当前唯一测试申请，不接收替换公钥。"""
            manager = test_case.runtime.device_pairing_manager
            pending = manager.status()["pending_requests"]
            if len(pending) != 1 or pending[0]["device_id"] != device_id:
                raise HTTPException(status_code=409, detail="须有且仅有当前测试设备的申请。")
            manager.approve(pending[0]["request_id"])
            return JSONResponse(manager.status())

        async def pairing_revoke() -> JSONResponse:
            """pairing_revoke（测试主机撤销）：只修改本次隔离夹具的信任记录。"""
            test_case.runtime.device_trust_store.revoke(device_id)
            return JSONResponse(test_case.runtime.device_pairing_manager.status())

        class FixtureAudioMeter:
            def feed(self, direction: str, pcm: bytes, sample_rate: int, channels: int) -> None:
                if direction != "input" or sample_rate != 16_000 or channels != 1:
                    raise AssertionError("Opus 上行应解码为 16 kHz 单声道 PCM 输入")
                decoded_opus_frames.append(pcm)

        test_case.runtime.audio_meter = FixtureAudioMeter()
        capture_route = SelectableCapturePort(FixtureCapture())
        test_case.runtime._capture_router = capture_route
        await capture_route.start()
        test_case.runtime.state.listening = True

        class FixtureController:
            """FixtureController（提供可切换媒体端点要求的采集控制）。"""

            async def stop_listening(self) -> None:
                test_case.runtime.state.listening = False
                await capture_route.stop()

            async def start_listening(self) -> None:
                await capture_route.start()
                test_case.runtime.state.listening = True

        test_case.runtime.controller = FixtureController()
        player = PcmPlayer(sample_rate=16_000, channels=1, output_device=None)
        player.configure_remote_output(
            enqueue=test_case.runtime._enqueue_player_audio,
            is_bound=test_case.runtime.remote_playback_is_bound,
            progress=test_case.runtime.remote_playback_snapshot,
            buffered_ms=test_case.runtime.remote_playback_buffered_ms,
            wait_until_complete=test_case.runtime.wait_remote_playback_output,
            finish_stream=test_case.runtime.finish_remote_playback,
            transactions=test_case.runtime.remote_playback_transactions,
        )
        test_case.runtime.player = player

        async def dispatch_task() -> JSONResponse:
            if "task" in state:
                raise HTTPException(status_code=409, detail="普通任务已派发。")
            router = test_case.runtime.device_router
            if router is None or test_case.runtime.device_remote_sessions is None:
                raise HTTPException(status_code=503, detail="远端设备任务路由未就绪。")
            connection = test_case.runtime.device_registry.connection(device_id)
            if connection is None or not connection.connected:
                raise HTTPException(status_code=409, detail="Rust SSH 设备会话尚未注册。")
            state["task"] = asyncio.create_task(router.execute(
                request_id="task-channel-e2e", device_id=device_id, operation="notify",
                arguments={"title": "Native task fixture", "body": "ordered task channel"},
                timeout_seconds=15,
            ))
            state["independent_task"] = asyncio.create_task(router.execute(
                request_id="independent-file-query", device_id=device_id, operation="file.stat",
                arguments={"path": str(test_case.root)}, timeout_seconds=15,
            ))
            return JSONResponse({"result": "accepted"})

        async def dispatch_receipt_reconciliation() -> JSONResponse:
            if "receipt_reconciliation_task" in state:
                raise HTTPException(status_code=409, detail="回执恢复任务已登记。")
            router = test_case.runtime.device_router
            if router is None:
                raise HTTPException(status_code=503, detail="设备任务台账未就绪。")
            request_id = "receipt-reconcile-e2e"
            state["receipt_reconciliation_request_id"] = request_id
            state["receipt_reconciliation_task"] = asyncio.create_task(router.execute(
                request_id=request_id, device_id=device_id,
                operation="notify",
                arguments={"title":"Receipt fixture","body":"receipt-reconcile-e2e"}, timeout_seconds=30,
            ))
            return JSONResponse({"result":"accepted","task_id":request_id,
                "fields":{"result":"测试原任务已登记","task_id":"固定测试任务编号"}})

        async def dispatch_file_receipt_reconciliation() -> JSONResponse:
            """Exercise the current ordinary-task executor with an isolated readonly file."""
            if "receipt_reconciliation_task" in state:
                raise HTTPException(status_code=409, detail="回执恢复任务已登记。")
            router = test_case.runtime.device_router
            if router is None:
                raise HTTPException(status_code=503, detail="设备任务台账未就绪。")
            probe = test_case.root / "receipt-probe.txt"
            probe.write_bytes(b"receipt-a")
            request_id = "receipt-reconcile-e2e"
            state["receipt_reconciliation_request_id"] = request_id
            state["receipt_reconciliation_task"] = asyncio.create_task(router.execute(
                request_id=request_id, device_id=device_id, operation="file.stat",
                arguments={"path":str(probe.resolve())}, timeout_seconds=30,
            ))
            return JSONResponse({"result":"accepted","task_id":request_id})

        async def receipt_reconciliation_status() -> JSONResponse:
            task = state.get("receipt_reconciliation_task")
            request_id = state.get("receipt_reconciliation_request_id")
            router = test_case.runtime.device_router
            if task is None or not isinstance(request_id, str) or router is None:
                raise HTTPException(status_code=404, detail="尚无测试原任务。")
            if not task.done():
                return JSONResponse({"state":"pending","fields":{"state":"原任务台账状态"}}, status_code=202)
            try:
                task.result()
            except Exception:
                pass  # 已断开任务预期先成为 unknown，随后由原回执恢复。
            record = router.journal.get(request_id)
            if record is None:
                raise HTTPException(status_code=404, detail="测试原任务记录不存在。")
            return JSONResponse({"state":record.status,"task_id":record.request_id,
                "result":record.result,"run_id":record.run_id,
                "fields":{"state":"原持久任务状态","task_id":"原持久任务编号",
                          "result":"原任务结果","run_id":"原权威核心运行编号"}})

        async def task_status() -> JSONResponse:
            task = state.get("task")
            if task is None:
                raise HTTPException(status_code=404, detail="尚无普通任务。")
            if not task.done():
                return JSONResponse({"state": "pending"}, status_code=202)
            try:
                record = task.result()
            except Exception as error:
                return JSONResponse({"state": "failed", "error": str(error)}, status_code=500)
            return JSONResponse({"state": record.status, "result": record.result})

        async def device_generation() -> JSONResponse:
            return JSONResponse({"generation": test_case.runtime.device_registry.generation,
                                 "fields": {"generation": "主机当前设备清单代次"}})

        async def media_capture_status() -> JSONResponse:
            return JSONResponse({
                "frames": len(decoded_opus_frames),
                "sample_bytes": sum(len(pcm) for pcm in decoded_opus_frames),
                "fields": {"frames": "已解码并送入远端采集端口的 PCM 帧数",
                           "sample_bytes": "交给音频计量回调的 PCM 字节数"},
            })

        async def session_poll_count() -> JSONResponse:
            return JSONResponse({"count": int(state.get("session_poll_count", 0)),
                                 "fields": {"count": "隔离测试服务收到的设备任务轮询请求数"}})

        async def prepare_stream_files() -> JSONResponse:
            from voice_terminal.devices.file_transfer import MAX_CHUNK_BYTES, device_file_transfer_id

            connection = test_case.runtime.device_registry.connection(device_id)
            if connection is None or not connection.connected:
                raise HTTPException(409, "须先登记测试设备。")
            store = test_case.runtime.device_file_transfer_store
            binding = dict(device_id=device_id, connection_generation=connection.connection_generation,
                           executor_generation=connection.executor_generation)
            paths = test_case.root / "business-stream-client"
            paths.mkdir()
            source = paths / "source.bin"
            source.write_bytes(b"u" * (2 * 1024 * 1024 + 7))
            download = b"d" * (2 * 1024 * 1024 + 17)
            digest = hashlib.sha256(download).hexdigest()
            ids = {name: device_file_transfer_id(connection, name) for name in ("stream-upload", "stream-screen", "stream-download")}
            store.prepare_device_upload(**binding, transfer_id=ids["stream-upload"], expected_bytes=source.stat().st_size)
            store.prepare_screen_upload(**binding, transfer_id=ids["stream-screen"])
            target = paths / "download.bin"
            store.prepare_core_upload(**binding, transfer_id=ids["stream-download"], expected_bytes=len(download),
                                      expected_sha256=digest, target_path=str(target))
            for offset in range(0, len(download), MAX_CHUNK_BYTES):
                store.append_core_chunk(**binding, transfer_id=ids["stream-download"], offset=offset,
                    data_base64=base64.b64encode(download[offset:offset + MAX_CHUNK_BYTES]).decode())
            store.finish_core_upload(**binding, transfer_id=ids["stream-download"], expected_bytes=len(download), expected_sha256=digest)
            state["stream_files"] = (binding, ids)
            return JSONResponse({"ids": ids, "source": str(source), "target": str(target), "download_sha256": digest})

        async def verify_stream_files() -> JSONResponse:
            binding, ids = state["stream_files"]
            store = test_case.runtime.device_file_transfer_store
            upload = b"u" * (2 * 1024 * 1024 + 7)
            ready = store.verify_device_upload(**binding, transfer_id=ids["stream-upload"], expected_bytes=len(upload),
                                               expected_sha256=hashlib.sha256(upload).hexdigest())
            screen = b"s" * 8192
            received = store.consume_screen_upload(**binding, transfer_id=ids["stream-screen"], expected_bytes=len(screen),
                                                   expected_sha256=hashlib.sha256(screen).hexdigest())
            assert received == screen
            return JSONResponse({"upload_ready": ready["state"] == "ready", "screen_bytes": len(received)})

        async def enqueue_tts() -> JSONResponse:
            if "tts_task" in state:
                raise HTTPException(status_code=409, detail="测试 TTS 播放任务已经登记。")
            playback_key = "ssh-media-tts-e2e"
            pcm = b"\x2a\x00" * 320  # pcm（模拟 TTS（语音合成）得到的 20 毫秒 PCM 音频）。
            player.allow(playback_key)

            async def publish() -> None:
                await player.enqueue_async(playback_key, pcm)
                await player.finish_stream_async(playback_key)
                await player.wait_until_output_complete(timeout_seconds=15)

            state["tts_task"] = asyncio.create_task(publish())
            return JSONResponse({"result": "accepted", "playback_key": playback_key,
                                 "fields": {"result": "测试 TTS 播放登记结果",
                                             "playback_key": "固定播放事务编号"}})

        async def tts_status() -> JSONResponse:
            task = state.get("tts_task")
            if task is None:
                raise HTTPException(status_code=404, detail="尚无测试 TTS 播放任务。")
            if not task.done():
                return JSONResponse({"state": "pending", "fields": {"state": "TTS 播放结算状态"}},
                                    status_code=202)
            try:
                task.result()
            except Exception as error:
                return JSONResponse({"state": "unknown", "error": str(error),
                                     "fields": {"state": "TTS 播放结算状态",
                                                 "error": "测试播放等待失败原因"}}, status_code=500)
            return JSONResponse({"state": "succeeded", "progress": player.progress("ssh-media-tts-e2e"),
                                 "fields": {"state": "TTS 播放结算状态",
                                             "progress": "设备最后一次可信播放进度"}})

        async def shutdown() -> JSONResponse:
            server = state.get("server")
            if server is not None:
                server.should_exit = True
            control_server = state.get("control_server")
            if control_server is not None:
                control_server.should_exit = True
            return JSONResponse({"result": "stopping", "fields": {"result": "仅测试服务的退出状态"}})

        latency_spec = importlib.util.spec_from_file_location("device_latency_fixture", Path(__file__).with_name("device-gateway-latency.py"))
        latency_module = importlib.util.module_from_spec(latency_spec)
        latency_spec.loader.exec_module(latency_module)
        latency_close = latency_module.install(control_app, test_case.runtime, test_case.root, device_id)

        control_app.add_api_route("/__test__/pairing-open", pairing_open, methods=["POST"])
        control_app.add_api_route("/__test__/pairing-approve", pairing_approve, methods=["POST"])
        control_app.add_api_route("/__test__/pairing-revoke", pairing_revoke, methods=["POST"])
        control_app.add_api_route("/__test__/dispatch-task", dispatch_task, methods=["POST"])
        control_app.add_api_route("/__test__/task-status", task_status, methods=["GET"])
        control_app.add_api_route("/__test__/dispatch-receipt-reconciliation", dispatch_receipt_reconciliation, methods=["POST"])
        control_app.add_api_route("/__test__/dispatch-file-receipt-reconciliation", dispatch_file_receipt_reconciliation, methods=["POST"])
        control_app.add_api_route("/__test__/receipt-reconciliation-status", receipt_reconciliation_status, methods=["GET"])
        control_app.add_api_route("/__test__/device-generation", device_generation, methods=["GET"])
        control_app.add_api_route("/__test__/media-capture-status", media_capture_status, methods=["GET"])
        control_app.add_api_route("/__test__/session-poll-count", session_poll_count, methods=["GET"])
        control_app.add_api_route("/__test__/stream-files-prepare", prepare_stream_files, methods=["POST"])
        control_app.add_api_route("/__test__/stream-files-verify", verify_stream_files, methods=["GET"])
        control_app.add_api_route("/__test__/tts-enqueue", enqueue_tts, methods=["POST"])
        control_app.add_api_route("/__test__/tts-status", tts_status, methods=["GET"])
        control_app.add_api_route("/__test__/shutdown", shutdown, methods=["POST"])
        if execution_token:
            # 同一正式应用挂载在独立核心端口；设备网关仍保持受限白名单。
            control_app.mount("/", test_case.app)

        gateway_app = ClockResolutionYield(SessionPollCounter(test_case.app, state))
        server = uvicorn.Server(uvicorn.Config(gateway_app, host="127.0.0.1", port=gateway_port, log_level="error"))
        control_server = uvicorn.Server(uvicorn.Config(control_app, host="127.0.0.1", port=control_port, log_level="error"))
        state["server"] = server
        state["control_server"] = control_server
        await asyncio.gather(server.serve(), control_server.serve())
    finally:
        pending = state.get("task")
        if isinstance(pending, asyncio.Task) and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        pending_tts = state.get("tts_task")
        independent = state.get("independent_task")
        if isinstance(independent, asyncio.Task) and not independent.done():
            independent.cancel()
            await asyncio.gather(independent, return_exceptions=True)
        if isinstance(pending_tts, asyncio.Task) and not pending_tts.done():
            pending_tts.cancel()
            await asyncio.gather(pending_tts, return_exceptions=True)
        pending_reconciliation = state.get("receipt_reconciliation_task")
        if isinstance(pending_reconciliation, asyncio.Task) and not pending_reconciliation.done():
            pending_reconciliation.cancel()
            await asyncio.gather(pending_reconciliation, return_exceptions=True)
        if latency_close is not None:
            await latency_close()
        if test_case.runtime.device_remote_sessions is not None:
            await test_case.runtime.device_remote_sessions.close_all()
        await capture_route.stop()
        test_case.tearDown()


if __name__ == "__main__":
    asyncio.run(main())
