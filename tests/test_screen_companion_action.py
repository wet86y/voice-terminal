"""主语音陪伴动作：真实动作目录与派发，权限和周期由服务端执行。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from voice_terminal.agent.episode import AgentEpisodeRuntime
from voice_terminal.agent.decision_envelope import Action, ActionContractError, DecisionEnvelope, SpeechDecision
from voice_terminal.agent.shadow_registry import VoiceShadowRegistry
from voice_terminal.session.runtime import ConversationRuntime
from voice_terminal.session.ledger import SessionLedger


def test_main_voice_companion_tool_dispatches_with_feedback_and_retry_identity():
    async def run():
        service = SimpleNamespace(enabled=True, cycle=None, active_cycle=lambda: None,
            control=AsyncMock(return_value={'state': 'running', 'enabled': True, 'requested': True}))
        registry = VoiceShadowRegistry(available=False, supports_images=True, observation_service=service)
        ledger = SessionLedger(); ledger.screen_observation = service
        runtime = AgentEpisodeRuntime(None, registry, SimpleNamespace(status='IDLE'), AsyncMock(),
                                      conversation=ConversationRuntime(), ledger=ledger)
        runtime.episode_id = 'episode'; runtime.closed = False; runtime.input_scope_closed = False
        runtime._wake = Mock()
        assert registry.service_status('screen_companion') == 'READY'
        start = DecisionEnvelope(SpeechDecision('wait', 'calm', ''), (Action('screen_companion', {'operation': 'start'}),))
        await runtime._dispatch_actions_v06(('episode', 'request'), 'turn', start)
        await asyncio.gather(*tuple(runtime._background_tools))
        service.control.assert_awaited_once_with(runtime, operation='start')
        assert any(entry.content.get('tool') == 'screen_companion' for entry in ledger.entries if entry.kind == 'event')
        await runtime._dispatch_actions_v06(('episode', 'request'), 'turn', start)
        await asyncio.gather(*tuple(runtime._background_tools))
        assert service.control.await_count == 1
        before = service.control.await_count
        invalid = DecisionEnvelope(SpeechDecision('wait', 'calm', ''),
            (Action('screen_companion', {'operation': 'start'}), Action('screen_companion', {'operation': 'stop'})))
        with pytest.raises(ActionContractError, match='最多一次'):
            await runtime._dispatch_actions_v06(('episode', 'other'), 'turn', invalid)
        assert service.control.await_count == before
        change = DecisionEnvelope(SpeechDecision('wait'), (
            Action('screen_companion', {'operation': 'start', 'target': '编译结果'}),))
        await runtime._dispatch_actions_v06(('episode', 'window'), 'turn', change)
        await asyncio.gather(*tuple(runtime._background_tools))
        service.control.assert_awaited_with(runtime, operation='start', target='编译结果')
        service.enabled = False
        assert registry.service_status('screen_companion') == 'DISABLED'
    asyncio.run(run())


def test_record_point_uses_registered_action_and_same_request_is_idempotent():
    async def run():
        service = SimpleNamespace(enabled=True, has_materials=True, cycle=SimpleNamespace(closed=False),
            record_point=Mock(return_value={'changed':True,'cycle_id':'internal-cycle','attention_points':[
                {'point_key':'构建','focus':'留意构建结果','at':'2026-11-23T09:00:00+08:00',
                 'reference':{'asset_id':'internal-image','sha256':'internal-digest','bytes':135341}}]}))
        service.active_cycle = lambda: service.cycle
        registry = VoiceShadowRegistry(available=False, supports_images=True, observation_service=service)
        ledger = SessionLedger();ledger.screen_observation = service
        runtime = AgentEpisodeRuntime(None, registry, SimpleNamespace(status='IDLE'), AsyncMock(),
            conversation=ConversationRuntime(), ledger=ledger)
        runtime.episode_id = 'episode';runtime._wake = Mock()
        arguments = {'operation': 'set', 'point_key': '构建', 'at': '2026-11-23T09:00:00+08:00', 'focus': '留意构建结果'}
        action = Action('record_observation_point', arguments)
        decision = DecisionEnvelope(SpeechDecision('wait'), (action,))
        assert registry.service_status(action.name) == 'READY'
        for _ in range(2):
            await runtime._dispatch_actions_v06(('episode', 'pin-request'), 'turn', decision)
            await asyncio.gather(*tuple(runtime._background_tools))
        service.record_point.assert_called_once_with(voice_session_id='episode', **arguments)
        assert any(entry.kind == 'event' and entry.content.get('tool') == action.name for entry in ledger.entries)
        other = Action('record_observation_point', {**arguments, 'point_key': '错误提示'})
        await runtime._dispatch_actions_v06(('episode', 'multi'), 'turn',
            DecisionEnvelope(SpeechDecision('wait'), (action, other)))
        await asyncio.gather(*tuple(runtime._background_tools))
        assert [call.kwargs['point_key'] for call in service.record_point.call_args_list] == ['构建', '构建', '错误提示']
        # 不含内部图片标识的语义确认进入历史；无状态变更不再唤醒模型。
        event = next(entry for entry in ledger.entries if entry.kind == 'event' and entry.content.get('tool') == action.name)
        assert 'query_id' in event.metadata and 'query_id' not in event.content
        rendered=str(ledger.model_context_messages())+str(ledger._shadow_frames)
        assert '留意构建结果' in rendered
        assert all(value not in rendered for value in ['internal-cycle','internal-image','internal-digest',event.metadata['query_id']])
        runtime._wake.reset_mock();before=len(ledger.entries)
        service.record_point.return_value={'changed':False,'attention_points':[]}
        await runtime._dispatch_actions_v06(('episode','noop'), 'turn',decision)
        await asyncio.gather(*tuple(runtime._background_tools))
        runtime._wake.assert_not_called()
        assert len(ledger.entries)==before
    asyncio.run(run())
