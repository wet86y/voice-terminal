"""SSH 回环媒体 WebSocket（签名媒体套接字）时钟、PCM 下行及客户端 TTS 直放回归。"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from voice_terminal.config import AppConfig, PersonaConfig
from voice_terminal.audio.player import PcmPlayer
from voice_terminal.devices.capture_router import SelectableCapturePort
from voice_terminal.devices.client_tts import RemoteClientTtsSession
from voice_terminal.devices.media_protocol import (
    PROTOCOL_VERSION, MediaFrame, MediaProtocolError, create_tts_control, encode_frame,
)
from voice_terminal.devices.opus_codec import OpusDecoder, OpusEncoder, find_opus_library
from voice_terminal.devices.remote_playback import RemotePlaybackOutbox, decode_playback_frame
from voice_terminal.devices.trust import (
    DeviceRequestAuthenticator,
    DeviceTrustStore,
    device_request_proof_message,
)
from voice_terminal.model_registry.service import ModelRegistryService
from voice_terminal.server.product import ProductSettingsStore
from voice_terminal.server.http_api import _device_media_playback_acceptance
from voice_terminal.server.websocket import SessionRuntime, create_app


class _Vault:
    """_Vault（产品 API 测试使用的空凭据库）。"""

    @property
    def available(self) -> bool:
        return True

    @property
    def diagnostic(self) -> str | None:
        return None


def test_media_endpoint_releases_cancelled_frame_without_claiming_playback() -> None:
    lease = SimpleNamespace(
        device_id="client-media", connection_generation=2,
        executor_generation=3, interaction_generation=4,
    )
    message = {
        "type": "playback.cancelled", "protocol_version": PROTOCOL_VERSION,
        "device_id": "client-media", "delivery_device_id": "client-media",
        "core_session_id": "core-media", "connection_generation": 2,
        "executor_generation": 3, "interaction_generation": 4,
        "stream_id": "stream-media", "sequence": 7,
        "reason": "stopped",
        "fields": {"sequence": "停止后丢弃的帧序号"},
    }
    for annotation in ({"sequence": "停止后丢弃的帧序号"}, None, "文档不参与接纳"):
        if annotation is None:
            message.pop("fields", None)
        else:
            message["fields"] = annotation
        assert _device_media_playback_acceptance(
            message, lease=lease, core_session_id="core-media", stream_id="stream-media",
        ) == (7, "stopped")

    def get(self, _reference: str) -> str | None:
        return None

    def put(self, _reference: str, _secret: str) -> None:
        return None

    def delete(self, _reference: str) -> None:
        return None


class _LocalCapture:
    """_LocalCapture（最小本机采集替身）：仅验证切换停启顺序。"""

    def __init__(self) -> None:
        self.running = False  # running（本机采集端口状态）。
        self.diagnostics: dict = {}  # diagnostics（本机采集诊断快照）。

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


def _ssh_public_key(private_key: Ed25519PrivateKey) -> str:
    raw = private_key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw,
    )
    algorithm = b"ssh-ed25519"
    blob = struct.pack(">I", len(algorithm)) + algorithm + struct.pack(">I", len(raw)) + raw
    return f"ssh-ed25519 {base64.b64encode(blob).decode('ascii')} media-test"


def _simulate_native_trust_write(runtime: SessionRuntime, device_id: str, public_key: str) -> None:
    """_simulate_native_trust_write（隔离测试中模拟原生层唯一信任写入者）。"""
    data_dir = runtime._runtime_data_dir
    assert data_dir is not None
    DeviceTrustStore(data_dir).approve(device_id, public_key)
    trust_view = DeviceTrustStore(data_dir, read_only=True)
    runtime.device_trust_store = trust_view
    runtime.device_request_authenticator = DeviceRequestAuthenticator(
        trust_view, core_session_id=runtime.core_session_id,
    )


async def _signed_gateway_post(app, private_key, device_id: str, path: str, payload: dict):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=app.state.test_gateway_origin) as client:
        challenge_response = await client.post("/v1/challenge", json={
            "protocol_version": 1, "device_id": device_id, "method": "POST", "path": path,
        })
        challenge = challenge_response.json()
        timestamp_ms = time.time_ns() // 1_000_000
        proof = device_request_proof_message(
            method="POST", path=path, device_id=device_id,
            core_session_id=challenge["core_session_id"], challenge=challenge["challenge"],
            timestamp_ms=timestamp_ms, payload=payload,
        )
        headers = {
            "x-voice-terminal-device-id": device_id,
            "x-voice-terminal-core-session-id": challenge["core_session_id"],
            "x-voice-terminal-challenge": challenge["challenge"],
            "x-voice-terminal-timestamp-ms": str(timestamp_ms),
            "x-voice-terminal-signature": base64.b64encode(private_key.sign(proof)).decode("ascii"),
        }
        response = await client.post(path, json=payload, headers=headers)
        return response


@pytest.mark.parametrize("downlink_codec", ["pcm", "opus"])
@pytest.mark.parametrize("client_tts_direct", [False, True])
def test_signed_media_websocket_maps_device_clock_and_output_eof(
    tmp_path: Path, caplog, monkeypatch, downlink_codec: str, client_tts_direct: bool,
) -> None:
    async def scenario() -> None:
        from voice_terminal.server import http_api as server_http_api

        caplog.set_level(logging.INFO, logger="voice_terminal.server.http_api")
        host_clock = [100.0]

        def monotonic_clock() -> float:
            host_clock[0] += 0.01
            return host_clock[0]

        monkeypatch.setattr(
            server_http_api, "time",
            SimpleNamespace(monotonic=monotonic_clock, monotonic_ns=time.monotonic_ns, time=time.time),
        )
        clock_instances = []
        original_clock_sync = server_http_api.MediaClockSync

        class ClockSync(original_clock_sync):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                clock_instances.append(self)

        monkeypatch.setattr(server_http_api, "MediaClockSync", ClockSync)
        # 媒体时钟独立于系统时钟注入，测试使用可重放的确定性时钟。
        monkeypatch.setattr(server_http_api, "media_clock", monotonic_clock)
        config = AppConfig(
            model_dir=tmp_path / "models",
            persona=PersonaConfig(directory=tmp_path / "config" / "persona"),
        )
        settings = ProductSettingsStore(path=tmp_path / "config" / "product-settings.json", config=config)
        runtime = SessionRuntime(config, product_settings=settings, runtime_data_dir=tmp_path / ".local")
        from tests.device_gateway_support import configure_test_gateway
        gateway_port = configure_test_gateway(runtime)
        async def keep_test_tts_state() -> bool:
            return True
        runtime.refresh_client_tts_service = keep_test_tts_state
        model_registry = ModelRegistryService(
            config=config, registry_path=tmp_path / "config" / "model-registry.json", vault=_Vault(),
        )
        with patch.dict(os.environ, {"VOICE_WEB_ORIGINS": "http://127.0.0.1:9123"}):
            app = create_app(runtime, model_registry=model_registry, product_settings=settings)
            app.state.test_gateway_origin = f"http://127.0.0.1:{gateway_port}"

        accepted_pcm: list[bytes] = []
        priority_stops = []
        playback_progress: list[dict] = []
        client_tts_progress: list[tuple[str, dict]] = []
        runtime.audio_meter = type("Meter", (), {
            "feed": lambda _self, _direction, pcm, _rate, _channels: accepted_pcm.append(pcm),
        })()
        capture_route = SelectableCapturePort(_LocalCapture())
        runtime._capture_router = capture_route
        await capture_route.start()

        class _ListeningController:
            async def stop_listening(self) -> None:
                runtime.state.listening = False
                await capture_route.stop()

            async def start_listening(self) -> None:
                await capture_route.start()
                runtime.state.listening = True

        runtime.controller = _ListeningController()
        runtime.state.listening = True
        record_playback_progress = runtime.record_remote_playback_progress

        async def record_progress(lease, stream_id: str, receipt: dict) -> bool:
            playback_progress.append(dict(receipt))
            return await record_playback_progress(lease, stream_id, receipt)

        runtime.record_remote_playback_progress = record_progress
        record_client_tts_progress = runtime.record_client_tts_output_progress

        async def record_client_progress(lease, stream_id: str, playback_key: str, receipt: dict) -> bool:
            client_tts_progress.append((playback_key, dict(receipt)))
            return await record_client_tts_progress(lease, stream_id, playback_key, receipt)

        runtime.record_client_tts_output_progress = record_client_progress

        player = PcmPlayer(sample_rate=16_000, channels=1, output_device=None)
        player.configure_remote_output(
            enqueue=runtime._enqueue_player_audio,
            is_bound=runtime.remote_playback_is_bound,
            progress=runtime.remote_playback_snapshot,
            buffered_ms=runtime.remote_playback_buffered_ms,
            wait_until_complete=runtime.wait_remote_playback_output,
            finish_stream=runtime.finish_remote_playback,
            transactions=runtime.remote_playback_transactions,
        )
        runtime.player = player
        player.allow("speech-media-1")

        private_key = Ed25519PrivateKey.generate()
        _simulate_native_trust_write(runtime, "client-media", _ssh_public_key(private_key))
        connection = await runtime.open_remote_device_session(
            "client-media", ["audio_stream", "client_tts"] if client_tts_direct else ["audio_stream"],
        )
        prepare = await _signed_gateway_post(app, private_key, "client-media", "/v1/interaction/prepare", {
            "protocol_version": 1, "connection_generation": connection.connection_generation,
        })
        assert prepare.status_code == 200
        prepared = prepare.json()
        assert prepared["result"] == "pending_media"
        lease_generation = prepared["interaction_generation"]

        downlink_pre_skip = 0
        if downlink_codec == "opus":
            library = find_opus_library()
            if library is None:
                pytest.skip("固定 libopus 运行库未准备")
            with OpusEncoder(48_000, 64_000, library_path=library) as encoder:
                downlink_pre_skip = encoder.lookahead_samples

        handshake = {
            "protocol_version": PROTOCOL_VERSION,
            "stream_id": "stream-media-1",
            "connection_generation": connection.connection_generation,
            "executor_generation": connection.executor_generation,
            "interaction_generation": lease_generation,
            "uplink_codec": "pcm",
            "downlink_codec": downlink_codec,
            "encoder_pre_skip_samples": 0,
            "downlink_encoder_pre_skip_samples": downlink_pre_skip,
        }
        challenge_transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=challenge_transport,
                                     base_url=app.state.test_gateway_origin) as client:
            challenge_response = await client.post("/v1/challenge", json={
                "protocol_version": 1,
                "device_id": "client-media",
                "method": "GET",
                "path": "/v1/media",
            })
        assert challenge_response.status_code == 200
        challenge = challenge_response.json()
        timestamp_ms = time.time_ns() // 1_000_000
        proof = device_request_proof_message(
            method="GET", path="/v1/media", device_id="client-media",
            core_session_id=challenge["core_session_id"], challenge=challenge["challenge"],
            timestamp_ms=timestamp_ms, payload=handshake,
        )
        headers = [
            (b"host", f"127.0.0.1:{gateway_port}".encode()),
            (b"x-voice-terminal-device-id", b"client-media"),
            (b"x-voice-terminal-core-session-id", challenge["core_session_id"].encode("ascii")),
            (b"x-voice-terminal-challenge", challenge["challenge"].encode("ascii")),
            (b"x-voice-terminal-timestamp-ms", str(timestamp_ms).encode("ascii")),
            (b"x-voice-terminal-signature", base64.b64encode(private_key.sign(proof))),
        ]
        query = (
            f"protocol_version={PROTOCOL_VERSION}&stream_id=stream-media-1"
            f"&connection_generation={connection.connection_generation}"
            f"&executor_generation={connection.executor_generation}"
            f"&interaction_generation={lease_generation}"
            f"&uplink_codec=pcm&downlink_codec={downlink_codec}&encoder_pre_skip_samples=0"
            f"&downlink_encoder_pre_skip_samples={downlink_pre_skip}"
        ).encode("ascii")
        frame_pcm = b"\x01\x00" * 320
        frame = MediaFrame(
            stream_id="stream-media-1", sequence=0, start_sample=0, sample_count=320,
            device_time_us=1_060_000, payload=frame_pcm, device_id="client-media",
            core_session_id=runtime.core_session_id,
            connection_generation=connection.connection_generation,
            executor_generation=connection.executor_generation,
            interaction_generation=lease_generation,
        )
        incoming: asyncio.Queue[dict] = asyncio.Queue()
        await incoming.put({"type": "websocket.connect"})
        sent: list[dict] = []
        sent_binary: list[bytes] = []
        acknowledged_samples = 0
        receipt_sequence = 0
        playback_task: asyncio.Task | None = None
        last_playback_frame = None
        output_done = asyncio.Event()
        host_pcm = b"\x01\x00" * 1609  # 非整帧尾部也必须先传完，再进入 EOF。
        decoded_samples = 0
        decoder = OpusDecoder(48_000) if downlink_codec == "opus" and not client_tts_direct else None

        async def receive():
            return await incoming.get()

        async def send(message: dict) -> None:
            nonlocal acknowledged_samples, receipt_sequence, last_playback_frame, decoded_samples
            sent.append(message)
            if message.get("type") == "websocket.send" and isinstance(message.get("bytes"), bytes):
                sent_binary.append(message["bytes"])
                playback_frame = decode_playback_frame(message["bytes"])
                last_playback_frame = playback_frame
                if decoder is not None:
                    decoded_samples += len(decoder.decode(playback_frame.payload)) // 2
                acknowledged_samples += playback_frame.sample_count
                receipt_sequence += 1
                enqueued_ms = acknowledged_samples * 1_000 // playback_frame.sample_rate
                await incoming.put({"type": "websocket.receive", "text": json.dumps({
                    "type": "playback.accepted", "protocol_version": PROTOCOL_VERSION,
                    "device_id": "client-media", "delivery_device_id": "client-media",
                    "core_session_id": runtime.core_session_id,
                    "connection_generation": connection.connection_generation,
                    "executor_generation": connection.executor_generation,
                    "interaction_generation": lease_generation,
                    "stream_id": "stream-media-1", "sequence": playback_frame.sequence,
                    "fields": {"sequence": "已加入本机播放队列的帧序号"},
                })})
                await incoming.put({"type": "websocket.receive", "text": json.dumps({
                    "type": "playback.buffer", "next_sequence": playback_frame.sequence + 1,
                    "buffered_ms": 0, "paused": False,
                })})
                await incoming.put({"type": "websocket.receive", "text": json.dumps({
                    "type": "playback.progress", "protocol_version": PROTOCOL_VERSION,
                    "device_id": "client-media", "delivery_device_id": "client-media",
                    "core_session_id": runtime.core_session_id,
                    "connection_generation": connection.connection_generation,
                    "executor_generation": connection.executor_generation,
                    "interaction_generation": lease_generation,
                    "stream_id": "stream-media-1", "playback_key": playback_frame.playback_key,
                    "receipt_sequence": receipt_sequence, "sequence": playback_frame.sequence,
                    "enqueued_ms": enqueued_ms, "played_ms": enqueued_ms, "buffered_ms": 0,
                    "output_estimated_ms": enqueued_ms, "started": True,
                    "input_finished": False,
                    "device_time_us": 1_100_000 + receipt_sequence * 20_000, "precision": "device_time",
                    "samples": {"playback_key": playback_frame.playback_key,
                        "source_sample_rate": playback_frame.sample_rate,
                        "accepted_samples": acknowledged_samples, "played_samples": acknowledged_samples,
                        "rendered_frames": acknowledged_samples, "output_frames": acknowledged_samples,
                        "output_sample_rate": playback_frame.sample_rate, "output_generation": 1,
                        "input_finished": False, "output_complete": False,
                        "device_time_us": 1_100_000 + receipt_sequence * 20_000, "terminal_reason": None},
                    "fields": {"played_ms": "设备已提交输出的时长"},
                })})
                return
            if message.get("type") != "websocket.send":
                return
            text = message.get("text")
            if not isinstance(text, str):
                return
            body = json.loads(text)
            if body.get("type") == "clock.sync.request":
                sample_index = sum(
                    1 for item in sent if item.get("type") == "websocket.send"
                    and isinstance(item.get("text"), str)
                    and json.loads(item["text"]).get("type") == "clock.sync.request"
                )
                device_receive_us = 1_000_000 + sample_index * 10_000
                await incoming.put({"type": "websocket.receive", "text": json.dumps({
                    "type": "clock.sync.response", "protocol_version": PROTOCOL_VERSION,
                    "sync_id": body["sync_id"],
                    "device_receive_us": device_receive_us,
                    "device_send_us": device_receive_us + ((100_000 if downlink_codec == "pcm" else -1_000)
                                                           if sample_index == 1 else 0),
                })})
                await asyncio.sleep(0)
            elif body.get("type") == "media.ready":
                nonlocal playback_task
                # A ready stop must be written before an already-due clock
                # probe, even when its Queue.get task has not run yet.
                clock_instances[-1].next_request_at = 0.0
                priority_stops.append(runtime._remote_playback_outboxes["client-media"].controls
                    .request_stop_and_snapshot("priority-only", fade_ms=120))
                if not client_tts_direct:
                    async def drive_host_tts() -> None:
                        await player.enqueue_async("speech-media-1", host_pcm[:2048])
                        await player.enqueue_async("speech-media-1", host_pcm[2048:])
                        await player.finish_stream_async("speech-media-1")
                        await player.wait_until_output_complete(timeout_seconds=2.0)
                        output_done.set()
                        assert player.progress("speech-media-1")["output_estimated_ms"] == 100
                        await incoming.put({"type": "websocket.disconnect", "code": 1000})
                    playback_task = asyncio.create_task(drive_host_tts())
                    await incoming.put({"type": "websocket.receive", "bytes": encode_frame(frame)})
                    return
                active = runtime.active_remote_client_tts_outbox()
                assert active is not None
                lease, tts_outbox = active
                session = RemoteClientTtsSession(
                    runtime=runtime, lease=lease, outbox=tts_outbox,
                    playback_key="speech-media-1", model="speech-2.8-hd", voice_id="voice-a",
                    sample_rate=16_000, emotion="calm", credential="media-endpoint-test-key",
                )

                async def drive_client_tts() -> None:
                    await session.start()
                    await session.send_text("你好。")
                    await session.flush()
                    output = await session.wait_until_output_complete()
                    assert output["played_samples"] == 1_600
                    assert session.alignment_events[0]["value"] == {"text": "汉" * 600}
                    assert player.progress("speech-media-1")["output_estimated_ms"] == 100
                    assert player.has_started("speech-media-1")
                    await session.close()

                playback_task = asyncio.create_task(drive_client_tts())
                await incoming.put({"type": "websocket.receive", "bytes": encode_frame(frame)})
            elif body.get("type") == "media.playback.command":
                assert body["operation"] == "stop" and body["playback_key"] == "priority-only"
                assert body["fade_ms"] == 120
                await incoming.put({"type": "websocket.receive", "text": json.dumps({
                    **{key: item for key, item in body.items()
                       if key not in {"successor_playback_key", "fade_ms"}},
                    "type": "media.playback.result", "outcome": "applied",
                    "samples": {"playback_key": "priority-only", "source_sample_rate": 16_000,
                        "accepted_samples": 0, "played_samples": 0, "rendered_frames": 0,
                        "output_frames": 0, "output_sample_rate": 16_000, "output_generation": 1,
                        "input_finished": False, "output_complete": False,
                        "device_time_us": 1_100_000, "terminal_reason": "stopped"},
                    "snapshot": {"playback_key": "priority-only", "enqueued_ms": 0, "played_ms": 0,
                        "buffered_ms": 0, "output_estimated_ms": 0, "started": False,
                        "device_time_us": 1_100_000, "precision": "device_time"},
                })})
            elif body.get("type") == "media.playback.finish":
                assert not client_tts_direct and last_playback_frame is not None
                assert not output_done.is_set(), "EOF 到达前的空缓冲不能被判成完整输出"
                assert body["end_sample"] == acknowledged_samples
                assert body["sample_rate"] == last_playback_frame.sample_rate
                assert body["playback_key"] == last_playback_frame.playback_key == "speech-media-1"
                assert body["device_id"] == body["delivery_device_id"] == "client-media"
                assert body["stream_id"] == "stream-media-1"
                assert "fields" not in body
                receipt_sequence += 1
                enqueued_ms = acknowledged_samples * 1_000 // body["sample_rate"]
                await incoming.put({"type": "websocket.receive", "text": json.dumps({
                    "type": "playback.progress", "protocol_version": PROTOCOL_VERSION,
                    "device_id": "client-media", "delivery_device_id": "client-media",
                    "core_session_id": runtime.core_session_id,
                    "connection_generation": connection.connection_generation,
                    "executor_generation": connection.executor_generation,
                    "interaction_generation": lease_generation,
                    "stream_id": "stream-media-1", "playback_key": body["playback_key"],
                    "receipt_sequence": receipt_sequence, "sequence": last_playback_frame.sequence,
                    "enqueued_ms": enqueued_ms, "played_ms": enqueued_ms, "buffered_ms": 0,
                    "output_estimated_ms": enqueued_ms, "started": True, "input_finished": True,
                    "device_time_us": 1_100_000 + receipt_sequence * 20_000, "precision": "device_time",
                    "samples": {"playback_key": body["playback_key"], "source_sample_rate": body["sample_rate"],
                        "accepted_samples": acknowledged_samples, "played_samples": acknowledged_samples,
                        "rendered_frames": acknowledged_samples, "output_frames": acknowledged_samples,
                        "output_sample_rate": body["sample_rate"], "output_generation": 1,
                        "input_finished": True, "output_complete": True,
                        "device_time_us": 1_100_000 + receipt_sequence * 20_000, "terminal_reason": "completed"},
                    "fields": {"input_finished": "原生转换器已完成本轮输入"},
                })})
            elif body.get("type") == "media.tts.authorize":
                receipt = create_tts_control("media.tts.authorization_accepted", {
                    "device_id": "client-media", "core_session_id": runtime.core_session_id,
                    "connection_generation": connection.connection_generation,
                    "executor_generation": connection.executor_generation,
                    "interaction_generation": lease_generation, "stream_id": "stream-media-1",
                }, authorization_id=body["authorization_id"], playback_key=body["playback_key"])
                await incoming.put({"type": "websocket.receive", "text": json.dumps(receipt)})
            elif body.get("type") == "media.tts.request":
                identity = {
                    "device_id": "client-media", "core_session_id": runtime.core_session_id,
                    "connection_generation": connection.connection_generation,
                    "executor_generation": connection.executor_generation,
                    "interaction_generation": lease_generation, "stream_id": "stream-media-1",
                }
                authorization_id = body["authorization_id"]
                playback_key = body["playback_key"]
                request_id = body["request_id"]
                segment_index = body["segment_index"]

                async def client_receipt(kind: str, **extra) -> None:
                    value = create_tts_control(kind, identity, authorization_id=authorization_id,
                                                playback_key=playback_key, request_id=request_id,
                                                segment_index=segment_index, **extra)
                    await incoming.put({"type": "websocket.receive", "text": json.dumps(value)})

                await client_receipt("media.tts.accepted", accepted=True)
                await client_receipt("media.tts.started")
                # A real native sender caps compact UTF8, not ASCII escape
                # expansion. Deliver the raw wire message through the signed
                # media endpoint rather than pre-validating it in the test peer.
                alignment = create_tts_control("media.tts.alignment", identity,
                    authorization_id=authorization_id, playback_key=playback_key,
                    request_id=request_id, segment_index=segment_index, event="task_continued",
                    sample_cursor=800, sentence_start_sample=0, generated_samples=1600,
                    sentence_index=0, alignment=None)
                alignment["alignment"] = {"text": "汉" * 600}
                compact = json.dumps(alignment["alignment"], ensure_ascii=False, separators=(",", ":"))
                escaped = json.dumps(alignment["alignment"], ensure_ascii=True, separators=(",", ":"))
                assert len(compact.encode("utf-8")) <= 2048 < len(escaped.encode("utf-8"))
                await incoming.put({"type": "websocket.receive", "text": json.dumps(alignment, ensure_ascii=False)})
                await client_receipt("media.tts.segment_finished", text_chars=3,
                                     start_sample=0, end_sample=1_600)
                await client_receipt("media.tts.output_progress", progress_sequence=1,
                                     generated_samples=1_600, accepted_samples=1_600,
                                     played_samples=800, buffered_samples=800,
                                     output_complete=False, device_time_us=2_000_000)
                await client_receipt("media.tts.output_progress", progress_sequence=2,
                                     generated_samples=1_600, accepted_samples=1_600,
                                     played_samples=1_600, buffered_samples=0,
                                     output_complete=True, device_time_us=2_100_000)
                await client_receipt("media.tts.completed", total_samples=1_600,
                                     playback_end_sample=1_600, accepted_samples=1_600,
                                     played_samples=1_600, buffered_samples=0,
                                     output_complete=True, device_time_us=2_110_000)
            elif body.get("type") == "media.tts.finish":
                identity = {name: body[name] for name in (
                    "device_id", "core_session_id", "connection_generation", "executor_generation",
                    "interaction_generation", "stream_id",
                )}
                await incoming.put({"type": "websocket.receive", "text": json.dumps(create_tts_control(
                    "media.tts.finished", identity, authorization_id=body["authorization_id"],
                    playback_key=body["playback_key"], success=True, end_sample=body["end_sample"],
                    accepted_samples=1600, played_samples=1600, buffered_samples=0,
                    output_complete=True, device_time_us=2_120_000,
                ))})
            elif body.get("type") == "media.tts.authorization_revoked":
                await incoming.put({"type": "websocket.disconnect", "code": 1000})

        scope = {
            "type": "websocket", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "scheme": "ws", "path": "/v1/media", "raw_path": b"/v1/media",
            "query_string": query, "headers": headers, "server": ("127.0.0.1", gateway_port),
            "client": ("127.0.0.1", 49152), "subprotocols": [], "state": {},
        }
        try:
            await asyncio.wait_for(app(scope, receive, send), timeout=15.0)
        except asyncio.TimeoutError:
            for pending in asyncio.all_tasks():
                if pending is not asyncio.current_task() and not pending.done():
                    pending.print_stack()
            raise
        assert playback_task is not None, (sent, caplog.text)
        await asyncio.wait_for(playback_task, timeout=15.0)

        sent_json = [json.loads(item["text"]) for item in sent
                     if item.get("type") == "websocket.send" and isinstance(item.get("text"), str)]
        # 第一轮故意返回坏样本，第二轮成功后立即进入媒体流。
        # Two handshake probes plus the explicitly due renewal above.
        assert sum(item.get("type") == "clock.sync.request" for item in sent_json) == 3
        ready = next((item for item in sent_json if item.get("type") == "media.ready"), None)
        assert ready is not None, sent
        assert "device.clock_sample_rejected" in caplog.text
        assert "device.media_ready" in caplog.text and "device.media_closed" in caplog.text
        assert "media-endpoint-test-key" not in caplog.text
        assert ready["capture_active"] is True
        assert ready["interaction_generation"] == lease_generation
        assert ready["encoder_pre_skip_samples"] == 0
        assert ready["downlink_codec"] == downlink_codec
        assert ready["client_tts_enabled"] is client_tts_direct
        assert ready["downlink_encoder_pre_skip_samples"] == downlink_pre_skip
        assert accepted_pcm == [frame_pcm]
        if client_tts_direct:
            assert "reason=客户端直放字词对齐数据" not in caplog.text
            assert sent_binary == [], "客户端直放合成 PCM 不得经媒体通道回传主机"
            assert playback_progress == [], "客户端直放不得生成主机 PCM 下行帧回执"
            assert len(client_tts_progress) >= 2
            assert all(key == "speech-media-1" for key, _receipt in client_tts_progress)
            final_progress = client_tts_progress[-1][1]
            assert final_progress["sample_rate"] == 16_000
            assert final_progress["accepted_samples"] == 1_600
            assert final_progress["played_samples"] == 1_600
            assert final_progress["buffered_samples"] == 0
            assert final_progress["output_complete"] is True
        else:
            frames = [decode_playback_frame(raw) for raw in sent_binary]
            assert [item.sequence for item in frames] == list(range(len(frames)))
            assert acknowledged_samples == (1609 if downlink_codec == "pcm" else 4827)
            if decoder is None:
                assert b"".join(item.payload for item in frames) == host_pcm
            else:
                assert decoded_samples - downlink_pre_skip >= acknowledged_samples
                decoder.close()
            assert playback_progress[-1]["input_finished"] is True
            assert playback_progress[-1]["output_estimated_ms"] == 100
            assert output_done.is_set()
            assert not client_tts_progress
        outgoing_controls = [item["type"] for item in sent_json]
        ready_position = outgoing_controls.index("media.ready")
        assert outgoing_controls[ready_position + 1] == "media.playback.command"
        assert "clock.sync.request" in outgoing_controls[ready_position + 2:]
        assert (await priority_stops[0]).key == "priority-only"
        assert runtime._remote_playback_outboxes == {}
        assert runtime._remote_client_tts_outboxes == {}
        assert capture_route.active_device_id == "local"
        assert runtime.device_registry.active is not None
        assert runtime.device_registry.active.device_id == "local"
        assert runtime.state.listening is True
        finished = await _signed_gateway_post(app, private_key, "client-media", "/v1/interaction/abort", {
            "protocol_version": 1,
            "interaction_generation": lease_generation,
        })
        assert finished.status_code == 200
        assert finished.json()["result"] == "already_finished"
        assert runtime.device_registry.active.device_id == "local"
        await runtime.device_remote_sessions.close_all()

    asyncio.run(scenario())


def test_unfinished_interaction_switch_expires_without_restoring_old_lease(tmp_path: Path, monkeypatch) -> None:
    async def scenario() -> None:
        import voice_terminal.server.websocket as server_websocket

        monkeypatch.setattr(server_websocket, "INTERACTION_SWITCH_TIMEOUT_SECONDS", 0.01)
        config = AppConfig(
            model_dir=tmp_path / "models",
            persona=PersonaConfig(directory=tmp_path / "config" / "persona"),
        )
        settings = ProductSettingsStore(path=tmp_path / "config" / "product-settings.json", config=config)
        runtime = SessionRuntime(config, product_settings=settings, runtime_data_dir=tmp_path / ".local")
        runtime._capture_router = SelectableCapturePort(_LocalCapture())
        await runtime._capture_router.start()
        await runtime.open_remote_device_session("client-expiry", ["audio_stream"])
        old_lease = runtime.device_registry.active

        lease = await runtime.prepare_interaction_switch(
            "client-expiry", runtime.device_registry.generation,
        )
        assert runtime.device_registry.pending == lease
        await asyncio.sleep(0.04)
        assert runtime.device_registry.pending is None
        assert not runtime.device_registry.accepts(old_lease)
        assert not runtime.device_registry.accepts(lease)
        assert runtime.device_registry.active.device_id == "local"
        assert runtime._capture_router.active_device_id == "local"
        await runtime.device_remote_sessions.close_all()

    asyncio.run(scenario())


def test_runtime_switches_between_remote_devices_without_reusing_the_old_stream(tmp_path: Path) -> None:
    """跨远端设备切换时先撤销旧流，只授予一个新租约，并拒绝并发切换。"""
    async def scenario() -> None:
        from voice_terminal.devices.pcm_stream import PcmInputStream
        from voice_terminal.devices.remote_capture import RemoteAudioCapture, RemoteAudioCaptureError

        config = AppConfig(
            model_dir=tmp_path / "models",
            persona=PersonaConfig(directory=tmp_path / "config" / "persona"),
        )
        settings = ProductSettingsStore(path=tmp_path / "config" / "product-settings.json", config=config)
        runtime = SessionRuntime(config, product_settings=settings, runtime_data_dir=tmp_path / ".local")
        capture_route = SelectableCapturePort(_LocalCapture())
        runtime._capture_router = capture_route
        await capture_route.start()

        class _ListeningController:
            async def stop_listening(self) -> None:
                runtime.state.listening = False
                await capture_route.stop()

            async def start_listening(self) -> None:
                await capture_route.start()
                runtime.state.listening = True

        runtime.controller = _ListeningController()
        runtime.state.listening = True
        for device_id in ("client-a", "client-b", "client-c"):
            await runtime.open_remote_device_session(device_id, ["audio_stream"])

        def make_capture(device_id: str, lease, stream_id: str) -> RemoteAudioCapture:
            return RemoteAudioCapture(PcmInputStream(
                stream_id=stream_id,
                core_session_id=runtime.core_session_id,
                lease=lease,
                registry=runtime.device_registry,
                map_device_time=lambda value: (30.0 + value / 1_000_000, 0.001),
            ))

        def frame(device_id: str, lease, stream_id: str) -> MediaFrame:
            return MediaFrame(
                stream_id=stream_id, sequence=0, start_sample=0, sample_count=320,
                device_time_us=20_000, payload=b"\x01\x00" * 320,
                device_id=device_id, core_session_id=runtime.core_session_id,
                connection_generation=lease.connection_generation,
                executor_generation=lease.executor_generation,
                interaction_generation=lease.interaction_generation,
            )

        lease_a = await runtime.prepare_interaction_switch(
            "client-a", runtime.device_registry.generation,
        )
        capture_a = make_capture("client-a", lease_a, "stream-a")
        await runtime.select_remote_capture(capture_a, lease_a)
        await capture_a.start()
        await runtime.complete_remote_interaction_switch(capture_a, lease_a)
        assert runtime.device_registry.active == lease_a
        capture_a.accept_frame(frame("client-a", lease_a, "stream-a"))
        assert capture_a.pending_frame_count() == 1

        lease_b = await runtime.prepare_interaction_switch(
            "client-b", runtime.device_registry.generation,
        )
        assert runtime.device_registry.active is None
        assert runtime.device_registry.pending == lease_b
        assert capture_route.active_device_id is None
        assert capture_a.running is False
        with pytest.raises(RuntimeError, match="尚未完成"):
            await runtime.prepare_interaction_switch("client-c", runtime.device_registry.generation)
        assert runtime.device_registry.pending == lease_b

        capture_b = make_capture("client-b", lease_b, "stream-b")
        await runtime.select_remote_capture(capture_b, lease_b)
        await capture_b.start()
        await runtime.complete_remote_interaction_switch(capture_b, lease_b)
        assert runtime.device_registry.active == lease_b
        assert runtime.device_registry.pending is None
        assert capture_route.active_device_id == "client-b"
        assert runtime.device_registry.accepts(lease_a) is False
        with pytest.raises(RemoteAudioCaptureError, match="已停止"):
            capture_a.accept_frame(frame("client-a", lease_a, "stream-a"))
        accepted_b = capture_b.accept_frame(frame("client-b", lease_b, "stream-b"))
        assert accepted_b.start_sample == 0
        assert capture_route.read_pending_frame().captured_at == accepted_b.captured_at

        assert await runtime.recover_local_after_remote_media_loss(lease_a) is False
        assert runtime.device_registry.active == lease_b
        await capture_b.stop()
        assert await runtime.recover_local_after_remote_media_loss(lease_b) is True
        assert runtime.device_registry.active is not None
        assert runtime.device_registry.active.device_id == "local"
        assert capture_route.active_device_id == "local"
        assert runtime.state.listening is True

        await capture_route.stop()
        await runtime.device_remote_sessions.close_all()

    asyncio.run(scenario())


def test_remote_session_disconnect_recovers_local_and_rejects_old_lease_frames(tmp_path: Path) -> None:
    async def scenario() -> None:
        from voice_terminal.devices.pcm_stream import PcmInputStream
        from voice_terminal.devices.remote_capture import RemoteAudioCapture, RemoteAudioCaptureError

        config = AppConfig(
            model_dir=tmp_path / "models",
            persona=PersonaConfig(directory=tmp_path / "config" / "persona"),
        )
        settings = ProductSettingsStore(path=tmp_path / "config" / "product-settings.json", config=config)
        runtime = SessionRuntime(config, product_settings=settings, runtime_data_dir=tmp_path / ".local")
        capture_route = SelectableCapturePort(_LocalCapture())
        runtime._capture_router = capture_route
        await capture_route.start()

        class _ListeningController:
            async def stop_listening(self) -> None:
                runtime.state.listening = False
                await capture_route.stop()

            async def start_listening(self) -> None:
                await capture_route.start()
                runtime.state.listening = True

        runtime.controller = _ListeningController()
        runtime.state.listening = True
        connection = await runtime.open_remote_device_session("client-disconnect", ["audio_stream"])
        lease = await runtime.prepare_interaction_switch(
            "client-disconnect", runtime.device_registry.generation,
        )
        stream = PcmInputStream(
            stream_id="stream-disconnect", core_session_id=runtime.core_session_id,
            lease=lease, registry=runtime.device_registry,
            map_device_time=lambda value: (40.0 + value / 1_000_000, 0.001),
        )
        capture = RemoteAudioCapture(stream)
        await runtime.select_remote_capture(capture, lease)
        await capture.start()
        await runtime.complete_remote_interaction_switch(capture, lease)
        playback = RemotePlaybackOutbox(
            device_id=lease.device_id, core_session_id=runtime.core_session_id,
            connection_generation=lease.connection_generation,
            executor_generation=lease.executor_generation,
            interaction_generation=lease.interaction_generation,
            stream_id="stream-disconnect",
        )
        await runtime.attach_remote_playback_outbox(lease, playback)

        assert await runtime.close_remote_device_session(
            "client-disconnect", connection.connection_generation,
        ) is True
        active = runtime.device_registry.active
        assert active is not None and active.device_id == "local"
        assert runtime.device_registry.accepts(lease) is False
        assert capture_route.active_device_id == "local"
        assert runtime.state.listening is True
        assert capture.running is False
        assert playback.closed is True
        assert runtime._remote_playback_outboxes == {}
        assert await runtime.recover_local_after_remote_media_loss(lease) is True

        late_stream = PcmInputStream(
            stream_id="stream-late", core_session_id=runtime.core_session_id,
            lease=lease, registry=runtime.device_registry,
            map_device_time=lambda value: (50.0 + value / 1_000_000, 0.001),
        )
        late_frame = MediaFrame(
            stream_id="stream-late", sequence=0, start_sample=0, sample_count=320,
            device_time_us=1_000_000, payload=b"\x01\x00" * 320,
            device_id=lease.device_id, core_session_id=runtime.core_session_id,
            connection_generation=lease.connection_generation,
            executor_generation=lease.executor_generation,
            interaction_generation=lease.interaction_generation,
        )
        with pytest.raises(MediaProtocolError, match="交互设备租约已失效"):
            late_stream.accept(late_frame)
        with pytest.raises(RemoteAudioCaptureError, match="已停止"):
            capture.accept_frame(late_frame)

        reconnected = await runtime.open_remote_device_session(
            "client-disconnect", ["audio_stream"],
        )
        replaced_lease = await runtime.prepare_interaction_switch(
            "client-disconnect", runtime.device_registry.generation,
        )
        replaced_stream = PcmInputStream(
            stream_id="stream-replaced", core_session_id=runtime.core_session_id,
            lease=replaced_lease, registry=runtime.device_registry,
            map_device_time=lambda value: (60.0 + value / 1_000_000, 0.001),
        )
        replaced_capture = RemoteAudioCapture(replaced_stream)
        await runtime.select_remote_capture(replaced_capture, replaced_lease)
        await replaced_capture.start()
        await runtime.complete_remote_interaction_switch(replaced_capture, replaced_lease)

        replacement = await runtime.open_remote_device_session(
            "client-disconnect", ["audio_stream"],
        )
        active = runtime.device_registry.active
        assert replacement.connection_generation > reconnected.connection_generation
        assert active is not None and active.device_id == "local"
        assert runtime.device_registry.accepts(replaced_lease) is False
        assert replaced_capture.running is False
        assert runtime.state.listening is True

        await capture_route.stop()
        await runtime.device_remote_sessions.close_all()

    asyncio.run(scenario())


@pytest.mark.parametrize("was_listening", [True, False])
def test_failed_remote_handoff_restores_only_existing_listening_intent(
    tmp_path: Path, was_listening: bool,
) -> None:
    async def scenario() -> None:
        config = AppConfig(
            model_dir=tmp_path / "models",
            persona=PersonaConfig(directory=tmp_path / "config" / "persona"),
        )
        settings = ProductSettingsStore(path=tmp_path / "config" / "product-settings.json", config=config)
        runtime = SessionRuntime(config, product_settings=settings, runtime_data_dir=tmp_path / ".local")
        capture_route = SelectableCapturePort(_LocalCapture())
        runtime._capture_router = capture_route

        class _ListeningController:
            async def stop_listening(self) -> None:
                runtime.state.listening = False
                await capture_route.stop()

            async def start_listening(self) -> None:
                await capture_route.start()
                runtime.state.listening = True

        runtime.controller = _ListeningController()
        if was_listening:
            await capture_route.start()
            runtime.state.listening = True
        await runtime.open_remote_device_session("client-handoff-failure", ["audio_stream"])

        failed_lease = await runtime.prepare_interaction_switch(
            "client-handoff-failure", runtime.device_registry.generation,
        )
        assert runtime.state.listening is False
        await runtime.abort_interaction_switch(failed_lease)
        assert runtime.device_registry.active is None
        assert runtime.state.listening is False
        assert await runtime.recover_local_after_remote_media_loss(failed_lease) is True

        active = runtime.device_registry.active
        assert active is not None and active.device_id == "local"
        assert runtime.state.listening is was_listening
        assert capture_route.active_device_id == "local"
        assert capture_route.running is was_listening
        await capture_route.stop()
        await runtime.device_remote_sessions.close_all()

    asyncio.run(scenario())
