#!/usr/bin/env python3
"""Measure optional corpus replay behavior through the live VAD plumbing.

Mode (a) replays labeled clips at the live VAD-drain granularity. Mode (b)
replays them through the VAD gate and reports submitted buffers. The checked-
in fixture corpus is synthetic and is intended for hermetic plumbing checks;
results from it are not production efficacy evidence.

Every drained buffer is decoded via the resident speech daemon
(``speech_stack.client.stt_pcm``) -- the SAME STT route the live pipeline's
``BatchCoordinator``/mode-(b) uses (``scarecrow/transcriber.py``'s
``_transcribe_parakeet``), not the in-process
``speech_stack.stt.transcribe_pcm`` an earlier version of this script used.
A hallucination fragment = a non-empty daemon transcript on a drained
buffer of an EXPECTED_SILENCE clip.

This is an **opt-in, real-daemon-call script**, not part of the hermetic
test gate -- it mirrors the pattern in ``benchmarks/bench_librispeech.py``:
run it manually, on demand, against an approved corpus, with the speech
daemon already running. Importing this module does NOT touch the daemon or
the corpus; only ``main()`` does that, so Task C.2's schema-check unit test
can import the module hermetically.

Mode (b) (Tasks C.4/C.5): replays the same corpus through the REAL
VAD-gated batching pipeline instead of the raw drain granularity mode (a)
measures -- ``scarecrow.batching.BatchCoordinator.poll_drain`` ->
``_soft_drain_mic``, unmodified -- and counts how many mic submissions
survive BOTH the speech-ratio gate and the ``VAD_LOW_FLOOR_STREAK``
consecutive-low-floor-drain gate (see ``VAD_LOW_FLOOR_STREAK`` in
``scarecrow/config.py``). Mode (a)'s per-drained-buffer count is an upper
bound on what mode (b) can ever submit -- the gate can only ever merge or
drop drained buffers, never invent new ones -- so mode (b)'s count is
expected to be <= mode (a)'s.

Mechanism, per run (one run == one Config field/value pair, e.g.
``VAD_LOW_FLOOR_STREAK=S``):
    1. Set ``SCARECROW_<FIELD>=value`` in ``os.environ``, then construct a
       FRESH ``scarecrow.config.Config()`` and assert it resolved
       ``<FIELD> == value`` (see ``_resolve_fresh_config_for_field`` -- the
       PM-6 "two runs actually resolved different values" check,
       generalized (Task A0.2) from a ``VAD_LOW_FLOOR_STREAK``-only check
       to any scalar (``bool``/``int``/``float``/``str``) ``Config``
       field, coerced to that field's annotated type via
       ``dataclasses.fields`` introspection).
    2. Per corpus clip, build a FRESH, fully headless
       ``scarecrow.batching.BatchCoordinator`` (see
       ``_build_gated_coordinator``) -- construction mirrors
       ``tests/test_batching.py``'s ``_bindings()``/``FakeTranscriber``
       approach, simplified for this script's needs. ``coordinator.submit``
       is REPLACED (not wrapped) with a synchronous, thread-free capture
       function, so every "mic" submission's audio lands in a plain list
       instead of going through the real ``ThreadPoolExecutor``/daemon
       path -- this makes the whole replay deterministic and avoids the
       Metal single-thread constraint ``_ensure_executor`` documents. A
       fresh coordinator per clip (not reused across the corpus) is
       deliberate: corpus clips are independent recording sessions, and
       sharing one coordinator's low-floor-streak accumulator /
       batch-window-start across clip boundaries would glue unrelated
       clips' trailing/leading audio together.
    3. Drive a ``corpus_replay.CorpusReplayMic`` at the live poll cadence --
       ``feed_next_interval()`` then ``coordinator.poll_drain(mic, None,
       elapsed)``, exactly the loop ``scarecrow.app.ScarecrowApp``'s VAD
       poll timer runs -- until the clip is exhausted, then flush whatever
       never reached a silence boundary (see ``_replay_clip_through_gate``
       for why this can't just call ``BatchCoordinator.flush_final()``
       directly).
    4. Decode every captured mic submission via the SAME bounded-timeout
       daemon route mode (a) uses (``_decode_buffer``). A hallucination
       fragment = a non-empty daemon transcript on a submission from an
       ``EXPECTED_SILENCE`` clip.

``--knob FIELD=v1,v2,...`` (Task A0.2) runs mode (b) once per value of any
scalar ``scarecrow.config.Config`` field and prints a summary table -- the
raw A/B data for Task C.5 and the cross-check material for Task C.4. This
script builds and reports the raw numbers only; the human orchestrator owns
the C.4 cross-check ANALYSIS (interpreting differences between replay modes).
``--streak S1 S2 ...`` and ``--sweep`` are
backward-compatible aliases that desugar to
``--knob VAD_LOW_FLOOR_STREAK=S1,S2,...`` / ``--knob
VAD_LOW_FLOOR_STREAK=1,2,3`` respectively -- the original, streak-only
surface this generalizes.

Speech-preservation metric (Task A0.1): every mode above only ever measured
the COST side of gate tightening (hallucination fragments going down). It
never measured the BENEFIT-side risk -- a gate tightened too far could
silently eat real speech too. ``ClipResult.speech_preserved`` (see its
docstring) adds that missing check on ``EXPECTED_SPEECH`` clips: did any
audio survive the gate to a mic submission at all, or was the whole clip
suppressed. It is additive -- reported as an extra section in
``_print_report``'s output, computed from data both modes already collect,
with no change to any existing count.

The checked-in ``FIXTURE_CORPUS_DIR`` contains three synthetic clips (two
``EXPECTED_SILENCE`` and one ``EXPECTED_SPEECH``). See its README and
``scripts/fixtures/audio-provenance.json`` for provenance. No historical
hardware baseline is represented here.

Usage:
    .venv/bin/python scripts/efficacy_hallucination_corpus.py
    .venv/bin/python scripts/efficacy_hallucination_corpus.py \\
        --corpus-dir .logs/aec-corpus
    .venv/bin/python scripts/efficacy_hallucination_corpus.py \\
        --corpus-dir scripts/fixtures/aec-corpus   # synthetic plumbing fixture
    .venv/bin/python scripts/efficacy_hallucination_corpus.py --verbose
    .venv/bin/python scripts/efficacy_hallucination_corpus.py --mode b
    .venv/bin/python scripts/efficacy_hallucination_corpus.py --mode b \\
        --knob VAD_LOW_FLOOR_STREAK=1,2,3
    .venv/bin/python scripts/efficacy_hallucination_corpus.py --mode b \\
        --knob PDF_RENDER_TIMEOUT_SECONDS=0.001,1.0
    .venv/bin/python scripts/efficacy_hallucination_corpus.py --mode b \\
        --streak 1 2 3            # deprecated alias, see --knob
    .venv/bin/python scripts/efficacy_hallucination_corpus.py --mode b --sweep
"""

from __future__ import annotations

import argparse  # noqa: F401
import json  # noqa: F401
import os  # noqa: F401
import time  # noqa: F401
import wave  # noqa: F401
from collections.abc import Callable  # noqa: F401
from dataclasses import dataclass, field, fields  # noqa: F401
from pathlib import Path  # noqa: F401

import numpy as np  # noqa: F401
from _efficacy_corpus.constants_models import _BUSY_MAX_RETRIES as _BUSY_MAX_RETRIES
from _efficacy_corpus.constants_models import (
    _BUSY_RETRY_DELAY_SECONDS as _BUSY_RETRY_DELAY_SECONDS,
)
from _efficacy_corpus.constants_models import (
    _STT_TIMEOUT_SECONDS as _STT_TIMEOUT_SECONDS,
)
from _efficacy_corpus.constants_models import DEFAULT_CORPUS_DIR as DEFAULT_CORPUS_DIR
from _efficacy_corpus.constants_models import EXPECTED_SILENCE as EXPECTED_SILENCE
from _efficacy_corpus.constants_models import EXPECTED_SPEECH as EXPECTED_SPEECH
from _efficacy_corpus.constants_models import FIXTURE_CORPUS_DIR as FIXTURE_CORPUS_DIR
from _efficacy_corpus.constants_models import LABELS_FILENAME as LABELS_FILENAME
from _efficacy_corpus.constants_models import BufferResult as BufferResult
from _efficacy_corpus.constants_models import ClipResult as ClipResult
from _efficacy_corpus.constants_models import CorpusSchemaError as CorpusSchemaError
from _efficacy_corpus.corpus_loading import _read_wav_float32 as _read_wav_float32
from _efficacy_corpus.corpus_loading import check_corpus_schema as check_corpus_schema
from _efficacy_corpus.corpus_loading import load_labeled_clips as load_labeled_clips
from _efficacy_corpus.daemon_mode_a import _check_daemon_ready as _check_daemon_ready
from _efficacy_corpus.daemon_mode_a import _decode_buffer as _decode_buffer
from _efficacy_corpus.daemon_mode_a import _run_mode_a as _run_mode_a
from _efficacy_corpus.gated_replay import _DRAIN_DISPATCH as _DRAIN_DISPATCH
from _efficacy_corpus.gated_replay import _build_bindings as _build_bindings
from _efficacy_corpus.gated_replay import (
    _build_full_gated_coordinator as _build_full_gated_coordinator,
)
from _efficacy_corpus.gated_replay import (
    _build_gated_coordinator as _build_gated_coordinator,
)
from _efficacy_corpus.gated_replay import _FakeTranscriber as _FakeTranscriber
from _efficacy_corpus.gated_replay import (
    _replay_clip_through_gate as _replay_clip_through_gate,
)
from _efficacy_corpus.gated_replay import (
    _replay_clip_with_injected_drain as _replay_clip_with_injected_drain,
)
from _efficacy_corpus.knob_config import _SUPPORTED_KNOB_TYPES as _SUPPORTED_KNOB_TYPES
from _efficacy_corpus.knob_config import _coerce_knob_value as _coerce_knob_value
from _efficacy_corpus.knob_config import _parse_knob_arg as _parse_knob_arg
from _efficacy_corpus.knob_config import (
    _resolve_fresh_config_for_field as _resolve_fresh_config_for_field,
)
from _efficacy_corpus.knob_config import (
    _resolve_knob_selection as _resolve_knob_selection,
)
from _efficacy_corpus.orchestration import main as main
from _efficacy_corpus.orchestration import run_mode_b_for_knob as run_mode_b_for_knob
from _efficacy_corpus.reporting import _print_report as _print_report
from _efficacy_corpus.reporting import _print_sweep_table as _print_sweep_table
from corpus_replay import CorpusReplayMic  # noqa: F401

__all__ = [
    "DEFAULT_CORPUS_DIR",
    "EXPECTED_SILENCE",
    "EXPECTED_SPEECH",
    "FIXTURE_CORPUS_DIR",
    "LABELS_FILENAME",
    "_BUSY_MAX_RETRIES",
    "_BUSY_RETRY_DELAY_SECONDS",
    "_DRAIN_DISPATCH",
    "_STT_TIMEOUT_SECONDS",
    "_SUPPORTED_KNOB_TYPES",
    "BufferResult",
    "ClipResult",
    "CorpusSchemaError",
    "_FakeTranscriber",
    "_build_bindings",
    "_build_full_gated_coordinator",
    "_build_gated_coordinator",
    "_check_daemon_ready",
    "_coerce_knob_value",
    "_decode_buffer",
    "_parse_knob_arg",
    "_print_report",
    "_print_sweep_table",
    "_read_wav_float32",
    "_replay_clip_through_gate",
    "_replay_clip_with_injected_drain",
    "_resolve_fresh_config_for_field",
    "_resolve_knob_selection",
    "_run_mode_a",
    "check_corpus_schema",
    "load_labeled_clips",
    "main",
    "run_mode_b_for_knob",
]


if __name__ == "__main__":
    main()
