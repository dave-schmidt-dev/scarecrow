"""Segment-counting helpers — a stdlib-only leaf module.

Shared home for ``_max_ondisk_segment`` and ``_count_segments``, previously
duplicated in ``scarecrow.__main__`` and ``scarecrow.speaker_bootstrap``.

Leaf-purity contract: this module imports **only** the standard library
(``re``, ``json``, ``pathlib.Path``). It MUST NOT import any ``scarecrow.*``
module and MUST NOT call ``configure_runtime_environment()``. That is what
lets both call sites import it at module scope without pulling in the runtime
side effects of ``__main__`` (which runs ``configure_runtime_environment()``
at import time). ``tests/test_segments.py`` pins this purity in a fresh
subprocess — keep the import list stdlib-only.

Error semantics (canonical, stricter of the two former copies):

* ``_count_segments`` catches only :class:`json.JSONDecodeError` per transcript
  line (a malformed line is skipped, not fatal).
* An OSError from ``transcript.open()`` **propagates** out of this leaf; it is
  not swallowed here. Callers that need to degrade gracefully on a transient
  filesystem error must wrap the call themselves (see
  ``scarecrow.speaker_bootstrap.precompute_session``).
"""

from __future__ import annotations

import json
import re
from pathlib import Path


def _max_ondisk_segment(session_dir: Path) -> int:
    """Highest segment number with an on-disk mic or sys audio file.

    Every segment bump in ``app.py`` (normal time-based rotation,
    input-device switch, sys-source switch/fallback, and audio-device
    hot-plug refresh) constructs a fresh recorder for the new segment via
    ``_build_recorders_for_segment`` — which is what actually creates
    ``audio_seg{N}.wav``/``audio_sys_seg{N}.wav`` — before, or in place of,
    any transcript event describing the bump. One bump path (a failed
    sys-focus tap rebuild recovering onto a fresh segment) writes NO
    transcript event at all. On-disk audio files are therefore the ground
    truth for the true segment count; a transcript-event tally alone can
    under-count.
    """
    highest = 1
    for pattern in ("audio_seg*", "audio_sys_seg*"):
        for path in session_dir.glob(pattern):
            match = re.search(r"_seg(\d+)\.(?:wav|flac)$", path.name)
            if match:
                highest = max(highest, int(match.group(1)))
    return highest


def _count_segments(transcript: Path) -> int:
    """Count segments by tallying ``segment_boundary`` events, reconciled
    against on-disk audio segment files.

    A handful of mid-session events bump the live segment counter
    (``_current_segment`` in ``app.py``) without writing a
    ``segment_boundary`` event: ``input_device_changed``,
    ``sys_source_changed``, ``sys_source_fallback``, and
    ``audio_devices_refreshed`` — and a failed sys-focus tap rebuild bumps
    the segment while writing no event at all. Tallying only
    ``segment_boundary`` therefore under-counts on the standalone
    reprocess/resummarize path, orphaning the post-switch
    ``audio_seg{N}.wav`` from diarization/summarization. Reconciling
    against ``_max_ondisk_segment`` catches every case, since every bump
    path writes a fresh audio file for the bumped segment regardless of
    which (if any) transcript event accompanies it.

    A malformed transcript line is skipped (only :class:`json.JSONDecodeError`
    is caught). An OSError from opening ``transcript`` is **not** caught here —
    it propagates to the caller (see module docstring).
    """
    n = 1
    with transcript.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                if json.loads(line).get("type") == "segment_boundary":
                    n += 1
            except json.JSONDecodeError:
                pass
    return max(n, _max_ondisk_segment(transcript.parent))
