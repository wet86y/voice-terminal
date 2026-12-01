from datetime import datetime, timezone

import pytest

from voice_terminal.session.event_time import event_time
from voice_terminal.session.context_generation import ContextGeneration


@pytest.mark.parametrize('value', [1, 1796048325.305, '2026-11-30T14:18:45.305Z'])
def test_model_event_time_preserves_instant_and_has_milliseconds(value):
    actual = event_time(value)
    parsed = datetime.fromisoformat(actual)
    expected = (datetime.fromtimestamp(value, timezone.utc) if isinstance(value, (int, float))
                else datetime.fromisoformat(value.replace('Z', '+00:00')))
    assert parsed == expected
    assert parsed.tzinfo is not None
    assert len(actual.split('.')[1].split('+')[0].split('-')[0]) == 3


def test_unzoned_time_is_not_silently_reinterpreted():
    with pytest.raises(ValueError, match='时区'):
        event_time('2026-11-30T14:18:45')


@pytest.mark.parametrize('version', [1, 2])
def test_context_checkpoint_preserves_old_summary_and_watermark(version):
    manager = ContextGeneration()
    manager.restore({'version': version, 'epoch': 3, 'through_seq': 7,
                     'interaction_summary': '已确认的交互', 'observation_summary': '历史观察'})
    assert manager.checkpoint() == {'version': 2, 'epoch': 3, 'through_seq': 7,
                                    'interaction_summary': '已确认的交互', 'observation_summary': '历史观察',
                                    'interaction_version': 0, 'observation_version': 0,
                                    'summary_provenance': '旧检查点摘要；不据此恢复图片或采集任务'}
