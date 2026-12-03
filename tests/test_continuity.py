from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

from voice_terminal.agent.episode import AgentEpisodeRuntime
from voice_terminal.continuity import ContinuityManager
from voice_terminal.session.context_frames import ContextLane
from voice_terminal.session.ledger import SessionLedger
from voice_terminal.session.runtime import ConversationRuntime


def test_continuity_keeps_complete_document_and_clears_explicit_empty(tmp_path: Path):
    async def scenario() -> None:
        changed = asyncio.Event()
        path = tmp_path / "continuity.json"
        manager = ContinuityManager(path, on_idle=changed.wait, on_document_changed=lambda _: changed.set())
        manager._replace_document("甲" * 900)
        assert changed.is_set()
        assert len(manager.document) == 900
        assert json.loads(path.read_text(encoding="utf-8"))["document"] == manager.document
        changed.clear()
        manager._replace_document("")
        assert changed.is_set() and manager.document == ""
        assert json.loads(path.read_text(encoding="utf-8"))["document"] == ""
        await manager.close()
    asyncio.run(scenario())


def test_idle_activity_cancels_timer_before_dispatch(tmp_path):
    async def scenario():
        called = asyncio.Event()
        async def dispatch():
            called.set()
        manager = ContinuityManager(tmp_path / "continuity.json", on_idle=dispatch, idle_seconds=0)
        manager.arm(time.time())
        first = manager._idle_task
        manager.user_started()
        await asyncio.gather(first, return_exceptions=True)
        assert not called.is_set()
        manager.arm(time.time())
        await asyncio.wait_for(called.wait(), 1)
        assert not manager.path.exists()
        await manager.close()
    asyncio.run(scenario())


def test_activity_during_dispatched_compaction_keeps_work_and_old_document(tmp_path):
    async def scenario():
        started, release, completed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def dispatch():
            started.set()
            await release.wait()
            completed.set()
        manager = ContinuityManager(tmp_path / "continuity.json", on_idle=dispatch, idle_seconds=0)
        manager._replace_document("已有历史背景")
        manager.arm(time.time())
        await asyncio.wait_for(started.wait(), 1)
        manager.user_started()
        release.set()
        await asyncio.wait_for(completed.wait(), 1)
        assert json.loads(manager.path.read_text(encoding="utf-8"))["document"] == "已有历史背景"
        await manager.close()
    asyncio.run(scenario())


def test_voice_request_includes_continuity_and_scheduled_wake_in_request_tail():
    class Registry:
        def action_definitions(self):
            return []

        def begin_turn(self, _episode_id):
            return None

        def cancel_turn(self, _episode_id):
            return None

    async def emit(*_args):
        return None

    async def close_output():
        return None

    async def scenario() -> None:
        document = ("已完成的背景资料。" * 120) + "\n发布尚未执行；用户要求等到再次明确确认后恢复。归档：D:/history/archives/task/voice.md"
        runtime = AgentEpisodeRuntime(
            None, Registry(), SimpleNamespace(
                status="IDLE", speak_snapshot={"queue_status": "empty", "text_only_queue": True},
                cancel_all=lambda *_args: None,
                close=close_output,
            ), emit,
            conversation=ConversationRuntime(), ledger=SessionLedger(),
            tools_enabled=False,
            continuity_document_provider=lambda: document,
        )
        await runtime.ensure_episode()
        messages = runtime.messages(
            {"SCHEDULED_WAKE"},
            force_context={"scheduled_wakes": [{"task_id": "wake-1", "text": "提醒用户检查发布状态"}]},
        )
        tail = [item for item in messages if item.get("context_lane") == ContextLane.REQUEST_TAIL]
        rendered = "\n".join(item["content"] for item in tail)
        # 整份交接进入请求；尾部的恢复条件和归档路径不能被前 800 字符裁掉。
        assert len(document) > 800 and document in rendered
        assert "【会话衔接资料】以下是历史背景" in rendered
        assert "当前用户表达、设置和运行快照决定本次处理" in rendered
        assert "提醒用户检查发布状态" in rendered
        static = [item for item in messages if item.get("context_lane") == ContextLane.STATIC_INSTRUCTIONS]
        assert all(document not in item["content"] for item in static)
        await runtime.stop()

    asyncio.run(scenario())


def test_kws_silence_anchor_callback_uses_playback_completion_wall_time():
    anchors: list[float] = []

    class Registry:
        def action_definitions(self):
            return []

        def begin_turn(self, _episode_id):
            return None

        def cancel_turn(self, _episode_id):
            return None

    async def emit(*_args):
        return None

    async def close_output():
        return None

    async def scenario() -> None:
        runtime = AgentEpisodeRuntime(
            None, Registry(), SimpleNamespace(
                status="IDLE", speak_snapshot={"queue_status": "empty", "text_only_queue": True},
                cancel_all=lambda *_args: None,
                close=close_output,
            ), emit,
            conversation=ConversationRuntime(), ledger=SessionLedger(),
            defer_silence_until_output=True,
            on_silence_anchor=anchors.append,
        )
        runtime.episode_id = runtime.conversation.conversation_id
        runtime.last_turn_id = "turn-a"
        runtime.inputs["turn-a"] = {"text": "你好", "final": False}
        runtime._identity_turns[runtime.identity()] = "previous-output-turn"
        await runtime.observe("USER_INPUT_FINALIZED", turn_id="turn-a", text="你好")
        finalized = [row for row in runtime.trace if row["kind"] == "USER_INPUT_FINALIZED"]
        assert finalized[-1]["turn_id"] == "turn-a", "定稿日志必须使用当前输入轮次，不能沿用旧输出所有者"
        pending = runtime._pending_silence_anchor
        assert pending is not None
        pending["request_id"] = "request-a"
        expected_wall_time = time.time() + 30
        assert await runtime.playback_completed(
            turn_id="turn-a", conversation_id=runtime.episode_id,
            request_id="request-a",
            playback_completed_at=pending["user_silence_monotonic"] + 1,
            wall_time=expected_wall_time,
        )
        assert anchors == [expected_wall_time]
        await runtime.stop()

    asyncio.run(scenario())
