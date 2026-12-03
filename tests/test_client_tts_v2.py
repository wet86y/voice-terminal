"""Client direct TTS v2（客户端直放语音协议第 2 版）回归。"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from voice_terminal.devices.client_tts import RemoteClientTtsError, RemoteClientTtsOutbox, RemoteClientTtsSession
from voice_terminal.devices.media_protocol import (
    PROTOCOL_VERSION,
    ClientTtsAudioFrame,
    MediaProtocolError,
    create_tts_control,
    encode_client_tts_audio_frame,
    parse_tts_control,
)
from voice_terminal.devices.registry import InteractionLease


def _lease() -> InteractionLease:
    return InteractionLease(
        device_id="client-a", interaction_generation=4,
        connection_generation=2, executor_generation=3,
    )


def _identity(outbox: RemoteClientTtsOutbox) -> dict[str, object]:
    return {
        "device_id": outbox.lease.device_id,
        "core_session_id": outbox.core_session_id,
        "connection_generation": outbox.lease.connection_generation,
        "executor_generation": outbox.lease.executor_generation,
        "interaction_generation": outbox.lease.interaction_generation,
        "stream_id": outbox.stream_id,
    }


def _receipt(outbox: RemoteClientTtsOutbox, kind: str, **extra):
    return create_tts_control(kind, _identity(outbox), **extra)


def _outbox() -> RemoteClientTtsOutbox:
    return RemoteClientTtsOutbox(lease=_lease(), core_session_id="core-a", stream_id="media-a")


def test_alignment_uses_transaction_origins_and_survives_cache_rollover():
    from voice_terminal.tts.alignment import DeliveryResolver
    async def scenario():
        outbox = _outbox()
        session = RemoteClientTtsSession(runtime=SimpleNamespace(), lease=outbox.lease, outbox=outbox,
            playback_key='alignment', credential='test-key', model='speech-2.8-turbo',
            voice_id='voice', sample_rate=32000, emotion=None)
        auth = await outbox.authorize(playback_key='alignment', credential='test-key')
        await outbox.next_control()
        outbox.accept_control(_receipt(outbox, 'media.tts.authorization_accepted', authorization_id=auth, playback_key='alignment'))
        resolver, cursor = DeliveryResolver(), 0
        def consume():
            nonlocal cursor
            events = session.alignment_events
            offset = max(0, cursor - (session.alignment_event_count - len(events)))
            for event in events[offset:]: resolver.add_provider_alignment(event)
            cursor = session.alignment_event_count
        session.alignment_listener = consume
        for index, text in enumerate('甲乙'):
            state = await outbox.submit(authorization_id=auth, playback_key='alignment', request_id=f'r{index}',
                segment_index=index, playback_start_sample=index * 32000, text=text, model='speech-2.8-turbo',
                voice_id='voice', sample_rate=32000, speed=1, volume=1, emotion=None,
                alignment_listener=lambda value, base=index: session._alignment_received(value, base))
            await outbox.next_control()
            identity = dict(authorization_id=auth, playback_key='alignment', request_id=state.request_id, segment_index=index)
            outbox.accept_control(_receipt(outbox, 'media.tts.accepted', **identity, accepted=True))
            outbox.accept_control(_receipt(outbox, 'media.tts.started', **identity))
            for _ in range(520):
                outbox.accept_control(_receipt(outbox, 'media.tts.alignment', **identity, event='task_continued',
                    sample_cursor=(index + 1) * 32000, generated_samples=32000, sentence_index=0,
                    sentence_start_sample=index * 32000, alignment={'word':text,'start_ms':0,'end_ms':500}))
            outbox.accept_control(_receipt(outbox, 'media.tts.segment_finished', **identity,
                text_chars=1, start_sample=index * 32000, end_sample=(index + 1) * 32000))
        assert cursor == session.alignment_event_count == 1040
        assert len(session.alignment_events) == 512
        assert len(resolver.spans) == 2
        assert [span.start_ms for span in resolver.spans] == [0, 1000]
        result = resolver.resolve({'started':True,'output_estimated_ms':1200}, '甲乙', overlap_start_ms=1100)
        assert result['heard_text'] == '甲' and result['uncertain_text'] == '乙'
        await outbox.close()
    asyncio.run(scenario())


def test_client_tts_segment_with_no_terminal_receipt_expires(monkeypatch) -> None:
    monkeypatch.setattr("voice_terminal.devices.client_tts._SEGMENT_STALL_SECONDS", 0.01)

    async def scenario() -> None:
        session = object.__new__(RemoteClientTtsSession)
        session.outbox = _outbox()
        session.playback_key = "speech-stalled"
        state = SimpleNamespace(finished=asyncio.Event(), segment_finished=asyncio.Event(),
                                reported_generated_samples=0, error=None, cancelled=False)
        session._requests = [state]
        with pytest.raises(RemoteClientTtsError, match="没有继续推进"):
            await asyncio.wait_for(session.wait_for_segment(0), 0.5)
        assert not state.finished.is_set(), "超时后仍需允许正常终态回执或取消请求收尾"

    asyncio.run(scenario())


def test_v2_authorization_is_separate_and_request_has_no_credential() -> None:
    async def scenario():
        outbox = _outbox()
        authorization_id = await outbox.authorize(
            playback_key="speech:1", credential="unit-test-server-key", ttl_ms=60_000,
        )
        grant = await outbox.next_control()
        assert grant["type"] == "media.tts.authorize"
        assert grant["protocol_version"] == PROTOCOL_VERSION
        assert grant["credential"] == "unit-test-server-key"
        assert "fields" not in grant
        outbox.accept_control(_receipt(
            outbox, "media.tts.authorization_accepted",
            authorization_id=authorization_id, playback_key="speech:1",
        ))
        state = await outbox.submit(
            authorization_id=authorization_id, playback_key="speech:1", request_id="request-a",
            segment_index=0, playback_start_sample=0, text="你好。", model="speech-2.8-hd",
            voice_id="voice-a", sample_rate=32_000, speed=1.0, volume=1.0, emotion="calm",
        )
        request = await outbox.next_control()
        assert request["type"] == "media.tts.request"
        assert request["protocol_version"] == PROTOCOL_VERSION
        assert request["playback_key"] == "speech:1"
        assert request["request_id"] == state.request_id
        assert "credential" not in request
        assert "api_key" not in request
        await outbox.close()

    asyncio.run(scenario())


def test_v2_outbox_requires_real_keyed_output_before_completed_receipt() -> None:
    async def scenario():
        outbox = _outbox()
        authorization_id = await outbox.authorize(
            playback_key="speech:2", credential="test-only-key", ttl_ms=60_000,
        )
        await outbox.next_control()
        outbox.accept_control(_receipt(
            outbox, "media.tts.authorization_accepted",
            authorization_id=authorization_id, playback_key="speech:2",
        ))
        state = await outbox.submit(
            authorization_id=authorization_id, playback_key="speech:2", request_id="request-b",
            segment_index=0, playback_start_sample=0, text="听见这句话。", model="speech-2.8-hd",
            voice_id="voice-a", sample_rate=32_000, speed=1.0, volume=1.0, emotion=None,
        )
        await outbox.next_control()
        outbox.accept_control(_receipt(
            outbox, "media.tts.accepted", authorization_id=authorization_id,
            playback_key="speech:2", request_id=state.request_id, segment_index=0, accepted=True,
        ))
        outbox.accept_control(_receipt(
            outbox, "media.tts.started", authorization_id=authorization_id,
            playback_key="speech:2", request_id=state.request_id, segment_index=0,
        ))
        outbox.accept_control(_receipt(
            outbox, "media.tts.segment_finished", authorization_id=authorization_id,
            playback_key="speech:2", request_id=state.request_id, segment_index=0,
            text_chars=6, start_sample=0, end_sample=3_200,
        ))
        outbox.accept_control(_receipt(
            outbox, "media.tts.output_progress", authorization_id=authorization_id,
            playback_key="speech:2", request_id=state.request_id, segment_index=0,
            progress_sequence=1, generated_samples=3_200, accepted_samples=3_200,
            played_samples=1_600, buffered_samples=1_600, output_complete=False, device_time_us=200,
        ))
        assert not state.finished.is_set()
        with pytest.raises(MediaProtocolError, match="设备输出证据"):
            outbox.accept_control(_receipt(
                outbox, "media.tts.completed", authorization_id=authorization_id,
                playback_key="speech:2", request_id=state.request_id, segment_index=0,
                total_samples=3_200, playback_end_sample=3_200, accepted_samples=3_200,
                played_samples=1_600, buffered_samples=1_600, output_complete=False, device_time_us=200,
            ))
        outbox.accept_control(_receipt(
            outbox, "media.tts.output_progress", authorization_id=authorization_id,
            playback_key="speech:2", request_id=state.request_id, segment_index=0,
            progress_sequence=2, generated_samples=3_200, accepted_samples=3_200,
            played_samples=3_200, buffered_samples=0, output_complete=True, device_time_us=300,
        ))
        outbox.accept_control(_receipt(
            outbox, "media.tts.completed", authorization_id=authorization_id,
            playback_key="speech:2", request_id=state.request_id, segment_index=0,
            total_samples=3_200, playback_end_sample=3_200, accepted_samples=3_200,
            played_samples=3_200, buffered_samples=0, output_complete=True, device_time_us=301,
        ))
        assert state.finished.is_set()
        assert outbox.playback_progress("speech:2")["output_complete"] is False
        await outbox.finish("speech:2", authorization_id, 1, 3200)
        assert (await outbox.next_control())["type"] == "media.tts.finish"
        outbox.accept_control(_receipt(outbox, "media.tts.finished", authorization_id=authorization_id,
            playback_key="speech:2", success=True, end_sample=3200, accepted_samples=3200,
            played_samples=3200, buffered_samples=0, output_complete=True, device_time_us=302))
        assert outbox.playback_progress("speech:2") == {
            "sample_rate": 32_000,
            "accepted_samples": 3_200, "played_samples": 3_200, "buffered_samples": 0,
            "output_complete": True, "device_time_us": 302,
        }
        await outbox.close()

    asyncio.run(scenario())


def test_v2_duplicate_producer_stale_generation_and_short_audio_are_rejected() -> None:
    async def scenario():
        outbox = _outbox()
        authorization_id = await outbox.authorize(
            playback_key="speech:3", credential="unit-key", ttl_ms=60_000,
        )
        await outbox.next_control()
        outbox.accept_control(_receipt(
            outbox, "media.tts.authorization_accepted",
            authorization_id=authorization_id, playback_key="speech:3",
        ))
        state = await outbox.submit(
            authorization_id=authorization_id, playback_key="speech:3", request_id="request-c",
            segment_index=0, playback_start_sample=0, text="你好。", model="speech-2.8-hd",
            voice_id="voice-a", sample_rate=32_000, speed=1.0, volume=1.0, emotion=None,
        )
        await outbox.next_control()
        with pytest.raises(RemoteClientTtsError):
            await outbox.submit(
                authorization_id=authorization_id, playback_key="speech:3", request_id="request-c2",
                segment_index=0, playback_start_sample=0, text="你好。", model="speech-2.8-hd",
                voice_id="voice-a", sample_rate=32_000, speed=1.0, volume=1.0, emotion=None,
            )
        stale = _receipt(
            outbox, "media.tts.started", authorization_id=authorization_id,
            playback_key="speech:3", request_id=state.request_id, segment_index=0,
        )
        stale["interaction_generation"] = 5
        with pytest.raises(MediaProtocolError, match="身份"):
            outbox.accept_control(stale)
        outbox.accept_control(_receipt(
            outbox, "media.tts.accepted", authorization_id=authorization_id,
            playback_key="speech:3", request_id=state.request_id, segment_index=0, accepted=True,
        ))
        outbox.accept_control(_receipt(
            outbox, "media.tts.started", authorization_id=authorization_id,
            playback_key="speech:3", request_id=state.request_id, segment_index=0,
        ))
        with pytest.raises(MediaProtocolError, match="最小音频时长"):
            outbox.accept_control(_receipt(
                outbox, "media.tts.segment_finished", authorization_id=authorization_id,
                playback_key="speech:3", request_id=state.request_id, segment_index=0,
                text_chars=3, start_sample=0, end_sample=100,
            ))
        await outbox.close()

    asyncio.run(scenario())


def test_session_never_exposes_pcm_and_waits_for_device_output_receipt() -> None:
    async def scenario():
        outbox = _outbox()

        async def bind_remote_playback_target(playback_key, lease):
            return playback_key == "speech:4" and lease == outbox.lease

        session = RemoteClientTtsSession(
            runtime=SimpleNamespace(bind_remote_playback_target=bind_remote_playback_target),
            lease=outbox.lease, outbox=outbox, playback_key="speech:4",
            credential="server-only-test-key", model="speech-2.8-hd", voice_id="voice-a",
            sample_rate=32_000, emotion="calm",
        )
        starting = asyncio.create_task(session.start())
        grant = await outbox.next_control()
        assert grant["type"] == "media.tts.authorize"
        assert grant["credential"] == "server-only-test-key"
        auth_id = session.authorization_id
        assert auth_id is not None
        outbox.accept_control(_receipt(
            outbox, "media.tts.authorization_accepted", authorization_id=auth_id, playback_key="speech:4",
        ))
        await starting

        sending = asyncio.create_task(session.send_text("音频只在客户端输出。"))
        request = await outbox.next_control()
        assert "credential" not in request
        state = outbox.request(request["request_id"])
        assert state is not None
        outbox.accept_control(_receipt(
            outbox, "media.tts.accepted", authorization_id=auth_id,
            playback_key="speech:4", request_id=state.request_id, segment_index=0, accepted=True,
        ))
        outbox.accept_control(_receipt(
            outbox, "media.tts.started", authorization_id=auth_id,
            playback_key="speech:4", request_id=state.request_id, segment_index=0,
        ))
        await sending

        waiting = asyncio.create_task(session.wait_for_segment(0))
        outbox.accept_control(_receipt(
            outbox, "media.tts.segment_finished", authorization_id=auth_id,
            playback_key="speech:4", request_id=state.request_id, segment_index=0,
            text_chars=10, start_sample=0, end_sample=3_200,
        ))
        outbox.accept_control(_receipt(
            outbox, "media.tts.output_progress", authorization_id=auth_id,
            playback_key="speech:4", request_id=state.request_id, segment_index=0,
            progress_sequence=1, generated_samples=3_200, accepted_samples=3_200,
            played_samples=1_600, buffered_samples=1_600, output_complete=False, device_time_us=100,
        ))
        receipt = await asyncio.wait_for(waiting, .5)
        assert not state.finished.is_set(), "生成边界不能冒充设备输出完成"
        outbox.accept_control(_receipt(
            outbox, "media.tts.output_progress", authorization_id=auth_id,
            playback_key="speech:4", request_id=state.request_id, segment_index=0,
            progress_sequence=2, generated_samples=3_200, accepted_samples=3_200,
            played_samples=3_200, buffered_samples=0, output_complete=True, device_time_us=200,
        ))
        outbox.accept_control(_receipt(
            outbox, "media.tts.completed", authorization_id=auth_id,
            playback_key="speech:4", request_id=state.request_id, segment_index=0,
            total_samples=3_200, playback_end_sample=3_200, accepted_samples=3_200,
            played_samples=3_200, buffered_samples=0, output_complete=True, device_time_us=201,
        ))
        assert receipt["end_sample"] == 3_200
        assert receipt["end_received_bytes"] == 6_400
        assert await session.wait_for_segment(0) == receipt
        assert session.received_bytes == 6_400
        await session.flush()
        assert (await outbox.next_control())["type"] == "media.tts.finish"
        output_wait = asyncio.create_task(session.wait_until_output_complete())
        await asyncio.sleep(0)
        assert not output_wait.done(), "每段完成不能冒充完整输入 EOF 的设备回执"
        outbox.accept_control(_receipt(outbox, "media.tts.finished", authorization_id=auth_id,
            playback_key="speech:4", success=True, end_sample=3200, accepted_samples=3200,
            played_samples=3200, buffered_samples=0, output_complete=True, device_time_us=202))
        assert await output_wait == {
            "sample_rate": 32_000,
            "accepted_samples": 3_200, "played_samples": 3_200, "buffered_samples": 0,
            "output_complete": True, "device_time_us": 202,
        }
        with pytest.raises(RuntimeError, match="禁止读取或回传 PCM"):
            async for _chunk in session.audio_chunks():
                pass
        await session.close()
        revoke = await outbox.next_control()
        assert revoke["type"] == "media.tts.authorization_revoked"
        assert revoke["playback_key"] == "speech:4"
        await outbox.close()

    asyncio.run(scenario())


def test_send_text_waits_for_started_after_accepted_arrives_first() -> None:
    """accepted 先到时 send_text 仍要继续等 started，而不能提前报失败。"""
    async def scenario():
        outbox = _outbox()

        async def bind_remote_playback_target(playback_key, lease):
            return playback_key == "speech:first-accepted" and lease == outbox.lease

        session = RemoteClientTtsSession(
            runtime=SimpleNamespace(bind_remote_playback_target=bind_remote_playback_target),
            lease=outbox.lease, outbox=outbox, playback_key="speech:first-accepted",
            credential="test-only-service-key", model="speech-2.8-hd", voice_id="voice-a",
            sample_rate=32_000, emotion=None,
        )
        starting = asyncio.create_task(session.start())
        grant = await outbox.next_control()
        authorization_id = grant["authorization_id"]
        outbox.accept_control(_receipt(
            outbox, "media.tts.authorization_accepted", authorization_id=authorization_id,
            playback_key="speech:first-accepted",
        ))
        await starting

        sending = asyncio.create_task(session.send_text("接受回执先到。"))
        request = await outbox.next_control()
        state = outbox.request(request["request_id"])
        assert state is not None
        outbox.accept_control(_receipt(
            outbox, "media.tts.accepted", authorization_id=authorization_id,
            playback_key="speech:first-accepted", request_id=state.request_id,
            segment_index=0, accepted=True,
        ))
        # Explicitly yield after the first event so the waiter observes the
        # ordering that previously made FIRST_COMPLETED return too early.
        await asyncio.sleep(0)
        assert not sending.done()
        outbox.accept_control(_receipt(
            outbox, "media.tts.started", authorization_id=authorization_id,
            playback_key="speech:first-accepted", request_id=state.request_id,
            segment_index=0,
        ))
        await asyncio.wait_for(sending, 1)
        outbox.accept_control(_receipt(
            outbox, "media.tts.failed", authorization_id=authorization_id,
            playback_key="speech:first-accepted", request_id=state.request_id,
            segment_index=0, error="test terminal failure",
        ))
        await session.close()
        revoke = await outbox.next_control()
        assert revoke["type"] == "media.tts.authorization_revoked"
        await outbox.close()

    asyncio.run(scenario())


def test_v2_parser_rejects_legacy_pcm_and_duplicate_json_keys() -> None:
    frame = ClientTtsAudioFrame(
        device_id="client-a", core_session_id="core-a", connection_generation=2,
        executor_generation=3, interaction_generation=4, stream_id="media-a",
        task_id="task-a", request_id="request-a", sequence=0, start_sample=0,
        sample_count=320, sample_rate=16_000, device_time_us=1_000,
        payload=b"\x00\x00" * 320,
    )
    with pytest.raises(MediaProtocolError, match="禁止客户端合成 PCM 回传"):
        encode_client_tts_audio_frame(frame)
    with pytest.raises(MediaProtocolError, match="重复字段"):
        parse_tts_control('{"type":"media.tts.request","type":"media.tts.request"}')


async def _authorized_session(playback_key):
    outbox = _outbox()

    async def bind(_key, _lease):
        return True

    session = RemoteClientTtsSession(runtime=SimpleNamespace(bind_remote_playback_target=bind),
        lease=outbox.lease, outbox=outbox, playback_key=playback_key, credential="fixture-service-key",
        model="speech-2.8-hd", voice_id="voice-a", sample_rate=32000, emotion="calm")
    starting = asyncio.create_task(session.start())
    grant = await outbox.next_control()
    outbox.accept_control(_receipt(outbox, "media.tts.authorization_accepted",
        authorization_id=grant["authorization_id"], playback_key=playback_key))
    await starting
    return outbox, session


async def _submit(outbox, session, text):
    sending = asyncio.create_task(session.send_text(text))
    control = await asyncio.wait_for(outbox.next_control(), .5)
    assert control["type"] == "media.tts.request"
    bound = {name: control[name] for name in ("authorization_id", "playback_key", "request_id", "segment_index")}
    outbox.accept_control(_receipt(outbox, "media.tts.accepted", **bound, accepted=True))
    outbox.accept_control(_receipt(outbox, "media.tts.started", **bound))
    await sending
    return control, bound


def test_prefetch_uses_generated_boundary_and_late_segment_receipts_cannot_regress_output():
    async def scenario():
        outbox, session = await _authorized_session("prefetch:1")
        first, first_id = await _submit(outbox, session, "第一段。")
        outbox.accept_control(_receipt(outbox, "media.tts.output_progress", **first_id,
            progress_sequence=1, generated_samples=1024, accepted_samples=640, played_samples=0,
            buffered_samples=640, output_complete=False, device_time_us=100))
        first_audio = session.first_audio_ready_at
        assert first_audio is not None and session.completed_segments == 0
        outbox.accept_control(_receipt(outbox, "media.tts.segment_finished", **first_id,
            text_chars=len(first["text"]), start_sample=0, end_sample=320000))
        generated = await asyncio.wait_for(session.wait_for_segment(0), .5)
        assert generated["end_sample"] == 320000
        assert not outbox.request(first["request_id"]).finished.is_set()
        assert session.first_audio_ready_at == first_audio
        second, second_id = await _submit(outbox, session, "预取第二段。")
        assert second["playback_start_sample"] == 320000, "起点必须来自生成边界，不能取仅640样本的设备接纳位置"
        # The device is still playing the preceding segment; do not invent a played=start boundary.
        outbox.accept_control(_receipt(outbox, "media.tts.output_progress", **second_id,
            progress_sequence=1, generated_samples=1024, accepted_samples=640, played_samples=0,
            buffered_samples=0, output_complete=False, device_time_us=300))
        outbox.accept_control(_receipt(outbox, "media.tts.segment_finished", **second_id,
            text_chars=len(second["text"]), start_sample=320000, end_sample=640000))
        await session.wait_for_segment(1)
        outbox.accept_control(_receipt(outbox, "media.tts.output_progress", **second_id,
            progress_sequence=2, generated_samples=320000, accepted_samples=332800, played_samples=320000,
            buffered_samples=12800, output_complete=False, device_time_us=500))
        # A slower prior task reports a lower, older snapshot that remains valid for that request.
        outbox.accept_control(_receipt(outbox, "media.tts.completed", **first_id,
            total_samples=320000, playback_end_sample=320000, accepted_samples=320000, played_samples=320000,
            buffered_samples=0, output_complete=True, device_time_us=450))
        progress = session.playback_progress()
        assert progress["accepted_samples"] == 332800 and progress["played_samples"] == 320000
        assert progress["device_time_us"] == 500 and progress["buffered_samples"] == 12800
        assert not progress["output_complete"], "旧段完成不能把预取段标记完成"
        await session.flush()
        eof = await outbox.next_control()
        assert eof["type"] == "media.tts.finish" and eof["segment_count"] == 2 and eof["end_sample"] == 640000
        waiting = asyncio.create_task(session.wait_until_output_complete(timeout_seconds=1))
        outbox.accept_control(_receipt(outbox, "media.tts.finished",
            authorization_id=second_id["authorization_id"], playback_key=session.playback_key, success=True,
            end_sample=640000, accepted_samples=640000, played_samples=640000,
            buffered_samples=0, output_complete=True, device_time_us=700))
        await asyncio.sleep(0)
        assert not waiting.done() and not session.playback_progress()["output_complete"], "完整EOF也不能省略分段输出结算"
        outbox.accept_control(_receipt(outbox, "media.tts.completed", **second_id,
            total_samples=320000, playback_end_sample=640000, accepted_samples=640000, played_samples=640000,
            buffered_samples=0, output_complete=True, device_time_us=600))
        assert (await waiting)["played_samples"] == 640000
        assert session.playback_progress()["device_time_us"] == 700
        await session.close()
        await outbox.close()

    asyncio.run(scenario())


def test_cancelling_prefetch_settles_all_unfinished_segments_with_one_real_stop_snapshot():
    async def scenario():
        outbox, session = await _authorized_session("prefetch:cancel")
        first, first_id = await _submit(outbox, session, "第一段。")
        outbox.accept_control(_receipt(outbox, "media.tts.segment_finished", **first_id,
            text_chars=len(first["text"]), start_sample=0, end_sample=320000))
        second, second_id = await _submit(outbox, session, "第二段。")
        stopping = asyncio.create_task(session.cancel(timeout_seconds=1))
        cancel = await outbox.next_control()
        assert cancel["request_id"] == second["request_id"]
        outbox.accept_control(_receipt(outbox, "media.tts.cancelled", **second_id,
            accepted_samples=12800, played_samples=6400, buffered_samples=0,
            output_complete=False, device_time_us=500))
        assert await stopping is True
        for request in (first, second):
            state = outbox.request(request["request_id"])
            assert state.finished.is_set() and state.cancelled
        with pytest.raises(RemoteClientTtsError, match="取消"):
            await session.wait_for_segment(0)
        assert session.playback_progress()["played_samples"] == 6400
        assert not session.playback_progress()["output_complete"]
        await session.close()
        await outbox.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("with_stop_proof", [False, True])
def test_whole_eof_failure_releases_waiters_without_fabricating_output(with_stop_proof):
    async def scenario():
        outbox, session = await _authorized_session("eof:failed")
        request, bound = await _submit(outbox, session, "等待自然结束。")
        outbox.accept_control(_receipt(outbox, "media.tts.segment_finished", **bound,
            text_chars=len(request["text"]), start_sample=0, end_sample=320000))
        await session.flush()
        assert (await outbox.next_control())["type"] == "media.tts.finish"
        waiting = asyncio.create_task(session.wait_until_output_complete(timeout_seconds=1))
        proof = dict(accepted_samples=12800, played_samples=6400, buffered_samples=0,
                     output_complete=False, device_time_us=500) if with_stop_proof else {}
        outbox.accept_control(_receipt(outbox, "media.tts.finished", authorization_id=bound["authorization_id"],
            playback_key=session.playback_key, end_sample=320000, success=False,
            error="设备自然输出结束失败。", **proof))
        with pytest.raises(RemoteClientTtsError, match="设备自然输出结束失败"):
            await waiting
        assert outbox.request(request["request_id"]).finished.is_set()
        assert not session.playback_progress()["output_complete"]
        assert session.playback_progress()["played_samples"] == (6400 if with_stop_proof else 0)
        await session.close()
        await outbox.close()

    asyncio.run(scenario())


def test_whole_eof_wire_requires_complete_output_evidence_for_success():
    outbox = _outbox()
    common = dict(authorization_id="auth", playback_key="wire:eof", success=True, end_sample=3200)
    with pytest.raises(MediaProtocolError, match="字段"):
        _receipt(outbox, "media.tts.finished", **common)
    with pytest.raises(MediaProtocolError, match="字段"):
        _receipt(outbox, "media.tts.finished", **{**common, "success": False}, error="故障。", played_samples=0)
    message = _receipt(outbox, "media.tts.finished", **common, accepted_samples=3200,
        played_samples=3200, buffered_samples=0, output_complete=True, device_time_us=100)
    assert parse_tts_control(json.dumps(message)) == message


def test_close_after_segment_output_does_not_leave_whole_eof_waiter_suspended():
    async def scenario():
        outbox, session = await _authorized_session("eof:revoked")
        request, bound = await _submit(outbox, session, "等待完整结束。")
        outbox.accept_control(_receipt(outbox, "media.tts.segment_finished", **bound,
            text_chars=len(request["text"]), start_sample=0, end_sample=3200))
        await session.flush()
        await outbox.next_control()
        outbox.accept_control(_receipt(outbox, "media.tts.completed", **bound,
            total_samples=3200, playback_end_sample=3200, accepted_samples=3200, played_samples=3200,
            buffered_samples=0, output_complete=True, device_time_us=500))
        waiting = asyncio.create_task(session.wait_until_output_complete(timeout_seconds=1))
        await session.close()
        with pytest.raises(RemoteClientTtsError, match="授权已撤销"):
            await waiting
        await outbox.close()

    asyncio.run(scenario())


def test_prefetch_rejection_fails_all_waiters_without_waiting_for_forbidden_old_receipts():
    async def scenario():
        outbox, session = await _authorized_session("prefetch:rejected")
        first, first_id = await _submit(outbox, session, "第一段。")
        outbox.accept_control(_receipt(outbox, "media.tts.segment_finished", **first_id,
            text_chars=len(first["text"]), start_sample=0, end_sample=320000))
        sending = asyncio.create_task(session.send_text("被拒绝的预取段。"))
        request = await outbox.next_control()
        bound = {name: request[name] for name in ("authorization_id", "playback_key", "request_id", "segment_index")}
        outbox.accept_control(_receipt(outbox, "media.tts.accepted", **bound, accepted=False,
            error="客户端合成任务未能启动。"))
        with pytest.raises(RemoteClientTtsError, match="未能启动"):
            await asyncio.wait_for(sending, .5)
        with pytest.raises(RemoteClientTtsError, match="未能启动"):
            await asyncio.wait_for(session.flush(), .5)
        assert outbox.request(first["request_id"]).finished.is_set()
        assert not session.playback_progress()["output_complete"]
        await session.close()
        await outbox.close()

    asyncio.run(scenario())
