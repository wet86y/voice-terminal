"""Exercise the real local process and ASR transport using synthetic ADC frames."""
from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from voice_terminal.audio.input_process import AsrInputSourceError, ProcessAudioCapture, main as audio_main
from voice_terminal.audio.capture import AudioCapture
from voice_terminal.audio.processing import AudioPreprocessor
from voice_terminal.controller.turn_workspace import AudioFrame
from voice_terminal.devices.capture_router import SelectableCapturePort
from voice_terminal.process_host import interpreter_command

_FRAME_SAMPLES = 320


class _FixtureAdc:
    def __init__(self, **options):
        self.sample = 0
        self.started = 0.0

    async def start(self):
        self.started = time.monotonic()

    async def stop(self):
        pass

    async def read_frame(self):
        at = self.started + self.sample / 16000
        await asyncio.sleep(max(at - time.monotonic(), 0))
        pcm = b"\x05\x00" * _FRAME_SAMPLES
        frame = AudioFrame(pcm, self.sample, time.monotonic(), adc_at=at)
        self.sample = frame.end_sample
        return frame

    @property
    def diagnostics(self):
        return {"blocks": self.sample // _FRAME_SAMPLES}


class _FixtureAec(AudioPreprocessor):
    def __init__(self, **options):
        super().__init__(enabled=False, timed_reference=True)
        self.status = "READY"

    @property
    def available(self):
        return True

    @property
    def protected_interruption_available(self):
        return True

    def process(self, pcm, *, adc_at=None):
        assert adc_at is not None
        self.last_voice_activity = True
        return b"\x07\x00" * (len(pcm) // 2)


def _fixture_command(*arguments):
    return interpreter_command(sys.executable, "-B", "-X", "utf8", __file__, *arguments)


class _FixtureProcess(ProcessAudioCapture):
    def _command(self):
        return _fixture_command("capture")


async def _run_sink(destination: str):
    import websockets

    with Path(destination).open("w", encoding="utf-8", buffering=1) as log:
        async def receive(socket):
            async for message in socket:
                packet = json.loads(message)
                encoded = packet.pop("pcm_base64", None)
                if encoded is not None:
                    pcm = base64.b64decode(encoded)
                    packet.update(sample_count=len(pcm) // 2, first_byte=pcm[0])
                packet["received_at_ns"] = time.monotonic_ns()
                log.write(json.dumps(packet) + "\n")

        async with websockets.serve(receive, "127.0.0.1", 0) as server:
            print(server.sockets[0].getsockname()[1], flush=True)
            await asyncio.Future()


def _hold_core_gil(seconds):
    switch_interval = sys.getswitchinterval()
    sys.setswitchinterval(seconds + 1)
    try:
        start = time.monotonic_ns()
        until = start + int(seconds * 1_000_000_000)
        while time.monotonic_ns() < until:
            pass
        return start, time.monotonic_ns()
    finally:
        sys.setswitchinterval(switch_interval)


def test_portaudio_input_overflow_marks_next_frame_discontinuous(monkeypatch):
    async def verify():
        capture = AudioCapture(loop=asyncio.get_running_loop(), sample_rate=16000, channels=1,
                               block_ms=20, input_device=None, ring_buffer_ms=2000)
        clock = SimpleNamespace(currentTime=1.2, inputBufferAdcTime=1.1)
        pcm = bytes(_FRAME_SAMPLES * 2)
        capture._on_audio(pcm, _FRAME_SAMPLES, clock, None)
        capture._on_audio(pcm, _FRAME_SAMPLES, clock, SimpleNamespace(input_overflow=True))
        first = await capture.read_frame()
        following = await capture.read_frame()
        assert first.end_sample == following.start_sample
        assert not first.discontinuity_before and following.discontinuity_before

    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace())
    asyncio.run(verify())


def test_local_capture_wake_suffix_and_audio_continue_during_core_gil_stall(tmp_path):
    async def verify():
        wire = tmp_path / "source.ndjson"
        sink = await asyncio.create_subprocess_exec(
            *_fixture_command("sink", str(wire)), stdout=asyncio.subprocess.PIPE,
        )
        next_sink = None
        capture = None
        try:
            port = int(await asyncio.wait_for(sink.stdout.readline(), timeout=10))
            metered = []
            capture = _FixtureProcess(
                loop=asyncio.get_running_loop(), sample_rate=16000, channels=1, block_ms=20,
                input_device=None, ring_buffer_ms=2000, worker_url=f"ws://127.0.0.1:{port}",
                processor_options={"enabled": True}, on_audio_frame=metered.append,
            )
            route = SelectableCapturePort(capture)
            assert route.processed and route.continuous_asr
            await route.start()
            source_pid = route.diagnostics["process_pid"]
            assert source_pid not in (os.getpid(), sink.pid, None)
            for _ in range(8):
                frame = await asyncio.wait_for(route.read_frame(), 2)
            assert frame.audio_processing.near_end_voice is True
            assert frame.audio_processing.protected_interruption_available is True
            assert frame.processing_identity is None and frame.adc_at is not None
            assert frame.pcm == b"\x07\x00" * _FRAME_SAMPLES
            assert metered[-1] == b"\x05\x00" * _FRAME_SAMPLES
            assert not wire.read_text(encoding="utf-8").strip()

            origin = frame.start_sample - 2 * _FRAME_SAMPLES + 30
            route.set_asr_owner("stream-1", "token-1", origin)
            capture.processor.reset()

            def records():
                return [json.loads(line) for line in wire.read_text(encoding="utf-8").splitlines()]

            async with asyncio.timeout(2):
                while len(records()) < 5:
                    await asyncio.sleep(0.02)
            stalled_from, released_at = _hold_core_gil(0.9)
            messages = records()
            assert messages[0]["type"] == "stream.start" and messages[0]["origin_sample"] == origin
            audio = [item for item in messages if item["type"] == "stream.audio"]
            assert audio[0]["sample_count"] == _FRAME_SAMPLES - 30
            assert all(item["first_byte"] == 7 and item["token"] == "token-1" for item in audio)
            sample = origin
            for item in audio:
                assert item["start_sample"] == sample
                sample += item["sample_count"]
            through_stall = [item for item in audio if stalled_from <= item["received_at_ns"] < released_at]
            assert len(through_stall) >= 30, len(through_stall)
            assert through_stall[-1]["received_at_ns"] > released_at - 125_000_000
            later = await asyncio.wait_for(route.read_frame(), 2)
            assert later.start_sample == frame.end_sample and not later.discontinuity_before

            next_wire = tmp_path / "new-worker.ndjson"
            next_sink = await asyncio.create_subprocess_exec(
                *_fixture_command("sink", str(next_wire)), stdout=asyncio.subprocess.PIPE,
            )
            next_port = int(await asyncio.wait_for(next_sink.stdout.readline(), timeout=10))
            route.set_asr_worker_url(f"ws://127.0.0.1:{next_port}")
            async with asyncio.timeout(2):
                previous_count = len(records())
                while len(records()) == previous_count:
                    await asyncio.sleep(0.02)
            assert not next_wire.read_text(encoding="utf-8").strip()

            route.set_asr_owner(None, None)
            async with asyncio.timeout(2):
                while records()[-1]["type"] != "stream.stop":
                    await asyncio.sleep(0.02)
            count = len(records())
            for _ in range(4):
                await asyncio.wait_for(route.read_frame(), 2)
            assert len(records()) == count

            route.set_asr_owner("stream-2", "token-2")
            async with asyncio.timeout(2):
                while not next_wire.read_text(encoding="utf-8").strip():
                    await asyncio.sleep(0.02)
            first_next_message = json.loads(next_wire.read_text(encoding="utf-8").splitlines()[0])
            assert first_next_message["stream_id"] == "stream-2"
            assert len(records()) == count
            next_sink.terminate()
            await next_sink.wait()
            async with asyncio.timeout(2):
                while True:
                    try:
                        await route.read_frame()
                    except AsrInputSourceError as exc:
                        assert exc.stream_id == "stream-2"
                        break
            assert route.running and route.diagnostics["process_pid"] == source_pid
            assert (await asyncio.wait_for(route.read_frame(), 2)).pcm == frame.pcm
            await route.stop()
            assert not route.running
        finally:
            if capture is not None:
                await capture.stop()
            for receiver in (sink, next_sink):
                if receiver is not None and receiver.returncode is None:
                    receiver.terminate()
                    await receiver.wait()

    asyncio.run(verify())


if __name__ == "__main__":
    if sys.argv[1] == "capture":
        audio_main(_FixtureAdc, _FixtureAec)
    else:
        asyncio.run(_run_sink(sys.argv[2]))
