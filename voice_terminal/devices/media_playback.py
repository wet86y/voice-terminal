"""Playback controls on the already authenticated, full-duplex media stream.

Commands are admitted in memory. Device results settle their captured owner;
journal I/O runs independently and never grants permission to execute again.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from collections import OrderedDict, deque
from copy import deepcopy
import logging
import time
import weakref
from typing import Any
from uuid import uuid4

from .contracts import PlaybackOutcomeUnknown, PlaybackReplacementResult
from .media_protocol import PROTOCOL_VERSION, MediaProtocolError
from .playback_samples import decode_playback_samples
from .. import request_audit

logger = logging.getLogger(__name__)

_SAFE_INTEGER = (1 << 53) - 1


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 128:
        raise ValueError("设备回执编号无效")
    return value


def _counter(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _SAFE_INTEGER:
        raise ValueError("设备回执整数无效")
    return value


class MediaControlQueue(asyncio.Queue):
    """Use the existing 16 control slots, prioritising playback over pongs."""

    def _put(self, value):
        if value.get("type") == "media.playback.command":
            # Preserve command order, while passing unrelated queued pongs.
            index = next((i for i, item in enumerate(self._queue)
                          if item.get("type") != "media.playback.command"), len(self._queue))
            self._queue.insert(index, value)
        else:
            self._queue.append(value)

    def put_nowait(self, value):
        if self.full() and value.get("type") == "media.playback.command":
            for item in tuple(self._queue):
                if item.get("type") != "media.playback.command":
                    self._queue.remove(item)
                    self.task_done()
                    break
        return super().put_nowait(value)

    def take_playback_nowait(self):
        if self._queue and self._queue[0].get("type") == "media.playback.command":
            return self.get_nowait()
        return None


@dataclass
class _Result:
    wire: dict
    fact: object = None


@dataclass
class _Command:
    wire: dict
    owner: tuple
    result: asyncio.Future
    task: asyncio.Task | None = None
    terminal: _Result | None = None
    admitted: bool = False
    terminal_persisted: bool = False


_IDENTITY = ("device_id", "core_session_id", "connection_generation", "executor_generation",
             "interaction_generation", "stream_id")
_RESULT_BASE = frozenset({"type", "protocol_version", "command_id", "operation", "playback_key", "outcome", *_IDENTITY})



def _parse_result(value: dict) -> _Result:
    """The only schema conversion of a newly received playback terminal."""
    if (not isinstance(value, dict) or value.get("type") != "media.playback.result"
            # Only result facts retain the deployed v6 schema. New commands,
            # audio and the media handshake still require the current version.
            or type(value.get("protocol_version")) is not int or value["protocol_version"] not in {6, PROTOCOL_VERSION}
            or not _RESULT_BASE.issubset(value)
            or set(value) - _RESULT_BASE - {"snapshot", "samples", "replacement", "paused", "error", "fields"}):
        raise MediaProtocolError("播放控制回执字段、类型或版本无效。")
    try:
        for name in ("command_id", "device_id", "core_session_id", "stream_id", "playback_key"):
            _identifier(value[name])
        for name in ("connection_generation", "executor_generation", "interaction_generation"):
            if _counter(value[name]) == 0:
                raise ValueError("设备代次必须为正数")
        operation, outcome = value["operation"], value["outcome"]
        if operation not in {"stop", "replace", "pause", "resume"} or outcome not in {"applied", "rejected", "unknown", "superseded"}:
            raise ValueError("操作或终态无效")
        if "error" in value and (not isinstance(value["error"], str) or not value["error"]
                                  or len(value["error"]) > 300 or "\0" in value["error"]):
            raise ValueError("错误摘要无效")
        fact = None
        if outcome == "applied":
            legacy = value["snapshot"]
            if (not isinstance(legacy, dict) or set(legacy) != {"playback_key", "enqueued_ms", "played_ms", "buffered_ms",
                    "output_estimated_ms", "started", "device_time_us", "precision"}
                    or legacy["playback_key"] != value["playback_key"]):
                raise ValueError("兼容快照结构或原播放键无效")
            samples = decode_playback_samples(value["samples"], value["playback_key"])
            if operation in {"stop", "replace"} and samples.terminal_reason is None:
                raise ValueError("原播放键尚无真实输出终态")
            snapshot = samples.snapshot()
            fact = snapshot
            if operation in {"pause", "resume"}:
                if type(value.get("paused")) is not bool:
                    raise ValueError("暂停回执缺少真实状态")
                fact = value["paused"] is (operation == "pause")
            elif operation == "replace":
                detail = value["replacement"]
                if not isinstance(detail, dict) or set(detail) != {"reason", "started_device_time_us",
                        "finished_device_time_us", "events_device_time_us", "attenuated_range_ms"}:
                    raise ValueError("替换终态缺少真实收尾范围")
                started = _counter(detail["started_device_time_us"])
                finished = _counter(detail["finished_device_time_us"])
                interval = detail["attenuated_range_ms"]
                if not isinstance(interval, (list, tuple)) or len(interval) != 2:
                    raise ValueError("替换衰减范围无效")
                start, end = map(_counter, interval)
                events = detail["events_device_time_us"]
                if not isinstance(events, dict) or finished < started or end < start:
                    raise ValueError("替换设备时间或衰减范围无效")
                event_times = {_identifier(name): _counter(moment) for name, moment in events.items()}
                fact = PlaybackReplacementResult(value["command_id"], snapshot, _identifier(detail["reason"]),
                    started, finished, event_times, (start, end))
        wire = deepcopy({key: item for key, item in value.items() if key != "fields"})
        return _Result(wire, fact)
    except (KeyError, TypeError, ValueError) as exc:
        raise MediaProtocolError(f"播放控制终态无效：{exc}") from exc


def _matches(command: dict, result: dict) -> bool:
    return all(result.get(name) == command.get(name) for name in ("protocol_version", *_IDENTITY, "operation", "playback_key", "command_id"))


class MediaPlaybackControl:
    RECENT_LIMIT = 64  # Same recent-result budget as PcmPlayer; never an action-admission gate.

    def __init__(self, identity: dict, *, revoke_source):
        self.identity = dict(identity)
        self.queue = MediaControlQueue(maxsize=16)
        self._revoke_source = revoke_source
        self._pending: dict[str, _Command] = {}
        self._commands: OrderedDict[str, _Command] = OrderedDict()
        self._owners: dict[tuple, _Command] = {}
        self._closed = False
        self.timeout_seconds = 5.0
        self.journal = None
        self.run_id = None
        self._archive: OrderedDict[str, tuple[dict | None, str | None, str, dict | None]] = OrderedDict()
        self._writer: asyncio.Task | None = None
        self._persistence: set[asyncio.Task] = set()
        self._settled = deque(maxlen=self.RECENT_LIMIT)

    def request(self, operation: str, key: str, *, successor_key: str | None = None,
                fade_ms: int = 0) -> asyncio.Task:
        owner = (operation, key, successor_key, fade_ms)
        previous = self._owners.get(owner)
        if previous is not None:
            return previous.task
        loop = asyncio.get_running_loop()
        command_id = uuid4().hex
        wire = {"type": "media.playback.command", "protocol_version": PROTOCOL_VERSION,
                **self.identity, "command_id": command_id, "operation": operation,
                "playback_key": key, "successor_playback_key": successor_key, "fade_ms": fade_ms}
        pending = _Command(wire, owner, loop.create_future())
        pending.result.playback_owner = weakref.ref(self)
        # An evicted observation has no waiter, but still must not raise an
        # unhandled-Future warning. Awaiting callers retain their own result.
        pending.result.add_done_callback(lambda future: None if future.cancelled() else future.exception())
        self._pending[command_id] = pending
        self._commands[command_id] = pending
        self._owners[owner] = pending
        if operation in {"stop", "replace"}:
            self._revoke_source(key, "原播放键已撤销，等待设备真实终态。")
        try:
            if self._closed:
                raise RuntimeError("原媒体连接已关闭。")
            self.queue.put_nowait(wire)
            pending.admitted = True
            self._audit(wire, "queued", host_monotonic_ns=time.monotonic_ns())
        except (asyncio.QueueFull, RuntimeError) as exc:
            pending.result.set_exception(self._unknown(command_id, operation, str(exc)))
            self._pending.pop(command_id, None)
        self._enqueue_archive(wire, self.run_id, "running" if pending.admitted else "unknown")

        async def terminal():
            try:
                result = await asyncio.wait_for(asyncio.shield(pending.result), self.timeout_seconds)
                if result.wire["outcome"] != "applied":
                    raise self._unknown(command_id, operation, result.wire.get("error", "设备未确认操作成功。"))
                return result.fact
            except TimeoutError as exc:
                self._enqueue_archive(wire, self.run_id, "unknown")
                raise self._unknown(command_id, operation, "原设备未按时确认，操作结果未知。") from exc
            finally:
                # Stop/replacement generations never execute twice. Pause and
                # resume can legitimately alternate on the same playback key.
                if operation in {"pause", "resume"} and self._owners.get(owner) is pending:
                    self._owners.pop(owner, None)

        pending.task = loop.create_task(terminal(), name=f"media-playback-{operation}-{command_id[:8]}")
        # Reuse the actual command's original receipt Future. Its observer may
        # time out while the captured owner still needs a later truthful fact.
        pending.task.playback_terminal = pending.result
        self._trim_recent()
        return pending.task

    def _trim_recent(self):
        while len(self._commands) > self.RECENT_LIMIT:
            command_id = next((key for key, item in self._commands.items()
                               if item.result.done() or item.task.done()), next(iter(self._commands)))
            old = self._commands.pop(command_id)
            self._pending.pop(command_id, None)
            if self._owners.get(old.owner) is old:
                self._owners.pop(old.owner, None)
            if not old.result.done():
                old.result.set_exception(self._unknown(command_id, old.wire["operation"], "原命令观察已有限退休，执行结果未知。"))
                self._enqueue_archive(old.wire, self.run_id, "unknown")

    def _unknown(self, command_id, operation, message):
        return PlaybackOutcomeUnknown(message, request_id=command_id,
                                      device_id=self.identity["device_id"], operation=operation)

    def accept_result(self, value: dict) -> bool:
        received_ns = time.monotonic_ns()
        if isinstance(value, dict):
            cached = self._commands.get(value.get("command_id"))
            if (cached is not None and cached.terminal is not None
                    and cached.terminal.wire == {key: item for key, item in value.items() if key != "fields"}):
                if cached.terminal_persisted:
                    self._remember_settled(cached.wire["command_id"], cached.terminal.wire)
                else:
                    self._enqueue_terminal(cached.wire, self.run_id, cached.terminal.wire)
                self._audit(cached.wire, "received", host_monotonic_ns=received_ns, duplicate=True)
                return False
        result = _parse_result(value)
        command_id = result.wire["command_id"]
        command = self._commands.get(command_id)
        if command is None:
            # A reconnect may carry the old stream's identity. Only the stored
            # original command can authorize a late journal correction.
            self._enqueue_archive(None, None, "recover", result.wire)
            return False
        if not command.admitted or not _matches(command.wire, result.wire):
            raise MediaProtocolError("播放控制回执不属于原设备、代次或播放键。")
        self._audit(command.wire, "received", host_monotonic_ns=received_ns)
        if command.terminal is not None:
            if command.terminal.wire != result.wire:
                if command.terminal.wire["outcome"] != "unknown":
                    raise MediaProtocolError("同一播放命令出现不同终态。")
                command.terminal = result
                command.terminal_persisted = False
                self._resolve_receipt(command, result)
            self._enqueue_terminal(command.wire, self.run_id, result.wire)
            return False
        command.terminal = result
        self._resolve_receipt(command, result)
        self._pending.pop(command_id, None)
        self._enqueue_terminal(command.wire, self.run_id, result.wire)
        return True

    @staticmethod
    def _audit(command, phase, **timings):
        fields = {name: command[name] for name in ("command_id", "playback_key", "operation", *_IDENTITY)}
        # Capture the business timestamp immediately; formatting and the
        # existing asynchronous audit sink run after this real-time call.
        asyncio.get_running_loop().call_soon(lambda: request_audit.write_record(
            "media_playback_control", phase=phase, **fields, **timings))

    def record_written(self, command_id: str, started_ns: int, finished_ns: int) -> None:
        command = self._commands.get(command_id)
        if command is not None:
            self._audit(command.wire, "written", write_started_ns=started_ns, write_finished_ns=finished_ns)

    @staticmethod
    def _resolve_receipt(command, result):
        # The same original Future also carries an unknown -> actual
        # correction; no second waitable or remote query is introduced.
        command.result.playback_resolution = result
        if not command.result.done():
            command.result.set_result(result)
        elif result.wire["outcome"] == "applied":
            observe = getattr(command.result, "playback_observer", None)
            if observe is not None:
                command.result.get_loop().call_soon(observe, command.result)

    def _enqueue_terminal(self, command, run_id, result):
        outcome = result["outcome"]
        status = "succeeded" if outcome == "applied" else "unknown" if outcome == "unknown" else "failed"
        self._enqueue_archive(command, run_id, status, result)

    def _enqueue_archive(self, command, run_id, status, result=None):
        if self.journal is None:
            return
        command_id = command["command_id"] if command is not None else result["command_id"]
        previous = self._archive.get(command_id)
        if previous is not None and previous[3] is not None and result is None:
            return  # An observation timeout cannot replace a real queued terminal.
        self._archive[command_id] = (command, run_id, status, result)
        if len(self._archive) > self.RECENT_LIMIT:
            retired, _ = self._archive.popitem(last=False)
            logger.error("device.media_archive_retired command_id=%s result=unknown", retired)
        if self._writer is None or self._writer.done():
            self._writer = asyncio.create_task(self._write_archive(), name="media-playback-journal")
            self._persistence.add(self._writer)
            self._writer.add_done_callback(self._persistence.discard)

    async def _write_archive(self):
        try:
            while self._archive:
                command_id, (command, run_id, status, result) = self._archive.popitem(last=False)
                try:
                    if command is None:
                        original = await asyncio.to_thread(self.journal.media_control, command_id)
                        if original is None:
                            continue
                        record, command = original
                        if not _matches(command, result):
                            logger.warning("device.media_late_identity_mismatch command_id=%s", command_id)
                            continue
                        run_id = record.run_id
                        outcome = result["outcome"]
                        status = "succeeded" if outcome == "applied" else "unknown" if outcome == "unknown" else "failed"
                    saved = await asyncio.to_thread(self.journal.record_media_control, command, run_id,
                                                    status=status, result=result)
                    if saved and result is not None:
                        current = self._commands.get(command_id)
                        if current is not None and current.terminal is not None and current.terminal.wire == result:
                            current.terminal_persisted = True
                        self._remember_settled(command_id, result)
                except Exception:
                    logger.exception("device.media_playback_persistence_failed command_id=%s", command_id)
        finally:
            self._writer = None

    def _remember_settled(self, command_id, result):
        if result["outcome"] != "unknown" and command_id not in self._settled:
            self._settled.append(command_id)

    def take_settled_commands(self) -> list[str]:
        """Piggyback durable terminal acknowledgements on the existing clock request."""
        result = list(self._settled)
        self._settled.clear()
        return result

    def close(self):
        self._closed = True
        for command_id, command in tuple(self._pending.items()):
            if not command.result.done():
                command.result.set_exception(self._unknown(command_id, command.wire["operation"],
                                                          "原媒体连接已结束，播放结果未知。"))
                self._enqueue_archive(command.wire, self.run_id, "unknown")
        self._pending.clear()

    def request_stop_and_snapshot(self, key, *, fade_ms=0):
        return self.request("stop", key, fade_ms=fade_ms)

    def request_replacement(self, old_key, new_key, *, max_ms=600):
        return self.request("replace", old_key, successor_key=new_key, fade_ms=max_ms)

    async def stop_and_snapshot_confirmed(self, key):
        return await asyncio.shield(self.request_stop_and_snapshot(key))

    async def pause_confirmed(self, key):
        return await asyncio.shield(self.request("pause", key))

    async def resume_confirmed(self, key):
        return await asyncio.shield(self.request("resume", key))
