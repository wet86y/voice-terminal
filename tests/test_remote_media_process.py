"""A signed v7 microphone keeps reaching ASR with the entire core suspended."""
from __future__ import annotations

import asyncio
import base64
import json
import multiprocessing
import time
from dataclasses import replace
from urllib.parse import urlencode

import httpx
import psutil
import pytest
import websockets
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tests.test_device_media_endpoint import _LocalCapture, _simulate_native_trust_write, _ssh_public_key
from voice_terminal.asr.source_stream import connect_direct
from voice_terminal.config import AppConfig, PersonaConfig
from voice_terminal.devices.capture_router import SelectableCapturePort
from voice_terminal.devices.media_protocol import PROTOCOL_VERSION, MediaFrame, encode_frame
from voice_terminal.devices.remote_playback import decode_playback_frame
from voice_terminal.devices.trust import device_request_proof_message
from voice_terminal.server.device_gateway import DeviceGateway
from voice_terminal.server.product import ProductSettingsStore
from voice_terminal.server.websocket import SessionRuntime, create_app

DEVICE_ID = "client-media-source"
MEDIA_STREAM = "device-capture-stream"
ASR_STREAM = "asr-source-stream"
TOKEN = "original-controller-token"
PLAYBACK_KEY = "media-source-test-playback"
PCM = b"\x03\x00" * 320


def _run_core(workspace, worker_url: str, public_key: str, pipe) -> None:
    async def run() -> None:
        config = AppConfig(model_dir=workspace / "models", persona=PersonaConfig(directory=workspace / "persona"))
        config = replace(config, asr=replace(config.asr, worker_url=worker_url))
        settings = ProductSettingsStore(path=workspace / "settings.json", config=config)
        runtime = SessionRuntime(config, product_settings=settings, runtime_data_dir=workspace / "runtime")
        route = SelectableCapturePort(_LocalCapture())
        runtime._capture_router = route
        runtime._device_gateway_enabled = False
        runtime._device_gateway_bind_error = None

        class Controller:
            async def start_listening(self):
                await route.start()
                capture = runtime._remote_media_captures.get(DEVICE_ID)
                if capture is not None:
                    capture.set_asr_owner(ASR_STREAM, TOKEN)
                runtime.state.listening = True

            async def stop_listening(self):
                runtime.state.listening = False
                await route.stop()

        runtime.controller = Controller()
        await runtime.controller.start_listening()
        record_progress = runtime.record_remote_playback_progress

        async def record_playback(lease, stream_id, receipt):
            accepted = await record_progress(lease, stream_id, receipt)
            if accepted:
                pipe.send(runtime.remote_playback_snapshot(PLAYBACK_KEY))
            return accepted

        runtime.record_remote_playback_progress = record_playback
        _simulate_native_trust_write(runtime, DEVICE_ID, public_key)
        connection = await runtime.open_remote_device_session(DEVICE_ID, ["audio_stream"])
        lease = await runtime.prepare_interaction_switch(DEVICE_ID, runtime.device_registry.generation)
        gateway = DeviceGateway(create_app(runtime, product_settings=settings), runtime)
        try:
            result = await gateway.set_enabled(True)
            assert result["ready"], result
            pipe.send((runtime._device_gateway_port, gateway._private_port, gateway._process.pid, {
                "protocol_version": PROTOCOL_VERSION, "stream_id": MEDIA_STREAM,
                "connection_generation": connection.connection_generation,
                "executor_generation": connection.executor_generation,
                "interaction_generation": lease.interaction_generation,
            }))
            while True:
                command = await asyncio.to_thread(pipe.recv)
                if command == "stop":
                    break
                if command == "play":
                    assert await runtime.bind_remote_playback_target(PLAYBACK_KEY, lease)
                    assert await runtime._enqueue_player_audio(PLAYBACK_KEY, 16_000, PCM)
                if command == "read":
                    frame = await asyncio.wait_for(route.read_frame(), 2)
                    pipe.send((frame.pcm, frame.processing_identity, frame.captured_at))
        finally:
            await gateway.set_enabled(False)
            await runtime.device_remote_sessions.close_all()
            pipe.close()

    asyncio.run(run())


async def _signed_headers(port, key, payload):
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
        response = await client.post("/v1/challenge", json={
            "protocol_version": 1, "device_id": DEVICE_ID, "method": "GET", "path": "/v1/media",
        })
    response.raise_for_status()
    challenge = response.json()
    timestamp = time.time_ns() // 1_000_000
    proof = device_request_proof_message(
        method="GET", path="/v1/media", device_id=DEVICE_ID, core_session_id=challenge["core_session_id"],
        challenge=challenge["challenge"], timestamp_ms=timestamp, payload=payload,
    )
    return challenge["core_session_id"], {
        "x-voice-terminal-device-id": DEVICE_ID,
        "x-voice-terminal-core-session-id": challenge["core_session_id"],
        "x-voice-terminal-challenge": challenge["challenge"],
        "x-voice-terminal-timestamp-ms": str(timestamp),
        "x-voice-terminal-signature": base64.b64encode(key.sign(proof)).decode(),
    }


def test_remote_media_reaches_source_worker_during_complete_core_pause(tmp_path, monkeypatch):
    monkeypatch.delenv("VOICE_APP_ORIGIN", raising=False)

    async def scenario() -> None:
        records = asyncio.Queue()

        async def worker(socket):
            async for message in socket:
                records.put_nowait((time.perf_counter(), json.loads(message)))

        key = Ed25519PrivateKey.generate()
        context = multiprocessing.get_context("spawn")
        parent_pipe, child_pipe = context.Pipe()
        async with websockets.serve(worker, "127.0.0.1", 0) as worker_listener:
            worker_port = worker_listener.sockets[0].getsockname()[1]
            process = context.Process(target=_run_core, args=(
                tmp_path, f"ws://127.0.0.1:{worker_port}/asr", _ssh_public_key(key), child_pipe,
            ))
            process.start()
            child_pipe.close()
            core = psutil.Process(process.pid)
            suspended = False
            try:
                async with asyncio.timeout(12):
                    public_port, private_port, gateway_pid, payload = await asyncio.to_thread(parent_pipe.recv)
                assert gateway_pid != core.pid
                assert any(row.status == psutil.CONN_LISTEN and row.laddr.port == public_port
                           for row in psutil.Process(gateway_pid).net_connections(kind="tcp"))
                core_session, headers = await _signed_headers(public_port, key, payload)
                query = urlencode(payload)
                with pytest.raises(websockets.InvalidHandshake):
                    await connect_direct(f"ws://127.0.0.1:{private_port}/v1/media?{query}", headers=headers)
                address = f"ws://127.0.0.1:{public_port}/v1/media?{query}"
                async with connect_direct(address, headers=headers) as device:
                    async with asyncio.timeout(4):
                        clock = json.loads(await device.recv())
                        assert clock["type"] == "clock.sync.request"
                        device_time = time.perf_counter_ns() // 1000
                        await device.send(json.dumps({
                            "type": "clock.sync.response", "protocol_version": PROTOCOL_VERSION,
                            "sync_id": clock["sync_id"], "device_receive_us": device_time,
                            "device_send_us": device_time,
                        }))
                        ready = json.loads(await device.recv())
                        assert ready["type"] == "media.ready" and ready["capture_active"] is True

                    identity = {name: payload[name] for name in (
                        "connection_generation", "executor_generation", "interaction_generation",
                    )}

                    async def send_audio(sequence: int) -> None:
                        await device.send(encode_frame(MediaFrame(
                            stream_id=MEDIA_STREAM, device_id=DEVICE_ID, core_session_id=core_session,
                            sequence=sequence, start_sample=320 * sequence, sample_count=320,
                            device_time_us=time.perf_counter_ns() // 1000, payload=PCM, **identity,
                        )))

                    await send_audio(0)
                    _, started = await asyncio.wait_for(records.get(), 3)
                    assert started == {"type": "stream.start", "stream_id": ASR_STREAM,
                                       "token": TOKEN, "origin_sample": 0}
                    _, first = await asyncio.wait_for(records.get(), 2)
                    assert first["start_sample"] == 0

                    core.suspend()
                    suspended = True
                    paused_at = time.perf_counter()
                    for seq in range(1, 46):
                        await asyncio.sleep(max(0.0, paused_at + (seq - 1) * 0.02 - time.perf_counter()))
                        await send_audio(seq)
                    await device.send(json.dumps({
                        "type": "media.ping", "protocol_version": PROTOCOL_VERSION, "sequence": 900,
                    }))
                    async with asyncio.timeout(0.35):
                        pong = json.loads(await device.recv())
                        assert pong["type"] == "media.pong" and pong["sequence"] == 900
                        during_pause = [await records.get() for _ in range(45)]
                    await asyncio.sleep(max(0.0, paused_at + 0.90 - time.perf_counter()))
                    resumed_at = time.perf_counter()
                    core.resume()
                    suspended = False
                    assert all(paused_at <= arrived < resumed_at for arrived, _ in during_pause)
                    assert [row["start_sample"] for _, row in during_pause] == [320 * n for n in range(1, 46)]
                    assert all(row["type"] == "stream.audio" and row["stream_id"] == ASR_STREAM
                               and row["token"] == TOKEN and base64.b64decode(row["pcm_base64"]) == PCM
                               for _, row in during_pause)

                    parent_pipe.send("read")
                    async with asyncio.timeout(3):
                        pcm, frame_identity, captured_at = await asyncio.to_thread(parent_pipe.recv)
                    assert pcm == PCM and frame_identity == (DEVICE_ID, *identity.values(), MEDIA_STREAM)
                    assert captured_at > 0

                    parent_pipe.send("play")
                    frame = decode_playback_frame(await asyncio.wait_for(device.recv(), 3))
                    assert frame.playback_key == PLAYBACK_KEY and frame.payload == PCM
                    await device.send(json.dumps({
                        "type": "playback.accepted", "protocol_version": PROTOCOL_VERSION, **identity,
                        "device_id": DEVICE_ID, "delivery_device_id": DEVICE_ID, "core_session_id": core_session,
                        "stream_id": MEDIA_STREAM, "sequence": frame.sequence,
                    }))
                    timestamp = time.perf_counter_ns() // 1000
                    await device.send(json.dumps({
                        "type": "playback.progress", "protocol_version": PROTOCOL_VERSION, **identity,
                        "device_id": DEVICE_ID, "delivery_device_id": DEVICE_ID, "core_session_id": core_session,
                        "stream_id": MEDIA_STREAM, "playback_key": PLAYBACK_KEY, "receipt_sequence": 1,
                        "sequence": frame.sequence, "enqueued_ms": 20, "played_ms": 20, "buffered_ms": 0,
                        "output_estimated_ms": 20, "started": True, "input_finished": False,
                        "device_time_us": timestamp, "precision": "device_time",
                        "samples": {
                            "playback_key": PLAYBACK_KEY, "source_sample_rate": 16_000, "accepted_samples": 320,
                            "played_samples": 320, "rendered_frames": 320, "output_frames": 320,
                            "output_sample_rate": 16_000, "output_generation": 1, "input_finished": False,
                            "output_complete": False, "device_time_us": timestamp, "terminal_reason": None,
                        },
                    }))
                    async with asyncio.timeout(2):
                        receipt = await asyncio.to_thread(parent_pipe.recv)
                    assert receipt["played_ms"] == 20 and receipt["host_output_time"] > 0
            finally:
                if suspended:
                    core.resume()
                try:
                    parent_pipe.send("stop")
                except (OSError, EOFError):
                    pass
                await asyncio.to_thread(process.join, 5)
                if process.is_alive():
                    process.terminate()
                    await asyncio.to_thread(process.join)
                parent_pipe.close()
            assert process.exitcode == 0
            process.close()

    asyncio.run(scenario())
