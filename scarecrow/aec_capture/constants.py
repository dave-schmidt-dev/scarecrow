"""Module logger and APM frame-size constants."""

from __future__ import annotations

import logging

log = logging.getLogger("scarecrow.aec_capture")

# WebRTC APM's native band -- also scarecrow's own STT rate (Config.SAMPLE_RATE
# default). Matches benchmarks/aec_spike/aec3_ceiling.py's APM_SAMPLE_RATE.
APM_SAMPLE_RATE = 16000
FRAME_MS = 10.0
FRAME_SAMPLES = int(APM_SAMPLE_RATE * FRAME_MS / 1000)  # 160

# Liveness watchdog: no audio callback within this many seconds -> not alive.
# Mirrors AudioRecorder.seconds_since_last_callback's staleness notion; a
# fixed threshold (rather than a cfg field) per the integration contract
# ("a simple >2s staleness -> not alive is fine").
STALENESS_THRESHOLD_SECONDS = 2.0

# Bounded so a stalled processing thread can't grow the callback-side queue
# without limit -- the audio callback drops frames rather than blocking
# (matches AudioRecorder's bounded write queue + put_nowait/suppress pattern).
_QUEUE_MAXSIZE = 200
