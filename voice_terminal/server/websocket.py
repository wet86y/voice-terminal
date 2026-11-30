from __future__ import annotations

import asyncio
import inspect
from contextlib import asynccontextmanager
import json
import logging
import os
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from .floating_display import FloatingDisplaySession
from ..application.managed import report as application_report
from .application_runtime import ApplicationRuntimeMixin
from ..devices.contracts import CapturePort, PlaybackPort, ProcessingPort
from ..devices.capture_router import SelectableCapturePort
from ..devices.local import LocalAudioDevice
from ..devices.desktop_transport import LocalDesktopHelperTransport
from ..devices.router import DeviceOutcomeUnknown, DeviceRouter, DeviceUnavailable
from ..devices.registry import DeviceConnection, DeviceRegistry, InteractionLease
from ..devices.remote_capture import RemoteAudioCapture
from ..devices.diagnostics import device_event, lease_context
from ..devices.remote_playback import MAX_PLAYBACK_CHUNK_MS, PLAYBACK_OUTPUT_STALL_SECONDS, RemotePlaybackOutbox
from ..devices.client_tts import RemoteClientTtsOutbox
from ..devices.remote_session import RemoteDeviceSessionHub, RemoteDeviceTask
from ..devices.file_transfer import DeviceFileTransferStore
from ..devices.screen import ScreenCaptureRouter
from ..devices.task_journal import DeviceTaskJournal
from ..devices.trust import DevicePairingManager, DeviceRequestAuthenticator, DeviceTrustStore
from ..asr.client import AsrWorkerClient
from ..config import AppConfig, LOCAL_TTS_PLAYER_RATES, local_tts_native_rate
from ..paths import AppPaths
from ..custom_instructions import shadow_projection
from ..controller.episode_controller import EpisodeController
from ..speaker.audit import audit as speaker_audit, parameter_snapshot, parameter_effects
from ..dsh.approvals import ApprovalBatch, VoiceApprovalEvidence
from ..dsh import (
    DshBridgeError,
    DshMappingStore,
    DshRuntimeManager,
    DshShadowAgentSession,
)
from ..vad.barge_in import BargeInGate
from ..core.event_bus import EventBus
from ..core.events import VoiceEvent, event
from ..core.state import (
    BLOCKING_SERVICES, SERVICE_LABELS, SERVICE_LOADING_STATES, SERVICE_READY_STATES,
    RuntimeState, TerminalState,
)
from ..kws.detector import KwsDetector, KwsError
from ..kws.service import KwsWorker
from ..providers.deepseek import DeepSeekClient
from ..providers.aniflive_tts import AnifLiveTtsClient
from ..providers.aniflive_server import AnifLiveTtsServer
from ..tts.aniflive_models import AnifLiveModelRegistry
from ..tts.settings import DEFAULT_LOCAL_MODEL, valid_local_model
from ..tts.voices import ModelVoiceLibraries, VoiceLibraryError, safe_voice_diagnostic
from ..providers.minimax_search import MiniMaxSearchClient
from ..providers.minimax_tts import MiniMaxTtsClient
from ..providers.client_tts import ClientAwareMiniMaxTtsClient
from ..tts.router import TtsBackendRouter
from ..agent.tool_registry import FileTools, WebSearchTools
from ..shadow_agent import DurableVoiceEvent, ShadowAgentComponent, ShadowContextProjector, ShadowEvent
from ..shadow_agent.component import ShadowAgentSession
from ..shadow_agent.events import ShadowEventBuffer
from ..shadow_agent.prompts import load_shadow_instructions
from ..shadow_agent.provider import DeepSeekResponsesShadowProvider
from ..shadow_agent.tools import ShadowToolExecutor
from ..shadow_agent.durable_mailbox import DurableVoiceMailbox
from ..continuity import ContinuityManager
from ..session.ledger import SessionLedger
from ..session.runtime import ConversationRuntime
from ..speaker.client import SpeakerWorkerClient
from ..speaker.registry import SpeakerProfileStore
from ..speaker.router import SpeakerRouter
from ..speaker.native import SpeakerEngine
from ..vad.detector import FsmnVadDetector
from ..compute import device_candidates, hardware_status
from ..analysis.client import AnalysisClient
from .product import (
    PERSONA_FILES,
    ProductSettingsStore,
    ShadowProductProjection,
)
from .snapshot import snapshot_event
from .speaker_runtime import SpeakerRuntimeMixin
from .handoff_runtime import HandoffRuntimeMixin
from .settings_runtime import ProductSettingsRuntimeMixin
from .runtime_operations import runtime_operation, runtime_operations

logger = logging.getLogger(__name__)

@asynccontextmanager
async def _no_session_lock():
    yield


from ..inference import InferenceRuntimeMixin

INTERACTION_SWITCH_TIMEOUT_SECONDS = 60.0  # INTERACTION_SWITCH_TIMEOUT_SECONDS（设备切换准备事务有效秒数）。


class SessionRuntime(InferenceRuntimeMixin, ProductSettingsRuntimeMixin, HandoffRuntimeMixin, SpeakerRuntimeMixin, ApplicationRuntimeMixin):
    """The sole production runtime: a session orchestrating input, agent and speech."""

    def _local_audio(self) -> LocalAudioDevice:
        """_local_audio（本机音频设备）：保留控制器与旁路共享的设备引用。"""
        device = self.__dict__.get("_local_audio_device")
        if device is None:
            device = LocalAudioDevice()
            self._local_audio_device = device
        return device

    @property
    def capture(self) -> CapturePort | None:
        return self._local_audio().capture

    @capture.setter
    def capture(self, value: CapturePort | None) -> None:
        route = self.__dict__.get("_capture_router")
        if route is not None:
            route.set_local_port(value)
        self._local_audio().capture = value

    @property
    def audio_processor(self) -> ProcessingPort | None:
        return self._local_audio().processor

    @audio_processor.setter
    def audio_processor(self, value: ProcessingPort | None) -> None:
        self._local_audio().processor = value

    @property
    def player(self) -> PlaybackPort | None:
        return self._local_audio().player

    @player.setter
    def player(self, value: PlaybackPort | None) -> None:
        self._local_audio().player = value

    def __init__(self, config: AppConfig, *, product_settings: ProductSettingsStore | None = None,
                 speaker_worker_config_path: Path | None = None,
                 runtime_data_dir: Path | None = None) -> None:
        # Retired local TTS settings are normalized to the supported API.
        self.config = config
        project_root = runtime_data_dir.resolve().parent if runtime_data_dir else next(
            p for p in Path(__file__).resolve().parents if (p / 'pyproject.toml').is_file()
        )
        self._project_root = project_root
        self.paths = config.paths if config.paths and config.paths.separated else AppPaths(project_root, project_root)
        # runtime_data_dir（用户数据根目录）：正式启动从 AppPaths 取得；测试入口可显式指定。
        self._runtime_data_dir = (Path(runtime_data_dir).resolve() if runtime_data_dir is not None
                                  else self.paths.data_root if config.paths and config.paths.separated else None)
        configured_host_id = os.environ.get("VOICE_TERMINAL_HOST_ID", "")
        self.device_host_id: str | None = (
            configured_host_id if configured_host_id and len(configured_host_id) <= 128
            and configured_host_id.isascii() and configured_host_id == configured_host_id.strip()
            and all(character.isalnum() or character in "._:-" for character in configured_host_id)
            else None
        )  # device_host_id（原生宿主绑定的稳定服务端设备身份）。
        self.core_session_id = uuid4().hex  # core_session_id（本次权威核心运行编号）。
        self.device_state_waiters: set[asyncio.Event] = set()
        self.preferred_voice_device: str | None = None  # preferred_voice_device（服务端明确选择或首次分配的语音输入）。
        self.device_registry = DeviceRegistry(self.device_state_changed)  # device_registry（本次核心运行的设备与交互租约）。
        self._pending_interaction_switch: tuple[InteractionLease, bool] | None = None  # pending_interaction_switch（设备已准备且旧输入已撤销，尚待新设备就绪的切换事务）。
        self._pending_interaction_switch_task: asyncio.Task[None] | None = None  # pending_interaction_switch_task（超时撤销未完成的切换，避免卡住后续选择）。
        self._aborted_remote_interaction_switch: tuple[InteractionLease, bool] | None = None  # _aborted_remote_interaction_switch（待媒体故障接管复用的原监听意图）。
        self._local_recovery_lock = asyncio.Lock()  # _local_recovery_lock（串行化远端故障后的显式本机接管）。
        self._remote_media_captures: dict[str, RemoteAudioCapture] = {}  # _remote_media_captures（当前媒体输入所有者，隔离同租约新旧流）。
        self._remote_playback_outboxes: dict[str, RemotePlaybackOutbox] = {}  # _remote_playback_outboxes（当前媒体会话的有界下行播放队列）。
        self._remote_client_tts_outboxes: dict[str, RemoteClientTtsOutbox] = {}  # _remote_client_tts_outboxes（按设备媒体租约绑定的客户端合成中继）。
        self._remote_playback_bindings: dict[str, tuple[str, RemotePlaybackOutbox]] = {}  # _remote_playback_bindings（按播放键冻结的设备送达目标）。
        self._remote_playback_progress: dict[str, dict[str, Any]] = {}  # _remote_playback_progress（最近的设备输出事实；不推断未确认事务）。
        self._remote_client_tts_progress: dict[str, dict[str, Any]] = {}  # _remote_client_tts_progress（客户端直放键的真实样本与时钟证据）。
        self._remote_playback_finished: set[str] = set()  # _remote_playback_finished（核心已结束向设备追加该播放键 PCM）。
        self._remote_playback_lock = asyncio.Lock()  # _remote_playback_lock（媒体队列和播放目标互斥）。
        # local（本机别名）只在当前核心内使用；远端配对身份另行持久化。
        self.device_registry.connect("local")
        local_lease = self.device_registry.prepare_switch("local", self.device_registry.generation)
        self.device_registry.commit_switch(local_lease)
        self._device_router_lock = asyncio.Lock()  # _device_router_lock（本机传输首次绑定互斥）。
        self.device_task_journal: DeviceTaskJournal | None = None
        self.device_router: DeviceRouter | None = None
        self.device_remote_sessions: RemoteDeviceSessionHub | None = None
        self.device_trust_store: DeviceTrustStore | None = None
        self.device_pairing_manager: DevicePairingManager | None = None
        self.device_request_authenticator: DeviceRequestAuthenticator | None = None
        self.device_file_transfer_store: DeviceFileTransferStore | None = None
        self._local_desktop_transport: LocalDesktopHelperTransport | None = None
        if self._runtime_data_dir is not None:
            device_state = self._runtime_data_dir / "state"
            if device_state.is_symlink() or getattr(device_state, "is_junction", lambda: False)():
                raise RuntimeError("设备任务台账目录不能是链接或目录联接。")
            device_state.mkdir(parents=True, exist_ok=True)
            if not device_state.resolve().is_relative_to(self._runtime_data_dir):
                raise RuntimeError("设备任务台账目录越出用户数据根目录。")
            # Native DeviceTrustStore（原生设备信任存储）是唯一写入者；Python 只刷新只读视图。
            self.device_trust_store = DeviceTrustStore(self._runtime_data_dir, read_only=True)
            self.device_pairing_manager = DevicePairingManager(self.device_trust_store)
            self.device_file_transfer_store = DeviceFileTransferStore(self._runtime_data_dir)
            self.device_request_authenticator = DeviceRequestAuthenticator(
                self.device_trust_store, core_session_id=self.core_session_id,
            )
            journal_path = device_state / "device-tasks.sqlite3"
            if journal_path.is_symlink() or getattr(journal_path, "is_junction", lambda: False)():
                raise RuntimeError("设备任务台账文件不能是链接或目录联接。")
            self.device_task_journal = DeviceTaskJournal(journal_path)
            self.device_router = DeviceRouter(
                self.device_registry, self.device_task_journal, run_id=self.core_session_id,
            )
            self.device_remote_sessions = RemoteDeviceSessionHub(self.device_router)
            self._local_desktop_transport = LocalDesktopHelperTransport(self.request_local_desktop_operation,
                                                                      file_store=self.device_file_transfer_store)
        self.dsh = DshRuntimeManager(
            config.dsh,
            callback_origin=f"http://127.0.0.1:{config.server.port}",
        )
        self.dsh.on_ready = self.sync_minimax_dsh
        self.product_settings = product_settings
        from ..asr.hotwords import HotwordService
        self.hotwords = HotwordService()  # hotwords（共享依赖、分通道的热词服务）。
        from ..instruction_matching import InstructionMatcher
        self.instruction_matcher = InstructionMatcher()  # 指令候选检索，与转写纠错独立。

        self._instruction_snapshot = (
            product_settings.settings_only().get("custom_instructions", [])
            if product_settings is not None else []
        )
        self._pending_product_settings: dict[str, Any] | None = None
        self._product_settings_lock = asyncio.Lock()  # 产品设置应用互斥，防止并行换入模型。
        self.state = RuntimeState()
        self.bus = EventBus(self._observe_device_state)
        self.history = SessionLedger(limit=10)
        self.history.screen_capture = ScreenCaptureRouter(
            self.history.screen_capture, self.device_registry, self.device_router, self.device_file_transfer_store,
            execute=self.execute_device_task,
        )
        from ..screen_observation.service import ScreenObservationService
        observation_root = (self._runtime_data_dir or project_root / ".local" / "data") / "observations"
        self.history.screen_observation = ScreenObservationService(self, observation_root)
        self._conversation_tasks: set[asyncio.Task] = set()
        # The conversation log is written from synchronous commit paths, so the
        # runtime owns the publication that follows every append.
        self.history.conversation.set_sink(self._publish_conversation_entry)
        self.startup_errors: list[str] = []
        # _service_errors（能力错误快照）：按能力记录最近一次失败原因，供能力行与恢复清除。
        self._service_errors: dict[str, str] = {}
        # phased_startup（分阶段启动）：轻量接口先监听，本地模型和会话分别由宿主放行。
        self._application_phased_startup = os.environ.get("VOICE_APP_PHASED_STARTUP") == "1"
        self._application_local_ready = False
        self._application_session_ready = False
        # _listen_resume_requested（挂起的开始监听意图）：能力加载中被拦截的用户意图，就绪后自动执行。
        self._listen_resume_requested: bool | None = None
        self._tts_resume_requested: bool | None = None
        self._enhancement_resume_requested = False
        self._listen_stops_pending = 0  # 已提交但尚未完成的停止请求，采集开始前必须让行。
        self._listen_stop_revision = 0  # 停止请求代次，防止回退过程中复用已撤销的意图。
        self._application_startup_lock = asyncio.Lock()
        # compute_status（计算状态）记录 Voice Server 内 KWS 与 FSMN-VAD 的实际设备。
        self._compute_models: dict[str, dict[str, Any]] = {}
        self._capture_router: SelectableCapturePort | None = None
        self.capture: CapturePort | None = None
        self.kws: KwsWorker | None = None
        self.vad: FsmnVadDetector | None = None
        self.asr: AsrWorkerClient | None = None
        self.llm: DeepSeekClient | None = None
        if runtime_data_dir is not None:
            self._runtime_local_root = Path(runtime_data_dir).resolve().parent
        elif self.paths.separated:
            self._runtime_local_root = self.paths.install_root
        else:
            self._runtime_local_root = project_root / ".local"
        self._tts_voice_root = (Path(runtime_data_dir).resolve() / "tts"
                                if runtime_data_dir is not None
                                else self.paths.tts_voices.parent)
        self._local_tts_registry = AnifLiveModelRegistry(self._runtime_local_root, self._tts_voice_root.parent)
        try:
            self.voice_library = ModelVoiceLibraries(self._tts_voice_root)
            self._local_tts_voice_error: str | None = None
        except VoiceLibraryError as exc:
            self.voice_library = None
            self._local_tts_voice_error = str(exc)
            self.startup_errors.append(f"tts_voice_library: {exc}")
        from ..resources import ResourcePolicy
        resource_policy = ResourcePolicy.load()
        self._history_cache_bytes = resource_policy.history_cache_bytes
        self._init_handoff()
        default_worker_config = project_root / "config" / "default.yaml"
        # Child config（子进程配置文件） keeps the worker on the same model and port.
        self._speaker_worker_config_path = (
            speaker_worker_config_path or default_worker_config
        ).resolve()
        if not self._speaker_worker_config_path.is_file():
            self._speaker_worker_config_path = default_worker_config.resolve()
        # Process handle（进程句柄） and lock（互斥锁） keep startup single-owner and race-safe.
        self._speaker_worker_process: asyncio.subprocess.Process | None = None
        self._speaker_worker_lock = asyncio.Lock()
        self.tts: TtsBackendRouter | None = None
        self._local_tts_load_state = "unloaded"  # local_tts_load_state（本地模型加载状态）。
        self._local_tts_error: str | None = None  # local_tts_error（最近一次加载错误）。
        self.shadow_search_tools: WebSearchTools | None = None
        self.shadow_component: ShadowAgentComponent | None = None
        self.shadow_session: ShadowAgentSession | DshShadowAgentSession | None = None
        if product_settings is not None:
            shadow_user_profile = product_settings.read_persona().get("user", "")
        else:
            try:
                shadow_user_profile = (config.persona.directory / config.persona.user_file).read_text(
                    encoding="utf-8",
                )
            except OSError:
                shadow_user_profile = ""
        self._shadow_user_profile = shadow_user_profile
        self.continuity = ContinuityManager(
            self.paths.config / "continuity-state.json",
            self._summarize_continuity,
            on_document_changed=self._continuity_document_changed,
            on_organized=self._commit_continuity_cleanup,
            on_failure=self._handoff_failed,
            max_document_chars=config.continuity.max_document_chars,
        )
        self._dsh_busy = False
        self._voice_silence_anchor: float | None = None
        self._cleanup_in_progress = False
        self._handoff_marker = self.paths.config / "continuity-handoff.json"
        self._task_delivery_path = self.paths.config / "dsh-task-deliveries.json"
        try:
            delivered = json.loads(self._task_delivery_path.read_text(encoding="utf-8"))
            self._task_deliveries = dict(delivered.get("receipts") or {})
        except FileNotFoundError:
            self._task_deliveries = {}
        self.shadow_context = ShadowContextProjector(
            self.history, user_profile=self._shadow_user_profile,
            continuity_document=self.continuity.document,
            custom_instructions=shadow_projection(self._instruction_snapshot),
        )
        self._shadow_pending = ShadowEventBuffer()
        self._voice_mailbox = DurableVoiceMailbox(self.paths.config / "voice-mailbox.json")
        self.shadow_product = ShadowProductProjection()
        self._shadow_debug_sinks: dict[str, Any] = {}
        self.player: PlaybackPort | None = None
        self._pending_local_tts_rate: tuple[str, int] | None = None
        self.audio_processor: ProcessingPort | None = None
        self.controller: EpisodeController | None = None
        profile_root = self.paths.speaker if self.paths.separated else config.persona.directory.resolve().parent / "speaker"
        self.speaker_profile = SpeakerProfileStore(profile_root / config.speaker.model_id, model_id=config.speaker.model_id)
        self.speaker_router = SpeakerRouter(
            self.speaker_profile,
            confirm_threshold=config.speaker.confirm_threshold,
            continuity_threshold=config.speaker.continuity_threshold,
            min_speech_ms=config.speaker.min_speech_ms,
            min_turn_speech_ms=config.speaker.min_turn_speech_ms,
        )
        self.speaker: SpeakerWorkerClient | None = None
        self._speaker_engine: SpeakerEngine | None = None
        self._speaker_engine_lock = threading.RLock()  # 本地声纹实例的构造与缓存释放锁。
        self._speaker_enrollment: dict[str, dict[str, Any]] = {}
        self._speaker_test_result: dict[str, Any] | None = None
        self.conversation = ConversationRuntime()
        self.floating_display = FloatingDisplaySession(self)
        self._voice_identity_path = (
            self.paths.history / "active-voice-session.json"
            if self.paths.separated or runtime_data_dir is not None or not config.dsh.enabled
            else config.dsh.home_dir.parent / "active-voice-session.json"
        )
        self._session_lock = asyncio.Lock()
        from .tts_voice_runtime import TtsVoiceOperationManager
        self.tts_voice_operations = TtsVoiceOperationManager(self)
        if self.product_settings is not None:
            self.product_settings._tts_voice_selections = self._active_voices_by_model
        self.build_info: dict[str, Any] = {}
        self._deepseek_reasoning_mode = config.llm.reasoning_mode
        self.reasoning_mode = "deep" if config.llm.model == "MiniMax-M3.1-Flash" else config.llm.reasoning_mode
        self._credential_overrides: dict[str, str] = {}
        self.state.wake_always_on = bool(config.wake.enabled)
        self.state.set_service(
            "speaker",
            "DISABLED" if config.speaker.mode == "off" and not config.speaker.owner_only_barge_in
            else "STARTING",
        )

    async def request_local_desktop_operation(
        self, request_id: str, operation: str, arguments: dict[str, Any], timeout_ms: int,
        connection_generation: int, executor_generation: int,
    ) -> dict[str, Any]:
        """request_local_desktop_operation（请求本机桌面操作）：通过外壳令牌走受管私有管道。"""
        if (not isinstance(request_id, str) or not request_id or len(request_id) > 128
                or request_id != request_id.strip() or not isinstance(operation, str) or not operation
                or len(operation) > 64 or not isinstance(arguments, dict)
                or type(timeout_ms) is not int or not 1 <= timeout_ms <= 600_000
                or type(connection_generation) is not int or connection_generation < 1
                or type(executor_generation) is not int or executor_generation < 1):
            raise ValueError("本机桌面请求字段无效。")
        origin = os.environ.get("VOICE_APP_ORIGIN", "")
        token = os.environ.get("VOICE_APP_INTERNAL_TOKEN", "")
        if not token:
            raise RuntimeError("当前服务未由受管桌面宿主启动。")
        try:
            from urllib.parse import urlsplit
            parsed = urlsplit(origin)
            if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.port is None
                    or parsed.username is not None or parsed.password is not None or parsed.path not in ("", "/")
                    or parsed.query or parsed.fragment):
                raise ValueError("本机桌面宿主地址无效。")
        except (TypeError, ValueError) as exc:
            raise RuntimeError("本机桌面宿主地址无效。") from exc
        payload = {"request_id": request_id, "device_id": "local", "operation": operation,
                   "arguments": arguments, "timeout_ms": timeout_ms,
                   "connection_generation": connection_generation,
                   "executor_generation": executor_generation}
        try:
            encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("本机桌面参数无法编码。") from exc
        if len(encoded) > 256 * 1024:
            raise ValueError("本机桌面参数超过大小限制。")

        def send() -> dict[str, Any]:
            import urllib.error
            import urllib.request
            request = urllib.request.Request(
                origin.rstrip("/") + "/internal/application/device-helper",
                data=encoded,
                headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(request, timeout=timeout_ms / 1000 + 8) as response:
                    result = json.load(response)
            except urllib.error.HTTPError as exc:
                # HostWeb（外壳宿主）只返回无凭据的短错误说明。
                try:
                    detail = json.loads(exc.read(4096)).get("error", "本机桌面操作未确认。")
                except (ValueError, AttributeError):
                    detail = "本机桌面操作未确认。"
                raise RuntimeError(str(detail)[:240]) from exc
            if (not isinstance(result, dict) or result.get("ok") is not True
                    or not isinstance(result.get("result"), dict)):
                raise RuntimeError("本机桌面操作未返回有效回执。")
            return result["result"]

        return await asyncio.to_thread(send)

    async def attach_local_device_transport(self) -> DeviceRouter:
        """attach_local_device_transport（绑定本机传输）：复用已登记本机连接代次。"""
        if self.device_router is None or self._local_desktop_transport is None:
            raise RuntimeError("当前运行环境没有受管本机设备任务台账。")
        async with self._device_router_lock:
            await self.device_router.attach_transport("local", self._local_desktop_transport)
        return self.device_router

    async def execute_device_task(
        self, *, request_id: str, device_id: str, operation: str, arguments: dict[str, Any],
        timeout_seconds: float = 30.0, expected_connection: DeviceConnection | None = None,
    ):
        """execute_device_task（固定目标执行设备任务）：远端未连接时失败关闭，不回退本机。"""
        if not isinstance(device_id, str) or not device_id or device_id != device_id.strip():
            raise ValueError("设备任务目标编号无效。")
        if device_id == "local":
            router = await self.attach_local_device_transport()
        else:
            router = self.device_router
            if router is None or not await router.has_transport(device_id):
                raise DeviceUnavailable("固定目标设备没有已认证执行通道；不会改投本机。")
        try:
            return await router.execute(
                request_id=request_id, device_id=device_id, operation=operation,
                arguments=arguments, timeout_seconds=timeout_seconds, expected_connection=expected_connection,
            )
        except DeviceOutcomeUnknown:
            connection = self.device_registry.connection(device_id)
            if device_id == "local" and connection is not None and connection.connected:
                try:
                    await router.restart_executor(device_id, connection.connection_generation,
                                                  self._local_desktop_transport)
                except Exception:
                    pass
            raise

    async def execute_local_device_task(
        self, *, request_id: str, operation: str, arguments: dict[str, Any], timeout_seconds: float = 30.0,
    ):
        """execute_local_device_task（兼容本机调用）：仍固定在核心主机本机。"""
        return await self.execute_device_task(
            request_id=request_id, device_id="local", operation=operation,
            arguments=arguments, timeout_seconds=timeout_seconds,
        )

    async def query_device_task(self, request_id: str, device_id: str):
        """query_device_task（只读设备任务查询）：不会向辅助进程重新派发操作。"""
        if self.device_router is None:
            raise RuntimeError("设备任务台账不可用。")
        return await self.device_router.query(request_id=request_id, device_id=device_id)

    async def open_remote_device_session(self, device_id: str, capabilities: list[str]):
        """open_remote_device_session（登记已认证远端客户端）：不授予语音交互租约。"""
        if self.device_remote_sessions is None:
            raise RuntimeError("远端设备任务台账不可用。")
        previous_lease = next((lease for lease in (
            self.device_registry.active, self.device_registry.pending,
        ) if lease is not None and lease.device_id == device_id), None)
        try:
            connection = await self.device_remote_sessions.open(device_id, capabilities)
        except Exception:
            current = self.device_registry.connection(device_id)
            if (previous_lease is not None and current is not None
                    and (current.connection_generation != previous_lease.connection_generation
                         or not current.connected)):
                await self.abort_interaction_switch(previous_lease)
                await self.recover_local_after_remote_media_loss(previous_lease)
            raise
        if previous_lease is not None:
            # Replacing a connection retires the previous executor and lease. The
            # new connection must still request a fresh interaction lease.
            await self.abort_interaction_switch(previous_lease)
            await self.recover_local_after_remote_media_loss(previous_lease)
        device_event(logger, "device.session_opened", device_id=device_id, core_session_id=self.core_session_id,
                     connection_generation=connection.connection_generation, executor_generation=connection.executor_generation,
                     capabilities=",".join(capabilities))
        return connection

    async def poll_remote_device_task(self, device_id: str, connection_generation: int,
                                      executor_generation: int, wait_ms: int = 1000) -> RemoteDeviceTask | None:
        """poll_remote_device_task（客户端拉取任务）：固定当前连接和执行器代次。"""
        if self.device_remote_sessions is None:
            raise RuntimeError("远端设备任务通道不可用。")
        return await self.device_remote_sessions.poll(
            device_id, connection_generation, executor_generation, wait_ms,
        )

    async def heartbeat_remote_device_session(self, device_id: str, connection_generation: int,
                                              executor_generation: int) -> str:
        """heartbeat_remote_device_session（长任务续租）：只更新活跃代次，不领取或重放任务。"""
        if self.device_remote_sessions is None:
            raise RuntimeError("远端设备任务通道不可用。")
        return await self.device_remote_sessions.heartbeat(device_id, connection_generation, executor_generation)

    async def complete_remote_device_task(self, *, device_id: str, connection_generation: int,
                                          executor_generation: int, task_id: str, sequence: int,
                                          core_session_id: str, succeeded: bool, result: Any) -> str:
        """complete_remote_device_task（客户端提交原任务回执）：拒绝旧代次和不匹配编号。"""
        if self.device_remote_sessions is None:
            raise RuntimeError("远端设备任务通道不可用。")
        return await self.device_remote_sessions.complete(
            device_id=device_id, connection_generation=connection_generation,
            executor_generation=executor_generation, task_id=task_id, sequence=sequence,
            core_session_id=core_session_id, succeeded=succeeded, result=result,
        )

    async def reconcile_remote_device_task_receipt(self, *, device_id: str, task_id: str,
                                                   core_session_id: str, connection_generation: int,
                                                   executor_generation: int, sequence: int,
                                                   succeeded: bool, result: Any) -> str:
        """reconcile_remote_device_task_receipt（跨连接恢复）：只结算已登记原任务，不创建新任务。"""
        router = self.device_router
        journal = self.device_task_journal
        if router is None or journal is None:
            raise RuntimeError("设备任务台账不可用。")
        if (not isinstance(device_id, str) or not device_id or device_id == "local"
                or not isinstance(task_id, str) or not task_id or task_id != task_id.strip()
                or not isinstance(core_session_id, str) or not core_session_id
                or any(type(value) is not int or value < 1 for value in
                       (connection_generation, executor_generation, sequence))
                or type(succeeded) is not bool):
            raise ValueError("原设备回执恢复字段无效。")
        identity = await asyncio.to_thread(journal.remote_identity, task_id)
        expected_identity = (device_id, core_session_id, connection_generation, executor_generation, sequence)
        if identity != expected_identity:
            raise DeviceUnavailable("原设备回执与已持久绑定的设备或代次不匹配。")
        record = await asyncio.to_thread(journal.get, task_id)
        if record is None or record.device_id != device_id or record.run_id != core_session_id:
            raise DeviceUnavailable("原设备回执没有匹配的持久任务记录。")
        terminal = "succeeded" if succeeded else "failed"
        if record.status in {"succeeded", "failed"}:
            if record.status == terminal and record.result == result:
                return "already_completed"
            raise DeviceUnavailable("原任务已有不同的终态结果，拒绝冲突回执。")
        record = await router.resolve_unknown_from_receipt(
            request_id=task_id, device_id=device_id, succeeded=succeeded, result=result,
        )
        if record is None:
            raise DeviceUnavailable("原任务记录已不可用；未创建新任务。")
        if record.status == terminal and record.result == result:
            return "reconciled"
        if record.status in {"accepted", "running"}:
            return "pending"
        raise DeviceUnavailable("原任务仍未知或结果冲突；本次未重派副作用。")

    async def close_remote_device_session(self, device_id: str, connection_generation: int) -> bool:
        """close_remote_device_session（客户端断开）：未知任务保持原目标。"""
        if self.device_remote_sessions is None:
            return False
        lost_lease = next((lease for lease in (
            self.device_registry.active, self.device_registry.pending,
        ) if lease is not None and lease.device_id == device_id
            and lease.connection_generation == connection_generation), None)
        closed = await self.device_remote_sessions.close(device_id, connection_generation)
        if closed:
            device_event(logger, "device.session_closed", device_id=device_id, core_session_id=self.core_session_id,
                         connection_generation=connection_generation)
        if closed and lost_lease is not None:
            # Registry.disconnect() may invalidate a pending lease before the media
            # handler observes the close. Retire its runtime transaction first so
            # the shared recovery path can retain the original listening intent.
            await self.abort_interaction_switch(lost_lease)
            await self.recover_local_after_remote_media_loss(lost_lease)
        return closed

    async def attach_remote_playback_outbox(
        self, lease: InteractionLease, outbox: RemotePlaybackOutbox,
    ) -> None:
        """attach_remote_playback_outbox（绑定下行媒体队列）：仅附着本次签名租约。"""
        if not isinstance(lease, InteractionLease) or not isinstance(outbox, RemotePlaybackOutbox):
            raise TypeError("远端播放队列必须绑定交互租约。")
        connection = self.device_registry.connection(lease.device_id)
        lease_valid = self.device_registry.accepts(lease) or self.device_registry.pending == lease
        if (lease.device_id == "local" or outbox.device_id != lease.device_id
                or outbox.core_session_id != self.core_session_id
                or outbox.connection_generation != lease.connection_generation
                or outbox.executor_generation != lease.executor_generation
                or outbox.interaction_generation != lease.interaction_generation
                or connection is None or not connection.connected
                or connection.connection_generation != lease.connection_generation
                or connection.executor_generation != lease.executor_generation
                or "audio_stream" not in connection.capabilities
                or not lease_valid or self.device_remote_sessions is None
                or not self.device_remote_sessions.is_connected(
                    lease.device_id, lease.connection_generation, lease.executor_generation,
                )):
            raise RuntimeError("下行播放队列与当前远端设备租约不匹配。")
        async with self._remote_playback_lock:
            previous = self._remote_playback_outboxes.get(lease.device_id)
            self._remote_playback_outboxes[lease.device_id] = outbox
            for key, binding in tuple(self._remote_playback_bindings.items()):
                if binding[0] == lease.device_id and binding[1] is previous:
                    # Keep the old playback key pinned to its old, closed
                    # executor. A reconnect must never redirect a live key.
                    self._remote_playback_progress.pop(key, None)
                    self._remote_client_tts_progress.pop(key, None)
                    self._remote_playback_finished.discard(key)
        outbox.controls.journal = self.device_task_journal
        outbox.controls.run_id = self.device_router.run_id if self.device_router is not None else self.core_session_id
        if previous is not None and previous is not outbox:
            await previous.close()

    async def attach_remote_client_tts_outbox(
        self, lease: InteractionLease, outbox: RemoteClientTtsOutbox,
    ) -> None:
        """attach_remote_client_tts_outbox（绑定客户端合成中继）：必须匹配已认证能力与媒体租约。"""
        if not isinstance(lease, InteractionLease) or not isinstance(outbox, RemoteClientTtsOutbox):
            raise TypeError("客户端合成中继必须绑定交互租约。")
        connection = self.device_registry.connection(lease.device_id)
        lease_valid = self.device_registry.accepts(lease) or self.device_registry.pending == lease
        playback = self._remote_playback_outboxes.get(lease.device_id)
        if (lease.device_id == "local" or outbox.lease != lease
                or outbox.core_session_id != self.core_session_id
                or connection is None or not connection.connected
                or connection.connection_generation != lease.connection_generation
                or connection.executor_generation != lease.executor_generation
                or "client_tts" not in connection.capabilities
                or "audio_stream" not in connection.capabilities
                or not lease_valid or playback is None
                or playback.core_session_id != self.core_session_id
                or playback.connection_generation != lease.connection_generation
                or playback.executor_generation != lease.executor_generation
                or playback.interaction_generation != lease.interaction_generation):
            raise RuntimeError("客户端合成中继与当前音频能力或设备媒体租约不匹配。")
        previous = self._remote_client_tts_outboxes.get(lease.device_id)
        self._remote_client_tts_outboxes[lease.device_id] = outbox
        if previous is not None and previous is not outbox:
            await previous.close()

    async def detach_remote_client_tts_outbox(
        self, lease: InteractionLease, outbox: RemoteClientTtsOutbox,
    ) -> bool:
        """detach_remote_client_tts_outbox（移除客户端合成中继）：迟到断线不能移除新租约。"""
        if not isinstance(lease, InteractionLease) or not isinstance(outbox, RemoteClientTtsOutbox):
            return False
        current = self._remote_client_tts_outboxes.get(lease.device_id)
        if current is not outbox:
            await outbox.close()
            return False
        self._remote_client_tts_outboxes.pop(lease.device_id, None)
        async with self._remote_playback_lock:
            for key, binding in tuple(self._remote_playback_bindings.items()):
                if binding[0] == lease.device_id:
                    self._remote_client_tts_progress.pop(key, None)
        await outbox.close()
        return True

    def active_remote_client_tts_outbox(
        self,
    ) -> tuple[InteractionLease, RemoteClientTtsOutbox] | None:
        """active_remote_client_tts_outbox（读取当前可用客户端合成租约）。"""
        lease = self.device_registry.active
        if lease is None or lease.device_id == "local" or not self.device_registry.accepts(lease):
            return None
        connection = self.device_registry.connection(lease.device_id)
        outbox = self._remote_client_tts_outboxes.get(lease.device_id)
        playback = self._remote_playback_outboxes.get(lease.device_id)
        if (connection is None or not connection.connected or outbox is None or outbox.closed
                or "client_tts" not in connection.capabilities
                or "audio_stream" not in connection.capabilities
                or connection.connection_generation != lease.connection_generation
                or connection.executor_generation != lease.executor_generation
                or outbox.lease != lease or playback is None
                or playback.interaction_generation != lease.interaction_generation):
            return None
        return lease, outbox

    async def bind_remote_playback_target(
        self, playback_key: str, lease: InteractionLease,
    ) -> bool:
        """bind_remote_playback_target（预先固定播放设备）：避免在线合成期间切换设备改投。"""
        if (not isinstance(playback_key, str) or not playback_key or playback_key != playback_key.strip()
                or len(playback_key) > 128 or not isinstance(lease, InteractionLease)):
            raise ValueError("远端播放目标绑定参数无效。")
        async with self._remote_playback_lock:
            active = self.device_registry.active
            if active != lease or not self.device_registry.accepts(lease):
                raise RuntimeError("客户端合成启动前，语音设备租约已经变化。")
            connection = self.device_registry.connection(lease.device_id)
            outbox = self._remote_playback_outboxes.get(lease.device_id)
            if (connection is None or not connection.connected or outbox is None or outbox.closed
                    or connection.connection_generation != lease.connection_generation
                    or connection.executor_generation != lease.executor_generation
                    or outbox.connection_generation != lease.connection_generation
                    or outbox.executor_generation != lease.executor_generation
                    or outbox.interaction_generation != lease.interaction_generation):
                raise RuntimeError("客户端合成目标没有对应代次的远端播放通道。")
            previous = self._remote_playback_bindings.get(playback_key)
            if previous is not None:
                if previous != (lease.device_id, outbox):
                    raise RuntimeError("已有播放事务不能更换固定送达设备。")
                return True
            self._reserve_remote_playback_binding()
            self._remote_playback_bindings[playback_key] = (lease.device_id, outbox)
            return True

    def _reserve_remote_playback_binding(self) -> None:
        """_reserve_remote_playback_binding（回收已经结束的旧播放键）：保留正在输出的固定路由。"""
        if len(self._remote_playback_bindings) < 256:
            return
        for key, (_, outbox) in self._remote_playback_bindings.items():
            progress = self._remote_playback_progress.get(key) or {}
            settled = key in self._remote_playback_finished and (
                not outbox.has_audio_for_key(key)
                or progress.get("precision") in {"device_time", "estimated"}
                and progress.get("input_finished") is True
                and progress.get("buffered_ms") == 0
                and progress.get("output_estimated_ms", 0) >= progress.get("enqueued_ms", 1)
            )
            if not outbox.closed:
                if not (settled or outbox.failure(key)) or not outbox.forget_settled_key(key):
                    continue
            self._remote_playback_bindings.pop(key)
            self._remote_playback_progress.pop(key, None)
            self._remote_client_tts_progress.pop(key, None)
            self._remote_playback_finished.discard(key)
            return
        raise RuntimeError("远端播放事务数量达到上限；未结算目标不能被改绑。")

    async def detach_remote_playback_outbox(
        self, lease: InteractionLease, outbox: RemotePlaybackOutbox,
    ) -> bool:
        """detach_remote_playback_outbox（移除原下行队列）：迟到断线不能移除新流。"""
        if not isinstance(lease, InteractionLease) or not isinstance(outbox, RemotePlaybackOutbox):
            return False
        async with self._remote_playback_lock:
            current = self._remote_playback_outboxes.get(lease.device_id)
            if current is not outbox:
                await outbox.close()
                return False
            self._remote_playback_outboxes.pop(lease.device_id, None)
            for key, binding in tuple(self._remote_playback_bindings.items()):
                if binding == (lease.device_id, outbox):
                    # Keep the fixed binding as a tombstone so delayed PCM
                    # or synchronous fallback cannot play on the core host.
                    self._remote_playback_finished.discard(key)
        await outbox.close()
        return True

    async def enqueue_remote_playback(
        self, playback_key: str, sample_rate: int, pcm: bytes, *, delivery_device_id: str | None = None,
    ) -> int:
        """enqueue_remote_playback（固定送达设备下行）：新播放跟随当前设备，已有键保留原目标。"""
        if (not isinstance(playback_key, str) or not playback_key or playback_key != playback_key.strip()
                or len(playback_key) > 128):
            raise ValueError("远端播放键无效。")
        async with self._remote_playback_lock:
            binding = self._remote_playback_bindings.get(playback_key)
            if binding is None:
                active = self.device_registry.active
                if active is None or active.device_id == "local":
                    raise RuntimeError("当前语音输出设备没有远端播放通道。")
                if delivery_device_id is not None and delivery_device_id != active.device_id:
                    raise RuntimeError("新播放目标必须跟随当前语音设备。")
                outbox = self._remote_playback_outboxes.get(active.device_id)
                if outbox is None or outbox.interaction_generation != active.interaction_generation:
                    raise RuntimeError("当前语音设备没有绑定对应代次的下行播放队列。")
                self._reserve_remote_playback_binding()
                binding = (active.device_id, outbox)
                self._remote_playback_bindings[playback_key] = binding
            elif playback_key in self._remote_playback_finished:
                raise RuntimeError("已结束的远端播放键不能追加音频；必须使用新的播放事务编号。")
            elif delivery_device_id is not None and delivery_device_id != binding[0]:
                raise RuntimeError("已有播放事务不能变更固定送达设备。")
            outbox = binding[1]
        return await outbox.enqueue(playback_key, sample_rate, pcm)

    async def finish_remote_playback(self, playback_key: str) -> bool:
        """finish_remote_playback（标记播放键不再追加 PCM）：保留目标供输出结算读取。"""
        if not isinstance(playback_key, str) or not playback_key or playback_key != playback_key.strip():
            return False
        async with self._remote_playback_lock:
            binding = self._remote_playback_bindings.get(playback_key)
            if binding is None:
                return False
            outbox = binding[1]
        finished = await outbox.finish_key(playback_key)
        async with self._remote_playback_lock:
            if outbox.closed or self._remote_playback_bindings.get(playback_key) != binding:
                return False
            if not finished:
                # A known empty TTS result is a completed zero-sample stream;
                # it must not wait for a device receipt for audio never sent.
                if (outbox.has_audio_for_key(playback_key)
                        or outbox.has_pending_audio(playback_key)
                        or self._remote_playback_progress.get(playback_key) is not None):
                    return False
            self._remote_playback_finished.add(playback_key)
            outbox.notify_output_progress()
            return True

    async def terminate_remote_playback(self, playback_key: str) -> bool:
        """terminate_remote_playback（终止音频源）：丢弃待发片段，不冲刷尾音；真实停播由原设备事务结算。"""
        async with self._remote_playback_lock:
            binding = self._remote_playback_bindings.get(playback_key)
            if binding is None:
                return False
            binding[1].fail(playback_key, '本轮音频源已经停止生成，后续音频已丢弃。')
            self._remote_playback_finished.add(playback_key)
            return True

    async def unbind_empty_remote_playback_target(
        self, playback_key: str, lease: InteractionLease,
    ) -> bool:
        """unbind_empty_remote_playback_target（回收零 PCM 事务绑定）：只释放未产生输出证据的键。"""
        if (not isinstance(playback_key, str) or not playback_key
                or not isinstance(lease, InteractionLease)):
            return False
        async with self._remote_playback_lock:
            binding = self._remote_playback_bindings.get(playback_key)
            if binding is None or binding[0] != lease.device_id:
                return False
            outbox = binding[1]
            if (outbox.connection_generation != lease.connection_generation
                    or outbox.executor_generation != lease.executor_generation
                    or outbox.interaction_generation != lease.interaction_generation
                    or outbox.has_audio_for_key(playback_key)
                    or outbox.pending_ms_for_key(playback_key) != 0):
                return False
            progress = self._remote_playback_progress.get(playback_key)
            if (progress is not None and (progress.get("started") is True
                    or progress.get("buffered_ms", 0) > 0
                    or progress.get("output_estimated_ms", 0) > 0)):
                return False
            if (playback_key in self._remote_playback_finished and outbox.has_audio_for_key(playback_key)
                    and not outbox.forget_settled_key(playback_key)):
                return False
            self._remote_playback_bindings.pop(playback_key, None)
            self._remote_playback_progress.pop(playback_key, None)
            self._remote_client_tts_progress.pop(playback_key, None)
            self._remote_playback_finished.discard(playback_key)
            return True

    async def record_remote_playback_progress(
        self, lease: InteractionLease, stream_id: str, receipt: Mapping[str, Any],
    ) -> bool:
        """record_remote_playback_progress（保存设备输出回执）：仅接受当前流的单调快照。"""
        if (not isinstance(lease, InteractionLease) or not isinstance(stream_id, str)
                or not isinstance(receipt, Mapping)):
            raise TypeError("远端播放进度必须包含媒体租约和纯数据回执。")
        playback_key = receipt.get("playback_key")
        notify_started = False
        async with self._remote_playback_lock:
            outbox = self._remote_playback_outboxes.get(lease.device_id)
            binding = self._remote_playback_bindings.get(playback_key) if isinstance(playback_key, str) else None
            if (not self.device_registry.accepts(lease) or outbox is None
                    or outbox.stream_id != stream_id or outbox.interaction_generation != lease.interaction_generation
                    or binding != (lease.device_id, outbox)):
                return False
            previous = self._remote_playback_progress.get(playback_key)
            if previous is not None and receipt["receipt_sequence"] <= previous["receipt_sequence"]:
                return False
            if not outbox.record_progress(receipt):
                return False
            self._remote_playback_progress[playback_key] = dict(receipt)
            notify_started = receipt.get("started") is True
        if notify_started and self.player is not None:
            notify = getattr(self.player, "notify_remote_playback_started", None)
            if callable(notify):
                notify(playback_key)
        return True

    async def record_client_tts_output_progress(
        self, lease: InteractionLease, stream_id: str, playback_key: str,
        receipt: dict[str, Any],
    ) -> bool:
        """record_client_tts_output_progress（记录客户端真实直放时钟）：独立于 PCM 下行帧台账。"""
        if (not isinstance(lease, InteractionLease) or not isinstance(stream_id, str)
                or not isinstance(playback_key, str) or not isinstance(receipt, dict)):
            raise TypeError("客户端直放进度必须包含语音租约、媒体流、播放键和结构化回执。")
        # The media boundary and RemoteClientTtsOutbox already decoded these
        # scalars. This owner only checks its current lease and monotonic state.
        rate = receipt["sample_rate"]
        accepted = receipt["accepted_samples"]
        played = receipt["played_samples"]
        buffered = receipt["buffered_samples"]
        complete = receipt["output_complete"]
        device_time = receipt["device_time_us"]
        notify_started = False
        async with self._remote_playback_lock:
            outbox = self._remote_playback_outboxes.get(lease.device_id)
            client_outbox = self._remote_client_tts_outboxes.get(lease.device_id)
            binding = self._remote_playback_bindings.get(playback_key)
            connection = self.device_registry.connection(lease.device_id)
            if (not self.device_registry.accepts(lease) or outbox is None or client_outbox is None
                    or client_outbox.closed or client_outbox.lease != lease
                    or client_outbox.stream_id != stream_id or outbox.stream_id != stream_id
                    or outbox.interaction_generation != lease.interaction_generation
                    or binding != (lease.device_id, outbox)
                    or connection is None or not connection.connected
                    or connection.connection_generation != lease.connection_generation
                    or connection.executor_generation != lease.executor_generation):
                return False
            previous = self._remote_client_tts_progress.get(playback_key)
            if previous is not None:
                if (rate != previous["sample_rate"] or accepted < previous["accepted_samples"]
                        or played < previous["played_samples"] or device_time < previous["device_time_us"]):
                    return False
                if (accepted == previous["accepted_samples"] and played == previous["played_samples"]
                        and buffered == previous["buffered_samples"] and complete == previous["output_complete"]
                        and device_time == previous["device_time_us"]):
                    return True
                sequence = int(previous["receipt_sequence"]) + 1
            else:
                sequence = 1
            accepted_ms = accepted * 1000 // rate
            played_ms = played * 1000 // rate
            buffered_ms = buffered * 1000 // rate
            snapshot = {
                "playback_key": playback_key,
                "sample_rate": rate,
                "accepted_samples": accepted,
                "played_samples": played,
                "buffered_samples": buffered,
                "output_complete": complete,
                "device_time_us": device_time,
                "receipt_sequence": sequence,
                "enqueued_ms": accepted_ms,
                "played_ms": played_ms,
                "buffered_ms": buffered_ms,
                "output_estimated_ms": played_ms,
                "started": played > 0 or complete,
                "precision": "device_time",
                "host_output_time": receipt.get("host_output_time"),
                "clock_uncertainty_us": receipt.get("clock_uncertainty_us"),
            }
            self._remote_client_tts_progress[playback_key] = snapshot
            outbox.notify_output_progress()
            notify_started = snapshot["started"] is True
        if notify_started and self.player is not None:
            notify = getattr(self.player, "notify_remote_playback_started", None)
            if callable(notify):
                notify(playback_key)
        return True

    async def remote_playback_progress(self, playback_key: str) -> dict[str, Any] | None:
        """remote_playback_progress（只读最近设备快照）：不将发送或接纳视为已播放。"""
        async with self._remote_playback_lock:
            value = self._remote_client_tts_progress.get(playback_key) or self._remote_playback_progress.get(playback_key)
            return dict(value) if value is not None else None

    def remote_playback_is_bound(self, playback_key: str) -> bool:
        """remote_playback_is_bound（查询固定远端目标）：断线绑定保留为不可回退墓碑。"""
        return playback_key in self._remote_playback_bindings

    def remote_playback_snapshot(self, playback_key: str) -> dict[str, Any] | None:
        """remote_playback_snapshot（读取进度缓存）：只读 WebSocket 协程维护的快照。"""
        value = self._remote_client_tts_progress.get(playback_key) or self._remote_playback_progress.get(playback_key)
        return dict(value) if value is not None else None

    def remote_playback_buffered_ms(self, playback_key: str) -> int:
        """remote_playback_buffered_ms（合并网络与端点储备）：网络未接纳帧加设备缓冲。"""
        binding = self._remote_playback_bindings.get(playback_key)
        if binding is None or binding[1].closed:
            return 0
        network_ms = binding[1].pending_ms_for_key(playback_key)
        snapshot = self._remote_client_tts_progress.get(playback_key) or self._remote_playback_progress.get(playback_key)
        device_ms = int(snapshot.get("buffered_ms", 0)) if snapshot else 0
        return max(0, network_ms + device_ms)

    def remote_playback_transactions(self, playback_key: str):
        """remote_playback_transactions（取得固定代次控制面）：重连后的旧播放键拒绝重路由。"""
        binding = self._remote_playback_bindings.get(playback_key)
        if binding is None or self.device_router is None:
            return None
        device_id, outbox = binding
        connection = self.device_registry.connection(device_id)
        if (outbox.closed or connection is None or not connection.connected
                or connection.connection_generation != outbox.connection_generation
                or connection.executor_generation != outbox.executor_generation):
            return None
        return outbox.controls

    async def wait_remote_playback_output(self, playback_key: str, timeout_seconds: float) -> None:
        """wait_remote_playback_output（等待设备输出）：只依据设备快照及固定播放长度结算。"""
        from ..devices.contracts import PlaybackOutcomeUnknown
        if not isinstance(timeout_seconds, (int, float)) or timeout_seconds <= 0:
            raise ValueError("远端播放等待时限必须为正数。")
        binding = self._remote_playback_bindings.get(playback_key)
        if binding is None:
            raise PlaybackOutcomeUnknown("远端播放目标绑定不存在，不能确认输出完成。",
                                         operation="wait_until_output_complete")
        device_id, outbox = binding
        loop = asyncio.get_running_loop()
        deadline = loop.time() + float(timeout_seconds)
        last_played_samples = -1
        stall_deadline = loop.time() + PLAYBACK_OUTPUT_STALL_SECONDS
        while True:
            if outbox.closed:
                raise PlaybackOutcomeUnknown("远端媒体连接已关闭，播放输出结果未知。",
                                             device_id=device_id, operation="wait_until_output_complete")
            if error := outbox.failure(playback_key):
                raise PlaybackOutcomeUnknown(error, device_id=device_id, operation="wait_until_output_complete")
            if (playback_key in self._remote_playback_finished
                    and (self.device_registry.connection(device_id) is None
                         or self.device_registry.connection(device_id).connection_generation != outbox.connection_generation
                         or self.device_registry.connection(device_id).executor_generation != outbox.executor_generation)):
                raise PlaybackOutcomeUnknown("固定播放设备执行器已变化，播放输出结果未知。",
                                             device_id=device_id, operation="wait_until_output_complete")
            expected_samples = outbox.enqueued_samples_for_key(playback_key)
            client_tts_snapshot = self._remote_client_tts_progress.get(playback_key)
            if client_tts_snapshot is not None:
                if (playback_key in self._remote_playback_finished
                        and client_tts_snapshot.get("output_complete") is True
                        and client_tts_snapshot.get("buffered_samples") == 0
                        and client_tts_snapshot.get("played_samples", 0)
                        == client_tts_snapshot.get("accepted_samples", 1)):
                    return
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise PlaybackOutcomeUnknown("客户端设备没有在期限内确认完整输出，播放结果未知。",
                                                 device_id=device_id, operation="wait_until_output_complete")
                await outbox.wait_output_progress(remaining)
                continue
            snapshot = self._remote_playback_progress.get(playback_key)
            if (playback_key in self._remote_playback_finished and expected_samples == 0
                    and not outbox.has_audio_for_key(playback_key)
                    and not outbox.has_pending_audio(playback_key)
                    and (snapshot is None or (snapshot.get("started") is not True
                         and snapshot.get("buffered_ms") == 0
                         and snapshot.get("output_estimated_ms", 0) == 0))):
                return
            if (playback_key in self._remote_playback_finished and snapshot is not None
                    and snapshot.get("input_finished") is True
                    and snapshot.get("output_complete") is True
                    and snapshot.get("accepted_samples") == expected_samples
                    and snapshot.get("played_samples") == expected_samples
                    and not outbox.has_pending_audio(playback_key)
                    and snapshot.get("buffered_ms") == 0):
                return
            played_samples = snapshot.get("played_samples", 0) if snapshot is not None else 0
            if played_samples > last_played_samples or outbox.paused:
                last_played_samples = played_samples
                stall_deadline = loop.time() + PLAYBACK_OUTPUT_STALL_SECONDS
            remaining = min(deadline, stall_deadline) - loop.time()
            if remaining <= 0:
                raise PlaybackOutcomeUnknown("远端设备未在期限内确认完整输出，播放结果未知。",
                                             device_id=device_id, operation="wait_until_output_complete")
            await outbox.wait_output_progress(remaining)

    def device_state_changed(self) -> None:
        observation = getattr(getattr(self, "history", None), "screen_observation", None)
        if observation is not None:
            observation.check_target()
        for waiter in self.device_state_waiters:
            waiter.set()

    def _observe_device_state(self, value: VoiceEvent) -> None:
        if value.type in {"session.state", "runtime.snapshot", "status", "error"}:
            self.device_state_changed()

    def remote_recording_phase(self, device_id: str) -> str:
        capture = self._remote_media_captures.get(device_id)
        return capture.recording_phase if capture is not None else "idle"

    def listening_intent_pending(self) -> bool:
        pending = self._pending_interaction_switch
        operations = runtime_operations(self)
        return bool((operations.holds or operations.restoring) and operations.resume_requested
                    or self._listen_resume_requested or self._tts_resume_requested
                    or getattr(self, "_enhancement_resume_requested", False) or (pending and pending[1]))

    def remote_media_control_ready(self, device_id: str, connection_generation: int) -> bool:
        """remote_media_control_ready（远端监听目标可用）：控制入口只能启停本设备仍有效的媒体输入。"""
        lease = self.device_registry.active
        capture = self._remote_media_captures.get(device_id)
        playback = self._remote_playback_outboxes.get(device_id)
        return bool(lease is not None and lease.device_id == device_id
                    and lease.connection_generation == connection_generation
                    and self.device_registry.accepts(lease) and capture is not None
                    and capture.lease == lease and not capture.closed
                    and playback is not None and not playback.closed)

    async def select_remote_capture(self, capture: RemoteAudioCapture, lease: InteractionLease) -> None:
        """select_remote_capture（选择远端采集端口）：只接受当前有效的远端语音租约。"""
        if not isinstance(capture, RemoteAudioCapture) or not isinstance(lease, InteractionLease):
            raise TypeError("远端采集选择必须包含采集端口和交互租约。")
        if lease.device_id == "local" or capture.lease != lease:
            raise ValueError("远端采集流与目标交互租约不匹配。")
        connection = self.device_registry.connection(lease.device_id)
        lease_valid = self.device_registry.accepts(lease) or self.device_registry.pending == lease
        if (not lease_valid or connection is None or not connection.connected
                or connection.connection_generation != lease.connection_generation
                or connection.executor_generation != lease.executor_generation
                or "audio_stream" not in connection.capabilities
                or self.device_remote_sessions is None
                or not self.device_remote_sessions.is_connected(
                    lease.device_id, lease.connection_generation, lease.executor_generation,
                )):
            raise RuntimeError("远端音频设备未连接、未获交互授权或未登记音频流能力。")
        if self._capture_router is None:
            raise RuntimeError("核心采集接口尚未初始化。")
        async with self._local_recovery_lock:
            if not (self.device_registry.accepts(lease) or self.device_registry.pending == lease):
                raise RuntimeError("选择采集时交互租约已经失效。")
            await self._capture_router.select(lease.device_id, capture)
            self._remote_media_captures[lease.device_id] = capture
        device_event(logger, "device.capture_selected", **lease_context(lease), stream_id=capture.stream_id)

    async def prepare_interaction_switch(
        self, device_id: str, expected_generation: int | None, *, _resume_intent: bool | None = None,
        _stop_revision: int | None = None, explicit: bool = False, automatic_connection: int | None = None,
    ) -> InteractionLease | None:
        """prepare_interaction_switch（准备手动切换）：先撤销旧输入并关闭旧采集。"""
        if (expected_generation is not None and type(expected_generation) is not int) or not device_id:
            raise ValueError("交互设备或预期占用代次无效。")
        if _resume_intent is not None and type(_resume_intent) is not bool:
            raise ValueError("恢复监听意图必须为布尔值。")
        async with self._session_lock:
            active = self.device_registry.active
            pending = self.device_registry.pending
            if automatic_connection is not None:
                connection = self.device_registry.connection(device_id)
                if connection is None or connection.connection_generation != automatic_connection:
                    raise ValueError("设备任务会话已被替换。")
                if pending is not None:
                    return pending if pending.device_id == device_id else None
                if active is not None and active.device_id == device_id:
                    return active
                if (self.preferred_voice_device not in (None, device_id)
                        or active is not None and active.device_id != "local"):
                    return None
            if self._pending_interaction_switch is not None:
                raise RuntimeError("另一个交互设备切换尚未完成。")
            if automatic_connection is None and expected_generation != self.device_registry.generation:
                raise ValueError("交互设备状态已变化，请刷新后重试。")
            if _resume_intent is None:
                self._aborted_remote_interaction_switch = None
            if active is not None and active.device_id == device_id:
                if explicit:
                    self.preferred_voice_device = device_id
                return active
            if device_id != "local":
                connection = self.device_registry.connection(device_id)
                if (connection is None or not connection.connected or "audio_stream" not in connection.capabilities
                        or self.device_remote_sessions is None
                        or not self.device_remote_sessions.is_connected(
                            device_id, connection.connection_generation, connection.executor_generation,
                        )):
                    raise RuntimeError("目标设备未连接或未登记音频流能力。")
            previous = self.device_registry.active
            lease = self.device_registry.prepare_switch(device_id, self.device_registry.generation)
            was_listening = (self.state.listening or self._listen_resume_requested is True) if _resume_intent is None else _resume_intent
            if self._listen_stops_pending or (_stop_revision is not None and _stop_revision != self._listen_stop_revision):
                was_listening = False
            try:
                if was_listening and self.controller is not None:
                    await self.controller.stop_listening()
                if previous is not None and self._capture_router is not None:
                    await self._capture_router.deactivate(previous.device_id)
            except Exception:
                self.device_registry.abort_switch(lease)
                raise
            if explicit or automatic_connection is not None:
                self.preferred_voice_device = device_id
            self._pending_interaction_switch = (lease, was_listening)
            device_event(logger, "device.interaction_prepare", **lease_context(lease), resume_intent=was_listening)
            self._pending_interaction_switch_task = asyncio.create_task(
                self._expire_interaction_switch(lease),
                name=f"device-switch-expiry-{lease.interaction_generation}",
            )
            return lease

    async def _expire_interaction_switch(self, lease: InteractionLease) -> None:
        """_expire_interaction_switch（限时撤销待处理切换）：不恢复旧设备租约。"""
        try:
            await asyncio.sleep(INTERACTION_SWITCH_TIMEOUT_SECONDS)
            if await self.abort_interaction_switch(lease) and lease.device_id != "local":
                await self.recover_local_after_remote_media_loss(lease)
        except asyncio.CancelledError:
            raise

    def _cancel_interaction_switch_expiry(self) -> None:
        """_cancel_interaction_switch_expiry（清除切换超时任务）：避免完成后迟到撤销。"""
        task = self._pending_interaction_switch_task
        self._pending_interaction_switch_task = None
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()

    async def complete_remote_interaction_switch(
        self, capture: RemoteAudioCapture, lease: InteractionLease,
    ) -> bool:
        """complete_remote_interaction_switch（提交远端切换）：新流就绪后才授予输入。"""
        async with self._session_lock:
            pending = self._pending_interaction_switch
            if pending is None or pending[0] != lease:
                if self.device_registry.accepts(lease):
                    return False
                raise RuntimeError("媒体流没有待完成的原始交互切换事务。")
            if (capture.lease != lease or self._capture_router is None
                    or self._capture_router.active_device_id != lease.device_id):
                raise RuntimeError("远端采集流没有绑定待提交的交互租约。")
            if not self.device_registry.commit_switch(lease):
                raise RuntimeError("主机不能确认远端语音交互租约。")
            resume = pending[1]
            self._pending_interaction_switch = None
            self._cancel_interaction_switch_expiry()
            if resume and not self._listen_stops_pending and self.controller is not None:
                await self.controller.start_listening()
                if not self.state.listening and not self._listen_stops_pending:
                    self._listen_resume_requested = True  # 能力恢复后沿用既有自动恢复；用户停止会撤销此意图。
                    reason = self.state.can_start_reason or {}
                    device_event(logger, "device.interaction_listening_deferred", level=logging.WARNING,
                                 **lease_context(lease), reason=str(reason.get("message") or capture.diagnostics.get("last_error")
                                                                  or "核心尚未恢复监听，请查看能力状态"))
                    await self.bus.publish(event("status", code="REMOTE_LISTENING_DEFERRED",
                                                 message="远端媒体已连接，监听尚未恢复，请检查能力状态后重试。"))
            device_event(logger, "device.interaction_complete", **lease_context(lease),
                         resume_intent=resume, capture_active=capture.running)
            return resume

    async def complete_local_interaction_switch(self, lease: InteractionLease) -> bool:
        """complete_local_interaction_switch（提交本机切回）：必须先准备并验证本机端口。"""
        async with self._session_lock:
            pending = self._pending_interaction_switch
            if pending is None or pending[0] != lease or lease.device_id != "local":
                raise RuntimeError("本机切回没有匹配的待处理切换事务。")
            if self._capture_router is None:
                raise RuntimeError("本机采集路由尚未初始化。")
            await self._capture_router.select_local()
            if not self.device_registry.commit_switch(lease):
                await self._capture_router.deactivate("local")
                raise RuntimeError("主机不能确认本机语音交互租约。")
            resume = pending[1]
            self._pending_interaction_switch = None
            self._cancel_interaction_switch_expiry()
            if resume and not self._listen_stops_pending and self.controller is not None:
                await self.controller.start_listening()
                if not self.state.listening and not self._listen_stops_pending:
                    self._listen_resume_requested = True
            return resume

    async def abort_interaction_switch(self, lease: InteractionLease) -> bool:
        """abort_interaction_switch（放弃待处理切换）：旧租约不自动恢复。"""
        async with self._session_lock:
            pending = self._pending_interaction_switch
            if pending is None or pending[0] != lease:
                return False
            if self._capture_router is not None:
                await self._capture_router.deactivate(lease.device_id)
            self._pending_interaction_switch = None
            self._cancel_interaction_switch_expiry()
            if lease.device_id != "local":
                self._aborted_remote_interaction_switch = (lease, pending[1])
            device_event(logger, "device.interaction_abort", **lease_context(lease), resume_intent=pending[1])
            return self.device_registry.abort_switch(lease)

    async def recover_local_after_remote_media_loss(
        self, lost_lease: InteractionLease, *, capture: RemoteAudioCapture | None = None,
    ) -> bool:
        """recover_local_after_remote_media_loss（远端故障后显式回本机）：保留监听意图且不抢占新租约。"""
        if not isinstance(lost_lease, InteractionLease) or lost_lease.device_id == "local":
            return False
        async with self._local_recovery_lock:
            media_owner = self._remote_media_captures.get(lost_lease.device_id)
            if (capture is not None and media_owner is not None and media_owner is not capture
                    and not media_owner.closed and self._capture_router is not None
                    and self._capture_router.is_selected(lost_lease.device_id, media_owner)):
                device_event(logger, "device.media_cleanup_superseded", **lease_context(lost_lease),
                             stream_id=capture.stream_id, reason="旧媒体处理器不再拥有当前输入，保留新流")
                return False
            if (getattr(self, "_application_stopping", False)
                    or getattr(self, "_closed", False)):
                return False
            aborted = self._aborted_remote_interaction_switch
            if aborted is not None and aborted[0] != lost_lease:
                # A newer failed handoff owns the saved intent. An old media
                # handler must not consume it or complete its local recovery.
                return False

            active = self.device_registry.active
            if active is not None and active.device_id == "local":
                if (self._aborted_remote_interaction_switch is not None
                        and self._aborted_remote_interaction_switch[0] == lost_lease):
                    self._aborted_remote_interaction_switch = None
                return True
            if active is not None and active != lost_lease:
                self._aborted_remote_interaction_switch = None
                return False

            # A media setup failure may leave the runtime transaction pending even
            # after a disconnect invalidated the registry entry. Abort that exact
            # lease first; never clear a newer device's switch.
            pending_runtime = self._pending_interaction_switch
            if pending_runtime is not None and pending_runtime[0] == lost_lease:
                await self.abort_interaction_switch(lost_lease)

            pending = self.device_registry.pending
            if pending is not None:
                self._aborted_remote_interaction_switch = None
                return False
            active = self.device_registry.active
            if active is not None and active != lost_lease:
                self._aborted_remote_interaction_switch = None
                return False

            connection = self.device_registry.connection(lost_lease.device_id)
            identity_matches = bool(
                connection is not None
                and connection.connection_generation == lost_lease.connection_generation
                and connection.executor_generation == lost_lease.executor_generation
            )
            connection_replaced = bool(
                connection is not None
                and connection.connection_generation != lost_lease.connection_generation
            )
            aborted_matches = bool(aborted is not None and aborted[0] == lost_lease)
            if (active != lost_lease
                    and not (identity_matches and connection is not None and not connection.connected)
                    and not connection_replaced
                    and not aborted_matches):
                self._aborted_remote_interaction_switch = None
                return False

            resume_intent = aborted[1] if aborted_matches and aborted is not None else self.state.listening
            stop_revision = self._listen_stop_revision
            self._aborted_remote_interaction_switch = None
            local_lease: InteractionLease | None = None

            try:
                local_lease = await self.prepare_interaction_switch(
                    "local", self.device_registry.generation,
                    _resume_intent=resume_intent, _stop_revision=stop_revision,
                )
                if (self._capture_router is not None
                        and self._capture_router.active_device_id == lost_lease.device_id):
                    await self._capture_router.deactivate(lost_lease.device_id)

                # Close only playback state owned by the lost lease. A fast
                # reconnect may already have installed a different executor.
                client_tts = self._remote_client_tts_outboxes.get(lost_lease.device_id)
                if client_tts is not None and client_tts.lease == lost_lease:
                    await self.detach_remote_client_tts_outbox(lost_lease, client_tts)
                playback = self._remote_playback_outboxes.get(lost_lease.device_id)
                if (playback is not None
                        and playback.connection_generation == lost_lease.connection_generation
                        and playback.executor_generation == lost_lease.executor_generation
                        and playback.interaction_generation == lost_lease.interaction_generation):
                    await self.detach_remote_playback_outbox(lost_lease, playback)

                if (getattr(self, "_application_stopping", False)
                        or getattr(self, "_closed", False)):
                    await self.abort_interaction_switch(local_lease)
                    return False
                await self.complete_local_interaction_switch(local_lease)
                self._remote_media_captures.pop(lost_lease.device_id, None)
                device_event(logger, "device.interaction_fallback_local", level=logging.WARNING,
                             **lease_context(lost_lease), resume_intent=resume_intent,
                             reason="原远端媒体连接结束，本机获得新的交互租约；旧播放事务保持原目标")
                return self.device_registry.active == local_lease
            except (RuntimeError, ValueError):
                if (local_lease is not None
                        and self._pending_interaction_switch is not None
                        and self._pending_interaction_switch[0] == local_lease):
                    await self.abort_interaction_switch(local_lease)
                # A concurrent new-device switch wins; no unrelated lease or
                # capture route is revoked as a fallback.
                return False

    async def clear_remote_capture(self, capture: RemoteAudioCapture, lease: InteractionLease) -> bool:
        """clear_remote_capture（移除断开的远端采集）：只清除原设备的原采集流。"""
        if not isinstance(capture, RemoteAudioCapture) or not isinstance(lease, InteractionLease):
            return False
        if self._capture_router is None:
            await capture.close()
            return False
        await capture.close()
        return await self._capture_router.clear_if_selected(lease.device_id, capture)

    async def select_local_capture(self, lease: InteractionLease) -> None:
        """select_local_capture（明确切回本机采集）：必须先取得本机交互租约。"""
        if (not isinstance(lease, InteractionLease) or lease.device_id != "local"
                or not self.device_registry.accepts(lease)):
            raise RuntimeError("本机尚未取得当前语音交互租约。")
        if self._capture_router is None:
            raise RuntimeError("核心采集接口尚未初始化。")
        await self._capture_router.select_local()

    def _build_kws_worker(self, config: AppConfig | None = None) -> KwsWorker:
        config = config or self.config
        requested = config.compute.devices.get("kws", "cpu")
        fallback = config.compute.fallback_devices.get("kws", "cpu")
        last_error: Exception | None = None
        for device in device_candidates(requested, "kws", fallback):
            try:
                detector = KwsDetector(
                    model_dir=config.kws_dir,
                    keywords_file=config.kws_keywords_file,
                    keyword_label=config.wake.keyword_labels,
                    threshold=config.wake.threshold,
                    keywords_score=config.wake.keywords_score,
                    num_trailing_blanks=config.wake.num_trailing_blanks,
                    max_active_paths=config.wake.max_active_paths,
                    provider=device,
                    sample_rate=config.audio.sample_rate,
                )
                worker = KwsWorker(detector)
                worker.start()
                self._compute_models["kws"] = {
                    "runtime": "Sherpa-ONNX（唤醒引擎）",  # runtime（实际加载引擎）。
                    "requested_device": requested,
                    "device": device,
                    "service": "READY",
                    "load_error": (
                        f"CUDA（图形处理器）加载失败，已回退到 {device}：{type(last_error).__name__}: {last_error}"
                        if last_error is not None else None
                    ),
                }
                return worker
            except Exception as exc:
                last_error = exc
        self._compute_models["kws"] = {
            "requested_device": requested,
            "device": None,
            "service": "ERROR",
            "load_error": str(last_error) if last_error else "KWS 初始化失败",
        }
        raise KwsError(str(last_error) if last_error else "KWS 初始化失败") from last_error

    def _record_error(self, service: str, message: str, *, status_service: str | None = None) -> None:
        # Keep the public service map compatible while preserving the actual
        # failing component in startup diagnostics (for example, VAD failure
        # makes the ASR chain unavailable but is not an ASR model failure).
        self.state.set_service(status_service or service, "ERROR")
        self.startup_errors.append(f"{service}: {message}")
        self._service_errors[service] = str(message)
        logger.error("%s", self.startup_errors[-1])

    def _clear_service_error(self, service: str) -> None:
        """_clear_service_error（清除能力错误）：只在能力恢复成功后移除旧原因。"""
        for name in self._CAPABILITY_ERROR_ALIASES.get(service, (service,)):
            self._service_errors.pop(name, None)
            prefix = f"{name}: "
            self.startup_errors = [item for item in self.startup_errors if not item.startswith(prefix)]

    def _disable_optional_search(self, reason: str) -> None:
        safe_reason = " ".join(str(reason or "搜索服务不可用").split())[:240]
        self.state.set_service("web_search", "DISABLED")
        self.startup_errors.append(f"web_search: disabled: {safe_reason or '搜索服务不可用'}")
        logger.warning("%s", self.startup_errors[-1])

    async def initialize(self, *, _session_lock_held: bool = False) -> None:
        """initialize（完整初始化）：独立服务与恢复操作继续使用同一完整路径。"""
        await self.initialize_local()
        if _session_lock_held:
            await self.initialize_session(_session_lock_held=True)
        else:
            await self.initialize_session()

    async def _load_native(self, factory, *args, **kwargs):
        """_load_native（后台原生加载）：保持接口响应，取消时等加载结束后回收结果。"""
        task = asyncio.create_task(asyncio.to_thread(factory, *args, **kwargs))
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            # 原生构造不能强行中断；避免退出清理后再产生遗漏的关键词线程。
            result = await task
            close = getattr(result, "close", None)
            if close:
                close()
            raise
        if getattr(self, "_application_stopping", False):
            close = getattr(result, "close", None)
            if close:
                close()
            raise asyncio.CancelledError
        return result

    async def _load_measured_model(self, name, factory, *args, **kwargs):
        """加载共享进程模型并记录归属估算，不将进程总量重复分给每个模型。"""
        from ..resources import model_load_footprint
        footprint = None
        def load():
            nonlocal footprint
            with model_load_footprint() as footprint:
                result = factory(*args, **kwargs)
            return result
        result = await self._load_native(load)
        self._compute_models.setdefault(name, {})["resource_footprint"] = footprint
        return result

    async def initialize_local(self) -> None:
        """initialize_local（本地模型初始化）：无需识别或分析进程已就绪。"""
        if self.history.screen_capture.config.enabled:
            self.history.screen_capture.prepare_codecs()
        from ..audio.levels import AudioLevelMeter
        self.audio_meter = AudioLevelMeter(self.state, self.bus,
            playback_active=lambda: self.state.listening and
                getattr(getattr(self.controller, "output", None), "status", "") == "SPEAKING")
        self.audio_meter.start()
        application_report("voice", "初始化音频设备与输入处理")
        self._restore_or_persist_voice_identity()
        self.shadow_product.reset(available=False)
        self._initialize_audio()
        await self._initialize_kws()
        await self._initialize_vad()
        application_report("voice", "初始化声纹工作进程")
        await self._initialize_speaker()
        self._application_local_ready = True

    def _initialize_audio(self) -> None:
        """_initialize_audio（音频采集与输入处理）：能力级恢复可单独重建。"""
        loop = asyncio.get_running_loop()
        try:
            self.capture = self._local_audio().create_capture(
                loop=loop,
                sample_rate=self.config.audio.sample_rate,
                channels=self.config.audio.channels,
                block_ms=self.config.audio.block_ms,
                input_device=self.config.audio.input_device,
                ring_buffer_ms=self.config.audio.ring_buffer_ms,
                on_audio_frame=lambda pcm: self.audio_meter.feed("input", pcm, self.config.audio.sample_rate, self.config.audio.channels),
            )
            if self._capture_router is None:
                self._capture_router = SelectableCapturePort(self._local_audio().capture)
            self.state.set_service("audio", "READY")
            self._clear_service_error("audio")
        except Exception as exc:
            self._record_error("audio", str(exc))

        try:
            previous_processor = self.audio_processor
            processor = self._local_audio().create_processor(
                sample_rate=self.config.audio.sample_rate,
                channels=self.config.audio.channels,
                reverse_sample_rate=self.config.tts.sample_rate,
                enabled=self.config.audio.processing_enabled,
                required=self.config.audio.processing_required,
                enable_aec=self.config.audio.echo_cancellation,
                enable_ns=self.config.audio.noise_suppression,
                enable_agc=self.config.audio.automatic_gain_control,
                timed_reference=True,
            )
            self.audio_processor = processor
            if self.controller is not None:
                self.controller.audio_processor = processor
            if self.player is not None and hasattr(self.player, "on_render_reference"):
                self.player.on_render_reference = processor.push_rendered
            if previous_processor is not None and previous_processor is not processor:
                previous_processor.close()
            if self.audio_processor.enabled and self.audio_processor.status in {"ERROR", "DEGRADED"}:
                logger.warning("audio.processing_status status=%s error=%s", self.audio_processor.status, self.audio_processor.error)
            self.state.current.update(
                audio_processing_status=self.audio_processor.status,
                audio_processing_error=self.audio_processor.error or "",
            )
            self._clear_service_error("audio_processing")
        except Exception as exc:
            self._record_error("audio_processing", str(exc), status_service="audio")
            self.state.current.update(
                audio_processing_status="ERROR",
                audio_processing_error=str(exc),
            )

    async def _initialize_kws(self) -> None:
        """_initialize_kws（关键词唤醒）：能力级恢复可单独重建；停用时保持既有诊断口径。"""
        if self.config.wake.enabled:
            try:
                self.kws = await self._load_measured_model("kws", self._build_kws_worker)
                self.state.set_service("kws", "READY")
                self._clear_service_error("kws")
            except Exception as exc:
                self._record_error("kws", str(exc))
        else:
            self.state.set_service("kws", "DISABLED")
            self._compute_models["kws"] = {
                "requested_device": self.config.compute.devices.get("kws", "cpu"),
                "device": None,
                "service": "DISABLED",
                "load_error": None,
            }
            logger.info("wake word disabled; session.start enters the voice turn directly")

    async def _initialize_vad(self) -> None:
        """_initialize_vad（语音活动检测）：归识别链路，失败记为 asr 不可用。"""
        try:
            vad_requested = self.config.compute.devices.get("voice_vad", "cpu")
            self.vad = await self._load_measured_model("voice_vad", FsmnVadDetector,
                model_dir=self.config.vad_model_dir,
                device=vad_requested,
                fallback_device=self.config.compute.fallback_devices.get("voice_vad", "cpu"),
                sample_rate=self.config.audio.sample_rate,
                end_silence_ms=self.config.vad.end_silence_ms,
            )
            self._compute_models["voice_vad"] = {
                "resource_footprint": self._compute_models.get("voice_vad", {}).get("resource_footprint"),
                "runtime": "ONNX Runtime（推理运行时）" if self.vad.backend == "onnx" else "PyTorch（推理框架）",
                "requested_device": vad_requested,
                "device": self.vad.device,
                "service": "READY",
                "load_error": self.vad.load_error,
            }
            self._clear_service_error("vad")
        except Exception as exc:
            self._compute_models["voice_vad"] = {
                "requested_device": self.config.compute.devices.get("voice_vad", "cpu"),
                "device": None,
                "service": "ERROR",
                "load_error": str(exc),
            }
            self._record_error("vad", str(exc), status_service="asr")

    async def initialize_session(self, *, _session_lock_held: bool = False) -> None:
        """initialize_session（会话依赖汇合）：只在模型分支结束后连接并建立调度器。"""
        await self._initialize_asr()
        self.history.screen_capture.configure(self.config.screen_capture)
        await self._initialize_llm()
        await self._initialize_shadow()
        await self._initialize_tts()
        await self._initialize_controller(_session_lock_held=_session_lock_held)

    async def _initialize_asr(self) -> None:
        """_initialize_asr（识别工作进程连接）：能力级恢复可单独重建。"""
        application_report("voice", "连接语音识别与分析服务")
        candidate = AsrWorkerClient(self.config.asr.worker_url)
        try:
            if self.vad is None and self.controller is not None:
                await self._initialize_vad()
            if self.vad is None:
                self._record_error("asr", "语音活动检测未加载，识别链路不可用")
                return
            await candidate.connect()
            await candidate.health()
            previous = self.asr
            if self.controller is not None:
                candidate.on_result = self.controller._on_asr_result
                self.controller.asr = candidate
                self.controller.vad = self.vad
            self.asr = candidate
            if previous is not None and previous is not candidate:
                previous.on_result = None
                try:
                    await previous.close()
                except Exception:
                    logger.warning("已替换的识别连接未正常关闭", exc_info=True)
            self.state.set_service("asr", "READY")
            self._clear_service_error("asr")
        except Exception as exc:
            if self.asr is not candidate:
                await candidate.close()
            code = getattr(exc, "code", "ASR_WORKER_UNAVAILABLE")
            self._record_error("asr", f"{code}: {exc}")

    async def _initialize_llm(self) -> None:
        """_initialize_llm（主模型客户端）：能力级恢复可单独重建。"""
        application_report("voice", "配置主模型、影子代理与语音合成")
        llm_key = self._api_key(self.config.llm.api_key_env)
        if llm_key:
            self.llm = DeepSeekClient(
                base_url=self.config.llm.base_url,
                model=self.config.llm.model,
                api_key=llm_key,
                provider=self.config.llm.provider,
                api_key_env=self.config.llm.api_key_env,
                session_id=self.conversation.conversation_id,
                timeout_ms=self.config.llm.timeout_ms,
                thinking=self.config.llm.thinking,
                reasoning_effort=self.config.llm.reasoning_effort,
                allowed_reasoning=self.config.llm.allowed_reasoning,
                transport=self.config.llm.transport,
                max_output_tokens=self.config.llm.max_output_tokens,
                protocol_recovery_limit=self.config.llm.protocol_recovery_limit,
                transport_retry_limit=self.config.llm.transport_retry_limit,
            )
            configure_files = getattr(self.llm, "configure_observation_files", None)
            if callable(configure_files):
                configure_files((self._runtime_data_dir or self.paths.program_root / ".local" / "data") / "observations")
            self.state.set_service("llm", "READY")
            self._clear_service_error("llm")
        else:
            self._record_error("llm", f"未配置 {self.config.llm.api_key_env}")

    async def _initialize_shadow(self) -> None:
        """_initialize_shadow（影子代理）：能力级恢复可单独重建。"""
        shadow_cfg = self.config.shadow_agent
        if shadow_cfg.enabled:
            if shadow_cfg.backend == "dsh":
                try:
                    status_provider = None
                    if shadow_cfg.status_observer.enabled:
                        status_cfg = shadow_cfg.status_observer.provider or shadow_cfg.provider
                        status_key = self._api_key(status_cfg.api_key_env)
                        if not status_key:
                            logger.warning(
                                "DSH 状态观察器未启动：缺少凭据环境变量 %s；本地代理桥接仍继续初始化",
                                status_cfg.api_key_env,
                            )
                        else:
                            status_provider = DeepSeekResponsesShadowProvider(
                                base_url=status_cfg.base_url,
                                model=status_cfg.model,
                                api_key=status_key,
                                timeout_ms=status_cfg.timeout_ms,
                                session_id=(self.conversation.conversation_id
                                            if self.config.llm.provider == "opencode_go" else None),
                            )
                    gate_provider = status_provider
                    if gate_provider is None:
                        gate_cfg = shadow_cfg.status_observer.provider or shadow_cfg.provider
                        gate_key = self._api_key(gate_cfg.api_key_env)
                        if gate_key:
                            gate_provider = DeepSeekResponsesShadowProvider(
                                base_url=gate_cfg.base_url,
                                model=gate_cfg.model,
                                api_key=gate_key,
                                timeout_ms=gate_cfg.timeout_ms,
                                session_id=(self.conversation.conversation_id
                                            if self.config.llm.provider == "opencode_go" else None),
                            )
                    self.shadow_session = DshShadowAgentSession(
                        client=self.dsh.bridge,
                        mapping_store=DshMappingStore((self.paths.dsh_home if self.paths.separated else self.config.dsh.home_dir.parent) / "session-mappings.json"),
                        context_source=self.shadow_context,
                        voice_session_id=self.conversation.conversation_id,
                        workspace=self.dsh.repo_root,
                        production_sink=self._on_shadow_events,
                        activity_sink=self._on_shadow_activity,
                        status_provider=status_provider,
                        gate_provider=gate_provider,
                        observer_every_steps=shadow_cfg.status_observer.every_committed_steps,
                        observer_max_output_tokens=shadow_cfg.status_observer.max_output_tokens,
                        observer_timeout_ms=shadow_cfg.status_observer.timeout_ms,
                        availability_waiter=self.dsh.wait_ready,
                        runtime_reminder_interval_ms=shadow_cfg.runtime_reminder_interval_ms,
                    )
                    self.shadow_session.set_context_gate_enabled(
                        shadow_cfg.experimental_context_gate_enabled,
                    )
                    self.configure_dsh_approvals()
                    self.dsh.bridge_hub.register(self.shadow_session)
                    if not self._handoff_marker.exists() and not os.environ.get("VOICE_APP_ORIGIN"):
                        await self.shadow_session.resume_pending_gate()
                    self.history.set_shadow_runtime_state(available=True, active=False)
                    self.shadow_product.reset(available=True)
                    self.state.set_service("shadow_agent", "READY")
                    self.state.set_service("web_search", "DISABLED")
                except Exception as exc:
                    self.state.set_service("shadow_agent", "ERROR")
                    self.state.set_service("web_search", "DISABLED")
                    logger.exception("DSH shadow initialization failed: %s", exc)
            else:
                shadow_key = self._api_key(shadow_cfg.provider.api_key_env)
                if not shadow_key:
                    self.state.set_service("shadow_agent", "DISABLED")
                    logger.warning("shadow agent disabled: missing %s", shadow_cfg.provider.api_key_env)
                else:
                    await self._initialize_native_shadow(shadow_cfg, shadow_key)
        else:
            self.shadow_product.reset(available=False)
            self.state.set_service("shadow_agent", "DISABLED")
            self.state.set_service("web_search", "DISABLED")

    async def _initialize_tts(self) -> bool:
        """_initialize_tts（语音合成路由与播放器）：能力级恢复可单独重建。

        返回本次是否就绪；失败必须落到明确的 ERROR（而不是留下 OFFLINE/STARTING），
        否则宿主与界面无法区分"仍在加载"和"已经失败"，重试页也不会自愈。
        """
        await self.refresh_local_tts_status_view()
        try:
            self.state.set_service("tts", "STARTING")
            await asyncio.to_thread(self._select_available_tts)
            remote_tts, local_tts = self._build_tts_clients()
            self.tts = TtsBackendRouter(remote=remote_tts, local=local_tts, backend=self.config.tts.backend,
                                        speech_control_enabled=self.config.tts.speech_control_enabled)
            self.state.current.update(
                tts_transport=getattr(self.tts, "transport", "websocket"),
                tts_scheduling=getattr(self.tts, "effective_scheduling", "auto"),
            )
            if self.config.tts.output_format.lower() != "pcm":
                raise RuntimeError("TTS 播放器需要 PCM 输出。")
            if self.config.tts.backend == "aniflive":
                if self.config.tts.sample_rate not in LOCAL_TTS_PLAYER_RATES:
                    raise RuntimeError("AnifLive 播放器 sample_rate（采样率）不受支持")
                self._local_tts_load_state = "loading"
                self.state.set_service("tts", "STARTING")
                await self.tts.ensure_ready()
                # 音色尚未配置时模型仍保持就绪，设置页可以继续导入或设计音色。
                if self.tts.supports_prewarm:
                    # 初始化完成前丢弃一次预热音频，避免首笔对话承担冷态计算。
                    await self.tts.prewarm()
                self._local_tts_load_state = "ready"
                self._local_tts_error = None
            else:
                self._local_tts_load_state = "disabled"
            self._ensure_player()
            if self.config.tts.backend == "minimax" and remote_tts is None:
                raise RuntimeError(f"未配置 {self.config.tts.api_key_env}")
            self.state.set_service("tts", "READY")
            self._clear_service_error("tts")
            return True
        except Exception as exc:
            if self.config.tts.backend == "aniflive":
                self._local_tts_load_state = "error"
                self._local_tts_error = str(exc)[:500]
            self._record_error("tts", str(exc))
            return False

    def _ensure_player(self) -> None:
        """_ensure_player（播放器复用）：播放器与设备时钟跨能力恢复保持同一实例。

        会话控制器持有播放器引用并挂载播放回调；能力级恢复不能替换实例，
        否则回调与设备时钟会脱离，只有首次初始化才新建。

        本地下行采样率跟随所选本地模型的原生率（AnifLive 32 kHz）。
        这时**原地**置换设备时钟（`PcmPlayer.reclock`），同样不替换实例——控制器、
        事务输出与语音管线都缓存了这个引用。只在播放器空闲时置换。
        """
        desired = int(self.config.tts.sample_rate)
        pending = self._pending_local_tts_rate
        if pending and self.config.tts.backend != "aniflive":
            # 本地下行的延迟换率不能覆盖在线 API 的独立采样率。
            self._pending_local_tts_rate = None
            pending = None
        if pending and pending[1] != desired and self._player_is_idle():
            self._pending_local_tts_rate = None
            previous_rate = desired
            desired = pending[1]
            self.config = replace(self.config, tts=replace(self.config.tts, sample_rate=desired))
            local = getattr(self.tts, "local", None)
            if local is not None and hasattr(local, "sample_rate"):
                local.sample_rate = desired
            logger.info("tts.local_sample_rate_changed local_model=%s previous_rate=%d sample_rate=%d deferred=True",
                        pending[0], previous_rate, desired)
        if self.player is None:
            if self.audio_processor is not None:
                self.audio_processor.reclock_reverse(desired)
            self.player = self._local_audio().create_player(
                playback_permission=lambda: not self.quiet_policy.passive(),
                on_policy_blocked=self._on_passive_playback_blocked,
                sample_rate=self.config.tts.sample_rate,
                channels=1,
                output_device=self.config.audio.output_device,
                device_latency_ms=self.config.audio.device_latency_ms,
                on_render_reference=(self.audio_processor.push_rendered if self.audio_processor else None),
                on_audio_frame=lambda pcm: self.audio_meter.feed("playback", pcm, self.config.tts.sample_rate),
            )
        elif self.player.sample_rate != desired and self._player_is_idle():
            self.player.reclock(
                desired,
                on_rate_changed=(self.audio_processor.reclock_reverse if self.audio_processor else None),
            )
        if not self.player.running:
            self.player.start()
        configure_remote = getattr(self.player, "configure_remote_output", None)
        if callable(configure_remote):
            configure_remote(
                enqueue=self._enqueue_player_audio,
                is_bound=self.remote_playback_is_bound,
                progress=self.remote_playback_snapshot,
                buffered_ms=self.remote_playback_buffered_ms,
                wait_until_complete=self.wait_remote_playback_output,
                finish_stream=self.finish_remote_playback,
                abort_stream=self.terminate_remote_playback,
                transactions=self.remote_playback_transactions,
            )
        self.state.current["playback_diagnostics"] = self.player.diagnostics

    async def _enqueue_player_audio(self, playback_key: str, sample_rate: int, pcm: bytes) -> bool:
        """_enqueue_player_audio（选择本机或远端输出）：已有键遵守原绑定。"""
        binding = self._remote_playback_bindings.get(playback_key)
        if binding is not None:
            device_id = binding[0]
        else:
            active = self.device_registry.active
            if active is None or active.device_id == "local":
                return False
            device_id = active.device_id
        chunk_bytes = sample_rate * 2 * MAX_PLAYBACK_CHUNK_MS // 1_000
        for offset in range(0, len(pcm), chunk_bytes):
            await self.enqueue_remote_playback(
                playback_key, sample_rate, pcm[offset:offset + chunk_bytes], delivery_device_id=device_id,
            )
        return True

    def _player_is_idle(self) -> bool:
        """_player_is_idle（播放器空闲）：仍有排队或未播完音频时不允许换时钟。"""
        if self.player is None:
            return True
        try:
            return int(self.player.buffered_ms) <= 0
        except Exception:  # noqa: BLE001 - 取不到进度时按"不空闲"处理，避免切坏在播音频。
            return False

    async def _retry_tts(self) -> None:
        """_retry_tts（语音合成恢复）：只重建合成路由，播放器与设备时钟保持不变。"""
        await self._initialize_tts()
        if self.state.services.get("tts") not in SERVICE_READY_STATES:
            return
        # 恢复后重放当前选择：本地模型可能已卸载，需要重新准备并沿用既有音色。
        local = getattr(self.tts, "local", None)
        if local is not None:
            try:
                await local.ensure_ready()
                if self.tts.supports_prewarm:
                    await self.tts.prewarm()
            except Exception as exc:
                self._record_error("tts", f"恢复后重新准备失败：{type(exc).__name__}: {exc}")

    async def refresh_client_tts_service(self) -> bool:
        """refresh_client_tts_service（按服务端凭据恢复在线 TTS）：客户端不提供或代替供应商密钥。"""
        if self.config.tts.backend != "minimax":
            return False
        if not self._api_key(self.config.tts.api_key_env):
            return False
        if self.tts is not None and self.state.services.get("tts") in SERVICE_READY_STATES:
            return True
        ready = await self._initialize_tts()
        if not ready or self.state.services.get("tts") not in SERVICE_READY_STATES:
            return False
        controller = self.controller
        if controller is not None:
            controller.tts = self.tts
            output = getattr(controller, "output", None)
            if output is not None:
                output.tts = self.tts
                refresh = getattr(output, "refresh_speech_controls", None)
                if callable(refresh):
                    refresh("client_tts_lease_changed")
        return True

    def _episode_persona_config(self):
        """返回与产品设置写入位置一致的 Persona（人格资料）读取配置。"""
        persona = self.config.persona
        store = self.product_settings
        if store is None:
            return persona
        return replace(
            persona,
            directory=store.persona_directory,
            personality_file=PERSONA_FILES["personality"],
            user_file=PERSONA_FILES["user"],
        )

    async def _initialize_controller(self, *, _session_lock_held: bool = False) -> None:
        """_initialize_controller（唯一会话调度器）：依赖上游能力全部汇合。"""
        if self.config.audio.sample_rate != 16000 or self.config.audio.channels != 1 or self.config.audio.sample_format != "int16":
            raise ValueError("session runtime requires 16 kHz mono int16 capture")
        if self.product_settings is not None:
            await self.hotwords.configure(lambda: self.product_settings.settings_only().get("hotwords", self.hotwords.bank.settings))
        await self.instruction_matcher.configure(self._instruction_snapshot)
        self.controller = EpisodeController(
            audio_enhancements=self.config.audio_enhancements,
            hotwords=self.hotwords,
            options=self.config.smart_turn, agent_options=self.config.agent,
            persona_config=self._episode_persona_config(),
            custom_instructions_provider=lambda: self._instruction_snapshot,
            instruction_matcher=self.instruction_matcher,
            continuity_document_provider=lambda: self.continuity.document,
            floating_display=self.floating_display,
            on_user_activity=self._on_voice_activity,
            on_silence_anchor=self._on_voice_silence_anchor,
            quiet_policy=self.quiet_policy,
            deferred_capture=self._capture_deferred,
            deferred_append=self._append_deferred,
            shadow_waker=self._wake_shadow if self.shadow_session else None,
            shadow_available=self.shadow_session is not None,
            research_port=self.shadow_session,
            state=self.state,
            bus=self.bus,
            history=self.history,
            capture=self._capture_router or self.capture,
            kws=self.kws,
            vad=self.vad,
            asr=self.asr,
            llm=self.llm,
            tts=self.tts,
            player=self.player,
            wake_enabled=self.config.wake.enabled,
            wake_always_on=self.config.wake.enabled,
            wake_keyword=self.config.wake.keyword,
            wake_keywords=self.config.wake.keywords,
            wake_preroll_ms=self.config.audio.wake_preroll_ms,
            vad_min_speech_ms=self.config.vad.min_speech_ms,
            vad_end_silence_ms=self.config.vad.end_silence_ms,
            max_turn_ms=self.config.vad.max_turn_ms,
            bridge_min_chars=self.config.text_bridge.min_chars,
            bridge_max_chars=self.config.text_bridge.max_chars,
            bridge_max_wait_ms=self.config.text_bridge.max_wait_ms,
            bridge_breaks=self.config.text_bridge.preferred_breaks,
            audio_processor=self.audio_processor,
            aec_failure_policy=self.config.audio.aec_failure_policy,
            barge_in_gate=BargeInGate(enabled=True),
            listening_start_allowed=lambda: (
                not self._listen_stops_pending and self._pending_interaction_switch is None
                and runtime_operations(self).listening_start_allowed()
            ),
            conversation=self.conversation,
            speaker_client=self.speaker,
            speaker_router=self.speaker_router,
            speaker_mode=(self.config.speaker.mode if self.speaker_profile.available else "observe" if self.config.speaker.mode != "off" else "off"),
            speaker_config=self.config.speaker,
            owner_only_barge_in=self.config.speaker.owner_only_barge_in and self.speaker_profile.available,
        )
        self.controller.set_reasoning_mode(self.reasoning_mode)
        self.configure_dsh_approvals()
        application_report("voice", "建立唯一会话调度器")
        await self.controller.initialize()
        if self._handoff_marker.exists():
            async with (_no_session_lock() if _session_lock_held else self._session_lock):
                await self._resume_handoff()
        if self._quiet_clock_task is None or self._quiet_clock_task.done():
            self._quiet_clock_task = asyncio.create_task(self._quiet_clock(), name="quiet-hours-policy")
        self._application_bound_dsh_pid = None
        self._application_session_ready = True
        async with self._product_settings_lock:
            await self._apply_pending_product_settings()

    async def _initialize_native_shadow(self, shadow_cfg: Any, shadow_key: str) -> None:
        try:
                    search_cfg = shadow_cfg.tools.web_search
                    search_key = self._api_key(search_cfg.api_key_env)
                    if search_cfg.enabled and search_key:
                        self.shadow_search_tools = WebSearchTools(MiniMaxSearchClient(
                            base_url=search_cfg.base_url, api_key=search_key,
                            timeout_ms=search_cfg.timeout_ms,
                        ))
                        self.state.set_service("web_search", "READY")
                    else:
                        self.state.set_service("web_search", "DISABLED")
                    files = FileTools(shadow_cfg.tools.allowed_roots) if shadow_cfg.tools.files_enabled else None
                    executor = ShadowToolExecutor(files, self.shadow_search_tools,
                                                   soft_yield_ms=shadow_cfg.tools.soft_yield_ms,
                                                   on_status=self._on_shadow_tool_status)
                    provider = DeepSeekResponsesShadowProvider(
                        base_url=shadow_cfg.provider.base_url,
                        model=shadow_cfg.provider.model,
                        api_key=shadow_key,
                        timeout_ms=shadow_cfg.provider.timeout_ms,
                        session_id=(self.conversation.conversation_id
                                    if self.config.llm.provider == "opencode_go" else None),
                    )
                    status_cfg = shadow_cfg.status_observer.provider
                    status_provider = provider
                    if status_cfg is not None:
                        status_key = self._api_key(status_cfg.api_key_env)
                        if not status_key:
                            raise RuntimeError(f"未配置状态汇报模型凭据 {status_cfg.api_key_env}")
                        status_provider = DeepSeekResponsesShadowProvider(
                            base_url=status_cfg.base_url, model=status_cfg.model,
                            api_key=status_key, timeout_ms=status_cfg.timeout_ms,
                            session_id=(self.conversation.conversation_id
                                        if self.config.llm.provider == "opencode_go" else None),
                        )
                    self.shadow_component = ShadowAgentComponent(
                        provider, executor, status_provider=status_provider,
                        instructions_loader=load_shadow_instructions,
                        runtime_options={
                            "provider_timeout_ms": shadow_cfg.provider.timeout_ms,
                            "transport_retry_limit": shadow_cfg.provider.transport_retry_limit,
                            "max_context_tokens": shadow_cfg.max_context_tokens,
                            "compaction_threshold_ratio": shadow_cfg.compaction_threshold_ratio,
                            "runtime_reminder_interval_ms": shadow_cfg.runtime_reminder_interval_ms,
                            "observer_enabled": shadow_cfg.status_observer.enabled,
                            "observer_every_steps": shadow_cfg.status_observer.every_committed_steps,
                            "observer_max_output_tokens": shadow_cfg.status_observer.max_output_tokens,
                            "observer_timeout_ms": shadow_cfg.status_observer.timeout_ms,
                            "observer_max_context_tokens": shadow_cfg.status_observer.max_context_tokens,
                            "reasoning_effort": shadow_cfg.reasoning_effort,
                            "allowed_reasoning": shadow_cfg.allowed_reasoning,
                            "on_metric": self._on_shadow_metric,
                        },
                    )
                    self.shadow_session = self.shadow_component.new_session(
                        self.shadow_context,
                        production_sink=self._on_shadow_events,
                        activity_sink=self._on_shadow_activity,
                    )
                    self.shadow_session.set_context_gate_enabled(
                        shadow_cfg.experimental_context_gate_enabled,
                    )
                    self.history.set_shadow_runtime_state(available=True, active=False)
                    self.shadow_product.reset(available=True)
                    self.state.set_service("shadow_agent", "READY")
        except Exception as exc:
            self.state.set_service("shadow_agent", "ERROR")
            self.state.set_service("web_search", "DISABLED")
            logger.exception("shadow agent initialization failed: %s", exc)

    def snapshot(self) -> VoiceEvent:
        value = snapshot_event(self.state)
        sync_state = getattr(getattr(self, "product_settings", None), "sync_state", None)
        if callable(sync_state):
            value.payload["product_settings"] = sync_state()  # product_settings（服务端设置实例与保存修订）。
        value.payload["audio_enhancements_switching"] = bool(getattr(self, "_enhancement_switching", False))
        operations = runtime_operations(self)
        value.payload["runtime_operations"] = operations.registry.snapshot()  # runtime_operations（运行操作状态）。
        value.payload["input_paused"] = bool(operations.holds or operations.restoring)  # input_paused（维护期间暂时停听）。
        value.payload["listening_requested"] = operations.resume_requested if value.payload["input_paused"] else self.state.listening
        local_tts_status = self.local_tts_status_payload()
        value.payload["local_tts"] = local_tts_status  # local_tts（本地模型选择与加载状态）。
        value.payload["session_operation"] = getattr(self, "_session_operation", None)  # session_operation（手动会话操作）。
        if value.payload["session_operation"]:
            value.payload["can_start"] = False
        tts_config = getattr(getattr(self, "config", None), "tts", None)
        operations = getattr(self, "tts_voice_operations", None)
        if ((tts_config is not None and tts_config.backend == "aniflive"
             and local_tts_status.get("voice_state") != "ready")
                or (operations is not None and operations.busy)):
            value.payload["can_start"] = False
        if hasattr(self, "quiet_policy"):
            value.payload["quiet_hours"] = self.quiet_policy.snapshot()
        controller = self.controller
        episode = getattr(controller, "episode", None) if controller is not None else None
        if episode is not None:
            try:
                value.payload["agent"] = episode.snapshot(include_history=False)
            except Exception:
                # A live projection is preferable for reconnect recovery, but
                # it must never make subscription less reliable than the
                # existing cached RuntimeState snapshot.
                logger.exception("runtime.live_episode_snapshot_failed")
        value.payload["recent_inputs"] = [record.to_payload() for record in self.history.records]
        # One authoritative, server-ordered conversation: the product rail
        # renders this instead of merging recent_inputs with the episode output
        # projections, and a reload restores the same view.
        conversation_snapshot = getattr(getattr(self.history, "conversation", None), "snapshot", None)
        if callable(conversation_snapshot):
            # Additive projection: fixtures that construct this runtime without
            # a real ledger keep the legacy snapshot shape.
            value.payload["conversation"] = conversation_snapshot()
        value.payload["reasoning_mode"] = self.reasoning_mode
        value.payload["inference"] = self.inference_snapshot()
        value.payload["shadow"] = self._shadow_product_snapshot()
        return value

    def local_tts_status_payload(self) -> dict[str, Any]:
        """最近正式盘点/音色索引视图加当前加载状态；快照只读内存。"""
        client = getattr(getattr(self, "tts", None), "local", None)
        config = self.config.tts
        status = client.model_status() if callable(getattr(client, "model_status", None)) else {
            "models": self._local_tts_registry.models_snapshot(),
            "loaded_model": None, "load_state": "unloaded",
        }
        active, voice_error = None, None
        if self.voice_library:
            try:
                voice = self.voice_library.selected_voice(config.local_model)
                if voice is not None and voice.get('default_reference_registered') is False:
                    raise VoiceLibraryError('模型默认合成参考未登记，请在参考音频中选择一段已就绪录音并设为默认。')
                if voice is not None:
                    active = {"voice_id": voice["id"], "revision": voice["revision"], "name": voice["name"]}
            except (VoiceLibraryError, FileNotFoundError) as exc:
                voice_error = safe_voice_diagnostic(exc)
        pending = getattr(self, "_pending_tts_update", None) or getattr(self, "_applying_tts_selection", None)
        return {
            **status, "backend": config.backend, "local_model": config.local_model,
            "local_model_revision": getattr(getattr(client, "server", None), "revision", config.local_model_revision),
            "error": safe_voice_diagnostic(getattr(self, "_local_tts_error", None), "") if getattr(self, "_local_tts_error", None) else status.get("error"),
            "active_voice": active, "voice_state": "invalid" if voice_error else "ready",
            "voice_error": voice_error, "active_voice_by_model": self._active_voices_by_model(),
            "voice_capabilities": {"voice_clone": True, "voice_design": False, "style_control": False,
                                   "emotion_control": False, "requires_reference_text": True},
            "emotion_diagnostic": "参考录音与准确转写决定音色和语气；模型默认合成参考可在参考音频中设置。",
            "pending_selection": {"backend": pending["backend"], "local_model": pending["local_model"]} if isinstance(pending, Mapping) else None,
            "operation": self.tts_voice_operations.current_payload() if getattr(self, "tts_voice_operations", None) else None,
        }

    async def refresh_local_tts_status_view(self) -> None:
        """Move the existing inventory to explicit startup/recovery work."""
        try:
            await asyncio.to_thread(self._local_tts_registry.models)
        except (ValueError, KeyError, OSError, TypeError):
            # An optional local inventory must not block the online backend.
            # Actual model loading retains its own resolve/check boundary.
            logger.warning("tts.local_model_inventory_failed", exc_info=True)

    def _active_voices_by_model(self) -> dict[str, Any]:
        libraries = getattr(self, "voice_library", None)
        return libraries.selections() if libraries else {"aniflive": None}

    def _active_voice_selection(self, model: str) -> Mapping[str, Any] | None:
        libraries = getattr(self, "voice_library", None)
        selected = libraries.selections().get(self.config.tts.local_model) if libraries else None
        return selected if isinstance(selected, Mapping) else None

    def _active_voice_snapshot(self, model: str, *, emotion: str | None = "calm"):
        if self.voice_library is None:
            return None
        selection = self._active_voice_selection(model)
        if selection is None:
            return None
        try:
            return self.voice_library.resolve(
                self.config.tts.local_model, selection,
                emotion=None,
            )
        except (VoiceLibraryError, FileNotFoundError):
            return None

    async def switch_local_tts_model(self, local_model: str, revision=None) -> None:
        """调用本地 TTS 适配层切换模型并更新加载诊断。"""
        if self.tts is None:
            raise RuntimeError("TTS（语音合成）组件尚未初始化。")
        if not self._player_is_idle():
            raise RuntimeError("播放器音频尚未排空，请等待当前播报结束后切换本地模型。")
        previous_config = self.config
        model_switched = False
        self._local_tts_load_state = "loading"
        self._local_tts_error = None
        try:
            await self.tts.switch_local_model(local_model, revision=revision)
            model_switched = True
            # 模型与设备时钟属于同一切换事务，设备拒绝新率也必须回滚原生模型。
            await self._sync_local_tts_sample_rate(local_model)
        except BaseException as exc:
            if model_switched:
                self.config = previous_config
                try:
                    await self.tts.switch_local_model(previous_config.tts.local_model, revision=previous_config.tts.local_model_revision)
                    local = getattr(self.tts, "local", None)
                    if local is not None:
                        local.sample_rate = previous_config.tts.sample_rate
                    self._pending_local_tts_rate = None
                    self._ensure_player()
                    self._local_tts_load_state = "ready"
                except Exception:
                    self._local_tts_load_state = "error"
                    logger.exception("tts.local_model_clock_rollback_failed")
                self._local_tts_error = str(exc)[:500]
                raise
            client = getattr(self.tts, "local", None)
            status = client.model_status() if callable(getattr(client, "model_status", None)) else {}
            loaded_model = status.get("loaded_model") if isinstance(status, Mapping) else None
            self._local_tts_load_state = "ready" if loaded_model == self.config.tts.local_model else "error"
            self._local_tts_error = str(exc)[:500]
            raise
        self._local_tts_load_state = "ready"
        self._local_tts_error = None
        local = getattr(self.tts, "local", None)
        self.config = replace(self.config, tts=replace(self.config.tts, local_model=local_model,
            local_model_revision=getattr(getattr(local, "server", None), "revision", None)))

    async def _sync_local_tts_sample_rate(self, local_model: str) -> None:
        """_sync_local_tts_sample_rate（同步下行率）：把本地下行率对齐到模型原生率。

        没有排队音频时立即重建播放器换时钟；正在播报时先记下来，由
        `_ensure_player` 在空闲后落地，避免打断已排队的音频。
        """
        desired = local_tts_native_rate(local_model)
        current = int(self.config.tts.sample_rate)
        if current == desired:
            self._pending_local_tts_rate = None
            return
        if not self._player_is_idle():
            self._pending_local_tts_rate = (local_model, desired)
            logger.info("tts.local_sample_rate_deferred local_model=%s previous_rate=%d sample_rate=%d "
                        "reason=player_busy", local_model, current, desired)
            return
        self._pending_local_tts_rate = None
        self.config = replace(self.config, tts=replace(self.config.tts, sample_rate=desired))
        local = getattr(self.tts, "local", None)
        if local is not None and hasattr(local, "sample_rate"):
            local.sample_rate = desired
        self._ensure_player()
        logger.info("tts.local_sample_rate_changed local_model=%s previous_rate=%d sample_rate=%d",
                    local_model, current, desired)

    async def switch_tts_selection(self, backend: str, local_model: str, *, revision=None) -> None:
        """在停止监听时准备语音后端，失败保留原配置；调用方持有会话锁。"""
        if self.tts is None:
            raise RuntimeError("TTS（语音合成）组件尚未初始化。")
        if not self._player_is_idle():
            raise RuntimeError("播放器音频尚未排空，请等待当前播报结束后切换语音后端。")
        if backend == self.config.tts.backend == "aniflive":
            await self.switch_local_tts_model(local_model, revision=revision)
            if self.tts.supports_prewarm:
                await self.tts.prewarm()
            return
        previous_config, previous_router = self.config, self.tts
        next_config = replace(previous_config, tts=replace(
            previous_config.tts, backend=backend, local_model=local_model, local_model_revision=revision,
            sample_rate=(local_tts_native_rate(local_model) if backend == "aniflive"
                         else previous_config.tts.online_sample_rate),
        ))
        candidate = None
        self.config = next_config
        try:
            remote, local = self._build_tts_clients()
            if backend == "minimax" and remote is None:
                raise RuntimeError("在线 MiniMax TTS（文本转语音）凭据尚未配置，已保留原语音选择。")
            candidate = TtsBackendRouter(remote=remote, local=local, backend=backend,
                                         speech_control_enabled=self.config.tts.speech_control_enabled)
            await candidate.ensure_ready()
            warmup = (await candidate.prewarm()
                      if backend == "minimax" or self._active_voice_snapshot(local_model) is not None
                      else {"status": "READY", "reason": "voice_not_configured"})
            if backend == "minimax" and warmup.get("reason") == "emotion_unsupported":
                warmup = await candidate.prewarm()
            if warmup.get("status") == "FALLBACK":
                raise RuntimeError(f"新语音后端连接未就绪：{warmup.get('reason') or '预热失败'}")
            self._ensure_player()
        except BaseException:
            self.config = previous_config
            if self.player is not None and self.player.sample_rate != previous_config.tts.sample_rate:
                try:
                    self._ensure_player()
                except Exception:
                    logger.exception("tts.player_clock_rollback_failed")
            if candidate is not None:
                await candidate.shutdown()
            raise
        self.tts = candidate
        output = getattr(self.controller, "output", None)
        if callable(getattr(output, "refresh_speech_controls", None)):
            output.refresh_speech_controls("model_changed")
        if self.controller is not None:
            self.controller.tts = candidate
            # output（发声事务执行器）保存独立路由引用，下一笔播报必须同步切换。
            output = getattr(self.controller, "output", None)
            if output is not None:
                output.tts = candidate
        self.state.current.update(
            tts_transport=candidate.transport, tts_scheduling=candidate.effective_scheduling,
        )
        self._local_tts_load_state = "ready" if backend == "aniflive" else "disabled"
        self._local_tts_error = None
        try:
            await previous_router.shutdown()
        except Exception:
            logger.exception("tts.previous_backend_cleanup_failed")

    def tts_switch_busy(self) -> bool:
        """tts_switch_busy（切换屏障）：输入状态不能代表独立播报事务已结算。"""
        if self.tts is not None and self.tts.active_local_sessions:
            return True
        output = getattr(self.controller, "output", None)
        if getattr(output, "continuation_active", False):
            return True
        handle = getattr(output, "handle", None)
        task = getattr(handle, "task", None)
        if task is not None and not task.done():
            return True
        return bool(self.player is not None and self.player.buffered_ms > 0)

    def _publish_conversation_entry(self, entry: dict[str, Any]) -> None:
        """Publish one conversation line from a synchronous commit path."""

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - sync setup/tests have no loop
            return
        payload = dict(entry)
        turn_id = str(payload.pop("turn_id", "") or "") or None
        task = loop.create_task(
            self.bus.publish(event("conversation.append", turn_id, **payload)),
            name=f"conversation-append-{entry.get('seq')}",
        )
        self._conversation_tasks.add(task)
        task.add_done_callback(self._conversation_tasks.discard)

    async def publish_conversation_snapshot(self) -> None:
        """Re-state the whole ordered conversation (session reset, reinitialize)."""

        conversation = getattr(self.history, "conversation", None)
        bus = getattr(self, "bus", None)
        if conversation is None or bus is None:
            # Fixtures that construct this runtime without __init__ keep the
            # legacy reset behaviour.
            return
        await bus.publish(event("conversation.snapshot", None, **conversation.snapshot()))

    def _shadow_product_snapshot(self) -> dict[str, Any]:
        projection = getattr(self, "shadow_product", None)
        if projection is None:
            # A few compatibility/unit-test fixtures construct SessionRuntime
            # without running __init__.  Product projection is additive and
            # must not make the legacy runtime snapshot less reliable.
            return {
                "available": False,
                "active": False,
                "phase": "unavailable",
                "user_input_required": False,
                "focus": "",
                "summary": "",
                "timeline": [],
                "activities": [],
            }
        runtime_snapshot = None
        session = getattr(self, "shadow_session", None)
        if session is not None:
            try:
                runtime_snapshot = session.snapshot()
            except Exception:
                logger.exception("shadow.product_snapshot_failed")
        value = projection.snapshot(runtime_snapshot)
        value["backend"] = self.config.shadow_agent.backend
        value["model_management"] = (
            "dsh_harness" if self.config.shadow_agent.backend == "dsh" else "voice_terminal"
        )
        return value

    async def publish_shadow_product(self) -> None:
        await self.bus.publish(event("shadow.product", None, **self._shadow_product_snapshot()))

    async def _on_shadow_activity(self, activities: list[dict[str, Any]]) -> None:
        """Publish transient Shadow activities beside the authoritative event relay."""
        activities = [item for item in activities if not str(item.get("state", "")).startswith("observer_status")]
        if not activities:
            return  # 状态摘要及其过期提示均不进入前台活动映射。
        if (
            isinstance(getattr(self, "shadow_session", None), DshShadowAgentSession)
            and any(str(item.get("state") or "") != "failed" for item in activities)
        ):
            self.state.set_service("shadow_agent", "READY")
        projection = getattr(self, "shadow_product", None)
        if projection is not None:
            projection.update_activities(activities)
            session = getattr(self, "shadow_session", None)
            if session is not None:
                projection.update_runtime(session.snapshot())
        for activity in activities:
            await self.bus.publish(event("shadow.activity", None, **dict(activity)))
        await self.publish_shadow_product()

    def stage_product_settings(self, settings: Mapping[str, Any]) -> None:
        self._pending_product_settings = dict(settings)

    async def set_reasoning_mode(self, mode: str) -> bool:
        if self.config.llm.model == "MiniMax-M3.1-Flash":
            return False
        if mode not in {"fast", "deep"}:
            return False
        async with runtime_operation(
            self, "reasoning_mode", "推理模式",
            publish_on_start=False,  # 跳过切换前的旧模式快照，避免前端选中态闪回。
        ):
            async with self._session_lock:
                self.reasoning_mode = mode
                if self.controller is not None:
                    self.controller.set_reasoning_mode(mode)
                bus = getattr(self, "bus", None)
                if bus is not None:
                    await bus.publish(self.snapshot())
        return True

    def _api_key(self, environment_name: str) -> str:
        """Read a process credential or a short-lived vault-backed override."""
        return self._credential_overrides.get(environment_name) or self.config.api_key(environment_name)

    def _select_available_tts(self) -> None:
        """校验所选后端；安装与资源发现不得隐式修改用户的播放目标。"""
        current = self.config.tts
        if current.backend == "minimax":
            if not self._api_key(current.api_key_env):
                raise RuntimeError("所选在线 TTS（文本转语音）接口未配置，请填写密钥或显式选择已就绪的本地模型。")
            return
        _, revision, _ = AnifLiveModelRegistry(self._runtime_local_root, self._tts_voice_root.parent).resolve(
            current.local_model, current.local_model_revision)
        self.config = replace(self.config, tts=replace(current, sample_rate=32000, local_model_revision=revision))

    def _build_tts_clients(self):
        """按本机 backend（语音运行后端）配置创建 TTS provider（语音合成供应方）。"""
        remote_tts = None
        local_tts = None
        if self.config.tts.backend == "minimax":
            minimax_key = self._api_key(self.config.tts.api_key_env)
            fallback_tts = None
            if minimax_key:
                fallback_tts = MiniMaxTtsClient(
                    base_url=self.config.tts.base_url,
                    websocket_path=self.config.tts.websocket_path,
                    model=self.config.tts.model,
                    api_key=minimax_key,
                    output_format=self.config.tts.output_format,
                    sample_rate=self.config.tts.sample_rate,
                    voice_id=self.config.tts.voice_id,
                    timeout_ms=self.config.tts.timeout_ms,
                    transport=self.config.tts.transport,
                    scheduling=self.config.tts.scheduling,
                    subtitle_enable=self.config.tts.subtitle_enable,
                    subtitle_type=self.config.tts.subtitle_type,
                    audio_cache_max_bytes=self.config.tts.audio_cache_max_bytes,
                    cancel_timeout_ms=self.config.tts.cancel_timeout_ms,
                    keepalive_seconds=self.config.tts.keepalive_seconds,
                    emotion_mode=self.config.tts.emotion_mode,
                    default_emotion=self.config.tts.default_emotion,
                    emotion_transport=self.config.tts.emotion_transport,
                    session_reuse=self.config.tts.session_reuse,
                    admission_lead_ms=self.config.tts.admission_lead_ms,
                    sentence_prefetch_ms=self.config.tts.sentence_prefetch_ms,
                    sentence_tick_ms=self.config.tts.sentence_tick_ms,
                    sentence_min_effective_chars=self.config.tts.sentence_min_effective_chars,
                    first_clause_timeout_ms=self.config.tts.first_clause_timeout_ms,
                )
            remote_tts = ClientAwareMiniMaxTtsClient(
                runtime=self, fallback=fallback_tts, config=self.config.tts,
            )
        elif self.config.tts.backend == "aniflive":
            if self.voice_library is None:
                raise RuntimeError("本地参考音色库不可用，请先修复音色资料。")
            library = self.voice_library.for_model(self.config.tts.local_model)
            local_tts = AnifLiveTtsClient(
                server=AnifLiveTtsServer(self._runtime_local_root, self.paths.program_root,
                    local_model=self.config.tts.local_model, revision=self.config.tts.local_model_revision,
                    library_root=library.root, data=self._tts_voice_root.parent,
                    registry=self._local_tts_registry),
                model_id=self.config.tts.local_model, language=self.config.tts.aniflive_language,
                sentence_min_effective_chars=self.config.tts.sentence_min_effective_chars,
                sentence_prefetch_ms=self.config.tts.sentence_prefetch_ms,
                sentence_tick_ms=self.config.tts.sentence_tick_ms,
                gpu_max_performance=self.config.tts.gpu_max_performance,
                prewarm_enabled=self.config.tts.local_optimization,
                aniflive_chunk_optimization=self.config.tts.aniflive_chunk_optimization,
                aniflive_first_audio_wait_ms=self.config.tts.aniflive_first_audio_wait_ms,
                voice_library=library,
            )
        return remote_tts, local_tts

    def _continuity_document_changed(self, document: str) -> None:
        projector = getattr(self, "shadow_context", None)
        if projector is not None:
            projector.set_continuity_document(document)

    def _restore_or_persist_voice_identity(self) -> None:
        if self.history.journal is None:
            self.history.attach_storage(self.paths.history / "archives/.journals",
                                        self._history_cache_bytes, resume=True)
        self.paired_archives.streaming = True
        saved = self.history.session_state
        if saved.get("voice") is not None:
            self.conversation.restore(saved["voice"])
            if saved.get("shadow_environment") is not None:
                self.shadow_context.restore_environment(saved["shadow_environment"])
            self._persist_voice_identity()
            return
        try:
            value = json.loads(self._voice_identity_path.read_text(encoding="utf-8"))
            session_id = value.get("voice_session_id") if isinstance(value, dict) else None
            if isinstance(session_id, str) and session_id.startswith(("conversation-", "conversation_")):
                self.conversation.conversation_id = session_id
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            logger.warning("voice.session_identity_read_failed")
        self._persist_voice_identity()

    def _persist_voice_identity(self) -> None:
        config = getattr(self, "config", None)
        if config is None or not hasattr(self, "_voice_identity_path"):
            return
        path = self._voice_identity_path
        self.history.session_state = {**self.history.session_state, "voice": self.conversation.persistence_snapshot(),
                                      "shadow_environment": self.shadow_context.environment_snapshot()}
        self.history.persist_state()
        if self.history.journal is not None and not self.history.journal.flush():
            raise OSError("当前语音会话尚未完整落盘，保留原会话和恢复状态")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        temporary.write_text(json.dumps({
            "schema_version": 1,
            "voice_session_id": self.conversation.conversation_id,
        }), encoding="utf-8")
        os.replace(temporary, path)

    def _record_task_delivery(self, occurrence_id: str, receipt: dict[str, Any]) -> None:
        self._task_deliveries[occurrence_id] = receipt
        if len(self._task_deliveries) > 4096:
            self._task_deliveries = dict(list(self._task_deliveries.items())[-4096:])
        path = self._task_delivery_path
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        temporary.write_text(json.dumps({"schema_version": 1, "receipts": self._task_deliveries},
                                        ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)

    def _on_voice_activity(self) -> None:
        self._voice_silence_anchor = None
        self.continuity.user_started()

    def _on_voice_silence_anchor(self, anchor: float) -> None:
        self._voice_silence_anchor = float(anchor)
        if not self._dsh_busy and not self._cleanup_in_progress:
            self.continuity.arm(anchor, self._continuity_snapshot)

    async def note_dsh_activity(self, payload: dict[str, Any]) -> str:
        session = self.shadow_session
        if (not isinstance(session, DshShadowAgentSession)
                or payload.get("dsh_session_id") != session.dsh_session_id
                or payload.get("epoch") != session.epoch):
            return "stale"
        state = str(payload.get("state") or "")
        if state != "idle":
            self._dsh_busy = True
            self.continuity.user_started()
        else:
            self._dsh_busy = False
            anchor = self._voice_silence_anchor
            controller = self.controller
            if anchor is None and not bool(getattr(getattr(controller, "output", None), "busy", False)):
                anchor = time.time()
                self._voice_silence_anchor = anchor
            if anchor is not None and not self._cleanup_in_progress:
                self.continuity.arm(max(anchor, time.time()), self._continuity_snapshot)
        return "accepted"

    def _continuity_snapshot(self) -> list[dict[str, Any]]:
        """Copy the complete model-visible window context before ledger reset."""

        projector = getattr(self.history, "context_messages", None)
        if not callable(projector):
            return []
        return [
            {
                "role": str(message.get("role") or "system"),
                "context_lane": str(message.get("context_lane") or "history"),
                "content": str(message.get("content") or ""),
            }
            for message in projector("")
            if isinstance(message, dict)
        ]

    def _resolve_model_config(self, payload: Mapping[str, Any]) -> tuple[AppConfig, dict[str, str]]:
        """Resolve a registry payload into an immutable runtime configuration."""

        voice = payload.get("voice") if isinstance(payload.get("voice"), Mapping) else {}
        shadow = payload.get("shadow") if isinstance(payload.get("shadow"), Mapping) else {}
        status = payload.get("status") if isinstance(payload.get("status"), Mapping) else {}
        tts = payload.get("tts") if isinstance(payload.get("tts"), Mapping) else {}
        voice_provider = voice.get("provider") if isinstance(voice.get("provider"), Mapping) else {}
        shadow_provider = shadow.get("provider") if isinstance(shadow.get("provider"), Mapping) else {}
        status_provider = status.get("provider") if isinstance(status.get("provider"), Mapping) else {}
        tts_provider = tts.get("provider") if isinstance(tts.get("provider"), Mapping) else {}
        # ``responses`` is the product/registry protocol label for an
        # OpenAI-Responses-compatible endpoint.  The existing LLM client uses
        # ``openai_compatible`` as its provider identity and selects the
        # Responses transport separately, so normalize it at this boundary.
        allowed_llm = {
            "deepseek", "responses", "opencode_go", "openai_compatible",
            "manual", "custom",
        }
        llm_providers = (voice_provider, status_provider) + (
            (shadow_provider,) if self.config.shadow_agent.backend == "native" else ()
        )
        if any(provider.get("protocol") not in allowed_llm for provider in llm_providers):
            raise ValueError("所选 LLM 供应商尚未安装兼容的运行时适配器。")
        if tts_provider.get("protocol") != "minimax":
            raise ValueError("所选 TTS 供应商尚未安装兼容的运行时适配器。")
        profile = tts.get("profile") if isinstance(tts.get("profile"), Mapping) else {}
        if str(profile.get("output_format") or "pcm").lower() != "pcm":
            raise ValueError("当前原生播放器仅支持 PCM TTS 输出。")
        online_sample_rate = int(profile.get("sample_rate") or self.config.tts.online_sample_rate)  # online_sample_rate（当前 TTS profile 的在线采样率）。

        previous_config = self.config
        voice_env = "VOICE_PRODUCT_VOICE_LLM_KEY"
        shadow_env = "VOICE_PRODUCT_SHADOW_LLM_KEY"
        status_env = "VOICE_PRODUCT_STATUS_LLM_KEY"
        tts_env = "VOICE_PRODUCT_TTS_KEY"
        overrides: dict[str, str] = {}
        credential_rows = [(voice, voice_env), (status, status_env), (tts, tts_env)]
        if self.config.shadow_agent.backend == "native":
            credential_rows.append((shadow, shadow_env))
        for item, environment_name in credential_rows:
            api_key = item.get("api_key")
            if isinstance(api_key, str) and api_key:
                overrides[environment_name] = api_key

        shadow_settings = shadow.get("settings") if isinstance(shadow.get("settings"), Mapping) else {}
        status_settings = status.get("settings") if isinstance(status.get("settings"), Mapping) else {}
        voice_settings = voice.get("settings") if isinstance(voice.get("settings"), Mapping) else {}
        raw_voice_protocol = str(voice_provider.get("protocol") or "")
        runtime_voice_provider = (
            "openai_compatible"
            if raw_voice_protocol in {"responses", "manual", "custom"}
            else raw_voice_protocol
        )
        voice_transport = (
            "responses" if raw_voice_protocol in {"deepseek", "responses", "opencode_go"}
            else "chat_completions" if raw_voice_protocol in {"manual", "custom"}
            else previous_config.llm.transport
        )
        previous_status_provider = (
            previous_config.shadow_agent.status_observer.provider
            or previous_config.shadow_agent.provider
        )
        next_status_provider = replace(
            previous_status_provider,
            base_url=str(status_provider.get("base_url") or previous_status_provider.base_url),
            model=str(status.get("model_id") or previous_status_provider.model),
            api_key_env=status_env if status_env in overrides else previous_status_provider.api_key_env,
        )
        next_shadow_provider = previous_config.shadow_agent.provider
        if previous_config.shadow_agent.backend == "native":
            next_shadow_provider = replace(
                previous_config.shadow_agent.provider,
                base_url=str(shadow_provider.get("base_url") or previous_config.shadow_agent.provider.base_url),
                model=str(shadow.get("model_id") or previous_config.shadow_agent.provider.model),
                api_key_env=shadow_env if shadow_env in overrides else previous_config.shadow_agent.provider.api_key_env,
            )
        next_shadow = replace(
            previous_config.shadow_agent,
            provider=next_shadow_provider,
            max_context_tokens=int(
                (shadow_settings.get("max_context_tokens") if previous_config.shadow_agent.backend == "native" else None)
                or (shadow.get("max_context_tokens") if previous_config.shadow_agent.backend == "native" else None)
                or previous_config.shadow_agent.max_context_tokens
            ),
            reasoning_effort="high",
            allowed_reasoning=tuple(
                shadow.get("allowed_reasoning")
                or previous_config.shadow_agent.allowed_reasoning
            ),
            status_observer=replace(
                previous_config.shadow_agent.status_observer,
                provider=next_status_provider,
                max_context_tokens=int(
                    status_settings.get("max_context_tokens")
                    or previous_config.shadow_agent.status_observer.max_context_tokens
                ),
                reasoning_effort="none",
            ),
        )
        next_config = replace(
            previous_config,
            agent=replace(
                previous_config.agent,
                max_context_tokens=int(
                    voice_settings.get("max_context_tokens")
                    or voice.get("max_context_tokens")
                    or previous_config.agent.max_context_tokens
                ),
            ),
            llm=replace(
                previous_config.llm,
                provider=runtime_voice_provider,
                base_url=str(voice_provider.get("base_url")),
                model=str(voice.get("model_id")),
                api_key_env=voice_env if voice_env in overrides else previous_config.llm.api_key_env,
                transport=voice_transport,
                reasoning_effort=str(
                    voice_settings.get("reasoning_effort")
                    or previous_config.llm.reasoning_effort
                ),
                allowed_reasoning=tuple(
                    voice.get("allowed_reasoning")
                    or previous_config.llm.allowed_reasoning
                ),
            ),
            shadow_agent=next_shadow,
            tts=replace(
                previous_config.tts,
                backend="minimax",
                provider="minimax",
                base_url=str(tts_provider.get("base_url")),
                model=str(tts.get("model_id")),
                api_key_env=tts_env if tts_env in overrides else previous_config.tts.api_key_env,
                voice_id=str(profile.get("voice_id") or previous_config.tts.voice_id),
                emotion_mode=str(profile.get("emotion_mode") or previous_config.tts.emotion_mode),
                default_emotion=str(profile.get("default_emotion") or previous_config.tts.default_emotion),
                output_format="pcm",
                sample_rate=online_sample_rate,
                online_sample_rate=online_sample_rate,
                transport=str(profile.get("transport") or previous_config.tts.transport),
                scheduling=str(profile.get("scheduling") or previous_config.tts.scheduling),
                subtitle_enable=bool(profile.get("subtitle_enable", previous_config.tts.subtitle_enable)),
                subtitle_type=str(profile.get("subtitle_type") or previous_config.tts.subtitle_type),
            ),
        )
        return next_config, overrides

    async def restore_model_services(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Restore a committed assignment before audio/agent initialization."""

        async with self._session_lock:
            previous_config = self.config
            previous_overrides = dict(self._credential_overrides)
            try:
                next_config, overrides = self._resolve_model_config(payload)
                self.config = next_config
                self._credential_overrides = overrides
                self.state.wake_always_on = bool(next_config.wake.enabled)
                return {"ok": True, "restored": True}
            except Exception as exc:
                self.config = previous_config
                self._credential_overrides = previous_overrides
                return {"ok": False, "message": f"已保存的模型分配无法恢复：{type(exc).__name__}。"}

    async def restart_model_services(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Rebuild compatible LLM, Shadow and TTS components as one safe unit.

        A controller owns cancellation and output lifetimes, so changing client
        references in place would leave an active episode using old providers.
        The prior configuration is rebuilt if the new one cannot start.
        """
        async with self._session_lock:
            previous_config = self.config
            previous_overrides = dict(self._credential_overrides)
            previous_listening = self.state.listening
            # Validate and construct the immutable replacement before closing
            # anything.  A malformed product payload is a request-level
            # failure, not a reason to interrupt the currently healthy voice
            # session and then rebuild it for no reason.
            try:
                next_config, overrides = self._resolve_model_config(payload)
            except Exception as exc:
                logger.warning("model_registry.restart_validation_failed error=%s", type(exc).__name__)
                return {
                    "ok": False,
                    "message": f"模型分配校验失败：{type(exc).__name__}；已保留上一份有效分配。",
                }
            try:
                await self.close()
                self._prepare_for_reinitialize()
                self.config, self._credential_overrides = next_config, overrides
                await self.initialize()
                required_services = {"llm", "tts"}
                if next_config.shadow_agent.enabled:
                    required_services.add("shadow_agent")
                unavailable = [
                    name for name in sorted(required_services)
                    if self.state.services.get(name) != "READY"
                ]
                if unavailable:
                    raise RuntimeError(
                        "模型服务未就绪：" + ", ".join(unavailable)
                    )
                if previous_listening and self.controller is not None:
                    await self.controller.start_listening()
                await self.bus.publish(self.snapshot())
                return {"ok": True, "restarted": ["llm", "shadow_agent", "status_provider", "tts"]}
            except Exception as exc:
                logger.exception("model_registry.restart_failed")
                try:
                    await self.close()
                    self._prepare_for_reinitialize()
                    self.config, self._credential_overrides = previous_config, previous_overrides
                    await self.initialize()
                    if previous_listening and self.controller is not None:
                        await self.controller.start_listening()
                except Exception:
                    logger.exception("model_registry.rollback_failed")
                return {"ok": False, "message": f"模型服务重启失败：{type(exc).__name__}；已尝试恢复上一份有效分配。"}

    def _prepare_for_reinitialize(self) -> None:
        """Clear closed component references before a controlled rebuild."""

        self.state.clear_current()
        self._closed = False
        self.state.agent = {}
        self.state.input_owner = "none"
        self.state.set_state(TerminalState.STARTING, listening=False)

    async def start_listening(self, *, remote_lease: InteractionLease | None = None,
                              expected_stop_revision: int | None = None) -> None:
        stop_revision = self._listen_stop_revision if expected_stop_revision is None else expected_stop_revision

        def start_allowed() -> bool:
            return (stop_revision == self._listen_stop_revision and not self._listen_stops_pending
                    and (remote_lease is None or self.device_registry.accepts(remote_lease)))
        if getattr(self, "_closed", False) or getattr(self, "_application_stopping", False):
            return
        if not start_allowed():
            return
        operations = runtime_operations(self)
        if operations.holds:
            operations.intent(True)
            await operations.publish()
            return
        if getattr(self, "_enhancement_switching", False):
            self._enhancement_resume_requested = True
            return
        if getattr(self, "_pending_tts_update", None) or getattr(self, "_applying_tts_selection", None):
            self._tts_resume_requested = True  # 用户主动请求切换后继续监听。
            await self.bus.publish(event("status", code="TTS_SWITCH_PENDING", message="语音模型切换完成后开始监听。"))
            return
        if self.application_initializing:
            await self.bus.publish(event("error", code="RUNTIME_STARTING", message="组件仍在加载，请等待启动完成。", recoverable=True))
            return
        reason = self.state.can_start_reason
        if reason is not None and reason["code"] == "CAPABILITY_LOADING":
            # 能力加载中：暂时拦截主监听并记住意图，加载完成后自动开始，不进入报错页面。
            self._listen_resume_requested = True
            await self.bus.publish(event("status", code="CAPABILITY_LOADING",
                message=f"组件加载中：{reason['message']}。加载完成后将自动开始监听。"))
            return
        self._listen_resume_requested = None  # 成功进入启动路径后撤销更早的挂起意图。
        self._tts_resume_requested = None  # 新的主动启动撤销更早的停止意图。
        async with self._session_lock:
            if getattr(self, "_closed", False) or getattr(self, "_application_stopping", False):
                return
            if not start_allowed():
                return
            if self._pending_interaction_switch is not None:
                lease, _ = self._pending_interaction_switch
                self._pending_interaction_switch = (lease, True)
                await self.bus.publish(event("status", code="INPUT_SWITCH_PENDING", message="采集设备就绪后开始监听。"))
                return
            if self._capture_router is not None and self._capture_router.active_device_id is None:
                await self.bus.publish(event("error", code="INPUT_ROUTE_UNAVAILABLE",
                                             message="当前采集设备尚未就绪。", recoverable=True))
                return
            if operations.holds:
                operations.intent(True)
                return
            voice_operations = getattr(self, "tts_voice_operations", None)
            operation = voice_operations.current_payload() if voice_operations is not None else None
            if operation and operation.get("kind") in {"preview", "play"}:
                await self.bus.publish(event("error", code="TTS_VOICE_BUSY", message="请等待音色试音结束或取消后，再开始监听。", recoverable=True))
                return
            if getattr(self, "_speaker_captures", {}):
                await self.bus.publish(event("error", code="SPEAKER_INPUT_BUSY", message="请结束声纹采集后再开始语音会话。", recoverable=True))
                return
            if self._handoff_marker.exists():
                try:
                    await self._resume_handoff()
                except Exception as exc:
                    await self._handoff_failed(exc)
                    return
            self.continuity.user_started()
            if not await self._apply_pending_product_settings():
                await self.bus.publish(self.snapshot())
                return
            if self.controller is None:
                await self.bus.publish(event("error", code="RUNTIME_NOT_INITIALIZED", message="Voice Runtime 尚未初始化。", recoverable=False))
                return
            if self.state.wake_always_on and (
                self.kws is None or self.kws.error is not None or not self.kws.running
            ):
                if self.kws is not None:
                    self.kws.close()
                try:
                    self.kws = self._build_kws_worker()
                    self.controller.kws = self.kws
                    self.state.set_service("kws", "READY")
                except Exception as exc:
                    self.kws = None
                    self.controller.kws = None
                    self._record_error("kws", str(exc))
                    await self.bus.publish(event(
                        "error", code="KWS_WORKER_FAILED", message=str(exc), recoverable=True,
                    ))
                    await self.bus.publish(self.snapshot())
                    return
            if not self.state.listening:
                self._approval_listen_generation = getattr(self, "_approval_listen_generation", 0) + 1
            if getattr(self, "_closed", False):
                return
            if operations.holds:
                operations.intent(True)
                return
            if not start_allowed():
                return
            await self.controller.start_listening()
            pending_buffer = getattr(self, "_shadow_pending", None)
            pending = pending_buffer.drain() if pending_buffer is not None else []
            if pending:
                await self.controller.accept_shadow_events(pending)
            await self._deliver_voice_mailbox()

    async def stop_listening(self) -> None:
        runtime_operations(self).intent(False)
        self._enhancement_resume_requested = False
        self._tts_resume_requested = False  # 用户主动停止优先于后台切换的恢复意图。
        self._listen_resume_requested = False  # 用户主动停止也撤销能力加载中的挂起意图。
        self._listen_stops_pending += 1
        self._listen_stop_revision += 1
        try:
            async with self._session_lock:
                if self._pending_interaction_switch is not None:
                    lease, _ = self._pending_interaction_switch
                    self._pending_interaction_switch = (lease, False)
                if self._aborted_remote_interaction_switch is not None:
                    lease, _ = self._aborted_remote_interaction_switch
                    self._aborted_remote_interaction_switch = (lease, False)
                if isinstance(self.shadow_session, DshShadowAgentSession):
                    self.shadow_session.approvals.revoke()
                if self.controller is not None:
                    await self.controller.stop_listening()
        finally:
            self._listen_stops_pending -= 1

    async def _rotate_session(self, *, _lock_held: bool = False, _strict_shadow: bool = False,
                              target_voice_session_id: str | None = None,
                              target_dsh_session_id: str | None = None,
                              reuse_dsh_session: bool = True, target_context_epoch: int | None = None) -> None:
        async with (self._session_lock if not _lock_held else _no_session_lock()):
            target_voice_session_id = target_voice_session_id or f"conversation-{uuid4().hex}"
            next_epoch = target_context_epoch or self.history.shadow_context_epoch + 1
            continuity = getattr(self, "continuity", None)
            capture_snapshot = getattr(continuity, "capture_before_reset", None)
            if callable(capture_snapshot):
                capture_snapshot(self._continuity_snapshot())
            if self.controller is not None and hasattr(self.controller, "reset_session"):
                await self.controller.reset_session()
            shadow_session = getattr(self, "shadow_session", None)
            if shadow_session is not None:
                if isinstance(shadow_session, DshShadowAgentSession):
                    await shadow_session.reset(strict=_strict_shadow,
                        target_voice_session_id=target_voice_session_id, target_epoch=next_epoch,
                        retire=not reuse_dsh_session)
                    if target_dsh_session_id and not reuse_dsh_session:
                        shadow_session.dsh_session_id = target_dsh_session_id
                else:
                    await shadow_session.reset()
            pending_buffer = getattr(self, "_shadow_pending", None)
            if pending_buffer is not None:
                pending_buffer.drain()
            if self.history.shadow_context_epoch < next_epoch:
                self.history.reset()
            if self.history.shadow_context_epoch != next_epoch:
                raise RuntimeError("会话上下文代次与交接目标不一致，保留恢复事务。")
            # The ordered conversation starts over with the session; clients
            # adopt this snapshot instead of merging across the boundary.
            await self.publish_conversation_snapshot()
            product_settings = getattr(self, "product_settings", None)
            if product_settings is not None:
                shadow_user_profile = product_settings.read_persona().get("user", "")
                self._instruction_snapshot = product_settings.settings_only().get("custom_instructions", [])
                await self.instruction_matcher.configure(self._instruction_snapshot)
            else:
                config = getattr(self, "config", None)
                persona = getattr(config, "persona", None)
                if persona is None:
                    shadow_user_profile = getattr(self, "_shadow_user_profile", "")
                else:
                    try:
                        shadow_user_profile = (persona.directory / persona.user_file).read_text(
                            encoding="utf-8",
                        )
                    except OSError:
                        shadow_user_profile = ""
            self._shadow_user_profile = shadow_user_profile
            shadow_context = ShadowContextProjector(
                self.history, user_profile=self._shadow_user_profile,
                continuity_document=str(getattr(continuity, "document", "") or ""),
                custom_instructions=shadow_projection(getattr(self, "_instruction_snapshot", [])),
            )
            self.shadow_context = shadow_context
            if shadow_session is not None:
                shadow_session.replace_context_source(shadow_context)
                reload_instructions = getattr(shadow_session, "reload_instructions", None)
                if callable(reload_instructions):
                    reload_instructions()
            projection = getattr(self, "shadow_product", None)
            if projection is not None:
                projection.reset(available=shadow_session is not None and shadow_session.available)
            self.conversation.reset()
            if display := getattr(self, "floating_display", None):
                await display.clear()
            if target_voice_session_id:
                self.conversation.conversation_id = target_voice_session_id
            self._persist_voice_identity()
            if isinstance(shadow_session, DshShadowAgentSession):
                self.dsh.bridge_hub.unregister(shadow_session)
                shadow_session.rotate_voice_session_id(self.conversation.conversation_id)
                self.dsh.bridge_hub.register(shadow_session)
            # Reset rotates the conversation but must not silently discard the
            # mode explicitly selected by the client.  The next Episode is
            # rebuilt below (or on the next session start) from this staged
            # mode, keeping its static prompt/schema cache contract intact.
            if self.controller is not None:
                self.controller.set_reasoning_mode(self.reasoning_mode)
            if self.llm is not None:
                self.llm.set_session_id(self.conversation.conversation_id)
            shadow_provider = getattr(getattr(self, "shadow_component", None), "provider", None)
            set_shadow_session = getattr(shadow_provider, "set_session_id", None)
            if callable(set_shadow_session):
                set_shadow_session(
                    self.conversation.conversation_id
                    if self.config.llm.provider == "opencode_go" else None
                )
            bus = getattr(self, "bus", None)
            if bus is not None:
                await bus.publish(self.snapshot())

    async def close(self, *, preserve_tts_updates: bool = False) -> None:
        observation = getattr(self.history, "screen_observation", None)
        if observation is not None:
            await observation.close()
        runtime_operations(self).intent(False)
        self._enhancement_resume_requested = False
        self._closed = True
        compute_switches = tuple(getattr(self, "_compute_switch_tasks", {}).items())  # compute_switches（退出前需回收的设备切换任务）。
        for task, _ticket in compute_switches:
            if task is not asyncio.current_task() and not task.done():
                task.cancel()
        if compute_switches:
            await asyncio.gather(*(task for task, _ticket in compute_switches), return_exceptions=True)
            # Usually the operation context releases each reservation itself.
            # This also covers cancellation before a scheduled task first runs.
            for _task, ticket in compute_switches:
                if not ticket.released:
                    try:
                        await runtime_operations(self).finish(ticket, asyncio.CancelledError())
                    except Exception:
                        logger.exception("计算设备切换关闭时释放运行租约失败")
        update_task = getattr(self, "_tts_update_task", None)
        if not preserve_tts_updates and update_task is not None and update_task is not asyncio.current_task() and not update_task.done():
            update_task.cancel()
            await asyncio.gather(update_task, return_exceptions=True)
        if not preserve_tts_updates:
            self._pending_tts_update = None
            self._tts_resume_requested = False
        self._application_session_ready = False
        self._application_local_ready = False
        async def cleanup(label, action):
            """单项关闭失败记入日志，继续清理其余资源和运行时引用。"""
            try:
                result = action()
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.exception("runtime.cleanup_failed component=%s", label)
        if self.device_remote_sessions is not None:
            await cleanup("远端设备会话", self.device_remote_sessions.close_all)
        await cleanup("声纹采集", self.close_speaker_captures)
        if getattr(self, "audio_meter", None) is not None:
            await cleanup("音频电平", self.audio_meter.close)
        if self.controller is not None:
            await cleanup("会话调度器", self.controller.close)
        await cleanup("热词", self.hotwords.clear)
        speaker = getattr(self, "speaker", None)
        if speaker is not None:
            await cleanup("声纹", speaker.close)
        await cleanup("声纹工作进程", self._stop_managed_speaker_worker)
        if self.kws is not None:
            await cleanup("唤醒", self.kws.close)
        shadow_component = getattr(self, "shadow_component", None)
        if shadow_component is not None:
            await cleanup("影子代理", shadow_component.close)
        shadow_session = getattr(self, "shadow_session", None)
        if shadow_component is None and isinstance(shadow_session, DshShadowAgentSession):
            self.dsh.bridge_hub.unregister(shadow_session)
            await cleanup("影子会话", shadow_session.close)
        await cleanup("音色操作", self.tts_voice_operations.close)
        if self.tts is not None:
            shutdown = getattr(self.tts, "shutdown", self.tts.close)
            await cleanup("语音合成", shutdown)
        if self.llm is not None:
            await cleanup("语言模型", self.llm.close)
        if self.audio_processor is not None:
            await cleanup("音频处理", self.audio_processor.close)
        # A model apply deliberately calls close() followed by initialize().
        # Do not let a disabled replacement accidentally reuse closed LLM,
        # TTS, KWS, Shadow or audio objects through the next controller.
        self.controller = None
        self.capture = None
        self._capture_router = None
        self.kws = None
        self.vad = None
        self.asr = None
        self.llm = None
        self.tts = None
        self.player = None
        self._pending_local_tts_rate = None
        self.audio_processor = None
        self.speaker = None
        self._speaker_engine = None
        self._speaker_enrollment = {}
        self._speaker_test_result = None
        self.shadow_search_tools = None
        self.shadow_component = None
        self.shadow_session = None

    async def close_background_services(self) -> None:
        """Stop project-owned timers when the Voice Server process exits."""

        self.hotwords.close()
        self.instruction_matcher.close()

        if self._quiet_clock_task is not None:
            self._quiet_clock_task.cancel()
            await asyncio.gather(self._quiet_clock_task, return_exceptions=True)
        await asyncio.gather(
            self.continuity.close(),
            return_exceptions=True,
        )
        if not await asyncio.to_thread(self.history.close_storage):
            logger.error("会话记录尚未完整落盘，保留待写材料：%s", self.history.journal.error)

    async def _wake_shadow(self) -> str:
        if self.shadow_session is None or not self.shadow_session.available:
            return "unavailable"
        try:
            return await self.shadow_session.request_wake()
        except DshBridgeError as exc:
            revision = int(getattr(self.shadow_context, "shadow_input_revision", 0))
            await self._on_shadow_events([ShadowEvent(
                event_id=str(uuid4()), kind="failed",
                text=f"DSH Shadow 基础设施失败：{exc}",
                based_on_context_revision=revision,
                failure_code="dsh_bridge_unavailable",
                infrastructure=True,
            )])
            self.state.set_service("shadow_agent", "ERROR")
            return "unavailable"

    def _approval_window(self) -> tuple | None:
        """approval window（授权窗口）：停止、关键词回归或会话旋转后身份立即失效。"""
        controller = self.controller
        if (controller is None or not self.state.listening or self.state.input_owner != "asr"
                or self.quiet_policy.passive()):
            return None
        return (self.conversation.conversation_id, id(getattr(controller, "episode", None)),
                getattr(controller, "_activation_generation", 0),
                getattr(self, "_approval_listen_generation", 0), self.device_registry.generation)

    @staticmethod
    def _approval_heard_text(entry: dict) -> str:
        delivery = entry.get("delivery") or {}
        return str(delivery.get("heard_text") or (entry.get("text") if delivery.get("status") == "full" else "") or "")

    def _approval_batch_delivered(self, batch: ApprovalBatch) -> bool:
        question = " ".join(batch.question.split())
        for entry in reversed(self.history.conversation.entries):
            if int(entry["seq"]) <= batch.history_watermark:
                break
            if entry.get("kind") == "assistant_speech" and question in " ".join(self._approval_heard_text(entry).split()):
                return True
        return False

    def _approval_evidence(self, batch: ApprovalBatch, turn_id: str) -> VoiceApprovalEvidence | None:
        """按原用户发言编号读取证据，允许判定期间收到其他用户输入。"""
        if batch.window != self._approval_window() or not turn_id:
            return None
        episode = getattr(self.controller, "episode", None)
        current = getattr(episode, "inputs", {}).get(turn_id, {})
        text = str(current.get("refined_text") or current.get("text") or "").strip()
        if not current.get("final") or not text:
            return None
        entries = self.history.conversation.entries
        reply_seq = next((int(item["seq"]) for item in entries
                          if item.get("kind") == "user_turn" and item.get("turn_id") == turn_id), 0)
        if reply_seq <= batch.history_watermark:
            return None
        question = " ".join(batch.question.split())
        intervening = []
        for item in reversed(entries):
            seq = int(item["seq"])
            if seq >= reply_seq:
                continue
            if seq <= batch.history_watermark:
                break
            if item.get("kind") == "assistant_speech" and item.get("turn_id") != turn_id:
                heard = self._approval_heard_text(item)
                if question in " ".join(heard.split()):
                    return VoiceApprovalEvidence(reply_seq, text, seq, tuple(reversed(intervening[:8])))
                if heard:
                    intervening.append(("assistant", heard[:600]))
            elif item.get("kind") == "user_turn":
                intervening.append(("user", str(item.get("text") or "")[:600]))
        return None

    def _queue_voice_approval(self) -> bool:
        episode = getattr(self.controller, "episode", None)
        if episode is None or episode.closed or episode.input_scope_closed or self._approval_window() is None:
            return False
        episode._wake("APPROVAL_PENDING")
        return True

    def configure_dsh_approvals(self) -> None:
        session = self.shadow_session
        if not isinstance(session, DshShadowAgentSession):
            return
        preferences = self.product_settings.settings_only().get("approvals", {}) if self.product_settings is not None else {}
        session.approvals.window_provider = self._approval_window
        session.approvals.history_watermark = lambda: int(self.history.conversation.entries[-1]["seq"]) if self.history.conversation.entries else 0
        session.approvals.delivered_provider = self._approval_batch_delivered
        session.approvals.evidence_provider = self._approval_evidence
        session.approval_sink = self._queue_voice_approval
        session.approvals.configure(preferences.get("voice_confirmation_enabled") is True,
                                    preferences.get("continuous_enabled") is True)
        if self.controller is not None:
            self.controller.approval_scope_changed = self._approval_scope_changed
            registry = getattr(self.controller, "registry", None)
            if registry is not None:
                registry.approval_context = session.approvals.voice_context
                registry.approval_resolver = session.submit_voice_approvals

    async def _approval_scope_changed(self) -> None:
        session = self.shadow_session
        if not isinstance(session, DshShadowAgentSession):
            return
        window = self._approval_window()
        if window == getattr(session, "_observed_approval_window", None):
            return
        session._observed_approval_window = window
        session.approvals.prompt_scheduled = False
        session.approvals.continuous_active  # 读取权威边界并立即撤销过期窗口。
        await session.notify_voice_approval()
        await self.publish_shadow_product()

    async def set_shadow_context_gate_enabled(self, enabled: bool) -> bool:
        """Apply the experimental timing gate without restarting the session."""
        value = bool(enabled)
        previous = self.config.shadow_agent.experimental_context_gate_enabled
        self.config = replace(
            self.config,
            shadow_agent=replace(
                self.config.shadow_agent,
                experimental_context_gate_enabled=value,
            ),
        )
        try:
            if self.shadow_session is not None:
                self.shadow_session.set_context_gate_enabled(value)
                if not value and isinstance(self.shadow_session, DshShadowAgentSession):
                    await self.shadow_session.flush_context_gate()
        except Exception:
            self.config = replace(self.config, shadow_agent=replace(
                self.config.shadow_agent, experimental_context_gate_enabled=previous))
            if self.shadow_session is not None:
                self.shadow_session.set_context_gate_enabled(previous)
            raise
        return value

    async def set_speaker_settings(self, settings: Mapping[str, Any], *, restoring: bool = False) -> dict[str, Any]:
        """即时应用声纹设置；restoring（恢复可信旧快照）仅用于运行失败回滚。"""
        previous_speaker = self.config.speaker
        previous_mode = self.config.speaker.mode
        previous_owner_only = self.config.speaker.owner_only_barge_in
        mode = str(settings.get("mode") or "off")
        owner_only = bool(settings.get("owner_only_barge_in", self.config.speaker.owner_only_barge_in))
        confirm = float(settings.get("confirm_threshold", self.config.speaker.confirm_threshold))
        continuity = float(settings.get("continuity_threshold", self.config.speaker.continuity_threshold))
        relaxation = float(settings.get("continuity_relaxation", min(0.20, max(0.0, confirm - continuity))))
        from ..speaker.settings import validate_controls, validate_tuning
        tuning = validate_tuning({**vars(self.config.speaker), **settings})
        controls = {**tuning, "confirm_threshold": confirm, "continuity_relaxation": relaxation}
        # 同值应用可能来自旧保存设置；保留历史运行值，新编辑必须满足四项规则。
        if not restoring and any(controls[key] != getattr(previous_speaker, key) for key in
               ("confirm_threshold", "continuity_relaxation", "intra_turn_relaxation", "session_weight")):
            validate_controls(controls, check_weight=tuning["session_weight"] != previous_speaker.session_weight)
        next_speaker = replace(
            self.config.speaker,
            mode=mode,
            owner_only_barge_in=owner_only,
            confirm_threshold=confirm,
            continuity_threshold=continuity,
            continuity_relaxation=relaxation,
            **tuning,
        )
        if mode == "filter" and previous_mode != "filter" and not self.speaker_profile.available:
            raise ValueError("未注册声纹前不能启用筛选模式")
        if mode == "filter" and self.speaker_profile.available:
            if not await self.ensure_speaker_worker():
                raise ValueError("Speaker Worker 不可用，暂时不能启用筛选模式")
        elif owner_only and self.speaker_profile.available:
            # The API checks prerequisites when enabling.  A profile removed
            # later leaves the selected toggle intact but ineffective.
            await self.ensure_speaker_worker()
        self.config = replace(self.config, speaker=next_speaker)
        if self.speaker_router is not None:
            self.speaker_router.configure(
                confirm_threshold=confirm,
                continuity_threshold=next_speaker.continuity_threshold,
            )
        if self.controller is not None:
            self.controller.speaker_mode = mode if self.speaker_profile.available else "observe" if mode != "off" else "off"
            self.controller.owner_only_barge_in = owner_only and self.speaker_profile.available
            if previous_mode != mode:
                self.controller._speaker_snapshot = None
                self.controller._speaker_snapshot_turn_id = None
                self.controller._speaker_snapshot_generation = None
                self.controller._speaker_snapshot_barge_id = None
            if mode == "off":
                self.state.current.pop("speaker_rolling", None)
                self.state.current.pop("speaker_decision", None)
            if previous_owner_only != owner_only:
                self.controller.barge_in_gate.reset()
                self.controller._clear_owner_barge_candidate()
                self.controller._owner_barge_expired = False
            if next_speaker != previous_speaker:
                self.controller._speaker_snapshot = None
                self.controller._speaker_snapshot_barge_id = None
                self.controller._clear_owner_barge_candidate()
            # ``ensure_speaker_worker`` may have replaced a degraded/stale
            # client while preparing filter mode. Always refresh the
            # controller reference for every enabled mode; otherwise a
            # reconnect can leave the controller holding the old ``None`` or
            # disconnected client even though the runtime is READY.
            if mode != "off" or owner_only:
                self.controller.speaker_client = self.speaker
        if mode == "off" and not owner_only:
            if self.speaker is not None:
                await self.speaker.close()
            self.speaker = None
            await self._stop_managed_speaker_worker()
            await asyncio.to_thread(self._release_speaker_engine)
            self.state.set_service("speaker", "DISABLED")
            # 主动关闭即结束本次声纹故障；日志保留诊断，设置页不再展示已停用进程的旧错误。
            self.startup_errors = [item for item in self.startup_errors if not str(item).startswith("speaker:")]
            if self.controller is not None:
                self.controller.speaker_client = None
        elif self.speaker is None and (mode == "observe" or self.speaker_profile.available):
            # Observation runs real embeddings before owner enrollment; only
            # owner admission and owner-only interruption require a profile.
            await self._initialize_speaker()
            if self.controller is not None:
                self.controller.speaker_client = self.speaker
        if self.controller is not None:
            if hasattr(self.controller, "speaker_policy"):
                self.controller.speaker_policy.tune(next_speaker)
            self.controller.speaker_config = next_speaker
            self.controller.configure_speaker_runtime()
        speaker_audit("runtime_settings_applied（运行参数回执）", effective=parameter_snapshot(next_speaker),
                      settings_revision=getattr(getattr(self.controller, "speaker_policy", None), "settings_revision", None),
                      effects=parameter_effects())
        await self.bus.publish(self.snapshot())
        status = self.speaker_status()
        return {
            "mode": mode,
            "confirm_threshold": confirm,
            "continuity_threshold": next_speaker.continuity_threshold,
            "continuity_relaxation": relaxation,
            "intra_turn_relaxation": next_speaker.intra_turn_relaxation,
            "intra_turn_threshold": next_speaker.intra_turn_threshold,
            "owner_only_barge_in": owner_only,
            "settings_revision": getattr(getattr(self.controller, "speaker_policy", None), "settings_revision", None),
            "parameter_effects": parameter_effects(),
            "owner_only_barge_in_selected": status["owner_only_barge_in_selected"],
            "owner_only_barge_in_ready": status["owner_only_barge_in_ready"],  # 配置及组件就绪。
            "owner_only_barge_in_effective": status["owner_only_barge_in_effective"],
            "owner_only_barge_in_reason": status["owner_only_barge_in_reason"],
        }

    async def publish_voice_event(self, payload: dict[str, Any]) -> str:
        """Accept an ordinary DSH event without a Voice-initiated activation."""
        source = str(payload.get("source_session_id") or "")
        event_id = str(payload.get("event_id") or "")
        message = payload.get("text")
        if not event_id or not isinstance(message, str) or not message.strip():
            return "conflict"
        extra = payload.get("payload")
        if extra is not None and not isinstance(extra, dict):
            return "conflict"
        voice_event = DurableVoiceEvent(
            event_id=event_id,
            text=message,
            source_session_id=source,
            payload=dict(extra or {}),
        )
        async with self._session_lock:
            # 在清除或重置结束后重新核对，阻止等待锁的旧 DSH（后台代理）事件进入新会话。
            current = getattr(self.shadow_session, "dsh_session_id", "")
            if source.startswith("voice-shadow-") and source != current:
                return "stale"
            if source.startswith("voice-shadow-") and (
                payload.get("voice_session_id") != getattr(self.shadow_session, "voice_session_id", "")
                or payload.get("epoch") != getattr(self.shadow_session, "epoch", None)
                or type(payload.get("epoch")) is not int
            ):
                return "stale"
            code = await self._voice_mailbox.publish(voice_event)
            if code == "accepted":
                self.continuity.user_started()
                await self._deliver_voice_mailbox()
            return code

    async def _deliver_voice_mailbox(self) -> None:
        controller = self.controller
        if controller is None or not self.state.listening or controller.episode.closed:
            return
        for item in await self._voice_mailbox.pending():
            await controller.accept_durable_voice_event(item)
            await self._voice_mailbox.acknowledge(item.event_id)

    async def _on_shadow_events(self, events: list[ShadowEvent]) -> None:
        # 停止输入后影子继续运行；普通信息和持久语义等待下一次开始，临时进度不跨停止边界。
        if (
            isinstance(getattr(self, "shadow_session", None), DshShadowAgentSession)
            and any(item.kind != "failed" for item in events)
        ):
            self.state.set_service("shadow_agent", "READY")
        if self._shadow_debug_sinks:
            await asyncio.gather(
                *(sink(events) for sink in tuple(self._shadow_debug_sinks.values())),
                return_exceptions=True,
            )
        self.shadow_product.update_events(events)
        await self.publish_shadow_product()
        model_events = [
            item for item in events
            if item.kind in {"progress", "information", "input_required", "result", "no_action", "failed"}
        ]
        if not model_events:
            return
        controller = self.controller
        if controller is None or not self.state.listening or controller.episode.closed:
            for item in model_events:
                if item.kind != "progress" or item.source == "observer":
                    self._shadow_pending.publish(item)
            return
        await controller.accept_shadow_events(model_events)

    def _on_shadow_tool_status(self, name: str, status: str, reason: str) -> None:
        if name == "web_search" and "web_search" in self.state.services:
            self.state.set_service("web_search", status)
            if status != "READY":
                logger.warning("shadow web search status=%s reason=%s", status, str(reason)[:200])

    def _on_shadow_metric(self, name: str, payload: dict[str, Any]) -> None:
        logger.info(
            "shadow.metric name=%s payload=%s",
            name,
            {key: value for key, value in payload.items() if key not in {"text", "content"}},
        )

    def debug_shadow_wake(self, connection_id: str, *, event_sink) -> dict[str, Any]:
        if not self.config.shadow_agent.debug_websocket_enabled:
            raise ValueError("SHADOW_DEBUG_DISABLED")
        if self.shadow_session is None or not self.shadow_session.available:
            raise ValueError("SHADOW_UNAVAILABLE")
        self._shadow_debug_sinks[connection_id] = event_sink
        result = self.shadow_session.wake()
        return {"result": result, "shadow": self.shadow_session.snapshot()}

    async def close_shadow_debug(self, connection_id: str) -> None:
        self._shadow_debug_sinks.pop(connection_id, None)

    # _CAPABILITY_ROWS（能力行定义）：id（标识）、label（名称）与 phase（阶段说明）。
    _CAPABILITY_ROWS = (
        ("audio", "音频设备", "音频采集与输入处理"),
        ("asr", "ASR（语音识别）", "识别工作进程连接"),
        ("llm", "LLM（大语言模型）", "主模型客户端"),
        ("tts", "TTS（语音合成）", "语音合成路由与播放器"),
        ("kws", "KWS（关键词唤醒）", "关键词唤醒"),
        ("speaker", "声纹工作进程", "声纹工作进程"),
    )
    # _CAPABILITY_RECOVERY（能力恢复方法）：只重建一个能力，不重启语音服务进程。
    _CAPABILITY_RECOVERY = {
        "audio": "_initialize_audio", "asr": "_initialize_asr", "llm": "_initialize_llm",
        "tts": "_retry_tts", "kws": "_initialize_kws", "speaker": "_initialize_speaker",
    }
    # _CAPABILITY_ERROR_ALIASES（错误归属别名）：子环节失败记录在自己的键上，但归属同一能力。
    _CAPABILITY_ERROR_ALIASES = {"audio": ("audio", "audio_processing"), "asr": ("asr", "vad")}

    def _capability_error(self, capability: str) -> str:
        for name in self._CAPABILITY_ERROR_ALIASES.get(capability, (capability,)):
            message = self._service_errors.get(name)
            if message:
                return message
        return ""

    def capability_rows(self) -> list[dict[str, Any]]:
        """capability_rows（分能力状态）：宿主与界面据此显示“启动中/不可用”并单独恢复。"""
        rows: list[dict[str, Any]] = []
        for capability, label, phase in self._CAPABILITY_ROWS:
            disabled = ((capability == "kws" and not self.config.wake.enabled)
                        or (capability == "speaker" and self.config.speaker.mode == "off"
                            and not self.config.speaker.owner_only_barge_in))
            if disabled:
                rows.append({"id": capability, "label": label, "state": "DISABLED", "blocking": False,
                             "phase": "按配置停用", "error": "", "retry": None})
                continue
            status = self.state.services.get(capability, "OFFLINE")
            ready = status in SERVICE_READY_STATES
            rows.append({
                "id": capability, "label": label, "state": status,
                "blocking": capability in BLOCKING_SERVICES, "phase": phase,
                "error": "" if ready else self._capability_error(capability),
                "retry": capability if not ready and status in (SERVICE_LOADING_STATES | {"ERROR", "OFFLINE"}) else None,
            })
        return rows

    async def retry_capability(self, capability: str) -> dict[str, Any]:
        """retry_capability（能力级恢复）：只重建一个能力，不重启语音服务进程。"""
        name = str(capability or "")
        method = self._CAPABILITY_RECOVERY.get(name)
        if method is None:
            return {"ok": False, "message": "未知组件能力。"}
        if getattr(self, "_application_stopping", False):
            return {"ok": False, "message": "应用正在退出，不能恢复组件。"}
        if self.application_initializing:
            return {"ok": False, "message": "组件仍在加载，请等待本轮启动结束后再恢复。"}
        async with self._session_lock:
            logger.info("capability.retry_started capability=%s", name)
            self._clear_service_error(name)
            self.state.set_service(name, "STARTING")
            await self.bus.publish(self.snapshot())
            try:
                result = getattr(self, method)()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                logger.exception("capability.retry_failed capability=%s", name)
                self._record_error(name, f"恢复失败：{type(exc).__name__}: {exc}")
                await self.bus.publish(self.snapshot())
                return {"ok": False, "message": f"组件恢复失败：{type(exc).__name__}"}
            ready = self.state.services.get(name) in SERVICE_READY_STATES
            if ready:
                self._clear_service_error(name)
            await self.bus.publish(self.snapshot())
            logger.info("capability.retry_finished capability=%s ready=%s", name, ready)
            message = "" if ready else "组件仍未就绪，请查看组件日志。"
        if (self._listen_resume_requested and not self.state.listening
                and self.state.can_start_reason is None):
            # 用户在加载期间点过开始：能力恢复完成后自动开始监听（与 TTS 切换的挂起意图同构）。
            self._listen_resume_requested = None
            await self.start_listening()
        return {"ok": ready, "message": message}

    def health_payload(self) -> dict[str, Any]:
        gateway_socket = getattr(self, "_device_gateway_listener_socket", None)
        gateway_error = getattr(self, "_device_gateway_bind_error", None)
        payload = {
            "state": self.state.state.value,
            "listening": self.state.listening,
            "can_start": self.state.can_start,
            "can_start_reason": self.state.can_start_reason,
            "services": dict(self.state.services),
            "capabilities": self.capability_rows(),
            "startup_errors": list(self.startup_errors),
            "wake_enabled": self.config.wake.enabled,
            "wake_always_on": self.state.wake_always_on,
            "input_owner": self.state.input_owner,
            "wake_keyword": self.config.wake.keyword,
            "wake_keywords": list(self.config.wake.keywords),
            "runtime": dict(self.build_info),
            "device_gateway": self._device_gateway.status() if getattr(self, "_device_gateway", None) is not None else {
                "enabled": getattr(self, "_device_gateway_enabled", False) is True,
                "ready": gateway_socket is not None,
                "error": gateway_error,
            },  # device_gateway（共享设备网关请求、就绪与非敏感错误状态）。
            "kws": self.kws.diagnostics if self.kws is not None else {
                "running": False,
                "error": None,
                "submitted_frames": 0,
                "dropped_frames": 0,
                "detected_count": 0,
                "queue_depth": 0,
            },
        }
        if self.product_settings is not None:
            payload["product_settings"] = {
                "warnings": list(self.product_settings.warnings),
            }
        return payload

    async def _asr_compute_health(self) -> dict[str, Any]:
        """在独立连接查询识别模型，避免排在设备切换命令后面。"""
        probe = AsrWorkerClient(self.asr.url)
        probe.connection_log_level = logging.DEBUG
        try:
            await probe.connect()
            return await probe.health(timeout_s=2.0, allow_starting=True)
        finally:
            await probe.close()

    async def compute_status(self, *, refresh_capabilities: bool = False) -> dict[str, Any]:
        """读取设备能力、模型实际设备和工作进程常驻内存。"""
        from ..resources import process_resource_status, aggregate_resource_status
        from ..compute import model_hardware_status
        resource_rows = [process_resource_status()]
        missing_resource_roles = set()
        hardware = await asyncio.to_thread(hardware_status, refresh=True) if refresh_capabilities else await asyncio.to_thread(hardware_status)
        hardware = await asyncio.to_thread(model_hardware_status, hardware, self.config, verify=True)
        requests = self.config.compute.devices
        models: dict[str, dict[str, Any]] = {
            name: {
                "requested_device": requests.get(name, "cpu"),
                "device": None,
                "service": "UNKNOWN",
                "load_error": None,
                "runtime_error": None,  # runtime_error（运行故障）：与加载回退原因分开。
                "process_memory_rss_bytes": None,
                "gpu_available": bool(hardware["models"].get(name, {}).get("gpu_available")),
                "gpu_unavailable_reason": hardware["models"].get(name, {}).get("reason"),
            }
            for name in ("paraformer", "emotion", "voice_vad", "kws", "smart_turn", "campplus")
        }

        models["kws"].update(self._compute_models.get("kws", {}))
        models["voice_vad"].update(self._compute_models.get("voice_vad", {}))
        for name in ("kws", "voice_vad"):
            models[name]["resource_status"] = resource_rows[0]  # resource_status（同一统计进程快照）。
            models[name]["process_memory_rss_bytes"] = resource_rows[0]["rss_bytes"]
        models["kws"]["service"] = self.state.services.get("kws", models["kws"].get("service", "UNKNOWN"))
        hotwords = getattr(self, "hotwords", None)
        auxiliary = {"hotwords": {  # auxiliary（共享进程的辅助组件）。
            "service": "READY" if hotwords is not None and hotwords.bank.matchers else "DISABLED",
            "runtime": "音素词典与快速模糊匹配", "device": "cpu",
            "resource_status": resource_rows[0], "resource_footprint": getattr(hotwords, "resource_footprint", None),
        }}
        if self.asr is not None:
            try:
                status = await self._asr_compute_health()
                if isinstance(status.get("resource_status"), dict):
                    resource_rows.append(status["resource_status"])
                else:
                    missing_resource_roles.add("asr")
                punctuation = status.get("punctuation", {})
                if not isinstance(punctuation, Mapping):
                    punctuation = {}
                auxiliary["punctuation"] = {
                    "service": punctuation.get("status", "UNKNOWN"),
                    "runtime": "PyTorch（实时标点）", "device": punctuation.get("device"),
                    "resource_status": status.get("resource_status"),
                    "resource_footprint": punctuation.get("resource_footprint"),
                    "load_error": punctuation.get("load_error") or punctuation.get("last_error"),
                }
                offline = status.get("offline", {})
                if isinstance(offline.get("resource_status"), dict):
                    resource_rows.append(offline["resource_status"])
                auxiliary["dual_pass"] = {"service": offline.get("status", "DISABLED"),
                    "runtime": "PyTorch（双路离线识别）", "device": offline.get("device"),
                    "resource_status": offline.get("resource_status") or status.get("resource_status"),
                    "resource_footprint": offline.get("resource_footprint"), "load_error": offline.get("error"),
                    "model_loaded": offline.get("model_loaded"), "model_warmed": offline.get("model_warmed")}
                models["paraformer"].update({
                    "resource_status": status.get("resource_status"),
                    "runtime": status.get("runtime"),
                    "device": status.get("device"),
                    "requested_device": status.get("requested_device", requests.get("paraformer", "auto")),
                    "service": status.get("status", "READY"),
                    "load_error": status.get("load_error"),
                    "model_loaded": status.get("model_loaded"),
                    "model_warmed": status.get("model_warmed"),
                    "resource_footprint": status.get("resource_footprint"),
                    "process_memory_rss_bytes": status.get("process_memory_rss_bytes"),
                })
            except Exception as exc:
                missing_resource_roles.add("asr")
                models["paraformer"].update({
                    "service": "ERROR",
                    "load_error": str(exc)[:300],
                })
        else:
            models["paraformer"]["service"] = self.state.services.get("asr", "DISABLED")

        try:
            analysis = await AnalysisClient(self.config.smart_turn.analysis_url).health()
            acoustic = analysis.get("acoustic", {})
            if isinstance(acoustic.get("resource_status"), dict):
                resource_rows.append(acoustic["resource_status"])
            auxiliary["acoustic_events"] = {"service": acoustic.get("status", "DISABLED"),
                "runtime": acoustic.get("runtime"), "device": "cpu", "resource_status": acoustic.get("resource_status"),
                "resource_footprint": acoustic.get("resource_footprint"), "load_error": acoustic.get("error")}
            for lane_name, model_name in (("emotion", "emotion"), ("endpoint", "smart_turn")):
                lane = analysis.get(lane_name, {})
                if isinstance(lane, dict):
                    if isinstance(lane.get("resource_status"), dict):
                        resource_rows.append(lane["resource_status"])
                    elif lane.get("status") != "DISABLED":
                        missing_resource_roles.add("analysis")
                    models[model_name].update({
                        "resource_status": lane.get("resource_status"),
                        "resource_footprint": lane.get("resource_footprint"),
                        "runtime": lane.get("runtime"),
                        "device": lane.get("device"),
                        "requested_device": lane.get("requested_device", requests.get(model_name, "cpu")),
                        "service": lane.get("status", "UNKNOWN"),
                        "load_error": lane.get("load_error") or lane.get("error"),
                        "model_loaded": lane.get("model_loaded"),
                        "model_warmed": lane.get("model_warmed"),
                        "process_memory_rss_bytes": lane.get("process_memory_rss_bytes"),
                    })
                    if model_name == "emotion":
                        models[model_name]["internal_vad_device"] = lane.get("internal_vad_device")
        except Exception as exc:
            if self.config.smart_turn.smart_turn or self.config.audio_enhancements.emotion:
                missing_resource_roles.add("analysis")
            for name in ("emotion", "smart_turn"):
                models[name].update({"service": "UNAVAILABLE", "load_error": str(exc)[:300]})

        if self.speaker is not None and self.speaker.connected:
            try:
                status = await self.speaker.health(timeout_s=2.0)
                speaker_runtime = self.speaker_status()
                if isinstance(status.get("resource_status"), dict):
                    resource_rows.append(status["resource_status"])
                else:
                    missing_resource_roles.add("speaker")
                models["campplus"].update({
                    "resource_status": status.get("resource_status"),
                    "runtime": status.get("runtime"),
                    "device": status.get("device"),
                    "requested_device": status.get("requested_device", requests.get("campplus", "cpu")),
                    "service": "ERROR" if speaker_runtime["service"] == "DEGRADED" else speaker_runtime["service"],
                    "load_error": status.get("load_error"),
                    "model_loaded": status.get("model_loaded"),
                    "model_warmed": bool(getattr(self, "_speaker_warmed", False)),
                    "runtime_error": speaker_runtime["last_error"] if speaker_runtime["service"] == "DEGRADED" else None,
                    "process_memory_rss_bytes": status.get("process_memory_rss_bytes"),
                })
            except Exception as exc:
                missing_resource_roles.add("speaker")
                models["campplus"].update({"service": "ERROR", "runtime_error": str(exc)[:300] or f"声纹健康检查失败：{type(exc).__name__}"})
        else:
            speaker_runtime = self.speaker_status()
            models["campplus"].update({
                "service": "ERROR" if speaker_runtime["service"] == "DEGRADED" else speaker_runtime["service"],
                "runtime_error": speaker_runtime["last_error"] if speaker_runtime["service"] == "DEGRADED" else None,
            })

        for name, status in models.items():
            running_on_cuda = (str(status.get("device") or "").lower().startswith("cuda")
                               and status.get("service") == "READY"
                               and status.get("model_loaded") is True)
            capability = hardware["models"].get(name, {})
            status["gpu_available"] = bool(capability.get("gpu_available") or running_on_cuda)
            status["gpu_unavailable_reason"] = None if running_on_cuda else capability.get("reason")
        return {"hardware": hardware, "models": models, "auxiliary": auxiliary,
                "resource_status": aggregate_resource_status(resource_rows, missing_roles=missing_resource_roles)}  # resource_status（资源状态）。



from .http_api import create_app
