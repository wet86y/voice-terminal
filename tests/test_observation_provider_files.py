import asyncio
import base64
import json
import time
import hashlib

import httpx
import pytest

from voice_terminal.providers.deepseek import DeepSeekClient
from voice_terminal.screen_observation import ObservationExpired


def image(cycle=None):
    part = {"type": "image", "data": base64.b64encode(b"fixture pixels").decode(), "mime_type": "image/png"}
    if cycle:
        part["observation_cycle"] = cycle
    return [{"role": "user", "context_lane": "history", "content": [part]}]


def test_cycle_reference_uploads_are_background_and_retire_after_last_lease(tmp_path):
    async def scenario():
        uploaded, deleted = [], []
        async def reply(request):
            if request.method == 'POST':
                uploaded.append(request)
                return httpx.Response(200, json={'id': f'file-api-{len(uploaded)}', 'expires_at': time.time() + 600})
            deleted.append(request.url.path.split('/')[-1]); return httpx.Response(200, json={'deleted': True})
        provider = DeepSeekClient(base_url='https://api.deepseek.com', model='deepseek-flash', api_key='fixture', transport='responses')
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(reply)); provider.configure_observation_files(tmp_path)
        provider.begin_observation_cycle('cycle')
        with provider.credential_scope():
            first = provider.prepare_messages(image('cycle'))
            assert 'data' in first[0]['content'][0] and not uploaded
            provider.upload_images([image()[0]['content'][0], image('cycle')[0]['content'][0]])
            await asyncio.gather(*tuple(provider._image_upload_tasks.values()))
            permanent = provider.prepare_messages(image()); permanent = provider.prepare_messages(image())
            temporary = provider.prepare_messages(image('cycle'))
            assert permanent[0]['content'][0]['file_id'] != temporary[0]['content'][0]['file_id']
            assert len(uploaded) == 2
            assert 'file-api-2' not in json.dumps(provider.image_transport_snapshot())
            provider.retire_observation_cycle('cycle'); await provider._observation_files.flush()
            assert deleted == []
            assert provider.prepare_messages(image('cycle')) == temporary
        await provider._observation_files.flush()
        assert deleted == ['file-api-2']
        with provider.credential_scope():
            with pytest.raises(ObservationExpired): provider.prepare_messages(image('cycle'))
        assert len(provider.image_transport_snapshot()['sources']) == 1
        await provider.close()
    asyncio.run(scenario())


def test_failed_cycle_upload_leaves_inline_requests_available(tmp_path):
    async def scenario():
        provider = DeepSeekClient(base_url='https://api.deepseek.com', model='deepseek-flash', api_key='fixture', transport='responses')
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(503)))
        provider.configure_observation_files(tmp_path); provider.begin_observation_cycle('cycle')
        original = image('cycle')
        with provider.credential_scope():
            first = provider.prepare_messages(original)
            provider.upload_images(original[0]['content']); await asyncio.gather(*tuple(provider._image_upload_tasks.values()))
            assert provider.prepare_messages(original) == first
        assert 'data' in first[0]['content'][0] and not provider._observation_files.records
        await provider.close()
    asyncio.run(scenario())


def test_corrupt_cleanup_journal_does_not_disable_regular_voice_images(tmp_path):
    async def scenario():
        provider = DeepSeekClient(base_url="https://api.deepseek.com", model="deepseek-flash", api_key="fixture", transport="responses")
        scope = provider.image_transport_snapshot()['scope']
        path = tmp_path / ('cloud-files-' + hashlib.sha256(scope.encode()).hexdigest() + '.json')
        path.write_text('broken journal', encoding='utf-8')
        provider._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request:
            httpx.Response(200, json={"id": "file-api-regular", "expires_at": time.time() + 600})))
        provider.configure_observation_files(tmp_path)
        assert provider.observation_file_error
        with provider.credential_scope():
            prepared = provider.prepare_messages(image())
        assert 'data' in prepared[0]['content'][0]
        provider.upload_images(image()[0]['content'])
        await asyncio.gather(*tuple(provider._image_upload_tasks.values()))
        assert provider.prepare_messages(image())[0]['content'][0]['file_id'] == 'file-api-regular'
        with pytest.raises(ValueError):
            provider.begin_observation_cycle('cycle')
        assert path.read_text(encoding='utf-8') == 'broken journal'
        await provider.close()
    asyncio.run(scenario())


def test_ready_observation_encoding_never_resolves_archive_or_uploads_at_request(tmp_path):
    async def scenario():
        provider = DeepSeekClient(base_url='https://api.deepseek.com', model='deepseek-flash', api_key='fixture', transport='responses')
        provider.configure_observation_files(tmp_path); provider.begin_observation_cycle('cycle')
        def forbidden(*_): pytest.fail('请求不能读取原图或上传')
        provider.observation_resolver = forbidden
        provider._http_client = forbidden
        messages = image('cycle')
        with provider.credential_scope():
            first = provider.prepare_messages(messages)
            assert first == messages and first is not messages
            provider.retire_observation_cycle('cycle')
            assert provider._observation_files.leases['cycle'] == 1
        await provider._observation_files.flush()
        assert not provider._image_upload_tasks and not provider._observation_files.leases
        await provider.close()
    asyncio.run(scenario())
