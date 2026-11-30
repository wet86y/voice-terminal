"""同步取得推理提交边界；发送动作先锁定，回执不阻塞模型。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from contextvars import ContextVar


class SpeechInferenceBoundary:
    def __init__(self, output):
        self.output = output
        self._new_speech = {}
        self._requests = set()
        self._changed = asyncio.Event()
        self._ticket = ContextVar("speech_inference_ticket", default=None)

    @property
    def current_ticket(self):
        return self._ticket.get()

    @property
    def frozen(self):
        return bool(self._requests)

    def authorize_new(self, handle):
        for identity, ids in self._new_speech.values():
            if identity == handle.identity:
                ids.add(handle.speech_id)
        self._changed.set()

    def _allowed(self, handle):
        return not self.frozen or bool(handle and all(
            handle.speech_id in self._new_speech[ticket][1]
            for ticket in self._requests))

    async def wait_ready(self, handle, valid):
        while valid():
            if self._allowed(handle):
                return True
            self._changed.clear()
            await self._changed.wait()
        return False

    @asynccontextmanager
    async def submission(self, handle, valid):
        yield await self.wait_ready(handle, valid)

    @asynccontextmanager
    async def request(self, identity):
        # 进入到 yield 之间不让出：已经在途的文本已由发送器同步锁定。
        ticket = object()
        token = self._ticket.set(ticket)
        self._requests.add(ticket)
        self._new_speech[ticket] = (identity, set())
        retain = getattr(self.output, "_retain_revision_window", None)
        retained = retain(ticket) if callable(retain) else None
        try:
            yield
        finally:
            release = getattr(self.output, "_release_revision_window", None)
            if callable(release):
                release(ticket, retained)
            self._requests.discard(ticket)
            self._new_speech.pop(ticket, None)
            self._changed.set()
            self._ticket.reset(token)
