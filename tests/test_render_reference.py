from array import array
from types import SimpleNamespace

from voice_terminal.audio.processing import AudioPreprocessor
from voice_terminal.audio.reference import CallbackClock, RenderReference


def pcm(values):
    return array("h", values).tobytes()


def test_driver_clock_and_batched_callbacks_keep_sample_positions():
    clock = CallbackClock()
    driver = SimpleNamespace(currentTime=20.0, inputBufferAdcTime=19.96)
    first = clock.start_of_block(driver, "inputBufferAdcTime", 100.0, .02, -.02)
    driver.inputBufferAdcTime += .02
    second = clock.start_of_block(driver, "inputBufferAdcTime", 100.0, .02, -.02)
    assert round(first * 16000) == 1599360
    assert round((second - first) * 16000) == 320


def test_reference_reads_submitted_samples_across_packets_and_rejects_holes():
    reference = RenderReference(24000)
    reference.submit(pcm(range(240)), 1.0)
    assert reference.read(1.005, 160, 16000) is None
    reference.submit(pcm(range(240, 480)), 1.01)
    assert reference.read(1.005, 160, 16000) == pcm(120 + i * 3 // 2 for i in range(160))
    reference.submit(pcm(range(240)), 1.03)
    assert reference.read(1.015, 320, 16000) is None


def test_native_calls_pair_each_ten_ms_even_with_future_render_already_queued():
    processor = AudioPreprocessor(reverse_sample_rate=16000, timed_reference=True)
    calls = []

    def reverse(data):
        calls.append(("R", data))

    def forward(data):
        calls.append(("F", data))
        return data

    processor._processor = SimpleNamespace(process_reverse_stream=reverse, process_stream=forward)
    processor._near_end_vad = SimpleNamespace(is_speech=lambda *_: True)
    processor.status = "READY"
    first, second, future = [pcm([n] * 160) for n in (1, 2, 3)]
    mic = pcm([4] * 160)
    processor.push_rendered(first + second, 1.0)
    processor.push_rendered(future * 2, 1.02)
    assert processor.process(mic * 2, adc_at=1.0) == mic * 2
    assert calls == [("R", first), ("F", mic), ("R", second), ("F", mic)]
    assert processor.protected_interruption_available
    calls.clear()
    processor.process(mic * 2, adc_at=1.04)
    assert calls == [("F", mic), ("F", mic)]
    assert not processor.protected_interruption_available and processor.reference_window_missing
    processor.reclock_reverse(48000)
    assert not processor.protected_interruption_available
