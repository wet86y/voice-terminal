import asyncio
from contextvars import ContextVar

from voice_terminal.providers.image_uploads import PriorityUploads


def test_foreground_upload_passes_queued_background_and_cancellation_releases_capacity():
    async def scenario():
        priority = ContextVar('test-upload-priority', default=0)
        gate = PriorityUploads(2, priority.get)
        release = asyncio.Event()
        started = []
        async def upload(name, level, wait=False):
            token = priority.set(level)
            try:
                async with gate:
                    started.append(name)
                    if wait: await release.wait()
            finally:
                priority.reset(token)
        first = asyncio.create_task(upload('active-a', 1, True))
        second = asyncio.create_task(upload('active-b', 1, True))
        await asyncio.sleep(0)
        background = asyncio.create_task(upload('queued-background', 1))
        foreground = asyncio.create_task(upload('queued-foreground', 0))
        cancelled = asyncio.create_task(upload('cancelled', 0))
        await asyncio.sleep(0)
        cancelled.cancel()
        await asyncio.gather(cancelled, return_exceptions=True)
        release.set()
        await asyncio.gather(first, second, background, foreground)
        assert started.index('queued-foreground') < started.index('queued-background')
        assert 'cancelled' not in started
        assert gate.active == 0
        async with gate:
            assert gate.active == 1
    asyncio.run(scenario())
