"""取消替换的真实采样、代次隔离及传达边界验证，不打开音频设备。"""
from types import SimpleNamespace
import asyncio

import numpy as np
import pytest

from voice_terminal.audio.player import PcmPlayer
from voice_terminal.devices.contracts import PlaybackOutcomeUnknown
from voice_terminal.agent.options import AgentOptions
from voice_terminal.tts.alignment import DeliveryResolver
from voice_terminal.controller.episode_output import EpisodeSpeechOutput, SpeechHandle
from voice_terminal.agent.decision_application import apply_decision_v06
from voice_terminal.agent.decision_envelope import DecisionEnvelope, SpeechDecision


def harness(monkeypatch, rate=1000, channels=1, remaining_ms=1000):
    clock = SimpleNamespace(now=10.0)
    monkeypatch.setattr("voice_terminal.audio.player.time.monotonic", lambda: clock.now)
    rendered, started = [], []
    player = PcmPlayer(sample_rate=rate, channels=channels, output_device=None,
                       on_audio_rendered=rendered.append, on_playback_started=started.append)
    player.allow("old")
    pcm = np.full((round((remaining_ms + 20) * rate / 1000), channels), 10000, dtype="<i2")
    player.enqueue("old", pcm.tobytes())
    player._callback(bytearray(round(.02 * rate) * channels * 2), round(.02 * rate), None, None)
    transition, _ = player.prepare_replacement("old")
    return player, transition, clock, rendered, started


def render(player, clock, milliseconds=20):
    frames = round(milliseconds * player.sample_rate / 1000)
    out = bytearray(frames * player.channels * 2)
    player._callback(out, frames, None, None)
    clock.now += milliseconds / 1000
    return np.frombuffer(out, dtype="<i2").reshape(-1, player.channels)


def transaction_harness(monkeypatch):
    clock = SimpleNamespace(now=10.0)
    monkeypatch.setattr("voice_terminal.audio.player.time.monotonic", lambda: clock.now)
    player = PcmPlayer(sample_rate=1000, channels=1, output_device=None)
    player.allow("old")
    player.enqueue("old", np.full(1020, 10000, dtype="<i2").tobytes())
    player._callback(bytearray(40), 20, None, None)
    return player, clock


def test_replacement_ticket_is_pure_data_and_waits_for_device_settlement(monkeypatch):
    player, clock = transaction_harness(monkeypatch)

    async def scenario():
        ticket = await player.prepare_replacement_transaction("old")
        wire = ticket.to_dict()
        assert ticket.old_key == "old"
        assert wire["replacement_id"] == ticket.replacement_id
        assert wire["snapshot"]["playback_key"] == "old"
        assert isinstance(wire["snapshot"]["device_time_us"], int)
        assert "captured_at" not in wire["snapshot"]
        assert not any(type(value).__name__ == "ReplacementTransition" for value in vars(ticket).values())
        assert await player.bind_replacement_transaction(ticket, "new")
        player.allow("new")
        player.enqueue("new", b"\x01\x00" * 200)
        for _ in range(30):
            render(player, clock)
        result = await player.wait_replacement_transaction(ticket)
        assert result.replacement_id == ticket.replacement_id
        assert result.reason in {"early_handoff", "envelope_complete", "source_exhausted", "deadline", "no_remaining_audio"}
        assert result.finished_device_time_us >= result.started_device_time_us
        assert "old_audio_silenced" in result.events_device_time_us

    asyncio.run(scenario())


def test_aborted_replacement_returns_receipt_and_expired_ticket_is_unknown(monkeypatch):
    player, _ = transaction_harness(monkeypatch)

    async def scenario():
        ticket = await player.prepare_replacement_transaction("old")
        result = await player.abort_replacement_transaction(ticket, "cancelled")
        assert result.replacement_id == ticket.replacement_id
        assert result.reason == "cancelled"
        with pytest.raises(PlaybackOutcomeUnknown):
            await player.wait_replacement_transaction(ticket)

    asyncio.run(scenario())


@pytest.mark.parametrize("rate,channels", [(16000, 1), (24000, 2), (32000, 1), (48000, 2)])
def test_two_stage_envelope_preserves_source_order_and_real_reference(monkeypatch, rate, channels):
    player, transition, clock, references, started = harness(monkeypatch, rate, channels)
    output = np.concatenate([render(player, clock) for _ in range(26)])
    assert np.allclose(output[round(.3 * rate)], 3000, atol=3)
    assert np.max(output[:round(.5 * rate)]) <= 10000
    assert np.all(np.diff(output[:round(.5 * rate), 0].astype(int)) <= 1)
    assert not output[round(.5 * rate):].any()
    assert transition.done
    assert started == ["old"]
    assert b"".join(references[1:]) == output.astype("<i2").tobytes()
    assert transition.snapshot(device_latency_ms=0).played_ms == pytest.approx(520, abs=1)


def test_early_audio_uses_short_old_exit_then_new_fade_in(monkeypatch):
    player, transition, clock, _, started = harness(monkeypatch)
    for _ in range(5):
        render(player, clock)
    assert player.bind_replacement(transition, "new")
    player.allow("new")
    player.enqueue("new", np.full(200, -10000, dtype="<i2").tobytes())
    # 旧合成迟到回传即使仍在运行也不能进入播放器。
    player.enqueue("old", np.full(100, 30000, dtype="<i2").tobytes())
    output = np.concatenate([render(player, clock) for _ in range(4)])[:, 0]
    assert (output[:30] >= 0).all()
    assert output[30] == 0
    assert (output[31:] < 0).all()
    assert output[60] == -10000
    assert started == ["old", "new"]
    assert transition.reason == "early_handoff"
    assert player.progress("new")["played_ms"] == 50
    assert transition.snapshot(device_latency_ms=0).played_ms == 150


def test_unready_successor_does_not_cut_old_early(monkeypatch):
    player, transition, clock, _, started = harness(monkeypatch)
    player.bind_replacement(transition, "new")
    player.allow("new")
    player.configure_stream_buffer("new", startup_ms=200, resume_ms=0)
    player.enqueue("new", np.full(100, -10000, dtype="<i2").tobytes())
    for _ in range(25):
        render(player, clock)
    assert "new_audio_ready" not in transition.events
    assert started == ["old"]
    player.finish_stream("new")
    assert (render(player, clock)[1:] < 0).all()


def test_repeated_replacement_keeps_original_gain_and_deadline(monkeypatch):
    player, transition, clock, _, _ = harness(monkeypatch)
    render(player, clock, 100)
    player.bind_replacement(transition, "new")
    player.allow("new")
    player.enqueue("new", b"\x01\x00" * 100)
    again, stopped = player.prepare_replacement("new")
    assert again is transition
    assert not stopped.started
    assert transition.position == 100
    assert transition.started_at == 10
    assert player.bind_replacement(transition, "latest")
    player.allow("latest")
    assert render(player, clock)[0, 0] == pytest.approx(7667, abs=2)


@pytest.mark.parametrize("stop", ["clear", "stop", "permission"])
def test_stop_and_permission_revoke_clear_transition_immediately(monkeypatch, stop):
    player, transition, clock, _, _ = harness(monkeypatch)
    if stop == "permission":
        player.playback_permission = lambda: False
    elif stop == "stop":
        player.stop_and_snapshot()
    else:
        player.clear()
    assert not render(player, clock).any()
    assert transition.done


def test_deadline_handles_stalled_callbacks_without_replaying_old_audio(monkeypatch):
    player, transition, clock, _, _ = harness(monkeypatch)
    clock.now += .7
    assert not render(player, clock).any()
    assert transition.reason == "deadline"
    assert transition.position == 0


def test_short_source_ends_without_repetition_and_unstarted_source_is_silent(monkeypatch):
    player, transition, clock, _, _ = harness(monkeypatch, remaining_ms=30)
    output = np.concatenate([render(player, clock) for _ in range(3)])[:, 0]
    assert not output[30:].any()
    assert transition.position == 30
    player.allow("unstarted")
    player.enqueue("unstarted", b"\x01\x00" * 100)
    unstarted, _ = player.prepare_replacement("unstarted")
    assert unstarted.done and unstarted.position == 0
    assert not render(player, clock).any()


def test_lower_legacy_cap_scales_stages_and_large_legacy_cap_is_clamped(monkeypatch):
    player, _, clock, _, _ = harness(monkeypatch)
    player.allow("old")
    player.enqueue("old", np.full(1020, 10000, dtype="<i2").tobytes())
    render(player, clock)
    transition, _ = player.prepare_replacement("old", max_ms=200)
    output = np.concatenate([render(player, clock) for _ in range(11)])[:, 0]
    assert output[120] == pytest.approx(3000, abs=3)
    assert not output[200:].any()
    assert AgentOptions.from_mapping({"replace_grace_ms": 1000}).replace_grace_ms == 1000
    assert AgentOptions().replace_grace_ms == 600
    assert transition.max_ms == 200


def test_attenuated_words_remain_uncertain_even_when_pcm_was_submitted():
    resolver = DeliveryResolver()
    resolver.add_text("已正常传达。", 0)
    resolver.mark_boundary(100)
    resolver.add_text("被淡出的话。", 100)
    resolver.mark_boundary(400)
    resolver.add_text("没有播放。", 400)
    resolver.mark_boundary(800)
    delivery = resolver.resolve({"started": True, "output_estimated_ms": 400},
                                "已正常传达。被淡出的话。没有播放。", attenuated_range_ms=(100, 400))
    assert delivery["heard_text"] == "已正常传达。"
    assert delivery["uncertain_text"] == "被淡出的话。"
    assert delivery["unheard_text"] == "没有播放。"


def test_delayed_old_settlement_cannot_replace_new_delivery_frontier():
    output = EpisodeSpeechOutput(SimpleNamespace(tts=None, player=None, options=None, bridge_options=None))
    def record(generation, text, turn="turn"):
        return {"speech_id": str(generation), "output_generation": generation, "turn_id": turn,
                "delivery": {"heard_text": text, "status": "partial", "termination": "replaced"}}
    output.record_delivery(record(2, "新回答。"))
    output.record_delivery(record(1, "旧前缀。"))
    assert output.delivered["text"] == "旧前缀。新回答。"
    assert output.last_delivery["heard_text"] == "新回答。"
    output.record_delivery(record(0, "上一轮。", "previous"))
    assert output.delivered["turn_id"] == "turn"


def test_stop_receipt_does_not_block_new_speech_or_change_its_fixed_prefix(monkeypatch):
    async def scenario():
        from tests.test_speech_continuation import ContinuationHarness, FIRST_TEXT
        from voice_terminal.agent.episode import AgentEpisodeRuntime
        harness = ContinuationHarness()
        release = asyncio.Event()
        calls = []
        try:
            old = await harness.first()
            resolver = harness.output._delivery_resolvers[old.speech_id]
            resolver.add_provider_alignment([
                {"word": FIRST_TEXT[:2], "start_ms": 0, "end_ms": 10},
                {"word": FIRST_TEXT[2:], "start_ms": 70, "end_ms": 80},
            ])
            harness.render(20)

            def request_stop(key, *, fade_ms=0):
                calls.append((key, fade_ms))
                snapshot = harness.player.stop_and_snapshot(key)
                async def settle():
                    if key == old.workspace.playback_key:
                        await release.wait()
                    return snapshot
                return asyncio.create_task(settle())
            monkeypatch.setattr(harness.player, "request_stop_and_snapshot", request_stop, raising=False)
            terminal = harness.output.request_cancel_all("interrupted")
            assert calls == [(old.workspace.playback_key, 120)]
            assert not terminal.done()
            assert harness.output.busy and not harness.output.speech_busy
            state = AgentEpisodeRuntime._model_speak_state(harness.output.speak_snapshot)
            assert state["continuation_mode"] == "none"
            assert "pending_deliveries" not in state
            await terminal  # Only local business settlement, not the delayed fade receipt.
            assert state["continuation_mode"] == "none"
            assert harness.output.last_delivery["heard_text"] == FIRST_TEXT[:2]
            assert "speech_id" not in str(state)

            successor = await harness.output.begin(harness.identity, harness.turn_id)
            await successor.feed("新回答。")
            await successor.finish()
            await harness.wait_for_drain(successor)
            assert terminal.done()
            assert harness.output.speak_snapshot["text"] == FIRST_TEXT[:2] + "新回答。"
            release.set()
            await terminal
            await asyncio.wait_for(asyncio.shield(old.task), .5)
            assert harness.output.speak_snapshot["text"] == FIRST_TEXT[:2] + "新回答。"
            assert harness.output.last_delivery["heard_text"] == FIRST_TEXT[:2]
            harness.render()
            await asyncio.wait_for(asyncio.shield(successor.task), .5)
        finally:
            release.set()
            await harness.close()
    asyncio.run(scenario())


def test_model_dispatch_runs_while_captured_stop_receipt_is_pending():
    async def scenario():
        from voice_terminal.agent.episode import AgentEpisodeRuntime
        receipt = asyncio.get_running_loop().create_future()
        async def dispatch(*_args, **_kwargs):
            assert runtime._dispatch_starting
            assert not receipt.done()
            return True
        runtime = SimpleNamespace(_pending_output_cancellations={receipt}, _start_dispatch_inner=dispatch)
        assert await asyncio.wait_for(AgentEpisodeRuntime._start_dispatch(runtime, {"USER_INPUT_FINALIZED"}), .1)
        assert not runtime._dispatch_starting
        receipt.set_result(None)
    asyncio.run(scenario())


def test_stale_cancel_reassesses_without_replacing_another_generation():
    async def scenario():
        seen = []
        async def replace(*args, **kwargs):
            assert kwargs["expected_generation"] == 2
            return None
        async def log(*args, **kwargs):
            seen.append(args[0])
        runtime = SimpleNamespace(
            output=SimpleNamespace(speak_snapshot={"output_generation": 3}, replace_current=replace),
            _applying_speech_admission=SimpleNamespace(snapshot={"output_generation": 2}),
            minor_protocol_feedback=[], log=log, _wake=lambda kind, **_: seen.append(kind))
        await apply_decision_v06(runtime, ("conversation", "request"), "turn",
                                 DecisionEnvelope(SpeechDecision("cancel", "calm", "最新回答。"), ()))
        assert runtime.current_action == "wait"
        assert seen == ["SPEECH_CANCEL_REASSESS", "SPEECH_CANCEL_REJECTED"]
    asyncio.run(scenario())


def test_replacement_revokes_old_audio_before_async_diagnostics():
    async def scenario():
        from tests.test_speech_continuation import ContinuationHarness
        harness = ContinuationHarness()
        entered, release = asyncio.Event(), asyncio.Event()
        task = None
        try:
            old = await harness.first()
            harness.render(20)
            async def progress(*args, **kwargs):
                if len(args) > 1 and args[1] == "replacement_detected":
                    entered.set()
                    await release.wait()
            harness.output._emit_handle_progress = progress
            task = asyncio.create_task(harness.output.replace_current(harness.identity, harness.turn_id))
            await asyncio.wait_for(entered.wait(), .5)
            assert old.reason == "replaced"
            assert not harness.output._valid(old.workspace.token)
            assert harness.player._replacement is not None
            assert harness.output.busy  # 已撤销句柄不活跃时，旧音收尾仍阻止空闲切换。
            before = harness.player.buffered_ms
            harness.player.enqueue(old.workspace.playback_key, b"\xff\x7f" * 100)
            assert harness.player.buffered_ms == before
        finally:
            release.set()
            if task is not None:
                await task
            await harness.close()
    asyncio.run(scenario())


def test_active_delivery_uses_own_alignment_and_stale_target_is_not_cancelled():
    async def scenario():
        from tests.test_speech_continuation import ContinuationHarness, FIRST_TEXT
        harness = ContinuationHarness()
        try:
            old = await harness.first()
            harness.output.last_delivery = {"heard_text": "其他事务的已听文本。"}
            harness.output._delivery_resolvers[old.speech_id].add_provider_alignment([
                {"word": FIRST_TEXT[:2], "start_ms": 0, "end_ms": 10},
                {"word": FIRST_TEXT[2:], "start_ms": 70, "end_ms": 80},
            ])
            harness.render(20)
            snapshot = harness.output.speak_snapshot
            assert snapshot["delivery"]["heard_text"] == FIRST_TEXT[:2]
            assert snapshot["delivery"]["speech_id"] == old.speech_id
            rejected = await harness.output.replace_current(harness.identity, harness.turn_id,
                expected_generation=harness.output.generation - 1)
            assert rejected is None
            assert old.reason is None
            assert harness.output._valid(old.workspace.token)
            assert harness.player.buffered_ms == 60
        finally:
            await harness.close()
    asyncio.run(scenario())


def interruption_harness(monkeypatch):
    player, clock = transaction_harness(monkeypatch)
    player.stop_and_snapshot("old")
    tracked = []
    output = EpisodeSpeechOutput(SimpleNamespace(
        tts=None, player=player, options=None, bridge_options=None, _track=tracked.append))
    h = SpeechHandle(output, ("conversation", "request"), "input", 0, "calm")
    h.task = asyncio.get_running_loop().create_future()
    h.workspace.playback_started = True
    output.handle = h
    output._handles_by_token[h.workspace.token] = h
    player.allow(h.workspace.playback_key)
    player.enqueue(h.workspace.playback_key, np.full(1020, 10000, dtype="<i2").tobytes())
    render(player, clock)
    return output, h, player, clock, tracked


def test_interruption_uses_one_bounded_device_fade_and_keeps_direct_cleanup_behind_receipt(monkeypatch):
    async def scenario():
        output, h, player, clock, tracked = interruption_harness(monkeypatch)
        entered, release = asyncio.Event(), asyncio.Event()
        request_stop = player.request_stop_and_snapshot
        prepares, hard_stops = [], []

        def request_later(key, *, fade_ms=0):
            prepares.append((key, fade_ms))
            entered.set()
            async def settle():
                await release.wait()
                return await request_stop(key, fade_ms=fade_ms)
            return asyncio.create_task(settle())

        async def unexpected_stop(key):
            hard_stops.append(key)
            raise AssertionError("a confirmed interruption must join its fade receipt")

        player.request_stop_and_snapshot = request_later
        player.stop_and_snapshot_confirmed = unexpected_stop
        assert output.request_cancel_all("interrupted") is None  # This fixture has no business runner.
        receipt = next(iter(output._cancel_receipts))
        shared = h.playback_settlement_task
        assert h.reason == "interrupted" and h.task.cancelled()
        assert not output._valid(h.workspace.token)
        assert shared is not None
        await asyncio.wait_for(entered.wait(), .5)
        cleanup = asyncio.create_task(output._before_tts_session_close(
            h.workspace, SimpleNamespace(direct_playback=True)))
        receipts_before_duplicate = set(output._cancel_receipts)
        assert output.request_cancel_all("interrupted") is None
        assert output._cancel_receipts == receipts_before_duplicate
        duplicate = receipt
        await asyncio.sleep(0)
        assert not receipt.done() and not cleanup.done()
        assert h.playback_settlement_task is shared
        release.set()
        for _ in range(10):
            await asyncio.sleep(0)
            if player.replacement_active:
                break
        assert player.replacement_active
        assert h.playback_ticket is None  # The stop is one command with one terminal, not a prepare/wait ticket.
        # A late supplier block cannot refill the bounded old-key tail.
        player.enqueue(h.workspace.playback_key, np.full(100, 30000, dtype="<i2").tobytes())
        samples = np.concatenate([render(player, clock) for _ in range(8)])[:, 0]
        await asyncio.wait_for(asyncio.gather(receipt, duplicate, cleanup), .5)
        assert prepares == [(h.workspace.playback_key, 120)]
        assert hard_stops == []
        assert samples[0] == 10000 and samples[71] == pytest.approx(3097, abs=3)
        assert np.all(np.diff(samples[:120].astype(int)) <= 1)
        assert not samples[120:].any()
        assert h.interruption_fade_start_ms == 20
        assert h.snapshot.output_estimated_ms == 140
        assert h.snapshot.key == h.workspace.playback_key
        assert not h.playback_outcome_unknown
        stopped_at = h.workspace.timings["local_playback_stopped"]
        clock.now += 1
        await output._confirm_playback_stop(h)
        assert h.workspace.timings["local_playback_stopped"] == stopped_at
        await asyncio.gather(*tracked)

    asyncio.run(scenario())


@pytest.mark.parametrize("prepare_pending,by_id", [(True, False), (False, False), (True, True)])
def test_lifecycle_stop_revokes_interruption_tail_without_waiting_for_delayed_prepare(monkeypatch, prepare_pending, by_id):
    async def scenario():
        output, h, player, clock, tracked = interruption_harness(monkeypatch)
        entered, release = asyncio.Event(), asyncio.Event()
        request_stop = player.request_stop_and_snapshot
        hard_stops = []

        def delayed_stop(key, *, fade_ms=0):
            if not fade_ms:
                hard_stops.append(key)
                return request_stop(key)
            async def settle():
                if prepare_pending:
                    entered.set()
                    await release.wait()
                result = request_stop(key, fade_ms=fade_ms)
                if not prepare_pending:
                    entered.set()
                return await result
            return asyncio.create_task(settle())

        player.request_stop_and_snapshot = delayed_stop
        assert output.request_cancel_all("interrupted") is None
        interrupted = next(iter(output._cancel_receipts))
        await asyncio.wait_for(entered.wait(), .5)
        # The interrupted owner may have left the active slot while its device
        # receipt remains pending. Reset still has to stop that captured key.
        output.handle = None
        reset = (output.request_cancel(h.speech_id, "reset") if by_id
                 else output.request_cancel_all("reset"))
        await asyncio.wait_for(asyncio.gather(interrupted, reset), .5)
        assert hard_stops == [h.workspace.playback_key]
        assert h.playback_hard_stop_reason == "reset"
        assert h.snapshot is not None
        assert not render(player, clock).any()
        release.set()
        await asyncio.wait_for(h.playback_settlement_task, .5)
        assert not render(player, clock).any()  # Late prepare cannot revive a tail.
        await asyncio.gather(*tracked)

    asyncio.run(scenario())


def test_direct_replacement_provider_cleanup_waits_for_existing_device_tail(monkeypatch):
    async def scenario():
        output, h, player, clock, tracked = interruption_harness(monkeypatch)
        h.playback_ticket = await player.prepare_replacement_transaction(h.workspace.playback_key)
        h.reason = "replaced"
        cleanup = asyncio.create_task(output._before_tts_session_close(
            h.workspace, SimpleNamespace(direct_playback=True)))
        await asyncio.sleep(0)
        assert not cleanup.done()
        assert h.playback_result is None
        # This is the already prepared main-speech replacement, so retain its
        # existing envelope and actual receipt rather than requesting a new one.
        samples = np.concatenate([render(player, clock) for _ in range(26)])[:, 0]
        await asyncio.wait_for(cleanup, .5)
        assert h.playback_result.reason == "envelope_complete"
        assert h.playback_result.replacement_id == h.playback_ticket.replacement_id
        assert samples[0] == 10000 and samples[300] == pytest.approx(3000, abs=3)
        assert not samples[500:].any()
        h.task.cancel()
        await asyncio.gather(*tracked)

    asyncio.run(scenario())


@pytest.mark.parametrize("by_id,successor_started,bind_successor", [
    (False, False, False), (True, False, False), (False, True, False), (True, True, False),
    (False, True, True), (True, True, True),
])
def test_retained_normal_replacement_hard_stop_releases_direct_cleanup_and_preserves_successor(
        monkeypatch, by_id, successor_started, bind_successor):
    async def scenario():
        output, h, player, clock, tracked = interruption_harness(monkeypatch)
        h.playback_ticket = await player.prepare_replacement_transaction(h.workspace.playback_key)
        h.reason = "replaced"
        output.handle = None
        entered, release = asyncio.Event(), asyncio.Event()
        wait = player.wait_replacement_transaction
        request_stop = player.request_stop_and_snapshot
        stopped = []

        async def delayed_wait(ticket):
            entered.set()
            await release.wait()
            return await wait(ticket)

        def hard_stop(key, *, fade_ms=0):
            stopped.append(key)
            return request_stop(key, fade_ms=fade_ms)

        player.wait_replacement_transaction = delayed_wait
        player.request_stop_and_snapshot = hard_stop
        cleanup = asyncio.create_task(output._before_tts_session_close(
            h.workspace, SimpleNamespace(direct_playback=True)))
        await asyncio.wait_for(entered.wait(), .5)
        assert render(player, clock).any()
        if successor_started:
            if bind_successor:
                assert await player.bind_replacement_transaction(h.playback_ticket, "successor")
            player.allow("successor")
            player.enqueue("successor", np.full(100, -8000, dtype="<i2").tobytes())
        reset = (output.request_cancel(h.speech_id, "cancelled") if by_id
                 else output.request_cancel_all("reset"))
        await asyncio.wait_for(asyncio.gather(reset, cleanup), .5)
        assert not release.is_set() and not h.playback_ticket_settlement_task.done()
        assert stopped == [h.workspace.playback_key]
        assert h.reason == "replaced"
        assert h.playback_outcome_unknown
        snapshot = h.snapshot
        assert snapshot.key == h.workspace.playback_key
        samples = render(player, clock, milliseconds=60 if bind_successor else 20)
        if bind_successor:
            # 真正绑定的后继继续原30毫秒淡入，但不得混入任何正值旧音。
            assert (samples >= -8000).all() and (samples <= 0).all()
            assert (samples[-30:] == -8000).all()
        elif successor_started:
            assert (samples == -8000).all()
        else:
            assert not samples.any()
        release.set()
        await asyncio.wait_for(h.playback_ticket_settlement_task, .5)
        assert h.snapshot is snapshot  # Late fade receipt cannot replace the hard-stop snapshot.
        h.task.cancel()
        await asyncio.gather(*tracked)

    asyncio.run(scenario())


def test_unknown_interruption_observation_does_not_issue_another_physical_stop(monkeypatch):
    async def scenario():
        output, h, player, clock, tracked = interruption_harness(monkeypatch)
        request_stop = player.request_stop_and_snapshot
        stopped = []

        def failed_stop(key, *, fade_ms=0):
            if not fade_ms:
                stopped.append(key)
                return request_stop(key)
            async def failed():
                raise PlaybackOutcomeUnknown("设备停止终态回执未知")
            return asyncio.create_task(failed())

        player.request_stop_and_snapshot = failed_stop
        assert output.request_cancel_all("interrupted") is None
        await asyncio.wait_for(next(iter(output._cancel_receipts)), .5)
        assert stopped == []
        assert h.snapshot is None
        assert h.playback_outcome_unknown
        assert "设备停止终态回执未知" in h.playback_error
        assert "local_playback_stopped" not in h.workspace.timings
        observed = await asyncio.gather(*tracked, return_exceptions=True)
        assert any(isinstance(value, PlaybackOutcomeUnknown) for value in observed)

    asyncio.run(scenario())
