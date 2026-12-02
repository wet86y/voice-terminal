"""DeviceGateway（设备回环网关）：只交接监听与远端连接，不触碰语音核心的生命周期。"""
from __future__ import annotations

import asyncio
import hmac
import logging
import secrets
import subprocess
import time
from contextlib import nullcontext
from dataclasses import dataclass

import uvicorn

from ..application.ports import bind_loopback
from ..devices.clock_sync import media_clock
from .gateway_process import launch_gateway_process, receive_socket, serve_accepted_socket
from .media_source import BRIDGE_HEADER, BRIDGE_SCOPE, MEDIA_MESSAGE_LIMIT

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ListenerAddress:
    port: int

    def getsockname(self) -> tuple[str, int]:
        return "127.0.0.1", self.port


class DeviceGateway:
    def __init__(self, app, runtime, *, port: int = 0) -> None:
        self.app = app
        self.runtime = runtime
        self.port = port  # port（监听请求端口；默认由系统分配）。
        self.lock = asyncio.Lock()  # lock（开关和退出共用的监听交接锁）。
        self.server = None
        self.task = None
        self.socket = None
        self._server_task = None
        self._private_socket = None
        self._private_port = None
        self._bridge_token = b""
        self._pipe = None
        self._process = None

    async def set_enabled(self, enabled: bool) -> dict:
        async with self.lock:
            self.runtime._device_gateway_enabled = enabled
            if enabled and self.status()["ready"]:
                return self.status()
            if not enabled:
                await self._stop()
                self.runtime._device_gateway_bind_error = None
                return self.status()
            if self._process is not None or self._server_task is not None:
                await self._stop()
            try:
                await self._start()
                self.runtime._device_gateway_bind_error = None
            except asyncio.CancelledError:
                await self._stop()
                raise
            except Exception as exc:
                await self._stop()
                self.runtime._device_gateway_bind_error = str(exc)[:240] or type(exc).__name__
                logger.warning("device.gateway_start_failed reason=%s", self.runtime._device_gateway_bind_error)
            return self.status()

    def status(self) -> dict:
        return {
            "enabled": self.runtime._device_gateway_enabled,
            "ready": (self.socket is not None and self.task is not None and not self.task.done()
                      and self._process is not None and self._process.poll() is None),
            "error": self.runtime._device_gateway_bind_error,
        }

    async def _start(self) -> None:
        self._private_socket, self._private_port = bind_loopback(0)
        self._bridge_token = secrets.token_hex(32).encode("ascii")

        class GatewayServer(uvicorn.Server):
            def capture_signals(self):
                return nullcontext()

        self.server = GatewayServer(uvicorn.Config(
            self._serve_core, interface="asgi3", lifespan="off", log_config=None, access_log=False,
            timeout_graceful_shutdown=1, ws_max_size=MEDIA_MESSAGE_LIMIT,
            host="127.0.0.1", port=self._private_port,
        ))
        self._server_task = asyncio.create_task(self.server.serve(sockets=[self._private_socket]))
        launch = asyncio.get_running_loop().run_in_executor(
            None, launch_gateway_process, self.port, self._private_port,
            self._bridge_token.decode("ascii"), media_clock() - time.perf_counter(),
        )
        cancelled = None
        try:
            # Process creation cannot be cancelled. Repeated cancellation must still hand the
            # child to _stop; each await wakes only on completion or a cancellation request.
            while not launch.done():
                try:
                    await asyncio.shield(launch)
                except asyncio.CancelledError as exc:
                    cancelled = exc
            self._process, self._pipe = launch.result()
        finally:
            if cancelled is not None:
                raise cancelled
        stage = "回报监听端口"
        try:
            async with asyncio.timeout(5):
                bound = await asyncio.to_thread(self._pipe.recv_bytes, 512)
                if not bound.isdigit():
                    raise RuntimeError(bound.decode(errors="replace").removeprefix("error:"))
                port = int(bound)
                stage = "准备内部媒体接入"
                while not self.server.started:
                    if self._server_task.done():
                        await self._server_task
                        raise RuntimeError("设备网关内部媒体接入未建立。")
                    await asyncio.sleep(.01)
                self.runtime._device_gateway_port = port
                self.runtime._device_gateway_media_offloaded = True
                stage = "确认网关就绪"
                self._pipe.send_bytes(b"start")
                ready = await asyncio.to_thread(self._pipe.recv_bytes, 512)
                if ready != b"ready":
                    raise RuntimeError(ready.decode(errors="replace").removeprefix("error:"))
        except TimeoutError as exc:
            raise RuntimeError(f"设备网关启动超时（5 秒），未完成{stage}。") from exc
        except (EOFError, BrokenPipeError) as exc:
            code = self._process.poll()
            detail = f"（退出码 {code}）" if code is not None else ""
            raise RuntimeError(f"设备网关在{stage}前关闭了控制管道{detail}。") from exc
        self.socket = _ListenerAddress(port)
        self.runtime._device_gateway_listener_socket = self.socket
        self.task = asyncio.create_task(self._accept_handoffs())

    async def _serve_core(self, scope, receive, send) -> None:
        address = scope.get("server")
        if address is not None and address[1] == self._private_port:
            is_websocket = scope["type"] == "websocket"
            supplied = [value for name, value in scope["headers"] if name == BRIDGE_HEADER]
            if (is_websocket and scope["path"] == "/v1/media" and len(supplied) == 1
                    and hmac.compare_digest(supplied[0], self._bridge_token)):
                scope[BRIDGE_SCOPE] = True
            elif is_websocket:
                await send({"type": "websocket.close", "code": 1008})
                return
            else:
                await send({"type": "http.response.start", "status": 404, "headers": []})
                await send({"type": "http.response.body", "body": b""})
                return
        await self.app(scope, receive, send)

    async def _accept_handoffs(self) -> None:
        try:
            while True:
                sock, prefix = await asyncio.to_thread(receive_socket, self._pipe)
                try:
                    await serve_accepted_socket(sock, prefix, self.server.config, self.server.server_state)
                except OSError:
                    continue
        except (EOFError, OSError):
            return

    async def _stop(self) -> None:
        dsh = getattr(self.runtime, "dsh", None)
        console = getattr(dsh, "console", None)
        if console is not None:
            console.close_all()
        self.runtime._device_gateway_listener_socket = None
        process = self._process
        if process is not None and process.poll() is None:
            try:
                self._pipe.send_bytes(b"stop")
            except (OSError, EOFError):
                pass
            try:
                await asyncio.to_thread(process.wait, 1.5)
            except subprocess.TimeoutExpired:
                process.kill()
                await asyncio.to_thread(process.wait)
        if self.server is not None:
            self.server.should_exit = True
        tasks = [task for task in (self.task, self._server_task) if task is not None]
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 3)
            except (Exception, asyncio.CancelledError):
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        if self._private_socket is not None:
            self._private_socket.close()
        if self._pipe is not None:
            self._pipe.close()
        self.socket = self.server = self.task = None
        self._process = self._pipe = self._server_task = self._private_socket = self._private_port = None
        self._bridge_token = b""
        self.runtime._device_gateway_port = None
        self.runtime._device_gateway_media_offloaded = False
