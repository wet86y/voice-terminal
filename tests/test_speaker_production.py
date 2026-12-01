"""Production speaker routing, timing, and barge-in safety regressions."""

from __future__ import annotations

import asyncio
import tempfile
import time
from collections import deque
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from voice_terminal.agent.episode import AgentEpisodeRuntime
from voice_terminal.controller.episode_controller import EpisodeController
from voice_terminal.controller.realtime_controller import RealtimeController
from voice_terminal.controller.turn_workspace import AudioFrame
from voice_terminal.controller.turn_controller import InputController
from voice_terminal.speaker.rolling import RollingSpeakerIdentity, RollingSpeakerSnapshot
from voice_terminal.config import AppConfig, PersonaConfig
from voice_terminal.core.state import RuntimeState
from voice_terminal.speaker.client import SpeakerWorkerError
from voice_terminal.server.websocket import SessionRuntime
from voice_terminal.vad.barge_in import BargeInDecision, BargeInGate
from voice_terminal.vad.detector import VadActivity, VadBoundary


def _snapshot(identity, *, start=0, end=32_000, completed_at=None):
    return RollingSpeakerSnapshot(
        analysis_start_sample=max(start, end - 32_000),
        analysis_end_sample=end,
        candidate_start_sample=start,
        candidate_end_sample=end,
        analyzed_at=time.monotonic(),
        completed_at=time.monotonic() if completed_at is None else completed_at,
        quality="ready",
        identity=identity,
        score=0.8 if identity == RollingSpeakerIdentity.OWNER else 0.2,
        reason="confirmed",
    )


def test_six_switch_combinations_keep_barge_independent():
    async def embed(_pcm):
        return (1.0,)

    client = SimpleNamespace(embed_pcm=embed)
    router = SimpleNamespace(
        score_embedding=lambda _value: 0.8,
        state_config=SimpleNamespace(confirm_threshold=0.6, continuity_threshold=0.5),
    )
    for mode in ("off", "observe", "filter"):
        for owner_only in (False, True):
            controller = object.__new__(RealtimeController)
            controller.speaker_mode = mode
            controller.owner_only_barge_in = owner_only
            controller.speaker_client = client
            controller.speaker_router = router
            controller.speaker_window_ms = 2000
            controller.speaker_min_speech_ms = 700
            controller.speaker_min_turn_speech_ms = 2000
            controller.speaker_min_window_speech_ratio = 0.4
            controller.speaker_sensor = None
            controller._speaker_snapshot = None
            controller.configure_speaker_runtime()
            assert (controller.speaker_sensor is not None) == (mode != "off" or owner_only)


def test_hot_threshold_change_invalidates_prior_owner_proof():
    async def embed(_pcm):
        return (1.0,)

    controller = object.__new__(RealtimeController)
    controller.speaker_mode = "off"
    controller.owner_only_barge_in = True
    controller.speaker_client = SimpleNamespace(embed_pcm=embed)
    thresholds = SimpleNamespace(confirm_threshold=0.6, continuity_threshold=0.5)
    controller.speaker_router = SimpleNamespace(
        score_embedding=lambda _value: 0.8, state_config=thresholds,
    )
    controller.speaker_window_ms = 2000
    controller.speaker_min_speech_ms = 700
    controller.speaker_min_turn_speech_ms = 2000
    controller.speaker_min_window_speech_ratio = 0.4
    controller.speaker_sensor = None
    controller._speaker_snapshot = None
    controller.configure_speaker_runtime()
    sensor = controller.speaker_sensor
    controller._speaker_snapshot = _snapshot(RollingSpeakerIdentity.OWNER)
    controller._speaker_snapshot_turn_id = "old_turn"
    controller._speaker_snapshot_generation = 2
    controller._speaker_snapshot_barge_id = "old_candidate"
    thresholds.confirm_threshold = 0.85
    controller.configure_speaker_runtime()
    assert controller.speaker_sensor is sensor
    assert controller.speaker_sensor.confirm_threshold == 0.85
    assert controller._speaker_snapshot is None
    assert controller._speaker_snapshot_turn_id is None
    assert controller._speaker_snapshot_generation is None
    assert controller._speaker_snapshot_barge_id is None


def test_off_plus_owner_only_preserves_selection_but_hides_marks_without_profile():
    async def scenario():
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            runtime = SessionRuntime(AppConfig(
                model_dir=root / "models",
                persona=PersonaConfig(directory=root / "persona"),
            ), runtime_data_dir=root / ".local")
            applied = await runtime.set_speaker_settings({
                "mode": "off", "owner_only_barge_in": True,
                "confirm_threshold": 0.6, "continuity_threshold": 0.5,
            })
            assert applied["owner_only_barge_in_selected"] is True
            assert applied["owner_only_barge_in_effective"] is False
            assert runtime.speaker_status()["rolling_state"]["identity"] == "unknown"
    asyncio.run(scenario())


def test_disabling_speaker_clears_its_previous_startup_error_only(tmp_path):
    """关闭声纹后不必重启即可消除残留错误，同时保留其他组件的真实故障。"""
    async def scenario():
        runtime = SessionRuntime(AppConfig(
            model_dir=tmp_path / "models", persona=PersonaConfig(directory=tmp_path / "persona"),
        ), runtime_data_dir=tmp_path / ".local")
        runtime.startup_errors = ["speaker: 工作进程已退出", "asr: 识别组件故障"]
        await runtime.set_speaker_settings({"mode": "off", "owner_only_barge_in": False})
        assert runtime.state.services["speaker"] == "DISABLED"
        assert runtime.startup_errors == ["asr: 识别组件故障"]
        assert "工作进程已退出" not in str(runtime.speaker_status()["last_error"])
    asyncio.run(scenario())


def test_enabling_observe_without_owner_profile_initializes_the_existing_worker(tmp_path):
    async def scenario():
        runtime = SessionRuntime(AppConfig(model_dir=tmp_path / "models",
            persona=PersonaConfig(directory=tmp_path / "persona")), runtime_data_dir=tmp_path / ".local")
        assert not runtime.speaker_profile.available
        client = SimpleNamespace(connected=True, degraded=False, last_error=None)
        async def initialize_worker():
            runtime.speaker = client
            runtime._speaker_warmed = True
            runtime.state.set_service("speaker", "READY")
            return True
        with patch.object(runtime, "ensure_speaker_worker", new=AsyncMock(side_effect=initialize_worker)) as start:
            applied = await runtime.set_speaker_settings({"mode":"observe", "owner_only_barge_in":False})
        start.assert_awaited_once()
        assert applied["mode"] == "observe"
        assert runtime.speaker is client and runtime.state.services["speaker"] == "READY"
        assert not runtime.speaker_profile.available
        assert runtime.speaker_status()["filter_allowed"] is False
        assert applied["owner_only_barge_in_effective"] is False
    asyncio.run(scenario())


def test_filter_still_rejects_a_missing_owner_profile_before_worker_admission(tmp_path):
    async def scenario():
        runtime = SessionRuntime(AppConfig(model_dir=tmp_path / "models",
            persona=PersonaConfig(directory=tmp_path / "persona")), runtime_data_dir=tmp_path / ".local")
        with patch.object(runtime, "ensure_speaker_worker", new=AsyncMock()) as start:
            with pytest.raises(ValueError, match="未注册声纹"):
                await runtime.set_speaker_settings({"mode":"filter", "owner_only_barge_in":False})
        start.assert_not_awaited()
        assert runtime.config.speaker.mode == "off" and not runtime.speaker_profile.available
    asyncio.run(scenario())


def test_owner_barge_status_separates_selected_from_current_aec_availability():
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        runtime = SessionRuntime(AppConfig(
            model_dir=root / "models",
            persona=PersonaConfig(directory=root / "persona"),
        ), runtime_data_dir=root / ".local")
        runtime.config = replace(
            runtime.config,
            speaker=replace(runtime.config.speaker, owner_only_barge_in=True),
        )
        runtime.speaker_profile = SimpleNamespace(snapshot=lambda: {"available": True})
        runtime.speaker = SimpleNamespace(connected=True, last_error=None)
        runtime.state.set_service("speaker", "READY")
        runtime.audio_processor = SimpleNamespace(enabled=True)
        output = SimpleNamespace(active=False)
        runtime.controller = SimpleNamespace(
            speaker_sensor=object(), output=output,
            _barge_in_protected_available=lambda: False,
            _speaker_snapshot=None,
        )
        status = runtime.speaker_status()
        assert status["owner_only_barge_in_selected"] is True
        assert status["owner_only_barge_in_effective"] is False
        assert status["owner_only_barge_in_ready"] is True
        assert "等待播放" in status["owner_only_barge_in_reason"]
        output.active = True
        status = runtime.speaker_status()
        assert status["owner_only_barge_in_effective"] is False
        assert "回声保护不可用" in status["owner_only_barge_in_reason"]
        assert status["owner_only_barge_in_ready"] is False
        runtime.controller._barge_in_protected_available = lambda: True
        status = runtime.speaker_status()
        assert status["owner_only_barge_in_ready"] is True
        assert status["owner_only_barge_in_effective"] is True
        runtime.state.set_service("speaker", "DEGRADED")
        status = runtime.speaker_status()
        assert status["owner_only_barge_in_selected"] is True
        assert status["owner_only_barge_in_effective"] is False
        assert "工作进程" in status["owner_only_barge_in_reason"]


def test_worker_reconnect_rebinds_live_sensor_and_invalidates_old_owner_proof():
    """从本地组件重试入口重连时，实时采样器也必须使用新客户端。"""
    async def scenario():
        old_client = SimpleNamespace(embed_pcm=AsyncMock(return_value=(1.0,)))
        new_client = SimpleNamespace(
            embed_pcm=AsyncMock(return_value=(0.0, 1.0)), connect=AsyncMock(),
            health=AsyncMock(), fingerprint=AsyncMock(return_value={}),
        )
        controller = object.__new__(RealtimeController)
        controller.speaker_mode = "observe"
        controller.owner_only_barge_in = False
        controller.speaker_client = old_client
        controller.speaker_router = SimpleNamespace(
            score_embedding=lambda _embedding: 0.8,
            state_config=SimpleNamespace(confirm_threshold=0.6, continuity_threshold=0.5),
        )
        controller.speaker_window_ms = 2000
        controller.speaker_min_speech_ms = 700
        controller.speaker_min_turn_speech_ms = 2000
        controller.speaker_min_window_speech_ratio = 0.4
        controller.speaker_sensor = None
        controller.configure_speaker_runtime()
        old_sensor = controller.speaker_sensor
        controller._speaker_snapshot = _snapshot(RollingSpeakerIdentity.OWNER)
        runtime = SessionRuntime.__new__(SessionRuntime)
        runtime.config = AppConfig()
        runtime.state = RuntimeState()
        runtime.controller = controller
        runtime.speaker_profile = SimpleNamespace(stale=False, set_runtime_fingerprint=Mock())
        runtime.startup_errors = ["speaker: 连接已断开"]
        with patch("voice_terminal.server.speaker_runtime.SpeakerWorkerClient", return_value=new_client):
            ready, error = await runtime._connect_speaker_worker()
        assert ready and error is None
        assert controller.speaker_client is new_client
        assert controller.speaker_sensor is not old_sensor
        assert await controller.speaker_sensor.embed_pcm(b"pcm") == (0.0, 1.0)
        old_client.embed_pcm.assert_not_awaited()
        assert controller._speaker_snapshot is None
        assert not runtime.startup_errors
    asyncio.run(scenario())


def test_worker_retry_validates_cached_readiness_before_accepting_it():
    async def scenario():
        runtime = SessionRuntime.__new__(SessionRuntime)
        runtime._speaker_worker_lock = asyncio.Lock()
        runtime._speaker_worker_process = SimpleNamespace(returncode=None)
        runtime.state = RuntimeState()
        runtime.state.set_service("speaker", "READY")
        stale = SimpleNamespace(connected=True, degraded=False, close=AsyncMock(),
            health=AsyncMock(side_effect=SpeakerWorkerError("声纹健康检查超时")))
        runtime.speaker = stale
        runtime._connect_speaker_worker = AsyncMock(return_value=(True, None))
        assert await runtime.ensure_speaker_worker()
        stale.health.assert_awaited_once()
        stale.close.assert_awaited_once()
        runtime._connect_speaker_worker.assert_awaited_once()
    asyncio.run(scenario())


def test_single_negative_snapshot_does_not_veto_until_sustained_evidence():
    from voice_terminal.speaker.session import SessionSpeakerPolicy
    from voice_terminal.config import SpeakerConfig
    controller = object.__new__(RealtimeController)
    controller.speaker_mode = "filter"
    controller.workspace = SimpleNamespace(turn_id="t", generation=3)
    controller.speaker_config = SpeakerConfig()
    controller.speaker_policy = SessionSpeakerPolicy(controller.speaker_config, lambda _: 0.2)
    controller._speaker_snapshot = _snapshot(RollingSpeakerIdentity.NON_OWNER)
    assert not controller.speaker_vetoes_turn("t")
    for index in range(3):
        controller.speaker_policy.observe((1.0, 0.0), turn_id="t", generation=3,
            start=index*6400, end=(index+1)*6400, speech_ms=400)
    assert controller.speaker_vetoes_turn("t")
    controller.speaker_mode = "observe"
    assert not controller.speaker_vetoes_turn("t")


def test_heartbeat_schedules_one_shot_at_plus_300ms():
    calls = []

    class FakeHandle:
        def cancel(self):
            pass

        def cancelled(self):
            return False

    loop = SimpleNamespace(
        time=lambda: 10.0,
        call_at=lambda when, callback, *args: (calls.append((when, callback, args)), FakeHandle())[1],
    )
    controller = object.__new__(EpisodeController)
    controller.speaker_sensor = object()
    controller.episode = SimpleNamespace(scheduler=SimpleNamespace(interval=0.4))
    controller._speaker_timer_handle = None
    with patch("voice_terminal.controller.episode_controller.asyncio.get_running_loop", return_value=loop):
        controller._speaker_heartbeat_pulse(SimpleNamespace(scheduled_at=10.0, episode_generation=1, sequence=7))
    assert len(calls) == 1
    assert abs(calls[0][0] - 10.3) < 1e-9
    assert calls[0][2] == (1, 7)


def test_inflight_speaker_result_does_not_mark_replaced_input_turn():
    async def scenario():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def analyze(**_kwargs):
            entered.set()
            await release.wait()
            return _snapshot(RollingSpeakerIdentity.NON_OWNER)

        controller = object.__new__(EpisodeController)
        controller.speaker_sensor = SimpleNamespace(latest_sample=32_000, analyze=analyze)
        controller.workspace = SimpleNamespace(turn_id="old", generation=1)
        controller._speaker_turn_start_sample = 0
        controller._owner_barge_start_sample = None
        controller._owner_barge_candidate_id = None
        controller._speaker_snapshot = None
        controller.speaker_mode = "off"
        task = asyncio.create_task(controller._analyze_speaker_snapshot(1))
        await entered.wait()
        controller.workspace = SimpleNamespace(turn_id="new", generation=1)
        release.set()
        await task
        assert controller._speaker_snapshot is None

    asyncio.run(scenario())


def test_repeated_heartbeat_persists_identity_and_score_in_snapshot():
    from voice_terminal.config import SpeakerConfig
    from voice_terminal.speaker.session import SessionSpeakerPolicy

    async def scenario():
        controller = object.__new__(EpisodeController)
        controller.workspace = SimpleNamespace(turn_id="speaker-turn", generation=1)
        controller.speaker_config = SpeakerConfig()
        controller.speaker_policy = SessionSpeakerPolicy(controller.speaker_config, lambda _: 0.8)
        controller.speaker_policy.activate("manual")
        controller._speaker_turn_start_sample = 0
        controller._owner_barge_start_sample = None
        controller._owner_barge_candidate_id = None
        controller._speaker_snapshot = None
        controller.speaker_mode = "observe"
        controller.state = RuntimeState()
        controller._publish = AsyncMock()
        controller._flush_speaker_admissions = AsyncMock()
        for sequence in range(1, 4):
            raw = replace(_snapshot(RollingSpeakerIdentity.UNKNOWN, end=sequence * 6400),
                          score=None, embedding=(1.0, 0.0), new_speech_ms=400)
            controller.speaker_sensor = SimpleNamespace(latest_sample=sequence * 6400,
                                                       analyze=AsyncMock(return_value=raw))
            await controller._analyze_speaker_snapshot(sequence)
            saved = controller._speaker_snapshot
            assert saved.identity == RollingSpeakerIdentity.OWNER
            assert saved.score == controller.speaker_policy.last_scores["combined_score"]
            assert saved.reason in {"owner_confirmed", "owner_continuity"}
            assert controller.state.current["speaker_rolling"]["state"] == "owner"
            assert controller.state.current["speaker_rolling"]["score"] == saved.score
            assert controller._publish.await_args.args[0].payload["state"]["score"] == saved.score
            assert raw.identity == RollingSpeakerIdentity.UNKNOWN  # 原始不可变快照保留。
        assert controller._publish.await_count == 3
    asyncio.run(scenario())


def test_agent_veto_consumes_pending_user_input_before_dispatch():
    async def scenario():
        agent = object.__new__(AgentEpisodeRuntime)
        agent.scheduler = SimpleNamespace(
            window_index=0, secondary_window_index=0, final_pending=False, interval=0.4,
            heartbeat=lambda _at: None,
            secondary_due=lambda _previous_window: False,
            normal_due=lambda _meaningful, *, at_heartbeat: at_heartbeat,
        )
        agent._immediate_system_check = None
        agent.active_request = None
        agent.pending = {"USER_SEGMENT_UPDATED"}
        agent.inputs = {"t": {"text": "non-owner partial"}}
        agent.last_turn_id = "t"
        agent._pending_transcript_turn_id = None
        agent._pending_since = 1.0
        agent.admit_user_turn = lambda _turn: False
        agent._meaningful_pending = lambda: set(agent.pending)
        agent._dispatch_allowed = lambda: True
        async def log(_kind, **_kwargs):
            return None
        agent.log = log
        async def forbidden(*_args, **_kwargs):
            raise AssertionError("speaker-vetoed text was dispatched")
        agent._start_dispatch = forbidden
        await agent._on_heartbeat(10.0)
        assert not agent.pending
        assert "t" not in agent.inputs
    asyncio.run(scenario())


def test_protected_gate_uses_output_generation_after_input_retirement():
    class Player:
        running = True

        def has_started(self, key):
            assert key == "input_1:4"
            return True

    controller = object.__new__(InputController)
    controller.player = Player()
    controller.workspace = None
    controller.output = SimpleNamespace(
        handle=SimpleNamespace(workspace=SimpleNamespace(playback_key="input_1:4", playback_started=True)),
    )
    controller.audio_processor = SimpleNamespace(enabled=True, protected_interruption_available=False)
    assert not controller._barge_in_protected_available()


def test_owner_barge_requires_current_candidate_owner_before_stop():
    async def scenario():
        calls = []
        controller = object.__new__(EpisodeController)
        controller._owner_barge_candidate_id = None
        controller._owner_barge_start_sample = None
        controller._owner_barge_started_at = None
        controller._owner_barge_output_key = None
        controller._owner_barge_expired = False
        controller._speaker_snapshot = None
        controller._speaker_snapshot_barge_id = None
        controller._speech_start_sample = 0
        controller._recent = deque([AudioFrame(b"\x01\x00" * 16_000, 0, 1.0),
                                    AudioFrame(b"\x01\x00" * 16_000, 16_000, 2.0)])
        controller.barge_in_gate = SimpleNamespace(candidate_started_at=0.1, reset=lambda: calls.append("reset"))
        controller.turns = SimpleNamespace(invalidate=lambda: calls.append("invalidate"))
        controller.player = object()
        controller._barge_in_protected_available = lambda: True
        async def state_event(*_args, **_kwargs):
            calls.append("state")
        async def speech_activity(*_args, **_kwargs):
            calls.append("speech")
        async def cancel_turn(*_args, **_kwargs):
            calls.append("cancel")
        async def new_turn(*_args, **_kwargs):
            calls.append("new_turn")
        async def log(*_args, **_kwargs):
            return None
        controller._state_event = state_event
        controller._cancel_turn = cancel_turn
        controller._new_turn = new_turn
        controller.episode = SimpleNamespace(speech_activity=speech_activity, log=log)
        handle = SimpleNamespace(
            workspace=SimpleNamespace(playback_key="input_1:4", timings={}), speech_id="speech_1", turn_id="input_1",
        )
        activity = SimpleNamespace(is_speech=True)
        decision = SimpleNamespace(candidate=True, confirmed=True, duration_ms=2000)
        progress = {"output_estimated_ms": 4000}
        await controller._observe_owner_barge(
            activity, SimpleNamespace(start_sample=0, end_sample=16_000, captured_at=1.0),
            handle, progress, decision,
        )
        assert "speech" not in calls
        controller._speaker_snapshot = _snapshot(RollingSpeakerIdentity.NON_OWNER)
        controller._speaker_snapshot_barge_id = controller._owner_barge_candidate_id
        await controller._observe_owner_barge(
            activity, SimpleNamespace(start_sample=16_000, end_sample=32_000, captured_at=2.0),
            handle, progress, decision,
        )
        assert "speech" not in calls
        assert controller._owner_barge_expired
        # A new candidate can begin after silence; only fresh owner evidence
        # from that candidate may authorize the next interruption.
        controller._owner_barge_expired = False
        controller._speaker_snapshot = None
        controller.barge_in_gate = BargeInGate()
        controller.barge_in_gate.prime(1.0)
        decision = controller.barge_in_gate.feed(activity, now=1.0, near_voice=True)
        await controller._observe_owner_barge(
            activity, SimpleNamespace(start_sample=0, end_sample=16_000, captured_at=1.0),
            handle, progress, decision,
        )
        candidate = controller._owner_barge_candidate_id
        controller._speaker_snapshot = _snapshot(RollingSpeakerIdentity.OWNER)
        controller._speaker_snapshot_barge_id = candidate
        decision = controller.barge_in_gate.feed(activity, now=1.25, near_voice=True)
        await controller._observe_owner_barge(
            activity, SimpleNamespace(start_sample=16_000, end_sample=32_000, captured_at=1.25),
            handle, progress, decision,
        )
        assert "speech" not in calls  # 主人已确认，但未达到 500 毫秒不能打断。
        owner_snapshot = controller._speaker_snapshot
        controller._speaker_snapshot = None
        decision = controller.barge_in_gate.feed(activity, now=1.5, near_voice=True)
        await controller._observe_owner_barge(
            activity, SimpleNamespace(start_sample=16_000, end_sample=32_000, captured_at=1.5),
            handle, progress, decision,
        )
        assert decision.confirmed
        assert "speech" not in calls  # 满 500 毫秒后仍须等待当前候选的主人确认。
        controller._speaker_snapshot = owner_snapshot
        decision = controller.barge_in_gate.feed(activity, now=1.75, near_voice=True)
        await controller._observe_owner_barge(
            activity, SimpleNamespace(start_sample=16_000, end_sample=32_000, captured_at=1.75),
            handle, progress, decision,
        )
        assert calls.index("speech") < calls.index("cancel") < calls.index("new_turn")
        assert calls[-1] == "new_turn"
    asyncio.run(scenario())


def _owner_boundary_harness(*, grace=False):
    calls = []
    controller = object.__new__(EpisodeController)
    controller._owner_barge_candidate_id = "old-candidate"
    controller._owner_barge_start_sample = 0
    controller._owner_barge_started_at = 0.0
    controller._owner_barge_output_key = "output"
    controller._owner_barge_expired = False
    controller._speaker_snapshot = _snapshot(RollingSpeakerIdentity.OWNER, start=0, end=6400)
    controller._speaker_snapshot_barge_id = "old-candidate"
    controller._speech_start_sample = 6400
    controller._vad_origin = 0
    controller.player = None
    controller._recent = deque([AudioFrame(bytes(32000), 0, 1.0)])
    controller.barge_in_gate = SimpleNamespace(candidate_started_at=.4, reset=lambda: calls.append("reset"))
    controller.turns = SimpleNamespace(invalidate=lambda: calls.append("invalidate"))
    controller._barge_in_protected_available = lambda: True
    controller._ensure_speaker_policy = lambda: None
    controller.speaker_config = SimpleNamespace(confirm_threshold=.6)
    controller.speaker_policy = SimpleNamespace(
        grace=lambda: grace, state=lambda *_args: None,
        begin_candidate=lambda candidate, **values: calls.append((candidate, values)),
    )
    async def state_event(*_args, **_kwargs):
        calls.append("state")
    async def speech_activity(*_args, **_kwargs):
        calls.append("speech")
    async def cancel_turn(*_args, **_kwargs):
        calls.append("cancel")
    async def new_turn(*_args, **_kwargs):
        calls.append("new_turn")
    controller._state_event = state_event
    controller._cancel_turn = cancel_turn
    controller._new_turn = new_turn
    controller.episode = SimpleNamespace(speech_activity=speech_activity, log=AsyncMock())
    handle = SimpleNamespace(workspace=SimpleNamespace(playback_key="output", timings={}), speech_id="speech", turn_id="turn")
    return controller, calls, handle


def test_owner_mixed_boundary_retires_old_proof_and_waits_for_new_candidate_owner():
    async def scenario():
        controller, calls, handle = _owner_boundary_harness()
        mixed = VadActivity(True, True, True, 6400, 6400,
            (VadBoundary("end", 6400), VadBoundary("start", 6400)))
        decision = BargeInDecision(True, True, 500, "confirmed", .4)
        await controller._observe_owner_barge(mixed,
            AudioFrame(bytes(640), 15680, 1.0), handle, {}, decision)

        candidate = controller._owner_barge_candidate_id
        assert candidate != "old-candidate"
        assert controller._owner_barge_start_sample == 6400
        assert "speech" not in calls  # The old, still-fresh OWNER snapshot cannot transfer.

        controller._speaker_snapshot = _snapshot(RollingSpeakerIdentity.OWNER, start=6400, end=16000)
        controller._speaker_snapshot_barge_id = candidate
        # The mapping may move slightly between frames; confirmation belongs
        # to the stored onset time, rather than a newly inverted sample time.
        await controller._observe_owner_barge(VadActivity(True, False, False),
            AudioFrame(bytes(640), 17280, 1.101), handle, {}, decision)
        assert calls.index("speech") < calls.index("cancel") < calls.index("new_turn")

    asyncio.run(scenario())


def test_owner_mixed_boundary_unlocks_expired_candidate_for_new_interval():
    async def scenario():
        controller, calls, handle = _owner_boundary_harness()
        controller._owner_barge_expired = True
        activity = VadActivity(True, True, True, 6400, 6400,
            (VadBoundary("end", 6400), VadBoundary("start", 6400)))
        await controller._observe_owner_barge(activity, AudioFrame(bytes(640), 15680, 1.0),
            handle, {}, BargeInDecision(True, False, 200, "candidate", .4))
        assert not controller._owner_barge_expired
        assert controller._owner_barge_candidate_id not in {None, "old-candidate"}
        assert controller._owner_barge_start_sample == 6400
        assert "speech" not in calls

    asyncio.run(scenario())


def test_closed_segment_confirmation_cannot_authorize_reopened_owner_candidate():
    async def scenario():
        controller, calls, handle = _owner_boundary_harness(grace=True)
        mixed = VadActivity(True, True, True, 6400, 6400,
            (VadBoundary("end", 6400), VadBoundary("start", 6400)))
        # Even activation grace cannot lend the closed interval's 500 ms to
        # the different interval that remains open at the end of this batch.
        await controller._observe_owner_barge(mixed, AudioFrame(bytes(640), 15680, 1.0),
            handle, {}, BargeInDecision(True, True, 500, "confirmed", 0., .4))
        assert controller._owner_barge_start_sample == 6400
        assert "speech" not in calls
        await controller._observe_owner_barge(VadActivity(True, False, False),
            AudioFrame(bytes(640), 17280, 1.1), handle, {},
            BargeInDecision(True, True, 500, "confirmed", .4))
        assert "speech" in calls

    asyncio.run(scenario())


def test_closed_batch_owner_candidate_uses_qualified_segment_sample_start():
    async def scenario():
        controller, calls, handle = _owner_boundary_harness()
        controller._clear_owner_barge_candidate()
        controller._speaker_snapshot = None
        controller._speech_start_sample = None
        activity = VadActivity(False, True, True, 14400, 0, (
            VadBoundary("start", 0), VadBoundary("end", 2400),
            VadBoundary("start", 3200), VadBoundary("end", 14400),
        ))
        await controller._observe_owner_barge(activity, AudioFrame(bytes(640), 15680, 1.0),
            handle, {}, BargeInDecision(True, True, 650, "confirmed", .2, .9))
        assert controller._owner_barge_start_sample == 3200
        assert controller._owner_barge_started_at == .2
        assert calls[0][1]["start_sample"] == 3200
        assert "speech" not in calls

    asyncio.run(scenario())


def test_owner_barge_aec_failure_never_falls_back_to_unprotected_stop():
    async def scenario():
        calls = []
        controller = object.__new__(EpisodeController)
        controller.owner_only_barge_in = True
        controller.state = SimpleNamespace(listening=True)
        async def log(*_args, **_kwargs):
            calls.append("suppressed")
        controller.episode = SimpleNamespace(closed=False, log=log)
        handle = SimpleNamespace(workspace=SimpleNamespace(playback_started=True))
        controller.output = SimpleNamespace(active=True, handle=handle)
        controller.player = object()
        controller._playback_progress = lambda _handle: {"remaining_ms": 1000}
        controller._barge_in_protected_available = lambda: False
        controller.barge_in_gate = SimpleNamespace(reset=lambda: calls.append("gate_reset"))
        controller._owner_barge_candidate_id = "candidate"
        controller._owner_barge_start_sample = 0
        controller._owner_barge_started_at = 1.0
        controller._owner_barge_output_key = "output"
        async def forbidden(_handle):
            raise AssertionError("AEC failure stopped owner-only playback")
        controller._handle_aec_unavailable = forbidden
        result = await controller._observe_activity(
            SimpleNamespace(is_speech=True), SimpleNamespace(captured_at=1.2),
        )
        assert result is None
        assert calls == ["gate_reset", "suppressed"]
        assert controller._owner_barge_candidate_id is None
    asyncio.run(scenario())


def test_playback_finishing_before_owner_confirmation_returns_to_normal_input():
    async def scenario():
        calls = []
        controller = object.__new__(EpisodeController)
        controller.state = SimpleNamespace(listening=True)
        controller._owner_barge_candidate_id = "pending"
        controller._owner_barge_start_sample = 0
        controller._owner_barge_started_at = 1.0
        controller._owner_barge_output_key = "output"
        controller._owner_barge_expired = True
        controller._barge_trace_state = "pending"
        handle = SimpleNamespace(workspace=SimpleNamespace(playback_started=True))
        controller.output = SimpleNamespace(active=True, handle=handle)
        controller.player = object()
        controller._playback_progress = lambda _handle: {"remaining_ms": 0}
        controller.barge_in_gate = SimpleNamespace(reset=lambda: calls.append("gate_reset"))

        async def speech_activity(value):
            calls.append(("ordinary_speech", value))

        controller.episode = SimpleNamespace(closed=False, speech_activity=speech_activity)
        result = await controller._observe_activity(
            SimpleNamespace(is_speech=True), SimpleNamespace(captured_at=1.2),
        )
        assert result.is_speech
        assert controller._owner_barge_candidate_id is None
        assert controller._owner_barge_expired is False
        assert calls == ["gate_reset", ("ordinary_speech", True)]

    asyncio.run(scenario())


def test_owner_barge_deadline_expires_without_stop():
    async def scenario():
        controller = object.__new__(EpisodeController)
        controller._owner_barge_candidate_id = "candidate"
        controller._owner_barge_start_sample = 0
        controller._owner_barge_started_at = 1.0
        controller._owner_barge_output_key = "output"
        controller._owner_barge_expired = False
        controller.barge_in_gate = SimpleNamespace(reset=lambda: None)
        result = await controller._observe_owner_barge(
            SimpleNamespace(is_speech=True),
            SimpleNamespace(start_sample=40_000, end_sample=40_320, captured_at=3.6),
            SimpleNamespace(workspace=SimpleNamespace(playback_key="output", timings={}), speech_id="speech"),
            {"output_estimated_ms": 1000},
            SimpleNamespace(candidate=True, confirmed=True, duration_ms=2500),
        )
        assert result is None
        assert controller._owner_barge_expired
        assert controller._owner_barge_candidate_id is None
    asyncio.run(scenario())
