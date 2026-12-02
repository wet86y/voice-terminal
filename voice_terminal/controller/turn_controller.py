from __future__ import annotations

import asyncio
import inspect
from collections import deque
from collections.abc import Callable, Sequence
from typing import Any

from ..asr.client import AsrWorkerClient
from ..devices.contracts import CapturePort, PlaybackPort, ProcessingPort
from ..audio.player import PlaybackSnapshot
from ..core.event_bus import EventBus
from ..core.events import VoiceEvent, event
from ..core.state import RuntimeState, TerminalState
from ..core.turn import InputManager
from ..kws.service import KwsWorker
from ..providers.deepseek import DeepSeekClient
from ..providers.minimax_tts import MiniMaxTtsClient
from ..vad.barge_in import BargeInGate
from ..vad.detector import FsmnVadDetector
from .turn_workspace import AudioProcessingIdentity


class InputController:
    """V0.6 shared device/input lifecycle, without an answer pipeline."""

    def __init__(self, *, state: RuntimeState, bus: EventBus, history: Any,
                 capture: CapturePort | None, kws: KwsWorker | None,
                 vad: FsmnVadDetector | None, asr: AsrWorkerClient | None,
                 llm: DeepSeekClient | None, tts: MiniMaxTtsClient | None,
                 player: PlaybackPort | None, wake_enabled: bool, wake_keyword: str,
                 wake_preroll_ms: int, vad_min_speech_ms: int,
                 vad_end_silence_ms: int, max_turn_ms: int, bridge_min_chars: int,
                 bridge_max_chars: int, bridge_max_wait_ms: int, bridge_breaks: str,
                 wake_always_on: bool = False,
                 wake_keywords: Sequence[str] | None = None,
                 audio_processor: ProcessingPort | None = None,
                 aec_failure_policy: str = "pause_recover",
                 barge_in_gate: BargeInGate | None = None,
                 listening_start_allowed: Callable[[], bool] | None = None) -> None:
        self.state, self.bus, self.history = state, bus, history
        self.capture, self.kws, self.vad, self.asr = capture, kws, vad, asr
        self.llm, self.tts, self.player = llm, tts, player
        self.audio_processor = audio_processor
        self.aec_failure_policy = aec_failure_policy
        self.barge_in_gate = barge_in_gate or BargeInGate(enabled=True)
        self.listening_start_allowed = listening_start_allowed  # listening_start_allowed（实际打开麦克风前的许可核验）。
        self.wake_enabled, self.wake_keyword, self.wake_preroll_ms = wake_enabled, wake_keyword, wake_preroll_ms
        # Every configured spelling is stripped from a transcript; ``wake_keyword``
        # stays the primary phrase for older fixtures and display.
        self.wake_keywords = tuple(wake_keywords or (wake_keyword,))
        # Product semantics are intentionally single-switch: if KWS is
        # enabled, the microphone starts in KWS standby and only transfers to
        # ASR after a wake hit.  Keep the constructor argument for old
        # fixtures/callers, but do not let it create a second product mode.
        self.wake_always_on = bool(wake_enabled)
        self.state.wake_always_on = self.wake_always_on
        self.state.input_owner = "none"
        self.vad_min_speech_ms, self.vad_end_silence_ms, self.max_turn_ms = vad_min_speech_ms, vad_end_silence_ms, max_turn_ms
        self.bridge_options = {"min_chars": bridge_min_chars, "max_chars": bridge_max_chars,
                               "max_wait_ms": bridge_max_wait_ms, "preferred_breaks": bridge_breaks}
        self.inputs = InputManager()
        self.turns = self.inputs  # internal implementation alias; wire identity is input_id.
        self._listen_task: asyncio.Task | None = None
        self._completion_task: asyncio.Task | None = None
        self._turn_cancel: asyncio.Event | None = None
        self._active_input = False
        self._closed = False
        self._last_playback_stop_unknown = False  # _last_playback_stop_unknown（最近一次设备停止是否未确认）。
        self._remote_audio_processing = None  # _remote_audio_processing（当前远端帧的设备前处理快照）。
        self._remote_audio_processing_identity: AudioProcessingIdentity | None = None  # _remote_audio_processing_identity（当前连接/执行器/交互/媒体流身份）。
        self._remote_audio_reverse_generation: int | None = None  # _remote_audio_reverse_generation（当前帧序列绑定的反向参考代次）。
        self._remote_audio_max_interaction_generation: int | None = None  # _remote_audio_max_interaction_generation（拒绝迟到旧租约）。
        self._remote_audio_retired_identities: deque[AudioProcessingIdentity] = deque(maxlen=32)  # _remote_audio_retired_identities（有界旧媒体流墓碑）。
        self._loop: asyncio.AbstractEventLoop | None = None
        if self.asr is not None:
            self.asr.on_result = self._on_asr_result
        if self.player is not None:
            self.player.on_playback_started = self._on_playback_started

    async def _publish(self, value: VoiceEvent) -> None:
        await self.bus.publish(value)

    async def _state_event(self, state: TerminalState, *, listening: bool | None = None,
                           turn_id: str | None = None) -> None:
        self.state.set_state(state, listening=listening)
        approval_scope_changed = getattr(self, "approval_scope_changed", None)
        if approval_scope_changed is not None:
            await approval_scope_changed()
        await self._publish(event("session.state", turn_id, state=state.value,
                                  listening=self.state.listening, can_start=self.state.can_start,
                                  audio_generation=self.state.audio_generation))
        snapshot = self.state.snapshot()
        snapshot["recent_inputs"] = [record.to_payload() for record in self.history.records]
        await self._publish(VoiceEvent(type="runtime.snapshot", turn_id=None, payload=snapshot))

    async def initialize(self) -> None:
        self._loop = asyncio.get_running_loop()
        if self.capture is not None and self.state.services.get("audio") != "ERROR":
            self.state.set_service("audio", "READY")
        if self.state.services.get("kws") != "ERROR":
            self.state.set_service("kws", "READY" if self.wake_enabled and self.kws is not None else "DISABLED")
        if self.llm is not None and self.state.services.get("llm") != "ERROR":
            self.state.set_service("llm", "READY")
        if self.tts is not None and self.state.services.get("tts") != "ERROR":
            self.state.set_service("tts", "READY")
        self.state.set_state(TerminalState.IDLE, listening=False)
        snapshot = self.state.snapshot()
        snapshot["recent_inputs"] = [record.to_payload() for record in self.history.records]
        await self._publish(VoiceEvent(type="runtime.snapshot", turn_id=None, payload=snapshot))

    async def start_listening(self) -> None:
        if self.state.listening:
            return
        # 手动激活先连接并检查 ASR（语音识别）；错误时不打开麦克风。
        if self.asr is not None:
            try:
                if not self.asr.connected:
                    await self.asr.connect()
                health = getattr(self.asr, "health", None)
                if callable(health):
                    await health()
                self.state.set_service("asr", "READY")
            except Exception as exc:
                self.state.set_service("asr", "ERROR")
                await self._error("ASR_WORKER_NOT_READY", str(exc), recoverable=True)
                return
        required = ("audio", "kws", "asr", "llm", "tts")
        missing = [name for name in required if self.state.services.get(name) not in {"READY", "RUNNING", "STREAMING", "CONNECTED"}
                   and not (name == "kws" and self.state.services.get(name) == "DISABLED")
                   ]
        if missing:
            await self._error("RUNTIME_NOT_READY", f"后端服务尚未就绪：{', '.join(missing)}", recoverable=True)
            return
        if self.capture is None or self.vad is None or self.asr is None:
            await self._error("RUNTIME_NOT_READY", "真实音频链路尚未初始化。", recoverable=False)
            return
        if self.wake_always_on and (
            self.kws is None or self.kws.error is not None or not self.kws.running
        ):
            self.state.set_service("kws", "ERROR")
            await self._error(
                "KWS_WORKER_FAILED",
                str(self.kws.error) if self.kws is not None else "KWS worker unavailable",
                recoverable=True,
            )
            return
        try:
            if not self.asr.connected:
                await self.asr.connect()
            # 预热和识别健康检查会让出执行权；维护租约或用户停止可能在等待期间到达。
            # 独立采集进程启动让出执行权，打开前后都读取既有监听许可。
            allowed = getattr(self, "listening_start_allowed", None)
            if allowed is not None and not allowed():
                return
            self._clear_remote_audio_processing()
            grant = getattr(self, "_grant_asr_stream", None)
            if callable(grant):
                grant()
            await self.capture.start()
            if getattr(self, "_closed", False) or (allowed is not None and not allowed()):
                revoke = getattr(self, "_revoke_asr_stream", None)
                if callable(revoke):
                    revoke()
                await self.capture.stop()
                return
            if self.audio_processor is not None:
                self.audio_processor.reset()
            self.vad.reset()
            self.state.set_service("audio", "RUNNING")
            self.state.input_owner = "asr"
            refresh = getattr(getattr(self, "output", None), "refresh_speech_controls", None)
            if callable(refresh):
                refresh("listening_started", reset=False)
            self.state.set_service("kws", "READY" if self.wake_enabled else "DISABLED")
            self.state.set_service("asr", "RUNNING")
            self._listen_task = asyncio.create_task(self._listen_loop(), name="voice-input-loop")
            await self._state_event(TerminalState.IDLE, listening=True)
        except Exception as exc:
            self.state.set_service("audio", "ERROR")
            self.state.set_service("asr", "ERROR")
            await self._error("SESSION_START_FAILED", str(exc), recoverable=True)

    async def stop_listening(self) -> None:
        self.state.listening = False
        self.state.input_owner = "none"
        self._clear_remote_audio_processing()
        if self._listen_task is not None:
            self._listen_task.cancel()
            await asyncio.gather(self._listen_task, return_exceptions=True)
            self._listen_task = None
        stop_speaker = getattr(self, "_stop_speaker_sensor", None)
        if callable(stop_speaker):
            await stop_speaker()
        await self._cancel_turn(reason="stopped")
        if self.capture is not None:
            await self.capture.stop()
        if self.audio_processor is not None:
            self.audio_processor.reset()
        if self.asr is not None:
            await self.asr.close()
        self.state.set_service("audio", "READY" if self.capture is not None else "ERROR")
        self.state.set_service("kws", "READY" if self.wake_enabled and self.kws is not None else "DISABLED")
        self.state.set_service("asr", "READY" if self.asr is not None and self.vad is not None else "ERROR")
        await self._state_event(TerminalState.IDLE, listening=False)

    async def close(self) -> None:
        self._closed = True
        await self.stop_listening()
        if self.player is not None:
            self.player.stop()

    def _process_audio(
        self,
        chunk: bytes,
        *,
        audio_processing=None,
        processing_identity: AudioProcessingIdentity | None = None,
        adc_at: float | None = None,
    ) -> bytes:
        """_process_audio（处理采集帧）：远端 PCM 已处理，保留其帧级健康证据并跳过本机 AEC。"""
        if processing_identity is not None:
            self._accept_remote_audio_processing(audio_processing, processing_identity)
            return chunk
        self._clear_remote_audio_processing()
        if self.audio_processor is None:
            return chunk
        processed = (self.audio_processor.process(chunk, adc_at=adc_at) if adc_at is not None
                     else self.audio_processor.process(chunk))
        if self.audio_processor.enabled:
            self.state.current["audio_processing_status"] = self.audio_processor.status
            self.state.current["audio_processing_error"] = self.audio_processor.error or ""
        return processed

    def _accept_remote_audio_processing(self, status, identity: AudioProcessingIdentity) -> None:
        """_accept_remote_audio_processing（登记远端状态）：租约或反向代次变化时丢弃旧参考。"""
        interaction_generation = identity[3]
        previous_interaction_generation = getattr(self, "_remote_audio_max_interaction_generation", None)
        if (previous_interaction_generation is not None
                and interaction_generation < previous_interaction_generation):
            raise ValueError("远端音频处理状态属于已撤销的交互代次。")
        retired_identities = getattr(self, "_remote_audio_retired_identities", None)
        if retired_identities is None:
            retired_identities = self._remote_audio_retired_identities = deque(maxlen=32)
        if identity in retired_identities:
            raise ValueError("远端音频处理状态属于已关闭的媒体流。")
        if getattr(self, "_remote_audio_processing_identity", None) != identity:
            previous = getattr(self, "_remote_audio_processing_identity", None)
            if (previous is not None and interaction_generation == previous[3]
                    and identity[:4] != previous[:4]):
                raise ValueError("远端设备租约身份变化但交互代次没有递增。")
            if previous is not None:
                retired_identities.append(previous)
            self._remote_audio_processing = None
            self._remote_audio_reverse_generation = None
            self._remote_audio_processing_identity = identity
        self._remote_audio_max_interaction_generation = max(
            interaction_generation,
            previous_interaction_generation or interaction_generation,
        )

        from ..audio.processing_status import AudioProcessingStatus
        if status is None:
            status = AudioProcessingStatus.unavailable()
        previous_reverse_generation = getattr(self, "_remote_audio_reverse_generation", None)
        if (previous_reverse_generation is not None
                and status.reverse_generation < previous_reverse_generation):
            raise ValueError("远端音频处理状态引用了迟到的播放参考代次。")
        if (previous_reverse_generation is not None
                and status.reverse_generation != previous_reverse_generation):
            # A fresh reverse generation invalidates every cached decision from
            # the previous playback reference, even when the lease is stable.
            self._remote_audio_processing = None
        self._remote_audio_reverse_generation = status.reverse_generation
        self._remote_audio_processing = status
        self.state.current["audio_processing_status"] = status.state.upper()
        self.state.current["audio_processing_error"] = status.error or ""

    def _clear_remote_audio_processing(self) -> None:
        """_clear_remote_audio_processing（清除设备参考）：切回本机或停听时不复用远端健康状态。"""
        identity = getattr(self, "_remote_audio_processing_identity", None)
        if identity is not None:
            retired = getattr(self, "_remote_audio_retired_identities", None)
            if retired is None:
                retired = self._remote_audio_retired_identities = deque(maxlen=32)
            retired.append(identity)
        self._remote_audio_processing = None
        self._remote_audio_processing_identity = None
        self._remote_audio_reverse_generation = None

    async def _stop_playback_snapshot(self, key: str | None = None) -> PlaybackSnapshot | None:
        self._last_playback_stop_unknown = False
        if self.player is None:
            return None
        stop = getattr(self.player, "stop_and_snapshot_confirmed", None)
        if callable(stop):
            try:
                return await stop(key)
            except Exception:
                self._last_playback_stop_unknown = True
                return None
        stop = getattr(self.player, "stop_and_snapshot", None)
        if callable(stop):
            return stop(key)
        block = getattr(self.player, "block", None)
        if callable(block):
            block()
        return None

    async def _confirmed_stop_snapshot(self, key: str | None = None) -> PlaybackSnapshot | None:
        """Accept legacy synchronous test doubles while production awaits device receipts."""
        result = self._stop_playback_snapshot(key)
        return await result if inspect.isawaitable(result) else result

    @staticmethod
    def _add_playback_delivery_fields(delivery: dict[str, Any], snapshot: PlaybackSnapshot | None) -> dict[str, Any]:
        if snapshot is None:
            return delivery
        read = snapshot.get if isinstance(snapshot, dict) else lambda name, default=None: getattr(snapshot, name, default)
        output_estimated_ms = int(read("output_estimated_ms", 0) or 0)
        callback_played_ms = int(read("played_ms", 0) or 0)
        delivery.setdefault("played_ms", output_estimated_ms)
        delivery.setdefault("callback_played_ms", callback_played_ms)
        delivery.setdefault("output_tail_estimated_ms", max(0, callback_played_ms - output_estimated_ms))
        delivery.setdefault("playback_precision", read("precision", "unknown"))
        return delivery

    def _barge_in_protected_available(self) -> bool:
        if self.player is None or not bool(getattr(self.player, "running", False)):
            return True
        output_handle = getattr(getattr(self, "output", None), "handle", None)
        output_workspace = getattr(output_handle, "workspace", None)
        workspace = getattr(self, "workspace", None)
        # Input workspaces retire at ASR commit while their output continues.
        # The player's key includes the output generation; a bare input id
        # must never make an already-audible stream look "not started".
        key = (getattr(output_workspace, "playback_key", None)
               or getattr(workspace, "playback_key", None)
               or getattr(self.player, "_active_turn", None))
        started = getattr(self.player, "has_started", None)
        if key is not None and callable(started):
            try:
                if not started(key) and not bool(getattr(output_workspace, "playback_started", False)):
                    return True
            except Exception:
                pass
        if getattr(self, "_remote_audio_processing_identity", None) is not None:
            status = getattr(self, "_remote_audio_processing", None)
            return bool(status is not None and status.state == "ready"
                        and status.protected_interruption_available)
        return bool(self.audio_processor and self.audio_processor.enabled and self.audio_processor.protected_interruption_available)

    def _near_voice_activity(self) -> bool | None:
        if getattr(self, "_remote_audio_processing_identity", None) is not None:
            status = getattr(self, "_remote_audio_processing", None)
            return (status.near_end_voice if status is not None and status.state == "ready" else None)
        if self.audio_processor is None or not self.audio_processor.enabled:
            return None
        return self.audio_processor.last_voice_activity if self.audio_processor.last_voice_activity is not None else False

    def _feed_barge_in_gate(self, activity, frame, *, near_voice, protected_available):
        origin = getattr(self, "_vad_origin", None)

        def sample_time(sample):
            if origin is None or sample is None:
                return None
            return frame.captured_at - max(0, frame.end_sample - (origin + sample)) / 16000

        identity = getattr(frame, "processing_identity", None)
        if identity is not None:
            identity = (identity, getattr(frame.audio_processing, "reverse_generation", None))
        else:
            identity = getattr(getattr(self, "audio_processor", None), "reference_generation", None)
        handle = getattr(getattr(self, "output", None), "handle", None)
        output_workspace = getattr(handle, "workspace", None) or getattr(self, "workspace", None)
        identity = (identity, getattr(output_workspace, "playback_key", None))
        boundaries = tuple(
            (boundary.kind, at)
            for boundary in getattr(activity, "boundaries", ())
            if (at := sample_time(boundary.sample)) is not None
        )
        decision = self.barge_in_gate.feed(
            activity, now=frame.captured_at, near_voice=near_voice,
            protected_available=protected_available,
            speech_started_at=sample_time(getattr(activity, "speech_start_sample", None)),
            speech_ended_at=sample_time(getattr(activity, "speech_end_sample", None)),
            evidence_identity=identity,
            speech_boundaries=boundaries,
        )
        prime = getattr(self, "_prime_barge_asr", None)
        if callable(prime):
            prime(decision, frame)
        return decision

    def _record_barge_opening(self, handle, frame, decision):
        onset = getattr(decision, 'speech_started_at', None)
        read_position = getattr(self.player, 'output_position_at', None)
        position = None
        if onset is not None and callable(read_position):
            # Local ADC timestamps describe the first sample; FSMN onsets use
            # the capture frame's end anchor. Remote frame times have already
            # been mapped to the host clock by the authenticated media stream.
            at = onset
            sample = getattr(self, '_speech_start_sample', None)
            if sample is not None and (frame.adc_at is not None or frame.processing_identity is not None):
                anchor = frame.adc_at if frame.adc_at is not None else frame.captured_at
                at = anchor + (sample - frame.start_sample) / 16000
            elif frame.adc_at is not None:
                at = frame.adc_at + len(frame.pcm) / 32000 + onset - frame.captured_at
            elif frame.processing_identity is not None:
                at = onset + len(frame.pcm) / 32000
            position = read_position(at, key=handle.workspace.playback_key)
        handle.overlap_start_ms = position if position is not None else 0
        handle.workspace.timings['opening_position_ms'] = position
        handle.workspace.timings['opening_position_precision'] = 'clock_mapped' if position is not None else 'unknown'

    async def _record_interruption(self, *args: Any, **kwargs: Any) -> None:
        # EpisodeSpeechOutput is the only V0.6 delivery settlement owner.
        return

    async def _error(self, code: str, message: str, *, recoverable: bool,
                     turn_id: str | None = None) -> None:
        if not recoverable:
            self.state.set_state(TerminalState.ERROR, listening=False)
        await self._publish(event("error", turn_id, code=code, message=message, recoverable=recoverable))
