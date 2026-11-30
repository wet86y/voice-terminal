"""Client TTS v2 wire（客户端直放第 2 版媒体 JSON）测试。"""
from __future__ import annotations

import json

import pytest

from voice_terminal.devices.media_protocol import (
    PROTOCOL_VERSION,
    ClientTtsAudioFrame,
    MediaProtocolError,
    create_tts_control,
    encode_client_tts_audio_frame,
    parse_tts_control,
    validate_tts_control,
)


def _identity() -> dict[str, object]:
    return {
        "device_id": "device-a", "core_session_id": "core-a",
        "connection_generation": 2, "executor_generation": 3,
        "interaction_generation": 4, "stream_id": "media-a",
    }


def test_authorization_control_round_trips_without_runtime_field_labels() -> None:
    control = create_tts_control(
        "media.tts.authorize", _identity(), authorization_id="auth-a", playback_key="speech-a",
        provider="minimax", ttl_ms=60_000, credential="test-only-secret",
    )
    encoded = json.dumps(control, ensure_ascii=True, separators=(",", ":"))
    decoded = parse_tts_control(encoded)
    assert decoded == control
    assert decoded["protocol_version"] == PROTOCOL_VERSION
    assert "fields" not in decoded
    control["fields"] = {"unrelated": "documentation only"}
    assert parse_tts_control(json.dumps(control)) == control


@pytest.mark.parametrize(
    "changes",
    [
        {"protocol_version": 1},
        {"connection_generation": 0},
        {"ttl_ms": 300_001},
        {"api_key": "must-not-be-an-alternate-secret-field"},
        {"stream_id": "bad stream"},
    ],
)
def test_v2_authorization_rejects_wrong_version_bounds_or_secret_alias(changes) -> None:
    control = create_tts_control(
        "media.tts.authorize", _identity(), authorization_id="auth-a", playback_key="speech-a",
        provider="minimax", ttl_ms=60_000, credential="test-only-secret",
    )
    control.update(changes)
    control["fields"] = {key: "字段中文说明" for key in control if key != "fields"}
    with pytest.raises(MediaProtocolError):
        parse_tts_control(json.dumps(control))


def test_media_v2_refuses_legacy_client_pcm_frames() -> None:
    frame = ClientTtsAudioFrame(
        device_id="device-a", core_session_id="core-a", connection_generation=2,
        executor_generation=3, interaction_generation=4, stream_id="media-a",
        task_id="speech-a", request_id="request-a", sequence=0, start_sample=0,
        sample_count=320, sample_rate=16_000, device_time_us=12_000,
        payload=b"\x00\x00" * 320,
    )
    with pytest.raises(MediaProtocolError, match="禁止客户端合成 PCM 回传"):
        encode_client_tts_audio_frame(frame)


def _alignment_control(alignment):
    control = create_tts_control("media.tts.alignment", _identity(), authorization_id="auth-a",
        playback_key="speech-a", request_id="request-a", segment_index=0,
        event="task_continued", sample_cursor=3200, sentence_start_sample=0,
        generated_samples=3200, sentence_index=0, alignment=None)
    control["alignment"] = alignment
    return control


def _alignment_at_limit(character):
    overhead = len(json.dumps({"text": ""}, separators=(",", ":")).encode("utf-8"))
    content_budget = 2048 - overhead
    width = len(character.encode("utf-8"))
    return {"text": character * (content_budget // width) + "x" * (content_budget % width)}


@pytest.mark.parametrize("character", ["汉", "😀"])
def test_alignment_limit_measures_compact_utf8_for_chinese_and_emoji(character):
    alignment = _alignment_at_limit(character)
    assert len(json.dumps(alignment, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) == 2048
    assert len(json.dumps(alignment, ensure_ascii=True, separators=(",", ":")).encode("utf-8")) > 2048
    control = _alignment_control(alignment)
    for escaped_wire in (False, True):
        encoded = json.dumps(control, ensure_ascii=escaped_wire, separators=(",", ":"))
        assert len(encoded.encode("utf-8")) < 16 * 1024
        assert parse_tts_control(encoded) == control


@pytest.mark.parametrize("character", ["汉", "😀"])
def test_alignment_real_utf8_overflow_keeps_length_error_without_encoding_rewrap(character):
    alignment = _alignment_at_limit(character)
    alignment["text"] += "x"
    assert len(json.dumps(alignment, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) == 2049
    with pytest.raises(MediaProtocolError, match="^客户端直放字词对齐数据超过长度上限。$") as failure:
        parse_tts_control(json.dumps(_alignment_control(alignment), ensure_ascii=False))
    assert failure.value.__cause__ is None


@pytest.mark.parametrize("bad_alignment, cause_type", [({"value": object()}, TypeError), ({"text": "\ud800"}, UnicodeEncodeError)])
def test_alignment_real_serialization_errors_keep_original_cause(bad_alignment, cause_type):
    with pytest.raises(MediaProtocolError, match="^客户端直放字词对齐数据无法编码。$") as failure:
        validate_tts_control(_alignment_control(bad_alignment))
    assert isinstance(failure.value.__cause__, cause_type)
