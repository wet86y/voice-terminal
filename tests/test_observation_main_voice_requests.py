"""陪伴图片进入真实主语音请求：预算、附件解析和后续轮次必须使用同一资料。"""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from voice_terminal.session.context_frames import ContextFrame, ContextLane
from tests.main_voice_support import main_voice, provider, ready_images_followup


def test_ready_observation_budget_never_reads_pixels_or_changes_request(monkeypatch):
    from voice_terminal.agent import context_budget
    client = provider()
    # 就绪编码已由生产者提供；预算只读取脱敏副本。
    messages = [ContextFrame.make(ContextLane.HISTORY, 'user', [
        {'type': 'text', 'text': '完整观察时间和变化说明'},
        {'type': 'image', 'mime_type': 'image/png', 'observation_cycle': 'cycle',
         'data': 'eA==', 'attachment_id': 'asset', 'bytes': 64, 'width': 1, 'height': 1},
    ])]
    before = deepcopy(messages)
    encoded = []
    monkeypatch.setattr(context_budget, '_encoding', lambda: SimpleNamespace(
        encode=lambda text: encoded.append(text) or [1]))
    assert context_budget.estimate_context(client, messages, {}) == 1025
    assert '完整观察时间和变化说明' in encoded[0]
    assert messages == before
    assert 'eA==' not in encoded[0] and 'file_id' not in messages[0]['content'][1]
    assert not client._image_sources


@pytest.mark.parametrize('failed_reference_upload', [False, True])
@pytest.mark.parametrize('include_display', [False, True])
def test_main_voice_uses_ready_images_across_followup_requests(tmp_path, failed_reference_upload, include_display):
    outcome = asyncio.run(ready_images_followup(tmp_path,
        failed_reference_upload=failed_reference_upload, include_display=include_display))
    requests, uploads, events, displayed = outcome.requests, outcome.uploads, outcome.events, outcome.displayed
    assert outcome.step_results == ['completed', 'completed']
    assert outcome.consumed == [1, 1]
    if include_display:
        assert outcome.display_enabled
    assert len(requests) == 2
    assert len(uploads) == (1 if failed_reference_upload else 0), '临时拼图不上传，失败参照上传不在派发前重试'
    assert all('第1轮完整用户输入' in json.dumps(body, ensure_ascii=False) for body in requests)
    assert '第2轮完整用户输入' in json.dumps(requests[1], ensure_ascii=False)
    assert not any(kind == 'error' for kind, _ in events)
    history = outcome.history
    assert bool(failed_reference_upload) == any(part.get('type') == 'image' for frame in history
        if isinstance(frame['content'], list) for part in frame['content'])
    assert '构建已开始' in json.dumps(history, ensure_ascii=False)
    assert '构建已开始' in json.dumps(requests[1], ensure_ascii=False)
    if include_display:
        assert len(displayed) == 2
        assert all(event.type == 'display.command' and event.payload['content'] == '# 构建观察'
                   for event in displayed)
        assert [event.turn_id for event in displayed] == ['turn-0', 'turn-1']
    else:
        assert not displayed
