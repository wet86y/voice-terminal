"""上游 display（悬浮图文）与本地 observation_note（关注发现）的合并回归。"""
import json
from types import SimpleNamespace

import pytest

from voice_terminal.agent.context_builder import AgentContextMixin
from voice_terminal.agent.decision_envelope import (
    Action, DecisionEnvelope, EnvelopeError, SpeechDecision, SpeechDecisionEnvelopeStream,
    parse_compatible_decision_envelope, provider_schema_diagnostics,
)
from voice_terminal.agent.decision_schema import decision_schema
from voice_terminal.agent.display_decision import DisplayDecision


def combined_decision():
    return {
        'speak': {'state': 'wait', 'controls': [], 'text': ''}, 'actions': [],
        'observation_note': '关注的编译任务已完成。',
        'display': [{'content': '# 编译完成', 'duration_seconds': 12}],
    }


def test_combined_schema_and_stream_preserve_both_independent_outputs():
    value = combined_decision()
    raw = json.dumps(value, ensure_ascii=False)
    schema = decision_schema([], include_display=True)
    assert set(schema['required']) == {'speak', 'actions', 'observation_note', 'display'}
    assert provider_schema_diagnostics(raw, schema)['provider_schema_valid']
    parser = SpeechDecisionEnvelopeStream(require_controls=True)
    assert not parser.feed(raw)
    result = parser.finish()
    assert result.speak.state == 'wait' and result.speak.text == ''
    assert result.observation_note == value['observation_note']
    assert result.display == DisplayDecision('# 编译完成', 12)


@pytest.mark.parametrize('repair', ['missing_actions', 'empty_emotion'])
def test_compatibility_repairs_preserve_observation_and_display(repair):
    value = combined_decision()
    if repair == 'missing_actions':
        del value['actions']
    else:
        value['speak'] = {'state': 'wait', 'emotion': '', 'text': ''}
    parsed = parse_compatible_decision_envelope(json.dumps(value, ensure_ascii=False))
    assert parsed.repairs == (repair,)
    assert parsed.envelope.actions == ()
    assert parsed.envelope.observation_note == value['observation_note']
    assert parsed.envelope.display == DisplayDecision('# 编译完成', 12)


def test_legacy_action_normalization_preserves_observation_and_display():
    definitions = [
        {'name': 'continue_listening', 'parameters': {'properties': {'count': {}}}},
        {'name': 'request_shadow', 'parameters': {'properties': {'request': {}}}},
    ]
    runtime = SimpleNamespace(legacy_merged_schema=True, _session_action_definitions=lambda: definitions)
    original = DecisionEnvelope(SpeechDecision('wait'),
        (Action('continue_listening', {'count': 2, 'request': True}),),
        observation_note='关注的编译任务已完成。', display=DisplayDecision('# 编译完成', 12))
    normalized = AgentContextMixin._normalize_schema_envelope(runtime, original)
    assert normalized.actions == (Action('continue_listening', {'count': 2}),)
    assert normalized.observation_note == original.observation_note
    assert normalized.display == original.display


def test_invalid_observation_is_rejected_without_relaxing_combined_contract():
    value = combined_decision()
    value['observation_note'] = {'text': '错误形状'}
    parser = SpeechDecisionEnvelopeStream()
    parser.feed(json.dumps(value, ensure_ascii=False))
    with pytest.raises(EnvelopeError):
        parser.finish()
