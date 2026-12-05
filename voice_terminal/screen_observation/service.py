"""运行时接入：当前交互客户端选路、周期切换及主语音请求冻结。"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

from .coordinator import ObservationCycle
from .transport import NativeObservationTransport, RemoteObservationTransport
from .clock import ObservationClock
from .archive import ObservationArchive, timestamp
from .storage import ObservationStorage
from .settings import ScreenObservationConfig
from .stream import ObservationStreamHub

logger = logging.getLogger(__name__)


class ScreenObservationService:
    def __init__(self, owner, root: Path):
        self.owner, self.root = owner, root
        self.cycle = None
        self.target = None
        self.task = None
        self.error = None
        self._generation = 0
        self._selection_revision = 0  # 后发的目标选择优先，包括再次选择当前目标。
        self._closing = set()
        self._retry_at = 0.
        self._failures = 0
        self._external = {}
        self._external_keys = {}
        self._lease_reaper = None
        self._region = None
        self._monitor_id = None
        self._window = None  # 当前观察周期绑定的窗口身份，来源为执行层。
        self._requested_episode_id = None  # _requested_episode_id（模型主动开启持续观察的语音周期，不持久化）。
        self._attention_points = {}  # _attention_points（按名称管理的多个关注目标及时间参照）。
        self._baseline = None  # 当前观察段首张就绪拼图，不等待字幕。
        self._retained_history = ()
        self._retained_history_version = 0
        self._ready_points = None
        self._recalls = {}  # _recalls（仅等待下一次请求消费的召回材料）。
        self._recall_revisions = {}
        self._request_view = None  # _request_view（本次冻结图片视图，不进入累计历史）。
        self._archive = None  # _archive（持续语音回合共用的成品库）。
        self._archive_context = None
        self._retained = {}  # _retained（已结束采集但尚可消费的观察段）。
        self._voice_session_id = None
        self._retired_archives = set()
        self._audio_delivered = {}  # 已交付图片到冻结字幕版本，用于迟到字幕随原图补交。
        self._audio_delivered_subtitles = {}  # 实际已交付的字幕身份，防止后台初次快照重复补交。
        self._subtitle_pending = {}  # 超出当前图片预算的补交继续等待普通请求。
        self._maintenance = None
        self._reference_images = {}
        self._reference_revision = 0
        self._reference_task = None
        self._reference_notify = False
        self.streams = ObservationStreamHub()

    @property
    def enabled(self):
        """enabled（功能授权）：设置只允许模型使用，不代表已经开始采集。"""
        return bool(getattr(getattr(getattr(self.owner, 'config', None), 'screen_observation', None), 'enabled', False))

    async def control(self, episode, operation, *, target=None, window=None, route=None, region=None, monitor_id=None, device_id=None):
        """主语音工具控制；停止不修改设置授权，开启不能绕过设置关闭。"""
        current_id = getattr(getattr(self.owner, 'conversation', None), 'conversation_id', episode.episode_id)
        if current_id != episode.episode_id:
            raise RuntimeError('持续观察控制不属于当前正在运行的语音会话')
        if operation in ('status', 'stop'):
            if any(item is not None for item in (target, window, route, region, monitor_id, device_id)):
                raise ValueError("状态与停止作用于当前周期，无需观察目标")
            cycle = self.active_cycle()
            requested_id = self._requested_episode_id
            if ((cycle is not None and getattr(cycle, 'voice_session_id', None) != episode.episode_id)
                    or (requested_id is not None and requested_id != episode.episode_id)):
                raise RuntimeError('持续观察控制不属于当前观察周期的语音会话')
        if operation == 'status':
            return self.status()
        if operation == 'stop':
            self._requested_episode_id = None
            await self._retain_capture()
            return self.status()
        if operation != 'start':
            raise ValueError('持续观察控制仅支持start（开启）、stop（退出）或status（状态）')
        if not self.enabled:
            raise RuntimeError('持续观察功能已在设置中关闭，模型不能自行授权开启')
        if (episode.closed or episode.input_scope_closed or not episode.episode_id
                or not self.owner.state.listening or self.owner.state.input_owner != 'asr'):
            raise RuntimeError('仅能在当前已唤醒的语音运行周期中开启持续观察')
        _, lease = self.owner.device_registry.interaction_snapshot()
        connection = self.owner.device_registry.connection(lease.device_id) if lease else None
        if device_id is not None and (not lease or device_id != lease.device_id):
            raise RuntimeError('持续观察仅作用于当前交互设备，所选执行设备与交互设备不一致')
        if connection is None or not connection.connected:
            raise RuntimeError('当前交互客户端尚未连接，无法开启持续观察')
        if getattr(episode.provider, 'capabilities', {}).get('images') != 'files':
            raise RuntimeError('当前模型不支持官方图片附件观察')
        if region is not None:
            from .queries import validate_region
            region = validate_region(region)
            if window is None and target is None:
                raise ValueError("选区必须绑定到整屏或指定窗口")
        if monitor_id is not None and (target != "desktop" or not isinstance(monitor_id, str)
                                       or not 0 < len(monitor_id) <= 128):
            raise ValueError("显示器标识仅用于绑定整屏目标")
        self._selection_revision += 1
        if target is not None:
            if not isinstance(target, str) or not target.strip() or len(target) > 512 or window is not None or route is not None:
                raise ValueError("观察目标应为 desktop（整屏）或执行层可唯一识别的窗口标题")
            if target != 'desktop':
                # 主语音没有后台代理的短引用表。通过同一设备执行层解析完整标题，重名时不猜。
                generation, revision = self._generation, self._selection_revision
                from ..devices.window_observation import resolve_window_title
                window = await resolve_window_title(self.owner.execute_device_task, connection, target)
                if (self._generation != generation or self._selection_revision != revision
                        or getattr(getattr(self.owner, 'conversation', None), 'conversation_id', episode.episode_id) != episode.episode_id
                        or self.owner.device_registry.interaction_snapshot()[1] != lease
                        or self.owner.device_registry.connection(lease.device_id) != connection
                        or episode.closed or episode.input_scope_closed or not self.enabled):
                    raise RuntimeError("解析窗口期间观察周期或设备已变化")
                route = {"device_id": lease.device_id, "connection_generation": connection.connection_generation,
                         "executor_generation": connection.executor_generation}
        if window is not None:
            if (not isinstance(window, dict) or set(window) != {"window_id", "process_id", "class_name"}
                    or any(type(window[key]) is not int or not 0 < window[key] <= limit
                           for key, limit in (("window_id", 2**53 - 1), ("process_id", 2**32 - 1)))
                    or not isinstance(window["class_name"], str) or not 0 < len(window["class_name"]) <= 160):
                raise ValueError("指定窗口身份无效，请重新通过执行层观察")
            if (not isinstance(route, dict) or route.get("device_id") != lease.device_id
                    or any(type(route.get(k)) is not int or route[k] != getattr(connection, k)
                           for k in ("connection_generation", "executor_generation"))):
                raise RuntimeError("所选窗口不属于当前交互设备或连接已变化")
        if self._voice_session_id not in (None, episode.episode_id):
            self.invalidate()
        elif ((window is not None or target == 'desktop')
                and (self._window, self._region, self._monitor_id) != (window, region, monitor_id)):
            await self._retain_capture()
        if window is not None or target == "desktop":
            self._window = dict(window) if window else None
            self._region, self._monitor_id = region, monitor_id
        self._requested_episode_id = episode.episode_id
        if self.cycle is None and (self.task is None or self.task.done()):
            self._retry_at = 0.  # 显式开启可立即重试；自动心跳仍遵守失败退避。
        self.tick(episode)
        # 启动认证、时钟准备留在既有后台任务；正式回执如实返回 starting。
        if self.cycle is not None and not self.cycle.closed and self.cycle.state.get('state') == 'paused':
            task = asyncio.create_task(self.cycle.resume())
            self._closing.add(task)
            task.add_done_callback(self._closing.discard)
        return self.status()

    def tick(self, episode):
        """沿用主心跳；只排队设备控制任务，永不创建主模型请求。"""
        archive = self._current_archive()
        if archive is not None and (self._maintenance is None or self._maintenance.done()):
            self._maintenance = asyncio.create_task(self._maintain_storage(archive))
        if (not self.enabled or episode.closed or episode.input_scope_closed or not episode.episode_id
                or not self.owner.state.listening or self.owner.state.input_owner != "asr"):
            self.invalidate()
            return
        for retained in self._retained.values():
            if retained.audio is not None:
                retained.audio.schedule()
        if self._requested_episode_id != episode.episode_id:
            if self._requested_episode_id is not None or self.cycle is not None:
                self.invalidate()
            return
        registry = self.owner.device_registry
        _, lease = registry.interaction_snapshot()
        connection = registry.connection(lease.device_id) if lease else None
        target = (lease, connection)
        if lease is None or connection is None or not connection.connected:
            self.check_target()
            self._requested_episode_id = None
            return
        if self.target != target:
            if self.target is not None:
                self.check_target()
                return
            self._generation += 1
            self.target = target
            token = self._generation
            self.task = asyncio.create_task(self._start(target, token, episode))
            self.task.add_done_callback(lambda task: task.exception() if not task.cancelled() else None)
        elif self.cycle is not None and not self.cycle.closed:
            self.cycle.schedule_poll()
        elif (self.task is None or self.task.done()) and time.monotonic() >= self._retry_at:
            self.task = asyncio.create_task(self._start(target, self._generation, episode))
            self.task.add_done_callback(lambda task: task.exception() if not task.cancelled() else None)

    async def _start(self, target, token, episode):
        lease, connection = target
        cycle = archive = None
        provider = episode.provider
        try:
            if getattr(provider, "capabilities", {}).get("images") != "files":
                raise RuntimeError("当前模型不支持官方图片附件观察")
            self.root.mkdir(parents=True, exist_ok=True)
            if self._archive is None:
                config = getattr(getattr(self.owner, "config", None), "screen_observation", None)
                defaults = ScreenObservationConfig()
                storage = ObservationStorage(self.root,
                    memory_seconds=getattr(config, "memory_window_seconds", defaults.memory_window_seconds),
                    memory_bytes=getattr(config, "memory_limit_mib", defaults.memory_limit_mib) * 1024 ** 2,
                    capacity_bytes=getattr(config, "archive_limit_mib", defaults.archive_limit_mib) * 1024 ** 2)
                self._archive = ObservationArchive(self.root, uuid4().hex,
                    capacity_bytes=storage.capacity_bytes, storage=storage)
                self._voice_session_id = episode.episode_id
                self._archive_context = (episode.ledger, provider)
            archive = self._archive
            options = {"window": dict(self._window)} if self._window is not None else {}
            if self._region is not None:
                options["region"] = dict(self._region)
            if self._monitor_id is not None:
                options["monitor_id"] = self._monitor_id
            if lease.device_id == "local":
                host = os.environ.get("VOICE_PROCESS_HOST")
                if not host:
                    raise RuntimeError("本机持续观察需要原生Windows客户端宿主")
                transport = NativeObservationTransport(Path(host), self.root, **options)
            else:
                if "screen_capture" not in connection.capabilities:
                    raise RuntimeError("当前客户端不支持屏幕观察")
                transport = RemoteObservationTransport(self.owner.device_router,
                    self.streams, self.owner.device_registry,
                    lease.device_id, connection, lease=lease, **options)
            cycle = ObservationCycle(self.root, transport, episode.ledger.secondary_mailbox,
                device_id=lease.device_id,
                clock=ObservationClock(),
                archive=archive, capacity_bytes=archive.capacity_bytes,
                audio_admission=self._audio_admission,
                on_transcript=self._transcript_ready,
                on_major=lambda: episode._wake("SCREEN_OBSERVATION_READY"),
                on_settled=lambda: getattr(episode, "pending", set()).discard("SCREEN_OBSERVATION_READY"),
                on_expire=None)
            cycle.voice_session_id = episode.episode_id
            cycle.on_ready = self._capture_ready
            await asyncio.to_thread(provider.begin_observation_cycle, archive.cycle_id)
            # 目录准备移出事件循环后，迟到完成不能重新激活已关闭的周期。
            if token != self._generation or self._archive is not archive:
                provider.retire_observation_cycle(archive.cycle_id)
                await cycle.close()
                return
            await cycle.start()
            if token != self._generation or episode.closed or episode.input_scope_closed:
                await cycle.close()
                return
            self.cycle = cycle
            for batch in cycle.pending_batches():
                if batch['received_ack']:
                    self._capture_ready(cycle, batch)
                    break
            self.error = None
            self._failures = 0
        except BaseException as error:
            if cycle is not None:
                await cycle.close()
            if self.cycle is None and not self._retained and archive is not None and self._archive is archive:
                if self._archive_context is not None:
                    self._expire(self._archive.cycle_id, *self._archive_context)
                await asyncio.to_thread(archive.close)
                if self._archive is archive:
                    self._archive = None
                    self._archive_context = None
            if isinstance(error, asyncio.CancelledError):
                raise
            if token == self._generation:
                self.error = str(error)[:240]
                self._failures = min(self._failures + 1, 6)
                self._retry_at = time.monotonic() + min(30., 2 ** (self._failures - 1))

    def _audio_admission(self):
        controller = getattr(self.owner, "controller", None)
        client = getattr(controller, "asr", None)
        if not getattr(client, "connected", False):
            return None
        allowed = controller.observation_audio_admission()
        if allowed is False and not self.owner.config.audio_enhancements.dual_pass:
            return None
        return (client.url, allowed) if allowed is not None else None

    def _expire(self, cycle_id, ledger, provider):
        if cycle_id in self._retired_archives:
            return
        self._retired_archives.add(cycle_id)
        if self.cycle is not None and self.cycle.cycle_id == cycle_id:
            self._attention_points = {}
            self._recalls.clear()
            self._request_view = None
        if ledger._model_generation is not None:
            ledger._model_generation.expire_cycle(cycle_id)
        retire = getattr(provider, "retire_observation_cycle", None)
        if callable(retire):
            retire(cycle_id)
        current = self.owner.llm
        if current is not provider and callable(getattr(current, "retire_observation_cycle", None)):
            current.retire_observation_cycle(cycle_id)
        shadow = getattr(self.owner, "shadow_session", None)
        client = getattr(shadow, "client", None)
        if client is not None:
            task = asyncio.create_task(self._retire_dsh(client, cycle_id))
            self._closing.add(task)
            task.add_done_callback(self._closed)

    async def _retire_dsh(self, client, cycle_id):
        for attempt in range(3):
            try:
                await client.retire_observation_cycle(cycle_id)
                return
            except Exception as error:
                if attempt < 2:
                    await asyncio.sleep(.8 * 2 ** attempt)
                else:
                    logger.warning("dsh.observation_retire_failed cycle_id=%s error_type=%s",
                                   cycle_id, type(error).__name__)

    def check_target(self):
        """设备租约通知立即失效旧周期；无关设备连接变化不重置当前观察。"""
        if self.target is None:
            return
        _, lease = self.owner.device_registry.interaction_snapshot()
        connection = self.owner.device_registry.connection(lease.device_id) if lease else None
        if self.target != (lease, connection):
            cycle, self.cycle = self.cycle, None
            if cycle is not None:
                if self._archive is None:
                    self._archive = cycle.archive
                    self._voice_session_id = getattr(cycle, "voice_session_id", None)
                    cycle._owns_archive = False
                cycle.capture_stopped = True
                self._retained[cycle.cycle_id] = cycle
                if isinstance(cycle.state.get("audio"), dict):
                    cycle.state["audio"] = {**cycle.state["audio"], "state": "ended"}
                abort = getattr(cycle.transport, "abort", None)
                if callable(abort):
                    abort()
                task = asyncio.create_task(cycle.transport.close())
                self._closing.add(task)
                task.add_done_callback(self._closed)
                if self._baseline is not None:
                    self._baseline = None
                    self._prepare_references(notify=False)
            self.target = None
            self._requested_episode_id = None

    def active_cycle(self, voice_session_id=None):
        """active_cycle（当前有效周期）：统一核对客户端、当前语音会话与调用方身份。"""
        self.check_target()
        cycle = self.cycle
        current_id = getattr(getattr(self.owner, "conversation", None), "conversation_id", None)
        if self._voice_session_id is not None and current_id not in (None, self._voice_session_id):
            self.invalidate()
            return None
        if (cycle is not None and not cycle.closed and current_id is not None
                and getattr(cycle, "voice_session_id", None) != current_id):
            self.invalidate()
            return None
        if (cycle is None or cycle.closed or (voice_session_id is not None
                and getattr(cycle, "voice_session_id", None) != voice_session_id)):
            return None
        return cycle

    async def control_capture(self, operation):
        """control_capture（界面采集控制）：仅暂停或恢复已有周期，不授予或启动陪伴。"""
        if operation not in ("pause", "resume", "status"):
            raise ValueError("观察控制仅支持pause（暂停）、resume（恢复）或status（状态）")
        if operation != "status":
            cycle = self.active_cycle()
            if cycle is None:
                raise RuntimeError("当前没有正在运行的观察周期")
            await getattr(cycle, operation)()
        return self.status()

    def query_observation(self, *, voice_session_id=None, **parameters):
        """query_observation（时间召回）：主语音与后台共用周期检查和查询，不消费图片。"""
        from .queries import observation_query
        if self.bound_archive(voice_session_id) is None:
            raise ValueError("当前观察周期没有可召回的图片")
        return observation_query(self, **parameters)

    def query(self, **parameters):
        archive = self._current_archive()
        result = archive.query(**parameters)
        assets = [self._with_subtitles(row) for row in result["assets"]]
        transcripts = { (row.get("capture_cycle_id"), row["sequence"]): row
            for asset in assets for row in asset["audio_transcripts"] }
        return {**result, "assets": assets, "cycle_id": archive.cycle_id,
                "device_id": self.cycle.device_id if self.cycle is not None else None,
                "capture_gaps": [deepcopy(row) for cycle in self._cycles()
                    for row in cycle.state.get("gap_ranges", [])],
                "audio_transcripts": list(transcripts.values()), "audio_transcript_total": len(transcripts),
                "audio_next_offset": None, "audio_gaps": [gap for asset in assets for gap in asset["audio_gaps"]]}

    def bind_provider(self, provider):
        if self._current_archive() is None:
            self.invalidate()
            self.error = None
            return
        if self._current_archive() is not None:
            if getattr(provider, "capabilities", {}).get("images") != "files":
                self.invalidate()
                self.error = "当前模型不支持官方图片附件，持续观察已停止"
            else:
                provider.begin_observation_cycle(self._current_archive().cycle_id)
                self._upload_reference_images(provider, self._current_archive())

    def invalidate(self, *, keep_request=False):
        self._generation += 1
        if not keep_request:
            self._window = None
            self._region = self._monitor_id = None
            self._requested_episode_id = None
        self.error = None
        self._attention_points = {}
        self._baseline = None
        self._retained_history = ()
        self._retained_history_version += 1
        manager = getattr(self.owner.history, '_model_generation', None)
        if manager is not None:
            manager.retained_frames = ()
            manager.retained_version = self._retained_history_version
            manager.observation_version += 1
            manager._clear_projection()
        self._ready_points = None
        self._recalls.clear()
        self._recall_revisions.clear()
        self._request_view = None
        self._reference_images.clear()
        self._reference_revision += 1
        self._reference_notify = False
        if self._reference_task is not None:
            self._reference_task.cancel()
        self.target = None
        self._retry_at = 0.
        self._failures = 0
        if self.task is not None and not self.task.done():
            self.task.cancel()
        self.task = None
        cycles = self._cycles()
        self.cycle = None
        self._retained = {}
        self._voice_session_id = None
        self._audio_delivered.clear()
        self._audio_delivered_subtitles.clear()
        self._subtitle_pending.clear()
        closing_cycles = []
        for cycle in cycles:
            cycle.invalidate()
            task = asyncio.create_task(cycle.close())
            closing_cycles.append(task)
            self._closing.add(task)
            task.add_done_callback(self._closed)
        archive, self._archive = self._archive, None
        if archive is not None:
            if self._archive_context is not None:
                self._expire(archive.cycle_id, *self._archive_context)
            archive.invalidate()
            async def collect():
                await asyncio.gather(*closing_cycles, return_exceptions=True)
                await asyncio.to_thread(archive.close)
            task = asyncio.create_task(collect(), name="observation-archive-close")
            self._closing.add(task)
            task.add_done_callback(self._closed)
        self._archive_context = None

    def _cycles(self):
        return list({cycle.cycle_id: cycle for cycle in
            [*self._retained.values(), self.cycle] if cycle is not None and not cycle.closed}.values())

    def _current_archive(self):
        return self._archive or (self.cycle.archive if self.cycle is not None and not self.cycle.closed else None)

    def bound_archive(self, voice_session_id=None):
        """bound_archive（当前语音回合成品库）：采集停止后仍可回看，跨回合不可访问。"""
        self.active_cycle()
        expected = self._voice_session_id or getattr(self.cycle, "voice_session_id", None)
        if voice_session_id is not None and expected is not None and voice_session_id != expected:
            return None
        return self._current_archive()

    @property
    def has_materials(self):
        return self.bound_archive() is not None

    async def _maintain_storage(self, archive):
        try:
            await asyncio.to_thread(archive.storage.maintain)
        except (OSError, BufferError) as error:
            if archive is self._current_archive():
                self.error = f"观察成品迁移失败：{error}"
                if self.cycle is not None:
                    self.cycle.storage_full = True
                    try:
                        await self.cycle.pause()
                    except Exception:
                        self.error += "；客户端暂停尚未确认"
        except RuntimeError:
            pass  # 回合结束已经关闭存储；旧维护任务不能恢复材料。

    async def _retain_capture(self):
        """切换观察目标只结束采集；同一持续语音回合继续持有原图和字幕。"""
        cycle = self.cycle
        if cycle is None:
            return
        await cycle.finish_capture()
        self._baseline = None
        self._prepare_references(notify=False)
        self._retained[cycle.cycle_id] = cycle
        self.cycle = None
        self.target = None
        self._generation += 1

    def _closed(self, task):
        self._closing.discard(task)
        if not task.cancelled():
            task.exception()

    def _capture_ready(self, cycle, batch):
        if self._baseline is None and batch['assets'] and cycle is self.cycle:
            row = batch['assets'][0]
            self._baseline = {'point_key': '__segment_start__', 'focus': '观察段起始画面', 'asset': deepcopy(row)}
            self._reference_images[row['asset_id']] = cycle._encoded[row['asset_id']]
            self._prepare_references(notify=False)

    def freeze(self, request_id, secondary_context):
        """检查点只认领已经接收并编码的版本。"""
        archive = self._current_archive()
        if archive is None:
            return []
        self._promote_subtitles()
        points = deepcopy(self._ready_points or [])
        for point in points:
            if point.get("asset") and point["asset"]["asset_id"] not in self._reference_images:
                point.pop("asset")
        recalls = {key: rows for key, rows in self._recalls.items()
                   if all(row["asset_id"] in self._reference_images for row in rows)}
        recall_revisions = {key: self._recall_revisions.get(key, 0) for key in recalls}
        ready_subtitles = {asset['asset_id']: asset for key, rows in recalls.items()
                           if key.startswith('subtitle:') for asset in rows if 'audio_transcripts' in asset}
        selected = []
        images = dict(self._reference_images)
        for cycle in self._cycles():
            bound = max((row["payload"]["through_seq"] for row in secondary_context.values()
                         if row.get("kind") == "screen_observation"
                         and row.get("payload", {}).get("cycle_id") == cycle.cycle_id),
                        default=cycle.consumed_through)
            for batch in cycle.pending_batches():
                if batch["through_seq"] > bound or not batch["received_ack"]:
                    break
                selected.append((cycle, batch))
                images.update(cycle._encoded)
                self.owner.history.commit_screen_observation(batch)
                cycle.mark_projected(batch["request_id"])
        subtitle_snapshots = {}  # 同图同时作为参照、新图和召回时只冻结一次字幕版本。
        def frozen_asset(asset):
            identity = asset["asset_id"]
            if identity not in subtitle_snapshots:
                prepared = self._with_subtitles(asset)
                if identity in ready_subtitles:
                    prepared.update({key: deepcopy(value) for key, value in ready_subtitles[identity].items()
                                     if key in ('audio_from', 'audio_to', 'audio_transcripts', 'audio_status', 'audio_gaps')})
                subtitle_snapshots[identity] = {**prepared, "data": images[identity]}
            return deepcopy(subtitle_snapshots[identity])
        for point in points:
            if point.get("asset"):
                point["asset"] = frozen_asset(point["asset"])
        self._request_view = {"cycle_id": archive.cycle_id, "request_id": request_id,
            "points": points,
            "assets": [frozen_asset(asset) for _, batch in selected for asset in batch["assets"]],
            "recalled": [{**frozen_asset(asset), 'delivery_source': '转写补交' if key.startswith('subtitle:') else '应工具调用返回'}
                         for key, row in recalls.items() for asset in row],
            "recall_keys": list(recalls), "recall_revisions": recall_revisions}
        return [batch["request_id"] for _, batch in selected]

    def consume(self, batch_ids):
        latest_subtitles = {}
        if self._request_view is not None:
            for asset in self._request_view["assets"] + self._request_view["recalled"]:
                latest_subtitles[asset["asset_id"]] = self._with_subtitles(asset)["audio_transcripts"]
        for cycle in self._cycles():
            for identity in batch_ids:
                if identity in cycle._batches:
                    cycle.consume(identity)
            cycle.republish_pending()
        if self._request_view is not None:
            for asset in (self._request_view["assets"] + self._request_view["recalled"]):
                metadata = {key: deepcopy(value)
                    for key, value in asset.items() if key not in {"audio_transcripts", "audio_gaps", "audio_status", "data"}}
                self._audio_delivered[asset["asset_id"]] = metadata
                self._audio_delivered_subtitles.setdefault(asset["asset_id"], set()).update(
                    (line.get("capture_cycle_id", line.get("cycle_id")), line["sequence"])
                    for line in asset.get("audio_transcripts", []))
                archive = self._current_archive()
                if archive is not None:
                    frozen = {(line.get("capture_cycle_id", line.get("cycle_id")), line["sequence"])
                              for line in asset.get("audio_transcripts", [])}
                    prepared = {(line.get("capture_cycle_id", line.get("cycle_id")), line["sequence"])
                        for line in latest_subtitles.get(asset["asset_id"], [])}
                    if prepared - frozen:
                        self._subtitle_pending[asset["asset_id"]] = metadata
            for key in self._request_view["recall_keys"]:
                if self._recall_revisions.get(key, 0) == self._request_view["recall_revisions"].get(key, 0):
                    self._recalls.pop(key, None)
                    self._recall_revisions.pop(key, None)
        self._request_view = None

    def record_point(self, *, at, focus, point_key="default", operation="set", voice_session_id=None):
        """record_point（管理观察参照点）：按voice_session_id（调用会话）核验，同名更新、异名并存。"""
        archive = self.bound_archive(voice_session_id)
        if archive is None:
            raise RuntimeError("当前语音会话没有保留的观察材料")
        from .queries import _validate_query_parameters
        _validate_query_parameters('record_observation_point', {
            'at': at, 'focus': focus, 'point_key': point_key, 'operation': operation})
        key = point_key.strip()
        candidate = deepcopy(self._attention_points)
        if operation == "clear":
            if at or focus or key not in {"", "default"}:
                raise ValueError("clear（清空）时记录点名称、时间和关注目标应为空")
            candidate.clear()
        elif operation == "remove":
            if not key or at or focus:
                raise ValueError("remove（移除）需指定记录点名称，时间和关注目标为空")
            candidate.pop(key, None)
        elif operation == "set":
            if not key or len(key) > 64:
                raise ValueError("point_key（记录点名称）须为1至64个字符")
            point = {"point_key": key, "focus": focus.strip(), "at": at}
            if at:
                result = self.query_observation(voice_session_id=voice_session_id, at=at)
                if not result["assets"]:
                    raise ValueError("当前周期还没有已封定的拼图，不能设置图片记录点")
                point["asset"] = {key: value for key, value in result["assets"][0].items()
                                  if key not in {"audio_transcripts", "audio_gaps", "audio_status"}}
            if point["focus"] or point.get("asset"):
                candidate[key] = point
            else:
                candidate.pop(key, None)
        else:
            raise ValueError("记录点操作仅支持set（新增或更新）、remove（移除）、clear（清空）")
        changed = candidate != self._attention_points  # changed（是否发生状态变化），无变化不新增调度。
        if changed and operation == "set" and key in candidate:
            self._check_reference_budget(candidate, self._recalls)
        self._attention_points = candidate
        self._prepare_references()
        return {"cycle_id": archive.cycle_id, "changed": changed, "attention_points": self._point_statuses()}

    def _point_statuses(self):
        from .attention import full_time
        results = []
        for point in self._attention_points.values():
            result = {key: point.get(key, "") for key in ("point_key", "focus", "at")}
            if result['at']:
                result['at'] = full_time(result['at'])
            if point.get("asset"):
                row = point["asset"]
                result.update(matched_from=full_time(row["from"]), matched_to=full_time(row["to"]),
                              match_distance_seconds=row.get("match_distance_seconds", 0))
                result["reference"] = {key: row[key] for key in ("asset_id", "bytes", "sha256", "from", "to")}
            results.append(result)
        return results

    def _check_reference_budget(self, points, recalls):
        """按既有请求硬容量校验；给新图及其他当前图片留空间，超限不修改原记录。"""
        from .attention import observation_frames
        from ..providers.request_limits import image_usage, MAX_IMAGES, MAX_TOTAL_IMAGE_BYTES
        history = [frame for frame in self.owner.history.model_context_messages()
                   if frame.get("context_kind") != "observation"]
        frames = observation_frames({"cycle_id": self._current_archive().cycle_id,
            "points": [*([self._baseline] if self._baseline else []), *points.values()],
            "recalled": [asset for row in recalls.values() for asset in row]})
        count, size = image_usage([*history, *frames])
        # 主调度预留8张其他图片，再至少留一张给新的观察，不以单图限制替代容量保护。
        if count > MAX_IMAGES - 9 or size > MAX_TOTAL_IMAGE_BYTES - 9 * 2 * 1024 ** 2:
            raise ValueError("参照和召回图片超过本次请求容量，请移除不再需要的记录点或缩小召回范围；已有记录点保持")

    def queue_recall(self, query_id, assets):
        """召回只进入下次请求；不回填累计历史，也不消费待观察队列。"""
        self.active_cycle()
        if self._current_archive() is None:
            raise RuntimeError("观察周期已结束")
        candidate = {**self._recalls, query_id: [{key: deepcopy(value) for key, value in asset.items()
            if key not in {"audio_transcripts", "audio_gaps", "audio_status"}} for asset in assets]}
        self._check_reference_budget(self._attention_points, candidate)
        self._recalls = candidate
        self._recall_revisions[query_id] = self._recall_revisions.get(query_id, 0) + 1
        self._prepare_references()

    def _prepare_references(self, *, notify=True):
        self._reference_revision += 1
        self._reference_notify |= notify
        if self._reference_task is None or self._reference_task.done():
            self._reference_task = asyncio.create_task(self._encode_references(), name="observation-references")

    async def _encode_references(self):
        while True:
            revision = self._reference_revision
            archive = self._current_archive()
            if archive is None:
                self._reference_images = {}
                return
            assets = {row["asset_id"]: row for row in [
                *([self._baseline['asset']] if self._baseline else []),
                *(point["asset"] for point in self._attention_points.values() if point.get("asset")),
                *(asset for rows in self._recalls.values() for asset in rows)]}
            try:
                # 字幕已有独立来源，不等本批冷图读取和编码结束才开始准备。
                for cycle in self._cycles():
                    selected = [row for row in assets.values()
                        if row.get("capture_cycle_id", row["cycle_id"]) == cycle.cycle_id]
                    if selected:
                        cycle.schedule_subtitles(selected)
                images = {identity: data for identity, data in self._reference_images.items() if identity in assets}
                for cycle in self._cycles():
                    images.update((identity, data) for identity, data in cycle._encoded.items() if identity in assets)
                missing = assets.keys() - images.keys()
                def encode():
                    from ..providers.request_encoding import prepare_image
                    with archive.lease(list(missing)) as rows:
                        return {row["asset_id"]: prepare_image(data) for row, data in rows}
                if missing:
                    images.update(await asyncio.to_thread(encode))
                if archive is not self._current_archive():
                    return
                if revision == self._reference_revision:
                    from .attention import observation_frames
                    from ..session.context_frames import ContextFrame
                    history = self.owner.history
                    points = deepcopy(list(self._attention_points.values()))
                    if self._baseline:
                        points.insert(0, deepcopy(self._baseline))
                    points = await asyncio.to_thread(sorted, points,
                        key=lambda point: point.get('asset', {}).get('to', float('-inf')))
                    for point in points:
                        if point.get('asset'):
                            point['asset']['data'] = images[point['asset']['asset_id']]
                    retained = [frame for frame in observation_frames({'cycle_id': archive.cycle_id, 'points': points})
                                if frame.get('context_lane') == 'history']
                    if revision != self._reference_revision or archive is not self._current_archive():
                        continue
                    if tuple(retained) != self._retained_history:
                        self._retained_history = tuple(retained)
                        self._retained_history_version += 1
                    await history.prepare_model_context()
                    if revision != self._reference_revision or archive is not self._current_archive():
                        continue
                    self._ready_points = points
                    self._reference_images = images
                    self._upload_reference_images(getattr(self.owner, "llm", None), archive)
                    cycle = self.cycle
                    if images and self._reference_notify and cycle is not None and not cycle.closed:
                        # 参照准备可能晚于工具返回所在检查点，复用二等信箱交付就绪机会。
                        cycle.mailbox.publish(source="screen_observation", kind="screen_observation_reference",
                            payload={"text": "屏幕参照图片已就绪。"}, scope=cycle.mailbox_scope, coalesce_key="references")
                    self._reference_notify = False
                    return
            except (OSError, RuntimeError) as exc:
                self.error = str(exc)[:240]
                return

    def _upload_reference_images(self, provider, archive):
        upload = getattr(provider, "upload_images", None)
        if callable(upload):
            upload([{"type": "image", "mime_type": "image/png", "data": self._reference_images[asset["asset_id"]],
                     "observation_cycle": archive.cycle_id, "attachment_id": asset["asset_id"]}
                    for point in self._attention_points.values() if (asset := point.get("asset"))
                    and asset["asset_id"] in self._reference_images])

    @property
    def preparation_pending(self):
        return (any(cycle.sequence > cycle.ready_through for cycle in self._cycles())
                or self._reference_task is not None and not self._reference_task.done())

    def request_frames(self):
        from .attention import observation_frames
        if self._current_archive() is None:
            return []
        return observation_frames(self._request_view, include_history=False)

    def request_snapshot(self):
        return deepcopy(self._request_view) if self._current_archive() is not None else None

    def commit_note(self, request_id, view, note):
        from .attention import observation_note
        note = observation_note(note)
        if (not note or not view or self._current_archive() is None
                or self._current_archive().cycle_id != view["cycle_id"]):
            return False
        sources = view.get("assets", []) + view.get("recalled", [])
        points = view.get("points", [])
        if not sources:
            return False
        recorded = self.owner.history.commit_observation_note(view.get("request_id") or request_id, note, view["cycle_id"],
            sources, "；".join(f'{point["point_key"]}：{point["focus"]}' for point in points if point.get("focus")),
            reference_sources=[point["asset"] for point in points if point.get("asset")])
        if recorded:
            self._prepare_references(notify=False)
        return recorded

    def _with_subtitles(self, row):
        row = deepcopy(row)
        cycle = next((item for item in self._cycles()
                      if item.cycle_id == row.get("capture_cycle_id", row["cycle_id"])), None)
        first, last = row.get("audio_from", row["from"]), row.get("audio_to", row["to"])
        data = cycle.subtitles(row) if cycle is not None else {
            "audio_from": first, "audio_to": last,
            "audio_transcripts": [],
            "audio_gaps": [], "audio_status": {"state": "retained"}}
        # 跨段的同设备台词仍须归属对应采集周期，避免切换应用后混入其他声音。
        data["audio_transcripts"] = [text for text in data["audio_transcripts"]
            if text.get("capture_cycle_id", text.get("cycle_id")) == row.get("capture_cycle_id", row["cycle_id"])]
        return {**row, **data}

    def _transcript_ready(self, transcript):
        assets = []
        for identity, asset in self._audio_delivered.items():
            if (asset.get("capture_cycle_id", asset["cycle_id"]) == transcript["cycle_id"]
                    and (transcript["cycle_id"], transcript["sequence"]) not in self._audio_delivered_subtitles.get(identity, ())
                    and transcript["from"] <= asset.get("audio_to", asset["to"])
                    and transcript["to"] >= asset.get("audio_from", asset["from"])):
                assets.append((identity, asset))
        if not assets:
            return
        cycle = next((item for item in self._cycles() if item.cycle_id == transcript["cycle_id"]), None)
        if cycle is None:
            return
        async def prepare():
            prepared = await cycle.prepare_subtitles([asset for _, asset in assets])
            if cycle.closed:
                return
            for identity, asset in assets:
                key = f"subtitle:{identity}"
                ready = {**asset, **prepared[identity]}
                ready['audio_transcripts'] = [line for line in ready['audio_transcripts']
                    if line.get('capture_cycle_id', line.get('cycle_id')) == asset.get('capture_cycle_id', asset['cycle_id'])]
                if key in self._recalls:
                    self._recalls[key] = [ready]
                    self._recall_revisions[key] = self._recall_revisions.get(key, 0) + 1
                else:
                    self._subtitle_pending[identity] = ready
            self._promote_subtitles()
        task = asyncio.create_task(prepare(), name="observation-late-subtitles")
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    def _promote_subtitles(self):
        changed = False
        for identity, asset in list(self._subtitle_pending.items()):
            key = f"subtitle:{identity}"
            candidate = {**self._recalls, key: [asset]}
            try:
                self._check_reference_budget(self._attention_points, candidate)
            except ValueError:
                break
            self._recalls = candidate
            changed = True
            self._recall_revisions[key] = self._recall_revisions.get(key, 0) + 1
            self._subtitle_pending.pop(identity, None)

        if changed:
            self._prepare_references(notify=False)

    def status(self):
        cycle = self.active_cycle()
        facts = {"enabled": self.enabled, "requested": self._requested_episode_id is not None}
        if self._window is not None:
            facts["window"] = dict(self._window)
        if self._region is not None:
            facts["region"] = dict(self._region)
        if self._monitor_id is not None:
            facts["monitor_id"] = self._monitor_id
        if cycle is not None:
            return {**cycle.status(), **facts, "cycle_id": cycle.archive.cycle_id,
                    "capture_cycle_id": cycle.cycle_id,
                    **({"attention_points": self._point_statuses()} if self._attention_points else {})}
        state = ('starting' if self.task is not None and not self.task.done() else 'error') if facts['requested'] else ('idle' if self.enabled else 'disabled')
        return {"state": state, "error": self.error, **facts,
                **({"cycle_id": self._archive.cycle_id, "archive": self._archive.status(),
                    "attention_points": self._point_statuses()} if self._archive is not None else {})}

    def pin_external(self, scope, request_id, cycle_id, asset_ids, budget_owner=None):
        """冻结DSH跨进程读取；作用域为语音会话、DSH会话和绑定代次。"""
        if (not isinstance(request_id, str) or not request_id or len(request_id) > 128
                or not isinstance(cycle_id, str) or not cycle_id or len(cycle_id) > 128
                or not isinstance(asset_ids, list) or not 1 <= len(asset_ids) <= 600
                or any(not isinstance(value, str) or not value or len(value) > 128 for value in asset_ids)):
            raise ValueError("外部观察读取范围无效")
        if budget_owner is not None and (not isinstance(budget_owner, str) or len(budget_owner) != 32
                                        or any(char not in '0123456789abcdef' for char in budget_owner)):
            raise ValueError("外部观察预算所有者无效")
        key = (scope, request_id)
        previous = self._external_keys.get(key)
        if previous in self._external:
            row = self._external[previous]
            if row["expires_at"] <= time.monotonic():
                self.release_external(scope, previous)
                raise RuntimeError("外部观察冻结请求已经过期")
            if row["cycle_id"] != cycle_id or row["assets"] != tuple(asset_ids) or row['budget_owner'] != budget_owner:
                raise ValueError("同一外部冻结请求不能更改范围")
            row["expires_at"] = time.monotonic() + 120
            return previous
        self.check_target()
        archive = self._current_archive()
        voice_id = self._voice_session_id or getattr(self.cycle, "voice_session_id", None)
        if archive is None or archive.cycle_id != cycle_id or voice_id != scope[0]:
            raise RuntimeError("外部读取的观察周期已结束")
        if len(self._external) >= 8:
            raise RuntimeError("外部观察读取租约已满")
        pin = archive.pin(asset_ids)
        held = pin.__enter__()
        try:
            budget = archive.reserve_external(budget_owner, asset_ids) if budget_owner is not None else 0
        except BaseException:
            pin.__exit__(None, None, None)
            raise
        token = uuid4().hex
        self._external[token] = {"scope": scope, "key": key, "cycle_id": cycle_id,
            "assets": tuple(asset_ids), "pin": pin, "reader": held, "expires_at": time.monotonic() + 120,
            "budget_owner": budget_owner, "budget_bytes": budget,
            "subtitles": [self._with_subtitles(held.rows[identity]) for identity in asset_ids]}
        self._external_keys[key] = token
        if self._lease_reaper is None or self._lease_reaper.done():
            self._lease_reaper = asyncio.create_task(self._reap_external())
        return token

    def external_info(self, scope, token):
        row = self._external[token]
        if row['scope'] != scope:
            raise ValueError('外部观察预算不属于当前绑定')
        return {'lease_id': token, 'dsh_budget_bytes': row['budget_bytes'], 'subtitles': deepcopy(row['subtitles'])}

    def read_external(self, scope, token, asset_id):
        row = self._external.get(token)
        if row is None or row["scope"] != scope or row["expires_at"] <= time.monotonic():
            raise RuntimeError("外部观察读取租约已失效")
        row["expires_at"] = time.monotonic() + 120
        return row["reader"].read(asset_id)

    def release_external(self, scope, token):
        row = self._external.get(token)
        if row is None:
            return
        if row["scope"] != scope:
            raise ValueError("外部观察租约不属于当前绑定")
        self._external.pop(token)
        self._external_keys.pop(row["key"], None)
        row["pin"].__exit__(None, None, None)

    async def _reap_external(self):
        while self._external:
            await asyncio.sleep(5)
            for token, row in list(self._external.items()):
                if row["expires_at"] <= time.monotonic():
                    self.release_external(row["scope"], token)

    async def close(self):
        starting = self.task
        self.invalidate()
        if starting is not None:
            await asyncio.gather(starting, return_exceptions=True)
        await asyncio.gather(*tuple(self._closing), return_exceptions=True)
        if self._reference_task is not None:
            await asyncio.gather(self._reference_task, return_exceptions=True)
        if self._maintenance is not None:
            await asyncio.gather(self._maintenance, return_exceptions=True)
        if self._lease_reaper is not None:
            self._lease_reaper.cancel()
            await asyncio.gather(self._lease_reaper, return_exceptions=True)
        for token, row in list(self._external.items()):
            self.release_external(row["scope"], token)
