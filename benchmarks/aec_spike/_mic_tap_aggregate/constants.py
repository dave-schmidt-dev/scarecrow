"""
Mic UID/channel facts and the target sample rate, buffer size, and probe/rate-tolerance
tunables.
"""

from __future__ import annotations

import logging

LOG = logging.getLogger("mic_tap_aggregate")

# Verified fact (see teammate brief / recon): the built-in mic's CoreAudio
# UID, transport `bltn`, MONO (1 input channel), native 48000 Hz.
MIC_UID_DEFAULT = "BuiltInMicrophoneDevice"
# Verified fact: built-in mic is mono. Combined with the tap's OWN reported
# channel count (read empirically via get_tap_format, NOT hard-assumed) this
# gives the probe's expected total channel count -- channel ORDER
# (subdevices-then-taps -> ch0=mic, ch1..N=tap) is still an assumption the
# probe reports on rather than treats as ground truth.
MIC_CHANNELS_EXPECTED = 1

TARGET_SAMPLE_RATE = 48000.0
TARGET_BUFFER_FRAMES = 1024
PROBE_DURATION_S = 4.0
DEFAULT_PHASE_B_DURATION_S = 30.0
# How far the measured effective rate may deviate from TARGET_SAMPLE_RATE
# before probe calls it a rate-mismatch failure (guards the known hazard
# above -- a 3x mismatch blows this out by ~200%, a 5% band is generous
# slack for ordinary callback/scheduling jitter, not an invitation to a real
# mismatch).
RATE_TOLERANCE_FRACTION = 0.05
