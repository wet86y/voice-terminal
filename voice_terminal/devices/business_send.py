"""同一设备文件出口的有界调度；反馈来自既有消费信用，不主动探测网络。"""
import asyncio
import time

SCREEN, SMALL, BULK = range(3)
DELIVERY_BYTES = 10 * 1024 * 1024
CREDIT_BATCH = 128 * 1024


class SendBudget:
    def __init__(self):
        self.active = [0, 0, 0]
        self.outstanding = 0
        self.window = 512 * 1024
        self.changed = asyncio.Event()
        self.started = time.monotonic()
        self.consumed = 0
        self.feedback = .004
        self.listeners = set()

    def notify(self):
        self.changed.set()
        for event in self.listeners:
            event.set()

    def activate(self, priority):
        self.active[priority] += 1
        self.notify()

    def deactivate(self, priority):
        self.active[priority] -= 1
        self.notify()

    async def reserve(self, priority, size):
        while True:
            self.changed.clear()
            sent = self.try_reserve(priority, size)
            if sent is not None:
                return sent
            await self.changed.wait()

    def try_reserve(self, priority, size):
        first = next((i for i, count in enumerate(self.active) if count), priority)
        window = self.window if priority == BULK else 1024 * 1024
        if priority > first or self.outstanding + size > window:
            return None
        if not self.outstanding:
            self.started, self.consumed = time.monotonic(), 0
        self.outstanding += size
        return time.monotonic()

    def release(self, size, sent=None):
        self.outstanding -= size
        if sent is not None:
            now = time.monotonic()
            self.feedback = self.feedback * .875 + (now - sent) * .125
            self.consumed += size
            if self.consumed >= 512 * 1024 and now > self.started:
                rate = self.consumed / (now - self.started)
                target = max(256 * 1024, min(1024 * 1024, int(rate * (self.feedback + .010))))
                self.window = (self.window * 3 + target) // 4
                self.started, self.consumed = now, 0
        self.notify()
