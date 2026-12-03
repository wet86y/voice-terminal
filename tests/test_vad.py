import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from voice_terminal.vad.detector import FsmnVadDetector, VadActivity, VadBoundary
from voice_terminal.resources import ResourcePolicy


class _FakeVadModel:
    def __init__(self, responses=None) -> None:
        from types import SimpleNamespace
        self.kwargs = {"frontend": SimpleNamespace(frame_sample_length=400)}
        self.calls: list[dict[str, object]] = []
        self.responses = list(responses or [[{"value": []}]])

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        return self.responses.pop(0) if self.responses else [{"value": []}]


class VadTests(unittest.TestCase):
    @staticmethod
    def _detector(model: _FakeVadModel) -> FsmnVadDetector:
        detector = FsmnVadDetector.__new__(FsmnVadDetector)
        detector._np = np
        detector._model = model
        detector.backend = "funasr"
        detector.reset()
        detector._model_chunk_ms = 200
        return detector

    def test_short_funasr_final_only_skips_recordings_without_a_feature_frame(self):
        model = _FakeVadModel()
        detector = self._detector(model)
        silent = VadActivity(False, False, False)
        self.assertEqual(detector.feed(bytes(640), is_final=True), silent)
        self.assertEqual(model.calls, [])
        detector.feed(bytes(400))
        detector._cache["previous_samples"] = "fixture"
        self.assertEqual(detector.feed(bytes(398), is_final=True), silent)
        self.assertEqual(len(model.calls), 1)
        self.assertEqual(detector._cache, {})
        self.assertEqual(detector.feed(b"", is_final=True), silent)
        detector.feed(bytes(400))
        detector.feed(bytes(400), is_final=True)
        self.assertEqual([call["is_final"] for call in model.calls], [False, False, True])
        detector.feed(bytes(640))
        detector.reset()
        self.assertEqual(detector.feed(bytes(320), is_final=True), silent)
        self.assertEqual(len(model.calls), 4)

    def test_feed_uses_fun_asr_streaming_window_and_cache(self) -> None:
        model = _FakeVadModel()
        detector = self._detector(model)

        detector.feed(b"\x00\x00" * 160)

        call = model.calls[0]
        self.assertEqual(call["chunk_size"], 200)
        self.assertTrue(call["is_streaming_input"])
        self.assertIs(call["cache"], detector._cache)

    def test_empty_streaming_result_keeps_speech_active(self) -> None:
        model = _FakeVadModel(
            [
                [{"value": [[0, -1]]}],
                [{"value": []}],
                [{"value": [[-1, 600]]}],
            ]
        )
        detector = self._detector(model)

        started = detector.feed(b"\x00\x00" * 160)
        ongoing = detector.feed(b"\x00\x00" * 160)
        ended = detector.feed(b"\x00\x00" * 160)

        self.assertTrue(started.is_speech)
        self.assertTrue(started.speech_started)
        self.assertTrue(ongoing.is_speech)
        self.assertFalse(ongoing.speech_ended)
        self.assertFalse(ended.is_speech)
        self.assertTrue(ended.speech_ended)
        self.assertEqual(started.boundaries, (VadBoundary("start", 0),))
        self.assertEqual(ongoing.boundaries, ())
        self.assertEqual(ended.boundaries, (VadBoundary("end", 9600),))

    def test_mixed_close_then_open_preserves_order_and_final_active_state(self) -> None:
        model = _FakeVadModel([
            [{"value": [[980, -1]]}],
            [{"value": [[-1, 2170], [2170, -1]]}],
            [{"value": []}],
            [{"value": [[-1, 3910]]}],
        ])
        detector = self._detector(model)
        detector.feed(bytes(640))

        mixed = detector.feed(bytes(640))
        ongoing = detector.feed(bytes(640))
        ended = detector.feed(bytes(640))

        self.assertEqual(mixed.boundaries, (VadBoundary("end", 34720), VadBoundary("start", 34720)))
        self.assertTrue(mixed.is_speech)
        self.assertTrue(mixed.speech_started)
        self.assertTrue(mixed.speech_ended)
        self.assertEqual(mixed.speech_start_sample, 34720)
        self.assertEqual(mixed.speech_end_sample, 34720)
        self.assertTrue(ongoing.is_speech)
        self.assertEqual(ongoing.boundaries, ())
        self.assertEqual(ended.boundaries, (VadBoundary("end", 62560),))
        self.assertFalse(ended.is_speech)
        self.assertFalse(ended.speech_started)
        self.assertTrue(ended.speech_ended)

    def test_complete_segment_and_multiple_segments_retain_all_edges(self) -> None:
        detector = self._detector(_FakeVadModel([
            [{"value": [[100, 300], [400, 600], [700, -1]]}],
            [{"value": [[-1, 900]]}],
        ]))

        multiple = detector.feed(bytes(640))
        ended = detector.feed(bytes(640))

        self.assertEqual(multiple.boundaries, (
            VadBoundary("start", 1600), VadBoundary("end", 4800),
            VadBoundary("start", 6400), VadBoundary("end", 9600), VadBoundary("start", 11200),
        ))
        self.assertTrue(multiple.is_speech)
        self.assertEqual(multiple.speech_start_sample, 1600)
        self.assertEqual(multiple.speech_end_sample, 9600)
        self.assertEqual(ended.boundaries, (VadBoundary("end", 14400),))
        self.assertFalse(ended.speech_started)

    def test_complete_segment_finishes_closed(self) -> None:
        detector = self._detector(_FakeVadModel([[{"value": [[100, 600]]}]]))

        activity = detector.feed(bytes(640))

        self.assertEqual(activity.boundaries, (VadBoundary("start", 1600), VadBoundary("end", 9600)))
        self.assertFalse(activity.is_speech)
        self.assertTrue(activity.speech_started)
        self.assertTrue(activity.speech_ended)

    def test_close_only_on_inactive_detector_does_not_invent_start(self) -> None:
        detector = self._detector(_FakeVadModel([[{"value": [[-1, 600]]}]]))

        activity = detector.feed(bytes(640))

        self.assertEqual(activity.boundaries, (VadBoundary("end", 9600),))
        self.assertFalse(activity.is_speech)
        self.assertFalse(activity.speech_started)
        self.assertTrue(activity.speech_ended)
        self.assertIsNone(activity.speech_start_sample)

    def test_final_closes_active_speech_at_last_sample_without_model_end(self) -> None:
        detector = self._detector(_FakeVadModel([[{"value": [[0, -1]]}], [{"value": []}]]))
        detector.feed(bytes(640))

        activity = detector.feed(bytes(640), is_final=True)
        repeated = detector.feed(b"", is_final=True)

        self.assertEqual(activity.boundaries, (VadBoundary("end", 640),))
        self.assertEqual(activity.speech_end_sample, 640)
        self.assertFalse(activity.is_speech)
        self.assertFalse(activity.speech_started)
        self.assertTrue(activity.speech_ended)
        self.assertEqual(repeated.boundaries, ())
        self.assertFalse(repeated.speech_ended)

    def test_activity_existing_positional_constructor_remains_valid(self) -> None:
        activity = VadActivity(True, True, False, None, 160)

        self.assertEqual(activity.boundaries, ())
        self.assertEqual(activity.speech_start_sample, 160)

    def test_auto_uses_onnx_when_cpu_asset_and_backend_are_available(self) -> None:
        with patch("voice_terminal.resources.ResourcePolicy.load",
                   return_value=ResourcePolicy({}, vad_backend="auto")), \
             patch("voice_terminal.vad.onnx_backend.OnnxStreamingModel", return_value=_FakeVadModel()) as onnx:
            detector = FsmnVadDetector(model_dir=Path("unused"), device="cpu")

        self.assertEqual(detector.backend, "onnx")
        onnx.assert_called_once()

    def test_auto_falls_back_to_funasr_when_onnx_dependency_is_missing(self) -> None:
        fallback_factory = lambda **_kwargs: _FakeVadModel()
        with patch("voice_terminal.resources.ResourcePolicy.load",
                   return_value=ResourcePolicy({}, vad_backend="auto")), \
             patch("voice_terminal.vad.onnx_backend.OnnxStreamingModel", side_effect=ImportError("not installed")), \
             patch("voice_terminal.asr.model_loader.auto_model_class", return_value=fallback_factory), \
             patch("voice_terminal.compute.device_candidates", return_value=["cpu"]):
            detector = FsmnVadDetector(model_dir=Path("unused"), device="cpu")

        self.assertEqual(detector.backend, "funasr")
        self.assertIn("ImportError", detector.load_error or "")

    def test_auto_keeps_gpu_request_on_funasr(self) -> None:
        fallback_factory = lambda **_kwargs: _FakeVadModel()
        with patch("voice_terminal.resources.ResourcePolicy.load",
                   return_value=ResourcePolicy({}, vad_backend="auto")), \
             patch("voice_terminal.vad.onnx_backend.OnnxStreamingModel") as onnx, \
             patch("voice_terminal.asr.model_loader.auto_model_class", return_value=fallback_factory), \
             patch("voice_terminal.compute.device_candidates", return_value=["cuda"]), \
             patch("voice_terminal.tensor_runtime.activate_tensor_runtime") as tensor_runtime:
            detector = FsmnVadDetector(model_dir=Path("unused"), device="cuda")

        self.assertEqual(detector.backend, "funasr")
        self.assertEqual(detector.device, "cuda")
        tensor_runtime.assert_called_once_with("cuda")
        onnx.assert_not_called()

    def test_explicit_funasr_policy_skips_onnx_even_on_cpu(self) -> None:
        fallback_factory = lambda **_kwargs: _FakeVadModel()
        with patch("voice_terminal.resources.ResourcePolicy.load",
                   return_value=ResourcePolicy({}, vad_backend="funasr")), \
             patch("voice_terminal.vad.onnx_backend.OnnxStreamingModel") as onnx, \
             patch("voice_terminal.asr.model_loader.auto_model_class", return_value=fallback_factory), \
             patch("voice_terminal.compute.device_candidates", return_value=["cpu"]):
            detector = FsmnVadDetector(model_dir=Path("unused"), device="cpu")

        self.assertEqual(detector.backend, "funasr")
        onnx.assert_not_called()


if __name__ == "__main__":
    unittest.main()
