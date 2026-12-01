"""模型归属接口、双库启用项与设置单一来源回归。"""
import asyncio
import json
import httpx
import pytest
from dataclasses import replace
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from voice_terminal.config import AppConfig
from voice_terminal.server.product import ProductSettingsStore
from voice_terminal.server import http_api
from voice_terminal.server import tts_voice_runtime
from voice_terminal.server.websocket import SessionRuntime, create_app
from tests.test_tts_voices import _wav_bytes
from voice_terminal.core.state import TerminalState
from voice_terminal.tts.router import TtsBackendRouter
from voice_terminal.audio.player import PcmPlayer


def test_fresh_registry_has_no_preconfigured_local_models(tmp_path):
    """新工作区只显示实际导入登记的模型。"""
    from voice_terminal.tts.aniflive_models import AnifLiveModelRegistry
    registry = AnifLiveModelRegistry(tmp_path / 'fresh-local')
    assert registry.models() == []


@pytest.mark.parametrize('damaged_registry', [[], None, 1])
def test_invalid_optional_registry_does_not_block_online_tts_startup(tmp_path, damaged_registry):
    async def scenario():
        runtime = SessionRuntime(AppConfig(), runtime_data_dir=tmp_path / 'data')
        path = runtime._local_tts_registry.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(damaged_registry), encoding='utf-8')
        runtime._api_key = lambda _name: 'test-key'
        runtime._ensure_player = lambda: None  # This regression tests startup selection, not a physical device.
        with pytest.raises(ValueError, match='登记格式无效'):
            runtime._local_tts_registry.read()
        assert await runtime._initialize_tts() is True
        assert runtime.state.services['tts'] == 'READY'
        assert runtime.tts.backend == 'minimax'
        assert runtime.local_tts_status_payload()['models'] == []
        await runtime.tts.shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize('damaged_entry', [[], None, 1])
def test_invalid_model_entry_is_unavailable_without_hiding_other_models(tmp_path, damaged_entry, registered_model_fixtures):
    async def scenario():
        runtime = SessionRuntime(AppConfig(), runtime_data_dir=tmp_path / 'data')
        registry = runtime._local_tts_registry
        value = registry.read()
        damaged_model, healthy_model = tuple(value['models'])
        value['models'][damaged_model] = damaged_entry
        registry.path.write_text(json.dumps(value), encoding='utf-8')
        await runtime.refresh_local_tts_status_view()
        rows = {row['id']: row for row in runtime.local_tts_status_payload()['models']}
        assert rows[damaged_model]['available'] is False
        assert rows[damaged_model]['name'] == damaged_model
        assert rows[healthy_model]['available'] is True
        with pytest.raises(ValueError, match='尚未安装并验证'):
            registry.resolve(damaged_model)

    asyncio.run(scenario())


@pytest.mark.parametrize('damaged_field', [
    'versions', 'identity', 'identity.source', 'manifest', 'receipt', 'validation', 'file_row',
])
def test_invalid_package_metadata_only_marks_its_model_unavailable(tmp_path, damaged_field, registered_model_fixtures):
    async def scenario():
        runtime = SessionRuntime(AppConfig(), runtime_data_dir=tmp_path / 'data')
        registry = runtime._local_tts_registry
        value = registry.read()
        damaged_model, healthy_model = tuple(value['models'])
        package, revision, _ = registry.resolve(damaged_model)
        if damaged_field == 'versions':
            value['models'][damaged_model]['versions'] = []
        elif damaged_field in {'identity', 'identity.source'}:
            if damaged_field == 'identity':
                value['models'][damaged_model]['versions'][revision]['identity'] = []
            else:
                identity = value['models'][damaged_model]['versions'][revision]['identity']
                identity['source'] = []
                receipt_path = package / 'application-receipt.json'
                receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
                receipt['identity'] = identity
                receipt_path.write_text(json.dumps(receipt), encoding='utf-8')
        elif damaged_field == 'manifest':
            (package / 'manifest.json').write_text('[]', encoding='utf-8')
        else:
            receipt_path = package / 'application-receipt.json'
            receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
            if damaged_field == 'receipt':
                receipt = []
            elif damaged_field == 'validation':
                receipt['validation'] = []
            else:
                receipt['files'] = [None]
            receipt_path.write_text(json.dumps(receipt), encoding='utf-8')
        registry.path.write_text(json.dumps(value), encoding='utf-8')
        await runtime.refresh_local_tts_status_view()
        rows = {row['id']: row for row in runtime.local_tts_status_payload()['models']}
        assert rows[damaged_model]['available'] is False
        assert rows[healthy_model]['available'] is True
        with pytest.raises(ValueError):
            registry.resolve(damaged_model)

    asyncio.run(scenario())


def test_live_tts_status_uses_committed_inventory_and_voice_index_without_io(tmp_path, monkeypatch, registered_model_fixtures):
    from pathlib import Path
    from voice_terminal.providers.aniflive_server import AnifLiveTtsServer
    from voice_terminal.providers.aniflive_tts import AnifLiveTtsClient

    async def scenario():
        runtime = SessionRuntime(AppConfig(), runtime_data_dir=tmp_path / 'data')
        await runtime.refresh_local_tts_status_view()
        registry = runtime._local_tts_registry
        model = runtime.config.tts.local_model
        library = runtime.voice_library.for_model(model)
        voice = library.register_default(_wav_bytes(), '正式参考')
        server = AnifLiveTtsServer(tmp_path, tmp_path, local_model=model, library_root=library.root,
                                   registry=registry)
        local = AnifLiveTtsClient(server=server, model_id=model, voice_library=library)
        runtime.tts = SimpleNamespace(local=local)
        server._process = SimpleNamespace(pid=123, returncode=None)
        server._state = 'ready'
        initial = runtime.local_tts_status_payload()
        assert len(initial['models']) == 2
        assert initial['active_voice']['voice_id'] == voice['id']
        assert next(row for row in initial['models'] if row['id'] == model)['loaded']
        assert not any(row['loaded'] for row in registry.models_snapshot()), 'Dynamic flags must not mutate inventory'

        def forbidden_io(*_args, **_kwargs):
            raise AssertionError('A live status snapshot must not inspect files')

        with monkeypatch.context() as scoped:
            for method in ('stat', 'read_text', 'is_file', 'is_symlink', 'is_junction'):
                scoped.setattr(Path, method, forbidden_io)
            for state in ('loading', 'error', 'unloaded', 'ready'):
                server._state = state
                server.error = '本地合成失败' if state == 'error' else None
                status = runtime.local_tts_status_payload()
                assert status['load_state'] == state
                assert status['error'] == server.error
                assert status['loaded_model'] == (model if state == 'ready' else None)
                assert runtime.snapshot().payload['local_tts']['load_state'] == state
            runtime._pending_tts_update = {'backend': 'aniflive', 'local_model': 'next-model'}
            assert runtime.local_tts_status_payload()['pending_selection']['local_model'] == 'next-model'

        # Removing a real asset is still rejected by its existing use boundary;
        # the display projection does not pretend to perform that check.
        library.asset_path(voice['reference_asset_id']).unlink()
        assert runtime.local_tts_status_payload()['active_voice']['voice_id'] == voice['id']
        with pytest.raises(FileNotFoundError, match='文件缺失'):
            library.resolve('aniflive', library.active_selection)

    asyncio.run(scenario())


def test_slow_inventory_and_voice_writer_do_not_block_live_snapshot_or_input(tmp_path, monkeypatch, registered_model_fixtures):
    import threading
    from tests.test_realtime_input_concurrency import _controller, _feed, _stop

    async def scenario():
        runtime = SessionRuntime(AppConfig(), runtime_data_dir=tmp_path / 'data')
        await runtime.refresh_local_tts_status_view()
        before = runtime.local_tts_status_payload()['models']
        registry = runtime._local_tts_registry
        entered, release = threading.Event(), threading.Event()
        read = registry._read_models

        def slow_inventory():
            with runtime.voice_library.shared._lock:
                entered.set()
                assert release.wait(5), 'Test must release the background inventory'
                return read()

        monkeypatch.setattr(registry, '_read_models', slow_inventory)
        inventory = asyncio.create_task(runtime.refresh_local_tts_status_view())
        controller, capture, events, frame = await _controller()
        listener = None
        try:
            assert await asyncio.to_thread(entered.wait, 1)
            for _ in range(3):
                assert runtime.snapshot().payload['local_tts']['models'] == before
            listener = await _feed(controller, capture, frame, 20)
            assert not inventory.done()
            assert capture.diagnostics['dropped_chunks'] == 0
            assert not [event for event in events if event.type == 'error']
            assert controller.workspace.audio.start_sample == 0
            assert bytes(controller.workspace.audio.pcm) == b''.join(frame(i).payload for i in range(20))
        finally:
            release.set()
            await inventory
            await _stop(controller, *([listener] if listener is not None else []))

    asyncio.run(scenario())


def test_formal_model_rename_updates_only_the_committed_status_view(tmp_path, monkeypatch, registered_model_fixtures):
    async def scenario():
        runtime = SessionRuntime(AppConfig(), runtime_data_dir=tmp_path / 'data')
        await runtime.refresh_local_tts_status_view()
        before = runtime.local_tts_status_payload()['models']
        model = runtime.config.tts.local_model
        read_models = runtime._local_tts_registry._read_models

        def no_reinventory():
            raise AssertionError('Rename must not repeat model validation')

        monkeypatch.setattr(runtime._local_tts_registry, '_read_models', no_reinventory)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(runtime)), base_url='http://test') as client:
            changed = await client.patch(f'/api/v1/tts/aniflive/models/{model}', json={'name': '正式改名'})
            assert changed.status_code == 200, changed.text
        after = runtime.local_tts_status_payload()['models']
        assert next(row for row in after if row['id'] == model)['name'] == '正式改名'
        assert next(row for row in before if row['id'] == model)['name'] != '正式改名'
        assert all(row['available'] for row in after)

        # Explicit recovery/inventory reports removed model files; it does not
        # retain an old available=True row or probe on every following GET.
        monkeypatch.setattr(runtime._local_tts_registry, '_read_models', read_models)
        package, _, _ = runtime._local_tts_registry.resolve(model)
        (package / 'fixture.engine').unlink()
        await runtime.refresh_local_tts_status_view()
        refreshed = runtime.local_tts_status_payload()['models']
        assert not next(row for row in refreshed if row['id'] == model)['available']
        assert next(row for row in after if row['id'] == model)['available']

    asyncio.run(scenario())


@pytest.fixture
def registered_model_fixtures(tmp_path):
    import hashlib
    from tests.aniflive_fixtures import build_identity
    source_identity = build_identity()
    entries = {}
    for index, model in enumerate(("minimax-female-shaonv-zh", "tangyuge-v2pp-d78cf598")):
        revision = str(index + 1) * 24
        folder = tmp_path / "models/aniflive-tts/packages" / model / revision
        folder.mkdir(parents=True)
        (folder / "fixture.engine").write_bytes(b"test-engine")
        (folder / "manifest.json").write_text(json.dumps({"format": "aniflive-tts-model-package", "model_id": model,
            "model_family": "gsv-v2proplus", "backend": "TensorRT-11"}), encoding="utf-8")
        (folder / "checksums.json").write_text('{}', encoding='utf-8')
        identity = {**deepcopy(source_identity), "fixture": model}
        (folder / "application-receipt.json").write_text(json.dumps({"identity": identity,
            "validation": {"enqueue_verified": True, "engine_count": 9}, "streaming_verified": True,
            "files": [{"path": p.name, "size": p.stat().st_size, "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}
                      for p in (folder / 'fixture.engine', folder / 'manifest.json')]}), encoding="utf-8")
        entries[model] = {"name": model, "current_revision": revision,
            "versions": {revision: {"state": "validated", "identity": identity}}}
    path = tmp_path / "data/config/aniflive-models.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"schema": 1, "models": entries}), encoding="utf-8")


def test_scoped_voice_api_and_settings_projection(tmp_path, registered_model_fixtures):
    async def scenario():
        config = AppConfig()
        store = ProductSettingsStore(path=tmp_path / "data/config/product-settings.json", config=config)
        runtime = SessionRuntime(config, product_settings=store, runtime_data_dir=tmp_path / "data")
        library = runtime.voice_library.for_model("aniflive")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(runtime, product_settings=store)), base_url="http://test") as client:
            assert (await client.get("/api/v1/tts/voices/voxcpm1")).status_code == 422
            assert (await client.get("/api/v1/tts/voices/voxcpm2")).status_code == 422
            asset = (await client.post("/api/v1/tts/assets/aniflive/import?filename=test.wav", content=_wav_bytes())).json()["asset"]
            audio = await client.get(f"/api/v1/tts/assets/aniflive/{asset['asset_id']}/audio")
            assert audio.status_code == 200 and audio.headers["content-type"] == "audio/wav"
            payload = {"name": "自定义", "source": "import", "reference_asset_id": asset["asset_id"],
                       "reference_text": "准确转写。", "reference_language": "zh"}
            created = (await client.post("/api/v1/tts/voices/aniflive", json=payload)).json()["voice"]
            selected = {"voice_id": created["id"], "revision": 1}
            assert (await client.put("/api/v1/tts/voices/aniflive/selection", json={"selection": selected})).status_code == 200
            assert runtime.local_tts_status_payload()['active_voice']['name'] == '自定义'
            path = "/api/v1/tts/voices/aniflive/" + created["id"]
            assert (await client.put(path, json={**payload, "name": "新版", "expected_revision": 1})).status_code == 200
            assert (await client.put(path, json={**payload, "expected_revision": 1})).status_code == 409
            assert library.active_selection["revision"] == 2
            assert runtime.local_tts_status_payload()['active_voice']['name'] == '新版'
            assert (await client.delete(path)).status_code == 200
            assert library.active_selection is None
            assert runtime.local_tts_status_payload()['active_voice'] is None
            assert (await client.put("/api/v1/product/settings/tts", json={"inference_steps_by_model": {"tangyuge-v2pp-d78cf598": 22}})).status_code == 422
            response = await client.put("/api/v1/product/settings/tts", json={"aniflive_first_audio_wait_ms": 137})
            assert response.status_code == 200, response.text
            persisted = json.loads(store.path.read_text(encoding="utf-8"))
            assert persisted["schema_version"] == 20 and persisted["tts"]["aniflive_first_audio_wait_ms"] == 137
            assert persisted["tts"]["backend"] == "minimax"
            assert "active_voice_by_model" not in persisted["tts"]
            assert (await client.post("/api/v1/tts/voices/aniflive", json={**payload, "source": "design"})).status_code == 422
    asyncio.run(scenario())


def test_default_reference_api_is_versioned_and_keeps_independent_audio(tmp_path, registered_model_fixtures):
    async def scenario():
        runtime = SessionRuntime(AppConfig(), runtime_data_dir=tmp_path / 'data')
        library = runtime.voice_library.for_model('aniflive')
        voice = library.register_default(_wav_bytes(), '验收参考', registered=False)
        asset = library.put_import(_wav_bytes(sample_rate=32000), 'reference.wav')
        voice = library.update_voice(voice['id'], voice['revision'], {**voice, 'references': [{
            'id': 'a' * 32, 'name': '平实', 'tag': 'neutral', 'asset_id': asset['asset_id'],
            'reference_text': '平实参考', 'reference_language': 'zh', 'intensity': .5, 'status': 'ready'}]})
        path = '/api/v1/tts/voices/aniflive/' + voice['id'] + '/default-reference'
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(runtime)), base_url='http://test') as client:
            selected = await client.put(path, json={'reference_id': 'a' * 32, 'expected_revision': voice['revision']})
            assert selected.status_code == 200, selected.text
            current = selected.json()['voice']
            assert current['default_reference_registered'] and len(current['references']) == 1
            snapshot = library.resolve('aniflive', library.active_selection)
            assert snapshot.reference_text == '平实参考' and not snapshot.references
            assert (await client.put(path, json={'reference_id': None, 'expected_revision': voice['revision']})).status_code == 409
            cleared = await client.put(path, json={'reference_id': None, 'expected_revision': current['revision']})
            assert cleared.status_code == 200 and not cleared.json()['voice']['default_reference_registered']
            assert len(cleared.json()['voice']['references']) == 1
            listed = await client.get('/api/v1/tts/voices/aniflive')
            assert listed.status_code == 200
            assert listed.json()['voices'][0]['default_reference_registered'] is False
            status = runtime.local_tts_status_payload()
            assert status['voice_state'] == 'invalid' and '默认合成参考未登记' in status['voice_error']
    asyncio.run(scenario())


def test_startup_selection_persists_exact_registered_revision(tmp_path, registered_model_fixtures):
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    model = 'tangyuge-v2pp-d78cf598'
    result = subprocess.run([sys.executable, '-I', '-B', '-X', 'utf8', str(root / 'scripts/voice-environment-worker.py'),
        'tts-selection', '--program', str(root), '--data', str(tmp_path / 'data'), '--selection',
        json.dumps({'backend': 'aniflive', 'local_model': model})], capture_output=True, text=True, encoding='utf-8', timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    stored = json.loads((tmp_path / 'data/config/product-settings.json').read_text(encoding='utf-8'))
    assert stored['schema_version'] == 20 and stored['tts']['local_model_revision'] == '2' * 24
    assert stored['tts']['backend'] == 'aniflive' and stored['tts']['local_model'] == model


def test_minimax_voice_lookup_accepts_future_voice_categories(monkeypatch):
    from voice_terminal.server.http_api import _minimax_voice_ids, _validate_minimax_voice_id

    payload = {
        "system_voice": [{"voice_id": "female-shaonv"}],
        "voice_cloning_voice": [{"voice_id": "my-clone"}],
        "voice_generation_voice": [{"voice_id": "my-generated"}],
        "future_official_group": {"voices": [{"voice_id": "future-clone-01"}]},
    }
    assert _minimax_voice_ids(payload) == {
        "female-shaonv", "my-clone", "my-generated", "future-clone-01",
    }

    seen = {}
    client_type = httpx.AsyncClient
    def handler(request):
        seen["url"] = str(request.url)
        seen["headers"] = request.headers
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=payload)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(
        transport=httpx.MockTransport(handler), **kwargs,
    ))
    runtime = SimpleNamespace(config=AppConfig(), _api_key=lambda _: "test-secret")

    asyncio.run(_validate_minimax_voice_id(runtime, "future-clone-01"))
    assert seen["url"] == "https://api.minimaxi.com/v1/get_voice"
    assert seen["headers"]["authorization"] == "Bearer test-secret"
    assert seen["body"] == {"voice_type": "all"}


def test_minimax_voice_name_api_returns_live_name_or_null(tmp_path, monkeypatch):
    async def scenario():
        payload = {"system_voice": [
            {"voice_id": "dynamic-system", "voice_name": "在线取得的名称"},
            {"voice_id": "clone-without-name"},
        ]}
        client_type = httpx.AsyncClient
        requests = []

        def handler(request):
            requests.append((str(request.url), json.loads(request.content)))
            return httpx.Response(200, json=payload)

        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(
            transport=httpx.MockTransport(handler), **kwargs,
        ))
        config = AppConfig()
        store = ProductSettingsStore(path=tmp_path / "data/config/product-settings.json", config=config)
        runtime = SessionRuntime(config, product_settings=store, runtime_data_dir=tmp_path / "data")
        runtime._api_key = lambda _: "test-secret"
        async with client_type(
            transport=httpx.ASGITransport(app=create_app(runtime, product_settings=store)),
            base_url="http://test",
        ) as client:
            named = await client.post("/api/v1/tts/minimax/voice-name", json={"voice_id": " dynamic-system "})
            unnamed = await client.post("/api/v1/tts/minimax/voice-name", json={"voice_id": "clone-without-name"})
        assert named.status_code == 200
        assert named.json() == {"voice_id": "dynamic-system", "voice_name": "在线取得的名称"}
        assert unnamed.status_code == 200
        assert unnamed.json() == {"voice_id": "clone-without-name", "voice_name": None}
        assert requests == [
            ("https://api.minimaxi.com/v1/get_voice", {"voice_type": "all"}),
            ("https://api.minimaxi.com/v1/get_voice", {"voice_type": "all"}),
        ]

    asyncio.run(scenario())


def test_minimax_voice_lookup_rejects_unknown_id_and_api_errors(monkeypatch):
    from fastapi import HTTPException
    from voice_terminal.server.http_api import _validate_minimax_voice_id

    client_type = httpx.AsyncClient
    payload = {"future_voice_category": [{"voice_id": "valid-id"}]}
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload)), **kwargs,
    ))
    runtime = SimpleNamespace(config=AppConfig(), _api_key=lambda _: "test-secret")
    with pytest.raises(HTTPException) as missing:
        asyncio.run(_validate_minimax_voice_id(runtime, "unknown-id"))
    assert missing.value.status_code == 422

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_type(
        transport=httpx.MockTransport(lambda _: httpx.Response(503, json={"message": "unavailable"})), **kwargs,
    ))
    with pytest.raises(HTTPException) as unavailable:
        asyncio.run(_validate_minimax_voice_id(runtime, "valid-id"))
    assert unavailable.value.status_code == 502

    no_key_runtime = SimpleNamespace(config=AppConfig(), _api_key=lambda _: "")
    with pytest.raises(HTTPException) as no_key:
        asyncio.run(_validate_minimax_voice_id(no_key_runtime, "valid-id"))
    assert no_key.value.status_code == 422


@pytest.mark.parametrize('ending', ['success', 'failure', 'cancel'])
def test_minimax_preview_uses_selected_model_voice_and_default_sample(monkeypatch, ending):
    async def scenario():
        observed = {}
        first_enqueued = asyncio.Event()  # first_enqueued（首块已经入队，后续音频仍未生成）。

        class FakeSession:
            async def send_text(self, text):
                observed["text"] = text

            async def finish(self):
                return None

            async def audio_chunks(self):
                yield b"\0\0" * 160
                await asyncio.wait_for(first_enqueued.wait(), 1)
                if ending == 'failure':
                    raise RuntimeError('模拟音频中途断开')
                if ending == 'cancel':
                    await asyncio.Event().wait()
                yield b"\0\0" * 160

            async def close(self):
                observed["closed"] = True

        class FakeClient:
            def __init__(self, **kwargs):
                observed["client"] = kwargs
                self.test_session = FakeSession()

            def session(self, *, fresh=False):
                observed["fresh"] = fresh
                return self.test_session

            async def start_session_with_retry(self, session):
                return session

        class FakePlayer:
            sample_rate = 32000
            channels = 1

            def allow(self, operation_id):
                observed["allow"] = operation_id

            def enqueue(self, operation_id, pcm):
                observed.setdefault('pcm', []).append((operation_id, pcm))
                first_enqueued.set()

            async def wait_until_output_complete(self, *, timeout_seconds):
                observed["timeout"] = timeout_seconds

            def has_started(self, operation_id):
                return True

            def stop_and_snapshot(self, operation_id):
                observed["stopped"] = operation_id

            async def stop_and_snapshot_confirmed(self, operation_id):
                observed['confirmed_stop'] = operation_id

        monkeypatch.setattr(tts_voice_runtime, "MiniMaxTtsClient", FakeClient)
        runtime = SimpleNamespace(config=AppConfig(), _api_key=lambda _: "test-secret", player=FakePlayer(), voice_library=None)
        async def terminate(key):
            assert observed.get('confirmed_stop') == key
            observed['terminated'] = key
        runtime.terminate_remote_playback = terminate
        manager = tts_voice_runtime.TtsVoiceOperationManager(runtime)
        payload = manager.start_minimax_preview("speech-2.8-turbo", "  future-clone-01  ")
        operation = manager._items[payload["operation_id"]]
        if ending == 'cancel':
            await asyncio.wait_for(first_enqueued.wait(), 1)
            await manager.cancel_confirmed(operation.id)
        await operation.task
        finished = manager.get(payload["operation_id"])
        if ending != 'success':
            assert finished['state'] == ('cancelled' if ending == 'cancel' else 'failed')
            assert observed['confirmed_stop'] == operation.id
            assert observed['terminated'] == operation.id
            assert finished['playback_outcome'] == 'stopped'
            assert observed['closed'] is True
            assert not manager.busy
            return
        assert finished["state"] == "succeeded"
        assert finished["result"]["voice_id"] == "future-clone-01"
        assert observed["client"]["model"] == "speech-2.8-turbo"
        assert observed["client"]["voice_id"] == "future-clone-01"
        assert observed["client"]["api_key"] == "test-secret"
        assert observed["text"] == tts_voice_runtime.DESIGN_SAMPLE_TEXT
        assert b''.join(pcm for _, pcm in observed['pcm']) == b"\0\0" * 320
        assert all(key == payload['operation_id'] for key, _ in observed['pcm'])
        assert operation.timings_ms['first_enqueued'] <= operation.timings_ms['synthesis_finished']
        assert observed["closed"] is True

    asyncio.run(scenario())


def test_online_tts_settings_validate_apply_and_persist(tmp_path, monkeypatch):
    async def scenario():
        config = AppConfig()
        store = ProductSettingsStore(path=tmp_path / "data/config/product-settings.json", config=config)
        runtime = SessionRuntime(config, product_settings=store, runtime_data_dir=tmp_path / "data")
        runtime.state.set_state(TerminalState.IDLE, listening=False)
        remote = SimpleNamespace(transport="websocket", close=AsyncMock())
        local = SimpleNamespace(server=SimpleNamespace(refresh_status=AsyncMock()), close=AsyncMock())
        runtime.tts = TtsBackendRouter(remote=remote, local=local)
        runtime.state.set_service("tts", "READY")
        switched = []

        async def switch(backend, local_model, **options):
            switched.append((backend, local_model, runtime.config.tts.model, runtime.config.tts.voice_id))
            runtime.tts.backend = backend
            runtime.config = replace(runtime.config, tts=replace(
                runtime.config.tts, backend=backend, local_model=local_model,
            ))

        runtime.switch_tts_selection = switch
        validate = AsyncMock()
        monkeypatch.setattr(http_api, "_validate_minimax_voice_id", validate)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(runtime, product_settings=store)), base_url="http://test") as client:
            response = await client.put("/api/v1/product/settings/tts", json={
                "online_model": "speech-2.8-turbo", "online_voice_id": "  my-clone  ",
            })
        assert response.status_code == 200, response.text
        assert validate.await_args.args[1] == "my-clone"
        assert switched == [("minimax", "minimax-female-shaonv-zh", "speech-2.8-turbo", "my-clone")]
        assert runtime.config.tts.model == "speech-2.8-turbo"
        assert runtime.config.tts.voice_id == "my-clone"
        assert store.settings_only()["tts"]["online_model"] == "speech-2.8-turbo"
        assert store.settings_only()["tts"]["online_voice_id"] == "my-clone"
        restored = ProductSettingsStore(path=store.path, config=config).effective_config()
        assert restored.tts.model == "speech-2.8-turbo"
        assert restored.tts.voice_id == "my-clone"

    asyncio.run(scenario())


def test_online_tts_client_switch_failure_rolls_back_runtime_and_settings(tmp_path, monkeypatch):
    async def scenario():
        config = AppConfig()
        store = ProductSettingsStore(path=tmp_path / "data/config/product-settings.json", config=config)
        runtime = SessionRuntime(config, product_settings=store, runtime_data_dir=tmp_path / "data")
        runtime.state.set_state(TerminalState.IDLE, listening=False)
        runtime.tts = TtsBackendRouter(
            remote=SimpleNamespace(transport="websocket", close=AsyncMock()),
            local=SimpleNamespace(server=SimpleNamespace(refresh_status=AsyncMock()), close=AsyncMock()),
        )
        runtime.state.set_service("tts", "READY")
        switch_calls = []

        async def switch(backend, local_model, **options):
            switch_calls.append((backend, local_model))
            if len(switch_calls) == 1:
                raise RuntimeError("模拟客户端重建失败")
            runtime.tts.backend = backend
            runtime.config = replace(runtime.config, tts=replace(
                runtime.config.tts, backend=backend, local_model=local_model,
            ))

        runtime.switch_tts_selection = switch
        validate = AsyncMock()
        monkeypatch.setattr(http_api, "_validate_minimax_voice_id", validate)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(runtime, product_settings=store)), base_url="http://test") as client:
            response = await client.put("/api/v1/product/settings/tts", json={
                "online_model": "speech-2.8-turbo", "online_voice_id": "candidate-clone",
            })
        assert response.status_code == 503
        assert switch_calls == [("minimax", "minimax-female-shaonv-zh"), ("minimax", "minimax-female-shaonv-zh")]
        assert runtime.config.tts.model == config.tts.model
        assert runtime.config.tts.voice_id == config.tts.voice_id
        assert store.settings_only()["tts"]["online_model"] == "speech-2.8-hd"
        assert store.settings_only()["tts"]["online_voice_id"] == "female-shaonv"

    asyncio.run(scenario())


def test_online_tts_voice_validation_failure_does_not_save_or_apply(tmp_path, monkeypatch):
    from fastapi import HTTPException

    async def scenario():
        config = AppConfig()
        store = ProductSettingsStore(path=tmp_path / "data/config/product-settings.json", config=config)
        runtime = SessionRuntime(config, product_settings=store, runtime_data_dir=tmp_path / "data")
        validate = AsyncMock(side_effect=HTTPException(status_code=422, detail="音色 ID 未找到。"))
        monkeypatch.setattr(http_api, "_validate_minimax_voice_id", validate)
        before = dict(store.settings_only()["tts"])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(runtime, product_settings=store)), base_url="http://test") as client:
            response = await client.put("/api/v1/product/settings/tts", json={
                "online_model": "speech-2.8-turbo", "online_voice_id": "missing-clone",
            })
        assert response.status_code == 422
        assert store.settings_only()["tts"] == before
        assert runtime.config.tts.model == config.tts.model
        assert runtime.config.tts.voice_id == config.tts.voice_id

    asyncio.run(scenario())


def test_asset_file_missing_returns_not_found(tmp_path, registered_model_fixtures):
    async def scenario():
        runtime = SessionRuntime(AppConfig(), runtime_data_dir=tmp_path / "data")
        library = runtime.voice_library.for_model("aniflive")
        asset = library.put_import(_wav_bytes(), "reference.wav")
        library.asset_path(asset["asset_id"]).unlink()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(runtime)), base_url="http://test") as client:
            response = await client.get(f"/api/v1/tts/assets/aniflive/{asset['asset_id']}/audio")
            assert response.status_code == 404
    asyncio.run(scenario())


def test_long_source_can_be_played_and_cropped_without_losing_original(tmp_path, registered_model_fixtures):
    async def scenario():
        runtime = SessionRuntime(AppConfig(), runtime_data_dir=tmp_path / 'data')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(runtime)), base_url='http://test') as client:
            original = _wav_bytes(seconds=12)
            response = await client.post('/api/v1/tts/assets/aniflive/source?filename=long.wav', content=original)
            assert response.status_code == 200
            asset_id = response.json()['asset']['asset_id']
            audio = await client.get(f'/api/v1/tts/assets/aniflive/{asset_id}/audio')
            assert audio.status_code == 200 and audio.content == original
            cropped = await client.post(f'/api/v1/tts/assets/aniflive/{asset_id}/clip', json={'start_ms': 1000, 'end_ms': 6000})
            assert cropped.status_code == 200 and cropped.json()['asset']['duration_ms'] == 5000
            assert (await client.get(f'/api/v1/tts/assets/aniflive/{asset_id}/audio')).content == original
    asyncio.run(scenario())


def test_legacy_empty_transcript_can_be_corrected_without_replacing_clone_audio(tmp_path, registered_model_fixtures):
    async def scenario():
        runtime = SessionRuntime(AppConfig(), runtime_data_dir=tmp_path / "data")
        library = runtime.voice_library.for_model("aniflive")
        library.register_default(_wav_bytes(), "默认参考转写。")
        asset = library.put_import(_wav_bytes(), "legacy.wav")
        legacy = library.create_voice({"name": "旧音色", "source": "import", "reference_asset_id": asset["asset_id"], "reference_text": "原始录音的准确转写。"})
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(runtime)), base_url="http://test") as client:
            path = "/api/v1/tts/voices/aniflive/" + legacy["id"]
            renamed = await client.put(path, json={**legacy, "name": "旧音色改名", "expected_revision": 1})
            assert renamed.status_code == 200
            selection = {"voice_id": legacy["id"], "revision": 2}
            assert (await client.put("/api/v1/tts/voices/aniflive/selection", json={"selection": selection})).status_code == 200
            corrected = await client.put(path, json={**renamed.json()["voice"], "reference_text": "人工校对后的准确转写。", "expected_revision": 2})
            assert corrected.status_code == 200
            voice = corrected.json()["voice"]
            assert voice["reference_asset_id"] == asset["asset_id"]
            selection["revision"] = 3
            assert (await client.put("/api/v1/tts/voices/aniflive/selection", json={"selection": selection})).status_code == 200
            assert library.resolve("aniflive", selection).reference_text == "人工校对后的准确转写。"
    asyncio.run(scenario())


def test_sequential_selection_waits_for_readiness_and_respects_explicit_stop(tmp_path, registered_model_fixtures):
    async def scenario():
        config = AppConfig()
        store = ProductSettingsStore(path=tmp_path / "data/config/product-settings.json", config=config)
        runtime = SessionRuntime(config, product_settings=store, runtime_data_dir=tmp_path / "data")
        local = SimpleNamespace(server=SimpleNamespace(model_available=lambda model: True), close=AsyncMock())
        runtime.tts = TtsBackendRouter(remote=SimpleNamespace(transport="websocket", close=AsyncMock()), local=local)
        runtime.state.set_state(TerminalState.LISTENING, listening=True)
        runtime.state.set_service("tts", "READY")
        async def stop():
            runtime.state.set_state(TerminalState.IDLE, listening=False)
            runtime.controller._active_input = False
        runtime.controller = SimpleNamespace(_active_input=True, stop_listening=stop, start_listening=AsyncMock())
        switched = []
        entered, release = asyncio.Event(), asyncio.Event()
        async def switch(backend, model, **options):
            switched.append((backend, model))
            entered.set()
            await release.wait()
            runtime.config = replace(runtime.config, tts=replace(runtime.config.tts, backend=backend, local_model=model))
            runtime.tts.backend = backend
        runtime.switch_tts_selection = switch
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(runtime, product_settings=store)), base_url="http://test") as client:
                first_request = asyncio.create_task(client.put("/api/v1/product/settings/tts", json={"backend": "aniflive", "local_model": "minimax-female-shaonv-zh"}))
                await asyncio.wait_for(entered.wait(), 2)
                assert not runtime.state.listening
                second_request = asyncio.create_task(client.put("/api/v1/product/settings/tts", json={"backend": "aniflive", "local_model": "tangyuge-v2pp-d78cf598"}))
                stopping = asyncio.create_task(runtime.stop_listening())
                await asyncio.sleep(0)
                release.set()
                first, second = await asyncio.gather(first_request, second_request)
                await stopping
                assert first.status_code == second.status_code == 200
                assert first.json()["pending"] is False and second.json()["pending"] is False
                assert switched == [("aniflive", "minimax-female-shaonv-zh"), ("aniflive", "tangyuge-v2pp-d78cf598")]
                assert not runtime.state.listening
                runtime.controller.start_listening.assert_not_awaited()
                assert store.settings_only()["tts"]["local_model"] == "tangyuge-v2pp-d78cf598"
        finally:
            if getattr(runtime, "_tts_update_task", None) and not runtime._tts_update_task.done():
                runtime._tts_update_task.cancel()
                await asyncio.gather(runtime._tts_update_task, return_exceptions=True)
    asyncio.run(scenario())


def test_online_tts_switch_pauses_then_waits_for_output_and_resumes(tmp_path, monkeypatch, registered_model_fixtures):
    async def scenario():
        config = AppConfig()
        store = ProductSettingsStore(path=tmp_path / "data/config/product-settings.json", config=config)
        runtime = SessionRuntime(config, product_settings=store, runtime_data_dir=tmp_path / "data")
        local = SimpleNamespace(server=SimpleNamespace(model_available=lambda _: True), close=AsyncMock())
        remote = SimpleNamespace(transport="websocket", close=AsyncMock())
        runtime.tts = TtsBackendRouter(remote=remote, local=local)
        runtime.state.set_state(TerminalState.LISTENING, listening=True)
        runtime.state.set_service("tts", "READY")

        stopped = asyncio.Event()
        async def stop():
            runtime.state.set_state(TerminalState.IDLE, listening=False)
            runtime.controller._active_input = False
            stopped.set()

        runtime.controller = SimpleNamespace(
            _active_input=True, stop_listening=stop, start_listening=AsyncMock(),
        )
        async def resume():
            runtime.state.set_state(TerminalState.LISTENING, listening=True)
        runtime.start_listening = AsyncMock(side_effect=resume)
        busy = True
        runtime.tts_switch_busy = lambda: busy
        switched = []

        async def switch(backend, local_model, **options):
            switched.append((backend, local_model, runtime.config.tts.model, runtime.config.tts.voice_id))
            runtime.tts.backend = backend

        runtime.switch_tts_selection = switch
        validate = AsyncMock()
        monkeypatch.setattr(http_api, "_validate_minimax_voice_id", validate)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(runtime, product_settings=store)), base_url="http://test") as client:
                request = asyncio.create_task(client.put("/api/v1/product/settings/tts", json={
                    "online_model": "speech-2.8-turbo", "online_voice_id": "clone-queued",
                }))
                await asyncio.wait_for(stopped.wait(), 2)
                assert not runtime.state.listening and not request.done()
                assert runtime.config.tts.model == "speech-2.8-hd"
                busy = False
                response = await asyncio.wait_for(request, 2)
                assert response.status_code == 200, response.text
                assert response.json()["pending"] is False
                assert store.settings_only()["tts"]["online_voice_id"] == "clone-queued"
            assert switched == [("minimax", "minimax-female-shaonv-zh", "speech-2.8-turbo", "clone-queued")]
            assert runtime.config.tts.model == "speech-2.8-turbo"
            assert runtime.config.tts.voice_id == "clone-queued"
            runtime.start_listening.assert_awaited_once()
            assert runtime.state.listening
        finally:
            if getattr(runtime, "_tts_update_task", None) and not runtime._tts_update_task.done():
                runtime._tts_update_task.cancel()
                await asyncio.gather(runtime._tts_update_task, return_exceptions=True)

    asyncio.run(scenario())


def test_backend_switch_restores_online_clock_and_preserves_player_instance(tmp_path, registered_model_fixtures):
    async def scenario():
        runtime = SessionRuntime(AppConfig(), runtime_data_dir=tmp_path / "data")
        old = runtime.tts = SimpleNamespace(shutdown=AsyncMock())
        player = runtime.player = PcmPlayer(sample_rate=32000, channels=1, output_device=None)
        player.start = lambda: None
        vad = runtime.vad = object()
        runtime.close = AsyncMock()
        runtime.initialize = AsyncMock()
        local = SimpleNamespace(ensure_ready=AsyncMock(), prewarm=AsyncMock(return_value={"status": "READY"}), close=AsyncMock())
        remote = SimpleNamespace(ensure_ready=AsyncMock(), prewarm=AsyncMock(return_value={"status": "READY"}), close=AsyncMock())
        configured_rates = []
        def build_tts_clients():
            configured_rates.append(runtime.config.tts.sample_rate)
            return remote, local
        runtime._build_tts_clients = build_tts_clients
        runtime._active_voice_snapshot = lambda model: object()
        async with runtime._session_lock:
            await asyncio.wait_for(runtime.switch_tts_selection("aniflive", "tangyuge-v2pp-d78cf598"), 1)
        old.shutdown.assert_awaited_once()
        assert runtime.config.tts.sample_rate == player.sample_rate == 32000
        assert runtime.player is player and runtime.vad is vad
        async with runtime._session_lock:
            await runtime.switch_tts_selection("minimax", "tangyuge-v2pp-d78cf598")
        assert runtime.config.tts.sample_rate == player.sample_rate == 32000
        assert configured_rates == [32000, 32000]
        runtime.close.assert_not_awaited()
        runtime.initialize.assert_not_awaited()
    asyncio.run(scenario())


def test_switch_barrier_includes_remote_output_task_and_queued_audio(tmp_path):
    async def scenario():
        runtime = SessionRuntime(AppConfig(), runtime_data_dir=tmp_path / "data")
        runtime.tts = TtsBackendRouter(remote=SimpleNamespace())
        runtime.player = SimpleNamespace(buffered_ms=0)
        task = asyncio.create_task(asyncio.Event().wait())
        runtime.controller = SimpleNamespace(output=SimpleNamespace(handle=SimpleNamespace(task=task)))
        assert runtime.tts_switch_busy()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert not runtime.tts_switch_busy()
        runtime.controller.output.continuation_active = True
        assert runtime.tts_switch_busy()
        runtime.controller.output.continuation_active = False
        runtime.player.buffered_ms = 100
        assert runtime.tts_switch_busy()
    asyncio.run(scenario())


def test_runtime_cleanup_continues_after_controller_or_tts_failure(tmp_path):
    async def scenario():
        runtime = SessionRuntime(AppConfig(), runtime_data_dir=tmp_path / "data")
        runtime.controller = SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("在线关闭失败")))
        local_close = AsyncMock()
        remote = SimpleNamespace(close=AsyncMock(side_effect=RuntimeError("连接关闭失败")))
        runtime.tts = TtsBackendRouter(remote=remote, local=SimpleNamespace(close=local_close))
        llm_close = AsyncMock()
        runtime.llm = SimpleNamespace(close=llm_close)
        processor_close = AsyncMock()
        runtime.audio_processor = SimpleNamespace(close=processor_close)
        await runtime.close()
        local_close.assert_awaited_once()
        llm_close.assert_awaited_once()
        processor_close.assert_awaited_once()
        assert runtime.controller is None and runtime.tts is None and runtime.player is None
    asyncio.run(scenario())
