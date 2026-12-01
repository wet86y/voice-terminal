"""服务端观察周期：轻量信箱、接收事务与模型消费各自结算。"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from copy import deepcopy
from uuid import uuid4

from .archive import ObservationArchive, ObservationExpired
from .audio import ObservationAudio
from .. import request_audit


class ObservationCycle:
    """ObservationCycle（运行周期）：调用方复用400毫秒心跳，不创建模型调度器。"""

    def __init__(self, root, transport, mailbox, *, device_id, cycle_id=None,
                 on_major=None, on_expire=None, on_settled=None, capacity_bytes=1024 ** 3,
                 clock=None, audio_admission=None, storage=None, on_transcript=None, archive=None):
        self.cycle_id = cycle_id or uuid4().hex
        self.device_id = device_id
        self.transport, self.mailbox = transport, mailbox
        self._owns_archive = archive is None
        self.archive = archive or ObservationArchive(root, self.cycle_id, capacity_bytes=capacity_bytes, storage=storage)
        self.on_transcript = on_transcript
        self.on_major, self.on_expire = on_major, on_expire
        self.on_settled = on_settled
        self.clock = clock
        self.source = "screen_observation"
        self.mailbox_scope = mailbox.new_scope()
        self.sequence = self.received_through = self.consumed_through = self.major_through = 0
        self.ready_through = 0
        self.closed = False
        self.capture_stopped = False
        self._coverage = {}  # 采集段到上一次已封图的连续观察终点。
        self.state = {"state": "starting", "device_id": device_id, "cycle_id": self.cycle_id}
        self._batches = {}
        self._encoded = {}
        self._encoded_bytes = 0
        self._encoded_limit = 50 * 1024 ** 2  # 准备视图另有有界额度，不随主模型停顿无限增长。
        self.capacity_available = asyncio.Event()
        loop = asyncio.get_running_loop()
        self._capacity_callback = lambda: loop.call_soon_threadsafe(self.capacity_available.set)
        self.archive.storage.capacity_listeners.add(self._capacity_callback)
        self._subtitles = {}
        self._subtitle_rows = {}
        self._subtitle_revision = 0
        self._subtitle_versions = {}
        self._subtitle_pending = {}
        self._subtitle_task = None
        self.storage_full = False  # storage_full（周期库容量保护，普通语音继续运行）。
        self._lock = asyncio.Lock()
        self._polling = None
        self._gap_after = 0  # _gap_after（下一次缺口增量起点，未闭合条目会重复更新）。
        self._gap_ranges = {}
        self.audio = ObservationAudio(self, audio_admission) if audio_admission is not None else None
        self.transport.bind(self)

    async def start(self):
        try:
            self.state.update(await self.transport.open(self.cycle_id))
            if self.clock is not None:
                await self.clock.synchronize(self.transport, initial=True)
            self.transport.activate_receivers()
            return self.status()
        except BaseException:
            await self.close()
            raise

    def schedule_poll(self):
        """心跳只提交有界后台查询，不等待设备返回，不阻塞音频及主调度。"""
        if self.audio is not None and not self.closed:
            self.audio.schedule()
        if not self.closed and not self.capture_stopped and (self._polling is None or self._polling.done()):
            self._polling = asyncio.create_task(self._poll_and_preserve())
            self._polling.add_done_callback(lambda task: task.exception() if not task.cancelled() else None)

    async def _poll_and_preserve(self):
        # 沿用已有心跳做后台维护和空闲识别，不再向客户端轮询或拉取文件。
        if self.audio is not None and not self.closed:
            self.audio.schedule()
        try:
            await asyncio.to_thread(self.archive.storage.maintain)
            if self.clock is not None and self.clock.due() and not self.closed:
                await self.clock.synchronize(self.transport)
        except (OSError, RuntimeError) as error:
            if not self.closed:
                self.state["error"] = str(error)[:240]

    async def poll(self):
        return self.status()

    def receive_state(self, state):
        if self.closed or self.capture_stopped:
            return
        self._update_state(state)
        sequence = state.get("sequence", self.sequence)
        if type(sequence) is not int or sequence < 0:
            raise ValueError("客户端观察序号无效")
        # 状态与材料分路发送，较早准备的状态可能晚于材料接收。
        self.sequence = max(self.sequence, sequence)
        major = state.get("major_through", self.major_through)
        if type(major) is not int or not 0 <= major <= sequence:
            raise ValueError("重大变化确认序号无效")
        previous_major = self.major_through
        self.major_through = max(previous_major, major)
        if previous_major < major <= self.ready_through and major > self.consumed_through and callable(self.on_major):
            self.on_major()

    def _update_state(self, state):
        self.state.update(state)
        if self.storage_full:
            self.state.update(state="paused", pause_reason="archive_capacity",
                              error="周期临时图预算已满，已保留全部确认材料")
        gaps = state.get("gap_ranges")
        if isinstance(gaps, list):
            if self.clock is not None:
                gaps = self.clock.project_gaps(gaps)
            for row in gaps:
                identity = row.get("gap_id")
                if type(identity) is not int or identity <= 0:
                    raise ValueError("采集缺口序号无效")
                self._gap_ranges[identity] = deepcopy(row)
                if row.get("to") is not None:
                    self._gap_after = max(self._gap_after, identity + 1)
            self.state["gap_ranges"] = list(self._gap_ranges.values())

    def _publish(self):
        available = self.ready_through
        if self.storage_full:
            # 只撤下无法接收的轻量通知，不结算或删除客户端保留的真实帧。
            # 已进入周期库的待消费材料仍可通过普通4秒检查交付。
            for identity, row in self.mailbox.snapshot().items():
                if row.get("scope") == self.mailbox_scope:
                    self.mailbox.remove(identity)
        if available > self.consumed_through and not self.closed:
            self.mailbox.publish(source=self.source, kind="screen_observation",
                payload={"cycle_id": self.cycle_id, "through_seq": available,
                         "device_id": self.device_id}, scope=self.mailbox_scope,
                coalesce_key="confirmed")

    def republish_pending(self):
        """本次请求未能装入观察材料时，恢复仍待消费的轻量通知。"""
        self._ensure_open()
        self._publish()

    def _mark_ready(self, batch):
        previous = self.ready_through
        batch["received_ack"] = True
        self.ready_through = max(previous, batch["through_seq"])
        ready = getattr(self, 'on_ready', None)
        if callable(ready):
            ready(self, batch)
        self._publish()
        if previous < self.major_through <= self.ready_through and callable(self.on_major):
            self.on_major()

    async def receive_image(self, sequence, row, pixels):
        """长期图像流后台入库、编码后发布；主检查点只读取这个就绪水位。"""
        self._ensure_open()
        if sequence <= self.received_through:
            return
        from ..providers.request_encoding import prepare_image, image_prepared_size, prepared_size
        if self._encoded_bytes + image_prepared_size(len(pixels)) > self._encoded_limit:
            raise BufferError("观察请求视图已满，等待已有图片消费")
        if self.clock is not None:
            row, pixels = self.clock.project([(row, pixels)])[0]
        if row["cycle_id"] != self.archive.cycle_id:
            row = {**row, "capture_cycle_id": row["cycle_id"], "cycle_id": self.archive.cycle_id}
        segment = row.get("segment_id", "")
        row.setdefault("audio_from", self._coverage.get(segment, row["from"]))
        row.setdefault("audio_to", row["to"])
        row["device_id"] = self.device_id
        # 同一成品的接管与编码独立开始；发布仍以原件接管成功为前提，不再读回原件。
        metadata, image = await asyncio.gather(asyncio.to_thread(self.archive.add, row, pixels),
                                               asyncio.to_thread(prepare_image, pixels))
        encoded = {metadata["asset_id"]: image}
        self._ensure_open()
        self._coverage[segment] = row["audio_to"]
        self._subtitle_rows[metadata["asset_id"]] = metadata
        self.schedule_subtitles([metadata], notify=True)
        request_id = f"stream-{self.cycle_id}-{sequence}"
        self._batches[request_id] = {"request_id": request_id, "through_seq": sequence,
            "cycle_id": self.cycle_id, "assets": [metadata], "received_ack": True,
            "consumed": False, "projected": False}
        self._encoded.update(encoded)
        self._encoded_bytes += sum(prepared_size(value) for value in encoded.values())
        self.received_through = sequence
        self.sequence = max(self.sequence, sequence)
        self._mark_ready(self._batches[request_id])
        request_audit.write_record("observation_batch", request_id=request_id,
            cycle_ids=[self.cycle_id], device_id=self.device_id, through_seq=sequence,
            status="received", images=1, bytes=row["bytes"], frame_count=len(row["frames"]),
            capture_from=row["from"], capture_to=row["to"])

    def schedule_subtitles(self, rows, *, notify=False):
        """图片就绪不等待字幕库；已有代次保护合并迟到的字幕快照。"""
        self._subtitle_revision += 1
        revision = self._subtitle_revision
        self._subtitle_rows.update((row["asset_id"], row) for row in rows)
        for row in rows:
            key = row["asset_id"]
            previous = self._subtitle_pending.get(key)
            self._subtitle_versions[key] = revision
            self._subtitle_pending[key] = (row, notify or previous is not None and previous[1], revision)
        if self._subtitle_task is None or self._subtitle_task.done():
            self._subtitle_task = asyncio.create_task(self._prepare_pending_subtitles(), name="observation-subtitles")

    async def _prepare_pending_subtitles(self):
        while self._subtitle_pending and not self.closed:
            pending = self._subtitle_pending
            rows = [row for row, _, _ in pending.values()]
            versions = {key: revision for key, (_, _, revision) in pending.items()}
            notify = {key for key, (_, needed, _) in pending.items() if needed}
            self._subtitle_pending = {}
            try:
                prepared = await self.prepare_subtitles(rows, _register=False, _versions=versions)
                if not self.closed and callable(self.on_transcript):
                    # 图片消费后的初次快照也按原迟到字幕入口补交；参照刷新不重复通知。
                    lines = {(line["cycle_id"], line["sequence"]): line
                        for key, data in prepared.items() if key in notify
                        for line in data["audio_transcripts"]}
                    for line in lines.values():
                        self.on_transcript(line)
            except (OSError, RuntimeError) as error:
                if not self.closed:
                    self.state["subtitle_error"] = str(error)[:240]

    async def prepare_subtitles(self, rows=None, *, span=None, _register=True, _versions=None):
        if rows is not None and _register:
            self._subtitle_rows.update((row["asset_id"], row) for row in rows)
        selected = dict(self._subtitle_rows) if rows is None else {row["asset_id"]: row for row in rows}
        if span is not None:
            selected = {key: row for key, row in selected.items()
                if row.get("audio_from", row["from"]) <= span[1] and row.get("audio_to", row["to"]) >= span[0]}
        if _versions is None:
            self._subtitle_revision += 1
            _versions = {key: self._subtitle_revision for key in selected}
            self._subtitle_versions.update((key, version) for key, version in _versions.items() if key in self._subtitle_rows)
        states = {}
        for key, row in selected.items():
            first, last = row.get("audio_from", row["from"]), row.get("audio_to", row["to"])
            states[key] = (self.audio.snapshot_state(first, last) if self.audio is not None else
                {"audio_gaps": [], "audio_status": {"state": "unsupported"}})
        def prepare():
            result = {}
            for key, row in selected.items():
                first, last = row.get("audio_from", row["from"]), row.get("audio_to", row["to"])
                data = {**states[key], "audio_transcripts": self.archive.transcripts(first, last)}
                result[key] = {"audio_from": first, "audio_to": last, **data}
            return result
        prepared = await asyncio.to_thread(prepare)
        if not self.closed:
            self._subtitles.update((key, data) for key, data in prepared.items()
                if self._subtitle_versions.get(key) == _versions.get(key))
        return prepared

    def encode_assets(self, assets):
        """仅后台调用，原件读取及编码不进入模型装配。"""
        from ..providers.request_encoding import prepare_image
        with self.archive.lease([row["asset_id"] for row in assets]) as rows:
            return {row["asset_id"]: prepare_image(data) for row, data in rows}

    def consume(self, request_id):
        self._ensure_open()
        batch = self._batches[request_id]
        first_consumption = not batch["consumed"]
        batch["consumed"] = True
        for asset in batch["assets"]:
            value = self._encoded.pop(asset["asset_id"], None)
            if value is not None:
                from ..providers.request_encoding import prepared_size
                self._encoded_bytes -= prepared_size(value)
            pending = self._subtitle_pending.get(asset["asset_id"])
            if pending is not None and not pending[1]:
                self._subtitle_pending.pop(asset["asset_id"], None)
            self._subtitles.pop(asset["asset_id"], None)
            self._subtitle_rows.pop(asset["asset_id"], None)
            self._subtitle_versions.pop(asset["asset_id"], None)
        self.consumed_through = max(self.consumed_through, batch["through_seq"])
        if self.major_through <= self.consumed_through and callable(self.on_settled):
            self.on_settled()
        # 后到帧必须继续留在信箱。已有信箱版本的结算由主调度完成。
        self._publish()
        self.capacity_available.set()
        if first_consumption:
            request_audit.write_record("observation_batch", request_id=request_id,
                cycle_ids=[self.cycle_id], device_id=self.device_id, status="consumed",
                through_seq=batch["through_seq"], consumed_through=self.consumed_through,
                images=len(batch["assets"]))

    def pending_batches(self):
        self._ensure_open()
        return [deepcopy(batch) for batch in self._batches.values() if not batch["consumed"]]

    def mark_projected(self, request_id):
        """登记已进入模型投影的批次；资源提前封存不等于已投影或已消费。"""
        self._ensure_open()
        self._batches[request_id]["projected"] = True

    @contextmanager
    def images(self, asset_ids):
        self._ensure_open()
        with self.archive.lease(asset_ids) as rows:
            yield [{"type": "image", "mime_type": "image/png", "data": pixels,
                "observation_cycle": self.cycle_id, "attachment_id": row["asset_id"],
                "bytes": row["bytes"], "width": row["width"], "height": row["height"],
                "captured_at": row["from"], "time_range": [row["from"], row["to"]]}
                for row, pixels in rows]

    def query(self, **parameters):
        self._ensure_open()
        gaps = deepcopy(self.state.get("gap_ranges", []))
        from .archive import timestamp
        if parameters.get("at") is None and parameters.get("start") is not None and parameters.get("end") is not None:
            first, last = timestamp(parameters["start"]), timestamp(parameters["end"])
            gaps = [row for row in gaps if row["from"] <= last and (row.get("to") is None or row["to"] >= first)]
        return {**self.archive.query(**parameters), "cycle_id": self.cycle_id,
                "device_id": self.device_id, "capture_gaps": gaps,
                "capture_gap_count": self.state.get("gaps", 0),
                **(self.audio.query(**parameters) if self.audio is not None else {})}

    def subtitles(self, row):
        """subtitles（随图字幕）：按观察覆盖区间，不按单个代表帧取文字。"""
        first, last = row.get("audio_from", row["from"]), row.get("audio_to", row["to"])
        return deepcopy(self._subtitles.get(row["asset_id"], {
            "audio_from": first, "audio_to": last, "audio_transcripts": [], "audio_gaps": [],
            "audio_status": {"state": "pending" if self.audio is not None else "unsupported"}}))

    async def finish_capture(self):
        """finish_capture（结束一个采集段）：已封定材料继续属于当前语音回合。"""
        if self.closed or self.capture_stopped:
            return
        if self._polling is not None:
            await asyncio.gather(self._polling, return_exceptions=True)
        await self.pause()
        self.capture_stopped = True
        if isinstance(self.state.get("audio"), dict):
            self.state["audio"] = {**self.state["audio"], "state": "ended"}
        await self.transport.close()
        self.state["state"] = "retained"

    async def pause(self):
        async with self._lock:
            self._ensure_open()
            self._update_state(await self.transport.request("pause", gap_after=self._gap_after))
            self._ensure_open()

    async def resume(self):
        async with self._lock:
            self._ensure_open()
            if self.storage_full:
                raise BufferError("周期临时图预算已满，已保留材料；结束当前周期后可重新采集")
            self._update_state(await self.transport.request("resume", gap_after=self._gap_after))
            self._ensure_open()

    def invalidate(self):
        """先同步失效，随后等待在途控制结束；迟到结果不能重新入库。"""
        if self.closed:
            return
        self.closed = True
        if self.audio is not None:
            self.audio.invalidate()
        abort = getattr(self.transport, "abort", None)
        if callable(abort):
            abort()
        self.mailbox.invalidate(self.mailbox_scope)
        if self._owns_archive:
            self.archive.invalidate()
        self._batches.clear()
        self._encoded.clear()
        self._encoded_bytes = 0
        self._subtitles.clear()
        self._subtitle_rows.clear()
        self._subtitle_versions.clear()
        self._subtitle_pending.clear()
        if self._subtitle_task is not None and not self._subtitle_task.done():
            self._subtitle_task.cancel()
        self.capacity_available.set()
        self.archive.storage.capacity_listeners.discard(self._capacity_callback)
        self.state["state"] = "closed"
        if callable(self.on_expire):
            self.on_expire(self.cycle_id)

    async def close(self):
        self.invalidate()
        if self._subtitle_task is not None:
            await asyncio.gather(self._subtitle_task, return_exceptions=True)
        if self.audio is not None:
            await self.audio.close()
        async with self._lock:
            await self.transport.close()
        if self._owns_archive:
            await asyncio.to_thread(self.archive.close)

    def _ensure_open(self):
        if self.closed:
            raise ObservationExpired("观察周期已结束")

    def status(self):
        public = {key: deepcopy(value) for key, value in self.state.items() if key in {
            "state", "cycle_id", "device_id", "segment_id", "monitor_bounds", "gaps", "error",
            "pending", "frozen", "bytes", "pause_reason", "image_error", "audio_error",
            "image_receive_state", "audio_receive_state", "subtitle_error"}}
        return {**public, "confirmed_sequence": self.sequence,
                "received_through": self.received_through, "consumed_through": self.consumed_through,
                "archive": self.archive.status(),
                **({"audio": self.audio.status(self.state.get("audio"))} if self.audio is not None else {})}
