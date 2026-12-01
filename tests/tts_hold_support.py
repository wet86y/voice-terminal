"""首帧前挂起的真实语音管线与内存音频夹具；生命周期和审计分别断言。"""
import asyncio
from types import SimpleNamespace

from voice_terminal.controller.episode_output import EpisodeSpeechOutput, SpeechHandle


async def tts_hold_before_first_pcm():
    class Session:
        bidi = False
        reusable = True
        generation_finished = True
        received_bytes = 0

        def __init__(self):
            self.started = asyncio.Event()
            self.start_release = asyncio.Event()
            self.audio_requested = asyncio.Event()
            self.sent = []

        async def start(self):
            self.started.set()
            await self.start_release.wait()

        async def send_text(self, text):
            self.sent.append(text)

        async def audio_chunks(self):
            self.audio_requested.set()
            yield b"\x01\x00"

        async def finish(self):
            return

        async def close(self):
            return

    class Tts:
        transport = "websocket"
        effective_scheduling = "direct"

        def __init__(self):
            self.session_instance = Session()

        def session(self, fresh=False):
            return self.session_instance

    class Player:
        sample_rate = 1000
        channels = 1
        buffered_ms = 0

        def __init__(self):
            self.held = []
            self.resumed = []
            self.enqueued = []

        def allow(self, key): pass

        def hold(self, key):
            self.held.append(key)
            return True

        def resume(self, key):
            self.resumed.append(key)
            return True

        def enqueue(self, key, pcm):
            self.enqueued.append((key, pcm))

        def progress(self, key):
            return {
                "key": key, "enqueued_ms": 0, "played_ms": 0,
                "buffered_ms": 0, "started": False,
                "output_estimated_ms": 0, "device_output_time": None,
            }

        async def wait_until_output_complete(self, timeout_seconds=10):
            return

    async def emit(*_args): pass
    async def log(*_args, **_kwargs): pass

    tts = Tts()
    player = Player()
    runtime = SimpleNamespace(
        gate=lambda _identity: None,
        emit=emit,
        log=log,
        user_speaking=False,
        closed=False,
        request_started_at=None,
    )
    controller = SimpleNamespace(
        tts=tts,
        player=player,
        options=SimpleNamespace(tts_pacing=False, tts_lead_ms=1, tts_local_buffer_ms=1),
        bridge_options={},
        _turn_timings={},
        _track=lambda task: task,
    )
    output = EpisodeSpeechOutput(controller)
    output.runtime = runtime
    output.loop = asyncio.get_running_loop()
    handle = SpeechHandle(output, ("episode", "request"), "turn", 0, "calm")
    handle.task = asyncio.current_task()
    output.handle = handle
    output._handles_by_token[handle.workspace.token] = handle

    async def deltas():
        yield "测试"
        yield None

    running = asyncio.create_task(
        output._play_stream(handle.workspace, handle.workspace.token, deltas(), speech_id=handle.speech_id)
    )
    await tts.session_instance.started.wait()
    runtime.user_speaking = True
    held_speech_id = output.hold_unplayed()
    tts.session_instance.start_release.set()
    await asyncio.sleep(0)
    await asyncio.sleep(.02)
    before = SimpleNamespace(sent=list(tts.session_instance.sent),
        audio_requested=tts.session_instance.audio_requested.is_set(), enqueued=list(player.enqueued))

    runtime.user_speaking = False
    output.release_held()
    await running
    await asyncio.sleep(0)
    return SimpleNamespace(before=before, held_speech_id=held_speech_id,
        speech_id=handle.speech_id, playback_key=handle.workspace.playback_key,
        sent=list(tts.session_instance.sent), audio_requested=tts.session_instance.audio_requested.is_set(),
        enqueued=list(player.enqueued), held=list(player.held), resumed=list(player.resumed))
