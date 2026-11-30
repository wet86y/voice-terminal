from copy import deepcopy
import asyncio
import json

import httpx

import pytest

from voice_terminal.providers.request_limits import image_usage, validate_images, validate_body, RequestCapacityError
from voice_terminal.session.context_generation import CompactionSnapshot, HistoryItem
from voice_terminal.session.context_compaction import summary_chunks


def test_body_capacity_returns_the_exact_encoded_body_and_preserves_the_boundary(monkeypatch):
    payload = {'text': '中文 🧭\n控制字符\t与反斜杠\\', 'nested': [False, None, 1.25]}
    expected = httpx.Request('POST', 'https://example.invalid', json=payload).content
    monkeypatch.setattr('voice_terminal.providers.request_limits.MAX_BODY_BYTES', len(expected))
    assert validate_body(payload) == expected
    monkeypatch.setattr('voice_terminal.providers.request_limits.MAX_BODY_BYTES', len(expected)-1)
    with pytest.raises(RequestCapacityError):
        validate_body(payload)


def test_responses_sends_the_capacity_checked_bytes_without_http_json_reencoding(monkeypatch):
    from voice_terminal.providers.deepseek import DeepSeekClient
    from voice_terminal.session.context_frames import ContextFrame, ContextLane
    import httpx._content

    async def run():
        provider = DeepSeekClient(base_url='https://api.deepseek.com', model='deepseek-flash',
            api_key='synthetic', transport='responses', thinking='disabled', max_output_tokens=8192)
        messages = [ContextFrame.make(ContextLane.HISTORY, 'user', '必须逐字保持中文与 emoji 🧭。')]
        schema = {'type': 'object', 'properties': {}, 'additionalProperties': False}
        payload = provider._responses_payload(messages, model=provider.model, schema=schema,
            schema_name='voice_decision_v06', reasoning_effort='none', max_output_tokens=8192)
        expected = httpx.Request('POST', 'https://example.invalid', json=payload).content
        requests = []

        def fail_reencoding(*args, **kwargs):
            raise AssertionError('HTTP 客户端不能重新编码已检查的正文')

        monkeypatch.setattr(httpx._content, 'encode_json', fail_reencoding)

        def reply(request):
            requests.append(request)
            assert request.content == expected
            assert request.headers['Content-Type'] == 'application/json'
            assert int(request.headers['Content-Length']) == len(expected)
            rows = [{'type': 'response.output_text.delta', 'sequence_number': 1, 'delta': 'ok'},
                {'type': 'response.completed', 'sequence_number': 2, 'response': {'status': 'completed'}}]
            return httpx.Response(200, headers={'Content-Type': 'text/event-stream'},
                text='\n\n'.join('data: '+json.dumps(row) for row in rows)+'\n\n')

        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        try:
            events = [event async for event in provider.stream_events(messages, schema=schema)]
            assert len(requests) == 1 and any(event['type'] == 'finish' for event in events)
        finally:
            await provider.close()

    asyncio.run(run())


def test_capacity_guards_count_attachment_bytes_and_never_modify_input(monkeypatch):
    image = {"type": "image", "file_id": "file-api-synthetic", "bytes": 1024, "width": 100, "height": 100}
    messages = [{"role": "user", "content": [image] * 600}]
    before = deepcopy(messages)
    assert image_usage(messages) == (600, 614400)
    validate_images(messages)
    with pytest.raises(RequestCapacityError):
        validate_images([{"content": [image] * 601}])
    with pytest.raises(RequestCapacityError):
        validate_images([{"content": [{**image, "bytes": 65 * 1024 ** 2}]}])
    with pytest.raises(RequestCapacityError):
        validate_images([{"content": [{**image, "bytes": 2 * 1024 ** 2}] * 101}])
    with pytest.raises(RequestCapacityError):
        validate_images([{"content": [{**image, "width": 5000}] * 15}])
    monkeypatch.setattr('voice_terminal.providers.request_limits.MAX_BODY_BYTES', 16)
    with pytest.raises(RequestCapacityError):
        validate_body({"user_input": "完整输入必须保留"})
    assert messages == before


def test_summary_chunks_preserve_all_original_text_images_and_source_watermark():
    text = "完整交互原文" * 100
    images = tuple({"type": "image", "observation_ref": str(index), "bytes": 20} for index in range(11))
    source = CompactionSnapshot(2, 8, "frozen-digest", "前文摘要", "前图摘要", (
        HistoryItem(7, "user", text, "2026-11-22T16:00:00+08:00"),
        HistoryItem(8, "system", "观察说明", "2026-11-22T16:01:00+08:00", True, "cycle", images),
    ))
    chunks = list(summary_chunks(source, text_chars=41, image_count=3, image_bytes=65))
    assert len(chunks) > 1
    assert all((chunk.epoch, chunk.through_seq, chunk.digest) == (2, 8, "frozen-digest") for chunk in chunks)
    rows = [row for chunk in chunks for row in chunk.items]
    assert "".join(row.text for row in rows if row.sequence == 7) == text
    assert [part for row in rows for part in row.parts] == list(images)
    assert all(sum(len(row.parts) for row in chunk.items) <= 3 for chunk in chunks)
    assert source.items[0].text == text and source.items[1].parts == images
