"""Remote playback media framing（远端播放媒体协议）回归。"""
from __future__ import annotations

import asyncio
import json
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from voice_terminal.devices.media_protocol import PROTOCOL_VERSION, MediaProtocolError
from voice_terminal.devices.opus_codec import OpusDecoder, OpusEncoder, find_opus_library
from voice_terminal.devices.remote_playback import (
    MAX_DEVICE_PLAYBACK_BUFFER_MS,
    PlaybackMediaFrame,
    PlaybackProgress,
    PlaybackStreamEnd,
    RemotePlaybackOutbox,
    decode_playback_frame,
    encode_playback_frame,
)
from voice_terminal.devices.registry import InteractionLease
from voice_terminal.server.websocket import SessionRuntime
from voice_terminal.devices.contracts import PlaybackOutcomeUnknown


def native_samples(key, *, accepted=320, played=320, input_finished=True, output_complete=True,
                   sample_rate=16000, device_time_us=1000000):
    return {"playback_key": key, "source_sample_rate": sample_rate, "accepted_samples": accepted,
            "played_samples": played, "rendered_frames": accepted, "output_frames": played,
            "output_sample_rate": sample_rate, "output_generation": 1, "input_finished": input_finished,
            "output_complete": output_complete, "device_time_us": device_time_us,
            "terminal_reason": "completed" if output_complete else None}


@pytest.mark.parametrize("operation", ["wait", "abort"])
@pytest.mark.parametrize("successor", ["none", "reserved", "active"])
def test_settled_remote_tail_retires_only_its_old_player_owner(operation, successor):
    from voice_terminal.audio.player import PcmPlayer, PlaybackSnapshot
    from voice_terminal.devices.contracts import PlaybackReplacementResult, PlaybackReplacementTicket

    async def scenario():
        player = PcmPlayer(sample_rate=16000, channels=1, output_device=None)
        snapshot = PlaybackSnapshot("old", 1000, 620, 0, 620, True, 1.12, precision="device_time")
        ticket = PlaybackReplacementTicket("tail", "old", snapshot, 1_000_000)
        result = PlaybackReplacementResult("tail", snapshot, "envelope_complete", 1_000_000,
                                           1_120_000, {"old_audio_silenced": 1_120_000}, (500, 620))
        transactions = SimpleNamespace(wait_replacement_transaction=AsyncMock(return_value=result),
                                       abort_replacement_transaction=AsyncMock(return_value=result))
        player._remote_ticket_transactions[ticket.replacement_id] = transactions
        active = "new" if successor == "active" else "old"
        player._remote_active_key = player._active_turn = active
        player._allowed_key = "new" if successor != "none" else "old"
        player._gated = successor == "reserved"
        settled = (await player.wait_replacement_transaction(ticket) if operation == "wait"
                   else await player.abort_replacement_transaction(ticket, "reset"))
        assert settled is result
        assert ticket.replacement_id not in player._remote_ticket_transactions
        assert player._active_turn == player._remote_active_key == ("new" if successor == "active" else None)
        assert player._allowed_key == ("new" if successor != "none" else None)
        assert player._gated is (successor != "active")

    asyncio.run(scenario())


def test_unconfirmed_remote_tail_does_not_claim_old_player_owner_stopped():
    from voice_terminal.audio.player import PcmPlayer, PlaybackSnapshot
    from voice_terminal.devices.contracts import PlaybackReplacementTicket

    async def scenario():
        player = PcmPlayer(sample_rate=16000, channels=1, output_device=None)
        ticket = PlaybackReplacementTicket("tail", "old", PlaybackSnapshot("old", 1000, 500, 500,
                                            480, True, 1.0, precision="device_time"), 1_000_000)
        transactions = SimpleNamespace(wait_replacement_transaction=AsyncMock(
            side_effect=PlaybackOutcomeUnknown("device receipt unavailable")))
        player._remote_ticket_transactions[ticket.replacement_id] = transactions
        player._remote_active_key = player._active_turn = player._allowed_key = "old"
        player._gated = False
        with pytest.raises(PlaybackOutcomeUnknown):
            await player.wait_replacement_transaction(ticket)
        assert player._active_turn == player._remote_active_key == player._allowed_key == "old"
        assert not player._gated

    asyncio.run(scenario())


def test_confirmed_remote_preview_cancel_releases_output_barrier_without_erasing_history():
    from voice_terminal.audio.player import PcmPlayer, PlaybackSnapshot
    from voice_terminal.server.runtime_operations import runtime_operations
    from voice_terminal.server.tts_voice_runtime import TtsVoiceOperationManager

    async def scenario():
        runtime = object.__new__(SessionRuntime)
        runtime.state = SimpleNamespace(listening=False, state=SimpleNamespace(value="IDLE"))
        runtime._session_lock = asyncio.Lock()
        runtime.controller = SimpleNamespace(output=None, _active_input=False,
                                             episode=SimpleNamespace(active_request=None))
        runtime.tts = SimpleNamespace(active_local_sessions=0)
        runtime.bus = SimpleNamespace(publish=AsyncMock())
        runtime.snapshot = lambda: None
        runtime._remote_playback_bindings = {}
        runtime._remote_client_tts_progress = {}
        runtime._remote_playback_progress = {}
        runtime._remote_playback_finished = set()
        runtime._remote_playback_lock = asyncio.Lock()
        outbox = RemotePlaybackOutbox(device_id="device-a", core_session_id="core-a",
            connection_generation=2, executor_generation=3, interaction_generation=4, stream_id="media-a")

        async def device_stop(key):
            # Stop receipts intentionally contain the pre-stop snapshot. The
            # historical buffer value is not a newly active output owner.
            return PlaybackSnapshot(key, 2000, 1700, 332, 1668, True, 1.7, precision="device_time")

        player = runtime.player = PcmPlayer(sample_rate=16000, channels=1, output_device=None)
        player.configure_remote_output(enqueue=AsyncMock(return_value=True),
            is_bound=runtime.remote_playback_is_bound, progress=runtime.remote_playback_snapshot,
            buffered_ms=runtime.remote_playback_buffered_ms, wait_until_complete=AsyncMock(),
            finish_stream=AsyncMock(), transactions=lambda _: SimpleNamespace(stop_and_snapshot_confirmed=device_stop))
        manager = TtsVoiceOperationManager(runtime)
        playing, next_prepared = asyncio.Event(), asyncio.Event()

        async def preview(operation):
            key = operation.id
            runtime._remote_playback_bindings[key] = ("device-a", outbox)
            runtime._remote_playback_progress[key] = {"started": True, "buffered_ms": 332,
                "played_ms": 1700, "enqueued_ms": 2000, "output_estimated_ms": 1668}
            player.allow_user_initiated(key)
            await player.enqueue_async(key, b"\x01\x00" * 320)
            playing.set()
            await asyncio.Event().wait()

        async def following_preview(_operation):
            next_prepared.set()
            return {}

        first = manager._new("minimax_preview", {"model": "speech-2.8-turbo"}, preview, require_library=False)
        first_item = manager._items[first["operation_id"]]
        second_item = None
        try:
            await asyncio.wait_for(playing.wait(), .5)
            assert runtime.tts_switch_busy() and player.buffered_ms == 332
            result = await manager.cancel_confirmed(first_item.id)
            await asyncio.wait_for(first_item.task, .5)
            assert result["playback_outcome"] == "stopped"
            assert first_item.ticket.released and runtime_operations(runtime).holds == 0
            assert not manager.busy
            following = manager._new("minimax_preview", {"model": "speech-2.8-turbo"},
                                     following_preview, require_library=False)
            second_item = manager._items[following["operation_id"]]
            await asyncio.wait_for(next_prepared.wait(), .5)
            await asyncio.wait_for(second_item.task, .5)
            assert manager.get(second_item.id)["state"] == "succeeded"
            assert not runtime.tts_switch_busy() and player.buffered_ms == 0
            assert player._active_turn is None
            assert runtime.remote_playback_is_bound(first_item.id)
            assert runtime.remote_playback_snapshot(first_item.id)["buffered_ms"] == 332
        finally:
            for item in (first_item, second_item):
                if item is not None and not item.task.done():
                    item.task.cancel()
                    await asyncio.gather(item.task, return_exceptions=True)
            await outbox.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("boundary", ["confirmed_stop", "unknown_stop", "successor"])
def test_delayed_remote_enqueue_cannot_restore_a_revoked_player_owner(boundary):
    from voice_terminal.audio.player import PcmPlayer, PlaybackSnapshot

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()

        async def route(key, _rate, _pcm):
            if key == "old":
                entered.set()
                await release.wait()
            return True

        async def stop(key):
            if boundary == "unknown_stop":
                raise PlaybackOutcomeUnknown("device stop receipt unavailable")
            return PlaybackSnapshot(key, 2000, 1700, 332, 1668, True, 1.7, precision="device_time")

        player = PcmPlayer(sample_rate=16000, channels=1, output_device=None)
        player.configure_remote_output(enqueue=route, is_bound=lambda _: True,
            progress=lambda _: {"buffered_ms":332}, buffered_ms=lambda _: 332,
            wait_until_complete=AsyncMock(), finish_stream=AsyncMock(),
            transactions=lambda _: SimpleNamespace(stop_and_snapshot_confirmed=stop))
        player.allow("old")
        producer = asyncio.create_task(player.enqueue_async("old", b"\x01\x00" * 320))
        await asyncio.wait_for(entered.wait(), .5)
        if boundary == "successor":
            player.allow("new")
            await player.enqueue_async("new", b"\x02\x00" * 320)
        elif boundary == "unknown_stop":
            with pytest.raises(PlaybackOutcomeUnknown):
                await player.stop_and_snapshot_confirmed("old")
        else:
            await player.stop_and_snapshot_confirmed("old")
        release.set()
        await asyncio.wait_for(producer, .5)
        expected = {"confirmed_stop":None, "unknown_stop":"old", "successor":"new"}[boundary]
        assert player._active_turn == player._remote_active_key == player._allowed_key == expected
        assert player.buffered_ms == (0 if expected is None else 332)

    asyncio.run(scenario())


def _frame(**overrides) -> PlaybackMediaFrame:
    values = {
        "device_id": "device-a",
        "delivery_device_id": "device-a",
        "core_session_id": "core-a",
        "connection_generation": 2,
        "executor_generation": 3,
        "interaction_generation": 4,
        "stream_id": "media-a",
        "playback_key": "speech-a",
        "sequence": 0,
        "start_sample": 0,
        "sample_count": 320,
        "sample_rate": 16_000,
        "host_send_time_us": 1_234_000,
        "payload": b"\x01\x00" * 320,
    }
    values.update(overrides)
    return PlaybackMediaFrame(**values)


def test_device_acceptance_does_not_free_playback_buffer_credit() -> None:
    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a",
        )
        await outbox.enqueue("speech-a", 16_000, bytes(32_000))
        count = MAX_DEVICE_PLAYBACK_BUFFER_MS // 20
        for index in range(count):
            frame = await outbox.next_frame()
            assert frame.sequence == index
            assert outbox.acknowledge(index)
        incoming = asyncio.create_task(outbox.next_frame())
        await asyncio.sleep(0)
        assert not incoming.done()
        assert outbox.record_buffer(count, MAX_DEVICE_PLAYBACK_BUFFER_MS)
        await asyncio.sleep(0)
        assert not incoming.done()
        assert outbox.record_buffer(count, MAX_DEVICE_PLAYBACK_BUFFER_MS - 20)
        frame = await asyncio.wait_for(incoming, 0.5)
        assert frame.sequence == count
        assert outbox.acknowledge(frame.sequence, cancelled=True, reason="output_unavailable")
        assert outbox.failure("speech-a")
        assert outbox.record_buffer(count + 1, 0)
        await outbox.enqueue("speech-b", 16_000, bytes(640))
        frame = await asyncio.wait_for(outbox.next_frame(), 0.5)
        assert frame.playback_key == "speech-b"
        assert frame.sequence == count + 1
        await outbox.close()

    asyncio.run(scenario())


def test_remote_preview_slices_at_frame_aligned_chunk_boundaries() -> None:
    runtime = object.__new__(SessionRuntime)
    runtime._remote_playback_bindings = {}
    runtime.device_registry = SimpleNamespace(active=SimpleNamespace(device_id="device-a"))
    runtime.enqueue_remote_playback = AsyncMock()
    pcm = b"\x01\x02" * 48_000
    assert asyncio.run(runtime._enqueue_player_audio("preview", 16_000, pcm))
    calls = runtime.enqueue_remote_playback.await_args_list
    assert [len(call.args[2]) for call in calls] == [64_000, 32_000]
    assert b"".join(call.args[2] for call in calls) == pcm
    assert all(call.kwargs == {"delivery_device_id": "device-a"} for call in calls)


def test_opus_finish_keeps_receiving_playback_progress_while_waiting_for_credit() -> None:
    library = find_opus_library()
    if library is None:
        pytest.skip("固定 libopus 运行库未准备")
    with OpusEncoder(48_000, 64_000, library_path=library) as encoder:
        pre_skip = encoder.lookahead_samples

    async def scenario() -> None:
        lease = InteractionLease("device-a", interaction_generation=4, connection_generation=2, executor_generation=3)
        key = "speech-opus"
        outbox = RemotePlaybackOutbox(
            device_id=lease.device_id, core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a",
            downlink_codec="opus", downlink_encoder_pre_skip_samples=pre_skip, max_frames=1,
        )
        runtime = object.__new__(SessionRuntime)
        runtime._remote_playback_bindings = {key: (lease.device_id, outbox)}
        runtime._remote_playback_outboxes = {lease.device_id: outbox}
        runtime._remote_playback_progress = {}
        runtime._remote_playback_finished = set()
        runtime._remote_playback_lock = asyncio.Lock()
        runtime.device_registry = SimpleNamespace(accepts=lambda candidate: candidate == lease)
        runtime.player = None

        enqueue = asyncio.create_task(outbox.enqueue(key, 48_000, bytes(3840)))
        first = await outbox.next_frame()
        assert outbox.acknowledge(first.sequence)
        second = await outbox.next_frame()
        await enqueue
        finish = asyncio.create_task(runtime.finish_remote_playback(key))
        await asyncio.sleep(0)
        assert not finish.done()
        assert await asyncio.wait_for(runtime.record_remote_playback_progress(lease, "media-a", {
            "playback_key": key, "receipt_sequence": 1, "sequence": first.sequence,
            "enqueued_ms": 13, "played_ms": 4, "buffered_ms": 9, "output_estimated_ms": 4,
            "device_time_us": 100_000, "precision": "device_time", "started": True,
        }), 0.5)
        assert outbox.acknowledge(second.sequence)
        tail = await asyncio.wait_for(outbox.next_frame(), 0.5)
        assert isinstance(tail, PlaybackMediaFrame) and tail.sample_count == pre_skip
        assert outbox.acknowledge(tail.sequence)
        assert await asyncio.wait_for(finish, 0.5)
        stream_end = await outbox.next_frame()
        assert isinstance(stream_end, PlaybackStreamEnd) and stream_end.end_sample == 1920
        outbox.mark_stream_end_sent(stream_end)
        await outbox.close()

    asyncio.run(scenario())


def test_playback_media_frame_round_trip_preserves_fixed_delivery_and_pcm() -> None:
    frame = _frame()
    decoded = decode_playback_frame(encode_playback_frame(frame))
    assert decoded == frame
    assert decoded.delivery_device_id == "device-a"
    assert decoded.playback_key == "speech-a"
    assert len(decoded.payload) == decoded.sample_count * 2

    encoded = encode_playback_frame(frame)
    header_length = struct.unpack_from("!I", encoded)[0]
    header = json.loads(encoded[4:4 + header_length])
    del header["audio_codec"]
    legacy_header = json.dumps(header, separators=(",", ":")).encode("utf-8")
    legacy = struct.pack("!I", len(legacy_header)) + legacy_header + encoded[4 + header_length:]
    assert decode_playback_frame(legacy) == frame


def test_playback_media_opus_frame_preserves_valid_sample_mapping() -> None:
    frame = _frame(
        audio_codec="opus", sample_rate=48_000, sample_count=648, payload=bytes([0x5a]) * 500,
    )
    decoded = decode_playback_frame(encode_playback_frame(frame))
    assert decoded == frame
    assert decoded.sample_count == 648
    assert decoded.sample_rate == 48_000
    assert decoded.payload == frame.payload
    for overrides in (
        {"sample_rate": 32_000},
        {"sample_count": 961},
        {"payload": b""},
        {"payload": bytes([0x5a]) * 1276},
    ):
        values = {
            "audio_codec": "opus", "sample_rate": 48_000,
            "sample_count": 648, "payload": bytes([0x5a]) * 500,
        }
        values.update(overrides)
        with pytest.raises(MediaProtocolError):
            encode_playback_frame(_frame(**values))


@pytest.mark.parametrize("overrides", [
    {"delivery_device_id": "device-b"},
    {"sample_rate": 22_050},
    {"sample_count": 321},
    {"payload": b"\x00"},
    {"interaction_generation": 0},
])
def test_playback_media_frame_rejects_invalid_identity_format_or_generation(overrides: dict) -> None:
    with pytest.raises(MediaProtocolError):
        encode_playback_frame(_frame(**overrides))


def test_remote_playback_outbox_splits_frames_and_preserves_per_key_sample_positions() -> None:
    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a", max_frames=3,
        )
        assert await outbox.enqueue("speech-a", 16_000, b"\x01\x00" * 480) == 30
        assert await outbox.finish_key("speech-a")
        first = await outbox.next_frame()
        second = await outbox.next_frame()
        assert first is not None and second is not None
        assert (first.sequence, first.start_sample, first.sample_count) == (0, 0, 320)
        assert (second.sequence, second.start_sample, second.sample_count) == (1, 320, 160)
        assert len(second.payload) == 320
        stream_end = await outbox.next_frame()
        assert isinstance(stream_end, PlaybackStreamEnd)
        assert (stream_end.playback_key, stream_end.end_sample, stream_end.sample_rate) == ("speech-a", 480, 16_000)
        outbox.mark_stream_end_sent(stream_end)

        await outbox.enqueue("speech-b", 24_000, b"\x02\x00" * 480)
        third = await outbox.next_frame()
        assert third is not None
        assert (third.sequence, third.playback_key, third.start_sample, third.sample_count) == (
            2, "speech-b", 0, 480,
        )
        await outbox.close()
        assert await outbox.next_frame() is None

    asyncio.run(scenario())


def test_remote_pcm_framing_spans_provider_chunks_without_changing_samples() -> None:
    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a", max_frames=64,
        )
        pcm = bytes(index % 251 for index in range(20_498))
        assert await outbox.enqueue("speech-a", 32_000, pcm[:2048]) == 32
        # The first full frame leaves immediately; the 12 ms tail remains
        # pending and must join the next provider chunk instead of becoming IPC.
        first = await outbox.next_frame()
        assert first is not None and first.sample_count == 640
        assert outbox.pending_ms_for_key("speech-a") == 32
        assert outbox.acknowledge(first.sequence)
        assert outbox.pending_ms_for_key("speech-a") == 12
        for offset in range(2048, len(pcm), 2048):
            await outbox.enqueue("speech-a", 32_000, pcm[offset:offset + 2048])
        assert await outbox.finish_key("speech-a")
        frames = [first]
        while outbox.pending_frames():
            frame = await outbox.next_frame()
            assert frame is not None
            frames.append(frame)
            assert outbox.acknowledge(frame.sequence)
        assert len(frames) == 17
        assert all(frame.sample_count == 640 for frame in frames[:-1])
        assert frames[-1].sample_count == 9
        assert [frame.start_sample for frame in frames] == list(range(0, len(pcm) // 2, 640))
        assert b"".join(frame.payload for frame in frames) == pcm
        stream_end = await outbox.next_frame()
        assert isinstance(stream_end, PlaybackStreamEnd) and stream_end.end_sample == len(pcm) // 2
        outbox.mark_stream_end_sent(stream_end)
        assert outbox.enqueued_ms_for_key("speech-a") == len(pcm) * 1000 // 64_000
        assert not outbox.has_pending_audio("speech-a")
        await outbox.close()

    asyncio.run(scenario())


def test_remote_pcm_tails_stay_with_their_key_and_cancel_never_flushes_old_audio() -> None:
    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a", max_frames=4,
        )
        await outbox.enqueue("cancelled", 16_000, b"\x01\x00" * 100)
        await outbox.enqueue("successor", 24_000, b"\x02\x00" * 120)
        assert outbox.pending_frames() == 0
        assert outbox.has_audio_for_key("cancelled")
        assert outbox.has_pending_audio("cancelled")
        assert not outbox.forget_settled_key("cancelled")
        outbox.fail("cancelled", "stopped")
        assert not outbox.has_pending_audio("cancelled")
        assert await outbox.finish_key("cancelled")
        assert await outbox.finish_key("successor")
        frame = await outbox.next_frame()
        assert frame is not None and frame.playback_key == "successor"
        assert (frame.sample_rate, frame.sample_count, frame.start_sample) == (24_000, 120, 0)
        assert frame.payload == b"\x02\x00" * 120
        assert outbox.pending_frames() == 0
        assert outbox.forget_settled_key("cancelled")
        await outbox.close()

    asyncio.run(scenario())


def test_player_abort_retires_remote_pcm_tail_without_waiting_for_output_or_losing_binding() -> None:
    from voice_terminal.audio.player import PcmPlayer

    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a", max_frames=1,
        )
        runtime = object.__new__(SessionRuntime)
        runtime._remote_playback_lock = asyncio.Lock()
        runtime._remote_playback_bindings = {"cancelled": ("device-a", outbox)}
        runtime._remote_playback_finished = set()
        player = PcmPlayer(sample_rate=16_000, channels=1, output_device=None)
        finish = AsyncMock(wraps=runtime.finish_remote_playback)
        wait = AsyncMock()
        player.configure_remote_output(
            enqueue=AsyncMock(), is_bound=runtime.remote_playback_is_bound,
            progress=lambda _key: None, buffered_ms=lambda _key: 0,
            wait_until_complete=wait, finish_stream=finish,
            transactions=lambda _key: None, abort_stream=runtime.terminate_remote_playback,
        )
        await outbox.enqueue("cancelled", 16_000, b"\x01\x00" * 160)
        assert outbox.pending_ms_for_key("cancelled") == 10
        await asyncio.wait_for(player.abort_stream_async("cancelled"), 0.5)
        assert "cancelled" in runtime._remote_playback_finished
        assert runtime.remote_playback_is_bound("cancelled")
        assert outbox.failure("cancelled")
        assert not outbox.has_pending_audio("cancelled")
        assert outbox.pending_frames() == 0
        assert outbox.forget_settled_key("cancelled")
        finish.assert_not_awaited()
        wait.assert_not_awaited()
        await outbox.close()

    asyncio.run(scenario())


def test_opus_downlink_resamples_and_maps_encoder_delay_and_tail_samples() -> None:
    library = find_opus_library()
    if library is None:
        pytest.skip("固定 libopus 运行库未准备")
    try:
        import soxr  # noqa: F401
    except ImportError:
        pytest.skip("固定 soxr 重采样组件未准备")
    with OpusEncoder(48_000, 64_000, library_path=library) as probe:
        pre_skip = probe.lookahead_samples

    async def scenario() -> None:
        source_rate = 32_000
        source_samples = 32_000
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a",
            downlink_codec="opus", downlink_encoder_pre_skip_samples=pre_skip,
            max_frames=64,
        )
        pcm = b"\x01\x00" * source_samples
        assert await outbox.enqueue("speech-opus", source_rate, pcm) == 1_000
        stream = outbox._opus_streams_by_key["speech-opus"]
        assert await outbox.finish_key("speech-opus")
        expected_samples = stream.total_samples
        assert expected_samples == 48_000

        assert outbox.enqueued_ms_for_key("speech-opus") == 0
        frames = []
        for _ in range(outbox.pending_frames()):
            frame = await outbox.next_frame()
            assert frame is not None and outbox.acknowledge(frame.sequence)
            assert outbox.record_buffer(frame.sequence + 1, 0)
            frames.append(frame)
        assert frames and all(frame is not None for frame in frames)
        valid_samples = 0
        next_sample = 0
        decoded_sample_count = 0
        with OpusDecoder(48_000, library_path=library) as decoder:
            for index, frame in enumerate(frames):
                assert frame is not None
                assert frame.audio_codec == "opus"
                assert frame.sample_rate == 48_000
                assert frame.start_sample == next_sample
                assert 0 < frame.sample_count <= 960
                next_sample += frame.sample_count
                valid_samples += frame.sample_count
                decoded = decoder.decode(frame.payload)
                decoded_samples = len(decoded) // 2
                decoded_sample_count += decoded_samples
                if index == 0:
                    assert frame.sample_count == 960 - pre_skip
        assert valid_samples == expected_samples
        assert decoded_sample_count - pre_skip >= valid_samples
        assert outbox.enqueued_ms_for_key("speech-opus") == 1_000
        stream_end = await outbox.next_frame()
        assert isinstance(stream_end, PlaybackStreamEnd)
        assert (stream_end.end_sample, stream_end.sample_rate) == (valid_samples, 48_000)
        outbox.mark_stream_end_sent(stream_end)
        await outbox.close()

    asyncio.run(scenario())


def test_opus_short_stream_waits_for_finish_and_reports_exact_valid_samples() -> None:
    library = find_opus_library()
    if library is None:
        pytest.skip("固定 libopus 运行库未准备")
    with OpusEncoder(48_000, 64_000, library_path=library) as probe:
        pre_skip = probe.lookahead_samples

    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a",
            downlink_codec="opus", downlink_encoder_pre_skip_samples=pre_skip,
        )
        await outbox.enqueue("speech-short", 48_000, b"\x01\x00" * 300)
        assert outbox.pending_frames() == 0
        stream = outbox._opus_streams_by_key["speech-short"]
        await outbox.finish_key("speech-short")
        frame = await outbox.next_frame()
        assert frame is not None
        assert frame.audio_codec == "opus"
        assert frame.start_sample == 0
        assert frame.sample_count == stream.total_samples == 300
        with OpusDecoder(48_000, library_path=library) as decoder:
            assert len(decoder.decode(frame.payload)) == 1_920
        assert outbox.acknowledge(frame.sequence)
        assert outbox.enqueued_ms_for_key("speech-short") == 6
        stream_end = await outbox.next_frame()
        assert isinstance(stream_end, PlaybackStreamEnd) and stream_end.end_sample == 300
        outbox.mark_stream_end_sent(stream_end)
        await outbox.close()

    asyncio.run(scenario())


def test_opus_downlink_obeys_the_acknowledged_frame_window_during_finish() -> None:
    library = find_opus_library()
    if library is None:
        pytest.skip("固定 libopus 运行库未准备")
    with OpusEncoder(48_000, 64_000, library_path=library) as probe:
        pre_skip = probe.lookahead_samples

    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a",
            downlink_codec="opus", downlink_encoder_pre_skip_samples=pre_skip,
            max_frames=1,
        )
        publishing = asyncio.create_task(outbox.enqueue("speech-window", 48_000, b"\x02\x00" * 1_920))
        first = await outbox.next_frame()
        assert first is not None and first.sample_count == 960 - pre_skip
        await asyncio.sleep(0)
        assert not publishing.done()
        assert outbox.acknowledge(first.sequence)
        second = await outbox.next_frame()
        assert second is not None and second.sample_count == 960
        assert outbox.acknowledge(second.sequence)
        assert await publishing == 40

        finishing = asyncio.create_task(outbox.finish_key("speech-window"))
        tail = await outbox.next_frame()
        assert tail is not None and tail.sample_count == pre_skip
        assert outbox.acknowledge(tail.sequence)
        assert await finishing
        stream_end = await outbox.next_frame()
        assert isinstance(stream_end, PlaybackStreamEnd) and stream_end.end_sample == 1920
        outbox.mark_stream_end_sent(stream_end)
        assert outbox.enqueued_ms_for_key("speech-window") == 40
        await outbox.close()

    asyncio.run(scenario())


def test_remote_playback_outbox_waits_for_capacity_instead_of_dropping_audio() -> None:
    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a", max_frames=1,
        )
        publish = asyncio.create_task(outbox.enqueue("speech-a", 16_000, b"\x00\x00" * 960))
        first = await outbox.next_frame()
        assert first is not None and first.sequence == 0
        await asyncio.sleep(0)
        assert not publish.done()
        assert outbox.acknowledge(0)
        second = await outbox.next_frame()
        assert second is not None and second.sequence == 1
        assert not publish.done()
        assert outbox.acknowledge(1)
        third = await outbox.next_frame()
        assert third is not None and third.sequence == 2
        assert outbox.acknowledge(2)
        assert await publish == 60
        await outbox.close()

    asyncio.run(scenario())


def test_stream_end_is_ordered_but_does_not_consume_audio_sequence_or_credit() -> None:
    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a", max_frames=1,
        )
        await outbox.enqueue("speech-a", 16_000, bytes(640))
        finishing = asyncio.create_task(outbox.finish_key("speech-a"))
        await asyncio.sleep(0)
        assert not finishing.done()  # EOF 不能越过仍在队列中的音频。
        first = await outbox.next_frame()
        assert isinstance(first, PlaybackMediaFrame) and first.sequence == 0
        assert await finishing
        assert outbox.pending_frames() == 0  # EOF 不计作音频帧。
        stream_end = await outbox.next_frame()
        assert isinstance(stream_end, PlaybackStreamEnd) and stream_end.end_sample == 320
        assert stream_end.control()["type"] == "media.playback.finish"
        assert "sequence" not in stream_end.control()
        outbox.mark_stream_end_sent(stream_end)
        # 接纳回执还未返回；EOF 自身不等待回执，也不能释放音频窗口。
        following = asyncio.create_task(outbox.enqueue("speech-b", 16_000, bytes(640)))
        await asyncio.sleep(0)
        assert not following.done()
        assert outbox.acknowledge(first.sequence)
        assert await following == 20
        second = await outbox.next_frame()
        assert isinstance(second, PlaybackMediaFrame) and second.sequence == 1
        assert second.playback_key == "speech-b"
        await outbox.close()

    asyncio.run(scenario())


def test_abort_discards_queued_stream_end_and_close_wakes_blocked_end() -> None:
    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a", max_frames=1,
        )
        await outbox.enqueue("speech-a", 16_000, bytes(640))
        first = await outbox.next_frame()
        assert isinstance(first, PlaybackMediaFrame)
        assert await outbox.finish_key("speech-a")
        outbox.fail("speech-a", "stopped")
        assert outbox.acknowledge(first.sequence, cancelled=True)
        assert outbox.forget_settled_key("speech-a")
        await outbox.enqueue("speech-b", 16_000, bytes(640))
        second = await outbox.next_frame()
        assert isinstance(second, PlaybackMediaFrame) and second.playback_key == "speech-b"
        assert second.sequence == 1
        assert outbox.acknowledge(second.sequence)
        await outbox.enqueue("speech-c", 16_000, bytes(640))
        blocked_end = asyncio.create_task(outbox.finish_key("speech-c"))
        await asyncio.sleep(0)
        assert not blocked_end.done()
        await outbox.close()
        assert await asyncio.wait_for(blocked_end, 0.5) is False
        assert await outbox.next_frame() is None

    asyncio.run(scenario())


def test_remote_playback_outbox_advances_only_on_matching_fifo_device_acceptance() -> None:
    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a", max_frames=1,
        )
        publish = asyncio.create_task(outbox.enqueue("speech-a", 16_000, b"\x00\x00" * 640))
        first = await outbox.next_frame()
        assert first is not None and first.sequence == 0
        assert outbox.enqueued_ms_for_key("speech-a") == 0
        assert outbox.pending_ms_for_key("speech-a") == 20
        assert not outbox.acknowledge(1)
        assert outbox.acknowledge(0)
        assert outbox.enqueued_ms_for_key("speech-a") == 20
        assert outbox.pending_ms_for_key("speech-a") == 0
        second = await outbox.next_frame()
        assert second is not None and second.sequence == 1
        assert outbox.enqueued_ms_for_key("speech-a") == 20
        assert outbox.pending_ms_for_key("speech-a") == 20
        assert not outbox.acknowledge(0)
        assert outbox.acknowledge(1)
        assert outbox.enqueued_ms_for_key("speech-a") == 40
        assert await publish == 40
        await outbox.close()

    asyncio.run(scenario())


def test_remote_playback_outbox_forgets_only_keys_without_pending_device_receipts() -> None:
    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a", max_frames=1,
        )
        enqueue = asyncio.create_task(outbox.enqueue("speech-a", 16_000, b"\x00\x00" * 320))
        frame = await outbox.next_frame()
        assert frame is not None
        assert outbox.forget_settled_key("speech-a") is False
        assert outbox.acknowledge(frame.sequence)
        assert await enqueue == 20
        receipt = {
            "playback_key": "speech-a", "receipt_sequence": 1, "sequence": 0,
            "enqueued_ms": 20, "played_ms": 20, "buffered_ms": 0,
            "output_estimated_ms": 20, "started": True,
            "device_time_us": 1_000_000, "precision": "device_time",
        }
        assert outbox.record_progress(receipt)
        assert outbox.forget_settled_key("speech-a") is False
        assert await outbox.finish_key("speech-a") is True
        assert outbox.forget_settled_key("speech-a") is False
        stream_end = await outbox.next_frame()
        assert isinstance(stream_end, PlaybackStreamEnd)
        outbox.mark_stream_end_sent(stream_end)
        assert outbox.forget_settled_key("speech-a") is False
        assert outbox.record_progress({**receipt, "receipt_sequence": 2, "input_finished": True,
                                       "samples": native_samples("speech-a")})
        assert outbox.forget_settled_key("speech-a") is True
        assert outbox.enqueued_ms_for_key("speech-a") == 0
        assert outbox.pending_ms_for_key("speech-a") == 0
        assert outbox.progress("speech-a") is None
        await outbox.close()

    asyncio.run(scenario())


def test_cancelled_device_frame_does_not_count_toward_expected_output_duration() -> None:
    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a", max_frames=1,
        )
        first_write = asyncio.create_task(outbox.enqueue("speech-a", 16_000, b"\x01\x00" * 320))
        first = await outbox.next_frame()
        assert first is not None and first.start_sample == 0
        assert outbox.acknowledge(first.sequence, cancelled=True)
        assert await first_write == 20
        assert outbox.enqueued_ms_for_key("speech-a") == 0

        second_write = asyncio.create_task(outbox.enqueue("speech-a", 16_000, b"\x02\x00" * 320))
        second = await outbox.next_frame()
        assert second is not None and second.start_sample == 320
        assert outbox.acknowledge(second.sequence)
        assert await second_write == 20
        assert outbox.enqueued_ms_for_key("speech-a") == 20
        assert outbox.pending_ms_for_key("speech-a") == 0
        await outbox.close()

    asyncio.run(scenario())


def test_finished_outbox_key_rejects_late_audio_and_cannot_be_forgotten_while_pending() -> None:
    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a", max_frames=1,
        )
        publishing = asyncio.create_task(outbox.enqueue("speech-finished", 16_000, b"\x00\x00" * 320))
        first = await outbox.next_frame()
        assert first is not None
        assert await outbox.finish_key("speech-finished") is True
        with pytest.raises(RuntimeError, match="已结束"):
            await outbox.enqueue("speech-finished", 16_000, b"\x00\x00" * 320)
        assert outbox.forget_settled_key("speech-finished") is False
        assert outbox.acknowledge(first.sequence)
        assert await publishing == 20
        assert await outbox.finish_key("speech-finished") is True
        assert outbox.forget_settled_key("speech-finished") is False
        stream_end = await outbox.next_frame()
        assert isinstance(stream_end, PlaybackStreamEnd)
        outbox.mark_stream_end_sent(stream_end)
        assert outbox.record_progress({
            "playback_key": "speech-finished", "receipt_sequence": 1, "sequence": first.sequence,
            "enqueued_ms": 20, "played_ms": 20, "buffered_ms": 0, "output_estimated_ms": 20,
            "started": True, "device_time_us": 1_000_000, "precision": "device_time", "input_finished": True,
            "samples": native_samples("speech-finished"),
        })
        assert outbox.forget_settled_key("speech-finished") is True
        await outbox.close()

    asyncio.run(scenario())


def test_stopped_remote_previews_discard_late_audio_and_reclaim_binding_capacity() -> None:
    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id='device-a', core_session_id='core-a', connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id='media-a', max_frames=4,
        )
        runtime = object.__new__(SessionRuntime)
        runtime._remote_playback_lock = asyncio.Lock()
        runtime._remote_playback_bindings = {}
        runtime._remote_playback_finished = set()
        runtime._remote_playback_progress = {}
        runtime._remote_client_tts_progress = {}
        for index in range(260):
            key = f'cancelled-preview-{index}'
            runtime._reserve_remote_playback_binding()
            runtime._remote_playback_bindings[key] = ('device-a', outbox)
            await outbox.enqueue(key, 16000, b'\x00\x10' * 320)
            frame = await outbox.next_frame()
            assert frame is not None
            if index % 2 == 0:
                await outbox.finish_key(key)  # 已生成完但设备尚未播完时，也必须丢弃后续发送。
            assert await runtime.terminate_remote_playback(key)
            assert key in runtime._remote_playback_finished
            assert runtime._remote_playback_bindings[key] == ('device-a', outbox)
            with pytest.raises(RuntimeError, match='已经停止'):
                await outbox.enqueue(key, 16000, b'\x00\x10' * 320)
            assert not outbox.forget_settled_key(key)  # 未确认的在途帧继续保护。
            assert outbox.acknowledge(frame.sequence, cancelled=True)
            assert outbox.record_buffer(frame.sequence + 1, 0)  # 模拟设备停止后的零缓冲回执。
        assert len(runtime._remote_playback_bindings) <= 256
        # 终结未发送片段时只丢弃，不调用会生成编码尾音的 finish_key（正常结束）。
        await outbox.enqueue('queued-cancel', 16000, b'\x00\x10' * 320)
        runtime._remote_playback_bindings['queued-cancel'] = ('device-a', outbox)
        assert await runtime.terminate_remote_playback('queued-cancel')
        await outbox.enqueue('new-preview', 16000, b'\x00\x20' * 320)
        next_frame = await outbox.next_frame()
        assert next_frame is not None and next_frame.playback_key == 'new-preview'
        assert not outbox.has_pending_audio('queued-cancel')
        await outbox.close()
    asyncio.run(scenario())


def test_remote_output_waiter_does_not_finish_while_network_frames_are_unacknowledged() -> None:
    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a",
        )
        await outbox.enqueue("speech-pending", 16_000, b"\x00\x00" * 320)
        runtime = object.__new__(SessionRuntime)
        runtime._remote_playback_bindings = {"speech-pending": ("device-a", outbox)}
        runtime._remote_playback_finished = {"speech-pending"}
        runtime._remote_client_tts_progress = {}  # _remote_client_tts_progress（客户端直放时钟快照）。
        runtime.device_registry = SimpleNamespace(connection=lambda _device: SimpleNamespace(
            connected=True, connection_generation=2, executor_generation=3,
        ))
        runtime._remote_playback_progress = {"speech-pending": {
            "enqueued_ms": 0, "played_ms": 0, "buffered_ms": 0,
            "output_estimated_ms": 0, "started": True, "precision": "device_time",
        }}
        with pytest.raises(PlaybackOutcomeUnknown, match="期限内"):
            await runtime.wait_remote_playback_output("speech-pending", 0.001)
        await outbox.close()

    asyncio.run(scenario())


def test_empty_remote_playback_finishes_without_receipt_and_releases_binding() -> None:
    async def scenario() -> None:
        from voice_terminal.devices.registry import InteractionLease

        lease = InteractionLease(
            device_id="device-a", connection_generation=2,
            executor_generation=3, interaction_generation=4,
        )
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a",
        )
        runtime = object.__new__(SessionRuntime)
        runtime._remote_playback_lock = asyncio.Lock()
        runtime._remote_playback_bindings = {"speech-empty": ("device-a", outbox)}
        runtime._remote_playback_finished = set()
        runtime._remote_client_tts_progress = {}  # _remote_client_tts_progress（客户端直放时钟快照）。
        runtime._remote_playback_progress = {}
        runtime.device_registry = SimpleNamespace(connection=lambda _device: SimpleNamespace(
            connected=True, connection_generation=2, executor_generation=3,
        ))
        assert await runtime.finish_remote_playback("speech-empty") is True
        await runtime.wait_remote_playback_output("speech-empty", 0.01)
        assert await runtime.unbind_empty_remote_playback_target("speech-empty", lease) is True
        assert "speech-empty" not in runtime._remote_playback_bindings
        await outbox.close()

    asyncio.run(scenario())


def test_remote_playback_outbox_keeps_only_monotonic_device_clock_progress() -> None:
    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a", max_frames=1,
        )
        enqueue = asyncio.create_task(outbox.enqueue("speech-a", 16_000, b"\x00\x00" * 320))
        frame = await outbox.next_frame()
        assert frame is not None
        assert outbox.acknowledge(frame.sequence)
        assert await enqueue == 20
        receipt = {
            "playback_key": "speech-a", "receipt_sequence": 1, "sequence": 0,
            "enqueued_ms": 20, "played_ms": 5, "buffered_ms": 15,
            "output_estimated_ms": 4, "started": True,
            "device_time_us": 1_000_000, "precision": "device_time",
        }
        assert outbox.record_progress(receipt)
        assert outbox.progress("speech-a") == receipt
        assert not outbox.record_progress({**receipt, "receipt_sequence": 2, "played_ms": 4})
        assert not outbox.record_progress({**receipt, "receipt_sequence": 1, "device_time_us": 1_000_001})
        await outbox.close()

    asyncio.run(scenario())


def test_native_progress_keeps_submillisecond_tail_and_is_decoded_once(monkeypatch) -> None:
    async def scenario():
        import voice_terminal.devices.remote_playback as playback
        outbox = RemotePlaybackOutbox(device_id="device-a", core_session_id="core-a",
            connection_generation=2, executor_generation=3, interaction_generation=4, stream_id="media-a")
        await outbox.enqueue("speech-a", 16000, bytes(642))
        frame = await outbox.next_frame()
        assert outbox.acknowledge(frame.sequence)
        assert await outbox.finish_key("speech-a")
        tail = await outbox.next_frame()
        assert tail.sample_count == 1 and outbox.acknowledge(tail.sequence)
        stream_end = await outbox.next_frame()
        outbox.mark_stream_end_sent(stream_end)
        decode = playback.decode_playback_samples
        calls = []
        def once(value, key):
            calls.append(key)
            return decode(value, key)
        monkeypatch.setattr(playback, "decode_playback_samples", once)
        raw = {"playback_key": "speech-a", "receipt_sequence": 1, "sequence": tail.sequence,
               "enqueued_ms": 20, "played_ms": 20, "buffered_ms": 0,
               "output_estimated_ms": 20, "started": True, "precision": "device_time",
               "device_time_us": 1000000, "input_finished": True,
               "samples": native_samples("speech-a", accepted=321, played=320, output_complete=False)}
        receipt = PlaybackProgress.from_wire(raw)
        assert len(calls) == 1
        assert outbox.record_progress(receipt) and len(calls) == 1
        observed = outbox.progress("speech-a")
        assert observed["played_samples"] == 320 and observed["accepted_samples"] == 321
        assert observed["enqueued_ms"] == observed["output_estimated_ms"] == 20
        assert observed["buffered_ms"] == 0
        assert observed["output_complete"] is False
        assert not outbox.forget_settled_key("speech-a")
        # Exactly completing the old key retires its fact and requires no new
        # request, rounding comparison or buffered-duration completion guess.
        assert outbox.record_progress({**raw, "receipt_sequence": 2,
            "samples": native_samples("speech-a", accepted=321, played=321, device_time_us=1000001)})
        assert outbox.forget_settled_key("speech-a")
        await outbox.close()
    asyncio.run(scenario())


def test_wire_progress_requires_native_facts_and_uses_the_original_media_lease() -> None:
    from voice_terminal.server.http_api import _device_media_playback_progress
    lease = SimpleNamespace(device_id="device-a", connection_generation=2,
                            executor_generation=3, interaction_generation=4)
    raw = {"type": "playback.progress", "protocol_version": PROTOCOL_VERSION, "device_id": "device-a",
           "delivery_device_id": "device-a", "core_session_id": "core-a", "stream_id": "media-a",
           "connection_generation": 2, "executor_generation": 3, "interaction_generation": 4,
           "playback_key": "speech-a", "receipt_sequence": 1, "sequence": 0,
           "enqueued_ms": 20, "played_ms": 20, "buffered_ms": 0, "output_estimated_ms": 20,
           "started": True, "precision": "device_time", "device_time_us": 1000000}
    with pytest.raises(MediaProtocolError):
        _device_media_playback_progress(raw, lease=lease, core_session_id="core-a", stream_id="media-a")
    raw["samples"] = native_samples("speech-a")
    receipt = _device_media_playback_progress(raw, lease=lease, core_session_id="core-a", stream_id="media-a")
    assert isinstance(receipt, PlaybackProgress) and receipt["played_samples"] == 320
    with pytest.raises(ValueError, match="租约"):
        _device_media_playback_progress({**raw, "interaction_generation": 5}, lease=lease,
                                       core_session_id="core-a", stream_id="media-a")


def test_output_progress_wait_reuses_the_existing_buffer_event() -> None:
    async def scenario():
        outbox = RemotePlaybackOutbox(device_id="device-a", core_session_id="core-a",
            connection_generation=2, executor_generation=3, interaction_generation=4, stream_id="media-a")
        waiter = asyncio.create_task(outbox.wait_output_progress(1))
        await asyncio.sleep(0)
        outbox.notify_output_progress()
        assert await waiter is True
        assert await outbox.wait_output_progress(.001) is False
        await outbox.close()
    asyncio.run(scenario())


def test_remote_output_waiter_requires_a_drained_device_clock_snapshot() -> None:
    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a",
        )
        connection = SimpleNamespace(
            connected=True, connection_generation=2, executor_generation=3,
        )
        runtime = object.__new__(SessionRuntime)
        runtime._remote_playback_bindings = {"speech-a": ("device-a", outbox)}
        runtime._remote_playback_finished = set()
        runtime._remote_client_tts_progress = {}  # _remote_client_tts_progress（客户端直放时钟快照）。
        runtime.device_registry = SimpleNamespace(connection=lambda _device: connection)
        await outbox.enqueue("speech-a", 16_000, b"\x00\x00" * 320)
        frame = await outbox.next_frame()
        assert isinstance(frame, PlaybackMediaFrame) and outbox.acknowledge(frame.sequence)
        receipt = {
            "playback_key": "speech-a", "receipt_sequence": 1, "sequence": frame.sequence,
            "enqueued_ms": 20, "played_ms": 20, "buffered_ms": 0,
            "output_estimated_ms": 20, "started": True, "precision": "device_time", "device_time_us": 1_000_000,
        }
        assert not outbox.record_progress({**receipt, "input_finished": True})
        assert outbox.record_progress(receipt)
        runtime._remote_playback_progress = {"speech-a": outbox.progress("speech-a")}
        assert await outbox.finish_key("speech-a")
        runtime._remote_playback_finished.add("speech-a")
        # 旧快照即使已空缓冲且时长达标，也不能在原生处理 EOF 前结算。
        with pytest.raises(PlaybackOutcomeUnknown, match="期限内"):
            await runtime.wait_remote_playback_output("speech-a", 0.001)
        stream_end = await outbox.next_frame()
        assert isinstance(stream_end, PlaybackStreamEnd) and stream_end.end_sample == 320
        outbox.mark_stream_end_sent(stream_end)
        with pytest.raises(PlaybackOutcomeUnknown, match="期限内"):
            await runtime.wait_remote_playback_output("speech-a", 0.001)
        assert outbox.record_progress({**receipt, "receipt_sequence": 2, "input_finished": True,
                                       "samples": native_samples("speech-a")})
        runtime._remote_playback_progress["speech-a"] = outbox.progress("speech-a")
        await runtime.wait_remote_playback_output("speech-a", 0.01)

        runtime._remote_playback_progress["speech-a"] = {
            "enqueued_ms": 20, "played_ms": 0, "buffered_ms": 20,
            "output_estimated_ms": 0, "started": True, "precision": "device_time", "input_finished": True,
        }
        with pytest.raises(PlaybackOutcomeUnknown, match="期限内"):
            await runtime.wait_remote_playback_output("speech-a", 0.001)
        assert runtime.remote_playback_buffered_ms("speech-a") == 20
        await outbox.close()
        assert runtime.remote_playback_is_bound("speech-a")
        assert runtime.remote_playback_buffered_ms("speech-a") == 0
        assert runtime.remote_playback_snapshot("speech-a")["buffered_ms"] == 20

    asyncio.run(scenario())


def test_remote_waiter_preserves_44583_samples_and_wakes_on_the_final_fact() -> None:
    async def scenario():
        outbox = RemotePlaybackOutbox(device_id="device-a", core_session_id="core-a",
            connection_generation=2, executor_generation=3, interaction_generation=4, stream_id="media-a")
        runtime = object.__new__(SessionRuntime)
        runtime._remote_playback_bindings = {"speech-a": ("device-a", outbox)}
        runtime._remote_playback_finished = {"speech-a"}
        runtime._remote_client_tts_progress = {}
        runtime._remote_playback_progress = {}
        runtime.device_registry = SimpleNamespace(connection=lambda _device:
            SimpleNamespace(connection_generation=2, executor_generation=3))

        async def send_audio():
            await outbox.enqueue("speech-a", 32_000, bytes(44_583 * 2))
            await outbox.finish_key("speech-a")

        producer = asyncio.create_task(send_audio())
        while True:
            frame = await outbox.next_frame()
            if isinstance(frame, PlaybackStreamEnd):
                outbox.mark_stream_end_sent(frame)
                break
            assert outbox.acknowledge(frame.sequence)
            assert outbox.record_buffer(frame.sequence + 1, 0)
        await producer
        assert outbox.enqueued_samples_for_key("speech-a") == 44_583
        # Both positions display as 1393 ms. Only the source sample endpoint
        # distinguishes a consumed tail from seven samples still pending.
        partial = native_samples("speech-a", accepted=44_583, played=44_576,
            output_complete=False, sample_rate=32_000)
        from voice_terminal.devices.playback_samples import decode_playback_samples
        runtime._remote_playback_progress["speech-a"] = decode_playback_samples(partial, "speech-a").progress()
        waiter = asyncio.create_task(runtime.wait_remote_playback_output("speech-a", 1))
        await asyncio.sleep(0)
        assert not waiter.done()
        final = native_samples("speech-a", accepted=44_583, played=44_583, sample_rate=32_000)
        runtime._remote_playback_progress["speech-a"] = decode_playback_samples(final, "speech-a").progress()
        outbox.notify_output_progress()
        await asyncio.wait_for(waiter, .2)
        await outbox.close()
    asyncio.run(scenario())


def test_finished_remote_playback_key_rejects_late_audio() -> None:
    async def scenario() -> None:
        outbox = RemotePlaybackOutbox(
            device_id="device-a", core_session_id="core-a", connection_generation=2,
            executor_generation=3, interaction_generation=4, stream_id="media-a",
        )
        runtime = object.__new__(SessionRuntime)
        runtime._remote_playback_lock = asyncio.Lock()
        runtime._remote_playback_bindings = {"speech-a": ("device-a", outbox)}
        runtime._remote_playback_finished = {"speech-a"}
        with pytest.raises(RuntimeError, match="已结束"):
            await runtime.enqueue_remote_playback("speech-a", 16_000, b"\x00\x00" * 320)
        assert outbox.pending_ms_for_key("speech-a") == 0
        await outbox.close()

    asyncio.run(scenario())
