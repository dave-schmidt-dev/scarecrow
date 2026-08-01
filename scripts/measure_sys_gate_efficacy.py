"""Task B3.2 (Cluster 2): measure the sys near-silence gate's efficacy.

BUILD/MEASURE ONLY. This script produces a before/after efficacy table for
``BatchCoordinator._sys_gate_helper`` (``scarecrow/batching.py`` ~716,
landed in B1.3) against the pinned A0.3 fixture corpus
(``scripts/fixtures/aec-corpus/``). It does **not** change any Config
default, does not modify any production module, and does not activate
anything for live use -- see this module's own "no side effects" note
below. Certification/activation of an observable-behavior change is owner
territory (per the plan doc, §5 Phase 1.8 / Phase 3.2) -- this script only
measures and reports.

What "the gate" is, precisely
------------------------------
``_sys_gate_helper(audio, chunk_energies)`` is the near-silence
speech-ratio gate B1.3 added to the sys **force-flush** call sites --
``pause_drain`` (Stage 2), ``_boundary_drain_unconditional``, and
``_boundary_drain_checked`` (``batching.py:278/324/377``). All three call
``sys_cap.drain_buffer_with_energies()`` (a hard flush-all, NOT a
``drain_to_silence`` silence-scan -- sys has no natural buffer
segmentation the way mic's ``VAD_MIN_SILENCE_MS`` scan produces) and then
pipe the result through ``_sys_gate_helper``, which suppresses the buffer
(returns ``None``, increments ``self._sys_suppressed_count``) if its
speech-ratio (energy_floor = ``SYS_VAD_SILENCE_THRESHOLD * 0.5``,
threshold = ``SYS_VAD_MIN_SPEECH_RATIO``) is too low. Before B1.3, these
three sites submitted ``drain_buffer_with_energies()``'s result
UNCONDITIONALLY -- "before" below reproduces that literally: the same
buffer stream, with no filtering.

``_soft_drain_sys`` (the POLL path, via ``_drain_sys_gate_and_submit``) is
a *different*, pre-existing gate (same speech-ratio test, applied at a
``drain_to_silence`` boundary) that predates B1.3 and is NOT what this
task measures -- B3.2 is specifically about the force-flush sites' new
gate. ``flush_final``'s sys tail deliberately bypasses
``_sys_gate_helper`` (batching.py:1060 comment, "shutdown may be exempt")
and is likewise out of scope here.

Methodology: synthetic boundary cadence
----------------------------------------
Production boundary events (pause / segment rotation / sys-focus change /
manual flush) are user- or environment-driven, not periodic -- there is no
Config constant for "how often a boundary event fires". To get more than
one buffer per clip (a single whole-clip flush would only yield 3 data
points total), this script simulates boundary events firing at a fixed
synthetic interval, via ``CorpusReplaySysCapture(preload=False)`` +
``feed_next_interval()`` (the same incremental-feed mechanism
``CorpusReplaySysCapture``'s own docstring earmarks for "a future
incremental-feed use ... mirroring ``CorpusReplayMic.iter_drained_buffers``
... B3.2's sys gate measurement").

The primary interval is ``SYS_VAD_MAX_BUFFER_SECONDS`` (10s) -- the one
Config constant that already represents "how large a sys buffer is
allowed to grow before being hard-drained" on the (separate) poll path,
making it the closest principled stand-in for "how much audio a boundary
event might see" rather than an arbitrary pick. A secondary robustness
pass at 3s and 5s (cheap: energy-ratio-only, no daemon decode) checks that
the suppression behavior isn't an artifact of the specific cadence chosen.

No production code is touched: every buffer is produced by the REAL
``scarecrow.sys_audio.SystemAudioCapture.drain_buffer_with_energies``
(via ``CorpusReplaySysCapture``, which subclasses it without ever calling
its hardware-touching ``__init__``) and gated by the REAL, unmodified
``BatchCoordinator._sys_gate_helper`` -- nothing here reimplements the
gate logic. The one ``BatchCoordinator`` this script constructs is
throwaway (built via ``efficacy_hallucination_corpus._build_bindings``,
the same fake-bindings helper the existing harness already uses for a
daemon-free, hardware-free, Textual-free coordinator) and is never wired
into the running app.

Usage:

    .venv/bin/python scripts/measure_sys_gate_efficacy.py

Requires the resident speech daemon (``local.speechd``) for the daemon
decode pass -- same requirement as ``efficacy_hallucination_corpus.py``'s
mode (a)/(b). The cheap energy-only robustness pass needs no daemon.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))

from corpus_replay import CorpusReplaySysCapture  # noqa: E402
from efficacy_hallucination_corpus import (  # noqa: E402
    EXPECTED_SILENCE,
    EXPECTED_SPEECH,
    FIXTURE_CORPUS_DIR,
    BufferResult,
    _build_bindings,
    _check_daemon_ready,
    _decode_buffer,
    load_labeled_clips,
)

from scarecrow.batching import BatchCoordinator  # noqa: E402
from scarecrow.config import config as _default_cfg  # noqa: E402

# Primary cadence: see module docstring "Methodology" section.
PRIMARY_BOUNDARY_INTERVAL_SECONDS = 10.0  # == SYS_VAD_MAX_BUFFER_SECONDS
# Cheap (no-decode) robustness cadences.
ROBUSTNESS_INTERVALS_SECONDS = (3.0, 5.0, 10.0)
# A second, DAEMON-DECODED pass at a short cadence matching the mic path's
# own natural buffer granularity (A0.3 fixture README: ~89 mic buffers over
# ~123s combined EXPECTED_SILENCE duration, i.e. ~1.38s/buffer on average).
# The primary (10s) pass alone cannot show whether sys hallucinates the way
# mic does at comparable buffer sizes -- a 10-13s buffer averages a lot of
# near-silence content together, and Parakeet's hallucination behavior is
# specifically a SHORT-near-silence-window phenomenon (module docstring of
# efficacy_hallucination_corpus.py). This pass checks that directly.
SHORT_BOUNDARY_INTERVAL_SECONDS = 1.4


@dataclass
class SysBoundaryBuffer:
    """One synthetic boundary-drain buffer: raw content + both gate verdicts."""

    index: int
    duration_seconds: float
    chunk_energies: list[float]
    raw_audio: np.ndarray  # always present -- "before" never filters
    gated_audio: np.ndarray | None  # None means the gate suppressed it


@dataclass
class SysClipMeasurement:
    filename: str
    label: str
    duration_seconds: float
    boundary_interval_seconds: float
    buffers: list[SysBoundaryBuffer] = field(default_factory=list)

    @property
    def before_count(self) -> int:
        """Buffers that would have been submitted with the gate bypassed."""
        return len(self.buffers)

    @property
    def after_count(self) -> int:
        """Buffers that survive the real, gated path."""
        return sum(1 for b in self.buffers if b.gated_audio is not None)

    @property
    def suppressed_count(self) -> int:
        return self.before_count - self.after_count


def _iter_sys_boundary_buffers(
    sys_cap: CorpusReplaySysCapture,
    cfg,
    boundary_interval_seconds: float,
) -> list[tuple[np.ndarray, list[float]]]:
    """Feed *sys_cap* incrementally, draining a RAW (ungated) buffer every
    *boundary_interval_seconds* via ``drain_buffer_with_energies()`` --
    simulating a boundary event (pause/rotation/sys-focus-change) firing at
    that synthetic cadence. See module docstring's "Methodology" section
    for why this cadence is a stand-in, not a measured production value.

    Cadence is measured against ``sys_cap.buffer_seconds`` (the ACTUAL
    accumulated buffer duration — real chunk-sample count / sample rate),
    not against a running tally of nominal poll-interval ticks. The two
    diverge: one ``feed_next_interval()`` call appends
    ``round(VAD_POLL_INTERVAL_MS / chunk_ms)`` whole chunks
    (``round(150 / 100) == 2`` chunks == 200ms of audio for the default
    100ms sys chunk size), not a literal 150ms — so counting elapsed_ms in
    units of ``VAD_POLL_INTERVAL_MS`` per call silently overshoots the
    intended boundary by ~33%. Reading ``buffer_seconds`` directly (the
    same property a real boundary-drain call site would consult) avoids
    that drift and drains at the labeled cadence.

    A final flush after the clip is exhausted catches whatever tail never
    reached a synthetic boundary tick, mirroring every other harness
    replay loop's own end-of-clip catch-all (``CorpusReplayMic.
    iter_drained_buffers`` / ``_replay_clip_through_gate``).
    """
    out: list[tuple[np.ndarray, list[float]]] = []

    while sys_cap.feed_next_interval():
        if sys_cap.buffer_seconds >= boundary_interval_seconds:
            result = sys_cap.drain_buffer_with_energies()
            if result is not None:
                audio, chunk_energies = result
                if len(audio) > 0:
                    out.append((audio, chunk_energies))

    result = sys_cap.drain_buffer_with_energies()
    if result is not None:
        audio, chunk_energies = result
        if len(audio) > 0:
            out.append((audio, chunk_energies))

    return out


def _measure_clip_energy_only(
    clip_path: Path,
    label: str,
    cfg,
    coordinator: BatchCoordinator,
    boundary_interval_seconds: float,
) -> SysClipMeasurement:
    """Energy-ratio-only pass (no daemon decode) -- used for the cheap
    cross-cadence robustness check. ``coordinator._sys_gate_helper`` is the
    real, unmodified gate; calling it does not decode or submit anything.
    """
    sys_cap = CorpusReplaySysCapture(clip_path, cfg=cfg, preload=False)
    duration_seconds = sys_cap.buffer_seconds  # 0 before any feed; set after below
    raw_buffers = _iter_sys_boundary_buffers(sys_cap, cfg, boundary_interval_seconds)
    duration_seconds = sum(len(a) for a, _ in raw_buffers) / cfg.SAMPLE_RATE

    measurement = SysClipMeasurement(
        filename=clip_path.name,
        label=label,
        duration_seconds=duration_seconds,
        boundary_interval_seconds=boundary_interval_seconds,
    )
    for i, (audio, chunk_energies) in enumerate(raw_buffers):
        gated = coordinator._sys_gate_helper(audio.copy(), list(chunk_energies))
        measurement.buffers.append(
            SysBoundaryBuffer(
                index=i,
                duration_seconds=len(audio) / cfg.SAMPLE_RATE,
                chunk_energies=chunk_energies,
                raw_audio=audio,
                gated_audio=gated,
            )
        )
    return measurement


def _decode_measurement(
    measurement: SysClipMeasurement, cfg
) -> tuple[list[BufferResult], list[BufferResult]]:
    """Decode every buffer's "before" (raw) content, and separately decode
    the subset that survives the gate for "after". Suppressed buffers are
    NOT decoded for "after" -- in production they never reach the STT
    daemon at all, so a decode there would misrepresent what the gate
    actually does (measure the daemon's opinion on audio it never sees)."""
    before: list[BufferResult] = []
    after: list[BufferResult] = []
    for buf in measurement.buffers:
        text, skipped = _decode_buffer(buf.raw_audio, cfg)
        before.append(
            BufferResult(
                index=buf.index,
                duration_seconds=buf.duration_seconds,
                text=text,
                skipped=skipped,
            )
        )
        if buf.gated_audio is not None:
            # Gate is a pure filter -- identical content survives unchanged,
            # so the daemon's decode is deterministic-identical to "before"'s
            # decode of the same samples. Reuse it rather than re-decoding
            # the exact same audio a second time against the shared daemon.
            after.append(
                BufferResult(
                    index=buf.index,
                    duration_seconds=buf.duration_seconds,
                    text=text,
                    skipped=skipped,
                )
            )
    return before, after


def _hallucinated_count(results: list[BufferResult], label: str) -> int:
    if label != EXPECTED_SILENCE:
        return 0
    return sum(1 for r in results if r.non_empty)


def _skipped_count(results: list[BufferResult]) -> int:
    return sum(1 for r in results if r.skipped)


def _run_decoded_pass(
    label_str: str, resolved_labels: dict[str, str], cfg, bindings, interval: float
) -> dict:
    """Run a full daemon-decoded before/after pass at *interval* across every
    fixture clip; print per-buffer detail and return aggregate totals."""
    print(f"=== {label_str} (boundary interval = {interval:.1f}s) ===")
    rows = []
    total_before_halluc = 0
    total_after_halluc = 0
    total_before_buffers = 0
    total_after_buffers = 0
    total_skipped = 0
    speech_row = None

    for filename in sorted(resolved_labels):
        label = resolved_labels[filename]
        clip_path = FIXTURE_CORPUS_DIR / filename
        coordinator = BatchCoordinator(bindings)  # fresh _sys_suppressed_count per clip
        measurement = _measure_clip_energy_only(
            clip_path, label, cfg, coordinator, interval
        )
        before, after = _decode_measurement(measurement, cfg)

        before_halluc = _hallucinated_count(before, label)
        after_halluc = _hallucinated_count(after, label)
        skipped = _skipped_count(before) + _skipped_count(after)

        print(f"{filename}: label={label} duration={measurement.duration_seconds:.2f}s")
        for i, buf in enumerate(measurement.buffers):
            suppressed = buf.gated_audio is None
            b = before[i]
            # Energy summary is diagnostic-only (min/max raw chunk energy),
            # not a reimplementation of the gate's speech_ratio math -- lets
            # a reader independently judge "is a suppressed-but-non-empty
            # transcript a real word or a near-silence hallucination" without
            # re-deriving _sys_gate_helper's own threshold logic here.
            if buf.chunk_energies:
                e_min, e_max = min(buf.chunk_energies), max(buf.chunk_energies)
                energy_summary = f"E[min={e_min:.4f} max={e_max:.4f}]"
            else:
                energy_summary = "E[n/a]"
            print(
                f"  buf[{i}] dur={buf.duration_seconds:.2f}s "
                f"suppressed={suppressed} raw_non_empty={b.non_empty} "
                f"{energy_summary} text={b.text[:80]!r}"
            )
        print(
            f"  -> before: {measurement.before_count} buffers, "
            f"{before_halluc} hallucination fragments "
            f"(EXPECTED_SILENCE only)\n"
            f"  -> after:  {measurement.after_count} buffers survived, "
            f"{measurement.suppressed_count} suppressed, "
            f"{after_halluc} hallucination fragments\n"
            f"  -> coordinator._sys_suppressed_count = "
            f"{coordinator._sys_suppressed_count}"
        )
        assert coordinator._sys_suppressed_count == measurement.suppressed_count, (
            "the gate's own aggregate counter disagrees with this script's "
            "independent suppressed-buffer count -- investigate before "
            "trusting either number"
        )
        print()

        row = {
            "filename": filename,
            "label": label,
            "before_buffers": measurement.before_count,
            "before_halluc": before_halluc,
            "after_buffers": measurement.after_count,
            "after_halluc": after_halluc,
            "suppressed": measurement.suppressed_count,
            "skipped": skipped,
        }
        rows.append(row)
        total_before_buffers += measurement.before_count
        total_after_buffers += measurement.after_count
        total_before_halluc += before_halluc
        total_after_halluc += after_halluc
        total_skipped += skipped
        if label == EXPECTED_SPEECH:
            speech_row = row

    print(f"=== {label_str} totals ===")
    print(
        f"before: {total_before_buffers} buffers, {total_before_halluc} "
        f"hallucination fragments\n"
        f"after:  {total_after_buffers} buffers, {total_after_halluc} "
        f"hallucination fragments, "
        f"{total_before_buffers - total_after_buffers} suppressed\n"
        f"skipped (daemon busy, invalidates run if > 0): {total_skipped}"
    )
    print()

    return {
        "interval": interval,
        "rows": rows,
        "total_before_buffers": total_before_buffers,
        "total_after_buffers": total_after_buffers,
        "total_before_halluc": total_before_halluc,
        "total_after_halluc": total_after_halluc,
        "total_skipped": total_skipped,
        "speech_row": speech_row,
    }


def main() -> None:
    cfg = _default_cfg
    resolved_labels = load_labeled_clips(FIXTURE_CORPUS_DIR)
    if not resolved_labels:
        print(f"ERROR: no usable clips found in {FIXTURE_CORPUS_DIR}")
        raise SystemExit(1)

    print(f"Checking speech daemon readiness (model: {cfg.PARAKEET_MODEL})...")
    _check_daemon_ready(cfg)
    print()

    bindings = _build_bindings(cfg)

    primary = _run_decoded_pass(
        "Primary pass (== SYS_VAD_MAX_BUFFER_SECONDS)",
        resolved_labels,
        cfg,
        bindings,
        PRIMARY_BOUNDARY_INTERVAL_SECONDS,
    )
    short = _run_decoded_pass(
        "Short-cadence pass (mic-comparable buffer granularity)",
        resolved_labels,
        cfg,
        bindings,
        SHORT_BOUNDARY_INTERVAL_SECONDS,
    )
    total_skipped = primary["total_skipped"] + short["total_skipped"]
    speech_row = short["speech_row"] or primary["speech_row"]

    # ---- Robustness pass: energy-only, no daemon, across cadences ----
    print("=== Robustness pass (energy-ratio-only, no daemon decode) ===")
    robustness_rows = []
    for interval in ROBUSTNESS_INTERVALS_SECONDS:
        for filename in sorted(resolved_labels):
            label = resolved_labels[filename]
            clip_path = FIXTURE_CORPUS_DIR / filename
            coordinator = BatchCoordinator(bindings)
            measurement = _measure_clip_energy_only(
                clip_path, label, cfg, coordinator, interval
            )
            robustness_rows.append(
                {
                    "interval": interval,
                    "filename": filename,
                    "label": label,
                    "before_buffers": measurement.before_count,
                    "after_buffers": measurement.after_count,
                    "suppressed": measurement.suppressed_count,
                }
            )
            print(
                f"interval={interval:.0f}s {filename}: before="
                f"{measurement.before_count} after={measurement.after_count} "
                f"suppressed={measurement.suppressed_count}"
            )
    print()

    if total_skipped > 0:
        print(
            "WARNING: this run had daemon-busy skips -- NOT a valid baseline "
            "per the fixture's validity rule (README.md). Re-run before "
            "trusting these numbers."
        )

    if (
        speech_row is not None
        and speech_row["before_buffers"] != speech_row["after_buffers"]
    ):
        print(
            "NOTE: the gate suppressed at least one buffer on the "
            "EXPECTED_SPEECH clip (short-cadence pass preferred over "
            "primary when both are available -- see which pass actually "
            "shows it above) -- a speech-preservation cost. See the "
            "report for detail."
        )

    print(
        "Done. See scripts/fixtures/aec-corpus/B3.2-sys-gate-efficacy-report.md "
        "for the durable before/after report (written separately by hand from "
        "this run's output, per the plan doc's B3.2 deliverable format)."
    )


if __name__ == "__main__":
    main()
