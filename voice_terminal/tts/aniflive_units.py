"""Read-only provenance for PCM published by the managed AnifLive streamer."""
from __future__ import annotations

from contextvars import ContextVar


current_delivery = ContextVar('aniflive_application_delivery', default=None)


class AnnotatedPcm(bytes):
    def __new__(cls, pcm, events):
        value = super().__new__(cls, pcm)
        value.internal_events = events
        return value


class UnitTracker:
    def __init__(self, delivery):
        self.parent = dict(delivery['segment'])
        self.samples = self.parent['start_sample']
        self.units = {}
        self.active = None
        self.pending = []
        self.transition = None
        self.text_cursor = 0
        self.pauses = {}

    def pause(self, audio):
        self.pauses[id(audio)] = audio

    def begin(self, index, text):
        original = self.parent['text']
        start = self.text_cursor
        while start < len(original) and original[start].isspace():
            start += 1
        text = text.strip()
        matched = original.startswith(text, start)
        self.text_cursor = start + len(text) if matched else self.text_cursor
        self.units[index] = {
            **self.parent, 'scope': 'unit', 'parent_segment_id': self.parent['segment_id'],
            'segment_id': f"{self.parent['segment_id']}:unit:{index}", 'text': text,
            'text_start': start if matched else None,
            'text_end': self.text_cursor if matched else None,
            'matched': matched, 'end_sample': None, 'uncertain_ranges': [],
        }

    def _event(self, unit, completed):
        self.pending.append({**unit, 'completed': completed,
                             'uncertain_ranges': list(unit['uncertain_ranges'])})

    def _close(self, end):
        if self.active is not None:
            self.active['end_sample'] = end
            self._event(self.active, True)

    def crossfade(self, previous, current, prefix, overlap, tail_only=False):
        self.transition = (previous, current, prefix, overlap, tail_only)

    def publish(self, audio, index, kind='speech'):
        if self.pauses.pop(id(audio), None) is audio:
            kind = 'pause'
        size = int(audio.size)
        if not size:
            return
        if kind == 'pause':
            self._close(self.samples)
            self.active = None
            self.samples += size
            return
        start = self.samples
        if self.transition is not None:
            previous, current, prefix, overlap, tail_only = self.transition
            self.transition = None
            old = self.units[previous]
            if overlap:
                interval = [start + prefix, start + prefix + overlap]
                old['uncertain_ranges'].append(interval)
                self.units[current]['uncertain_ranges'].append(interval)
            self.active = old
            self._close(start + prefix + overlap)
            index = previous if tail_only else current
            start += prefix
        unit = self.units[index]
        if self.active is not unit or unit['end_sample'] is not None:
            if self.active is not None and self.active is not unit and self.active['end_sample'] is None:
                self._close(start)
            self.active = unit
            unit.setdefault('speech_start_sample', start)
            unit['start_sample'] = unit['speech_start_sample']
            unit['end_sample'] = None
            self._event(unit, False)
        self.samples += size

    def finish(self):
        self._close(self.samples)
        self.active = None

    def take(self):
        result, self.pending = self.pending, []
        return result


def source_replacements():
    """Exact replacements for the pinned upstream source preparation only."""
    return {
        'src/aniflive_tts/streaming.py': [
            ('continuity_policy: str = "A",', 'continuity_policy: str = "A",\n        application_observer=None,'),
            ('def note_audio(audio: np.ndarray, segment_index: int)',
             'def note_audio(audio: np.ndarray, segment_index: int, kind="speech")'),
            ('                first_audio_emitted = True\n            return audio',
             '                first_audio_emitted = True\n            if application_observer is not None:\n                application_observer.publish(audio, segment_index, kind)\n            return audio'),
            ('for segment_index, raw_text in enumerate(segments):',
             'for segment_index, raw_text in enumerate(segments):\n                if application_observer is not None:\n                    application_observer.begin(segment_index, raw_text)'),
            ('            if audio.size == 0:\n                return tail',
             '            if audio.size == 0:\n                if application_observer is not None:\n                    application_observer.crossfade(segment_index - 1, segment_index, int(tail.size), 0, True)\n                return tail'),
            ('            if overlap <= 0:\n                return apply_expression_head_fade',
             '            if application_observer is not None:\n                application_observer.crossfade(segment_index - 1, segment_index, int(tail.size) - overlap, overlap)\n            if overlap <= 0:\n                return apply_expression_head_fade'),
            ('yield note_audio(np.concatenate(pause_parts), segment_index)',
             'yield note_audio(np.concatenate(pause_parts), segment_index, "pause")'),
            ('                    chunks.append(pause)',
             '                    chunks.append(pause)\n                    if application_observer is not None:\n                        application_observer.pause(pause)'),
        ],
        'src/aniflive_tts/service.py': [
            ('        chunks: queue.Queue[bytes | BaseException | None]',
             '        from voice_terminal.tts.aniflive_units import current_delivery, UnitTracker, AnnotatedPcm\n        delivery = current_delivery.get()\n        chunks: queue.Queue[bytes | BaseException | None]'),
            ('                    segments = [segment.text for segment in plan]\n                    conditioning = None',
             '                    segments = [segment.text for segment in plan]\n                    observer = UnitTracker(delivery) if delivery and delivery.get("units") else None\n                    conditioning = None'),
            ('                        continuity_policy=continuity_policy,\n                    ):',
             '                        continuity_policy=continuity_policy,\n                        application_observer=observer,\n                    ):'),
            ('                        payload = _pcm16_bytes(audio)',
             '                        payload = _pcm16_bytes(audio)\n                        if observer is not None:\n                            payload = AnnotatedPcm(payload, observer.take())'),
            ('                gpu_lease.ensure_valid()\n            except BaseException as error:',
             '                    if observer is not None:\n                        observer.finish()\n                        put(AnnotatedPcm(b"", observer.take()))\n                gpu_lease.ensure_valid()\n            except BaseException as error:'),
            ('                        if chunk:\n                            output_bytes += len(chunk)',
             '                        if chunk or getattr(chunk, "internal_events", None):\n                            output_bytes += len(chunk)'),
        ],
    }
