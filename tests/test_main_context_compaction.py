import asyncio
import json
from dataclasses import replace
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import patch
from unittest.mock import AsyncMock

import pytest

from voice_terminal.agent.context_compaction import start_compaction
from voice_terminal.session.ledger import SessionLedger
from voice_terminal.session.context_generation import ContextGeneration, HistoryItem


def test_actual_ledger_projection_recovers_summary_and_clean_tail(tmp_path):
    with patch('voice_terminal.session.ledger.utc_now_iso', return_value='2026-11-22T14:59:50+08:00'):
        ledger = SessionLedger()
        ledger.attach_storage(tmp_path, cache_bytes=0, resume=True)
        ledger.commit_input('a', '完整原文')
        before = ledger.model_context_messages()
        manager = ledger._model_generation
        source = manager.freeze(1)
        ledger.commit_input('b', '标记后的原文')
        assert manager.publish(source, {'interaction_summary': '用户说了完整原文，原文序号1', 'observation_summary': ''})
        expected = ledger.model_context_messages()
        assert expected[0]['context_lane'] == 'summary'
        assert expected[-1]['content'].endswith('标记后的原文')
        directory = ledger.journal.path.parent
        assert ledger.close_storage()
        restored = SessionLedger()
        restored.attach_storage(directory, resume=True)
        try:
            assert restored.model_context_messages() == expected
            assert [row['text'] for row in restored._model_generation.original_items()] == ['完整原文', '标记后的原文']
            restored.update_input_refinement('b', '晚到的精修')
            assert restored.model_context_messages() == expected
            assert 'asr_final' not in str(before)
        finally:
            restored.close_storage()


def test_main_compaction_does_not_wait_and_excludes_current_transaction():
    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        class Provider:
            async def summarize_context(self, messages):
                rendered = str(messages)
                assert '已闭合原话' in rendered
                assert '当前输入' not in rendered
                entered.set()
                await release.wait()
                return {'interaction_summary': '摘要：原文序号1', 'observation_summary': ''}
        ledger = SessionLedger()
        ledger.commit_input('old', '已闭合原话')
        ledger.commit_input('current', '当前输入')
        ledger.model_context_messages()
        runtime = SimpleNamespace(provider=Provider(), ledger=ledger, context_token_estimate=244800, _background_tools=set())
        assert start_compaction(runtime, 'current')
        await entered.wait()
        assert not ledger._model_generation.task.done()
        # 主链可以继续提交新输入，不取消独立摘要任务。
        ledger.commit_input('next', '新增原话')
        ledger.model_context_messages()
        release.set()
        await ledger._model_generation.task
        assert ledger._model_generation.through_seq == 0
        assert ledger._model_generation.publish_pending()
        projection = str(ledger.model_context_messages())
        assert '当前输入' in projection and '新增原话' in projection
        assert ledger._model_generation.through_seq == 1
        assert ledger.session_state['context_generation']['through_seq'] == 1
    asyncio.run(scenario())


def test_summary_publishes_without_waiting_for_checkpoint_and_recovers(tmp_path):
    ledger = SessionLedger()
    ledger.attach_storage(tmp_path, resume=True)
    try:
        ledger.commit_input('a', '完整原文')
        ledger.model_context_messages()
        source = ledger._model_generation.freeze(1)
        with patch.object(ledger.journal, 'flush', side_effect=AssertionError('主请求不得等待落盘')):
            assert ledger._model_generation.publish(source, {'interaction_summary': '候选摘要', 'observation_summary': ''})
        assert ledger._model_generation.epoch == 2
        assert ledger.session_state['context_generation']['through_seq'] == 1
        assert ledger.entries[0].content
        assert '候选摘要' in str(ledger.model_context_messages())
        directory = ledger.journal.path.parent
    finally:
        ledger.close_storage()
    restored = SessionLedger()
    restored.attach_storage(directory, resume=True)
    try:
        assert '候选摘要' in str(restored.model_context_messages())
        assert restored._model_generation.through_seq == 1
    finally:
        restored.close_storage()


def test_closed_latest_turn_allows_visual_history_to_compact():
    async def scenario():
        class Provider:
            async def summarize_context(self, messages):
                assert '最近已完成交互' in str(messages)
                return {'interaction_summary': '归纳', 'observation_summary': ''}
        ledger = SessionLedger()
        ledger.commit_input('latest', '最近已完成交互')
        ledger.model_context_messages()
        runtime = SimpleNamespace(provider=Provider(), ledger=ledger, context_token_estimate=244800,
                                  _background_tools=set(), _closed_model_turns={'latest'})
        assert start_compaction(runtime, 'latest')
        await ledger._model_generation.task
        assert ledger._model_generation.publish_pending()
        assert ledger._model_generation.through_seq == 1
    asyncio.run(scenario())


def test_transient_summary_failure_has_bounded_retry_with_same_material():
    async def scenario():
        class Transient(Exception):
            retryable = True
        class Provider:
            calls = 0
            material = None
            async def summarize_context(self, messages):
                self.calls += 1
                if self.material is None:
                    self.material = messages
                assert messages is self.material
                raise Transient()
        provider = Provider()
        ledger = SessionLedger()
        ledger.commit_input('old', '完整原文')
        ledger.model_context_messages()
        before = ledger.model_context_messages()
        runtime = SimpleNamespace(provider=provider, ledger=ledger, context_token_estimate=244800,
                                  _background_tools=set(), _closed_model_turns={'old'})
        with patch('voice_terminal.agent.context_compaction.asyncio.sleep', new_callable=AsyncMock) as sleep:
            assert start_compaction(runtime, 'old')
            await ledger._model_generation.task
            assert provider.calls == 3 and sleep.await_count == 2
        assert ledger.model_context_messages() == before
        assert not start_compaction(runtime, 'old')
    asyncio.run(scenario())


def test_chunk_failure_keeps_whole_old_generation_and_originals():
    async def scenario():
        from voice_terminal.session.context_compaction import summary_chunks
        class Provider:
            calls = 0
            async def summarize_context(self, messages):
                self.calls += 1
                if self.calls == 1:
                    return {'interaction_summary': '第一片完整摘要', 'observation_summary': ''}
                assert '第一片完整摘要' in str(messages)
                raise RuntimeError('合成第二片接口失败')
        ledger = SessionLedger()
        ledger.commit_input('closed', '完整原文' * 30)
        before = ledger.model_context_messages()
        runtime = SimpleNamespace(provider=Provider(), ledger=ledger, context_token_estimate=244800,
                                  _background_tools=set(), _closed_model_turns={'closed'})
        with patch('voice_terminal.agent.context_compaction.summary_chunks',
                   side_effect=lambda source: summary_chunks(source, text_chars=17)):
            assert start_compaction(runtime, 'closed')
            await ledger._model_generation.task
        manager = ledger._model_generation
        assert runtime.provider.calls == 2 and manager.last_error == 'RuntimeError'
        assert manager.pending_result is None and manager.epoch == 1
        assert ledger.model_context_messages() == before
        assert ''.join(row['text'] for row in manager.original_items()) == '完整原文' * 30
    asyncio.run(scenario())


@pytest.mark.parametrize('stage', ['freeze', '_prepare_compaction'])
def test_slow_compaction_preparation_does_not_gate_main_request(monkeypatch, stage):
    from tests.main_voice_support import main_voice
    from voice_terminal.agent import context_compaction

    async def scenario():
        entered, release = Event(), Event()
        loop_thread = get_ident()
        original = getattr(ContextGeneration, stage)
        chunks, messages = context_compaction.summary_chunks, context_compaction.summary_messages

        def delayed(manager, *args):
            assert get_ident() != loop_thread
            entered.set()
            assert release.wait(5)
            return original(manager, *args)

        def background_chunks(source):
            assert get_ident() != loop_thread
            yield from chunks(source)

        def background_messages(source):
            assert get_ident() != loop_thread
            return messages(source)

        monkeypatch.setattr(ContextGeneration, stage, delayed)
        monkeypatch.setattr(context_compaction, 'summary_chunks', background_chunks)
        monkeypatch.setattr(context_compaction, 'summary_messages', background_messages)

        class Provider:
            transport = 'responses'
            sent = None

            async def summarize_context(self, _messages):
                return {'interaction_summary': '后台候选摘要', 'observation_summary': ''}

            async def stream_events(self, frames, **_kwargs):
                self.sent = frames
                yield {'type': 'content', 'text': json.dumps({
                    'speak': {'state': 'wait', 'text': '', 'controls': []}, 'actions': []})}
                yield {'type': 'usage', 'usage': {'prompt_tokens': 100}}
                yield {'type': 'finish', 'reason': 'stop'}

        ledger = SessionLedger()
        ledger.commit_input('old', '旧前缀原文')
        ledger.commit_input('current', '当前原文')
        ledger.model_context_messages()
        runtime, _ = main_voice(Provider(), ledger)
        runtime.context_token_estimate = 300000  # 超软上限也不能等待准备。
        manager = ledger._model_generation
        assert start_compaction(runtime, 'current')
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            ledger.commit_input('new', '准备期间的新原文')
            runtime.last_turn_id = 'new'
            runtime.inputs['new'] = {'text': '准备期间的新原文', 'final': True}
            assert await asyncio.wait_for(runtime._step(
                (runtime.episode_id, 'during-prepare'), {'USER_INPUT_FINALIZED'}), 2) == 'completed'
            assert not manager.task.done() and manager.pending_result is None
            assert '旧前缀原文' in str(runtime.provider.sent)
            assert '准备期间的新原文' in str(runtime.provider.sent)
            assert '后台候选摘要' not in str(runtime.provider.sent)
        finally:
            release.set()
            await manager.task
        ready = manager.pending_result
        assert ready is not None
        # 候选已经完成后仍可追加；发布只接管缓存，不把旧输入索引或版本写回。
        ledger.commit_input('late', '就绪后新到的原文')
        ledger.model_context_messages()
        versions = (manager.interaction_version, manager.observation_version)
        assert manager.publish_pending()
        assert manager._projection_partition is ready.projection._projection_partition
        assert manager.interaction_version == versions[0]
        assert manager.observation_version == versions[1] + 1
        frames = ledger.model_context_messages()
        assert '后台候选摘要' in str(frames) and '旧前缀原文' not in str(frames)
        assert all(text in str(frames) for text in ('当前原文', '准备期间的新原文', '就绪后新到的原文'))
        assert manager.input_sequences['late'] == 4

    asyncio.run(scenario())


@pytest.mark.parametrize('change', ['replace', 'parts', 'types', 'epoch'])
def test_ready_compaction_rejects_source_changes_before_request_boundary(change):
    async def scenario():
        manager = ContextGeneration()
        manager.defer_publish = True
        manager.append(HistoryItem(1, 'user', '原始材料', observation=True, cycle_id='cycle',
            parts=({'type': 'image', 'data': 'old', 'width': 1},)))

        async def summarize(_source):
            return {'interaction_summary': '不得发布的旧摘要', 'observation_summary': ''}

        assert manager.maybe_compact(244800, 1, summarize)
        await manager.task
        assert manager.pending_result is not None
        if change == 'replace':
            manager.items[0] = replace(manager.items[0], text='替换后的材料')
        elif change == 'parts':
            manager.items[0].parts[0]['data'] = 'changed'
        elif change == 'types':
            manager.items[0].parts[0]['width'] = True
        else:
            manager.expire_cycle('cycle')
        assert not manager.publish_pending()
        assert manager.through_seq == 0 and not manager.interaction_summary

    asyncio.run(scenario())


def test_reset_during_compaction_preparation_cannot_publish_or_persist_old_result(monkeypatch):
    async def scenario():
        ledger = SessionLedger()
        ledger.commit_input('old', '旧会话')
        ledger.model_context_messages()
        manager = ledger._model_generation
        entered, release = Event(), Event()
        prepare = ContextGeneration._prepare_compaction

        def delayed(view, *args):
            entered.set()
            assert release.wait(5)
            return prepare(view, *args)

        monkeypatch.setattr(ContextGeneration, '_prepare_compaction', delayed)

        async def summarize(_source):
            return {'interaction_summary': '旧摘要', 'observation_summary': ''}

        assert manager.maybe_compact(244800, 1, summarize)
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            ledger.reset()
            ledger.commit_input('new', '新会话')
            assert '新会话' in str(ledger.model_context_messages())
        finally:
            release.set()
            await asyncio.gather(manager.task, return_exceptions=True)
        assert ledger._model_generation is not manager
        assert '旧摘要' not in str(ledger.session_state)
        assert '旧会话' not in str(ledger.model_context_messages())

    asyncio.run(scenario())


def test_session_compaction_threshold_publishes_at_checkpoint_and_preserves_later_input(tmp_path):
    from voice_terminal.agent.context_compaction import compact_session_context
    from voice_terminal.handoff import PendingTransferStore
    async def scenario():
        ledger = SessionLedger()
        ledger.commit_input("old", "静默前已经结算的输入")
        ledger.model_context_messages()
        manager = ledger._model_generation
        entered, release = asyncio.Event(), asyncio.Event()
        async def summarize(messages):
            assert "静默前已经结算" in str(messages)
            entered.set()
            await release.wait()
            return {"interaction_summary": "静默前的摘要", "observation_summary": ""}
        runtime = SimpleNamespace(provider=SimpleNamespace(summarize_context=summarize), ledger=ledger,
            options=SimpleNamespace(max_context_tokens=272000), active_request_source_turn_id=None,
            last_turn_id="old", _closed_model_turns={"old"}, input_scope_closed=False,
            context_token_estimate=95201, _background_tools=set())
        store = PendingTransferStore(tmp_path / "slots.json")
        manager.measured_usage = (manager.epoch, 95200)
        assert await compact_session_context(runtime, manual=False, pending_transfers=store) == "below_threshold"
        assert manager.task is None
        manager.measured_usage = (manager.epoch, 95201)
        assert await compact_session_context(runtime, manual=False, pending_transfers=store) == "scheduled"
        await asyncio.wait_for(entered.wait(), 1)
        ledger.commit_input("new", "摘要期间到达的新话")
        assert "摘要期间到达的新话" in str(ledger.model_context_messages()) and manager.through_seq == 0
        release.set()
        await manager.task
        assert manager.through_seq == 0 and manager.pending_result is not None
        assert manager.publish_pending()
        assert manager.through_seq == 1 and "摘要期间到达的新话" in str(ledger.model_context_messages())
    asyncio.run(scenario())


def test_manual_compresses_full_current_history_and_consumes_only_published_private_material(tmp_path):
    from voice_terminal.config import AppConfig
    from voice_terminal.server.websocket import SessionRuntime
    async def scenario():
        owner = SessionRuntime(AppConfig(), runtime_data_dir=tmp_path)
        identity = owner.conversation.conversation_id
        ledger, slots = owner.history, owner.pending_transfer
        ledger.commit_input("a", "原始第一条")
        ledger.commit_input("b", "末条也要压缩")
        slots.append("s1", "已生成但未传达的私有结果", voice_session_id=identity, source_ref="t1")
        entered, release = asyncio.Event(), asyncio.Event()
        async def summarize(messages):
            assert "末条也要压缩" in str(messages)
            assert "尚未向用户传达" in str(messages) and "私有结果" in str(messages)
            entered.set()
            await release.wait()
            return {"interaction_summary": "本轮已结束，结果仍待传达", "observation_summary": ""}
        episode = SimpleNamespace(provider=SimpleNamespace(summarize_context=summarize), ledger=ledger,
            options=SimpleNamespace(max_context_tokens=272000), active_request_source_turn_id=None,
            last_turn_id="b", _closed_model_turns=set(), input_scope_closed=True, context_token_estimate=10,
            _background_tools=set())
        owner.controller = SimpleNamespace(episode=episode)
        task = asyncio.create_task(owner._compact_voice_session(True))
        await asyncio.wait_for(entered.wait(), 2)
        assert "私有结果" not in str(ledger.model_context_messages())
        assert "私有结果" not in str(ledger.context_messages("")) and slots.snapshot()
        slots.append("s2", "压缩期间新增", voice_session_id=identity, source_ref="t2")
        release.set()
        assert await task == "published"
        await asyncio.gather(*owner._transfer_commits)
        assert [entry["id"] for entry in slots.snapshot()] == ["s2"]
        assert owner.conversation.conversation_id == identity and not owner._archive_backlog
        assert ledger._model_generation.through_seq == len(ledger.entries)
        assert "仍待传达" in str(ledger.model_context_messages()) and "末条也要压缩" not in str(ledger.model_context_messages())
        assert [entry["text"] for entry in ledger._model_generation.original_items()] and ledger.close_storage()
    asyncio.run(scenario())


def test_idle_compaction_estimates_restored_context_including_static_frames_off_loop(tmp_path, monkeypatch):
    from voice_terminal.agent.context_compaction import compact_session_context
    from voice_terminal.handoff import PendingTransferStore
    async def scenario():
        ledger = SessionLedger()
        ledger.commit_input("old", "恢复的模型历史")
        parent_thread = get_ident()
        schema = {"type": "object"}
        provider = SimpleNamespace(supports_decision_schema=True)
        def estimate(actual_provider, messages, actual_schema):
            assert actual_provider is provider and actual_schema == schema
            assert "固定提示" in str(messages) and "恢复的模型历史" in str(messages)
            assert get_ident() != parent_thread
            return 95200
        monkeypatch.setattr("voice_terminal.agent.context_budget.estimate_context", estimate)
        runtime = SimpleNamespace(ledger=ledger, provider=provider, options=SimpleNamespace(max_context_tokens=272000),
            _static_context_frames=lambda: [{"role": "system", "content": "固定提示"}], _decision_schema=lambda: schema)
        assert await compact_session_context(runtime, manual=False,
            pending_transfers=PendingTransferStore(tmp_path / "slots.json")) == "below_threshold"
        assert ledger._model_generation.task is None
    asyncio.run(scenario())
