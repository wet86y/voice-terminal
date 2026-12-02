"""Device gateway listener and one-time accepted-socket dispatch."""
from __future__ import annotations

import asyncio
import logging
import os
import socket
from multiprocessing.reduction import recv_handle, send_handle
from urllib.parse import unquote_to_bytes

import uvicorn
from uvicorn.server import ServerState

from ..application.managed import report_endpoint
from ..application.ports import bind_loopback, endpoint_url
from .media_source import MEDIA_MESSAGE_LIMIT, MediaSourceBridge

logger = logging.getLogger(__name__)

_REQUEST_LINE_LIMIT = 16_384
_DISPATCH_LIMIT = 64


async def serve_accepted_socket(
    sock: socket.socket, prefix: bytes, config: uvicorn.Config, state: ServerState,
) -> None:
    class PrefetchedHTTP(config.http_protocol_class):
        def connection_made(self, transport):
            super().connection_made(transport)
            self.data_received(prefix)

    try:
        sock.setblocking(False)
        await asyncio.get_running_loop().connect_accepted_socket(
            lambda: PrefetchedHTTP(config, state, {}), sock,
        )
    except BaseException:
        sock.close()
        raise


def _send_socket(pipe, sock: socket.socket, prefix: bytes, core_pid: int) -> None:
    try:
        if os.name == "nt":
            pipe.send_bytes(sock.share(core_pid))
            pipe.send_bytes(prefix)
        else:
            pipe.send_bytes(prefix)
            send_handle(pipe, sock.fileno(), core_pid)
    finally:
        sock.close()


def receive_socket(pipe) -> tuple[socket.socket, bytes]:
    if os.name == "nt":
        share = pipe.recv_bytes(_REQUEST_LINE_LIMIT)
        prefix = pipe.recv_bytes(_REQUEST_LINE_LIMIT)
        return socket.fromshare(share), prefix
    prefix = pipe.recv_bytes(_REQUEST_LINE_LIMIT)
    return socket.socket(fileno=recv_handle(pipe)), prefix


async def _request_start(sock: socket.socket) -> tuple[bool, bytes]:
    loop = asyncio.get_running_loop()
    prefix = bytearray()
    async with asyncio.timeout(5):
        while b"\n" not in prefix:
            if len(prefix) == _REQUEST_LINE_LIMIT:
                return False, bytes(prefix)
            chunk = await loop.sock_recv(sock, min(4096, _REQUEST_LINE_LIMIT - len(prefix)))
            if not chunk:
                return False, b""
            prefix.extend(chunk)
    fields = prefix.partition(b"\n")[0].split(b" ")
    if len(fields) >= 2 and fields[0] == b"GET":
        path = fields[1].split(b"?", 1)[0]
        if unquote_to_bytes(path) == b"/v1/media":
            return True, bytes(prefix)
    return False, bytes(prefix)


async def _run_gateway(port: int, core_port: int, token: str, core_pid: int, origin: float, pipe) -> None:
    listener, port = bind_loopback(port)
    receiver = MediaSourceBridge(core_port, token, origin)
    config = uvicorn.Config(
        receiver, interface="asgi3", lifespan="off", log_config=None, access_log=False,
        ws_max_size=MEDIA_MESSAGE_LIMIT, host="127.0.0.1", port=port,
    )
    config.load()
    state = ServerState()
    loop = asyncio.get_running_loop()
    transfers: asyncio.Queue[tuple[socket.socket, bytes]] = asyncio.Queue(_DISPATCH_LIMIT)
    clients: set[asyncio.Task] = set()

    async def dispatch(sock: socket.socket) -> None:
        try:
            media, prefix = await _request_start(sock)
            if not prefix:
                return
            if media:
                await serve_accepted_socket(sock, prefix, config, state)
            else:
                transfers.put_nowait((sock, prefix))
            sock = None
        except (OSError, TimeoutError, asyncio.QueueFull):
            pass
        finally:
            if sock is not None:
                sock.close()

    async def accept() -> None:
        while True:
            sock, _ = await loop.sock_accept(listener)
            if len(clients) >= _DISPATCH_LIMIT:
                sock.close()
                continue
            task = asyncio.create_task(dispatch(sock))
            clients.add(task)
            task.add_done_callback(clients.discard)

    async def hand_off() -> None:
        while True:
            sock, prefix = await transfers.get()
            await asyncio.to_thread(_send_socket, pipe, sock, prefix, core_pid)

    tasks = []
    try:
        pipe.send_bytes(str(port).encode())
        if await asyncio.to_thread(pipe.recv_bytes, 64) != b"start":
            return
        # This process created the bound socket and owns the TCP listener.
        await asyncio.to_thread(report_endpoint, "gateway", endpoint_url("gateway", port))
        pipe.send_bytes(b"ready")
        tasks = [
            asyncio.create_task(accept()),
            asyncio.create_task(hand_off()),
            asyncio.create_task(asyncio.to_thread(pipe.recv_bytes, 64)),
        ]
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        pending = (*tasks, *clients, *state.tasks)
        for task in pending:
            task.cancel()
        for protocol in tuple(state.connections):
            protocol.shutdown()
        await asyncio.gather(*pending, return_exceptions=True)
        listener.close()
        while not transfers.empty():
            sock, _ = transfers.get_nowait()
            sock.close()


def run_gateway_process(port: int, core_port: int, token: str, core_pid: int, origin: float, pipe) -> None:
    try:
        if os.name == "nt":
            # Keep undecided sockets off a child's IOCP before another
            # process adopts them into its own Proactor event loop.
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
        asyncio.run(_run_gateway(port, core_port, token, core_pid, origin, pipe))
    except EOFError:
        pass
    except Exception as exc:
        logger.exception("device.gateway_process_failed")
        try:
            pipe.send_bytes(("error:" + str(exc)[:240]).encode())
        except (OSError, EOFError):
            pass
    finally:
        pipe.close()
