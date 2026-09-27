"""
Shared defaults, WER tokenizer, the built-in Rainbow Passage WER reference text, and the
empty-capture error type raised by both capture backends.
"""

from __future__ import annotations

import logging
import re

LOG = logging.getLogger("aec_archive_quality")

DEFAULT_CAPTURE_DURATION_S = 45.0

# Word-tokenizer for WER: lowercase, strip punctuation, keep internal
# apostrophes (e.g. "don't"). No external dependency (spec: inline WER only).
_WORD_RE = re.compile(r"[a-z0-9']+")

# The Rainbow Passage -- public domain (Fairbanks, 1960), NOT the owner's own
# speech/PHI. Used verbatim as the built-in WER reference for `session` so it
# never needs a --reference-text file; printed on screen for the owner to
# read aloud, which is fine under CR-1 (CR-1 only forbids printing the
# TRANSCRIBED result, never this fixed reference text).
RAINBOW_PASSAGE = (
    "When the sunlight strikes raindrops in the air, they act as a prism "
    "and form a rainbow. The rainbow is a division of white light into "
    "many beautiful colors. These take the shape of a long round arch, "
    "with its path high above, and its two ends apparently beyond the "
    "horizon. There is, according to legend, a boiling pot of gold at one "
    "end. People look, but no one ever finds it. When a man looks for "
    "something beyond his reach, his friends say he is looking for the "
    "pot of gold at the end of the rainbow."
)


class EmptyCaptureError(RuntimeError):
    """Raised when a capture produced zero audio frames.

    The interactive `session` subcommand's stop signal is a bare ENTER
    keypress -- pressing it before/instantly after starting yields nothing
    to write. Callers catch this and re-prompt rather than leaving a
    zero-frame WAV sitting in evidence/.
    """
