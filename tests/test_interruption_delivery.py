"""Sampled segment delivery, live subtitle updates and ready system references."""
import asyncio
import json
import threading
import time
from types import SimpleNamespace

from fastapi import FastAPI
from starlette.responses import StreamingResponse

from voice_terminal.audio.player import PcmPlayer
from voice_terminal.audio.processing import AudioPreprocessor
from voice_terminal.audio.reference import RenderReference
from voice_terminal.audio.system_loopback import SystemLoopbackReference
from voice_terminal.controller.turn_controller import InputController
from voice_terminal.controller.turn_workspace import AudioFrame
from voice_terminal.tts.alignment import DeliveryResolver
from voice_terminal.tts.aniflive_audio_session import AnifLiveAudioSession
from voice_terminal.tts.aniflive_stream import PCM, SEGMENT, StreamDecoder, encode_frame, install_delivery_stream
from voice_terminal.vad.barge_in import BargeInDecision, BargeInGate
from voice_terminal.vad.detector import VadActivity


def test_framing_preserves_pcm_and_sample_boundaries_across_arbitrary_network_packets():
    row = {'session_id': 's', 'segment_id': 'a', 'text': '第一句。', 'start_sample': 0}
    wire = encode_frame(SEGMENT, json.dumps(row).encode()) + encode_frame(PCM, b'\x01\x00' * 7)
    decoder, events = StreamDecoder(), []
    for byte in wire:
        events.extend(decoder.feed(bytes([byte])))
    decoder.finish()
    assert events == [(SEGMENT, row), (PCM, b'\x01\x00' * 7)]


def test_bridge_wraps_existing_producer_including_segment_pause_and_closes_owner():
    async def scenario():
        closed = []
        session = SimpleNamespace(session_id='s', sample_rate=16000, state='open')
        segments = iter([SimpleNamespace(segment_id='a', text='甲乙'),
                         SimpleNamespace(segment_id='b', text='丙丁'), None])
        async def next_segment(_session):
            return next(segments)
        async def finish_segment(_session, _segment, **_values):
            pass
        manager = SimpleNamespace(next_segment=next_segment, finish_segment=finish_segment)
        class OwnedResponse(StreamingResponse):
            def __init__(self, *args, owner=None, **kwargs):
                super().__init__(*args, **kwargs)
                self.owner = owner
            async def aclose(self):
                if self.owner is not None:
                    await self.owner.aclose()
        async def stream(_session_id):
            async def pcm():
                try:
                    while (segment := await manager.next_segment(session)) is not None:
                        yield b'\x01\x00' * 100
                        yield bytes(40)  # The existing producer's post-segment pause.
                        await manager.finish_segment(session, segment, output_samples=100)
                finally:
                    closed.append(True)
            return OwnedResponse(pcm(), headers={'X-TTS-Sample-Rate': '16000'})
        app = FastAPI()
        install_delivery_stream(app, SimpleNamespace(SESSION_MANAGER=manager,
            stream_speech_session_audio=stream, _OwnedStreamingResponse=OwnedResponse))
        response = await app.routes[-1].endpoint('s', application_segments=True)
        decoder, events = StreamDecoder(), []
        async for block in response.body_iterator:
            events.extend(decoder.feed(block))
        decoder.finish()
        metadata = [value for kind, value in events if kind == SEGMENT]
        assert [value['start_sample'] for value in metadata] == [0, 0, 120, 120]
        assert [value.get('end_sample') for value in metadata] == [None, 100, None, 220]
        assert b''.join(value for kind, value in events if kind == PCM) == (b'\x01\x00' * 100 + bytes(40)) * 2
        assert metadata[1]['completed'] and metadata[3]['completed']
        assert closed == [True]
    asyncio.run(scenario())


def test_local_segments_preserve_prefix_and_estimate_only_the_interrupted_segment():
    resolver = DeliveryResolver()
    for key, text, start, end in [('a', '这是完整播放的前一句。', 0, 2000),
                                   ('b', '甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉', 2000, 6000),
                                   ('c', '这段尚未播放。', 6000, 8000)]:
        resolver.add_provider_alignment({'source': 'local_segment', 'segment_id': key,
            'value': {'text': text, 'start_ms': start, 'end_ms': end}})
    generated = ''.join(span.text for span in resolver.spans)
    result = resolver.resolve({'started': True, 'output_estimated_ms': 4400}, generated,
                              overlap_start_ms=4000, overlap_stop_ms=4400)
    assert result['heard_text'].startswith('这是完整播放的前一句。甲乙丙丁')
    assert result['unheard_text'].endswith('这段尚未播放。')
    assert result['uncertain_text'] and len(result['uncertain_text']) < 15
    assert result['position_precision'] == 'segment_estimated'
    assert result['opening_position_ms'] == 4000 and result['stop_position_ms'] == 4400
    assert result['heard_text'] + result['uncertain_text'] + result['unheard_text'] == generated


def test_bridge_disconnect_cancels_upstream_even_when_framing_queue_is_full():
    async def scenario():
        cancelled, closed = [], []
        session = SimpleNamespace(session_id='s', sample_rate=16000, state='open')
        async def next_segment(_session):
            return SimpleNamespace(segment_id='a', text='测试')
        async def finish_segment(*_args, **_values):
            pass
        manager = SimpleNamespace(next_segment=next_segment, finish_segment=finish_segment)
        class OwnedResponse(StreamingResponse):
            def __init__(self, *args, owner=None, **kwargs):
                super().__init__(*args, **kwargs)
                self.owner = owner
            async def aclose(self):
                if self.owner:
                    await self.owner.aclose()
        async def stream(_session_id):
            async def pcm():
                try:
                    await manager.next_segment(session)
                    for _ in range(100):
                        yield bytes(640)
                except asyncio.CancelledError:
                    cancelled.append(True)
                    raise
                finally:
                    closed.append(True)
            return OwnedResponse(pcm())
        app = FastAPI()
        install_delivery_stream(app, SimpleNamespace(SESSION_MANAGER=manager,
            stream_speech_session_audio=stream, _OwnedStreamingResponse=OwnedResponse))
        response = await app.routes[-1].endpoint('s', application_segments=True)
        await anext(response.body_iterator)
        await asyncio.sleep(0)
        await response.body_iterator.aclose()
        assert cancelled == [True] and closed == [True]
    asyncio.run(scenario())


def test_incomplete_local_segment_does_not_erase_a_known_heard_prefix():
    resolver = DeliveryResolver()
    for key, text, start, end in [('a', '前句。', 0, 300), ('b', '当前句。', 300, None)]:
        resolver.add_provider_alignment({'source': 'local_segment', 'segment_id': key,
            'value': {'text': text, 'start_ms': start, 'end_ms': end}})
    result = resolver.resolve({'started': True, 'output_estimated_ms': 700}, '前句。当前句。', overlap_start_ms=600)
    assert result['heard_text'] == '前句。'
    assert result['uncertain_text'] == '当前句。'


def test_nested_minimax_subtitle_wrapper_and_sentence_origins_resolve_words():
    resolver = DeliveryResolver()
    for index, base, text in [(1, 0, '甲'), (2, 500, '乙')]:
        resolver.add_provider_alignment({'connection_id': 7, 'sentence_index': index,
            'audio_base_ms': base, 'value': {'source': 'subtitle', 'value': {
                'timestamped_words': [{'word': text, 'time_begin': 0, 'time_end': 200,
                                      'word_begin': 0, 'word_end': 1}]}}})
    result = resolver.resolve({'started': True, 'output_estimated_ms': 600}, '甲乙', overlap_start_ms=550)
    assert result['heard_text'] == '甲' and result['uncertain_text'] == '乙'


def test_aniflive_segment_mapping_publishes_speed_adjusted_boundaries_without_waiting_for_finish():
    from voice_terminal.audio.speech_controls import AudioTransformSpan
    class Processor:
        input_frames = 1000
        output_frames = 500
        buffered_input_frames = 0
    raw = SimpleNamespace(alignment_events=[{'source': 'local_segment', 'segment_id': 'a',
        'value': {'text': '加速句。', 'start_ms': 0, 'end_ms': 1000}}])
    stream = AnifLiveAudioSession(SimpleNamespace(sample_rate=1000), raw)
    stream._processor = Processor()
    observed = []
    stream.alignment_listener = lambda: observed.append(stream.alignment_events[-1])
    stream._record_transform()
    assert stream.audio_transform_spans == [AudioTransformSpan(0, 1000, 0, 500)]
    assert observed[-1]['value'] == {'text': '加速句。', 'start_ms': 0, 'end_ms': 500}
    assert not stream._done
    stream._processor.output_frames = 600
    stream._record_transform(final=True)
    assert observed[-1]['value']['end_ms'] == 600


def test_opening_uses_adc_time_and_original_playback_key_instead_of_confirmation_duration():
    controller = object.__new__(InputController)
    calls = []
    controller.player = SimpleNamespace(output_position_at=lambda at, *, key: calls.append((at, key)) or 1234)
    handle = SimpleNamespace(workspace=SimpleNamespace(playback_key='old-output', timings={}))
    frame = AudioFrame(bytes(640), 16000, 11., adc_at=10.96)
    controller._record_barge_opening(handle, frame, BargeInDecision(True, True, 500, 'confirmed', 10.5))
    assert calls == [(10.48, 'old-output')]
    assert handle.overlap_start_ms == 1234


def test_remote_opening_interpolates_only_same_key_mapped_device_progress():
    player = PcmPlayer(sample_rate=16000, channels=1, output_device=None)
    player._remote_is_bound = lambda _key: True
    player._remote_render_points.extend([('old', 10., 1000), ('new', 10.1, 0), ('old', 10.4, 1400)])
    assert player.output_position_at(10.2, key='old') == 1200
    assert player.output_position_at(9., key='old') is None
    assert player.output_position_at(10.2, key='new') is None


def test_local_dac_mapping_does_not_spread_audio_across_underrun_silence():
    player = PcmPlayer(sample_rate=1000, channels=1, output_device=None)
    player.allow('output')
    player.enqueue('output', b'\x01\x00' * 20)
    player._callback(bytearray(80), 40, SimpleNamespace(currentTime=100., outputBufferDacTime=100.1), None)
    at = player._dac_clock.next_at - .04
    assert abs(player.output_position_at(at + .01, key='output') - 10) <= 1
    assert player.output_position_at(at + .03, key='output') == 20
    assert player.output_position_at(at, key='other') is None


def test_remote_opening_uses_first_sample_clock_and_keeps_onset_across_candidate_resets():
    controller = object.__new__(InputController)
    controller._speech_start_sample = 800
    calls = []
    controller.player = SimpleNamespace(output_position_at=lambda at, *, key: calls.append((at, key)) or 200)
    handle = SimpleNamespace(workspace=SimpleNamespace(playback_key='remote', timings={}))
    frame = AudioFrame(bytes(640), 1600, 10., processing_identity=('device', 1, 1, 1, 'stream'))
    controller._record_barge_opening(handle, frame, BargeInDecision(True, True, 500, 'confirmed', 9.8))
    assert calls == [(9.95, 'remote')]
    assert handle.overlap_start_ms == 200


def test_system_reference_contention_and_missing_data_return_immediately():
    source = object.__new__(SystemLoopbackReference)
    source._lock = threading.Lock()
    source._stop = threading.Event()
    source._reference = RenderReference(16000)
    source._clock_offset = 0.
    source.generation = 1
    source.last_received_at = time.monotonic()
    source._reference.submit(b'\x01\x00' * 640, 10.)
    source._lock.acquire()
    try:
        assert source.read(10., 320, 16000) is None
    finally:
        source._lock.release()
    assert source.read(10., 320, 16000) == (1, b'\x01\x00' * 320)
    assert source.read(11., 320, 16000) == (1, None)


def test_system_mix_replaces_the_tts_reference_without_double_feeding():
    processor = AudioPreprocessor(enabled=False, timed_reference=True)
    processor._system_reference = SimpleNamespace()
    processor.push_rendered(b'\x01\x00' * 320, 10.)
    processor.push_reverse(b'\x01\x00' * 320)
    assert processor._rendered.read(10., 320, 16000) is None
    processor.reclock_reverse(48000)
    assert processor.reverse_sample_rate == 32000


def _read_scripted_reference(packets, check):
    published, release = threading.Event(), threading.Event()
    class Stream:
        format = SimpleNamespace(rate=48000)
        def poll(self):
            yield from packets
            published.set()
            release.wait(3)
        def endpoint_changed(self):
            return False
        def close(self):
            pass
    source = SystemLoopbackReference(stream_factory=Stream)
    try:
        assert published.wait(3)
        check(source)
    finally:
        source.close()
        release.set()
        source._thread.join(3)
        assert not source._thread.is_alive()


def test_system_reference_jitter_and_clock_drift_preserve_continuous_voice_window():
    # Continuous 10 ms packets with realistic QPC jitter and a drifting clock.
    packets = [(b'\x01\x00' * 480, i * 480,
                100. + i * .01 + i * .000002 + (i % 3 - 1) * .0001, False)
               for i in range(120)]
    def check(source):
        gate = BargeInGate()
        for i in range(40):
            at = 100.2 + i * .02
            generation, reference = source.read(at, 320, 16000)
            assert generation == 1
            assert reference == b'\x01\x00' * 320
            decision = gate.feed(VadActivity(True, False, False), now=at,
                                 near_voice=True, protected_available=reference is not None)
        assert decision.confirmed and decision.duration_ms == 780
        assert source.generation == 1
    _read_scripted_reference(packets, check)


def test_system_reference_real_gap_retires_old_audio_instead_of_filling_it():
    packets = [(b'\x01\x00' * 480, 0, 100., False),
               (b'\x02\x00' * 480, 480, 100.01, False),
               (b'\x03\x00' * 960, 2400, 100.05, True)]
    def check(source):
        assert source.generation == 2
        assert source.read(100., 320, 16000) == (2, None)
        assert source.read(100.04, 320, 16000) == (2, None)
        assert source.read(100.05, 320, 16000) == (2, b'\x03\x00' * 320)
    _read_scripted_reference(packets, check)


def test_wasapi_position_gaps_and_invalid_timestamps_retire_packet_continuity(monkeypatch):
    import ctypes as ct
    from voice_terminal.audio import system_loopback
    stream = object.__new__(system_loopback.WasapiLoopback)
    stream.kernel = SimpleNamespace(WaitForSingleObject=lambda *_: 0)
    stream.event, stream.capture = None, None
    stream.format = SimpleNamespace(rate=16000, channels=1, bits=16, block_align=2)
    stream.floating, stream._expected_position = False, None
    rows = [(0, 0, 10_000_000), (160, 4, 0), (320, 0, 10_200_000),
            (640, 0, 10_400_000), (800, 0, 10_500_000)]
    audio = ct.create_string_buffer(b'\x01\x00' * 160)
    index = 0
    def call(_pointer, method, _arguments, *values):
        nonlocal index
        if method == 5:
            values[0]._obj.value = 160 if index < len(rows) else 0
        elif method == 3:
            position, flags, at = rows[index]
            for destination, value in zip(values, (ct.addressof(audio), 160, flags, position, at)):
                destination._obj.value = value
        elif method == 4:
            index += 1
    monkeypatch.setattr(system_loopback, '_call', call)
    packets = list(stream.poll())
    assert [packet[1] for packet in packets] == [0, 320, 640, 800]
    assert [packet[3] for packet in packets] == [False, True, True, False]
    assert all(len(packet[0]) == 320 for packet in packets)


def test_system_reference_fault_reports_degraded_without_disabling_microphone_dsp():
    processor = AudioPreprocessor(enabled=False, timed_reference=True)
    calls = []
    processor._processor = SimpleNamespace(
        process_stream=lambda pcm: calls.append('capture') or pcm,
        process_reverse_stream=lambda pcm: calls.append('reverse'),
    )
    processor._near_end_vad = SimpleNamespace(is_speech=lambda *_: True)
    processor.enabled = True
    processor.status = 'READY'
    source = SimpleNamespace(generation=1, error='output_endpoint_unavailable', read=lambda *_: None)
    processor._system_reference = source
    assert processor.process(bytes(640), adc_at=10.) == bytes(640)
    assert calls == ['capture', 'capture']
    assert processor.available and processor.status == 'DEGRADED'
    assert processor.error == source.error
    assert not processor.protected_interruption_available
    assert not processor.reference_window_missing  # A real failure must reach the configured policy.
    source.error = None
    source.read = lambda *_: (1, bytes(640))
    processor.process(bytes(640), adc_at=10.02)
    assert processor.status == 'READY' and processor.error is None
    assert processor.protected_interruption_available
    processor._degrade(RuntimeError('microphone_dsp_failed'))
    assert not processor.available and processor.error == 'microphone_dsp_failed'


def test_local_reference_generation_change_retires_barge_candidate_even_when_new_audio_is_ready():
    processor = AudioPreprocessor(enabled=False, timed_reference=True)
    processor._processor = SimpleNamespace(process_stream=lambda pcm: pcm, process_reverse_stream=lambda _: None)
    processor._near_end_vad = SimpleNamespace(is_speech=lambda *_: True)
    processor.enabled, processor.status = True, 'READY'
    source = SimpleNamespace(generation=1, error=None)
    source.read = lambda *_: (source.generation, bytes(640))
    processor._system_reference = source
    controller = object.__new__(InputController)
    controller.audio_processor = processor
    controller.barge_in_gate = BargeInGate()
    controller.output = SimpleNamespace(handle=SimpleNamespace(workspace=SimpleNamespace(playback_key='same-output')))
    def feed(at):
        frame = AudioFrame(bytes(640), 0, at)
        processor.process(frame.pcm, adc_at=at)
        return controller._feed_barge_in_gate(VadActivity(True, False, False), frame,
                                             near_voice=True, protected_available=processor.protected_interruption_available)
    for i in range(25):
        decision = feed(10. + i * .02)
    assert decision.duration_ms == 480 and not decision.confirmed
    source.generation = 2
    decision = feed(10.5)
    assert processor.reference_generation == 2
    assert decision.duration_ms == 0 and not decision.confirmed
    for i in range(1, 26):
        decision = feed(10.5 + i * .02)
    assert decision.confirmed and decision.duration_ms == 500


def test_system_reference_fault_reaches_existing_playback_failure_policy():
    from voice_terminal.controller.episode_controller import EpisodeController
    from unittest.mock import AsyncMock
    async def scenario():
        processor = AudioPreprocessor(enabled=False, timed_reference=True)
        processor._processor = SimpleNamespace()
        processor.enabled, processor.status = True, 'READY'
        processor._system_reference = SimpleNamespace(error='output_endpoint_unavailable')
        controller = object.__new__(EpisodeController)
        controller.state = SimpleNamespace(listening=True)
        controller.episode = SimpleNamespace(closed=False)
        handle = SimpleNamespace(workspace=SimpleNamespace(playback_started=True, playback_key='p'))
        controller.output = SimpleNamespace(active=True, handle=handle)
        controller.player = SimpleNamespace(running=True)
        controller.audio_processor = processor
        controller.barge_in_gate = BargeInGate()
        controller.barge_in_gate.prime(9.7)
        controller._playback_progress = lambda _: {'remaining_ms': 1000}
        controller._clear_owner_barge_candidate = lambda: None
        controller._handle_aec_unavailable = AsyncMock()
        frame = AudioFrame(bytes(640), 0, 10.)
        assert await controller._observe_activity(VadActivity(True, False, False), frame) is None
        controller._handle_aec_unavailable.assert_awaited_once_with(handle)
        assert controller.barge_in_gate.candidate_started_at is None
    asyncio.run(scenario())
