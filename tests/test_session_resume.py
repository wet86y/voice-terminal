"""跨进程会话恢复：模型语义、聊天顺序与后台绑定共用重置边界。"""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from voice_terminal.config import AppConfig, DshConfig, PersonaConfig
from voice_terminal.dsh.bridge import DshMappingStore, DshShadowAgentSession
from voice_terminal.server.websocket import SessionRuntime
from voice_terminal.session.contracts import DeliveryReport
from voice_terminal.session.conversation_log import ASSISTANT_SPEECH, USER_TURN
from voice_terminal.session.ledger import SessionLedger


def resume_ledger(root: Path) -> SessionLedger:
    ledger = SessionLedger()
    ledger.attach_storage(root, cache_bytes=256, resume=True)
    return ledger


def make_runtime(root: Path) -> SessionRuntime:
    config = AppConfig(persona=PersonaConfig(directory=root / "config/persona"),
                       dsh=replace(DshConfig(), home_dir=root / ".local/data/dsh"))
    runtime = SessionRuntime(config, runtime_data_dir=root / ".local")
    runtime._restore_or_persist_voice_identity()
    runtime.state.wake_always_on = False
    return runtime


class PersistedBridgeClient:
    """测试宿主：持久会话与进程内绑定分开，重复创建旧身份会被拒绝。"""

    def __init__(self):
        self.persisted = set()
        self.archived = set()
        self.boundaries = {}
        self.bindings = {}
        self.calls = []

    async def call(self, operation, payload):
        self.calls.append((operation, dict(payload)))
        identity = payload["dsh_session_id"]
        if operation != "session.open":
            if identity not in self.persisted:
                return {"result": "not_found", "reason": "session_missing"}
            if identity in self.archived and not payload.get("archive_only") and operation not in {"session.export", "session.cancel"}:
                self.bindings.pop(identity, None)
                return {"result": "not_found", "reason": "session_archived"}
        if operation in {"session.open", "session.resume"}:
            if operation == "session.open":
                assert identity not in self.persisted, "已有会话必须恢复，不能重新创建"
                self.persisted.add(identity)
            else:
                assert identity in self.persisted
            self.bindings[identity] = {"state": "active", "context_revision": 0, "activation_id": ""}
        elif operation == "session.state":
            return {"result": "accepted", **self.bindings[identity]} if identity in self.bindings else {"result": "not_found"}
        elif operation == "session.cancel":
            self.bindings[identity]["activation_id"] = ""
        elif operation == "session.retire":
            self.bindings[identity]["state"] = "retired"
        elif operation == "session.reset":
            if identity not in self.bindings:
                return {"result": "not_found"}
            if self.boundaries.get(identity) == payload["request_id"]:
                return {"result": "duplicate"}
            self.boundaries[identity] = payload["request_id"]
            self.bindings[identity].update(voice_session_id=payload["target_voice_session_id"],
                epoch=payload["target_epoch"], context_revision=0, activation_id="")
        elif operation == "session.compact":
            outcome = "published" if payload["mode"] == "manual" else "dispatched"
            return {"result": "accepted", "outcomes": {"root": outcome, "monitor": "inactive"}}
        elif operation == "session.export":
            return {"result": "accepted", "records": [], "total": 0, "record_start": 0, "next_offset": None}
        elif operation in {"context.snapshot", "context.update"}:
            self.bindings[identity]["context_revision"] = payload["context_revision"]
        elif operation == "wake":
            self.bindings[identity]["activation_id"] = payload["activation_id"]
        return {"protocol_version": "2.0", "result": "accepted"}


def shadow_session(runtime, client, root):
    return DshShadowAgentSession(client=client, mapping_store=DshMappingStore(root / "mapping.json"),
                                context_source=runtime.shadow_context,
                                voice_session_id=runtime.conversation.conversation_id, workspace=root)


def test_restart_restores_model_history_heard_speech_refinement_and_chat_order(tmp_path):
    first = make_runtime(tmp_path)
    identity = first.conversation.conversation_id
    first.history.commit_input("turn-a", "明天开会")
    first.history.append_record({"turn_id": "turn-a", "transcript": "明天开会"})
    first.history.update_input_refinement("turn-a", "明天下午开会")
    delivery = DeliveryReport(status="partial", termination="interrupted", heard_text="已记下",
                              unheard_text="这部分尚未播放")
    first.history.commit_delivery("speech-a", "已记下。这部分尚未播放", delivery)
    first.history.conversation.append(USER_TURN, conversation_id=identity, turn_id="turn-a", text="明天开会")
    first.history.conversation.append(ASSISTANT_SPEECH, conversation_id=identity, speech_id="speech-a", text="已记下")
    expected_context = first.history.context_messages("")
    expected_chat = first.history.conversation.snapshot()
    expected_shadow = first.shadow_context.shadow_context_snapshot()
    expected_calendar = first.conversation.calendar_baseline
    assert first.history.close_storage()

    second = make_runtime(tmp_path)
    try:
        assert second.conversation.conversation_id == identity
        assert second.conversation.calendar_baseline == expected_calendar
        assert second.history.context_messages("") == expected_context
        assert second.history.conversation.snapshot() == expected_chat
        assert second.shadow_context.shadow_context_snapshot() == expected_shadow
        assert second.history.records[0].details["refined_text"] == "明天下午开会"
        assert not second.history.commit_delivery("speech-a", "重复交付", delivery)
        second.history.conversation.append(USER_TURN, conversation_id=identity, turn_id="turn-b", text="继续")
        assert second.history.conversation.latest_seq == 3
        assert second.history.journal.cache_size <= second._history_cache_bytes
    finally:
        assert second.history.close_storage()


def test_another_python_process_recovers_full_history_and_bounded_chat(tmp_path):
    ledger = resume_ledger(tmp_path)
    for index in range(205):
        ledger.commit_input(f"turn-{index}", f"消息{index}")
        ledger.conversation.append(USER_TURN, conversation_id="conversation-test", turn_id=f"turn-{index}", text=f"消息{index}")
    assert ledger.close_storage()
    script = """
import json, sys
from pathlib import Path
from voice_terminal.session.ledger import SessionLedger
ledger = SessionLedger()
ledger.attach_storage(Path(sys.argv[1]), resume=True)
print(json.dumps({'history_count': len(ledger.context_messages('')), 'chat': ledger.conversation.snapshot()}, ensure_ascii=False))
assert ledger.close_storage()
"""
    child = subprocess.run([sys.executable, "-X", "utf8", "-c", script, str(tmp_path)],
                           capture_output=True, text=True, encoding="utf-8", check=True)
    restored = json.loads(child.stdout)
    assert restored["history_count"] == 205
    assert restored["chat"]["latest_seq"] == 205
    assert len(restored["chat"]["entries"]) == 200
    assert restored["chat"]["entries"][0]["text"] == "消息5"


def test_abrupt_process_exit_keeps_flushed_history_without_shutdown_export(tmp_path):
    script = """
import os, sys
from pathlib import Path
from voice_terminal.session.ledger import SessionLedger
from voice_terminal.session.conversation_log import USER_TURN
ledger = SessionLedger()
ledger.attach_storage(Path(sys.argv[1]), resume=True)
ledger.commit_input('turn-crash', '直接退出前的消息')
ledger.conversation.append(USER_TURN, conversation_id='conversation-crash', turn_id='turn-crash', text='直接退出前的消息')
assert ledger.journal.flush()
os._exit(0)
"""
    subprocess.run([sys.executable, "-X", "utf8", "-c", script, str(tmp_path)], check=True)
    assert not (tmp_path / "active-session.md").exists()
    restored = resume_ledger(tmp_path)
    try:
        assert restored.has_input("turn-crash")
        assert restored.conversation.snapshot()["entries"][0]["text"] == "直接退出前的消息"
    finally:
        assert restored.close_storage()


def test_checkpoint_failure_preserves_previous_state_and_retries_all_dependencies(tmp_path):
    ledger = resume_ledger(tmp_path)
    assert ledger.journal.flush()
    path = ledger.journal.path
    try:
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TRIGGER fail_input BEFORE INSERT ON records "
                               "WHEN NEW.bucket LIKE 'entries-%' BEGIN SELECT RAISE(FAIL, 'disk failure'); END;")
        ledger.commit_input("pending", "失败后必须保留的消息")
        ledger.conversation.append(USER_TURN, conversation_id="conversation-test", turn_id="pending", text="失败后必须保留的消息")
        assert not ledger.journal.flush()
        with sqlite3.connect(path) as connection:
            state = json.loads(connection.execute("SELECT body FROM records WHERE bucket='session-state'").fetchone()[0])
            assert state["sequences"]["entries"]["count"] == 0
            assert state["conversation"]["latest_seq"] == 0
            connection.execute("DROP TRIGGER fail_input")
        assert ledger.has_input("pending")
        assert ledger.journal.flush()
    finally:
        with sqlite3.connect(path) as connection:
            connection.execute("DROP TRIGGER IF EXISTS fail_input")
        assert ledger.close_storage()
    restored = resume_ledger(tmp_path)
    try:
        assert restored.has_input("pending")
        assert restored.conversation.latest_seq == 1
    finally:
        assert restored.close_storage()


def test_reset_namespace_and_epoch_survive_restart_without_resurrecting_old_history(tmp_path):
    ledger = resume_ledger(tmp_path)
    ledger.commit_input("old", "旧会话")
    ledger.reset()
    ledger.commit_input("new", "新会话")
    expected = ledger.context_messages("")
    assert ledger.close_storage()
    restored = resume_ledger(tmp_path)
    try:
        assert restored.context_messages("") == expected
        assert restored.shadow_context_epoch == 2
        assert not restored.has_input("old")
        assert restored.has_input("new")
    finally:
        assert restored.close_storage()


def test_invalid_restore_namespace_preserves_database_and_refuses_empty_history(tmp_path):
    ledger = resume_ledger(tmp_path)
    ledger.commit_input("turn", "不能丢失")
    path = ledger.journal.path
    assert ledger.close_storage()
    with sqlite3.connect(path) as connection:
        state = json.loads(connection.execute("SELECT body FROM records WHERE bucket='session-state'").fetchone()[0])
        del state["sequences"]["entries"]
        connection.execute("UPDATE records SET body=? WHERE bucket='session-state'", (json.dumps(state),))
    with pytest.raises(RuntimeError, match="命名空间无效"):
        resume_ledger(tmp_path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM records WHERE kind='input'").fetchone()[0] == 1


def test_failed_chat_restore_leaves_ledger_reusable_after_checkpoint_repair(tmp_path):
    first = resume_ledger(tmp_path)
    first.commit_input("turn", "修复后仍然能恢复")
    first.conversation.append(USER_TURN, conversation_id="conversation-test", turn_id="turn", text="修复后仍然能恢复")
    path = first.journal.path
    assert first.close_storage()
    with sqlite3.connect(path) as connection:
        valid_body = connection.execute("SELECT body FROM records WHERE bucket='session-state'").fetchone()[0]
        invalid = json.loads(valid_body)
        invalid["conversation"]["latest_seq"] = 0
        connection.execute("UPDATE records SET body=? WHERE bucket='session-state'", (json.dumps(invalid),))
    restored = SessionLedger()
    with pytest.raises(ValueError, match="恢复顺序无效"):
        restored.attach_storage(tmp_path, resume=True)
    assert restored.journal is None
    assert restored.entries == []
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE records SET body=? WHERE bucket='session-state'", (valid_body,))
    restored.attach_storage(tmp_path, resume=True)
    try:
        assert restored.has_input("turn")
        assert restored.conversation.latest_seq == 1
    finally:
        assert restored.close_storage()


def test_stop_start_keeps_voice_and_dsh_identity_and_never_reopens(tmp_path):
    async def scenario():
        runtime = make_runtime(tmp_path)
        client = PersistedBridgeClient()
        session = shadow_session(runtime, client, tmp_path)
        runtime.shadow_session = session
        runtime.controller = SimpleNamespace(start_listening=AsyncMock(), stop_listening=AsyncMock())
        try:
            await session.reconnect()
            identity = (runtime.conversation.conversation_id, session.dsh_session_id)
            await runtime.stop_listening()
            await runtime.start_listening()
            assert (runtime.conversation.conversation_id, session.dsh_session_id) == identity
            assert [name for name, _ in client.calls].count("session.open") == 1
            assert not any(name == "session.retire" for name, _ in client.calls)
        finally:
            await session.close()
            assert runtime.history.close_storage()
    asyncio.run(scenario())


@pytest.mark.parametrize("host_restarted", [False, True])
def test_reinitialize_or_host_restart_reuses_existing_binding_without_replaying_wake(tmp_path, host_restarted):
    async def scenario():
        first = make_runtime(tmp_path)
        client = PersistedBridgeClient()
        old = shadow_session(first, client, tmp_path)
        await old.reconnect()
        identity = old.dsh_session_id
        await old.close()
        assert (await old.mapping_store.load(first.conversation.conversation_id)).state == "idle"
        assert first.history.close_storage()
        if host_restarted:
            client.bindings.clear()
        second = make_runtime(tmp_path)
        current = shadow_session(second, client, tmp_path)
        try:
            await current.reconnect()
            assert current.dsh_session_id == identity
            operations = [name for name, _ in client.calls]
            assert operations.count("session.open") == 1
            assert operations.count("session.resume") == int(host_restarted)
            assert "session.retire" not in operations
            assert "wake" not in operations
            await current.request_wake()
            assert [name for name, _ in client.calls].count("wake") == 1
        finally:
            await current.close()
            assert second.history.close_storage()
    asyncio.run(scenario())


@pytest.mark.parametrize("was_active", [False, True])
def test_component_reconnect_uses_resume_for_same_identity_after_host_restart(tmp_path, was_active):
    async def scenario():
        runtime = make_runtime(tmp_path)
        client = PersistedBridgeClient()
        session = shadow_session(runtime, client, tmp_path)
        try:
            await session.reconnect()
            identity = session.dsh_session_id
            if was_active:
                await session.request_wake()
            client.bindings.clear()
            await session.reconnect()
            assert session.dsh_session_id == identity
            assert session.activation_id is None
            assert [name for name, _ in client.calls].count("session.open") == 1
            assert [name for name, _ in client.calls].count("session.resume") == 1
            assert [name for name, _ in client.calls].count("wake") == int(was_active)
            await session.request_wake()
            assert [name for name, _ in client.calls].count("wake") == int(was_active) + 1
        finally:
            await session.close()
            assert runtime.history.close_storage()
    asyncio.run(scenario())


@pytest.mark.parametrize("unavailable", ["session_missing", "session_archived"])
@pytest.mark.parametrize("host_restarted", [False, True])
def test_missing_or_archived_binding_is_replaced_once_and_reused_after_restart(tmp_path, unavailable, host_restarted):
    async def scenario():
        runtime = make_runtime(tmp_path)
        client = PersistedBridgeClient()
        session = shadow_session(runtime, client, tmp_path)
        try:
            await session.reconnect()
            original = session.dsh_session_id
            if unavailable == "session_missing":
                client.persisted.remove(original)
            else:
                client.archived.add(original)
            if host_restarted:
                client.bindings.clear()
                session._opened = False
            await session.request_wake()
            replacement = session.dsh_session_id
            assert replacement != original
            assert (await session.mapping_store.load(session.voice_session_id)).dsh_session_id == replacement
            assert (original in client.archived) == (unavailable == "session_archived")
            await session.request_wake()
            assert session.dsh_session_id == replacement
            assert [name for name, _ in client.calls].count("session.open") == 2
            assert "session.retire" not in [name for name, _ in client.calls]
            await session.close()
            restored = shadow_session(runtime, client, tmp_path)
            try:
                await restored.reconnect()
                assert restored.dsh_session_id == replacement
                assert [name for name, _ in client.calls].count("session.open") == 2
            finally:
                await restored.close()
        finally:
            await session.close()
            assert runtime.history.close_storage()
    asyncio.run(scenario())


def test_transport_failure_keeps_binding_and_failed_new_candidate_reuses_its_identity(tmp_path):
    from voice_terminal.dsh.bridge import DshBridgeError

    async def scenario():
        runtime = make_runtime(tmp_path)
        client = PersistedBridgeClient()
        session = shadow_session(runtime, client, tmp_path)
        await session.reconnect()
        original = session.dsh_session_id
        call = client.call
        async def offline(operation, payload):
            raise DshBridgeError("连接超时", transport=True)
        client.call = offline
        try:
            with pytest.raises(DshBridgeError):
                await session.request_wake()
            assert session.dsh_session_id == original
            client.call = call
            client.archived.add(original)
            async def failed_create(operation, payload):
                if operation == "session.open":
                    raise DshBridgeError("组件暂时不可写")
                return await call(operation, payload)
            client.call = failed_create
            with pytest.raises(DshBridgeError):
                await session.request_wake()
            candidate = session.dsh_session_id
            assert candidate != original
            assert not (await session.mapping_store.load(session.voice_session_id)).session_created
            client.call = call
            await session.close()
            recovered = shadow_session(runtime, client, tmp_path)
            try:
                await recovered.reconnect()
                assert recovered.dsh_session_id == candidate
                assert [name for name, _ in client.calls].count("session.open") == 2
            finally:
                await recovered.close()
        finally:
            client.call = call
            await session.close()
            assert runtime.history.close_storage()
    asyncio.run(scenario())


def test_repeated_clear_keeps_dsh_identity_and_rejects_old_epoch_mailbox_events(tmp_path):
    async def scenario():
        runtime = make_runtime(tmp_path)
        client = PersistedBridgeClient()
        session = shadow_session(runtime, client, tmp_path)
        runtime.shadow_session = session
        await session.reconnect()
        original_dsh = session.dsh_session_id
        original_voice, original_epoch = session.voice_session_id, session.epoch
        try:
            for index in range(2):
                runtime.history.commit_input(f"old-{index}", "清除前正文")
                await runtime.clear_session()
                assert session.dsh_session_id == original_dsh and session._opened
                assert not runtime.history.entries
                await session.reconnect()
            assert session.epoch == original_epoch + 2
            assert [name for name, _ in client.calls].count("session.open") == 1
            assert [name for name, _ in client.calls].count("session.reset") == 2
            assert "session.retire" not in [name for name, _ in client.calls]
            assert await runtime.publish_voice_event({"source_session_id": original_dsh,
                "voice_session_id": original_voice, "epoch": original_epoch,
                "event_id": "late-old-result", "text": "旧结果"}) == "stale"
            assert await runtime.publish_voice_event({"source_session_id": original_dsh,
                "voice_session_id": session.voice_session_id, "epoch": session.epoch,
                "event_id": "new-result", "text": "本轮结果"}) == "accepted"
        finally:
            await session.close()
            assert runtime.history.close_storage()
    asyncio.run(scenario())


def test_clear_replaces_archived_session_without_unarchiving_it(tmp_path):
    async def scenario():
        runtime = make_runtime(tmp_path)
        client = PersistedBridgeClient()
        session = shadow_session(runtime, client, tmp_path)
        runtime.shadow_session = session
        try:
            await session.reconnect()
            original = session.dsh_session_id
            client.archived.add(original)
            await runtime.clear_session()
            assert session.dsh_session_id != original and session._opened
            assert original in client.archived
            assert (await session.mapping_store.load(runtime.conversation.conversation_id)).dsh_session_id == session.dsh_session_id
        finally:
            await session.close()
            assert runtime.history.close_storage()
    asyncio.run(scenario())


@pytest.mark.parametrize("restart", [False, True])
def test_reset_mapping_write_failure_resumes_same_remote_boundary(tmp_path, restart):
    from voice_terminal.handoff import OrganizedHandoff

    async def scenario():
        runtime = make_runtime(tmp_path)
        client = PersistedBridgeClient()
        session = shadow_session(runtime, client, tmp_path)
        runtime.shadow_session = session
        await session.reconnect()
        original = session.dsh_session_id
        original_epoch = session.epoch
        runtime.history.commit_input("old-input", "需要交接的事项")
        # 旧版手动交接在结算后归档；本用例从已准备的旧事务验证恢复。
        await runtime._settle_session_for_archive()
        runtime._cleanup_in_progress = True
        try:
            archive = await runtime._export_paired_archive(runtime._continuity_snapshot())
        finally:
            runtime._cleanup_in_progress = False
        previous_handoff = OrganizedHandoff("交接后仍需继续核对事项", [], [], archive, tuple(runtime._archive_backlog))
        save = session.mapping_store.save
        failed = False
        async def fail_target_once(mapping):
            nonlocal failed
            if mapping.epoch > original_epoch and not failed:
                failed = True
                raise OSError("模拟目标绑定写盘中断")
            await save(mapping)
        session.mapping_store.save = fail_target_once
        try:
            with pytest.raises(OSError):
                await runtime._commit_handoff(previous_handoff)
            assert runtime._handoff_marker.exists()
            marker = json.loads(runtime._handoff_marker.read_text(encoding="utf-8"))
            if restart:
                assert runtime.history.close_storage()
                runtime = make_runtime(tmp_path)
                session = shadow_session(runtime, client, tmp_path)
                runtime.shadow_session = session
                client.bindings.clear()
            async with runtime._session_lock:
                await runtime._resume_handoff()
            assert session.dsh_session_id == original
            assert runtime.conversation.conversation_id == marker["target_voice_session_id"]
            assert session.epoch == runtime.history.shadow_context_epoch == original_epoch + 1
            assert runtime.continuity.document == "交接后仍需继续核对事项"
            assert not runtime._handoff_marker.exists()
            assert [name for name, _ in client.calls].count("session.open") == 1
            assert len(client.boundaries) == 1
            await session.reconnect()
            assert session.dsh_session_id == original
        finally:
            await session.close()
            assert runtime.history.close_storage()
    asyncio.run(scenario())


def test_identity_checkpoint_failure_recovers_committed_binding_without_second_context_reset(tmp_path):
    async def scenario():
        runtime = make_runtime(tmp_path)
        client = PersistedBridgeClient()
        session = shadow_session(runtime, client, tmp_path)
        runtime.shadow_session = session
        await session.reconnect()
        original = session.dsh_session_id
        def fail_identity():
            raise OSError("模拟本地身份检查点中断")
        runtime._persist_voice_identity = fail_identity
        with pytest.raises(OSError):
            await runtime.clear_session()
        assert runtime.history.close_storage()
        recovered = make_runtime(tmp_path)
        restored = shadow_session(recovered, client, tmp_path)
        recovered.shadow_session = restored
        try:
            async with recovered._session_lock:
                await recovered._resume_handoff()
            await restored.reconnect()
            assert restored.dsh_session_id == original
            assert [name for name, _ in client.calls].count("session.reset") == 1
            assert restored.epoch == recovered.history.shadow_context_epoch == 2
            assert not recovered.history.entries
            assert not recovered._handoff_marker.exists()
        finally:
            await restored.close()
            assert recovered.history.close_storage()
    asyncio.run(scenario())


def test_clear_missing_session_records_unavailability_and_creates_replacement(tmp_path):
    async def scenario():
        runtime = make_runtime(tmp_path)
        client = PersistedBridgeClient()
        session = shadow_session(runtime, client, tmp_path)
        runtime.shadow_session = session
        try:
            await session.reconnect()
            original = session.dsh_session_id
            client.persisted.remove(original)
            runtime.history.commit_input("old-input", "原语音材料仍需保留")
            await runtime.clear_session()
            assert session.dsh_session_id != original and session._opened
            sources = list(runtime.paired_archives.root.glob('*/source.json'))
            assert len(sources) == 1
            raw = json.loads(sources[0].read_text(encoding="utf-8"))
            assert "原语音材料仍需保留" in json.dumps(raw, ensure_ascii=False)
            assert raw["dsh"][0]["data"]["reason"] == "session_missing"
            assert not runtime.history.entries
        finally:
            await session.close()
            assert runtime.history.close_storage()
    asyncio.run(scenario())


def test_lost_wake_receipt_followed_by_archival_rebinds_without_replaying_unknown_action(tmp_path):
    from voice_terminal.dsh.bridge import DshBridgeError

    async def scenario():
        runtime = make_runtime(tmp_path)
        client = PersistedBridgeClient()
        session = shadow_session(runtime, client, tmp_path)
        await session.reconnect()
        original = session.dsh_session_id
        call = client.call
        lost = False
        async def lose_then_archive(operation, payload):
            nonlocal lost
            response = await call(operation, payload)
            if operation == "wake" and not lost:
                lost = True
                client.archived.add(original)
                raise DshBridgeError("服务已接受，回执丢失后会话被归档", transport=True)
            return response
        client.call = lose_then_archive
        try:
            with pytest.raises(DshBridgeError, match="未自动重发"):
                await session.request_wake()
            assert session.dsh_session_id != original
            assert session._opened and session.activation_id is None
            assert not any(name == "wake" and body["dsh_session_id"] != original for name, body in client.calls)
            assert (await session.mapping_store.load(session.voice_session_id)).dsh_session_id == session.dsh_session_id
        finally:
            client.call = call
            await session.close()
            assert runtime.history.close_storage()
    asyncio.run(scenario())


def test_compaction_resumes_only_a_preexisting_root_without_starting_monitor_or_wake(tmp_path):
    async def scenario():
        runtime = make_runtime(tmp_path)
        client = PersistedBridgeClient()
        session = shadow_session(runtime, client, tmp_path)
        await session.compact_context(manual=True)
        assert not client.calls
        await session.reconnect()
        identity = session.dsh_session_id
        client.bindings.clear()
        client.calls.clear()
        restored = shadow_session(runtime, client, tmp_path)
        await restored.compact_context(manual=True)
        assert [name for name, _ in client.calls] == ["session.state", "session.resume", "session.compact"]
        assert client.calls[1][1]["compact_only"] is True
        assert client.calls[-1][1]["mode"] == "manual" and restored.dsh_session_id == identity
        client.calls.clear()
        await restored.compact_context(manual=False)
        assert [name for name, _ in client.calls] == ["session.compact"]
        assert client.calls[0][1]["mode"] == "idle"
        assert runtime.history.close_storage()
    asyncio.run(scenario())
