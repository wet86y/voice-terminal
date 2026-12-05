from __future__ import annotations

import asyncio
import json
import os
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from voice_terminal.asr.client import AsrWorkerClient, AsrWorkerError
from voice_terminal.asr.probe import probe
from voice_terminal.asr.protocol import AudioChunk, decode_audio_chunk
from voice_terminal.asr.worker import AsrInferenceResult, handle_asr_connection
from voice_terminal.config import load_config


class FakeEngine:
    def __init__(self) -> None:
        # 假引擎模拟已完成启动准备，健康请求只读状态，不再触发 load（加载）。
        self.model_loaded = True
        self.model_loading = False
        self.model_warmed = True
        self.device = self.requested_device = "cpu"
        self._model = SimpleNamespace(tensor_cuda_build=False)
        self.turns: set[str] = set()

    def load(self) -> None:
        self.model_loaded = True

    async def infer(self, turn_id: str, pcm: bytes, is_final: bool) -> AsrInferenceResult:
        self.turns.add(turn_id)
        return AsrInferenceResult("你好" if pcm else "", bool(pcm))

    async def clear_turn(self, turn_id: str) -> None:
        self.turns.discard(turn_id)


class FailingEngine(FakeEngine):
    def __init__(self) -> None:
        super().__init__()
        self.model_loaded = self.model_warmed = False
        self._model = None
        self.load_error = "model load failed"

    def load(self) -> None:
        raise RuntimeError("model load failed")


class AsrWorkerProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        try:
            import websockets  # type: ignore
        except ImportError as exc:  # pragma: no cover - setup dependency
            self.skipTest(str(exc))
        self.engine = FakeEngine()

        async def handler(socket):
            await handle_asr_connection(socket, self.engine)

        self.server = await websockets.serve(handler, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/asr"

    async def asyncTearDown(self) -> None:
        self.server.close()
        await self.server.wait_closed()

    async def test_fast_mode_uses_existing_configure_response_without_offline_model(self) -> None:
        from voice_terminal.audio_enhancements import asr_chunk_size

        self.engine._configuration_lock = asyncio.Lock()
        self.engine.offline = None
        self.engine.chunk_size = (0, 8, 4)
        async def configure(enabled):
            self.engine.chunk_size = asr_chunk_size(enabled)
        self.engine._configure_fast_mode = configure
        client = AsrWorkerClient(self.url)
        try:
            fast = await client.configure_enhancements(asr_fast_mode=True)
            self.assertEqual(fast["chunk_size"], [0, 6, 3])
            self.assertEqual(fast["offline"]["status"], "DISABLED")
            normal = await client.configure_enhancements(asr_fast_mode=False)
            self.assertEqual(normal["chunk_size"], [0, 8, 4])
        finally:
            await client.close()

    async def test_health_waits_for_worker_response_and_never_reaches_callback(self) -> None:
        received: list[dict] = []

        async def on_result(message):
            received.append(message)

        client = AsrWorkerClient(self.url, on_result=on_result)
        await client.connect()
        health = await client.health(timeout_s=1)
        self.assertEqual(health["status"], "READY")
        self.assertTrue(health["model_loaded"])
        self.assertEqual(received, [])

        await client.send_audio(AudioChunk("turn-1", b"\x00\x00"))
        await client.send_audio(AudioChunk("turn-1", b"", is_final=True))
        await asyncio.sleep(0.05)
        self.assertEqual([item["type"] for item in received], ["asr.partial", "asr.final"])
        await client.close()

    async def test_probe_uses_matching_request_id(self) -> None:
        ready, payload = await probe(self.url, timeout_s=1)
        self.assertTrue(ready)
        self.assertEqual(payload["status"], "READY")
        self.assertTrue(payload["model_loaded"])

    async def test_worker_not_ready_response_is_classified(self) -> None:
        import websockets  # type: ignore

        engine = FailingEngine()

        async def handler(socket):
            await handle_asr_connection(socket, engine)

        server = await websockets.serve(handler, "127.0.0.1", 0)
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/asr"
        client = AsrWorkerClient(url)
        await client.connect()
        with self.assertRaises(AsrWorkerError) as raised:
            await client.health(timeout_s=1)
        self.assertEqual(raised.exception.code, "ASR_WORKER_NOT_READY")
        await client.close()
        server.close()
        await server.wait_closed()

    async def test_health_timeout_is_not_reported_as_ready(self) -> None:
        import websockets  # type: ignore

        async def silent(socket):
            await socket.wait_closed()

        server = await websockets.serve(silent, "127.0.0.1", 0)
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/asr"
        client = AsrWorkerClient(url)
        await client.connect()
        with self.assertRaises(AsrWorkerError) as raised:
            await client.health(timeout_s=0.05)
        self.assertEqual(raised.exception.code, "ASR_WORKER_TIMEOUT")
        await client.close()
        server.close()
        await server.wait_closed()

    async def test_health_remote_disconnect_is_classified_and_waiter_cleaned(self) -> None:
        import websockets  # type: ignore

        async def disconnect(socket):
            await socket.recv()
            await socket.close()

        server = await websockets.serve(disconnect, "127.0.0.1", 0)
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/asr"
        client = AsrWorkerClient(url)
        await client.connect()
        with self.assertRaises(AsrWorkerError) as raised:
            await client.health(timeout_s=1)
        self.assertEqual(raised.exception.code, "ASR_WORKER_DISCONNECTED")
        self.assertEqual(client._health_waiters, {})
        self.assertFalse(client.connected)
        await client.close()
        server.close()
        await server.wait_closed()

    async def test_mismatched_health_response_fails_protocol(self) -> None:
        import websockets  # type: ignore

        async def wrong_health(socket):
            raw = await socket.recv()
            request = json.loads(raw)
            await socket.send(json.dumps({
                "type": "health",
                "request_id": uuid.uuid4().hex,
                "status": "READY",
                "model_loaded": True,
            }))
            await asyncio.sleep(0.2)

        server = await websockets.serve(wrong_health, "127.0.0.1", 0)
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/asr"
        client = AsrWorkerClient(url)
        await client.connect()
        with self.assertRaises(AsrWorkerError) as raised:
            await client.health(timeout_s=0.05)
        self.assertEqual(raised.exception.code, "ASR_WORKER_PROTOCOL_ERROR")
        await client.close()
        server.close()
        await server.wait_closed()

    async def test_mismatched_error_response_fails_health_immediately(self) -> None:
        import websockets  # type: ignore

        async def wrong_error(socket):
            await socket.recv()
            await socket.send(json.dumps({
                "type": "error",
                "request_id": uuid.uuid4().hex,
                "code": "ASR_WORKER_NOT_READY",
                "message": "wrong request",
            }))
            await asyncio.sleep(0.2)

        server = await websockets.serve(wrong_error, "127.0.0.1", 0)
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/asr"
        client = AsrWorkerClient(url)
        await client.connect()
        started = asyncio.get_running_loop().time()
        with self.assertRaises(AsrWorkerError) as raised:
            await client.health(timeout_s=1)
        self.assertEqual(raised.exception.code, "ASR_WORKER_PROTOCOL_ERROR")
        self.assertLess(asyncio.get_running_loop().time() - started, 0.5)
        await client.close()
        server.close()
        await server.wait_closed()

    async def test_final_empty_text_is_explicit_ack(self) -> None:
        messages: list[dict] = []
        received = asyncio.Event()  # received（真实结束回执已到达），不依赖固定调度延迟。
        async def on_result(message):
            messages.append(message)
            received.set()

        client = AsrWorkerClient(self.url, on_result=on_result)
        try:
            await client.connect()
            await client.send_audio(AudioChunk("turn-empty", b"", is_final=True))
            await asyncio.wait_for(received.wait(), 1)
            self.assertEqual(messages, [{"type": "asr.final", "turn_id": "turn-empty", "text": ""}])
        finally:
            await client.close()

    async def test_final_reports_audio_backlog_separately_from_model_time(self) -> None:
        """前一音频包阻塞时，结束包报告积压，不能把等待全记成模型执行。"""
        final = asyncio.get_running_loop().create_future()
        async def infer(turn_id, pcm, is_final):
            if not is_final:
                await asyncio.sleep(0.08)
            return AsrInferenceResult("你好", True, {"model_ms": 7.0, "executor_wait_ms": 3.0})
        self.engine.infer = infer
        async def on_result(message):
            if message.get("type") == "asr.final":
                final.set_result(message)
        client = AsrWorkerClient(self.url, on_result=on_result)
        try:
            await client.connect()
            await client.send_audio(AudioChunk("backlog", b"\x00\x00"))
            await client.send_audio(AudioChunk("backlog", b"", is_final=True))
            result = await asyncio.wait_for(final, 1)
            self.assertGreaterEqual(result["latency"]["queue_wait_ms"], 40)
            self.assertEqual(result["latency"]["model_ms"], 7)
            self.assertEqual(result["latency"]["executor_wait_ms"], 3)
        finally:
            await client.close()

    async def test_non_object_message_returns_protocol_error(self) -> None:
        import websockets  # type: ignore

        async with websockets.connect(self.url) as socket:
            await socket.send("[]")
            response = json.loads(await socket.recv())
        self.assertEqual(response["type"], "error")
        self.assertEqual(response["code"], "ASR_PROTOCOL_ERROR")


class AsrWorkerConfigurationTests(unittest.TestCase):
    def test_audio_timestamp_is_optional_and_round_trips(self) -> None:
        for timestamp in (None, 123456789):
            chunk = AudioChunk("turn", b"\x00\x00", sent_at_monotonic_ns=timestamp)
            self.assertEqual(decode_audio_chunk(chunk.to_dict()), chunk)
        for invalid in (True, "123", -1, 0):
            with self.assertRaises(ValueError):
                decode_audio_chunk({**AudioChunk("turn", b"").to_dict(), "sent_at_monotonic_ns": invalid})

    def test_worker_url_can_be_overridden_without_hardcoded_probe_endpoint(self) -> None:
        with patch.dict(os.environ, {"ASR_WORKER_URL": "ws://127.0.0.1:9123/custom"}, clear=False):
            config = load_config(Path("config/default.yaml"))
        self.assertEqual(config.asr.worker_url, "ws://127.0.0.1:9123/custom")


if __name__ == "__main__":
    unittest.main()
