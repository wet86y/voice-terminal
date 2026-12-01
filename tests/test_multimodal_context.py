"""图片自然上下文回归：文件复用、后台加载及正常整理。"""
import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from tests.test_screen_capture import packet
from voice_terminal.handoff import ContinuityOrganizer, PairedArchiveStore
from voice_terminal.providers.deepseek import DeepSeekClient, DeepSeekImageReferenceError, DeepSeekHttpError
from voice_terminal.session.ledger import SessionLedger


def client():
    return DeepSeekClient(base_url="https://api.deepseek.com", model="deepseek-flash", api_key="fixture", transport="responses")


def test_picture_tail_never_stringifies_the_image_content():
    from voice_terminal.session.context import consolidate_request_tail
    from voice_terminal.session.context_frames import ContextFrame, ContextLane

    class ImageParts(list):
        def __str__(self):
            raise AssertionError("图片内容不能生成无用的大字符串")

    parts = ImageParts([{'type': 'image', 'data': 'eA==', 'mime_type': 'image/png'}])
    frame = ContextFrame.make(ContextLane.REQUEST_TAIL, 'user', parts, context_kind='observation')
    result = consolidate_request_tail([frame])
    assert result[0] == frame and result[0]['content'] is parts


def material():
    ledger = SessionLedger()
    stored = ledger.store_screen_capture(packet(), "c", "t")
    ledger.commit_screen_capture(stored)
    ledger.screen_capture.close()
    return ledger, stored


def test_first_inline_then_background_file_projection_preserves_frozen_history():
    async def scenario():
        ledger, stored = material(); requests = []
        gate = asyncio.Event()
        async def reply(request):
            requests.append(request); await gate.wait()
            return httpx.Response(200, json={'id': f'file-api-{len(requests)}', 'expires_at': time.time() + 600})
        provider = client(); provider._client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        original = ledger.context_messages('')
        parts = original[0]['content'][1:]
        provider.upload_images(parts); provider.upload_images(parts)
        first = provider.prepare_messages(original)
        assert all('data' in part and 'file_id' not in part for part in first[0]['content'][1:])
        await asyncio.sleep(0)
        assert len(provider._image_upload_tasks) == 2
        gate.set(); await asyncio.gather(*tuple(provider._image_upload_tasks.values()))
        again = provider.prepare_messages(original)
        assert len(requests) == 2 and all('file_id' in part and 'data' not in part for part in again[0]['content'][1:])
        assert all('data' in part for part in first[0]['content'][1:])
        assert ledger.context_messages('') == original
        snapshot = provider.image_transport_snapshot()
        assert stored['attachments'][0]['base64'] not in json.dumps(snapshot)
        restored = client(); restored.restore_image_transport(snapshot)
        assert restored.prepare_messages(original) == first
        assert restored.prepare_messages(original) == again
        wrong = client(); wrong.api_key = 'another'; wrong.restore_image_transport(snapshot)
        assert wrong.image_transport_snapshot()['sources'] == {}
        assert wrong.prepare_messages(original) == first
        await restored.close(); await wrong.close(); await provider.close()
    asyncio.run(scenario())


def test_background_upload_failure_never_blocks_inline_or_changes_history(caplog):
    async def scenario():
        ledger, stored = material(); requests = []
        def reply(request):
            requests.append(request)
            if len(requests) <= 2: return httpx.Response(503, text='不可用')
            return httpx.Response(200, json={'id': f'file-api-{len(requests)}', 'expires_at': time.time() + 600})
        provider = client(); provider._client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        original = ledger.context_messages(''); first = provider.prepare_messages(original)
        provider.upload_images(original[0]['content'][1:])
        await asyncio.gather(*tuple(provider._image_upload_tasks.values()))
        assert provider.prepare_messages(original) == first
        assert provider.image_transport_snapshot()['sources'] == {} and len(requests) == 2
        provider.upload_images(original[0]['content'][1:])
        await asyncio.gather(*tuple(provider._image_upload_tasks.values()))
        assert all('file_id' in part for part in provider.prepare_messages(original)[0]['content'][1:])
        assert len(requests) == 4 and ledger.context_messages('') == original
        assert stored['attachments'][0]['base64'] not in caplog.text
        await provider.close()
    asyncio.run(scenario())


def test_expired_file_uses_inline_until_background_replacement_is_ready():
    async def scenario():
        ledger, _ = material(); provider = client(); requests = []
        def reply(request):
            requests.append(request)
            return httpx.Response(200, json={'id': f'file-api-{len(requests)}', 'expires_at': None})
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        original = ledger.context_messages(''); inline = provider.prepare_messages(original)
        provider.upload_images(original[0]['content'][1:]); await asyncio.gather(*tuple(provider._image_upload_tasks.values()))
        before = provider.prepare_messages(original)
        for source in provider._image_sources.values(): source['expires_at'] = 0
        assert provider.prepare_messages(original) == inline and len(requests) == 2
        provider.upload_images(original[0]['content'][1:]); await asyncio.gather(*tuple(provider._image_upload_tasks.values()))
        after = provider.prepare_messages(original)
        assert before != after and len(requests) == 4
        assert provider.prepare_messages(original) == after
        await provider.close()
    asyncio.run(scenario())


def test_server_deleted_file_falls_back_only_for_invalid_reference():
    async def scenario():
        ledger, _ = material(); requests = []
        def reply(request):
            if request.url.path == '/files':
                requests.append(request)
                return httpx.Response(200, json={'id': f'file-api-{len(requests)}', 'expires_at': time.time() + 600})
            return httpx.Response(400, json={'error': {'message': 'file-api-1 does not exist'}})
        provider = client(); provider._client = httpx.AsyncClient(transport=httpx.MockTransport(reply))
        history = ledger.context_messages(''); provider.prepare_messages(history)
        provider.upload_images(history[0]['content'][1:]); await asyncio.gather(*tuple(provider._image_upload_tasks.values()))
        first = provider.prepare_messages(history)
        with pytest.raises(DeepSeekImageReferenceError) as error:
            async for _ in provider.stream_events(first, schema={}): pass
        assert error.value.retryable
        restored = provider.prepare_messages(history)
        assert 'data' in restored[0]['content'][1]
        assert restored[0]['content'][2] == first[0]['content'][2]
        assert len(requests) == 2 and ledger.context_messages('') == history
        assert 'file_id' in first[0]['content'][1]
        await provider.close()
    asyncio.run(scenario())


def test_provider_error_preview_redacts_echoed_image_encoding():
    _, stored = material()
    encoded = stored["attachments"][0]["base64"]
    error = DeepSeekHttpError(400, json.dumps({"error": {"request": {"type": "image", "data": encoded}}}))
    assert encoded not in str(error) and "图片编码" in str(error)


@pytest.mark.parametrize("segmented", [False, True])
def test_continuity_understands_native_images_once_and_keeps_encoding_out_of_text(tmp_path, segmented):
    async def scenario():
        ledger, stored = material()
        observation = next(e for e in ledger.entries if e.kind == "observation")
        store = PairedArchiveStore(tmp_path, streaming=False)
        archive = store.save(voice_session_id="c", dsh_session_id="", cwd=".", voice_records=[
            {"kind": "observation", "content": observation.content},
            {"kind": "screen_capture", **stored},
            *([{ "kind": "input", "content": "重复的文字材料" * 1500 }] if segmented else []),
        ], dsh_records=[], captures=[])
        requests = []
        async def complete(**kwargs):
            requests.append(kwargs)
            value = {"document": "已观察到紫色画面，保留观察时点。", "extracted_items": [], "consumed_entry_ids": []}
            return SimpleNamespace(output=[{"type": "message", "content": [{"type": "output_text", "text": json.dumps(value)}]}])
        provider = SimpleNamespace(complete=complete, supports_images=True)
        result = await ContinuityOrganizer(provider, max_context_tokens=16384 if segmented else 524288, max_output_tokens=128).organize(archive, "", [])
        image_parts = [p for request in requests for item in request["input_items"] if isinstance(item["content"], list)
                       for p in item["content"] if p["type"] == "input_image"]
        assert len(image_parts) == 2
        assert all(p["image_url"].startswith("data:image/") for p in image_parts)
        texts = [p["text"] for request in requests for item in request["input_items"] if isinstance(item["content"], list)
                 for p in item["content"] if p["type"] == "input_text"]
        assert stored["attachments"][0]["base64"] not in json.dumps(texts)
        assert stored["attachments"][0]["base64"] not in result.document
        assert len(requests) > 1 if segmented else len(requests) == 1
    asyncio.run(scenario())


def test_text_only_continuity_model_cannot_silently_drop_pictures(tmp_path):
    async def scenario():
        _, stored = material()
        archive = PairedArchiveStore(tmp_path, streaming=False).save(voice_session_id="c", dsh_session_id="", cwd=".",
            voice_records=[{"kind": "screen_capture", **stored}], dsh_records=[], captures=[])
        with pytest.raises(RuntimeError, match="不支持图片"):
            await ContinuityOrganizer(SimpleNamespace(supports_images=False)).organize(archive, "", [])
        assert (archive.directory / "source.json").is_file()
    asyncio.run(scenario())


def test_old_capture_caption_rebuild_uses_capture_time_without_rewriting_ledger():
    from copy import deepcopy
    ledger, stored = material()
    entry=next(row for row in ledger.entries if row.kind=='observation')
    captured=stored['captured_at']
    text=entry.content['parts'][0]['text'];prefix=text[:text.index('{')]
    facts=json.loads(text[text.index('{'):]);facts['captured_at']=captured
    entry.content['parts'][0]['text']=prefix+json.dumps(facts,ensure_ascii=False,separators=(',',':'))
    # 旧条目缺失发生时间，或曾以装配时刻记入；投影只采信已有捕获字段。
    entry.metadata['occurred_at']='2030-01-01T00:00:00Z'
    original=deepcopy(entry.content)
    frames=ledger.model_context_messages()
    assert frames[0]['context_lane']=='history'
    assert '2030-01-01' not in str(frames)
    caption=next(part['text'] for part in frames[0]['content'] if part.get('type')=='text' and 'captured_at' in part['text'])
    from voice_terminal.session.event_time import event_time
    assert json.loads(caption[caption.index('{'):])['captured_at']==event_time(captured)
    assert entry.content==original


def test_user_text_is_not_treated_as_a_capture_caption():
    from voice_terminal.session.multimodal import capture_caption
    text='用户引用：{"captured_at":1796048257.8396373}'
    assert capture_caption(text)==(text,None)
