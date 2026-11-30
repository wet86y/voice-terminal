"""Signed media negotiation and Opus uplink decode（签名媒体协商及 Opus 上行解码）。"""
from __future__ import annotations

from array import array
from dataclasses import replace
import json
import math
import struct
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from voice_terminal.devices.media_protocol import PROTOCOL_VERSION, MediaFrame, MediaProtocolError, decode_frame, encode_frame
from voice_terminal.devices.opus_codec import OpusEncoder, find_opus_library
from voice_terminal.devices.pcm_stream import PcmInputStream
from voice_terminal.devices.registry import DeviceRegistry
from voice_terminal.audio.processing_status import AudioProcessingStatus
from voice_terminal.server.http_api import _device_media_open_payload


def _active_lease() -> tuple[DeviceRegistry, object]:
    registry = DeviceRegistry()
    registry.connect("opus-device", capabilities=("audio_stream",))
    lease = registry.prepare_switch("opus-device", registry.generation)
    assert registry.commit_switch(lease)
    return registry, lease


def _opus_frame(sequence: int, packet: bytes, *, device_time_us: int | None = None) -> MediaFrame:
    return MediaFrame(
        stream_id="opus-stream",
        sequence=sequence,
        start_sample=sequence * 320,
        sample_count=320,
        device_time_us=(sequence + 1) * 20_000 if device_time_us is None else device_time_us,
        payload=packet,
        device_id="opus-device",
        core_session_id="0123456789abcdef0123456789abcdef",
        connection_generation=1,
        executor_generation=1,
        interaction_generation=1,
        audio_codec="opus",
    )


def test_media_wire_opus_packet_uses_bounded_binary_payload_and_codec_tag() -> None:
    library = find_opus_library()
    if library is None:
        pytest.skip("固定 libopus 运行库未准备")
    with OpusEncoder(16_000, library_path=library) as encoder:
        pcm = array("h", (int(6_000 * math.sin(i * 0.17)) for i in range(320))).tobytes()
        packet = encoder.encode(pcm)
        frame = _opus_frame(0, packet)
    decoded = decode_frame(encode_frame(frame))
    assert decoded.audio_codec == "opus"
    assert decoded.sample_count == 320
    assert decoded.payload == packet


def test_media_handshake_negotiates_uplink_codec_and_encoder_pre_skip() -> None:
    websocket = SimpleNamespace(scope={"query_string": (
        f"protocol_version={PROTOCOL_VERSION}&stream_id=opus-stream&connection_generation=1&executor_generation=1"
        "&interaction_generation=1&uplink_codec=opus&downlink_codec=pcm&encoder_pre_skip_samples=104"
        "&downlink_encoder_pre_skip_samples=0"
    ).encode()})
    payload = _device_media_open_payload(websocket)
    assert payload["uplink_codec"] == "opus"
    assert payload["downlink_codec"] == "pcm"
    assert payload["encoder_pre_skip_samples"] == 104
    assert payload["downlink_encoder_pre_skip_samples"] == 0


def test_media_handshake_defaults_to_pcm_and_negotiates_opus_output() -> None:
    pcm = SimpleNamespace(scope={"query_string": (
        f"protocol_version={PROTOCOL_VERSION}&stream_id=pcm-stream&connection_generation=1&executor_generation=1"
        "&interaction_generation=1"
    ).encode()})
    assert "uplink_codec" not in _device_media_open_payload(pcm)

    opus_downlink = SimpleNamespace(scope={"query_string": (
        f"protocol_version={PROTOCOL_VERSION}&stream_id=opus-stream&connection_generation=1&executor_generation=1"
        "&interaction_generation=1&uplink_codec=opus&downlink_codec=opus&encoder_pre_skip_samples=104"
        "&downlink_encoder_pre_skip_samples=312"
    ).encode()})
    negotiated = _device_media_open_payload(opus_downlink)
    assert negotiated["uplink_codec"] == "opus"
    assert negotiated["downlink_codec"] == "opus"
    assert negotiated["encoder_pre_skip_samples"] == 104
    assert negotiated["downlink_encoder_pre_skip_samples"] == 312


def test_media_handshake_rejects_partial_or_inconsistent_codec_options() -> None:
    base = f"protocol_version={PROTOCOL_VERSION}&stream_id=opus-stream&connection_generation=1&executor_generation=1&interaction_generation=1".encode()
    for extension in (
        b"&uplink_codec=opus&downlink_codec=pcm",
        b"&uplink_codec=opus&downlink_codec=pcm&encoder_pre_skip_samples=0",
        b"&uplink_codec=pcm&downlink_codec=pcm&encoder_pre_skip_samples=1",
        b"&uplink_codec=pcm&downlink_codec=pcm&encoder_pre_skip_samples=0&downlink_encoder_pre_skip_samples=1",
        b"&uplink_codec=opus&downlink_codec=opus&encoder_pre_skip_samples=104&downlink_encoder_pre_skip_samples=0",
        b"&uplink_codec=opus&uplink_codec=opus&downlink_codec=pcm&encoder_pre_skip_samples=104",
        b"&downlink_encoder_pre_skip_samples=0",
    ):
        websocket = SimpleNamespace(scope={"query_string": base + extension})
        with pytest.raises(HTTPException):
            _device_media_open_payload(websocket)


def test_input_stream_discards_opus_pre_skip_and_restores_pcm_frame_cadence() -> None:
    library = find_opus_library()
    if library is None:
        pytest.skip("固定 libopus 运行库未准备")
    registry, lease = _active_lease()
    clock_map = lambda value: (value / 1_000_000, 0.001)
    with OpusEncoder(16_000, 48_000, library_path=library) as encoder:
        stream = PcmInputStream(
            stream_id="opus-stream",
            core_session_id="0123456789abcdef0123456789abcdef",
            lease=lease,
            registry=registry,
            map_device_time=clock_map,
            audio_codec="opus",
            encoder_pre_skip_samples=encoder.lookahead_samples,
        )
        audio_frames = []
        for sequence in range(8):
            pcm = array("h", (
                int(7_000 * math.sin(2 * math.pi * 440 * (sequence * 320 + i) / 16_000))
                for i in range(320)
            )).tobytes()
            audio = stream.accept(_opus_frame(sequence, encoder.encode(pcm)))
            if audio is not None:
                audio_frames.append(audio)

    assert len(audio_frames) == 7
    assert [frame.start_sample for frame in audio_frames] == list(range(0, 7 * 320, 320))
    assert all(len(frame.pcm) == 640 for frame in audio_frames)
    assert audio_frames[0].captured_at == pytest.approx(0.02)
    assert audio_frames[-1].captured_at == pytest.approx(0.14)
    stream.close()


def test_input_stream_rejects_pcm_frame_after_opus_negotiation_and_closes() -> None:
    registry, lease = _active_lease()
    stream = PcmInputStream(
        stream_id="opus-stream",
        core_session_id="0123456789abcdef0123456789abcdef",
        lease=lease,
        registry=registry,
        map_device_time=lambda value: value / 1_000_000,
        audio_codec="opus",
        encoder_pre_skip_samples=0,
    )
    frame = MediaFrame(
        stream_id="opus-stream", sequence=0, start_sample=0, sample_count=320,
        device_time_us=20_000, payload=bytes(640), device_id="opus-device",
        core_session_id="0123456789abcdef0123456789abcdef", connection_generation=1,
        executor_generation=1, interaction_generation=1, audio_codec="pcm",
    )
    with pytest.raises(MediaProtocolError, match="编解码模式"):
        stream.accept(frame)
    assert stream.closed


def _stream(*, pre_skip: int) -> PcmInputStream:
    registry, lease = _active_lease()
    return PcmInputStream(
        stream_id="opus-stream", core_session_id="0123456789abcdef0123456789abcdef",
        lease=lease, registry=registry, map_device_time=lambda value: value / 1_000_000,
        audio_codec="opus", encoder_pre_skip_samples=pre_skip,
    )


@pytest.mark.parametrize("bad", [None, 0, 1, "true", [], {}])
def test_exact_zero_fact_is_validated_once_as_a_wire_boolean(bad) -> None:
    wire = encode_frame(_opus_frame(0, b"packet"))
    length = struct.unpack_from("!I", wire)[0]
    header = json.loads(wire[4:4 + length])
    assert "source_pcm_all_zero" not in header
    header["source_pcm_all_zero"] = bad
    encoded = json.dumps(header).encode()
    with pytest.raises(MediaProtocolError, match="严格零"):
        decode_frame(struct.pack("!I", len(encoded)) + encoded + b"packet")


def test_exact_zero_fact_is_optional_opus_source_metadata_and_rejects_strict_v6() -> None:
    frame = replace(_opus_frame(0, b"packet"), source_pcm_all_zero=True)
    assert decode_frame(encode_frame(frame)).source_pcm_all_zero is True
    assert decode_frame(encode_frame(replace(frame, source_pcm_all_zero=False))).source_pcm_all_zero is False
    with pytest.raises(MediaProtocolError, match="严格零"):
        encode_frame(replace(frame, audio_codec="pcm", payload=bytes(640)))
    wire = encode_frame(frame)
    length = struct.unpack_from("!I", wire)[0]
    header = json.loads(wire[4:4 + length]); header["protocol_version"] = 6
    encoded = json.dumps(header).encode()
    with pytest.raises(MediaProtocolError, match="版本"):
        decode_frame(struct.pack("!I", len(encoded)) + encoded + b"packet")


@pytest.mark.parametrize("pre_skip", [1, 104, 320])
def test_pre_skip_consumes_original_source_facts_instead_of_packet_output_count(monkeypatch, pre_skip) -> None:
    class Decoder:
        calls = 0
        def __init__(self, _rate): pass
        def decode(self, packet):
            Decoder.calls += 1
            return bytes([packet[0], 0]) * 320
        def close(self): pass
    monkeypatch.setattr("voice_terminal.devices.pcm_stream.OpusDecoder", Decoder)
    stream = _stream(pre_skip=pre_skip)
    old = AudioProcessingStatus("ready", False, True, 4, None)
    new = AudioProcessingStatus("ready", True, True, 5, None)
    assert stream.accept(replace(_opus_frame(0, b"\x11"), audio_processing=old, source_pcm_all_zero=True)) is None
    first = stream.accept(replace(_opus_frame(1, b"\x22"), audio_processing=new))
    assert first.start_sample == 0 and first.pcm == bytes(640)
    assert first.audio_processing == old
    second = stream.accept(replace(_opus_frame(2, b"\x33"), audio_processing=new, source_pcm_all_zero=True))
    assert second.start_sample == 320
    assert second.pcm == b"\x22\x00" * (320-pre_skip) + b"\x33\x00" * pre_skip
    assert second.audio_processing == new
    assert Decoder.calls == 3  # Zero facts never bypass the stateful decoder.
    assert len(stream._opus_buffer) // 2 == 320-pre_skip
    assert sum(chunk[1] for chunk in stream._opus_processing_chunks) == 320
    stream.close()
    assert not stream._opus_buffer and not stream._opus_processing_chunks


@pytest.mark.parametrize("kind", ["source_gap", "backpressure", "capture_rebuild"])
def test_opus_recovery_reuses_pre_skip_and_keeps_gap_until_first_real_output(monkeypatch, kind) -> None:
    class Decoder:
        instances = 0
        def __init__(self, _rate): Decoder.instances += 1
        def decode(self, packet): return bytes([packet[0], 0]) * 320
        def close(self): pass
    monkeypatch.setattr("voice_terminal.devices.pcm_stream.OpusDecoder", Decoder)
    stream = _stream(pre_skip=104)
    stream.accept(_opus_frame(0, b"\x11"))
    assert stream.accept(_opus_frame(1, b"\x22")).start_sample == 0
    sequence = 3 if kind == "source_gap" else 2
    gap = replace(_opus_frame(sequence, b"\x33"), discontinuity_before=kind != "source_gap", source_pcm_all_zero=True)
    assert stream.accept(gap) is None
    resumed = stream.accept(_opus_frame(sequence+1, b"\x44"))
    assert resumed.start_sample == gap.start_sample and resumed.pcm == bytes(640)
    assert resumed.discontinuity_before is True
    following = stream.accept(_opus_frame(sequence+2, b"\x55"))
    assert following.start_sample == gap.start_sample+320
    assert following.pcm == b"\x44\x00"*216+b"\x55\x00"*104
    assert following.discontinuity_before is False
    assert Decoder.instances == 2
    stream.close()


def test_real_opus_zero_restoration_preserves_nonzero_source_frames_and_both_speech_edges() -> None:
    library = find_opus_library()
    if library is None:
        pytest.skip("固定 libopus 运行库未准备")
    with OpusEncoder(16000, library_path=library) as encoder:
        plain, restored = _stream(pre_skip=encoder.lookahead_samples), _stream(pre_skip=encoder.lookahead_samples)
        sources = [bytes(640), array("h", [(-1 if i % 2 else 1) for i in range(320)]).tobytes(),
                   array("h", [int(7000*math.sin(i*.17)) for i in range(320)]).tobytes(),
                   bytes(640), bytes(640), array("h", [int(6000*math.sin(i*.13)) for i in range(320)]).tobytes(),
                   bytes(640), bytes(640)]
        outputs = []
        for sequence, pcm in enumerate(sources):
            frame = _opus_frame(sequence, encoder.encode(pcm))
            a = plain.accept(frame)
            b = restored.accept(replace(frame, source_pcm_all_zero=not any(pcm)))
            assert (a is None) == (b is None)
            if a is None: continue
            original_index = a.start_sample // 320
            if not any(sources[original_index]): assert b.pcm == bytes(640)
            else: assert b.pcm == a.pcm  # ±1 LSB, speech tail and onset are not thresholded.
            outputs.append(b)
        assert len(outputs) == len(sources)-1
        assert max(abs(x) for x in array("h", outputs[2].pcm)) > 1000
        assert max(abs(x) for x in array("h", outputs[5].pcm)) > 1000
        assert len(restored._opus_buffer) == 432  # Existing partial tail is not padded or forged.
        restored.close();plain.close()
        restarted = _stream(pre_skip=104)
        assert not restarted._opus_processing_chunks and not restarted._opus_buffer
        restarted.close()
