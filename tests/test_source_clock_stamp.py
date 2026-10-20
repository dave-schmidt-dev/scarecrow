"""Shared host-clock stamps: chain, writer anchors and capture wiring.

Every clock is injected; no audio device is opened.
"""

from __future__ import annotations

import itertools
import logging
import queue
import time
from dataclasses import replace

import numpy as np
import pytest

from scarecrow.source_clock_feed import PassiveSourceClock
from scarecrow.source_clock_stamp import (
    MIC_STAMP_METHOD,
    SYS_STAMP_METHOD,
    ArchiveAlignment,
    HostClockChain,
)
from scarecrow.source_sample_clock import CallbackExtent, ClockContext, ClockEnvelope
from scarecrow.source_span_buffer import (
    FrozenSpanMap,
    compact_acknowledged_spans,
    withhold_cross_epoch_authority,
)

RATE = 48000
FRAMES = 480  # 10 ms
STEP = 10_000_000
T0 = 5_000_000_000
LOG = logging.getLogger("test")


def context(source="mic", asset="audio", epoch="epoch"):
    return ClockContext(
        "rec-1",
        1,
        source,
        "1",
        asset,
        epoch,
        RATE,
        ("ch0",),
        "a" * 64,
        None,
        None,
        f"{source}-1",
    )


class Sink:
    def __init__(self):
        self.frames = 0

    def tell(self):
        return self.frames

    def write(self, data):
        self.frames += len(data)


# -- chain -------------------------------------------------------------------


def test_first_stamp_anchors_and_contiguous_callbacks_chain_exactly():
    chain = HostClockChain(RATE)
    bounds = [chain.stamp(FRAMES, T0 + i * STEP) for i in range(1, 6)]
    assert bounds[0] == (T0, T0 + STEP)
    for previous, current in itertools.pairwise(bounds):
        assert previous[1] == current[0]
    # Each extent is a valid envelope duration at the nominal rate.
    for start, end in bounds:
        CallbackExtent(context(), "cb-1", FRAMES, None, start, end)


def test_odd_rate_durations_stay_within_one_nanosecond_and_chain():
    chain = HostClockChain(44100)
    stamp = T0
    previous = None
    for frames in (441, 512, 1, 333):
        stamp += frames * 1_000_000_000 // 44100
        start, end = chain.stamp(frames, stamp)
        assert abs((end - start) * 44100 - frames * 1_000_000_000) <= 44100
        assert previous is None or previous == start
        previous = end


def test_scheduling_jitter_inside_tolerance_never_breaks_the_chain():
    chain = HostClockChain(RATE)
    late = [0, 3_000_000, 0, 7_000_000, 1_000_000] * 30  # late, never early
    bounds = [
        chain.stamp(FRAMES, T0 + (i + 1) * STEP + delay) for i, delay in enumerate(late)
    ]
    assert None not in bounds and chain.reanchors == 0
    assert all(a[1] == b[0] for a, b in itertools.pairwise(bounds))
    assert chain.max_residual_ns == 7_000_000


def test_source_gap_reanchors_at_once_without_bounds_on_that_callback():
    chain = HostClockChain(RATE)
    chain.stamp(FRAMES, T0 + STEP)
    paused = T0 + 2 * STEP + 2_000_000_000  # two seconds of missing frames
    assert chain.stamp(FRAMES, paused) is None
    assert chain.stamp(FRAMES, paused + STEP) == (paused, paused + STEP)
    assert chain.reanchors == 1
    assert chain.max_residual_ns == 0  # a source gap is not jitter


def test_window_minimum_corrects_a_late_first_anchor():
    chain = HostClockChain(RATE, window_frames=FRAMES * 4)
    first_delay = 30_000_000  # first callback ran 30 ms late, later ones on time
    assert chain.stamp(FRAMES, T0 + STEP + first_delay) == (
        T0 + first_delay,
        T0 + STEP + first_delay,
    )
    results = [chain.stamp(FRAMES, T0 + (i + 2) * STEP) for i in range(3)]
    assert results[-1] is None and chain.reanchors == 1
    # Corrected chain: callback 5 ends exactly at its true time.
    assert chain.stamp(FRAMES, T0 + 5 * STEP) == (T0 + 4 * STEP, T0 + 5 * STEP)


def test_unstamped_callbacks_wait_for_an_anchor_then_advance_nominally():
    chain = HostClockChain(RATE)
    assert chain.stamp(FRAMES, None) is None
    chain.stamp(FRAMES, T0 + STEP)
    assert chain.stamp(FRAMES, None) == (T0 + STEP, T0 + 2 * STEP)


# -- source clock --------------------------------------------------------------


def run(clock, stamps, *, audible=True, write=True, start=0):
    """Prepare and acknowledge one callback per stamp; return final acks."""
    finals = []
    cursor = start
    for stamp in stamps:
        ticket = clock.prepare(FRAMES, audible=audible, observed_end_ns=stamp)
        if write:
            clock.acknowledge(ticket, cursor, FRAMES, True)
            cursor += FRAMES
            finals.append(clock.latest_ack)
        else:
            clock.discard(ticket)
    return finals


def test_stamped_acknowledgements_are_available_and_compact():
    clock = PassiveSourceClock(context(), stamp_method=MIC_STAMP_METHOD)
    finals = run(clock, [T0 + (i + 1) * STEP for i in range(4)])
    assert all(f.availability == "available" for f in finals)
    assert all(f.monotonic_start_ns is not None for f in finals)
    merged = compact_acknowledged_spans(FrozenSpanMap(tuple(finals)))
    assert len(merged.spans) == 1
    only = merged.spans[0]
    assert (only.monotonic_start_ns, only.monotonic_end_ns) == (T0, T0 + 4 * STEP)
    assert clock.alignment.anchors == [(0, T0)]


def test_unstamped_clock_is_unchanged_partial_without_bounds():
    clock = PassiveSourceClock(context())
    finals = run(clock, [T0 + STEP])
    assert finals[0].availability == "partial"
    assert finals[0].monotonic_start_ns is None and clock.alignment is None


def test_clock_rejects_mismatched_alignment():
    with pytest.raises(ValueError):
        PassiveSourceClock(
            context(), alignment=ArchiveAlignment(MIC_STAMP_METHOD, RATE)
        )
    with pytest.raises(ValueError):
        PassiveSourceClock(
            context(),
            stamp_method=MIC_STAMP_METHOD,
            alignment=ArchiveAlignment(SYS_STAMP_METHOD, RATE),
        )


def test_dropped_chunk_keeps_archive_frame_to_time_mapping():
    clock = PassiveSourceClock(
        context("sys", "audio_sys"), stamp_method=SYS_STAMP_METHOD
    )
    run(clock, [T0 + STEP, T0 + 2 * STEP])
    run(clock, [T0 + 3 * STEP], write=False)  # queue full: never written
    run(clock, [T0 + 4 * STEP, T0 + 5 * STEP], start=2 * FRAMES)
    # Archive frame 960 holds audio from T0 + 30 ms, not T0 + 20 ms.
    assert clock.alignment.anchors == [(0, T0), (960, T0 + 3 * STEP)]
    assert clock.alignment.mapped_end_frame == 4 * FRAMES


def test_written_silence_keeps_one_continuous_mapping():
    clock = PassiveSourceClock(
        context("sys", "audio_sys"), stamp_method=SYS_STAMP_METHOD
    )
    run(clock, [T0 + STEP])
    run(clock, [T0 + 2 * STEP, T0 + 3 * STEP], audible=False, start=FRAMES)
    run(clock, [T0 + 4 * STEP], start=3 * FRAMES)
    assert clock.alignment.anchors == [(0, T0)]
    assert clock.alignment.mapped_end_frame == 4 * FRAMES


def test_audible_chunk_after_a_gap_carries_no_bounds_so_the_map_stays_valid():
    clock = PassiveSourceClock(context(), stamp_method=MIC_STAMP_METHOD)
    first = clock.prepare(FRAMES, audible=True, observed_end_ns=T0 + STEP)
    clock.prepare(FRAMES, audible=False, observed_end_ns=T0 + 2 * STEP)
    after = clock.prepare(FRAMES, audible=True, observed_end_ns=T0 + 3 * STEP)
    env = after.span.envelopes[0]
    assert env.evidence_kind == "archive_discontinuity"
    assert env.monotonic_start_ns is None and env.monotonic_end_ns is None
    FrozenSpanMap((*first.span.envelopes, env))


def test_source_reanchor_resumes_chaining_in_the_next_ack():
    clock = PassiveSourceClock(context(), stamp_method=MIC_STAMP_METHOD)
    late = T0 + 2 * STEP + 1_000_000_000
    finals = run(clock, [T0 + STEP, late, late + STEP])
    assert finals[1].monotonic_start_ns is None and finals[1].availability == "partial"
    assert finals[2].monotonic_start_ns == late
    FrozenSpanMap(tuple(finals))
    assert clock.alignment.anchors == [(0, T0), (2 * FRAMES, late)]


def test_successor_epoch_keeps_alignment_and_method():
    clock = PassiveSourceClock(
        context("sys", "audio_sys"), stamp_method=SYS_STAMP_METHOD
    )
    run(clock, [T0 + STEP])
    nxt = clock.successor(context("sys", "audio_sys", epoch="epoch-2"))
    assert nxt.alignment is clock.alignment and nxt.stamp_method == SYS_STAMP_METHOD
    run(nxt, [T0 + 2 * STEP], start=FRAMES)
    assert clock.alignment.anchors[0] == (0, T0)


def test_cross_epoch_available_spans_are_demoted_not_rejected():
    one, two = context(epoch="a"), context(epoch="b")
    first = run(PassiveSourceClock(one, stamp_method=MIC_STAMP_METHOD), [T0 + STEP])
    second = run(PassiveSourceClock(two, stamp_method=MIC_STAMP_METHOD), [T0 + STEP])
    with pytest.raises(ValueError):
        FrozenSpanMap((*first, *second))
    demoted = withhold_cross_epoch_authority((*first, *second))
    FrozenSpanMap(demoted)
    assert {e.availability for e in demoted} == {"partial"}
    assert demoted[0].monotonic_start_ns == T0
    assert withhold_cross_epoch_authority(tuple(first)) == tuple(first)


def test_alignment_ignores_unstamped_and_rejects_backwards_acks():
    alignment = ArchiveAlignment(MIC_STAMP_METHOD, RATE)
    env = ClockEnvelope(
        context(), FRAMES, 0, T0, T0 + STEP, "available", evidence_kind="x"
    )
    alignment.observe(
        replace(
            env, monotonic_start_ns=None, monotonic_end_ns=None, availability="partial"
        )
    )
    assert alignment.anchors == []
    alignment.observe(env)
    alignment.observe(replace(env, archive_sample_start=960, monotonic_start_ns=T0))
    assert alignment.unknown_reason == "nonmonotonic archive acknowledgement"
    assert alignment.anchors == [(0, T0)]


def test_alignment_anchor_capacity_marks_truncation():
    alignment = ArchiveAlignment(MIC_STAMP_METHOD, RATE, max_anchors=2)
    for i in range(3):
        alignment.observe(
            ClockEnvelope(
                context(),
                FRAMES,
                i * 2 * FRAMES,
                T0 + i * 3 * STEP,
                T0 + i * 3 * STEP + STEP,
                "available",
                evidence_kind="x",
            )
        )
    assert len(alignment.anchors) == 2 and alignment.truncated
    assert alignment.mapped_end_frame == 3 * FRAMES


# -- capture wiring --------------------------------------------------------------


def fake_clock(monkeypatch, values):
    stamps = iter(values)
    monkeypatch.setattr(time, "monotonic_ns", lambda: next(stamps))


def test_mic_callbacks_stamp_at_entry_and_acks_become_available(tmp_path, monkeypatch):
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    rec = AudioRecorder(tmp_path / "audio.wav", RATE, 1, cfg=Config())
    rec._sound_file = Sink()
    rec.bind_source_clock(context())
    rec._clock = rec._new_source_clock()
    rec._recording = True
    fake_clock(monkeypatch, [T0 + (i + 1) * STEP for i in range(3)])
    for _ in range(3):
        rec._callback(np.full((FRAMES, 1), 900, np.int16), FRAMES, None, None)
    while not rec._write_queue.empty():
        rec._write_item(rec._write_queue.get_nowait(), LOG)
    spans = rec.drain_buffer_with_spans().span_map.spans
    assert [s.availability for s in spans] == ["available"] * 3
    assert (
        spans[0].monotonic_start_ns == T0
        and spans[-1].monotonic_end_ns == T0 + 3 * STEP
    )
    assert rec._clock.alignment.method == MIC_STAMP_METHOD


def test_mic_pause_keeps_the_buffered_map_valid(tmp_path, monkeypatch):
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder

    rec = AudioRecorder(tmp_path / "audio.wav", RATE, 1, cfg=Config())
    rec._sound_file = Sink()
    rec.bind_source_clock(context())
    rec._clock = rec._new_source_clock()
    rec._recording = True
    fake_clock(monkeypatch, [T0 + (i + 1) * STEP for i in range(4)])
    pcm = np.full((FRAMES, 1), 900, np.int16)
    rec._callback(pcm, FRAMES, None, None)
    rec._paused = True
    rec._callback(pcm, FRAMES, None, None)
    rec._paused = False
    rec._callback(pcm, FRAMES, None, None)
    rec._callback(pcm, FRAMES, None, None)
    while not rec._write_queue.empty():
        rec._write_item(rec._write_queue.get_nowait(), LOG)
    spans = rec.drain_buffer_with_spans().span_map.spans
    assert len(spans) == 3
    assert spans[1].monotonic_start_ns is None
    assert spans[2].monotonic_start_ns == T0 + 3 * STEP
    assert rec._clock.alignment.anchors == [(0, T0)]


def test_system_receipt_stamps_and_queue_drop_keep_mapping(tmp_path, monkeypatch):
    from scarecrow.sys_audio import SystemAudioCapture

    system = SystemAudioCapture(tmp_path / "audio_sys.wav", sample_rate=RATE)
    system.bind_source_clock(context("sys", "audio_sys"))
    system._sound_file = Sink()
    system._recording = True
    system._write_queue = queue.Queue(maxsize=1)
    fake_clock(monkeypatch, [T0 + (i + 1) * STEP for i in range(3)])
    pcm = np.full(FRAMES, 0.01, dtype=np.float32)
    system.ingest_frames(pcm)
    system._write_item(system._write_queue.get_nowait())
    system.ingest_frames(pcm)
    system.ingest_frames(pcm)  # queue full: dropped, never written
    system._write_item(system._write_queue.get_nowait())
    alignment = system._clock.alignment
    assert alignment.method == SYS_STAMP_METHOD
    assert alignment.anchors == [(0, T0)]
    assert alignment.mapped_end_frame == 2 * FRAMES
    spans = system.drain_buffer_with_spans().span_map.spans
    assert spans[0].availability == "available"
    assert spans[-1].monotonic_start_ns is None  # the dropped chunk


def test_stamped_mic_turn_qualifies_end_to_end_and_unstamped_does_not(
    tmp_path, monkeypatch
):
    """Recorder -> journal row -> strict re-read -> post-stop qualification."""
    import hashlib
    import json

    import soundfile as sf

    from scarecrow.config import Config
    from scarecrow.poststop_speaker_reconciliation import qualified_archive_turns
    from scarecrow.recorder import AudioRecorder
    from scarecrow.recording_document_io import parse_source_entries
    from scarecrow.session import Session
    from scarecrow.session.archive_alignment import load_archive_alignment
    from scarecrow.session.archive_spans import load_archive_spans

    results = {}
    for stamped in (True, False):
        session = Session(base_dir=tmp_path / str(stamped))
        registry = session.begin_archive_spans("recording")
        ctx = replace(context(), recording_id="recording")
        rec = AudioRecorder(session.audio_path, RATE, 1, cfg=Config())
        rec.bind_source_clock(ctx, registry)
        registry.register(ctx)
        rec._sound_file = sf.SoundFile(
            session.audio_path, "w", samplerate=RATE, channels=1, subtype="PCM_16"
        )
        rec._clock = rec._new_source_clock() if stamped else PassiveSourceClock(ctx)
        rec._recording = True
        with monkeypatch.context() as patch:
            fake_clock(patch, [T0 + (i + 1) * STEP for i in range(3)])
            for _ in range(3):
                rec._callback(np.full((FRAMES, 1), 900, np.int16), FRAMES, None, None)
        while not rec._write_queue.empty():
            rec._write_item(rec._write_queue.get_nowait(), LOG)
        span_map = rec.drain_buffer_with_spans().span_map
        raw = (
            json.dumps({"type": "transcript", "text": "Hi", "source": "mic"}) + "\n"
        ).encode()
        journal = session.archive_turn_journal
        digest = hashlib.sha256(raw).hexdigest()
        assert journal.submit("line-0", digest, span_map.to_dict()) == "queued"
        rec._sound_file.close()
        alignment = rec._clock.alignment
        registry.terminal(ctx, 3 * FRAMES, True, alignment=alignment)
        session.drain_archive_spans(time.monotonic() + 5)
        directory = session.session_dir
        (directory / "transcript.jsonl").write_bytes(raw)
        (directory / ".active").unlink(missing_ok=True)
        _, entries = parse_source_entries(raw)
        results[stamped] = qualified_archive_turns(directory, "recording", entries)
        loaded = load_archive_alignment(
            directory, load_archive_spans(directory, "recording")
        )
        assert (loaded is not None) == stamped
        if stamped:
            assert loaded["audio"]["monotonic_start_ns"] == T0
    assert list(results[True]["qualified"]) == ["line_0"]
    partitions = results[True]["qualified"]["line_0"]["partitions"]
    assert (partitions[0]["start_frame"], partitions[0]["end_frame"]) == (0, 1440)
    assert results[False]["unavailable"] == {
        "line_0": "partial_or_unknown_source_clock"
    }
