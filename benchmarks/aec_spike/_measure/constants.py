"""Shared defaults for the ducking (K-1) and bleed (K-3) measurement protocols."""

from __future__ import annotations

import logging
from pathlib import Path

LOG = logging.getLogger("aec_measure")

# ---------------------------------------------------------------------------
# Shared defaults
# ---------------------------------------------------------------------------
DEFAULT_DUCKING_WINDOW_S = 8.0
DEFAULT_DUCKING_CYCLES = 3
# K-1 PASS threshold per plan Task 1.2: "raw-mic sustained RMS delta < ~1 dB".
DUCKING_PASS_DELTA_DB = 1.0
# CR-10 de-confounding tolerance: VolumeScalar readings within this band are
# treated as "stable" (float32 property + measurement jitter, not a real
# device-gain shift).
VOLUME_SCALAR_STABLE_EPS = 0.005

DEFAULT_BLEED_AUDIO = Path.home() / "recordings" / "example_session" / "audio_sys.flac"
DEFAULT_BLEED_DURATION_S = 120.0
# Line-count granularity: matches scarecrow.config.Config.BATCH_INTERVAL (5s)
# -- not imported directly (that import is deferred like everything else
# scarecrow-side; see module docstring), just numerically aligned so the
# "line" unit means roughly what it means in production batching.
DEFAULT_BLEED_CHUNK_S = 5.0
