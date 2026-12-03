"""AnifLive（本地语音）的流式本机变速与音量事务。"""
from __future__ import annotations

import asyncio
from dataclasses import replace

from ..audio.speech_controls import PcmControlProcessor
from .controls import DEFAULT_CONTROLS


_END = object()


class AnifLiveAudioSession:
    """将多个相同参数的原生会话串成一笔有序播放。"""
    bidi = False
    reusable = False
    managed_controls = True

    def __init__(self, client, session, *, processor_factory=PcmControlProcessor):
        self.client = client
        self._raw = session
        self._first_raw = session
        self._processor_factory = processor_factory
        self._processor = None
        self._values = None
        self._reader = None
        self._queue = asyncio.Queue(maxsize=3)
        self._send_lock = asyncio.Lock()
        self._closed = False
        self._done = False
        self._error = None
        self._received_bytes = 0
        self._network_bytes = 0
        self._completed = 0
        self.audio_transform_spans = []  # audio_transform_spans（源与输出音频的累计帧边界）。
        self._input_frames = 0
        self._output_frames = 0
        self.speech_control_reader = None
        self.alignment_listener = None
        self._alignments = []
        self._raw_alignment_cursor = 0
        self._pending_alignments = {}
        self._last_alignments = {}
        self._mapped_input = 0
        self._mapped_output = 0

    @property
    def alignment_events(self):
        return tuple(self._alignments)

    @property
    def alignment_event_count(self):
        return len(self._alignments)

    def _map_frame(self, value):
        if value == 0:
            return 0
        for span in self.audio_transform_spans:
            if span.input_start <= value <= span.input_end and span.input_end > span.input_start:
                return span.output_start + round((value - span.input_start) *
                    (span.output_end - span.output_start) / (span.input_end - span.input_start))
        return None

    def _capture_alignment(self):
        events = getattr(self._raw, 'alignment_events', ())
        for event in events[self._raw_alignment_cursor:]:
            self._pending_alignments[event['segment_id']] = (event, self._input_frames)
        self._raw_alignment_cursor = len(events)
        changed = False
        rate = self.client.sample_rate
        for key, (event, base) in list(self._pending_alignments.items()):
            value = event['value']
            start = self._map_frame(base + round(value['start_ms'] * rate / 1000))
            if start is None:
                continue
            end = self._map_frame(base + round(value['end_ms'] * rate / 1000)) if value['end_ms'] is not None else None
            item = {**event, 'value': {**value, 'start_ms': start * 1000 / rate,
                                      'end_ms': end * 1000 / rate if end is not None else None}}
            if 'uncertain_ranges' in value:
                item['value']['prediction_key'] = repr((self._values, id(getattr(self._raw, 'voice_snapshot', None))))
                item['value']['prediction_ms_per_weight'] = 185 / (self._values[0] if self._values else 1)
                ranges = []
                for left, right in value['uncertain_ranges']:
                    mapped_left = self._map_frame(base + round(left * rate / 1000))
                    mapped_right = self._map_frame(base + round(right * rate / 1000))
                    if mapped_left is None or mapped_right is None:
                        item['value']['valid'] = False
                    else:
                        ranges.append([mapped_left * 1000 / rate, mapped_right * 1000 / rate])
                item['value']['uncertain_ranges'] = ranges
            if item != self._last_alignments.get(key):
                self._alignments.append(item)
                self._last_alignments[key] = item
                changed = True
            if end is not None:
                self._pending_alignments.pop(key)
        if changed and callable(self.alignment_listener):
            self.alignment_listener()

    def _record_transform(self, *, final=False):
        from ..audio.speech_controls import AudioTransformSpan
        processor = self._processor
        consumed = processor.input_frames - (0 if final else processor.buffered_input_frames)
        end_input = self._input_frames + consumed
        end_output = self._output_frames + processor.output_frames
        if end_input > self._mapped_input:
            self.audio_transform_spans.append(AudioTransformSpan(
                self._mapped_input, end_input, self._mapped_output, end_output))
            self._mapped_input, self._mapped_output = end_input, end_output
        elif final and self.audio_transform_spans:
            self.audio_transform_spans[-1] = replace(self.audio_transform_spans[-1], output_end=end_output)
            self._mapped_output = end_output
        if final:
            # Flushing tempo output may refine the last transform even when
            # no additional source frames were consumed. Republish affected
            # segment ends on that final, real output mapping.
            self._raw_alignment_cursor = 0
        self._capture_alignment()

    def __getattr__(self, name):
        return getattr(self._raw, name)

    @property
    def chunk_optimization(self):
        return self._raw.chunk_optimization

    @chunk_optimization.setter
    def chunk_optimization(self, value):
        self._raw.chunk_optimization = value

    @property
    def first_audio_wait_ms(self):
        return self._raw.first_audio_wait_ms

    @first_audio_wait_ms.setter
    def first_audio_wait_ms(self, value):
        self._raw.first_audio_wait_ms = value

    @property
    def gpu_max_performance(self):
        return self._raw.gpu_max_performance

    @gpu_max_performance.setter
    def gpu_max_performance(self, value):
        self._raw.gpu_max_performance = value

    @property
    def first_audio_ready_at(self):
        return self._first_raw.first_audio_ready_at

    @property
    def first_audio_perf_at(self):
        return self._first_raw.first_audio_perf_at

    @property
    def received_bytes(self):
        return self._received_bytes

    @property
    def audio_bytes_received(self):
        return self._network_bytes + self._raw.audio_bytes_received

    @property
    def completed_segments(self):
        return self._completed + self._raw.completed_segments

    @property
    def generation_finished(self):
        return self._done and self._error is None

    @property
    def server_finished(self):
        return self._done and self._error is None and self._raw.server_finished

    @property
    def voice_snapshot(self):
        return self._raw.voice_snapshot

    async def start(self):
        if self._reader is not None:
            return
        self._raw.speech_control_reader = lambda: self.speech_control_reader() if callable(self.speech_control_reader) else DEFAULT_CONTROLS
        self._raw.alignment_listener = self._capture_alignment
        await self._raw.start()
        self._reader = asyncio.create_task(self._pump(self._raw), name='aniflive-audio-controls')

    async def _pump(self, raw):
        try:
            async for data in raw.audio_chunks():
                if self._processor is None:
                    raise RuntimeError('本地音频处理器尚未初始化。')
                output = await asyncio.to_thread(self._processor.push, data)
                self._record_transform()
                if output:
                    self._received_bytes += len(output)
                    await self._queue.put(output)
            if self._processor is not None:
                tail = await asyncio.to_thread(self._processor.finish)
                self._record_transform(final=True)
                if tail:
                    self._received_bytes += len(tail)
                    await self._queue.put(tail)
                span = self._processor.span(input_start=self._input_frames, output_start=self._output_frames)
                self._input_frames, self._output_frames = span.input_end, span.output_end
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self._error = error
            await self._queue.put(error)

    async def send_text(self, text):
        async with self._send_lock:
            if self._closed or self._done:
                raise RuntimeError('本地语音会话已经结束。')
            controls = self.speech_control_reader() if callable(self.speech_control_reader) else DEFAULT_CONTROLS
            values = (controls.speed, controls.volume)
            if self._values is not None and values != self._values:
                await self._raw.finish()
                if self._reader:
                    await self._reader
                if self._error:
                    raise self._error
                old = self._raw
                following = self.client.session(turn_id=old.turn_id, voice_snapshot=old.voice_snapshot)
                following.chunk_optimization = old.chunk_optimization
                following.first_audio_wait_ms = 0
                following.gpu_max_performance = old.gpu_max_performance
                self._network_bytes += old.audio_bytes_received
                self._completed += old.completed_segments
                await old.close()
                self._raw = following
                self._raw_alignment_cursor = 0
                self._reader = None
                self._processor = None
                await self.start()
            if self._values is None or values != self._values:
                self._processor = self._processor_factory(self.client.sample_rate, speed=values[0], volume=values[1])
                self._values = values
            await self._raw.send_text(text)

    async def finish(self):
        if self._done or self._closed:
            return
        await self._raw.finish()
        if self._reader:
            await self._reader
        if self._error:
            raise self._error
        self._done = True
        await self._queue.put(_END)

    async def audio_chunks(self):
        while not self._closed:
            item = await self._queue.get()
            if item is _END:
                return
            if isinstance(item, BaseException):
                raise item
            yield item

    async def cancel(self, **kwargs):
        self._closed = True
        if self._reader and not self._reader.done():
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
        if self._processor is not None:
            self._processor.close()
        try:
            return await self._raw.cancel(**kwargs)
        finally:
            await self._raw.close()
            while not self._queue.empty():
                self._queue.get_nowait()
            self._queue.put_nowait(_END)

    async def close(self):
        self._closed = True
        if self._reader and not self._reader.done():
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
        if self._processor is not None:
            self._processor.close()
        await self._raw.close()
        while not self._queue.empty():
            self._queue.get_nowait()
        self._queue.put_nowait(_END)
