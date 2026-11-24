"""Archive producer/reader durability, using generated PCM and no owner data."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from dataclasses import replace

import numpy as np
import pytest
import soundfile as sf

import scarecrow.session.archive_spans as archive_spans_module
from scarecrow.session import Session
from scarecrow.session.archive_spans import (
    ArchiveSpanError,
    ArchiveUnavailableError,
    load_archive_spans,
    resolve_archive_asset,
    validate_archive_interval,
)
from scarecrow.session.archive_turn_spans import (
    JOURNAL_NAME,
    MARKER_NAME,
    ArchiveTurnJournal,
    load_archive_turn_spans,
)
from scarecrow.source_sample_clock import ClockContext, ClockEnvelope
from scarecrow.source_span_buffer import FrozenSpanMap


def context(asset="audio", source="mic", segment="1", epoch="epoch"):
    return ClockContext(
        "recording",
        1,
        source,
        segment,
        asset,
        epoch,
        48000,
        ("ch0",),
        "a" * 64,
        None,
        None,
        epoch,
    )


def mapping(ctx=None, start=0, count=480):
    return FrozenSpanMap(
        (
            ClockEnvelope(
                ctx or context(),
                count,
                start,
                availability="partial",
                evidence_kind="archive_write_ack",
            ),
        )
    ).to_dict()


def archive(tmp_path, assets=("audio",)):
    session = Session(base_dir=tmp_path)
    registry = session.begin_archive_spans("recording")
    for stem in assets:
        source = "sys" if "_sys" in stem else "mic"
        segment = stem.split("_seg")[-1] if "_seg" in stem else "1"
        ctx = context(stem, source, segment, epoch=stem)
        registry.register(ctx)
        sf.write(
            session.session_dir / (stem + ".wav"),
            np.zeros(480, dtype=np.int16),
            48000,
            subtype="PCM_16",
        )
        registry.terminal(ctx, 480, True)
    session.drain_archive_spans(time.monotonic() + 2)
    return session


def test_roundtrip_segments_compression_and_restart(tmp_path):
    session = archive(tmp_path, ("audio", "audio_sys", "audio_seg2", "audio_sys_seg2"))
    # Older builds compressed archives in place; the resolver must still map them.
    for stem in ("audio", "audio_sys", "audio_seg2", "audio_sys_seg2"):
        wav = session.session_dir / f"{stem}.wav"
        data, rate = sf.read(wav, dtype="int16")
        sf.write(wav.with_suffix(".flac"), data, rate, format="FLAC", subtype="PCM_16")
        wav.unlink()
    reopened = Session.open_existing(session.session_dir)
    registry = load_archive_spans(reopened.session_dir, "recording")
    assert len(registry["assets"]) == 4
    ctx = context("audio_sys_seg2", "sys", "2", epoch="audio_sys_seg2")
    env = ClockEnvelope(
        ctx, 123, 21, availability="partial", evidence_kind="archive_write_ack"
    )
    path, start, end = validate_archive_interval(reopened.session_dir, registry, env)
    assert path.name == "audio_sys_seg2.flac" and (start, end) == (21, 144)
    assert (
        resolve_archive_asset(reopened.session_dir, registry, "audio_sys_seg2.wav")
        == path
    )
    assert not (reopened.session_dir / "audio_sys_seg2.wav").exists()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda v: v.update(schema_version=True),
        lambda v: v.update(schema_version=2),
        lambda v: v.update(recording_id="other"),
        lambda v: v["assets"][0].update(audio_asset_id="../audio"),
        lambda v: v["assets"][0].update(written_frames=True),
        lambda v: v["assets"][0].update(written_frames=481),
        lambda v: v["assets"][0].update(sample_rate=16000),
        lambda v: v["assets"].append(v["assets"][0]),
        lambda v: v["assets"][0].update(
            terminal_status="incomplete", unknown_reason="failed"
        ),
        lambda v: v["assets"][0]["contexts"].append(v["assets"][0]["contexts"][0]),
    ],
)
def test_invalid_registries_never_authorize(tmp_path, mutate):
    session = archive(tmp_path)
    path = session.session_dir / "archive_spans.json"
    value = json.loads(path.read_text())
    mutate(value)
    path.write_text(json.dumps(value))
    with pytest.raises(ArchiveSpanError):
        load_archive_spans(session.session_dir, "recording")


def test_legacy_missing_corrupt_marker_and_symlink_assets(tmp_path):
    with pytest.raises(ArchiveSpanError):
        load_archive_spans(tmp_path, "recording")
    session = archive(tmp_path)
    path = session.session_dir / "audio.wav"
    marker = path.with_name(path.name + ".incomplete")
    marker.touch()
    with pytest.raises(ArchiveUnavailableError):
        load_archive_spans(session.session_dir, "recording")
    marker.unlink()
    path.rename(path.with_suffix(".original"))
    path.symlink_to(path.with_suffix(".original"))
    with pytest.raises(ArchiveSpanError):
        load_archive_spans(session.session_dir, "recording")
    path.unlink()
    (session.session_dir / "archive_spans.json").write_text('{"schema_version":')
    with pytest.raises(ArchiveSpanError):
        load_archive_spans(session.session_dir, "recording")


def test_terminal_pins_closed_audio_identity_outside_lock_with_marker_present(
    tmp_path, monkeypatch
):
    session = Session(base_dir=tmp_path)
    registry = session.begin_archive_spans("recording")
    ctx = context()
    registry.register(ctx)
    wav = session.session_dir / "audio.wav"
    sf.write(wav, np.arange(480, dtype=np.int16), 48000, subtype="PCM_16")
    marker = wav.with_name(wav.name + ".incomplete")
    marker.touch()
    expected = hashlib.sha256(wav.read_bytes()).hexdigest()

    original_pin = archive_spans_module._asset_identity
    acquired = threading.Event()

    def pin_without_holding_session_lock(directory, asset, path):
        def acquire_from_another_thread():
            with session._mutation_lock:
                acquired.set()

        contender = threading.Thread(target=acquire_from_another_thread)
        contender.start()
        assert acquired.wait(1), "audio hashing held the session mutation lock"
        contender.join(1)
        return original_pin(directory, asset, path)

    monkeypatch.setattr(
        archive_spans_module,
        "_asset_identity",
        pin_without_holding_session_lock,
    )
    registry.terminal(ctx, 480, True)
    assert marker.exists()  # the producer removes it after the registry commit
    marker.unlink()
    loaded = load_archive_spans(session.session_dir, "recording")
    assert loaded["assets"][0]["audio_sha256"] is None
    assert loaded["assets"][0]["audio_identity"] is not None

    from scarecrow.session.archive_asset_sealing import seal_closed_audio_assets

    assert seal_closed_audio_assets(session.session_dir) == {
        "sealed": 1,
        "unavailable": 0,
    }
    loaded = load_archive_spans(session.session_dir, "recording")
    assert loaded["assets"][0]["audio_sha256"] == expected


def test_interval_requires_exact_context_and_ack(tmp_path):
    session = archive(tmp_path)
    registry = load_archive_spans(session.session_dir, "recording")
    env = ClockEnvelope(
        context(epoch="audio"),
        480,
        0,
        availability="partial",
        evidence_kind="archive_write_ack",
    )
    assert validate_archive_interval(session.session_dir, registry, env)[1:] == (0, 480)
    alias = replace(env, context=replace(env.context, audio_asset_id="audio.wav"))
    assert validate_archive_interval(session.session_dir, registry, alias)[1:] == (
        0,
        480,
    )
    for bad in (
        replace(env, sample_count=481),
        replace(env, evidence_kind="archive_reservation"),
        replace(env, context=replace(env.context, clock_epoch_id="other")),
    ):
        with pytest.raises(ArchiveSpanError):
            validate_archive_interval(session.session_dir, registry, bad)


def test_journal_async_order_duplicates_and_machine_eviction_independence(tmp_path):
    session = Session(base_dir=tmp_path)
    session.begin_archive_spans("recording")
    journal = session.archive_turn_journal
    # Larger than the UI machine projection's 512 KiB cap, without overflowing
    # the journal handoff: wait on bookkeeping only in this synthetic producer.
    expected = {}
    for i in range(800):
        rowmap = mapping(context(epoch=f"epoch-{i}"))
        while journal._pending_turns > 12:
            time.sleep(0.001)
        key = f"turn-{i}"
        assert journal.submit(key, "b" * 64, rowmap) == "queued"
        expected[key] = rowmap
    assert journal.submit("turn-0", "b" * 64, expected["turn-0"]) == "duplicate"
    session.drain_archive_spans(time.monotonic() + 5)
    assert (session.session_dir / JOURNAL_NAME).stat().st_size > 512 * 1024
    rows = load_archive_turn_spans(session.session_dir, "recording")
    assert list(rows) == list(expected)
    assert all(rows[k]["span_map"] == v for k, v in expected.items())


def test_slow_fsync_overflow_stop_deadline_retains_ownership(tmp_path, monkeypatch):
    session = Session(base_dir=tmp_path)
    journal = ArchiveTurnJournal(session, "recording")
    entered, release = threading.Event(), threading.Event()
    actual = os.fsync

    def slow(fd):
        entered.set()
        assert release.wait(3)
        return actual(fd)

    monkeypatch.setattr(os, "fsync", slow)
    try:
        assert journal.submit("turn-0", "b" * 64, mapping()) == "queued"
        assert entered.wait(1)
        for i in range(1, 32):
            assert journal.submit(f"turn-{i}", "b" * 64, mapping()) == "queued"
        assert journal.submit("overflow", "b" * 64, mapping()) == "unavailable"
        with pytest.raises(ArchiveUnavailableError):
            journal.close(time.monotonic() + 0.01)
        assert journal._thread.is_alive()
        assert (session.session_dir / MARKER_NAME).exists()
    finally:
        release.set()
        journal._thread.join(3)
    assert not journal._thread.is_alive()
    with pytest.raises(ArchiveUnavailableError):
        load_archive_turn_spans(session.session_dir, "recording")


def test_failing_fsync_conflict_and_rename_fence(tmp_path, monkeypatch):
    session = Session(base_dir=tmp_path)
    session.begin_archive_spans("recording")
    journal = session.archive_turn_journal
    with pytest.raises(RuntimeError, match="drain"):
        session.rename("synthetic")

    def fail(fd):
        raise OSError("synthetic failure")

    monkeypatch.setattr(os, "fsync", fail)
    assert journal.submit("turn", "b" * 64, mapping()) == "queued"
    with pytest.raises(ArchiveUnavailableError):
        journal.close(time.monotonic() + 2)
    assert (
        not journal._thread.is_alive() and (session.session_dir / MARKER_NAME).exists()
    )


def test_rename_rebinds_registry_paths_after_drained_journal(tmp_path):
    session = archive(tmp_path)
    old = session.session_dir
    session.rename("synthetic")
    assert session.session_dir != old
    assert (
        load_archive_spans(session.session_dir, "recording")["recording_id"]
        == "recording"
    )
    assert load_archive_turn_spans(session.session_dir, "recording") == {}


def test_journal_conflicting_identity_and_caps_remain_incomplete(tmp_path, monkeypatch):
    from scarecrow.session import archive_turn_spans as module

    session = Session(base_dir=tmp_path)
    journal = ArchiveTurnJournal(session, "recording")
    assert journal.submit("turn", "b" * 64, mapping()) == "queued"
    assert journal.submit("turn", "c" * 64, mapping()) == "unavailable"
    with pytest.raises(ArchiveUnavailableError):
        journal.close(time.monotonic() + 2)
    assert not journal._thread.is_alive()
    session2 = Session(base_dir=tmp_path)
    journal2 = ArchiveTurnJournal(session2, "recording")
    monkeypatch.setattr(module, "MAX_JOURNAL_BYTES", 100)
    assert journal2.submit("turn", "b" * 64, mapping()) == "unavailable"
    with pytest.raises(ArchiveUnavailableError):
        journal2.close(time.monotonic() + 2)
    assert not journal2._thread.is_alive()


def test_audio_fsync_failure_never_publishes_terminal_complete(tmp_path, monkeypatch):
    from scarecrow import recorder_writer
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder
    from scarecrow.recorder_writer import RecorderWriterMixin

    session = Session(base_dir=tmp_path)
    registry = session.begin_archive_spans("recording")
    ctx = context()
    registry.register(ctx)
    rec = AudioRecorder(session.audio_path, 48000, 1, cfg=Config())
    rec.bind_source_clock(ctx, registry)
    rec._sound_file = sf.SoundFile(
        session.audio_path, "w", samplerate=48000, channels=1, subtype="PCM_16"
    )
    rec._incomplete_marker_path = session.audio_path.with_name("audio.wav.incomplete")
    rec._incomplete_marker_path.touch()
    rec._write_queue.put(None)

    def fail(path):
        raise OSError("synthetic sync failure")

    monkeypatch.setattr(recorder_writer, "fsync_audio", fail)
    from unittest.mock import Mock

    terminal = Mock(wraps=registry.terminal)
    monkeypatch.setattr(registry, "terminal", terminal)
    RecorderWriterMixin._writer_loop(rec)
    rec.stop()
    assert terminal.call_count == 1
    assert rec._archive_terminal_published
    assert not rec.is_durably_closed
    assert rec._incomplete_marker_path.exists()
    with pytest.raises(ArchiveUnavailableError):
        load_archive_spans(session.session_dir, "recording")
    session.drain_archive_spans(time.monotonic() + 2)


def test_backlog_rejection_does_not_poison_later_turns_or_finalize(
    tmp_path, monkeypatch
):
    from scarecrow.session import archive_turn_spans as module

    session = Session(base_dir=tmp_path)
    session.begin_archive_spans("recording")
    journal = session.archive_turn_journal
    monkeypatch.setattr(module, "MAX_PENDING_TURNS", 0)
    assert journal.submit("rejected", "b" * 64, mapping()) == "unavailable"
    assert journal.error is None
    monkeypatch.setattr(module, "MAX_PENDING_TURNS", 32)
    assert journal.submit("accepted", "b" * 64, mapping()) == "queued"
    assert session.drain_archive_spans(time.monotonic() + 2) is False
    assert not journal.worker_alive and journal.error is None
    assert (session.session_dir / MARKER_NAME).exists()
    rows = [
        json.loads(line)
        for line in (session.session_dir / JOURNAL_NAME).read_text().splitlines()
    ]
    assert [row["turn_id"] for row in rows] == ["accepted"]
    session.finalize()
    session.rename("unavailable-maps")
    assert session._finalized
    with pytest.raises(ArchiveUnavailableError):
        load_archive_turn_spans(session.session_dir, "recording")


def test_fsync_worker_failure_allows_finalize_after_worker_termination(
    tmp_path, monkeypatch
):
    session = Session(base_dir=tmp_path)
    session.begin_archive_spans("recording")
    journal = session.archive_turn_journal
    actual = os.fsync

    def fail(fd):
        raise OSError("synthetic failure")

    monkeypatch.setattr(os, "fsync", fail)
    assert journal.submit("turn", "b" * 64, mapping()) == "queued"
    journal._thread.join(2)
    assert not journal.worker_alive and journal.error
    monkeypatch.setattr(os, "fsync", actual)
    session.finalize()
    session.rename("failed-journal")
    assert (session.session_dir / MARKER_NAME).exists()


def test_live_worker_timeout_retains_address_and_blocks_finalize(tmp_path, monkeypatch):
    from scarecrow.batch_jobs.live_sink import LiveSessionBinder
    from scarecrow.native_runtime.live_publication import LivePublisher

    session = Session(base_dir=tmp_path)
    binder = LiveSessionBinder(LivePublisher(lambda **kwargs: None))
    binder.begin("recording", session.session_dir.name, session)
    journal = session.archive_turn_journal
    entered, release = threading.Event(), threading.Event()
    actual = os.fsync

    def slow(fd):
        entered.set()
        assert release.wait(3)
        return actual(fd)

    monkeypatch.setattr(os, "fsync", slow)
    try:
        assert journal.submit("turn", "b" * 64, mapping()) == "queued"
        assert entered.wait(1)
        before = session.session_dir
        with pytest.raises(ArchiveUnavailableError):
            binder.end(deadline=time.monotonic() + 0.01)
        assert binder._session is session and binder._live is not None
        assert journal.worker_alive and not session._finalized
        with pytest.raises(RuntimeError, match="drain"):
            session.rename("must-not-move")
        assert session.session_dir == before
    finally:
        release.set()
        journal._thread.join(3)
    binder.end(deadline=time.monotonic() + 2)
    assert binder._session is None
    session.finalize()
    session.rename("worker-stopped")
    assert (session.session_dir / MARKER_NAME).exists()


@pytest.mark.parametrize("source", ["mic", "sys"])
def test_failed_preopen_is_incomplete_and_retry_never_overwrites_assets(
    tmp_path, monkeypatch, source
):
    from scarecrow.config import Config
    from scarecrow.recorder import AudioRecorder
    from scarecrow.sys_audio import SystemAudioCapture

    session = Session(base_dir=tmp_path)
    registry = session.begin_archive_spans("recording")
    stem = "audio" if source == "mic" else "audio_sys"
    ctx = context(stem, source)
    path = session.session_dir / (stem + ".wav")
    resource = (
        AudioRecorder(path, 48000, 1, cfg=Config())
        if source == "mic"
        else SystemAudioCapture(path, sample_rate=48000)
    )
    resource.bind_source_clock(ctx, registry)

    def fail_open(*args, **kwargs):
        raise OSError("synthetic pre-open failure")

    real_soundfile = sf.SoundFile
    monkeypatch.setattr(sf, "SoundFile", fail_open)
    with pytest.raises(OSError):
        resource.start()
    assert registry.assets[stem]["terminal_status"] == "incomplete"
    assert registry.can_retry_start(ctx) and not path.exists()
    with pytest.raises(OSError):
        resource.start()
    assert registry.can_retry_start(ctx)
    monkeypatch.setattr(sf, "SoundFile", real_soundfile)
    sf.write(path, np.full(480, 7, dtype=np.int16), 48000, subtype="PCM_16")
    before = path.read_bytes()
    assert not registry.can_retry_start(ctx)
    with pytest.raises((ArchiveSpanError, RuntimeError)):
        resource.start()
    assert path.read_bytes() == before
    session.drain_archive_spans(time.monotonic() + 2)


@pytest.mark.parametrize("complete", [False, True])
def test_first_terminal_proof_cannot_be_replaced(tmp_path, complete):
    session = Session(base_dir=tmp_path)
    registry = session.begin_archive_spans("recording")
    ctx = context()
    registry.register(ctx)
    registry.terminal(ctx, 4, complete)
    registry.terminal(ctx, 9, not complete)
    asset = registry.assets[ctx.audio_asset_id]
    assert asset["written_frames"] == 4
    assert asset["terminal_status"] == ("complete" if complete else "incomplete")


def test_closing_a_journal_whose_folder_was_removed_warns_and_rebinds(tmp_path, caplog):
    """Owner repro 2026-10-19: a stale binding must never fail the next Start."""
    from scarecrow.batch_jobs.live_sink import LiveSessionBinder
    from scarecrow.native_runtime.live_publication import LivePublisher

    old = Session(base_dir=tmp_path)
    binder = LiveSessionBinder(LivePublisher(lambda **kwargs: None))
    binder.begin("old", old.session_dir.name, old)
    # Create the next session first so a same-second name cannot reuse the folder.
    new = Session(base_dir=tmp_path)
    discarded = tmp_path / ".discarded"
    discarded.mkdir()
    old.session_dir.rename(discarded / old.session_dir.name)

    with caplog.at_level("WARNING"):
        binder.begin("new", new.session_dir.name, new)  # ends the stale binding
    assert binder._session is new
    assert "removed" in caplog.text
    binder.end(deadline=time.monotonic() + 2)
    assert not (new.session_dir / MARKER_NAME).exists()
