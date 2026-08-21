"""Focused contracts for the hardware-free live processing seam."""

from __future__ import annotations

import ast
import importlib
import unittest
from pathlib import Path

import numpy as np

from scarecrow.live_processing import (
    FRAME_SAMPLES,
    NearFarFrameProcessor,
    vad_decision,
)


class LiveProcessingTests(unittest.TestCase):
    def test_module_has_no_hardware_imports(self) -> None:
        source_path = Path(__file__).parents[1] / "scarecrow" / "live_processing.py"
        tree = ast.parse(source_path.read_text())
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertNotIn("sounddevice", imported)
        self.assertNotIn("audio_tap", imported)
        self.assertNotIn("soundfile", imported)
        self.assertNotIn("livekit", imported)

    def test_import_and_construction_are_hardware_free(self) -> None:
        module = importlib.import_module("scarecrow.live_processing")
        processor = module.NearFarFrameProcessor()
        self.assertEqual(processor.discontinuities, 0)

    def test_frame_ordering_and_discontinuity_reset(self) -> None:
        seen: list[tuple[float, float]] = []

        def transform(near: np.ndarray, far: np.ndarray) -> np.ndarray:
            seen.append((float(near[0]), float(far[0])))
            return near

        processor = NearFarFrameProcessor(on_frame=transform)
        block = np.full(FRAME_SAMPLES, 1.0, dtype=np.float32)
        processor.push(block, np.full_like(block, 10.0), sequence=0)
        processor.push(block, np.full_like(block, 20.0), sequence=2)

        self.assertEqual(seen, [(1.0, 10.0), (1.0, 20.0)])
        self.assertEqual(processor.discontinuities, 1)
        self.assertEqual(len(processor._near_carry), 0)
        self.assertEqual(len(processor._far_carry), 0)

    def test_cleaned_frame_and_vad_decision_match_replay_contract(self) -> None:
        near = np.linspace(-0.25, 0.25, FRAME_SAMPLES, dtype=np.float32)
        far = np.zeros_like(near)
        processor = NearFarFrameProcessor()
        cleaned = processor.push(near, far)

        np.testing.assert_allclose(cleaned[0], near)
        live = vad_decision(
            [0.01, 0.03, 0.02, 0.04],
            silence_threshold=0.04,
            min_speech_ratio=0.5,
        )
        replay = vad_decision(
            [0.01, 0.03, 0.02, 0.04],
            silence_threshold=0.04,
            min_speech_ratio=0.5,
        )
        self.assertEqual(live, replay)
        self.assertTrue(live.accepted)

    def test_mismatched_blocks_are_rejected(self) -> None:
        processor = NearFarFrameProcessor()
        with self.assertRaises(ValueError):
            processor.push(np.zeros(2), np.zeros(1))


if __name__ == "__main__":
    unittest.main()
