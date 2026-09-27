"""
Shared tunables: session/evidence defaults, APM frame sizing, bulk-delay/drift search
bounds, and the --diagnose sweep + ERLE-verdict thresholds.
"""

from __future__ import annotations

import logging
from pathlib import Path

LOG = logging.getLogger("aec3_ceiling")

DEFAULT_SESSION_DIR = Path.home() / "recordings" / "example_session"
DEFAULT_MAX_SECONDS = 360.0
DEFAULT_EVIDENCE_DIR = Path(__file__).resolve().parent.parent / "evidence"

# WebRTC APM native band; also scarecrow's own STT rate (Config.SAMPLE_RATE)
# -- running the APM at this rate directly means the cleaned output needs no
# further resample before hitting the transcriber, and sidesteps having to
# verify AEC3 behavior at non-native rates (Step 0 found it silently accepts
# any rate, even ones where `sr * 0.01` isn't an integer -- see _run_apm's
# guard).
APM_SAMPLE_RATE = 16000
FRAME_MS = 10.0
FRAME_SAMPLES = int(APM_SAMPLE_RATE * FRAME_MS / 1000)

# Cross-correlation search bounds for bulk-delay estimation. Per the plan,
# both tracks begin near session start (t0), so delay should be small
# (acoustic path + buffering, low hundreds of ms at most) -- 3s of search
# margin is generous slack, not an expectation of that much real delay.
BULK_ALIGN_WINDOW_S = 30.0
MAX_LAG_S = 3.0

# Drift check: N windows spread across the (possibly --max-seconds
# truncated) duration, each independently cross-correlated, then a linear
# fit of lag-vs-time -> ppm. Both tracks here come off the SAME machine's
# CoreAudio HAL (a single clock domain for mic + sys tap), unlike the
# cross-device BT-output scenario drift is a known killer for -- so ~0 ppm
# here would not be surprising, but the check is real, not decorative.
DRIFT_WINDOW_COUNT = 6
DRIFT_WINDOW_S = 15.0
DRIFT_PPM_CORRECTION_THRESHOLD = 5.0
# Sanity ceiling on the fitted ppm itself -- distinct from the correction
# THRESHOLD above. Consumer crystal drift is cited in the plan doc as
# +/-20-50 ppm; this fixture's mic track runs very quiet (~0.0005-0.0007
# RMS vs sys ~0.1-0.16, verified during this spike), and per-window
# cross-correlation on a near-silent signal can lock onto quasi-periodic
# structure (e.g. steady background machine noise) instead of the true fixed delay --
# empirically this produced a 6-window fit of ~-86,000 ppm on a 30s probe,
# which is not real drift, it's a garbage fit. Anything beyond this ceiling
# is treated as an unreliable estimate and the correction is skipped rather
# than applied (applying a wrong multi-percent resample would silently
# corrupt the mic track far worse than doing nothing).
DRIFT_PPM_SANITY_MAX = 200.0

# --- --diagnose mode: drift-vs-fundamental disambiguation ---
# On louder, real-content fixtures the windowed-lag estimator has produced a
# STABLE, repeatable ~-1020 ppm on two independent recordings -- unlike the
# quiet-mic fixture's noisy sign-flipping estimate, this looks like real drift,
# not noise (scarecrow's actual capture path is mic via PortAudio/sounddevice
# + sys via a separate CoreAudio process tap: two genuinely independent
# clock domains, no drift compensation -- exactly what the future mic+tap
# aggregate's kAudioSubTapDriftCompensationKey exists to fix). --diagnose
# runs an independent, ground-truth ERLE sweep over candidate ppm rather
# than trusting the (possibly-too-conservative) DRIFT_PPM_SANITY_MAX
# dismissal above, to tell whether a failing ceiling result is because the
# audio is drift-misaligned (fixable live) or because AEC3 itself can't
# cancel this bleed profile (not fixable by any alignment).
DEFAULT_TIME_WINDOW_S = 30.0  # time-resolved ERLE window width
DEFAULT_SWEEP_WINDOW_S = 120.0  # bounded sub-window used per sweep point (speed)
DEFAULT_SWEEP_PPM_MIN = -2500.0
DEFAULT_SWEEP_PPM_MAX = 1000.0
DEFAULT_SWEEP_COARSE_STEP_PPM = 100.0
DEFAULT_SWEEP_FINE_RADIUS_PPM = 150.0
DEFAULT_SWEEP_FINE_STEP_PPM = 10.0
# ERLE (dB) considered "strong cancellation recovered" for the DRIFT-LIMITED
# verdict -- per the team's guidance (">15-20dB, cleaned_bleed -> near 0").
# Treated as EITHER an absolute floor OR a big enough RELATIVE lift over the
# 0ppm baseline -- an absolute-only gate is brittle at the boundary (a real
# run scored 14.48dB against a 2.16dB baseline, a 12+dB lift with bleed
# collapsing 50->2, and a hard ">=15.0" gate alone would have mislabeled
# that FUNDAMENTAL on a 0.5dB technicality). The bleed-count collapse below
# is the primary signal (matches the plan's own "STT line count is the
# right primary metric, ERLE is secondary"); the ERLE checks exist to rule
# out a bleed-count improvement that's just measurement noise.
DRIFT_LIMITED_ERLE_DB = 15.0
DRIFT_LIMITED_ERLE_LIFT_DB = 8.0
# "near 0" bleed at the best ppm, as a fraction of the raw baseline count.
DRIFT_LIMITED_BLEED_FRACTION = 0.2
