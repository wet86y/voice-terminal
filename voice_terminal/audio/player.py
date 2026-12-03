from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import logging
import threading
import time
from typing import Any, Callable
from uuid import uuid4

from .devices import resolve_device
from .reference import CallbackClock
from .replacement import ReplacementTransition
from ..devices.contracts import PlaybackOutcomeUnknown, PlaybackReplacementResult, PlaybackReplacementTicket

logger = logging.getLogger(__name__)


class AudioPlayerError(RuntimeError):
    pass


@dataclass(frozen=True)
class PlaybackSnapshot:
    """Immutable playback state captured before a generation is stopped."""

    key: str | None
    enqueued_ms: int
    played_ms: int
    buffered_ms: int
    output_estimated_ms: int
    started: bool
    captured_at: float  # captured_at（设备单调时钟快照时刻，秒）。
    precision: str = "callback"
    device_output_time: float | None = None
    device_time_us: int | None = None  # device_time_us（设备单调时钟快照时刻，微秒）。

    def __post_init__(self):
        if self.device_time_us is None:
            object.__setattr__(self, "device_time_us", round(self.captured_at * 1_000_000))

    @property
    def remaining_ms(self) -> int:
        return max(0, self.enqueued_ms - self.output_estimated_ms)

    def to_dict(self) -> dict[str, int | bool | str | None]:
        return {
            "key": self.key,
            "enqueued_ms": self.enqueued_ms,
            "played_ms": self.played_ms,
            "buffered_ms": self.buffered_ms,
            "output_estimated_ms": self.output_estimated_ms,
            "remaining_ms": self.remaining_ms,
            "started": self.started,
            "captured_at": self.captured_at,
            "device_time_us": self.device_time_us,
            "precision": self.precision,
            "device_output_time": self.device_output_time,
        }


class PcmPlayer:
    def __init__(
        self,
        *,
        sample_rate: int,
        channels: int,
        output_device: str | int | None,
        on_playback_started: Callable[[str], None] | None = None,
        device_latency_ms: int = 0,
        on_audio_rendered: Callable[[bytes], None] | None = None,
        on_render_reference: Callable[[bytes, float], None] | None = None,
        on_audio_frame: Callable[[bytes], None] | None = None,  # on_audio_frame（实际输出采样），独立于回声消除。
        playback_permission: Callable[[], bool] | None = None,
        on_policy_blocked: Callable[[str], None] | None = None,
    ) -> None:
        self.sample_rate = sample_rate
        self.channels = channels
        self.output_device = output_device
        self.on_playback_started = on_playback_started
        self.on_audio_rendered = on_audio_rendered
        self.on_render_reference = on_render_reference
        self._dac_clock = CallbackClock()
        self.on_audio_frame = on_audio_frame
        self.playback_permission = playback_permission  # playback_permission（播放器出口策略）。
        self.on_policy_blocked = on_policy_blocked  # on_policy_blocked（被策略阻止时通知事务所有者）。
        self._policy_blocked_key: str | None = None
        self._user_initiated_key: str | None = None  # user_initiated_key（用户主动播放键）：仅豁免对应的单次试听/样音播放。
        self.device_latency_ms = max(0, int(device_latency_ms))
        self._dac_latency = self.device_latency_ms / 1000
        # The callback can consume only part of a TTS chunk.  A queue.Queue
        # cannot put that remainder at the front, so using it directly would
        # reorder audio as ``chunk-1 prefix, chunk-2, chunk-1 remainder``.
        # Keep a deque and append partial chunks back with appendleft().
        self._chunks: deque[bytes] = deque()
        self._queue_lock = threading.Lock()
        self._stream: Any = None
        self._active_turn: str | None = None
        self._started_for_turn: str | None = None
        self._buffered_bytes = 0
        self._enqueued_bytes = 0
        self._played_bytes = 0
        self._playback_generation = 0  # _playback_generation（清空或换轨后的播放代次）。
        self._last_callback_played_bytes = 0
        self._allowed_key: str | None = None
        self._held_key: str | None = None
        self._paused_key: str | None = None
        self._gated = False
        from .wake_cue import make_wake_cue
        self._wake_cue_pcm = make_wake_cue(self.sample_rate, self.channels)  # 缓存唤醒音频。
        self._last_callback_at: float | None = None
        self._last_device_output_time: float | None = None
        self._render_points: deque[tuple[float, int]] = deque(maxlen=1024)
        self._remote_render_points: deque[tuple[str, float, int]] = deque(maxlen=512)
        self._last_stop_snapshot: PlaybackSnapshot | None = None
        self._replacement: ReplacementTransition | None = None  # _replacement（独立旧音收尾及后继淡入）。
        self._replacement_tickets: dict[str, ReplacementTransition] = {}  # _replacement_tickets（进程内过渡对象只由编号索引）。
        self._resolved_device: str | int | None = None
        self._last_callback_status: str | None = None
        self._first_rendered_at: float | None = None
        self._first_rendered_key: str | None = None
        self._first_enqueued_at: float | None = None  # 首块入队单调时钟。
        self._stream_buffer_key: str | None = None
        self._stream_start_bytes = 0  # 首次播放前的连续音频储备。
        self._stream_resume_bytes = 0  # 欠载后恢复播放所需的连续音频储备。
        self._stream_waiting = False
        self._stream_complete = False
        self._remote_enqueue_audio: Callable[[str, int, bytes], Any] | None = None  # _remote_enqueue_audio（异步固定设备 PCM 入队）。
        self._remote_is_bound: Callable[[str], bool] | None = None  # _remote_is_bound（播放键是否已固定到远端）。
        self._remote_progress_reader: Callable[[str], dict[str, Any] | None] | None = None  # _remote_progress_reader（远端只读输出快照）。
        self._remote_buffered_reader: Callable[[str], int] | None = None  # _remote_buffered_reader（远端未接纳与设备缓冲时长）。
        self._remote_output_waiter: Callable[[str, float], Any] | None = None  # _remote_output_waiter（等待实际设备输出结算）。
        self._remote_finish_stream: Callable[[str], Any] | None = None  # _remote_finish_stream（标记远端流结束）。
        self._remote_abort_stream: Callable[[str], Any] | None = None  # _remote_abort_stream（撤销源并丢弃尾部，不等待设备停播）。
        self._remote_transactions: Callable[[str], Any] | None = None  # _remote_transactions（按固定设备取得播放事务接口）。
        self._remote_ticket_transactions: dict[str, Any] = {}  # _remote_ticket_transactions（替换票据固定的远端接口）。
        self._remote_active_key: str | None = None  # _remote_active_key（最近一次走远端输出的播放键）。
        self._control_requests: dict[tuple, asyncio.Task] = {}
        self._remote_started_keys: set[str] = set()  # _remote_started_keys（已通知控制器的远端起播键）。
        self._underrun_callbacks = 0  # underrun_callbacks（已起播后的欠载回调数）。
        self._underrun_ms = 0.0  # underrun_ms（已起播后因欠载静音的总毫秒）。
        self._underrun_episodes = 0  # underrun_episodes（欠载片段数：连续静音回调算一次）。
        self._underrun_active = False  # underrun_active（当前是否正处在一次欠载片段内）。
        from ..resources import registry
        registry.observe(self, "playback_pcm", lambda value: value._buffered_bytes +
                         getattr(getattr(value._replacement, "pcm", None), "nbytes", 0))

    @property
    def replacement_active(self) -> bool:
        """replacement_active（旧音仍在收尾）：阻止空闲切换后端或设备时钟。"""
        with self._queue_lock:
            return self._replacement is not None and not self._replacement.done

    @property
    def diagnostics(self) -> dict[str, int | float | str | None]:
        """Playback facts that distinguish provider PCM from device submission."""

        with self._queue_lock:
            bytes_per_second = self.sample_rate * self.channels * 2
            buffered_ms = int(self._buffered_bytes * 1000 / bytes_per_second) if bytes_per_second else 0
            return {
                "configured_device": self.output_device,
                "resolved_device": self._resolved_device,
                "sample_rate": self.sample_rate,
                "channels": self.channels,
                "active_key": self._active_turn,
                "held_key": self._held_key,
                "first_rendered_key": self._first_rendered_key,
                "first_rendered_at": self._first_rendered_at,
                "callback_status": self._last_callback_status,
                "buffered_ms": buffered_ms,
                "underrun_callbacks": self._underrun_callbacks,
                "underrun_ms": round(self._underrun_ms, 1),
                "underrun_episodes": self._underrun_episodes,
                "replacement_active": self._replacement is not None and not self._replacement.done,
                "replacement_old_key": self._replacement.old_key if self._replacement is not None else None,
            }

    def allow(self, key: str) -> None:
        self._allow(key, user_initiated=False)

    def configure_remote_output(
        self, *, enqueue: Callable[[str, int, bytes], Any],
        is_bound: Callable[[str], bool], progress: Callable[[str], dict[str, Any] | None],
        buffered_ms: Callable[[str], int], wait_until_complete: Callable[[str, float], Any],
        finish_stream: Callable[[str], Any], transactions: Callable[[str], Any],
        abort_stream: Callable[[str], Any] | None = None,
    ) -> None:
        """configure_remote_output（安装远端输出路由）：路由按播放键固定，不改变本机实现。"""
        self._remote_enqueue_audio = enqueue
        self._remote_is_bound = is_bound
        self._remote_progress_reader = progress
        self._remote_buffered_reader = buffered_ms
        self._remote_output_waiter = wait_until_complete
        self._remote_finish_stream = finish_stream
        self._remote_abort_stream = abort_stream
        self._remote_transactions = transactions

    async def enqueue_async(self, turn_id: str, pcm: bytes) -> None:
        """enqueue_async（语音管线入队）：远端播放必须等待有界发送窗口背压。"""
        if not pcm:
            return
        while True:
            with self._queue_lock:
                if self._gated and turn_id != self._allowed_key:
                    return
                held = self._held_key == turn_id or self._paused_key == turn_id
            if not held:
                break
            await asyncio.sleep(0.01)
        route = self._remote_enqueue_audio
        if route is not None:
            handled = await route(turn_id, self.sample_rate, bytes(pcm))
            if handled:
                with self._queue_lock:
                    # The fixed device may have stopped or a successor may
                    # have been authorized while the route awaited credit.
                    if self._gated and turn_id != self._allowed_key:
                        return
                    self._remote_active_key = turn_id
                    if self._active_turn != turn_id:
                        self._clear_unlocked()
                        self._active_turn = turn_id
                return
        self.enqueue(turn_id, pcm)

    async def finish_stream_async(self, key: str) -> None:
        """finish_stream_async（结束远端音频流）：完成标记之后才允许等待设备输出。"""
        if self._remote_is_bound is not None and self._remote_is_bound(key):
            if self._remote_finish_stream is None:
                raise PlaybackOutcomeUnknown("远端播放没有结束标记通道。", device_id=None,
                                             operation="finish_stream")
            await self._remote_finish_stream(key)
            return
        self.finish_stream(key)

    async def abort_stream_async(self, key: str) -> None:
        """abort_stream_async（终止音频源）：丢弃远端待发片段，停播证据由输出事务独立结算。"""
        if (self._remote_is_bound is not None and self._remote_is_bound(key)
                and self._remote_abort_stream is not None):
            await self._remote_abort_stream(key)

    def notify_remote_playback_started(self, key: str) -> None:
        """notify_remote_playback_started（发布远端起播边界）：仅凭设备输出快照触发一次。"""
        with self._queue_lock:
            if key in self._remote_started_keys:
                return
            self._remote_started_keys.add(key)
        callback = self.on_playback_started
        if callback is not None:
            callback(key)

    def allow_user_initiated(self, key: str) -> None:
        """allow_user_initiated（允许用户主动播放）：只为指定试听任务豁免被动静默策略。"""
        self._allow(key, user_initiated=True)

    def _allow(self, key: str, *, user_initiated: bool) -> None:
        with self._queue_lock:
            if self._replacement is not None and self._replacement.successor_key != key:
                self._abort_replacement_unlocked("different_playback")
            self._render_points.clear()
            self._clear_unlocked()
            self._gated = True
            self._allowed_key = key
            if self._remote_active_key != key:
                self._remote_active_key = None
            if user_initiated:
                self._user_initiated_key = key

    def prepare_replacement(self, key: str | None, *, max_ms: int = 600):
        """prepare_replacement（同步撤销）：仅保留有限收尾，拒收旧键迟到采样。"""
        with self._queue_lock:
            if key is not None and any(
                owner is not None and owner != key
                for owner in (self._active_turn, self._allowed_key)
            ):
                raise PlaybackOutcomeUnknown("原播放键已不是当前输出所有者，不能替换后继音频。",
                                             operation="prepare_replacement")
            snapshot = (self._snapshot_unlocked() if self._active_turn == key
                        else self._empty_snapshot_unlocked(key))
            transition = self._replacement
            reuse = (transition is not None and transition.successor_key == key
                     and self._started_for_turn != key)
            if not reuse:
                self._abort_replacement_unlocked("superseded")
                limit = round(min(500, max(1, min(600, max_ms))) * self.sample_rate / 1000) * self.channels * 2
                pieces = []
                if (snapshot.started and self._held_key != key and self._paused_key != key):
                    for chunk in self._chunks:
                        take = min(len(chunk), limit)
                        pieces.append(chunk[:take])
                        limit -= take
                        if limit <= 0:
                            break
                retained = b"".join(pieces)
                retained = retained[:len(retained) // (self.channels * 2) * self.channels * 2]
                transition = ReplacementTransition(snapshot, retained,
                    sample_rate=self.sample_rate, channels=self.channels,
                    max_ms=max_ms, started_at=time.monotonic())
                self._replacement = transition
            transition.successor_key = None
            self._gated, self._allowed_key = True, None
            self._clear_unlocked()
            return transition, snapshot

    def bind_replacement(self, transition: ReplacementTransition, key: str) -> bool:
        """bind_replacement（绑定后继）：普通 allow（允许播放）不能继承旧过渡。"""
        with self._queue_lock:
            if self._replacement is not transition:
                return False
            transition.successor_key = key
            return True

    def _abort_replacement_unlocked(self, reason: str):
        transition, self._replacement = self._replacement, None
        if transition is not None:
            transition.finish(reason, time.monotonic())

    def abort_replacement(self, reason: str = "stopped"):
        """abort_replacement（强制停止过渡）：停止和权限撤销不保留淡出。"""
        with self._queue_lock:
            self._abort_replacement_unlocked(reason)

    async def wait_replacement(self, transition: ReplacementTransition):
        """wait_replacement（只等待旧音结算）：不会阻挡后继合成。"""
        while True:
            with self._queue_lock:
                now = time.monotonic()
                if not transition.done and now >= transition.expires_at:
                    transition.finish("deadline" if now >= transition.deadline else "envelope_complete", now)
                if transition.done:
                    snapshot = transition.snapshot(device_latency_ms=self.device_latency_ms, now=now)
                    drain_at = (transition.last_rendered_at or transition.started_at) + self.device_latency_ms / 1000
                    if now >= drain_at and snapshot.output_estimated_ms >= snapshot.played_ms:
                        return snapshot
            await asyncio.sleep(.01)

    def hold(self, key: str) -> bool:
        """Atomically pause an unstarted playback generation without clearing it.

        The audio callback runs on another thread. Holding under the same queue
        lock makes the check against ``_started_for_turn`` and the callback's
        consumption decision one atomic boundary. PCM already admitted before
        the hold remains in the queue; the speech pipeline stops pulling
        additional provider PCM until ``resume``.
        """
        if not key:
            return False
        if self._remote_is_bound is not None and self._remote_is_bound(key):
            return False
        with self._queue_lock:
            if self._started_for_turn == key:
                return False
            if self._active_turn not in (None, key):
                return False
            self._gated = True
            self._allowed_key = key
            self._held_key = key
            return True

    def configure_stream_buffer(self, key: str, *, startup_ms: int, resume_ms: int) -> None:
        """configure_stream_buffer（流式播放储备）：合成抖动不直接变成逐块断音。"""
        with self._queue_lock:
            if self._allowed_key != key:
                return
            if self._active_turn is None:
                self._active_turn = key
            self._stream_buffer_key = key
            bytes_per_ms = self.sample_rate * self.channels * 2 / 1000
            self._stream_start_bytes = int(max(0, startup_ms) * bytes_per_ms)
            self._stream_resume_bytes = int(max(0, resume_ms) * bytes_per_ms)
            self._stream_waiting = True
            self._stream_complete = False

    def finish_stream(self, key: str) -> None:
        """finish_stream（输入音频结束）：不足储备的短回答及末尾也必须完整播放。"""
        with self._queue_lock:
            if self._stream_buffer_key == key:
                self._stream_complete = True

    def set_stream_reserve(self, key: str, *, startup_ms: int | None = None,
                           resume_ms: int | None = None) -> bool:
        """set_stream_reserve（自适应播放储备）：只改门槛，不动队列与闸门状态。

        与 ``configure_stream_buffer`` 的区别是本方法**不**置 ``_stream_waiting``／
        ``_stream_complete``：那会重新武装闸门，把已经起播的代次打回“等待起播”，
        等于用一次诊断动作制造卡顿。它只更新 ``_stream_start_bytes``／
        ``_stream_resume_bytes``，且仅在闸门确实为 ``key`` 武装过时生效（在线后端
        从不为本地下行装配闸门，因此该调用对在线路径是空操作）。

        返回 True 表示该 key 的储备已更新（含数值未变的情况），False 表示本 key
        没有装配流式储备闸门、调用被忽略。
        """
        if not key:
            return False
        with self._queue_lock:
            if self._stream_buffer_key != key:
                return False
            bytes_per_ms = self.sample_rate * self.channels * 2 / 1000
            if startup_ms is not None:
                self._stream_start_bytes = int(max(0, startup_ms) * bytes_per_ms)
            if resume_ms is not None:
                self._stream_resume_bytes = int(max(0, resume_ms) * bytes_per_ms)
            return True

    def stream_reserve_ms(self, key: str) -> dict[str, int | bool]:
        """stream_reserve_ms（当前生效的储备门槛）：供降级日志记录实际值。"""

        bytes_per_ms = self.sample_rate * self.channels * 2 / 1000
        with self._queue_lock:
            if not key or self._stream_buffer_key != key or bytes_per_ms <= 0:
                return {"armed": False, "startup_ms": 0, "resume_ms": 0}
            return {
                "armed": True,
                "startup_ms": int(self._stream_start_bytes / bytes_per_ms),
                "resume_ms": int(self._stream_resume_bytes / bytes_per_ms),
            }

    def resume(self, key: str) -> bool:
        """Release a held playback generation without resetting its queue."""
        if not key:
            return False
        # A local pre-playback hold may precede the fixed remote binding.
        # Releasing that reservation does not resume a remote physical stream.
        with self._queue_lock:
            if self._held_key == key:
                self._held_key = None
                self._gated = True
                self._allowed_key = key
                return True
        if self._remote_is_bound is not None and self._remote_is_bound(key):
            return False
        with self._queue_lock:
            if self._paused_key == key:
                self._paused_key = None
            else:
                return False
            self._gated = True
            self._allowed_key = key
            return True

    def pause(self, key: str) -> bool:
        """Pause an already audible generation without discarding queued PCM."""
        if not key:
            return False
        if self._remote_is_bound is not None and self._remote_is_bound(key):
            return False
        with self._queue_lock:
            if self._active_turn != key:
                return False
            self._paused_key = key
            return True

    def block(self) -> bool:
        """Atomically close playback and report whether any audio already played."""
        snapshot = self.stop_and_snapshot()
        return snapshot.started

    def stop_and_snapshot(self, key: str | None = None) -> PlaybackSnapshot:
        """Stop one generation and return its state before clearing the queue.

        The check and clear happen under the same lock, so a late provider
        callback cannot enqueue audio between the snapshot and the gate.
        """

        with self._queue_lock:
            active = self._active_turn
        remote_key = key or self._remote_active_key or active
        if remote_key is not None and self._remote_is_bound is not None and self._remote_is_bound(remote_key):
            raise PlaybackOutcomeUnknown(
                "固定远端设备的播放停止必须等待异步设备回执。",
                operation="stop_and_snapshot",
            )
        with self._queue_lock:
            transition = self._replacement
            if key is not None and transition is not None and key == transition.old_key:
                transition.finish("stopped", time.monotonic())
                return transition.snapshot(device_latency_ms=self.device_latency_ms)
            if key is not None and any(
                owner is not None and owner != key
                for owner in (self._active_turn, self._allowed_key)
            ):
                if self._held_key == key:
                    self._held_key = None
                snapshot = self._empty_snapshot_unlocked(key)
                self._last_stop_snapshot = snapshot
                return snapshot
            self._abort_replacement_unlocked("stopped")
            snapshot = self._snapshot_unlocked()
            self._gated = True
            self._allowed_key = None
            self._held_key = None
            self._paused_key = None
            self._clear_unlocked()
            self._last_stop_snapshot = snapshot
            return snapshot

    def request_stop_and_snapshot(self, key: str, *, fade_ms: int = 0) -> asyncio.Task:
        """Revoke a captured owner now; observe its actual terminal separately."""
        identity = ("stop", key, fade_ms)
        previous = self._control_requests.get(identity)
        if previous is not None:
            return previous
        loop = asyncio.get_running_loop()
        if self._remote_is_bound is not None and self._remote_is_bound(key):
            transactions = self._remote_transactions(key) if self._remote_transactions else None
            if transactions is None:
                async def unknown():
                    raise PlaybackOutcomeUnknown("原媒体连接不可用，停止结果未知。", operation="stop")
                task = loop.create_task(unknown())
            else:
                task = transactions.request_stop_and_snapshot(key, fade_ms=fade_ms)
            def retire(completed):
                if not completed.cancelled() and completed.exception() is None:
                    self._retire_remote_playback_owner(key)
            task.add_done_callback(retire)
        elif fade_ms and self.has_started(key):
            transition, _ = self.prepare_replacement(key, max_ms=fade_ms)
            task = loop.create_task(self.wait_replacement(transition), name=f"local-stop-{key[:24]}")
        else:
            snapshot = self.stop_and_snapshot(key)
            async def stopped():
                return snapshot
            task = loop.create_task(stopped(), name=f"local-stop-{key[:24]}")
        self._remember_control_request(identity, task)
        return task

    def request_replacement(self, old_key: str, new_key: str, *, max_ms: int = 600) -> asyncio.Task:
        """Bind the successor locally or enqueue one media command, without I/O."""
        identity = ("replace", old_key, new_key)
        previous = self._control_requests.get(identity)
        if previous is not None:
            return previous
        loop = asyncio.get_running_loop()
        if self._remote_is_bound is not None and self._remote_is_bound(old_key):
            transactions = self._remote_transactions(old_key) if self._remote_transactions else None
            if transactions is None:
                async def unknown():
                    raise PlaybackOutcomeUnknown("原媒体连接不可用，替换结果未知。", operation="replace")
                task = loop.create_task(unknown())
            else:
                task = transactions.request_replacement(old_key, new_key, max_ms=max_ms)
            def retire(completed):
                if not completed.cancelled() and completed.exception() is None:
                    self._retire_remote_playback_owner(old_key)
            task.add_done_callback(retire)
        else:
            transition, snapshot = self.prepare_replacement(old_key, max_ms=max_ms)
            ticket = PlaybackReplacementTicket(uuid4().hex, transition.old_key, snapshot,
                                               round(transition.started_at * 1_000_000))
            self.bind_replacement(transition, new_key)
            async def finish():
                final = await self.wait_replacement(transition)
                return self._replacement_result(ticket, transition, final)
            task = loop.create_task(finish(), name=f"local-replace-{old_key[:24]}")
        self._remember_control_request(identity, task)
        return task

    def _remember_control_request(self, identity, task):
        self._control_requests[identity] = task
        # Match the existing bounded recent-result cache, retaining live owners.
        for key, pending in tuple(self._control_requests.items()):
            if len(self._control_requests) <= 64:
                break
            if pending.done():
                self._control_requests.pop(key, None)

    async def stop_and_snapshot_confirmed(self, key: str | None = None) -> PlaybackSnapshot:
        """stop_and_snapshot_confirmed（等待设备停止回执）：本机即时执行，远端实现等待原设备回执。"""
        with self._queue_lock:
            active = self._active_turn
        remote_key = key or self._remote_active_key or active
        if remote_key is not None and self._remote_is_bound is not None and self._remote_is_bound(remote_key):
            transactions = self._remote_transactions(remote_key) if self._remote_transactions else None
            if transactions is None:
                raise PlaybackOutcomeUnknown("固定远端设备没有可用的播放事务通道。",
                                             operation="stop_and_snapshot")
            snapshot = await transactions.stop_and_snapshot_confirmed(remote_key)
            self._retire_remote_playback_owner(remote_key)
            return snapshot
        return self.stop_and_snapshot(key)

    async def pause_confirmed(self, key: str) -> bool:
        """pause_confirmed（等待固定远端设备确认暂停；本机沿用同步暂停契约）。"""
        if self._remote_is_bound is not None and self._remote_is_bound(key):
            transactions = self._remote_transactions(key) if self._remote_transactions else None
            if transactions is None:
                raise PlaybackOutcomeUnknown("固定远端设备没有可用的播放事务通道。",
                                             operation="pause")
            return await transactions.pause_confirmed(key)
        return self.pause(key)

    async def resume_confirmed(self, key: str) -> bool:
        """resume_confirmed（等待固定远端设备确认恢复；本机沿用同步恢复契约）。"""
        if self._remote_is_bound is not None and self._remote_is_bound(key):
            transactions = self._remote_transactions(key) if self._remote_transactions else None
            if transactions is None:
                raise PlaybackOutcomeUnknown("固定远端设备没有可用的播放事务通道。",
                                             operation="resume")
            return await transactions.resume_confirmed(key)
        return self.resume(key)

    async def prepare_replacement_transaction(self, key: str | None, *, max_ms: int = 600) -> PlaybackReplacementTicket:
        """prepare_replacement_transaction（受理替换事务）：公开编号和快照，不泄漏内存过渡对象。"""
        with self._queue_lock:
            active = self._active_turn
        remote_key = key or self._remote_active_key or active
        if remote_key is not None and self._remote_is_bound is not None and self._remote_is_bound(remote_key):
            transactions = self._remote_transactions(remote_key) if self._remote_transactions else None
            if transactions is None:
                raise PlaybackOutcomeUnknown("固定远端设备没有可用的播放事务通道。",
                                             operation="prepare_replacement")
            ticket = await transactions.prepare_replacement_transaction(remote_key, max_ms=max_ms)
            self._remote_ticket_transactions[ticket.replacement_id] = transactions
            return ticket
        transition, snapshot = self.prepare_replacement(key, max_ms=max_ms)
        replacement_id = uuid4().hex
        with self._queue_lock:
            self._replacement_tickets[replacement_id] = transition
        return PlaybackReplacementTicket(replacement_id, transition.old_key, snapshot,
                                         round(transition.started_at * 1_000_000))

    @staticmethod
    def _replacement_result(ticket, transition, snapshot) -> PlaybackReplacementResult:
        """Create a wire-safe receipt using only the source device clock."""
        events = {key: round(value * 1_000_000) for key, value in transition.events.items()}
        envelope_finished = events.get("old_audio_silenced")
        if envelope_finished is not None:
            events["old_audio_envelope_complete"] = envelope_finished
        events["old_audio_silenced"] = snapshot.device_time_us
        return PlaybackReplacementResult(
            ticket.replacement_id, snapshot, transition.reason,
            round(transition.started_at * 1_000_000), snapshot.device_time_us,
            events,
            transition.attenuated_range_ms,
        )

    async def bind_replacement_transaction(self, ticket: PlaybackReplacementTicket, key: str) -> bool:
        """bind_replacement_transaction（绑定后继事务）：按票据编号解析本地私有过渡对象。"""
        transactions = self._remote_ticket_transactions.get(ticket.replacement_id)
        if transactions is not None:
            return await transactions.bind_replacement_transaction(ticket, key)
        with self._queue_lock:
            transition = self._replacement_tickets.get(ticket.replacement_id)
        if transition is None:
            return False
        return self.bind_replacement(transition, key)

    async def abort_replacement_transaction(self, ticket: PlaybackReplacementTicket, reason: str = "stopped") -> PlaybackReplacementResult:
        """abort_replacement_transaction（撤销替换票据）：撤销后返回设备确认的结算快照。"""
        transactions = self._remote_ticket_transactions.get(ticket.replacement_id)
        if transactions is not None:
            try:
                result = await transactions.abort_replacement_transaction(ticket, reason)
                self._retire_remote_playback_owner(ticket.old_key)
                return result
            finally:
                self._remote_ticket_transactions.pop(ticket.replacement_id, None)
        with self._queue_lock:
            transition = self._replacement_tickets.get(ticket.replacement_id)
            if transition is None:
                raise PlaybackOutcomeUnknown("替换票据不存在或已过期，不能确认播放结算。")
            if self._replacement is transition:
                self._abort_replacement_unlocked(reason)
            else:
                transition.finish(reason, time.monotonic())
        snapshot = await self.wait_replacement(transition)
        if transition.finished_at is None or transition.reason is None:
            raise PlaybackOutcomeUnknown("替换过渡撤销后仍未取得结束回执。")
        result = self._replacement_result(ticket, transition, snapshot)
        with self._queue_lock:
            self._replacement_tickets.pop(ticket.replacement_id, None)
        return result

    def _retire_remote_playback_owner(self, key: str | None) -> None:
        """Retire a confirmed owner while keeping its fixed binding and history."""
        with self._queue_lock:
            if self._remote_active_key == key:
                self._remote_active_key = None
            if self._active_turn == key:
                self._active_turn = None
                if self._allowed_key is None:
                    self._gated = True
            if self._allowed_key == key:
                self._gated = True
                self._allowed_key = None
            if self._held_key == key:
                self._held_key = None
            if self._paused_key == key:
                self._paused_key = None
            if self._user_initiated_key == key:
                self._user_initiated_key = None

    async def wait_replacement_transaction(self, ticket: PlaybackReplacementTicket) -> PlaybackReplacementResult:
        """wait_replacement_transaction（等待替换结算）：回执始终关联原事务编号。"""
        transactions = self._remote_ticket_transactions.get(ticket.replacement_id)
        if transactions is not None:
            try:
                result = await transactions.wait_replacement_transaction(ticket)
                self._retire_remote_playback_owner(ticket.old_key)
                return result
            finally:
                self._remote_ticket_transactions.pop(ticket.replacement_id, None)
        with self._queue_lock:
            transition = self._replacement_tickets.get(ticket.replacement_id)
        if transition is None:
            raise PlaybackOutcomeUnknown("替换票据不存在或已过期，不能确认播放结算。")
        snapshot = await self.wait_replacement(transition)
        if transition.finished_at is None or transition.reason is None:
            raise PlaybackOutcomeUnknown("替换过渡结束状态尚未确认。")
        result = self._replacement_result(ticket, transition, snapshot)
        with self._queue_lock:
            self._replacement_tickets.pop(ticket.replacement_id, None)
        return result

    @property
    def last_stop_snapshot(self) -> PlaybackSnapshot | None:
        with self._queue_lock:
            return self._last_stop_snapshot

    def has_started(self, key: str) -> bool:
        if self._remote_is_bound is not None and self._remote_is_bound(key):
            progress = self._remote_progress_reader(key) if self._remote_progress_reader else None
            return bool(progress and progress.get("started") is True)
        with self._queue_lock:
            return self._started_for_turn == key

    @property
    def buffered_ms(self) -> int:
        with self._queue_lock:
            active = self._active_turn or self._remote_active_key
        if (active is not None and self._remote_is_bound is not None
                and self._remote_is_bound(active) and self._remote_buffered_reader is not None):
            return max(0, int(self._remote_buffered_reader(active)))
        bytes_per_second = self.sample_rate * self.channels * 2
        with self._queue_lock:
            buffered_bytes = self._buffered_bytes
        return int(buffered_bytes * 1000 / bytes_per_second) if bytes_per_second else 0

    @property
    def enqueued_ms(self) -> int:
        """Total PCM accepted for the active playback key, in milliseconds."""

        bytes_per_second = self.sample_rate * self.channels * 2
        with self._queue_lock:
            value = self._enqueued_bytes
        return int(value * 1000 / bytes_per_second) if bytes_per_second else 0

    @property
    def played_ms(self) -> int:
        """PCM consumed by the PortAudio callback for the active key."""

        bytes_per_second = self.sample_rate * self.channels * 2
        with self._queue_lock:
            value = self._played_bytes
        return int(value * 1000 / bytes_per_second) if bytes_per_second else 0

    def progress(self, key: str | None = None) -> dict[str, int | bool | str | None]:
        """Return a thread-safe snapshot of the active playback queue.

        ``buffered_ms`` is the audio still held by the player.  ``played_ms``
        is based on bytes copied by the audio callback, which is the closest
        local signal to the Windows output device without adding another
        playback backend.  A key mismatch returns an empty snapshot so a
        previous turn cannot be mistaken for the current one.
        """

        with self._queue_lock:
            active = self._active_turn
        remote_key = key or self._remote_active_key or active
        if remote_key is not None and self._remote_is_bound is not None and self._remote_is_bound(remote_key):
            remote = self._remote_progress_reader(remote_key) if self._remote_progress_reader else None
            if remote is None:
                return {
                    "key": remote_key, "enqueued_ms": 0, "played_ms": 0, "buffered_ms": 0,
                    "started": False, "output_estimated_ms": 0, "device_output_time": None,
                    "precision": "unknown",
                }
            at = remote.get('host_output_time')
            if isinstance(at, (int, float)):
                point = (remote_key, float(at), int(remote.get('output_estimated_ms', 0)))
                if not self._remote_render_points or self._remote_render_points[-1] != point:
                    self._remote_render_points.append(point)
            return {**remote, "key": remote_key,
                    "device_output_time": remote.get("host_output_time")}

        bytes_per_second = self.sample_rate * self.channels * 2
        with self._queue_lock:
            active = self._active_turn
            if key is not None and active != key:
                return {
                    "key": active,
                    "enqueued_ms": 0,
                    "played_ms": 0,
                    "buffered_ms": 0,
                    "started": False,
                    "output_estimated_ms": 0,
                    "device_output_time": None,
                }
            enqueued = self._enqueued_bytes
            played = self._played_bytes
            buffered = self._buffered_bytes
            started = self._started_for_turn == active and active is not None
            output_estimated = self._output_estimated_bytes_unlocked(played)
            device_output_time = self._last_device_output_time
            advancing = started and self._held_key != active and self._paused_key != active and not self._stream_waiting
        if not bytes_per_second:
            enqueued_ms = played_ms = buffered_ms = 0
        else:
            enqueued_ms = int(enqueued * 1000 / bytes_per_second)
            played_ms = int(played * 1000 / bytes_per_second)
            buffered_ms = int(buffered * 1000 / bytes_per_second)
        return {
            "key": active,
            "enqueued_ms": enqueued_ms,
            "played_ms": played_ms,
            "buffered_ms": buffered_ms,
            "started": started,
            "output_estimated_ms": int(output_estimated * 1000 / bytes_per_second) if bytes_per_second else 0,
            "device_output_time": device_output_time,
            "advancing": advancing,
        }

    def _output_estimated_bytes_unlocked(self, played: int) -> int:
        if not self.device_latency_ms or self._last_callback_at is None:
            return played
        # Callback consumption means that bytes have been submitted to the
        # device, not that they have reached the listener.  Keep a conservative
        # lag for the configured hardware tail and let wall-clock time drain
        # it even after the PCM queue becomes empty.
        bytes_per_ms = self.sample_rate * self.channels * 2 / 1000
        # Each callback submits a new buffer, so while callbacks continue the
        # device position trails the latest submitted position by the full
        # configured latency.  Once callbacks stop, wall-clock time advances
        # that position toward the submitted end.  Keeping the anchor at the
        # latest callback avoids subtracting ``latency - callback_interval``
        # and overstating what has reached the device on every callback.
        elapsed_ms = max(0.0, (time.monotonic() - self._last_callback_at) * 1000)
        submitted = self._last_callback_played_bytes or played
        output = submitted - self.device_latency_ms * bytes_per_ms + elapsed_ms * bytes_per_ms
        return max(0, min(submitted, int(output)))

    def _empty_snapshot_unlocked(self, key: str | None) -> PlaybackSnapshot:
        return PlaybackSnapshot(key, 0, 0, 0, 0, False, time.monotonic(), "unknown", None)

    def _snapshot_unlocked(self) -> PlaybackSnapshot:
        bps = self.sample_rate * self.channels * 2
        if not bps:
            return self._empty_snapshot_unlocked(self._active_turn)
        output = self._output_estimated_bytes_unlocked(self._played_bytes)
        return PlaybackSnapshot(
            key=self._active_turn,
            enqueued_ms=int(self._enqueued_bytes * 1000 / bps),
            played_ms=int(self._played_bytes * 1000 / bps),
            buffered_ms=int(self._buffered_bytes * 1000 / bps),
            output_estimated_ms=int(output * 1000 / bps),
            started=self._started_for_turn == self._active_turn and self._active_turn is not None,
            captured_at=time.monotonic(),
            precision="device_time" if self._last_device_output_time is not None else "callback",
            device_output_time=self._last_device_output_time,
        )

    def output_position_at(self, captured_at: float, key: str | None = None) -> int | None:
        """Map a sampled opening to this key's DAC or mapped device clock."""

        with self._queue_lock:
            active = self._active_turn
        target = key or active
        if target is not None and self._remote_is_bound is not None and self._remote_is_bound(target):
            points = [(at, value) for owner, at, value in self._remote_render_points if owner == target]
            for (left_at, left), (right_at, right) in zip(points, points[1:]):
                if left_at <= captured_at <= right_at and right_at > left_at:
                    return round(left + (right - left) * (captured_at - left_at) / (right_at - left_at))
            return next((value for at, value in points if at == captured_at), None)
        if key is not None and key != active:
            return None

        with self._queue_lock:
            if not self._render_points:
                return None
            points = list(self._render_points)
            bytes_per_second = self.sample_rate * self.channels * 2

        def device_position(value: float) -> int:
            return max(0, int(value * 1000 / bytes_per_second))

        if captured_at <= points[0][0]:
            return device_position(points[0][1])
        if captured_at >= points[-1][0]:
            return device_position(points[-1][1])
        for (left_time, left_bytes), (right_time, right_bytes) in zip(points, points[1:]):
            if left_time <= captured_at <= right_time:
                span = right_time - left_time
                ratio = (captured_at - left_time) / span if span > 0 else 1.0
                value = left_bytes + (right_bytes - left_bytes) * ratio
                return device_position(value)
        return None

    @property
    def running(self) -> bool:
        return self._stream is not None

    def _callback(self, outdata: Any, frames: int, _time: Any, _status: Any) -> None:
        reference_callback = self.on_render_reference
        dac_at = self._dac_clock.start_of_block(
            _time, "outputBufferDacTime", time.perf_counter(), frames / self.sample_rate,
            self._dac_latency, bool(_status),
        )
        target = memoryview(outdata).cast("B")
        target[:] = b"\x00" * len(target)
        remaining = len(target)
        offset = 0
        playback_turn: str | None = None
        first_rendered_turn: str | None = None
        queue_to_submit_ms = 0.0  # 首块入队到设备提交毫秒。
        blocked_key: str | None = None
        with self._queue_lock:
            policy_key = self._active_turn
            user_initiated = policy_key is not None and self._user_initiated_key == policy_key
        permitted = (user_initiated or self.playback_permission is None
                     or self.playback_permission())

        if _status:
            status_text = str(_status)
            with self._queue_lock:
                if status_text != self._last_callback_status:
                    self._last_callback_status = status_text
                    logger.warning("audio.player_callback_status status=%s", status_text)

        with self._queue_lock:
            same_turn = self._active_turn == policy_key
            played_before = self._played_bytes
            if not permitted and self._replacement is not None:
                self._abort_replacement_unlocked("permission_revoked")
            if (same_turn and not user_initiated and not permitted and policy_key is not None
                    and self._policy_blocked_key != policy_key):
                self._policy_blocked_key = self._active_turn
                blocked_key = self._active_turn
            callback_at = time.monotonic()
            device_time = getattr(_time, "outputBufferDacTime", None)
            if isinstance(device_time, (int, float)):
                self._last_device_output_time = float(device_time)
            can_play = (same_turn and self._held_key != self._active_turn
                        and self._paused_key != self._active_turn
                        and (user_initiated or self._policy_blocked_key != self._active_turn))
            if can_play and self._stream_buffer_key == self._active_turn and not self._stream_complete:
                started = self._started_for_turn == self._active_turn and self._active_turn is not None
                if self._buffered_bytes < len(target):
                    self._stream_waiting = True
                threshold = self._stream_resume_bytes if started else self._stream_start_bytes
                if self._stream_waiting and self._buffered_bytes < threshold:
                    can_play = False
                    if started:
                        if not self._underrun_active:
                            # 一次欠载片段 = 连续静音回调；片段数用于衡量“碎裂粒度”。
                            self._underrun_active = True
                            self._underrun_episodes += 1
                        self._underrun_callbacks += 1
                        self._underrun_ms += frames * 1000 / self.sample_rate
                else:
                    self._stream_waiting = False
                    self._underrun_active = False
            transition = self._replacement
            if transition is not None:
                ready = bool(can_play and self._chunks and transition.successor_key == self._active_turn)
                old_pcm = transition.render(frames, now=callback_at, successor_ready=ready)
                target[:len(old_pcm)] = old_pcm
                offset = len(old_pcm)
                remaining -= offset
                if not transition.done:
                    can_play = False
            new_offset = offset  # new_offset（后继实际采样起点，不将旧淡出计入新事务）。
            if can_play:
                while remaining > 0 and self._chunks:
                    chunk = self._chunks.popleft()
                    take = min(remaining, len(chunk))
                    target[offset : offset + take] = chunk[:take]
                    offset += take
                    remaining -= take
                    self._buffered_bytes = max(0, self._buffered_bytes - take)
                    self._played_bytes += take
                    if take < len(chunk):
                        # Preserve exact PCM order for the next callback.
                        self._chunks.appendleft(chunk[take:])
                        break

            if (offset > new_offset and transition is not None
                    and transition.successor_key == self._active_turn):
                target[new_offset:offset] = transition.fade_in(
                    bytes(target[new_offset:offset]), now=callback_at + new_offset / (self.sample_rate * self.channels * 2))

            if offset > new_offset and self._active_turn and self._started_for_turn != self._active_turn:
                self._started_for_turn = self._active_turn
                playback_turn = self._active_turn
            if offset > new_offset and self._active_turn and self._first_rendered_key != self._active_turn:
                self._first_rendered_key = self._active_turn
                self._first_rendered_at = callback_at + new_offset / (self.sample_rate * self.channels * 2)
                first_rendered_turn = self._active_turn
                if self._first_enqueued_at is not None:
                    queue_to_submit_ms = max(0.0, (callback_at - self._first_enqueued_at) * 1000)
            if offset > new_offset:
                # Keep the wall-clock anchor at the last non-silent buffer
                # submitted to the device.  PortAudio continues invoking the
                # callback during an underrun; moving this anchor on every
                # silent callback would make the estimated hardware tail
                # stop advancing and ``wait_until_output_complete`` could
                # wait forever after the PCM queue became empty.
                self._last_callback_at = callback_at
            if self._active_turn:
                width = self.sample_rate * self.channels * 2
                self._render_points.append((dac_at, played_before))
                if new_offset:
                    self._render_points.append((dac_at + new_offset / width, played_before))
                self._render_points.append((dac_at + offset / width, self._played_bytes))
                self._render_points.append((dac_at + len(target) / width, self._played_bytes))
            self._last_callback_played_bytes = self._played_bytes

        if blocked_key and self.on_policy_blocked is not None:
            self.on_policy_blocked(blocked_key)

        if self.on_audio_frame:
            self.on_audio_frame(bytes(target))

        if (reference_callback or self.on_audio_rendered) and len(target) > 0:
            # The callback receives the complete buffer submitted to the
            # device, including zero-filled underrun samples.  AEC needs
            # those real silence positions to keep its reverse stream aligned
            # with the microphone clock; feeding only non-zero PCM would
            # compress time whenever the player underruns.
            try:
                rendered = bytes(target)
                if reference_callback:
                    reference_callback(rendered, dac_at)
                if self.on_audio_rendered:
                    self.on_audio_rendered(rendered)
            except Exception:
                logger.exception("audio.player_render_reference_failed")
        if playback_turn and self.on_playback_started:
            self.on_playback_started(playback_turn)
        if first_rendered_turn:
            logger.info(
                "audio.player_first_pcm_submitted key=%s resolved_device=%s sample_rate=%d channels=%d "
                "queue_to_submit_ms（首块入队至设备提交毫秒）=%.1f",
                first_rendered_turn,
                self._resolved_device,
                self.sample_rate,
                self.channels,
                queue_to_submit_ms,
            )

    def start(self) -> None:
        if self._stream is not None:
            return
        try:
            import sounddevice as sd  # type: ignore

            device = resolve_device(self.output_device, input_device=False)
            self._resolved_device = device
            self._dac_clock = CallbackClock()
            self._stream = sd.RawOutputStream(
                samplerate=self.sample_rate,
                channels=self.channels,
                dtype="int16",
                device=device,
                callback=self._callback,
                blocksize=max(1, self.sample_rate // 50),
            )
            latency = getattr(self._stream, "latency", None)
            if isinstance(latency, (int, float)) and latency >= 0:
                self._dac_latency = latency
            self._stream.start()
            logger.info(
                "audio.player_started device=%s resolved_device=%s sample_rate=%d channels=%d",
                self.output_device,
                device,
                self.sample_rate,
                self.channels,
            )
        except Exception as exc:
            self._stream = None
            logger.exception("audio.player_start_failed")
            raise AudioPlayerError(f"扬声器播放启动失败：{exc}") from exc

    def play_wake_cue(self, key: str) -> None:
        """播放本地提示音；调用方负责代次校验和正式播报的衔接。"""
        self.start()
        with self._queue_lock:
            self._abort_replacement_unlocked("wake_cue")
            if self._enqueued_bytes > self._output_estimated_bytes_unlocked(self._played_bytes):
                raise AudioPlayerError("唤醒提示音不能覆盖正在播放的音频或设备尾音。")
            self._render_points.clear()
            self._clear_unlocked()
            self._gated = True
            self._allowed_key = key
        self.enqueue(key, self._wake_cue_pcm)

    def enqueue(self, turn_id: str, pcm: bytes) -> None:
        if not pcm:
            return
        with self._queue_lock:
            if self._gated and turn_id != self._allowed_key:
                return
            if self._active_turn != turn_id:
                held_for_key = self._held_key == turn_id
                user_initiated = self._user_initiated_key == turn_id
                self._render_points.clear()
                self._clear_unlocked()
                self._active_turn = turn_id
                self._started_for_turn = None
                if held_for_key:
                    self._held_key = turn_id
                if user_initiated:
                    self._user_initiated_key = turn_id
            if not self._render_points:
                # Establish a zero-output anchor before the first PortAudio
                # callback.  An interruption can begin after enqueue but
                # before the callback runs; mapping that onset to the first
                # non-zero render point would overstate the heard prefix.
                self._render_points.append((time.monotonic(), self._played_bytes))
            if self._enqueued_bytes == 0:
                self._first_enqueued_at = time.monotonic()
            self._chunks.append(bytes(pcm))
            self._buffered_bytes += len(pcm)
            self._enqueued_bytes += len(pcm)
        logger.debug("audio.player_enqueue turn_id=%s bytes=%d buffered_ms=%d", turn_id, len(pcm), self.buffered_ms)

    def clear(self, turn_id: str | None = None) -> None:
        with self._queue_lock:
            if turn_id is not None and self._active_turn not in (None, turn_id):
                return
            self._abort_replacement_unlocked("cleared")
            self._clear_unlocked()
        logger.info("audio.player_cleared turn_id=%s", turn_id)

    def _clear_unlocked(self) -> None:
        self._playback_generation += 1
        self._chunks.clear()
        self._policy_blocked_key = None
        self._user_initiated_key = None
        self._first_enqueued_at = None
        self._stream_buffer_key = None
        self._stream_waiting = False
        self._stream_complete = False
        self._underrun_callbacks = 0
        self._underrun_ms = 0.0
        self._underrun_episodes = 0
        self._underrun_active = False
        self._buffered_bytes = 0
        self._enqueued_bytes = 0
        self._played_bytes = 0
        self._last_callback_played_bytes = 0
        self._active_turn = None
        self._started_for_turn = None
        self._last_callback_at = None
        self._last_device_output_time = None
        self._held_key = None
        self._paused_key = None

    async def wait_until_empty(self, timeout_seconds: float = 10.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while self.buffered_ms > 0 and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.02)
        if self.buffered_ms > 0:
            raise TimeoutError("PCM playback did not drain before its deadline")
        with self._queue_lock:
            key, enqueued, played = self._active_turn, self._enqueued_bytes, self._played_bytes
        logger.info("audio.player_drained key=%s enqueued_bytes=%d played_bytes=%d", key, enqueued, played)

    async def wait_until_output_complete(self, timeout_seconds: float = 10.0) -> None:
        """Wait for callback data and configured device tail to be output."""
        with self._queue_lock:
            active = self._active_turn
            generation = self._playback_generation
        remote_key = self._remote_active_key or active
        if remote_key is not None and self._remote_is_bound is not None and self._remote_is_bound(remote_key):
            if self._remote_output_waiter is None:
                raise PlaybackOutcomeUnknown("固定远端设备没有输出结算通道。",
                                             operation="wait_until_output_complete")
            await self._remote_output_waiter(remote_key, timeout_seconds)
            return
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        while True:
            with self._queue_lock:
                if generation != self._playback_generation:
                    raise AudioPlayerError("播放在输出完成前已停止或替换。")
                remaining = self._enqueued_bytes - self._output_estimated_bytes_unlocked(self._played_bytes)
                buffered = self._buffered_bytes
            if not buffered and remaining <= 0:
                return
            if loop.time() >= deadline:
                raise TimeoutError("播放未在期限内完成设备输出。")
            await asyncio.sleep(0.02)

    def stop(self) -> None:
        self.clear()
        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
            finally:
                stream.close()
        logger.info("audio.player_stopped")

    def reclock(self, sample_rate: int, *, on_rate_changed: Callable[[int], None] | None = None) -> bool:
        """reclock（原位置换设备时钟）：改变下行采样率但保留播放器实例。

        会话控制器、事务输出与语音管线在初始化时各自持有播放器引用，替换实例
        会让它们指向已停止的旧对象（音频入旧队列、进度读旧计数）。本方法只重开
        设备流，实例身份不变，因此不需要重新接线。

        队列里的字节按旧时钟采集，换时钟后无法继续按正确速度播放，因此会清空；
        调用方须先确认播放器空闲。未运行中的播放器只更新采样率，下次 start 生效。
        """
        rate = int(sample_rate)
        if rate <= 0:
            return False
        if rate == self.sample_rate:
            return False
        was_running = self._stream is not None
        if was_running:
            self.stop()
        else:
            self.clear()
        self.sample_rate = rate
        from .wake_cue import make_wake_cue
        self._wake_cue_pcm = make_wake_cue(rate, self.channels)
        if on_rate_changed is not None:
            on_rate_changed(rate)  # 在新设备回调开始前同步回声参考时钟。
        logger.info("audio.player_reclocked sample_rate=%d was_running=%s", rate, was_running)
        if was_running:
            self.start()
        return True
