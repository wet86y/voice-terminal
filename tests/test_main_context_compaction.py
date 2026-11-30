import asyncio
from types import SimpleNamespace
from unittest.mock import patch
from unittest.mock import AsyncMock

import pytest

from voice_terminal.agent.context_compaction import start_compaction
from voice_terminal.session.ledger import SessionLedger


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
