"""现行AnifLive装配、音色选择、原生采样率和通用路由生命周期。"""
import asyncio
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock
from voice_terminal.config import AppConfig
from voice_terminal.paths import AppPaths
from voice_terminal.providers.aniflive_tts import AnifLiveTtsClient
from voice_terminal.server.product import ProductSettingsStore
from voice_terminal.server.websocket import SessionRuntime
from voice_terminal.tts.router import TtsBackendRouter


def test_session_runtime_builds_aniflive_backend_without_reading_minimax_key():
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        local_root = root / ".local"
        config = AppConfig.from_mapping(
            {"tts": {"backend": "aniflive", "local_model": "test-model"}}, base_dir=root,
        )
        product = ProductSettingsStore(path=local_root / "config" / "product-settings.json", config=config)
        runtime = SessionRuntime(config, product_settings=product, runtime_data_dir=local_root / "data")

        def unexpected_key_lookup(_environment_name):
            raise AssertionError("AnifLive（本地语音合成）模式不应读取 MiniMax API 密钥")

        runtime._api_key = unexpected_key_lookup
        remote, local = runtime._build_tts_clients()
        try:
            assert remote is None
            assert isinstance(local, AnifLiveTtsClient)
            assert local.sample_rate == 32000
            assert local.local_model == "test-model"
            assert local.server.local == local_root.resolve()
            assert config.tts.backend == "aniflive"
            assert runtime.product_settings.effective_config().tts.backend == "aniflive"
        finally:
            asyncio.run(local.close())



def test_packaged_runtime_uses_install_root_for_aniflive_tts():
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        program_root = root / "app"
        install_root = root / ".local"
        data_root = install_root / "data"
        config = AppConfig.from_mapping(
            {"tts": {"backend": "aniflive", "local_model": "test-model"}},
            base_dir=program_root,
        )
        paths = AppPaths(program_root=program_root, install_root=install_root, data_root=data_root)
        config = replace(config, paths=paths)
        product = ProductSettingsStore(path=data_root / "config" / "product-settings.json", config=config)
        runtime = SessionRuntime(config, product_settings=product)

        assert runtime._runtime_local_root == install_root.resolve()
        remote, local = runtime._build_tts_clients()
        try:
            assert remote is None
            assert isinstance(local, AnifLiveTtsClient)
            assert local.server.local == install_root.resolve()
            assert local.server.program == program_root.resolve()
            assert local.server.library.is_relative_to(data_root.resolve())
        finally:
            asyncio.run(local.close())



def test_runtime_uses_existing_aniflive_voice_selection_without_rewriting_it():
    with TemporaryDirectory() as temporary:
        root = Path(temporary)
        local_root = root / ".local"
        data_root = local_root / "data"
        from tests.test_tts_voices import _wav_bytes
        from voice_terminal.tts.voices import ModelVoiceLibraries
        owner = ModelVoiceLibraries(data_root / "tts")
        library = owner.for_model("test-model")
        voice = library.register_default(_wav_bytes(sample_rate=16000, channels=1),
                                        "原音色库中的真实参考转写文本。")
        selection_before = library.active_selection
        config = AppConfig.from_mapping(
            {"tts": {"backend": "aniflive", "local_model": "test-model"}}, base_dir=root)
        store = ProductSettingsStore(path=data_root / "config" / "product-settings.json", config=config)
        runtime = SessionRuntime(config, product_settings=store, runtime_data_dir=data_root)
        try:
            _remote, local = runtime._build_tts_clients()
            assert isinstance(local, AnifLiveTtsClient)
            assert local.voice_library.active_selection == selection_before
            resolved = local.voice_library.resolve("test-model", selection_before)
            assert resolved.reference_text == "原音色库中的真实参考转写文本。"
            assert resolved.reference_path.is_file()
            assert voice["revision"] == selection_before["revision"]
            assert not (local_root / "config" / "audiocpp" / "server-tts-evaluation.json").exists()
            asyncio.run(local.close())
        finally:
            runtime.tts = None



def test_router_close_keeps_local_service_until_runtime_shutdown():
    async def scenario():
        remote = SimpleNamespace(close=AsyncMock())
        local = SimpleNamespace(close=AsyncMock())
        router = TtsBackendRouter(remote=remote, local=local, backend="aniflive")
        await router.close()
        local.close.assert_not_awaited()
        await router.shutdown()
        local.close.assert_awaited_once()

    asyncio.run(scenario())



def test_local_tts_player_rate_uses_aniflive_native_output():
    """AnifLive（本地语音合成）固定使用 32 kHz，在线 MiniMax（在线语音）独立保留配置率。"""
    from voice_terminal.config import local_tts_native_rate, resolve_tts_sample_rate

    assert local_tts_native_rate("test-model") == 32000
    assert resolve_tts_sample_rate("aniflive", "test-model", 16000) == 32000
    assert resolve_tts_sample_rate("minimax", "test-model", 48000) == 48000



def test_local_tts_config_defaults_to_aniflive_native_rate():
    """启动配置：AnifLive（本地语音合成）固定 32 kHz，在线率单独保留。"""
    config = AppConfig.from_mapping({"tts": {"backend": "aniflive"}}, base_dir=Path("."))
    assert config.tts.sample_rate == 32000
    assert config.tts.online_sample_rate == 32000

    config = AppConfig.from_mapping(
        {"tts": {"backend": "aniflive", "local_model": "test-model", "sample_rate": 16000}},
        base_dir=Path("."))
    assert config.tts.sample_rate == 32000
    assert config.tts.online_sample_rate == 16000

    config = AppConfig.from_mapping({"tts": {"backend": "minimax", "sample_rate": 48000}}, base_dir=Path("."))
    assert config.tts.sample_rate == 48000
    assert config.tts.online_sample_rate == 48000



def test_router_exposes_playback_reserve_from_active_client():
    """本地起播储备为零时，路由仍必须保留独立的欠载恢复策略。"""
    local = SimpleNamespace(
        playback_startup_buffer_ms=0,
        playback_resume_buffer_ms=400,
    )
    remote = SimpleNamespace()
    router = TtsBackendRouter(remote=remote, local=local, backend="aniflive")
    assert router.playback_startup_buffer_ms == 0
    assert router.playback_resume_buffer_ms == 400

    router.backend = "minimax"
    assert router.playback_startup_buffer_ms == 0
    assert router.playback_resume_buffer_ms == 0
