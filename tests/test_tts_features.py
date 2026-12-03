from __future__ import annotations

import asyncio
import importlib.util
import json
from types import SimpleNamespace
from unittest.mock import patch
import unittest

from voice_terminal.audio.player import PcmPlayer
from voice_terminal.audio.processing import AudioPreprocessor
from voice_terminal.config import AudioConfig
from voice_terminal.controller.turn_controller import InputController
from voice_terminal.providers.minimax_tts import MiniMaxTtsClient
from voice_terminal.tts.alignment import DeliveryResolver, parse_alignment
from voice_terminal.tts.scheduling import DirectStreamingPolicy, PlaybackProgress, PlaybackWindowPolicy, TtsGenerationScheduler
from voice_terminal.tts.text_merger import BidiTextMerger
from voice_terminal.vad.barge_in import BargeInGate
from voice_terminal.vad.detector import VadActivity


async def _record_async(target: list[str], value: str) -> None:
    target.append(value)


class SchedulingTests(unittest.IsolatedAsyncioTestCase):
    async def test_generation_pending_limit_counts_waiters_and_releases_cancelled_slots(self) -> None:
        entered, release = asyncio.Event(), asyncio.Event()
        sent = []

        async def send(text):
            entered.set()
            await release.wait()
            sent.append(text)

        scheduler = TtsGenerationScheduler(DirectStreamingPolicy(), send, PlaybackProgress, max_pending=2)
        scheduler.begin("first")
        first = asyncio.create_task(scheduler.send("first", "active"))
        await asyncio.wait_for(entered.wait(), 1)
        queued = asyncio.create_task(scheduler.send("first", "queued"))
        await asyncio.sleep(0)
        self.assertEqual(scheduler.snapshot().pending_text, 2)
        with self.assertRaisesRegex(Exception, "上限"):
            await asyncio.wait_for(scheduler.send("first", "overflow"), 1)
        queued.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await queued
        self.assertEqual(scheduler.snapshot().pending_text, 1)
        scheduler.begin("next")
        following = asyncio.create_task(scheduler.send("next", "new"))
        release.set()
        await asyncio.wait_for(asyncio.gather(first, following), 1)
        self.assertEqual(sent, ["active", "new"])
        self.assertEqual((scheduler.snapshot().pending_text, scheduler.snapshot().sent_text), (0, 1))

    async def test_direct_streaming_does_not_wait_for_audio_backlog(self) -> None:
        await DirectStreamingPolicy().wait_before_send(
            lambda: PlaybackProgress(returned_ms=20_000, played_ms=0), lambda: True
        )

    async def test_playback_window_releases_at_inclusive_lead_boundary(self) -> None:
        current = [PlaybackProgress(returned_ms=4000, played_ms=2000)]
        await PlaybackWindowPolicy(lead_ms=2000, timeout_seconds=0.2).wait_before_send(lambda: current[0], lambda: True)

    async def test_playback_window_uses_device_estimate_without_rewriting_callback_counter(self) -> None:
        current = [PlaybackProgress(returned_ms=4000, played_ms=2500, output_estimated_ms=1800)]
        task = asyncio.create_task(
            PlaybackWindowPolicy(lead_ms=2000).wait_before_send(lambda: current[0], lambda: True)
        )
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        self.assertEqual(current[0].played_ms, 2500)
        current[0] = PlaybackProgress(returned_ms=4000, played_ms=2500, output_estimated_ms=2000)
        await task

    async def test_playback_window_stops_when_generation_is_invalidated(self) -> None:
        valid = [True]
        progress = [PlaybackProgress(returned_ms=9000, played_ms=0)]

        async def advance() -> None:
            await asyncio.sleep(0.01)
            valid[0] = False

        task = asyncio.create_task(advance())
        await PlaybackWindowPolicy(lead_ms=2000).wait_before_send(lambda: progress[0], lambda: valid[0])
        await task

    async def test_generation_scheduler_serializes_and_cancels_waiting_send(self) -> None:
        sent: list[str] = []
        scheduler = TtsGenerationScheduler(
            DirectStreamingPolicy(),
            lambda text: _record_async(sent, text),
            lambda: PlaybackProgress(),
        )
        scheduler.begin("g1")
        await scheduler.send("g1", "第一段")
        scheduler.cancel("g1")
        with self.assertRaisesRegex(Exception, "generation"):
            await scheduler.send("g1", "不会发送")
        self.assertEqual(sent, ["第一段"])

    async def test_generation_scheduler_cancellation_wakes_window_wait(self) -> None:
        scheduler = TtsGenerationScheduler(
            PlaybackWindowPolicy(lead_ms=2000),
            lambda _text: _record_async([], "sent"),
            lambda: PlaybackProgress(returned_ms=30_000, played_ms=0),
        )
        scheduler.begin("g1")
        task = asyncio.create_task(scheduler.send("g1", "等待"))
        await asyncio.sleep(0)
        scheduler.cancel("g1")
        with self.assertRaisesRegex(Exception, "取消"):
            await task


class TextAndDeliveryTests(unittest.TestCase):
    def test_interruption_keeps_unsubmitted_tail_unheard_with_or_without_alignment(self) -> None:
        generated = "一、二、三、四、五、六、"
        for aligned in (False, True):
            with self.subTest(aligned=aligned):
                resolver = DeliveryResolver()
                if aligned:
                    resolver.add_text("一、二、", 0)
                    resolver.mark_boundary(2000)
                    resolver.add_text("三、四、", 2000)
                    resolver.mark_boundary(4000)
                result = resolver.resolve(
                    {"started": True, "output_estimated_ms": 2500}, generated,
                    submitted_chars=len("一、二、三、四、"), overlap_start_ms=2200,
                )
                self.assertEqual(result["unheard_text"], "五、六、")
                self.assertNotIn("五", result["uncertain_text"])
                self.assertEqual(result["heard_text"], "一、二、" if aligned else "")
                self.assertEqual(result["uncertain_text"], "三、四、" if aligned else "一、二、三、四、")

    def test_bidi_merger_preserves_punctuation_and_flushes_by_size_or_time(self) -> None:
        merger = BidiTextMerger(max_chars=4, max_wait_ms=30)
        self.assertEqual(merger.feed("你好"), [])
        self.assertEqual(merger.feed("，世界"), ["你好，世", "界"])
        merger.feed("尾")
        self.assertEqual(merger.finish(), ["尾"])

    def test_delivery_resolver_deduplicates_cumulative_subtitles_and_marks_overlap(self) -> None:
        resolver = DeliveryResolver()
        resolver.add_provider_alignment({"words": [
            {"word": "前", "start_ms": 0, "end_ms": 100},
            {"word": "半", "start_ms": 100, "end_ms": 200},
        ]})
        resolver.add_provider_alignment({"words": [
            {"word": "前", "start_ms": 0, "end_ms": 100},
            {"word": "半", "start_ms": 100, "end_ms": 200},
        ]})
        result = resolver.resolve(
            {"started": True, "output_estimated_ms": 150}, "前半句",
            overlap_start_ms=100, overlap_stop_ms=180,
        )
        self.assertEqual([span.text for span in resolver.spans], ["前", "半"])
        self.assertEqual(result["heard_text"], "前")
        self.assertIn("半", result["uncertain_text"])
        self.assertEqual(result["precision"], "uncertain")

    def test_delivery_resolver_keeps_repeated_words_as_separate_spans(self) -> None:
        resolver = DeliveryResolver()
        resolver.add_provider_alignment({"words": [
            {"word": "好", "start_ms": 0, "end_ms": 100},
            {"word": "好", "start_ms": 100, "end_ms": 200},
        ]})
        result = resolver.resolve(
            {"started": True, "output_estimated_ms": 150}, "好好",
            overlap_start_ms=100, overlap_stop_ms=150,
        )
        self.assertEqual(result["heard_text"], "好")
        self.assertEqual(result["uncertain_text"], "好")

    def test_delivery_resolver_preserves_generated_spacing_for_word_subtitles(self) -> None:
        resolver = DeliveryResolver()
        resolver.add_provider_alignment({"words": [
            {"word": "hello", "start_ms": 0, "end_ms": 100},
            {"word": "world", "start_ms": 100, "end_ms": 200},
        ]})
        result = resolver.resolve(
            {"started": True, "output_estimated_ms": 100}, "hello world",
        )
        self.assertEqual(result["heard_text"], "hello")
        self.assertEqual(result["uncertain_text"], "world")

    def test_delivery_resolver_marks_reset_timestamp_epoch_uncertain(self) -> None:
        resolver = DeliveryResolver()
        resolver.add_provider_alignment({"words": [
            {"word": "第一句", "start_ms": 0, "end_ms": 200},
            {"word": "结束", "start_ms": 200, "end_ms": 300},
        ]})
        # The second sentence starts its own subtitle clock at zero.  It must
        # not be sorted before the first sentence and reported as heard.
        resolver.add_provider_alignment({"words": [
            {"word": "第二句", "start_ms": 0, "end_ms": 200},
        ]})
        result = resolver.resolve(
            {"started": True, "output_estimated_ms": 250}, "第一句结束第二句",
        )
        self.assertIn("第二句", result["uncertain_text"])
        self.assertEqual(result["status"], "partial")

    def test_delivery_resolver_does_not_assume_ambiguous_timestamp_units(self) -> None:
        resolver = DeliveryResolver()
        resolver.add_provider_alignment({"words": [
            {"word": "未知单位", "start": 0, "end": 100},
        ]})
        result = resolver.resolve(
            {"started": True, "output_estimated_ms": 200}, "未知单位",
        )
        self.assertEqual(result["heard_text"], "")
        self.assertEqual(result["uncertain_text"], "未知单位")
        self.assertEqual(result["precision"], "uncertain")

    def test_delivery_without_alignment_is_conservative(self) -> None:
        resolver = DeliveryResolver()
        self.assertEqual(
            resolver.resolve({"started": True, "output_estimated_ms": 300}, "完整回答"),
            {
                "status": "unknown", "heard_text": "", "uncertain_text": "完整回答",
                "unheard_text": "", "precision": "unknown", "played_ms": 300,
            },
        )
        self.assertEqual(
            resolver.resolve({"started": False, "output_estimated_ms": 0}, "完整回答")["unheard_text"],
            "完整回答",
        )
        self.assertEqual(
            resolver.resolve({"started": True, "output_estimated_ms": 0}, "完整回答")["status"],
            "none",
        )

    def test_minimax_bidi_subtitle_expands_timestamped_words(self) -> None:
        subtitle = {
            "text": "你好，世界。",
            "time_begin": 0,
            "time_end": 1067,
            "text_begin": 0,
            "text_end": 6,
            "timestamped_words": [
                {"word": "你", "time_begin": 42.666, "time_end": 213.333, "word_begin": 0, "word_end": 1},
                {"word": "好", "time_begin": 213.333, "time_end": 341.333, "word_begin": 1, "word_end": 2},
                {"word": "，", "time_begin": 341.333, "time_end": 384, "word_begin": 2, "word_end": 3},
                {"word": "世", "time_begin": 384, "time_end": 682.666, "word_begin": 3, "word_end": 4},
            ],
        }
        spans = parse_alignment(subtitle, sentence_index=1)
        self.assertEqual([span.text for span in spans], ["你", "好", "，", "世"])
        self.assertEqual([(span.start_ms, span.end_ms) for span in spans], [(43, 213), (213, 341), (341, 384), (384, 683)])
        self.assertEqual([(span.text_start, span.text_end, span.sentence_index) for span in spans], [(0, 1, 1), (1, 2, 1), (2, 3, 1), (3, 4, 1)])

    def test_bidi_cumulative_snapshots_use_sentence_pcm_origins(self) -> None:
        resolver = DeliveryResolver()
        first_snapshot = {
            "text": "第一句。",
            "time_begin": 0,
            "time_end": 200,
            "text_begin": 0,
            "text_end": 4,
            "timestamped_words": [
                {"word": "第", "time_begin": 0, "time_end": 100, "word_begin": 0, "word_end": 1},
                {"word": "一", "time_begin": 100, "time_end": 200, "word_begin": 1, "word_end": 2},
            ],
        }
        cumulative_snapshot = {
            **first_snapshot,
            "time_end": 300,
            "timestamped_words": [
                *first_snapshot["timestamped_words"],
                {"word": "句", "time_begin": 200, "time_end": 300, "word_begin": 2, "word_end": 3},
            ],
        }
        second_sentence = {
            "text": "第二句。",
            "time_begin": 0,
            "time_end": 200,
            "text_begin": 0,
            "text_end": 4,
            "timestamped_words": [
                {"word": "第", "time_begin": 0, "time_end": 100, "word_begin": 0, "word_end": 1},
                {"word": "二", "time_begin": 100, "time_end": 200, "word_begin": 1, "word_end": 2},
            ],
        }
        resolver.add_provider_alignment({"value": first_snapshot, "sentence_index": 1, "audio_base_ms": 0})
        resolver.add_provider_alignment({"value": cumulative_snapshot, "sentence_index": 1, "audio_base_ms": 0})
        resolver.add_provider_alignment({"value": second_sentence, "sentence_index": 2, "audio_base_ms": 350})
        self.assertEqual(len(resolver.spans), 5)
        self.assertEqual([span.text for span in resolver.spans], ["第", "一", "句", "第", "二"])
        self.assertEqual([(span.start_ms, span.end_ms) for span in resolver.spans], [(0, 100), (100, 200), (200, 300), (350, 450), (450, 550)])
        result = resolver.resolve({"started": True, "output_estimated_ms": 425}, "第一句。第二句。")
        self.assertIn("第一句", result["heard_text"])
        self.assertIn("第", result["uncertain_text"])

    def test_bidi_word_snapshot_replaces_provisional_sentence_envelope(self) -> None:
        resolver = DeliveryResolver()
        resolver.add_provider_alignment({
            "value": {
                "text": "第二句。",
                "time_begin": 0,
                "time_end": 800,
                "text_begin": 0,
                "text_end": 4,
            },
            "sentence_index": 2,
            "audio_base_ms": 500,
        })
        resolver.add_provider_alignment({
            "value": {
                "text": "第二句。",
                "time_begin": 0,
                "time_end": 300,
                "text_begin": 0,
                "text_end": 4,
                "timestamped_words": [
                    {"word": "第", "time_begin": 0, "time_end": 100, "word_begin": 0, "word_end": 1},
                    {"word": "二", "time_begin": 100, "time_end": 200, "word_begin": 1, "word_end": 2},
                ],
            },
            "sentence_index": 2,
            "audio_base_ms": 500,
        })
        self.assertEqual([span.text for span in resolver.spans], ["第", "二"])


class BargeInTests(unittest.TestCase):
    def test_gate_keeps_sub_millisecond_credit_until_the_real_500_ms_boundary(self):
        for base in (10.0, 1009900.0):
            with self.subTest(base=base):
                gate = BargeInGate()
                gate.prime(base)
                for frame in range(25):
                    decision = gate.feed(VadActivity(True, False, False),
                                         now=base + frame * .02, near_voice=True)
                    self.assertFalse(decision.confirmed)
                decision = gate.feed(VadActivity(True, False, False), now=base + .5, near_voice=True)
                self.assertTrue(decision.confirmed)
                self.assertEqual(decision.duration_ms, 500)

    def test_cleared_candidate_preserves_diagnostics_without_retaining_credit(self):
        gate = BargeInGate()
        speech = VadActivity(True, False, False)
        gate.feed(speech, now=0., near_voice=True)
        gate.feed(speech, now=.2, near_voice=True)
        decision = gate.feed(speech, now=.3, near_voice=False)
        self.assertFalse(decision.candidate)
        self.assertFalse(decision.confirmed)
        self.assertEqual(decision.duration_ms, 0)
        self.assertEqual(decision.discarded_duration_ms, 200)
        self.assertEqual(decision.evidence_runs_ms, ((0, 200, True), (200, 300, False)))
        self.assertIsNone(gate.candidate_started_at)
        self.assertEqual(gate.feed(speech, now=.4, near_voice=True).duration_ms, 0)

    def test_playback_gate_is_independent_of_normal_input_minimum(self) -> None:
        for input_minimum_ms in (250, 900):
            controller = InputController(
                state=SimpleNamespace(), bus=None, history=None, capture=None,
                kws=None, vad=None, asr=None, llm=None, tts=None, player=None,
                wake_enabled=False, wake_keyword="", wake_preroll_ms=1200,
                vad_min_speech_ms=input_minimum_ms, vad_end_silence_ms=200,
                max_turn_ms=15000, bridge_min_chars=1, bridge_max_chars=100,
                bridge_max_wait_ms=1000, bridge_breaks="。",
            )
            self.assertEqual(controller.vad_min_speech_ms, input_minimum_ms)
            self.assertEqual(controller.barge_in_gate.min_speech_ms, 500)

    def test_default_gate_requires_500_ms_and_clears_short_candidate(self) -> None:
        gate = BargeInGate()
        gate.prime(0.0)
        self.assertFalse(gate.feed(VadActivity(True, False, False), now=0.25, near_voice=True).confirmed)
        self.assertFalse(gate.feed(VadActivity(True, False, False), now=0.49, near_voice=True).confirmed)
        self.assertFalse(gate.feed(VadActivity(False, False, True), now=0.50, near_voice=True).candidate)
        gate.prime(1.0)
        self.assertFalse(gate.feed(VadActivity(True, False, False), now=1.25, near_voice=True).confirmed)
        decision = gate.feed(VadActivity(True, False, False), now=1.50, near_voice=True)
        self.assertTrue(decision.confirmed)
        self.assertEqual(decision.duration_ms, 500)

    def test_gate_requires_sustained_processed_voice_and_protection(self) -> None:
        gate = BargeInGate(min_speech_ms=250)
        activity = VadActivity(True, True, False)
        self.assertFalse(gate.feed(activity, now=0.0, near_voice=False).confirmed)
        self.assertFalse(gate.feed(activity, now=0.25, near_voice=True, protected_available=False).confirmed)
        gate.reset()
        self.assertFalse(gate.feed(activity, now=0.0, near_voice=True).confirmed)
        decision = gate.feed(VadActivity(True, False, False), now=0.25, near_voice=True)
        self.assertTrue(decision.confirmed)
        self.assertEqual(decision.reason, "confirmed")

    def test_gate_counts_valid_voice_time_instead_of_silence_gap(self) -> None:
        gate = BargeInGate(min_speech_ms=250)
        self.assertFalse(gate.feed(VadActivity(True, True, False), now=0.0, near_voice=True).confirmed)
        self.assertFalse(gate.feed(VadActivity(True, False, False), now=0.10, near_voice=True).confirmed)
        self.assertFalse(gate.feed(VadActivity(False, False, False), now=0.60, near_voice=True).confirmed)
        decision = gate.feed(VadActivity(True, False, False), now=0.75, near_voice=True)
        self.assertFalse(decision.confirmed)
        self.assertEqual(decision.duration_ms, 100)

    def test_gate_rejects_unknown_processed_voice(self) -> None:
        gate = BargeInGate(min_speech_ms=250)
        self.assertEqual(
            gate.feed(VadActivity(True, True, False), now=0.0, near_voice=None).reason,
            "near_voice_unknown",
        )
        decision = gate.feed(VadActivity(True, False, False), now=0.5, near_voice=True)
        self.assertFalse(decision.confirmed)
        self.assertEqual(decision.duration_ms, 0)

    def test_gate_clears_intermittent_voice_and_requires_a_new_500_ms_window(self) -> None:
        gate = BargeInGate()
        speech = VadActivity(True, False, False)
        gate.feed(speech, now=0.0, near_voice=True)
        self.assertFalse(gate.feed(speech, now=0.2, near_voice=True).confirmed)
        gap = gate.feed(speech, now=0.3, near_voice=False)
        self.assertFalse(gap.candidate)
        self.assertEqual(gap.duration_ms, 0)
        self.assertFalse(gate.feed(speech, now=1.0, near_voice=False).confirmed)
        resumed = gate.feed(speech, now=1.1, near_voice=True)
        self.assertEqual(resumed.duration_ms, 0)
        self.assertFalse(resumed.confirmed)
        self.assertFalse(gate.feed(speech, now=1.41, near_voice=True).confirmed)
        decision = gate.feed(speech, now=1.61, near_voice=True)
        self.assertTrue(decision.confirmed)
        self.assertGreaterEqual(decision.duration_ms, 500)
        self.assertLess(decision.duration_ms, 520)

    def test_gate_ends_or_loses_protection_without_reusing_intermittent_credit(self) -> None:
        for boundary in ("end", "unknown", "unprotected"):
            with self.subTest(boundary=boundary):
                gate = BargeInGate()
                speech = VadActivity(True, False, False)
                gate.feed(speech, now=0.0, near_voice=True)
                gate.feed(speech, now=0.3, near_voice=True)
                gate.feed(speech, now=0.4, near_voice=False)
                if boundary == "end":
                    cleared = gate.feed(VadActivity(False, False, True), now=0.5, near_voice=False)
                else:
                    cleared = gate.feed(speech, now=0.5,
                        near_voice=None if boundary == "unknown" else True,
                        protected_available=boundary != "unprotected")
                self.assertFalse(cleared.candidate)
                self.assertEqual(cleared.duration_ms, 0)
                gate.feed(speech, now=0.6, near_voice=True)
                resumed = gate.feed(speech, now=0.9, near_voice=True)
                self.assertFalse(resumed.confirmed)
                self.assertLess(resumed.duration_ms, 310)


class DelayedBargeInEvidenceTests(unittest.TestCase):
    def _history(self, gate, *, voice=lambda _at: True, identity="stream-a"):
        for index in range(1, 32):
            at = index * .02
            decision = gate.feed(VadActivity(False, False, False), now=at,
                                 near_voice=voice(at), evidence_identity=identity)
            self.assertFalse(decision.confirmed)

    def test_delayed_onset_preserves_sample_time_but_does_not_credit_history(self):
        gate = BargeInGate()
        self._history(gate)
        decision = gate.feed(VadActivity(True, True, False), now=.64, near_voice=True,
                             speech_started_at=0., evidence_identity="stream-a")
        self.assertFalse(decision.confirmed)
        self.assertEqual(decision.duration_ms, 0)
        decision = gate.feed(VadActivity(True, False, False), now=1.14, near_voice=True,
                             evidence_identity="stream-a")
        self.assertTrue(decision.confirmed)
        self.assertEqual(decision.duration_ms, 500)
        self.assertEqual(decision.speech_started_at, 0.)
        self.assertEqual(gate.min_speech_ms, 500)

    def test_preroll_outside_segment_and_unvoiced_gaps_earn_no_credit(self):
        for onset, voice in ((.4, lambda _at: True), (0., lambda at: at < .2 or at > .5)):
            with self.subTest(onset=onset):
                gate = BargeInGate()
                self._history(gate, voice=voice)
                decision = gate.feed(VadActivity(True, True, False), now=.64, near_voice=True,
                                     speech_started_at=onset, evidence_identity="stream-a")
                self.assertFalse(decision.confirmed)
                self.assertLess(decision.duration_ms, 350)

    def test_unknown_protection_and_changed_identity_discard_old_credit(self):
        for boundary in ("unknown", "unprotected", "identity"):
            with self.subTest(boundary=boundary):
                gate = BargeInGate()
                self._history(gate)
                if boundary != "identity":
                    gate.feed(VadActivity(False, False, False), now=.63,
                              near_voice=None if boundary == "unknown" else True,
                              protected_available=boundary != "unprotected",
                              evidence_identity="stream-a")
                decision = gate.feed(VadActivity(True, True, False), now=.64, near_voice=True,
                                     speech_started_at=0.,
                                     evidence_identity="stream-b" if boundary == "identity" else "stream-a")
                self.assertFalse(decision.confirmed)
                self.assertEqual(decision.duration_ms, 0)

    def test_closed_delayed_segment_never_confirms_from_past_samples(self):
        for end in (.54, .3):
            with self.subTest(end=end):
                gate = BargeInGate()
                self._history(gate)
                decision = gate.feed(VadActivity(False, True, True), now=.64, near_voice=False,
                                     speech_started_at=0., speech_ended_at=end,
                                     evidence_identity="stream-a")
                self.assertFalse(decision.confirmed)
                self.assertEqual(decision.duration_ms, 0)
                self.assertFalse(decision.candidate)

    def test_mixed_close_open_restarts_credit_at_the_new_sample_boundary(self):
        gate = BargeInGate()
        self._history(gate)
        gate.feed(VadActivity(True, True, False), now=.63, near_voice=True,
                  speech_started_at=.3, evidence_identity="stream-a")
        decision = gate.feed(
            VadActivity(True, True, True), now=.64, near_voice=True,
            speech_boundaries=(("end", .4), ("start", .4)),
            evidence_identity="stream-a",
        )
        self.assertFalse(decision.confirmed)
        self.assertEqual(decision.duration_ms, 0)
        self.assertEqual(gate.candidate_started_at, .4)

    def test_batched_closed_segments_do_not_combine_voice_credit(self):
        gate = BargeInGate()
        self._history(gate)
        decision = gate.feed(
            VadActivity(False, True, True), now=.64, near_voice=True,
            speech_boundaries=(("start", 0.), ("end", .3),
                               ("start", .34), ("end", .64)),
            evidence_identity="stream-a",
        )
        self.assertFalse(decision.confirmed)
        self.assertIsNone(gate.candidate_started_at)

    def test_batched_closed_segment_cannot_bypass_current_near_voice(self):
        gate = BargeInGate()
        self._history(gate)
        decision = gate.feed(
            VadActivity(True, True, True), now=.64, near_voice=False,
            speech_boundaries=(("start", 0.), ("end", .54), ("start", .6)),
            evidence_identity="stream-a",
        )
        self.assertFalse(decision.confirmed)
        self.assertEqual(decision.duration_ms, 0)
        self.assertIsNone(gate.candidate_started_at)


class PlayerAndProcessingTests(unittest.TestCase):
    def test_late_old_replacement_cannot_clear_new_playback(self):
        from voice_terminal.devices.contracts import PlaybackOutcomeUnknown
        player = PcmPlayer(sample_rate=1000, channels=1, output_device=None)
        player.allow("old")
        player.enqueue("old", b"\x10\x00" * 100)
        player.stop_and_snapshot("old")
        player.allow("new")
        player.enqueue("new", b"\x20\x00" * 100)
        with self.assertRaises(PlaybackOutcomeUnknown):
            player.prepare_replacement("old", max_ms=120)
        self.assertEqual(player.progress("new")["buffered_ms"], 100)
        player.stop_and_snapshot("old")
        self.assertEqual(player.progress("new")["buffered_ms"], 100)
        self.assertEqual(player._allowed_key, "new")

    def test_late_old_stop_preserves_allowed_unstarted_successor(self):
        from voice_terminal.devices.contracts import PlaybackOutcomeUnknown
        player = PcmPlayer(sample_rate=1000, channels=1, output_device=None)
        player.allow("old")
        player.stop_and_snapshot("old")
        player.allow("new")
        with self.assertRaises(PlaybackOutcomeUnknown):
            player.prepare_replacement("old", max_ms=120)
        player.stop_and_snapshot("old")
        player.enqueue("new", b"\x20\x00" * 100)
        self.assertEqual(player._allowed_key, "new")
        self.assertEqual(player.progress("new")["buffered_ms"], 100)

    def test_fade_receipt_waits_for_callback_tail_and_uses_current_clock(self):
        async def scenario():
            player = PcmPlayer(sample_rate=1000, channels=1, output_device=None, device_latency_ms=80)
            now = [10.0]
            with patch("voice_terminal.audio.player.time.monotonic", side_effect=lambda: now[0]):
                player.allow("old")
                player.enqueue("old", b"\x10\x00" * 140)
                player._callback(bytearray(40), 20, None, None)
                ticket = await player.prepare_replacement_transaction("old", max_ms=120)
                player._callback(bytearray(240), 120, None, None)
                now[0] = 10.12
                task = asyncio.create_task(player.wait_replacement_transaction(ticket))
                await asyncio.sleep(0)
                self.assertFalse(task.done())
                now[0] = 10.201
                result = await asyncio.wait_for(task, .5)
                self.assertEqual(result.snapshot.played_ms, result.snapshot.output_estimated_ms)
                self.assertEqual(result.snapshot.device_time_us, round(now[0] * 1_000_000))
                self.assertEqual(result.finished_device_time_us, result.snapshot.device_time_us)
                self.assertLess(result.events_device_time_us["old_audio_envelope_complete"],
                                result.events_device_time_us["old_audio_silenced"])
        asyncio.run(scenario())

    def test_aec_defaults_to_enabled_with_safe_recovery_policy(self) -> None:
        config = AudioConfig()
        self.assertTrue(config.processing_enabled)
        self.assertEqual(config.aec_failure_policy, "pause_recover")

    def test_protected_gate_allows_input_before_first_output_callback(self) -> None:
        """Opening PortAudio must not make the first response frames deaf."""

        player = PcmPlayer(sample_rate=1000, channels=1, output_device=None)
        player._stream = object()  # The runtime opens this stream once at startup.
        player.allow("turn")
        player.enqueue("turn", b"\x01\x00")

        controller = object.__new__(InputController)
        controller.player = player
        controller.audio_processor = SimpleNamespace(
            enabled=True,
            protected_interruption_available=False,
        )
        controller.workspace = None
        controller.turns = SimpleNamespace(current="turn")

        # No callback has submitted this turn to the device yet, so no
        # assistant echo exists and the near-end gate may accept speech.
        self.assertTrue(controller._barge_in_protected_available())

        # Once a real output callback starts the turn, a fresh reverse
        # reference is required again; raw microphone VAD cannot take over.
        output = bytearray(2)
        player._callback(output, 1, None, None)
        self.assertFalse(controller._barge_in_protected_available())

    def test_player_reverse_reference_includes_device_silence(self) -> None:
        references: list[bytes] = []
        player = PcmPlayer(
            sample_rate=1000,
            channels=1,
            output_device=None,
            on_audio_rendered=references.append,
        )
        player.enqueue("turn", b"\x01\x00")
        output = bytearray(4)
        player._callback(output, 2, None, None)
        self.assertEqual(bytes(output), b"\x01\x00\x00\x00")
        self.assertEqual(references, [b"\x01\x00\x00\x00"])

    def test_stop_snapshot_is_atomic_and_old_key_cannot_stop_new_key(self) -> None:
        player = PcmPlayer(sample_rate=1000, channels=1, output_device=None)
        player.allow("old")
        player.enqueue("old", b"\x01\x00" * 100)
        first = player.stop_and_snapshot("old")
        self.assertTrue(first.started is False)
        player.allow("new")
        player.enqueue("new", b"\x02\x00" * 100)
        mismatch = player.stop_and_snapshot("old")
        self.assertEqual(mismatch.buffered_ms, 0)
        self.assertGreater(player.buffered_ms, 0)
        current = player.stop_and_snapshot("new")
        self.assertEqual(current.key, "new")
        self.assertEqual(player.buffered_ms, 0)

    def test_unstarted_player_hold_preserves_pcm_until_resume(self) -> None:
        started: list[str] = []
        player = PcmPlayer(
            sample_rate=1000,
            channels=1,
            output_device=None,
            on_playback_started=started.append,
        )
        player.allow("turn")
        self.assertTrue(player.hold("turn"))
        player.enqueue("turn", b"\x01\x00")

        held_output = bytearray(2)
        player._callback(held_output, 1, None, None)
        self.assertEqual(bytes(held_output), b"\x00\x00")
        self.assertFalse(player.progress("turn")["started"])
        self.assertGreater(player.buffered_ms, 0)
        self.assertEqual(started, [])

        self.assertTrue(player.resume("turn"))
        output = bytearray(2)
        player._callback(output, 1, None, None)
        self.assertEqual(bytes(output), b"\x01\x00")
        self.assertTrue(player.progress("turn")["started"])
        self.assertEqual(started, ["turn"])
        self.assertFalse(player.hold("turn"))

    def test_started_player_pause_preserves_pcm_until_resume(self) -> None:
        player = PcmPlayer(sample_rate=1000, channels=1, output_device=None)
        player.allow("turn")
        player.enqueue("turn", b"\x01\x00" * 4)
        first = bytearray(2)
        player._callback(first, 1, None, None)
        self.assertTrue(player.pause("turn"))
        paused = bytearray(2)
        player._callback(paused, 1, None, None)
        self.assertEqual(bytes(paused), b"\x00\x00")
        self.assertTrue(player.resume("turn"))
        resumed = bytearray(2)
        player._callback(resumed, 1, None, None)
        self.assertEqual(bytes(resumed), b"\x01\x00")

    def test_disabled_audio_processing_is_explicit(self) -> None:
        processor = AudioPreprocessor(enabled=False)
        self.assertEqual(processor.status, "DISABLED")
        self.assertFalse(processor.protected_interruption_available)
        self.assertEqual(processor.process(b"\x00\x00"), b"\x00\x00")

    @unittest.skipUnless(
        importlib.util.find_spec("aec_audio_processing") is not None
        and importlib.util.find_spec("webrtcvad") is not None,
        "AEC and WebRTC VAD wheels are optional in minimal test environments",
    )
    def test_degraded_processor_recovers_but_needs_new_reference(self) -> None:
        processor = AudioPreprocessor(enabled=True, required=True)
        try:
            processor._degrade(RuntimeError("test failure"))
            self.assertFalse(processor.protected_interruption_available)
            self.assertTrue(processor.recover())
            self.assertEqual(processor.status, "RECOVERED")
            self.assertFalse(processor.protected_interruption_available)
            processor.push_reverse(b"\x00\x00" * 160)
            self.assertTrue(processor.protected_interruption_available)
        finally:
            processor.close()

    @unittest.skipUnless(
        importlib.util.find_spec("aec_audio_processing") is not None
        and importlib.util.find_spec("webrtcvad") is not None,
        "AEC and WebRTC VAD wheels are optional in minimal test environments",
    )
    def test_protected_processing_requires_a_fresh_reverse_reference(self) -> None:
        processor = AudioPreprocessor(enabled=True, required=True)
        try:
            self.assertFalse(processor.protected_interruption_available)
            processor.push_reverse(b"\x00\x00" * 160)
            self.assertTrue(processor.protected_interruption_available)
        finally:
            processor.close()

    @unittest.skipUnless(
        importlib.util.find_spec("aec_audio_processing") is not None
        and importlib.util.find_spec("webrtcvad") is not None,
        "AEC and WebRTC VAD wheels are optional in minimal test environments",
    )
    def test_installed_aec_wheel_processes_capture_and_reverse_frames(self) -> None:
        processor = AudioPreprocessor(
            sample_rate=16000,
            reverse_sample_rate=32000,
            enabled=True,
            required=True,
        )
        try:
            capture = b"\x01\x00" * 320  # 20 ms at 16 kHz
            self.assertEqual(len(processor.process(capture)), len(capture))
            processor.push_reverse(b"\x00\x00" * 640)  # 20 ms at 32 kHz
            self.assertEqual(processor.status, "READY")
        finally:
            processor.close()

    @unittest.skipUnless(
        importlib.util.find_spec("aec_audio_processing") is not None
        and importlib.util.find_spec("webrtcvad") is not None,
        "AEC and WebRTC VAD wheels are optional in minimal test environments",
    )
    def test_processed_frames_update_independent_near_end_voice_activity(self) -> None:
        processor = AudioPreprocessor(enabled=True, required=True, vad_aggressiveness=2)
        try:
            silence = b"\x00\x00" * 320
            processor.process(silence)
            self.assertFalse(processor.last_voice_activity)

            # A voiced 220 Hz frame is a stable, deterministic input for the
            # WebRTC VAD binding.  It is intentionally run through the AEC/NS
            # processor first; the gate must not use raw microphone loudness.
            import math
            import struct

            voiced = b"".join(
                struct.pack("<h", int(12000 * math.sin(2 * math.pi * 220 * i / 16000)))
                for i in range(320)
            )
            processor.process(voiced)
            self.assertTrue(processor.last_voice_activity)
        finally:
            processor.close()


class BidiLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_bidi_start_waits_for_connected_success_and_sends_task_start_once(self) -> None:
        client = MiniMaxTtsClient(
            base_url="https://example.invalid",
            websocket_path="/ws/v1/t2a_v2_bidi",
            model="speech-2.8-hd",
            api_key="test",
            transport="websocket_bidi",
        )
        events: asyncio.Queue[dict] = asyncio.Queue()
        await events.put({"event": "connected_success", "connect_id": "connect-redacted"})
        await events.put({"event": "task_started"})

        class Socket:
            def __init__(self) -> None:
                self.sent: list[dict] = []

            async def send(self, payload: str) -> None:
                self.sent.append(json.loads(payload))

            async def recv(self) -> str:
                return json.dumps(await events.get())

            async def close(self) -> None:
                return None

        socket = Socket()

        async def connect(*_args, **_kwargs):
            return socket

        session = client.session()
        try:
            with patch("websockets.connect", new=connect):
                await session.start()
            self.assertEqual([item["event"] for item in socket.sent], ["task_start"])
            self.assertEqual(session.connection_id, 1)
            self.assertTrue(session.reusable)
        finally:
            await session.close()

    async def test_prewarm_only_performs_handshake_and_is_checked_out_once(self) -> None:
        client = MiniMaxTtsClient(
            base_url="https://example.invalid",
            websocket_path="/ws/v1/t2a_v2_bidi",
            model="speech-2.8-hd",
            api_key="test",
            transport="websocket_bidi",
        )
        events: asyncio.Queue[dict] = asyncio.Queue()
        await events.put({"event": "connected_success"})
        await events.put({"event": "task_started"})

        class Socket:
            def __init__(self) -> None:
                self.sent: list[dict] = []

            async def send(self, payload: str) -> None:
                self.sent.append(json.loads(payload))

            async def recv(self) -> str:
                return json.dumps(await events.get())

            async def close(self) -> None:
                return None

        socket = Socket()

        async def connect(*_args, **_kwargs):
            return socket

        try:
            with patch("websockets.connect", new=connect):
                result = await client.prewarm()
            session = client.session()
            self.assertEqual(result["status"], "READY")
            self.assertEqual([item["event"] for item in socket.sent], ["task_start"])
            self.assertTrue(client.checkout_prewarm(session))
            self.assertFalse(client.checkout_prewarm(session))
            self.assertFalse(session._prewarmed)
        finally:
            await client.close()

    async def test_bidi_alignment_events_carry_sentence_pcm_origin(self) -> None:
        client = MiniMaxTtsClient(
            base_url="https://example.invalid",
            websocket_path="/ws/v1/t2a_v2_bidi",
            model="speech-2.8-hd",
            api_key="test",
            transport="websocket_bidi",
        )
        session = client.session()
        events: asyncio.Queue[dict] = asyncio.Queue()

        class Socket:
            async def send(self, _payload: str) -> None:
                return None

            async def recv(self) -> str:
                return json.dumps(await events.get())

            async def close(self) -> None:
                return None

        session._socket = Socket()
        session._started = True
        session._generation_active = True
        session.connection_id = 1
        session._receiver = asyncio.create_task(session._receive_loop())
        try:
            # 6400 bytes at 32 kHz, mono, 16-bit equals 100 ms of returned PCM.
            await events.put({"event": "task_continued", "data": {"audio": "00" * 6400}})
            await events.put({"event": "sentence_start"})
            await events.put({
                "event": "task_continued",
                "data": {
                    "audio": "0100",
                    "subtitle": {
                        "text": "第二",
                        "time_begin": 0,
                        "time_end": 100,
                        "text_begin": 0,
                        "text_end": 2,
                        "timestamped_words": [
                            {"word": "第", "time_begin": 0, "time_end": 50, "word_begin": 0, "word_end": 1},
                        ],
                    },
                },
            })
            for _ in range(100):
                if session.alignment_events:
                    break
                await asyncio.sleep(0.001)
            self.assertEqual(len(session.alignment_events), 1)
            alignment = session.alignment_events[0]
            self.assertEqual(alignment["sentence_index"], 1)
            self.assertEqual(alignment["audio_base_ms"], 100)
            self.assertEqual(alignment["audio_returned_ms"], 100)
            resolver = DeliveryResolver()
            resolver.add_provider_alignment(alignment)
            session.alignment_listener = lambda: resolver.add_provider_alignment(session.alignment_events[-1])
            # A final packet can contain subtitles without another PCM chunk.
            await events.put({"event": "task_flushed", "data": {"subtitle": {
                "timestamped_words": [
                    {"word": "第", "time_begin": 0, "time_end": 50, "word_begin": 0, "word_end": 1},
                    {"word": "二", "time_begin": 50, "time_end": 100, "word_begin": 1, "word_end": 2},
                ]}}})
            for _ in range(100):
                if session.alignment_event_count == 2:
                    break
                await asyncio.sleep(.001)
            self.assertEqual(session.alignment_event_count, 2)
            delivery = resolver.resolve({"started": True, "output_estimated_ms": 175}, "第二")
            self.assertEqual(delivery["heard_text"], "第")
            self.assertEqual(delivery["uncertain_text"], "二")
        finally:
            await session.close()

    async def test_flush_marks_connection_non_reusable_and_drops_late_audio(self) -> None:
        client = MiniMaxTtsClient(
            base_url="https://example.invalid",
            websocket_path="/ws/v1/t2a_v2",
            model="speech-2.8-hd",
            api_key="test",
            transport="websocket_bidi",
            cancel_timeout_ms=500,
        )
        session = client.session()
        self.assertIs(session, client.session())
        events: asyncio.Queue[dict] = asyncio.Queue()

        class Socket:
            def __init__(self) -> None:
                self.sent: list[dict] = []

            async def send(self, payload: str) -> None:
                self.sent.append(json.loads(payload))

            async def recv(self) -> str:
                return json.dumps(await events.get())

            async def close(self) -> None:
                return None

        socket = Socket()
        session._socket = socket
        session._started = True
        session._generation_active = True
        session.connection_id = 1
        session._receiver = asyncio.create_task(session._receive_loop())
        try:
            await session.send_text("第一轮")
            flush_task = asyncio.create_task(session.flush())
            await asyncio.sleep(0)
            await events.put({"event": "task_flushed"})
            await flush_task
            self.assertTrue(session.generation_finished)
            self.assertFalse(session.reusable)
            # Audio after task_flushed is stale until the next task_continue.
            await events.put({"event": "data", "data": {"audio": "0100"}})
            await asyncio.sleep(0)
            self.assertEqual(session.received_bytes, 0)
            self.assertEqual([item["event"] for item in socket.sent], ["task_continue", "task_flush"])
        finally:
            await session.close()

    async def test_2205_retries_only_explicitly_rejected_text(self) -> None:
        client = MiniMaxTtsClient(
            base_url="https://example.invalid", websocket_path="/ws/v1/t2a_v2_bidi",
            model="speech-2.8-hd", api_key="test", transport="websocket_bidi",
        )
        session = client.session()
        events: asyncio.Queue[dict] = asyncio.Queue()

        class Socket:
            def __init__(self) -> None:
                self.sent: list[dict] = []
            async def send(self, payload: str) -> None:
                self.sent.append(json.loads(payload))
            async def recv(self) -> str:
                return json.dumps(await events.get())
            async def close(self) -> None:
                return None

        socket = Socket()
        session._socket = socket
        session._started = True
        session._generation_active = True
        session._receiver = asyncio.create_task(session._receive_loop())
        try:
            await session.send_text("被拒绝片段")
            await events.put({
                "event": "task_failed",
                "base_resp": {"status_code": 2205, "status_msg": "backpressure"},
                "rejected_text": "被拒绝片段",
            })
            for _ in range(100):
                if len(socket.sent) >= 2:
                    break
                await asyncio.sleep(.01)
            self.assertEqual([item.get("text") for item in socket.sent], ["被拒绝片段", "被拒绝片段"])
            flush_task = asyncio.create_task(session.flush())
            await asyncio.sleep(0)
            await events.put({"event": "task_flushed"})
            await flush_task
        finally:
            await session.close()

    async def test_2205_without_current_text_association_is_fatal(self) -> None:
        client = MiniMaxTtsClient(
            base_url="https://example.invalid", websocket_path="/ws/v1/t2a_v2_bidi",
            model="speech-2.8-hd", api_key="test", transport="websocket_bidi",
        )
        session = client.session()
        events: asyncio.Queue[dict] = asyncio.Queue()

        class Socket:
            async def send(self, _payload: str) -> None:
                return None
            async def recv(self) -> str:
                return json.dumps(await events.get())
            async def close(self) -> None:
                return None

        session._socket = Socket()
        session._started = True
        session._generation_active = True
        session._receiver = asyncio.create_task(session._receive_loop())
        try:
            await events.put({
                "event": "task_failed",
                "base_resp": {"status_code": 2205, "status_msg": "backpressure"},
                "rejected_text": "没有发送过",
            })
            await asyncio.wait_for(session._receiver, 1)
            self.assertIn("未关联", str(session._error))
        finally:
            await session.close()

    async def test_2205_repeated_text_is_not_guessed(self) -> None:
        client = MiniMaxTtsClient(
            base_url="https://example.invalid", websocket_path="/ws/v1/t2a_v2_bidi",
            model="speech-2.8-hd", api_key="test", transport="websocket_bidi",
        )
        session = client.session()
        events: asyncio.Queue[dict] = asyncio.Queue()

        class Socket:
            def __init__(self) -> None:
                self.sent: list[dict] = []

            async def send(self, payload: str) -> None:
                self.sent.append(json.loads(payload))

            async def recv(self) -> str:
                return json.dumps(await events.get())

            async def close(self) -> None:
                return None

        socket = Socket()
        session._socket = socket
        session._started = True
        session._generation_active = True
        session._receiver = asyncio.create_task(session._receive_loop())
        try:
            await session.send_text("重复片段")
            await session.send_text("重复片段")
            await events.put({
                "event": "task_failed",
                "base_resp": {"status_code": 2205, "status_msg": "backpressure"},
                "rejected_text": "重复片段",
            })
            await asyncio.wait_for(session._receiver, 1)
            self.assertIn("无法唯一关联", str(session._error))
            self.assertEqual([item.get("text") for item in socket.sent], ["重复片段", "重复片段"])
        finally:
            await session.close()
