"""Session-owned device reference material. Only ready snapshots enter a voice checkpoint."""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import time
from uuid import uuid4

from .material_capture import sample
from ..session.reference_materials import ReferenceMaterials

SECTIONS = ("overview", "windows", "apps", "displays", "cursor", "processes", "clipboard", "audio_outputs")
REFRESH_SECONDS = 5.0
READ_WINDOW = 0.4


@dataclass(frozen=True)
class Snapshot:
    revision: int
    captured_at: float
    value: dict


class DeviceMaterials:
    def __init__(self, runtime, references: ReferenceMaterials):
        self.runtime = runtime
        self.references = references
        self.scope = None
        self.passive = False
        self.named = set()
        self.targets = {}
        self.latest = {}
        self.pages = {}
        self.pending = {}
        self.errors = {}
        self.clips = {}
        self._watchers = {}
        self._retiring = set()
        self.directory = []
        self._revision = 0
        self._tick = None
        self._change = None
        self._automatic_generation = 0

    def start(self, scope):
        if self.scope == scope:
            return
        self.close()
        self.scope = scope
        self._watch_id = uuid4().hex
        self._loop = asyncio.get_running_loop()
        self.sync()

    def close(self):
        self.scope = None
        self._automatic_generation += 1
        for handle in (self._tick, self._change):
            if handle:
                handle.cancel()
        self._tick = self._change = None
        for task, _ in self.pending.values():
            task.cancel()
        self.pending.clear()
        self.latest.clear()
        self.pages.clear()
        self.errors.clear()
        self.clips.clear()
        self._release_watchers()
        self.targets.clear()
        self.named.clear()
        self.directory = []
        self.references.replace("device", [], read_action="read_research_card")

    def _release_watchers(self, device=None):
        for key, (connection, scope) in list(self._watchers.items()):
            if device is not None and key != device:
                continue
            self._watchers.pop(key, None)
            task = asyncio.create_task(sample(self.runtime, connection, "stop", scope))
            self._retiring.add(task)
            def finish(t):
                self._retiring.discard(t)
                if not t.cancelled():
                    t.exception()
            task.add_done_callback(finish)

    def configure(self, enabled):
        if self.passive == enabled:
            return
        if not enabled:
            self._release_watchers()
        self.passive = enabled
        self._automatic_generation += 1
        if self._tick:
            self._tick.cancel()
            self._tick = None
        if self.scope is not None:
            self.sync()

    def changed(self):
        if self.scope is not None and self._change is None:
            self._change = self._loop.call_soon_threadsafe(self.sync)

    def sync(self):
        self._change = None
        if self.scope is None:
            return
        self._expire_pages(time.monotonic())
        devices, _, active = self.runtime.device_registry.state_snapshot()
        sessions = getattr(self.runtime, "device_remote_sessions", None)
        online = {d.device_id: d for d in devices if d.connected and (
            d.device_id == "local" or sessions is None or sessions.is_connected(
                d.device_id, d.connection_generation, d.executor_generation))}
        targets = {k: d for k, d in online.items() if k in self.named or active and k == active.device_id}
        for key, connection in self.targets.items():
            if targets.get(key) != connection:
                self.clips.pop(key, None)
                self._release_watchers(key)
                for entry in list(self.pending):
                    if entry[0] == key:
                        self.pending.pop(entry)[0].cancel()
                for cache in (self.latest, self.errors, self.pages):
                    for entry in list(cache):
                        if entry[0] == key:
                            del cache[entry]
        self.targets = targets
        entries = []
        for d in devices:
            local = d.device_id == "local"
            connected = d.device_id in online
            caps = set(d.capabilities)
            if local and self.runtime._local_desktop_transport is not None:
                caps.update(("desktop_control", "desktop_materials", "terminal_control", "file_transfer"))
            screen = self.runtime.history.screen_capture
            if screen.config.enabled and screen.available_for(d.device_id):
                caps.add("screen_capture")
            else:
                caps.discard("screen_capture")
            supported = connected and "desktop_materials" in caps and (local or "file_transfer" in caps)
            available = [s for s in SECTIONS if s != "cursor" or "screen_capture" in caps] if supported else []
            summary = ("在线" if connected else "离线") + ("，当前交互设备" if active and active.device_id == d.device_id else "")
            summary += "。能力：" + "、".join(sorted(caps)) + "。可读：" + "、".join(available)
            win = self.latest.get((d.device_id, "overview"))
            front = next((w for w in win.value.get("windows", []) if w.get("foreground")), None) if win else None
            if front:
                summary += "。前台：" + str(front.get("title", ""))[:140]
            count = len(self.clips.get(d.device_id, ()))
            if count:
                summary += f"。剪贴板 {count} 条"
            rev = max((s.revision for (device, _), s in self.latest.items() if device == d.device_id), default=1)
            entries.append(dict(id=d.device_id, title="本机" if local else d.device_id, summary=summary,
                                revision=rev, has_body=bool(available), connected=connected,
                                capabilities=sorted(caps), sections=available))
        trust = getattr(self.runtime, "device_trust_store", None)
        if trust:
            known = {entry["id"] for entry in entries}
            for identity in trust.registered_ids():
                if identity not in known:
                    entries.append(dict(id=identity, title=identity, summary="已配对，离线", revision=1,
                                        has_body=False, connected=False, capabilities=[], sections=[]))
        self.directory = entries
        self.references.replace("device", entries, read_action="read_research_card")
        if self._tick is None and self.passive and any(self.available(k, "processes") for k in targets):
            self._periodic()

    def _periodic(self):
        self._tick = None
        if not self.scope or not self.passive or not self.targets:
            return
        self._tick = asyncio.get_running_loop().call_later(REFRESH_SECONDS, self._periodic)
        for d in self.targets.values():
            for section in ("processes", "cursor"):
                if self.available(d.device_id, section) and (d.device_id, section) not in self.pending:
                    self._request(d, section, explicit=False)

    def available(self, device, section):
        return any(entry["id"] == device and section in entry["sections"] for entry in self.directory)

    def select(self, device):
        d = self.runtime.device_registry.connection(device)
        if self.scope is None or d is None or not d.connected:
            raise ValueError("设备未连接或会话已结束")
        if device not in self.named or self.targets.get(device) != d:
            self.named.add(device)
            self.sync()
        return d

    @staticmethod
    def args(arguments):
        device, section = arguments.get("id"), arguments.get("section", "overview")
        if not isinstance(device, str) or not device or section not in SECTIONS:
            raise ValueError("设备资料编号或分项无效")
        offset, limit, revision = arguments.get("offset", 0), arguments.get("limit", 100), arguments.get("revision")
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 2500:
            raise ValueError("设备资料分页无效")
        if (revision is not None and (type(revision) is not int or revision < 0)) or (offset and not revision):
            raise ValueError("设备资料续页需要原修订")
        return device, section, offset, limit, revision

    def prepare(self, arguments):
        device, section, _, _, _ = self.args(arguments)
        d = self.select(device)
        if not self.available(device, section):
            raise ValueError("设备不具备该分项能力或屏幕图像已关闭")
        section = "overview" if section in ("apps", "displays", "windows") else section
        return self._request(d, section, explicit=True)

    def _request(self, connection, section, *, explicit):
        key = (connection.device_id, section)
        current = self.pending.get(key)
        if current and current[1] == connection:
            task = current[0]
            # Calls arriving before dispatch share the same physical acquisition.
            # An already-dispatched sample may have been taken before this read.
            if not explicit or not getattr(task, "sampling_started", False):
                return task
        scope, lifetime, generation = self.scope, self._watch_id, self._automatic_generation
        async def acquire():
            if current:
                await asyncio.gather(current[0], return_exceptions=True)
            if self.scope != scope or self._watch_id != lifetime or self.targets.get(key[0]) != connection:
                return
            if not explicit and (not self.passive or self._automatic_generation != generation):
                return
            asyncio.current_task().sampling_started = True
            try:
                watch_scope = f"{self._watch_id}:{generation}"
                if self.passive and (section == "clipboard" or section == "processes" and not explicit):
                    self._watchers[key[0]] = (connection, watch_scope)
                screen = self.runtime.history.screen_capture
                screen_generation = getattr(screen, "generation", 0)
                value = await sample(self.runtime, connection, section, watch_scope, passive=not explicit, watch=self.passive)
                if (self.scope != scope or self._watch_id != lifetime or self.runtime.device_registry.connection(key[0]) != connection
                        or self.targets.get(key[0]) != connection):
                    return
                if not explicit and (not self.passive or self._automatic_generation != generation):
                    return
                if section == "cursor":
                    if not screen.config.enabled or getattr(screen, "generation", 0) != screen_generation:
                        return
                    value["screen_generation"] = screen_generation
                for name, sub in value.pop("updates", {}).items():
                    self._publish(key[0], name, sub)
                self._publish(key[0], section, value)
                self.sync()
            except Exception as exc:
                if self.scope == scope and self._watch_id == lifetime and self.targets.get(key[0]) == connection:
                    self.errors[key] = str(exc)[:240]
        task = asyncio.create_task(acquire(), name="device-material-" + section)
        self.pending[key] = task, connection
        def done(finished):
            if self.pending.get(key, (None,))[0] is finished:
                self.pending.pop(key, None)
        task.add_done_callback(done)
        return task

    def _publish(self, device, section, value):
        key = (device, section)
        old = self.latest.get(key)
        if old is not None and value["captured_at"] < old.captured_at:
            return
        self.errors.pop(key, None)
        if section == "clipboard":
            history = self.clips.setdefault(device, deque(maxlen=20))
            for item in value["items"]:
                if not history or (item["captured_at"] >= history[-1]["captured_at"] and history[-1]["text"] != item["text"]):
                    history.append(item)
            value = {**value, "items": list(history)}
        if section in ("overview", "clipboard") and old is not None and all(
                old.value.get(k) == v for k, v in value.items() if k != "captured_at"):
            return
        self._revision += 1
        self.latest[key] = Snapshot(self._revision, value["captured_at"], value)

    async def read(self, arguments, *, reader="root"):
        task = self.prepare(arguments)
        if task is not None:
            await asyncio.wait({task}, timeout=READ_WINDOW)
        value, image = self.ready(arguments, reader=reader)
        if task is not None and not task.done():
            value["refresh_pending"] = True
        return value, image

    def _expire_pages(self, now):
        for key, (_, expires) in list(self.pages.items()):
            if expires <= now:
                del self.pages[key]

    def ready(self, arguments, *, reader="voice"):
        device, section, offset, limit, revision = self.args(arguments)
        key = (device, "overview" if section in ("windows", "apps", "displays") else section)
        connection = self.targets.get(device)
        if connection is None or self.runtime.device_registry.connection(device) != connection:
            raise ValueError("原设备已断开或代次已变化")
        if section == "cursor":
            screen = self.runtime.history.screen_capture
            if not screen.config.enabled:
                raise ValueError("屏幕图像已关闭")
            cached = self.latest.get(key)
            if cached and cached.value.get("screen_generation") != getattr(screen, "generation", 0):
                self.latest.pop(key, None)
        now = time.monotonic()
        self._expire_pages(now)
        snap = self.latest.get(key)
        if offset and (snap is None or revision != snap.revision):
            snap = self.pages.get((device, section, revision, reader), (None, 0))[0]
            if snap is None:
                raise ValueError("分页修订已失效，请从首页读取")
        out = {"source": "device", "id": device, "section": section}
        if snap is None:
            error = self.errors.get(key)
            return {**out, "status": "unavailable" if error else "preparing", **({"error": error} if error else {})}, None
        out.update(status="ready", revision=snap.revision, captured_at=snap.captured_at,
                   connection_generation=connection.connection_generation, executor_generation=connection.executor_generation)
        if key in self.errors:
            out["refresh_error"] = self.errors[key]
        data = snap.value
        if section == "cursor":
            return {**out, **data["facts"]}, data
        if section == "overview":
            return {**out, "window_count": len(data["windows"]), "displays": data["displays"],
                    "foreground": next((w for w in data["windows"] if w.get("foreground")), None)}, None
        if section == "apps":
            records = data["apps"]
        else:
            records = data[section] if section in ("windows", "displays") else data["items"]
            if section == "clipboard":
                records = list(reversed(records))
        page = records[offset:offset + limit]
        out.update(items=page, total=len(records))
        if offset + len(page) < len(records):
            out["next_offset"] = offset + len(page)
            self.pages[device, section, snap.revision, reader] = (snap, now + 120)
        else:
            self.pages.pop((device, section, snap.revision, reader), None)
        return out, None
