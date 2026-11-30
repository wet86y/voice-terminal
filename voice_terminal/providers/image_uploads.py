"""PriorityUploads（图片上传门控）：最多双路，已排队主请求优先于后台摘要。"""
from __future__ import annotations

import asyncio
import heapq
import itertools


class PriorityUploads:
    def __init__(self, limit=2, priority=lambda: 0):
        self.limit = limit
        self.priority = priority
        self.active = 0
        self.waiters = []
        self.serial = itertools.count()

    async def __aenter__(self):
        future = asyncio.get_running_loop().create_future()
        heapq.heappush(self.waiters, (self.priority(), next(self.serial), future))
        self._pump()
        try:
            await future
        except BaseException:
            if future.done() and not future.cancelled():
                self.active -= 1
            self._pump()
            raise
        return self

    async def __aexit__(self, *_):
        self.active -= 1
        self._pump()

    def _pump(self):
        while self.waiters and self.active < self.limit:
            _, _, future = heapq.heappop(self.waiters)
            if future.done():
                continue
            self.active += 1
            future.set_result(None)
