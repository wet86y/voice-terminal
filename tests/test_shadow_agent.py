from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from types import SimpleNamespace
from voice_terminal.agent.decision_envelope import Action, DecisionEnvelope, SpeechDecision
from voice_terminal.agent.episode import AgentEpisodeRuntime
from voice_terminal.agent.shadow_registry import VoiceShadowRegistry
from voice_terminal.config import AppConfig, ShadowAgentConfig, load_config
from voice_terminal.session.contracts import DeliveryReport
from voice_terminal.session.context import CurrentInput, LLMContextProjector
from voice_terminal.session.ledger import SessionLedger
from voice_terminal.session.runtime import ConversationRuntime
from voice_terminal.shadow_agent import (
    ShadowContextProjector, ShadowEvent, parse_shadow_wake,
    request_shadow_action_definition,
)
from voice_terminal.shadow_agent.events import ShadowEventBuffer
from voice_terminal.server.product import ShadowProductProjection
from voice_terminal.server.websocket import SessionRuntime


def test_request_shadow_contract_is_content_free_and_strict():
    definition = request_shadow_action_definition()
    assert definition["name"] == "request_shadow"
    assert definition["parameters"]["properties"]["request"]["type"] == "boolean"
    assert definition["parameters"]["properties"]["request"]["const"] is True
    assert "true" in definition["parameters"]["properties"]["request"]["description"]
    assert "不表示当前必须向用户说话" in definition["description"]
    assert parse_shadow_wake({"request": True}) is True
    for invalid in ({}, {"request": False}, {"request": True, "text": "x"}, True):
        with pytest.raises(ValueError):
            parse_shadow_wake(invalid)
    assert [row["name"] for row in VoiceShadowRegistry(available=False).action_definitions()] == ["continue_listening"]
    assert [row for row in VoiceShadowRegistry(available=True).action_definitions() if row["name"] == "request_shadow"] == [definition]


def test_shadow_instructions_require_fast_convergence_without_unlimited_authorization():
    instructions = (Path(__file__).parents[1] / "config/shadow_agent/instructions.md").read_text(encoding="utf-8")
    assert "快速识别最新用户意图" in instructions
    assert "减少无意义的思考" in instructions
    assert "已有信息足以形成可靠结论时立即输出" in instructions
    assert "不存在总步骤或总墙钟期限" not in instructions


def test_retired_backend_selection_loads_as_dsh(tmp_path):
    settings = tmp_path / "legacy.yaml"
    settings.write_text("shadow_agent:\n  backend: native\n  runtime_reminder_interval_ms: 6500\n", encoding="utf-8")
    cfg = load_config(settings).shadow_agent
    assert cfg.backend == "dsh"
    assert cfg.runtime_reminder_interval_ms == 6500
    assert cfg.provider.timeout_ms is None


def test_runtime_reminder_interval_rejects_negative_and_accepts_zero():
    assert ShadowAgentConfig(runtime_reminder_interval_ms=0).runtime_reminder_interval_ms == 0
    assert ShadowAgentConfig(runtime_reminder_interval_ms=12345).runtime_reminder_interval_ms == 12345
    with pytest.raises(ValueError):
        ShadowAgentConfig(runtime_reminder_interval_ms=-1)


def test_shadow_projection_tracks_authoritative_facts_but_not_shadow_output():
    ledger = SessionLedger()
    ledger.commit_input("u1", "查一下说明书")
    ledger.update_input_refinement("u1", "查一下安装说明书")
    ledger.commit_delivery("s1", "我来查。", DeliveryReport(
        status="full", heard_text="我来查。", uncertain_text="", unheard_text="",
        precision="complete", termination="completed",
    ))
    before = ledger.shadow_input_revision
    ledger.commit_shadow_event(ShadowEvent("r1", "result", "找到文档", before, "priority"))
    ledger.commit_shadow_event(ShadowEvent("s1", "status", "正在读取", before, "normal"))
    assert before == 3
    assert ledger.shadow_input_revision == before
    snapshot = ledger.shadow_context_snapshot()
    assert [frame.kind for frame in snapshot.frames] == [
        "user_input", "asr_refinement", "delivered_speech",
    ]
    assert all("找到文档" not in json.dumps(frame.content, ensure_ascii=False) for frame in snapshot.frames)
    assert "影子 Agent 事件" in str(ledger.context_messages(""))


def test_projector_merges_unsettled_current_turn_and_freezes_environment():
    ledger = SessionLedger()
    assert ledger.project_shadow_current_turn("u1", "先查北京")
    assert not ledger.project_shadow_current_turn("u1", "先查北京")
    assert ledger.project_shadow_current_turn("u1", "改查上海")
    projector = ShadowContextProjector(ledger, user_profile="称呼用户为老大")
    first = projector.shadow_context_snapshot()
    second = projector.shadow_context_snapshot()
    assert first.frames[0] == second.frames[0]
    assert first.frames[0].kind == "session_environment"
    assert first.frames[0].content["user_profile"] == "称呼用户为老大"
    assert [frame.content["transcript"] for frame in first.frames[1:]] == ["先查北京", "改查上海"]


def test_main_tail_exposes_only_request_scoped_shadow_information():
    ledger = SessionLedger()
    ledger.set_shadow_runtime_state(available=True, active=True)
    ledger.commit_shadow_event(ShadowEvent("p", "progress", "正在核对第二个来源。", 0, "passive"))
    tail = LLMContextProjector.runtime_tail(
        current=CurrentInput(), speak_state={}, shadow=ledger.shadow_runtime_tail(),
    )
    assert "正在核对第二个来源" not in tail
    assert "task" not in tail.lower()
    assert "revision" not in tail.lower()
    ledger.commit_shadow_event(ShadowEvent(
        "i", "information", "正在核对第二个来源。", 0, "agent",
    ))
    tail = LLMContextProjector.runtime_tail(
        current=CurrentInput(), speak_state={},
        shadow=ledger.shadow_runtime_tail(information=ledger.shadow_information_snapshot()),
    )
    assert "正在核对第二个来源" in tail
    ledger.commit_shadow_event(ShadowEvent("r", "result", "完成", 0, "priority"))
    assert ledger.shadow_runtime_tail()["active"] is False


def test_main_action_passes_only_wake_and_projects_current_dispatch_input():
    async def scenario():
        class Registry:
            def action_definitions(self): return [request_shadow_action_definition()]
            def begin_turn(self, _turn): return None

        async def emit(*_args): return None

        ledger, revisions = SessionLedger(), []

        def wake():
            revisions.append(ledger.shadow_input_revision)
            return "started"

        runtime = AgentEpisodeRuntime(
            None, Registry(), SimpleNamespace(status="IDLE"), emit,
            conversation=ConversationRuntime(), ledger=ledger, shadow_waker=wake,
            reasoning_mode="fast",
        )
        runtime.inputs["u1"] = {"text": "当前仍在说的查询原文", "final": False}
        envelope = DecisionEnvelope(
            SpeechDecision("speak", "calm", "我来处理。"),
            (Action("request_shadow", {"request": True}),),
        )
        await runtime._dispatch_actions_v06(("c", "r"), "u1", envelope)
        await asyncio.gather(*tuple(runtime._background_tools))
        assert revisions == [1]
        frame = ledger.shadow_context_snapshot().frames[-1]
        assert frame.kind == "current_dispatch_input"
        assert frame.content["transcript"] == "当前仍在说的查询原文"

    asyncio.run(scenario())


def test_system_output_supersede_waits_for_confirmed_device_stop():
    async def scenario():
        calls = []

        class Output:
            handle = SimpleNamespace(
                speech_id="speech-system",
                workspace=SimpleNamespace(playback_started=False),
            )
            _pending = []

            async def cancel_confirmed(self, speech_id, reason):
                calls.append((speech_id, reason))
                return True

            def cancel(self, *_args, **_kwargs):
                raise AssertionError("system output must use the confirmed cancellation API")

        class Registry:
            def action_definitions(self): return []
            def begin_turn(self, _turn): return None

        async def emit(*_args): return None
        async def log(*_args, **_kwargs): return None

        runtime = AgentEpisodeRuntime(
            None, Registry(), Output(), emit,
            conversation=ConversationRuntime(), ledger=SessionLedger(),
        )
        runtime._system_check_speeches["speech-system"] = {"system_check_id": "check-a"}
        runtime.active_dispatch_context = {"owner_scope": "system_check"}
        runtime.identity = lambda: ("conversation", "request")
        runtime.log = log
        runtime._identity_turns[("conversation", "request")] = "turn-a"

        await runtime._supersede_system_output_without_request_cancel("USER_INPUT_FINALIZED")
        await asyncio.sleep(0)
        assert calls == [("speech-system", "superseded_system_check")]

    asyncio.run(scenario())


def test_recovery_supersede_starts_next_dispatch_while_original_stop_is_pending():
    async def scenario():
        stop_started = asyncio.Event()
        release_stop = asyncio.Event()
        stop_finished = asyncio.Event()
        dispatch_started = asyncio.Event()

        class Output:
            def request_cancel_all(self, reason):
                assert reason == "superseded_recovery"
                stop_started.set()
                async def terminal():
                    await release_stop.wait()
                    stop_finished.set()
                return asyncio.create_task(terminal())

        runtime = object.__new__(AgentEpisodeRuntime)
        runtime.output = Output()
        runtime._pending_output_cancellations = set()
        runtime.recovery_queue = []
        runtime.active_recovery = object()
        runtime._system_check_output_turn_ids = set()
        runtime._system_check_turn_ids = set()
        runtime._identity_turns = {}
        runtime.last_turn_id = None
        runtime.identity = lambda: ("conversation", "request")

        async def log(*_args, **_kwargs): return None
        runtime.log = log

        async def dispatch_inner(*_args, **_kwargs):
            dispatch_started.set()
            return True

        runtime._start_dispatch_inner = dispatch_inner
        runtime._supersede_recovery_without_request_cancel("USER_INPUT_FINALIZED")
        await stop_started.wait()
        dispatch = asyncio.create_task(runtime._start_dispatch(set()))
        await asyncio.sleep(0)
        assert dispatch_started.is_set()
        assert await dispatch is True
        assert not stop_finished.is_set()
        assert len(runtime._pending_output_cancellations) == 1
        release_stop.set()
        await runtime._await_pending_output_cancellations()
        assert stop_finished.is_set()
        assert not runtime._pending_output_cancellations
        await asyncio.sleep(0)

    asyncio.run(scenario())


def test_event_buffer_overwrites_status_and_preserves_semantic_events():
    buffer = ShadowEventBuffer()
    buffer.publish(ShadowEvent("p1", "progress", "旧", 1))
    buffer.publish(ShadowEvent("p2", "progress", "新", 1))
    buffer.publish(ShadowEvent("o1", "information", "发现一", 1))
    buffer.publish(ShadowEvent("o2", "information", "发现二", 1))
    assert [(item.kind, item.text) for item in buffer.drain()] == [
        ("progress", "新"), ("information", "发现二"),
    ]


def test_event_buffer_restore_keeps_newer_visible_state_and_semantic_order():
    buffer = ShadowEventBuffer()
    old_status = ShadowEvent("old-status", "information", "旧状态", 1)
    old_result = ShadowEvent("old-result", "result", "旧结果", 1)
    buffer.publish(old_status)
    buffer.publish(old_result)
    in_flight = buffer.drain()
    buffer.publish(ShadowEvent("new-status", "information", "新状态", 2))
    buffer.publish(ShadowEvent("new-result", "result", "新发现", 2))
    buffer.restore(in_flight)
    assert [(item.event_id, item.text) for item in buffer.drain()] == [
        ("new-status", "新状态"),
        ("old-result", "旧结果"),
        ("new-result", "新发现"),
    ]


def test_new_inputs_are_immediately_visible_in_authoritative_context():
    ledger = SessionLedger()
    ledger.commit_input("u1", "一")
    projector = ShadowContextProjector(ledger)
    ledger.commit_input("u2", "二")
    assert projector.shadow_input_revision == 2
    update = projector.shadow_context_update(1, epoch=ledger.shadow_context_epoch)
    assert update.to_revision == 2
    assert [frame.content["transcript"] for frame in update.frames] == ["二"]
    assert [frame.content["transcript"] for frame in projector.shadow_context_snapshot().frames[1:]] == ["一", "二"]


def test_stopped_input_buffers_information_and_keeps_progress_in_product_only(tmp_path):
    async def scenario():
        runtime = SessionRuntime(AppConfig(), runtime_data_dir=tmp_path / ".local")
        status = ShadowEvent("s", "information", "正在整理", 1)
        progress = ShadowEvent("p", "progress", "已读取文件", 1)
        await runtime._on_shadow_events([status, progress])
        assert runtime.shadow_product.summary == "已读取文件"
        assert [item.event_id for item in runtime._shadow_pending.drain()] == ["s"]

        result = ShadowEvent("r", "result", "整理完成", 1)
        await runtime._on_shadow_events([result])
        assert [item.event_id for item in runtime._shadow_pending.drain()] == ["r"]

    asyncio.run(scenario())


def test_shadow_activity_stream_merges_items_and_discards_stale_runs():
    projection = ShadowProductProjection()
    projection.update_activities([
        {"run_seq": 4, "item_id": "thinking-4", "stream": "thinking", "phase": "started", "text": "正在", "timestamp": "2026-09-07T10:00:00Z"},
        {"run_seq": 4, "item_id": "thinking-4", "stream": "thinking", "phase": "delta", "delta": "分析", "timestamp": "2026-09-07T10:00:01Z"},
        {"run_seq": 4, "item_id": "thinking-4", "stream": "thinking", "phase": "completed", "timestamp": "2026-09-07T10:00:01Z"},
        {"run_seq": 4, "item_id": "tool-4", "stream": "tool", "phase": "started", "tool_name": "files_search", "tool_status": "running", "timestamp": "2026-09-07T10:00:02Z"},
        {"run_seq": 4, "item_id": "tool-4", "stream": "tool", "phase": "completed", "tool_name": "files_search", "tool_status": "completed", "text": "工具执行完成", "timestamp": "2026-09-07T10:00:03Z"},
    ])
    projection.update_activities([
        {"run_seq": 3, "item_id": "late", "stream": "event", "phase": "completed", "event_kind": "result", "text": "旧运行", "timestamp": "2026-09-07T09:59:00Z"},
    ])
    snapshot = projection.snapshot()
    assert [item["item_id"] for item in snapshot["activities"]] == ["thinking-4", "tool-4"]
    assert snapshot["activities"][0]["text"] == "正在分析"
    assert snapshot["activities"][1]["tool_status"] == "completed"
    projection.update_activities([
        {"run_seq": 4, "item_id": "tool-4", "stream": "tool", "phase": "delta", "tool_status": "running", "timestamp": "2026-09-07T10:00:04Z"},
    ])
    assert projection.snapshot()["activities"][1]["tool_status"] == "completed"

    projection.update_activities([
        {"run_seq": 5, "item_id": "run-5", "stream": "lifecycle", "phase": "started", "text": "新运行", "timestamp": "2026-09-07T10:01:00Z"},
    ])
    activity_ids = [item["item_id"] for item in projection.snapshot()["activities"]]
    assert activity_ids[-1] == "run-5"
    assert activity_ids[:2] == ["thinking-4", "tool-4"]
