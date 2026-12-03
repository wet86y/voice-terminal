"""Application framing for unchanged AnifLive PCM and sampled segment boundaries."""
from __future__ import annotations

import json
import struct

HEADER = struct.Struct('!BI')
PCM = 1
SEGMENT = 2
MAX_FRAME = 64 * 1024
STREAM_FORMAT = 'application_pcm_segments_v1'


def encode_frame(kind: int, payload: bytes) -> bytes:
    return HEADER.pack(kind, len(payload)) + payload


class StreamDecoder:
    def __init__(self):
        self.pending = bytearray()

    def feed(self, data: bytes):
        self.pending.extend(data)
        while len(self.pending) >= HEADER.size:
            kind, size = HEADER.unpack_from(self.pending)
            if kind not in (PCM, SEGMENT) or not 0 < size <= MAX_FRAME:
                raise ValueError('本地语音流帧类型或长度无效。')
            if len(self.pending) < HEADER.size + size:
                return
            payload = bytes(self.pending[HEADER.size:HEADER.size + size])
            del self.pending[:HEADER.size + size]
            if kind == PCM and len(payload) % 2:
                raise ValueError('本地语音 PCM 未对齐采样。')
            yield kind, payload if kind == PCM else json.loads(payload)

    def finish(self):
        if self.pending:
            raise ValueError('本地语音流帧不完整。')


def install_delivery_stream(app, upstream):
    """Wrap the existing session producer; never split or change inference."""
    import asyncio
    from .aniflive_units import current_delivery

    manager = upstream.SESSION_MANAGER
    original_next, original_finish = manager.next_segment, manager.finish_segment
    current = current_delivery

    async def next_segment(session):
        segment = await original_next(session)
        state = current.get()
        if state is not None and session.session_id == state['session_id'] and segment is not None:
            state['segment'] = {
                'session_id': session.session_id, 'segment_id': segment.segment_id,
                'text': segment.text, 'start_sample': state['samples'],
                'sample_rate': session.sample_rate,
            }
            await state['queue'].put(encode_frame(SEGMENT, json.dumps(
                state['segment'], ensure_ascii=False).encode('utf-8')))
        return segment

    async def finish_segment(session, segment, **kwargs):
        result = await original_finish(session, segment, **kwargs)
        state = current.get()
        if state is not None and session.session_id == state['session_id']:
            # The producer's output_samples excludes its post-segment pause.
            # The next segment still starts after that real silence interval.
            event = {**state['segment'], 'end_sample': state['segment']['start_sample'] + kwargs.get('output_samples', 0),
                     'completed': not bool(kwargs.get('error')) and session.state not in {'cancelled', 'expired'}}
            await state['queue'].put(encode_frame(SEGMENT, json.dumps(event, ensure_ascii=False).encode('utf-8')))
        return result

    manager.next_segment, manager.finish_segment = next_segment, finish_segment

    async def audio(session_id: str, application_segments: bool = False, application_units: bool = False):
        response = await upstream.stream_speech_session_audio(session_id)
        if not application_segments or not hasattr(response, 'body_iterator'):
            return response

        async def framed():
            queue = asyncio.Queue(maxsize=3)
            async def pump():
                marker = current.set({'queue': queue, 'session_id': session_id, 'samples': 0,
                                      'units': application_units})
                try:
                    async for block in response.body_iterator:
                        for event in getattr(block, 'internal_events', ()):
                            await queue.put(encode_frame(SEGMENT, json.dumps(event, ensure_ascii=False).encode('utf-8')))
                        for offset in range(0, len(block), MAX_FRAME):
                            pcm = block[offset:offset + MAX_FRAME]
                            current.get()['samples'] += len(pcm) // 2
                            await queue.put(encode_frame(PCM, pcm))
                except asyncio.CancelledError:
                    # Cancellation can arrive during our bounded queue put,
                    # while the upstream generator is suspended at a yield.
                    # Deliver it to that producer so its existing session /
                    # inference cancellation path still runs on disconnect.
                    try:
                        await response.body_iterator.athrow(asyncio.CancelledError())
                    except (asyncio.CancelledError, StopAsyncIteration):
                        pass
                    raise
                except Exception as error:
                    await queue.put(error)
                finally:
                    current.reset(marker)
                await queue.put(None)
            task = asyncio.create_task(pump(), name='aniflive-segment-stream')
            try:
                while True:
                    item = await queue.get()
                    if item is None:
                        break
                    if isinstance(item, Exception):
                        raise item
                    yield item
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await response.body_iterator.aclose()
                await response.aclose()

        headers = dict(response.headers)
        headers.pop('content-length', None)
        headers['x-tts-stream'] = STREAM_FORMAT
        return upstream._OwnedStreamingResponse(framed(), owner=response, headers=headers,
                                               media_type='application/octet-stream')

    path = '/v1/sessions/{session_id}/audio'
    app.router.routes[:] = [route for route in app.router.routes if getattr(route, 'path', None) != path]
    app.add_api_route(path, audio, methods=['GET'])
