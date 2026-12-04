"""After-Stop gap fill on a real two-segment recording with synthetic PCM only.

The recording comes from the actual native pipeline (recorder, rotation, drop
accounting, Stop); the speech daemon is replaced by injected fakes, so nothing
here can reach a real one. The oracle is the fed PCM: the audio handed to the
transcriber must equal the archive frames the sidecar names.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from unittest.mock import patch

import numpy as np
import pytest

from scarecrow import gap_fills as store
from scarecrow.audio_util import finalize_audio
from scarecrow.batch_jobs.dropped_intervals import SIDECAR_NAME
from scarecrow.gap_fill_job import (
    GapSttError,
    run_after_stop_hook,
    run_gap_fill,
)
from scarecrow.turn_audio_map import build_turn_audio_map
from tests.native_pipeline_harness import native_pipeline, wait_for_event
from tests.test_turn_audio_map import _stt, _SysFeeder, _text_event, _until

_BUILT: dict[str, object] = {}


async def _record(root):
    """Two segments; a refused 11000-amplitude burst opens segment 2."""
    async with native_pipeline(
        sys_audio=True, with_runtime=True, recordings_dir=root
    ) as owner:
        with patch("scarecrow.transcriber.client.stt_pcm", side_effect=_stt):
            feeder = _SysFeeder(owner)
            feeder.burst(10000)
            assert await wait_for_event(owner, _text_event(10000))
            owner._default_cfg().SEGMENT_DURATION_SECONDS = 2
            owner.poll(elapsed=2)
            assert owner._segment == 2
            owner._default_cfg().SEGMENT_DURATION_SECONDS = 3600
            impl = owner._batch._impl
            real_reap, reaps = impl._reap_source_future, iter(range(10**6))

            def reap(source):
                if source != "sys":
                    return real_reap(source)
                return next(reaps) % 2 == 0

            with patch.object(impl, "_reap_source_future", reap):
                feeder.burst(11000)
                assert await _until(owner, lambda: owner._batch.snapshot.dropped[0])
            feeder.burst(12000)
            assert await wait_for_event(owner, _text_event(12000))
            session = owner.session.session_dir
            owner.stop()
    return session


@pytest.fixture
async def recording(tmp_path, tmp_path_factory):
    """A private copy of one shared real recording, keeping its folder name."""
    if "session" not in _BUILT:
        _BUILT["session"] = await _record(tmp_path_factory.mktemp("built"))
    source = _BUILT["session"]
    target = tmp_path / "copy" / source.name
    shutil.copytree(source, target.parent / source.name)
    return target


def _files(session, *, skip=(store.SIDECAR_NAME,)):
    return {
        p.name: p.read_bytes()
        for p in session.iterdir()
        if p.is_file() and p.name not in skip
    }


def _add_cross_boundary_interval(session, seconds=1.0):
    """A window straddling the rotation: tail of segment 1 plus head of segment 2."""
    audio_map = build_turn_audio_map(session)
    first = next(s for s in audio_map.segments if s["audio_asset_id"] == "audio_sys")
    second = next(
        s for s in audio_map.segments if s["audio_asset_id"] == "audio_sys_seg2"
    )
    tail = int(seconds * first["sample_rate"])
    head = int(seconds * second["sample_rate"])
    gaps = json.loads((session / SIDECAR_NAME).read_text())
    gaps["intervals"].append(
        {
            "source": "sys",
            "start_s": 1.5,
            "duration_s": 2 * seconds,
            "bucket": "timeout_drops",
            "bounds": "audio",
            "ranges": [
                {
                    "source": "sys",
                    "segment_id": "1",
                    "audio_asset_id": "audio_sys",
                    "start_frame": first["frames"] - tail,
                    "end_frame": first["frames"],
                    "sample_rate": first["sample_rate"],
                },
                {
                    "source": "sys",
                    "segment_id": "2",
                    "audio_asset_id": "audio_sys_seg2",
                    "start_frame": 0,
                    "end_frame": head,
                    "sample_rate": second["sample_rate"],
                },
            ],
            "ranges_truncated": 0,
            "unlocated": [],
        }
    )
    (session / SIDECAR_NAME).write_text(json.dumps(gaps))
    return audio_map, (first, second, tail, head)


class _Fake:
    """Injected transcriber that records what it was handed."""

    def __init__(self, fail=None, tick=None, always=None):
        self.calls: list[tuple[np.ndarray, str, int]] = []
        self.fail, self.tick, self.always = fail or {}, tick, always

    def __call__(self, audio, source, elapsed):
        self.calls.append((audio, source, elapsed))
        if self.tick is not None:
            self.tick()
        if self.always is not None:
            raise GapSttError(self.always)
        if elapsed in self.fail:
            raise GapSttError(self.fail[elapsed])
        return f"recovered {len(self.calls)}"


def _rows(session):
    return {(r["start_s"], r["bucket"]): r for r in store.load_rows(session)}


async def test_window_across_a_segment_rotation_is_one_exact_stream(recording):
    _, (first, second, _, _) = _add_cross_boundary_interval(recording)
    fake = _Fake()
    outcome = run_gap_fill(recording, fake)
    assert outcome.counts == {"filled": 2}

    cross = _rows(recording)[(1.5, "timeout_drops")]
    assert [r["audio_asset_id"] for r in cross["ranges"]] == [
        "audio_sys",
        "audio_sys_seg2",
    ]
    assert [r["segment_id"] for r in cross["ranges"]] == ["1", "2"]
    assert cross["status"] == "filled" and cross["provenance"]["kind"] == (
        "after_stop_stt"
    )
    # The refused window (segment 2 only) and the straddling window each took
    # one call; the straddling one carried tail + head as a single stream.
    streams = {c[2]: c[0] for c in fake.calls}
    gap_map = build_turn_audio_map(recording)
    lo, hi = (gap_map.read_range(r) for r in gap_map.gaps[-1]["ranges"])
    expected = np.concatenate(
        [
            finalize_audio(
                [np.asarray(m[:, 0], np.float32) / 32768.0],
                rate,
                16000,
                input_format="float32",
            )
            for m, rate in ((lo, first["sample_rate"]), (hi, second["sample_rate"]))
        ]
    )
    assert any(np.array_equal(s, expected) for s in streams.values())
    assert len(expected) == pytest.approx(2 * 16000, abs=4)
    # The segment-2 half is the refused 11000-amplitude burst, not segment 1.
    assert np.abs(hi[:, 0]).max() == 11000


async def test_rerun_is_idempotent_and_makes_no_daemon_call(recording):
    _add_cross_boundary_interval(recording)
    run_gap_fill(recording, _Fake())
    before = (recording / store.SIDECAR_NAME).read_bytes()
    again = _Fake()
    outcome = run_gap_fill(recording, again)
    assert again.calls == [] and outcome.counts == {"filled": 2}
    assert (recording / store.SIDECAR_NAME).read_bytes() == before


async def test_a_failed_interval_is_recorded_and_retried_alone(recording):
    _add_cross_boundary_interval(recording)
    run_gap_fill(recording, _Fake(fail={1: "timeout_drops"}))  # the cross window
    rows = _rows(recording)
    assert rows[(1.5, "timeout_drops")]["status"] == "failed"
    assert rows[(1.5, "timeout_drops")]["reason"] == "timeout_drops"
    assert rows[(1.5, "timeout_drops")]["text"] == ""
    assert [r["status"] for r in rows.values()].count("filled") == 1
    retry = _Fake()
    outcome = run_gap_fill(recording, retry)
    assert len(retry.calls) == 1 and outcome.counts == {"filled": 2}


async def test_unexpected_error_is_a_row_never_a_raise(recording):
    def boom(audio, source, elapsed):
        raise RuntimeError("daemon exploded with private text")

    outcome = run_gap_fill(recording, boom)
    (row,) = store.load_rows(recording)
    assert outcome.counts == {"failed": 1}
    assert row["reason"] == "RuntimeError"  # class name only, never the message
    assert "private" not in json.dumps(row)


async def test_deadline_cap_and_unavailable_daemon_bound_the_job(recording):
    _add_cross_boundary_interval(recording)
    sidecar = recording / store.SIDECAR_NAME

    now = [0.0]  # every call costs 100 s on the injected clock
    fake = _Fake(tick=lambda: now.__setitem__(0, now[0] + 100))
    run_gap_fill(recording, fake, deadline_seconds=50, clock=lambda: now[0])
    rows = store.load_rows(recording)
    assert len(fake.calls) == 1
    assert sorted(r["status"] for r in rows) == ["filled", "not_attempted"]
    assert {r["reason"] for r in rows if r["status"] == "not_attempted"} == {"deadline"}
    resumed = _Fake()  # the next run picks up only what the deadline deferred
    assert run_gap_fill(recording, resumed).counts == {"filled": 2}
    assert len(resumed.calls) == 1

    sidecar.unlink()
    capped = _Fake()
    run_gap_fill(recording, capped, max_intervals=1)
    assert len(capped.calls) == 1
    assert {r["reason"] for r in store.load_rows(recording) if r["reason"]} == {
        "interval_cap"
    }

    sidecar.unlink()
    down = _Fake(always="unavailable_drops")
    run_gap_fill(recording, down)
    assert len(down.calls) == 1  # the daemon is gone: no call per interval
    assert {r["status"] for r in store.load_rows(recording)} == {
        "failed",
        "not_attempted",
    }


async def test_per_interval_audio_cap_truncates_and_says_so(recording):
    _add_cross_boundary_interval(recording, seconds=2.0)  # 4 s of audio
    fake = _Fake()
    run_gap_fill(recording, fake, max_interval_seconds=1.5)
    row = _rows(recording)[(1.5, "timeout_drops")]
    assert row["audio_seconds"] == pytest.approx(1.5, abs=0.01)
    assert row["truncated_seconds"] == pytest.approx(2.5, abs=0.01)
    assert max(len(c[0]) for c in fake.calls) <= int(1.5 * 16000)


async def test_only_the_sidecar_is_written_and_digest_bound_files_are_untouched(
    recording,
):
    _add_cross_boundary_interval(recording)
    before = _files(recording)
    transcript = hashlib.sha256(before["transcript.jsonl"]).hexdigest()
    map_before = build_turn_audio_map(recording).to_dict()
    run_gap_fill(recording, _Fake())
    assert _files(recording) == before  # transcript, journal, registry, gaps
    assert (
        hashlib.sha256((recording / "transcript.jsonl").read_bytes()).hexdigest()
        == transcript
    )
    assert build_turn_audio_map(recording).to_dict() == map_before
    assert {p.name for p in recording.iterdir()} - set(before) == {store.SIDECAR_NAME}


async def test_job_bounds_only_whole_job_loss_is_retranscribed(recording):
    gaps = json.loads((recording / SIDECAR_NAME).read_text())
    base = gaps["intervals"][0]
    partial = {**base, "bounds": "job", "start_s": 40.0, "duration_s": 0.2}
    # The shared fixture records under real timing; on a loaded host part of the
    # dropped job can arrive unarchived. Pin the "whole job" window to exactly
    # its archived ranges so this test checks classification, not host load.
    archived = sum(
        (r["end_frame"] - r["start_frame"]) / r["sample_rate"] for r in base["ranges"]
    )
    whole = {
        **base,
        "bounds": "job",
        "start_s": 50.0,
        "duration_s": archived,
        "unlocated": [],
    }
    none = {**base, "bounds": "none", "ranges": [], "start_s": 60.0}
    gaps["intervals"] = [partial, whole, none]
    (recording / SIDECAR_NAME).write_text(json.dumps(gaps))
    fake = _Fake()
    run_gap_fill(recording, fake)
    rows = {r["start_s"]: r for r in store.load_rows(recording)}
    assert len(fake.calls) == 1
    assert (rows[40.0]["status"], rows[40.0]["reason"]) == (
        "skipped",
        "partial_job_loss",
    )
    assert rows[50.0]["status"] == "filled"
    assert (rows[60.0]["status"], rows[60.0]["reason"]) == (
        "skipped",
        "no_audio_position",
    )


async def test_hook_never_raises_and_needs_a_gaps_file(recording, tmp_path):
    assert run_after_stop_hook(tmp_path) is None  # no stt_gaps.json
    messages: list[str] = []
    outcome = run_after_stop_hook(recording, progress=messages.append)
    # The suite's guard reports the daemon unavailable; the job still ends cleanly.
    assert outcome is not None and outcome.counts == {"failed": 1}
    assert messages and "Re-transcribing" in messages[0]
    with patch("scarecrow.gap_fill_job.run_gap_fill", side_effect=OSError("disk")):
        assert run_after_stop_hook(recording) is None


async def test_unavailable_audio_map_writes_nothing(recording):
    (recording / "archive_spans.json").unlink()
    outcome = run_gap_fill(recording, _Fake())
    assert not outcome.available and not (recording / store.SIDECAR_NAME).exists()


async def test_digest_bound_consumers_see_the_same_recording(recording):
    from scarecrow.recording_document_store import RecordingDocumentStore
    from scarecrow.session.archive_turn_spans import iter_archive_turn_spans

    _add_cross_boundary_interval(recording)
    documents = RecordingDocumentStore(recording.parent)
    doc = documents.load_document(recording.name)
    snapshot = documents.snapshot_for_job(recording.name, doc.revision)
    audio_map = build_turn_audio_map(recording)
    spans = list(
        iter_archive_turn_spans(
            recording, audio_map.recording_id, allow_incomplete=True
        )
    )
    assert spans and audio_map.turns
    assert run_gap_fill(recording, _Fake()).counts == {"filled": 2}
    after = documents.load_document(recording.name)
    assert (after.revision, after.source_sha256) == (doc.revision, doc.source_sha256)
    again = documents.snapshot_for_job(recording.name, doc.revision)
    assert (again.input_digest, again.projection_digest) == (
        snapshot.input_digest,
        snapshot.projection_digest,
    )
    assert again.canonical_json == snapshot.canonical_json
    # Every journal row still anchors to its transcript line's bytes.
    assert (
        list(
            iter_archive_turn_spans(
                recording, audio_map.recording_id, allow_incomplete=True
            )
        )
        == spans
    )
    assert {t["status"] for t in build_turn_audio_map(recording).turns} == {
        t["status"] for t in audio_map.turns
    }
    assert all(t["reason"] != "journal_source_anchor_mismatch" for t in audio_map.turns)


async def test_malformed_or_repeated_windows_never_spoil_the_sidecar(recording):
    gaps = json.loads((recording / SIDECAR_NAME).read_text())
    good = gaps["intervals"][0]
    gaps["intervals"] = [
        {**good, "start_s": None},  # no identity: no row
        {**good, "source": "aec"},  # no identity: no row
        good,
        dict(good),  # an identical repeat is the same window
        {**good, "start_s": 70.0, "unlocated": [{"frames": "x"}, 5]},
    ]
    (recording / SIDECAR_NAME).write_text(json.dumps(gaps))
    fake = _Fake()
    outcome = run_gap_fill(recording, fake)
    rows = store.load_rows(recording)
    assert rows is not None and len(rows) == 2
    assert {r["start_s"] for r in rows} == {good["start_s"], 70.0}
    assert outcome.counts == {"filled": 2}
    assert len(fake.calls) == 2


async def test_unreadable_control_stops_the_job(recording):
    def broken():
        raise RuntimeError("processing control is malformed")

    fake = _Fake()
    run_gap_fill(recording, fake, cancelled=broken)
    assert fake.calls == []
    (row,) = store.load_rows(recording)
    assert (row["status"], row["reason"]) == ("not_attempted", "cancelled")


async def test_unreadable_audio_fails_only_its_window(recording):
    from scarecrow.session.archive_spans import ArchiveSpanError
    from scarecrow.turn_audio_map import TurnAudioMap

    _add_cross_boundary_interval(recording)
    real = TurnAudioMap.read_range

    def read_range(self, item, **kwargs):
        if item["audio_asset_id"] == "audio_sys" and item["start_frame"] > 0:
            raise ArchiveSpanError("short audio read")
        return real(self, item, **kwargs)

    with patch.object(TurnAudioMap, "read_range", read_range):
        outcome = run_gap_fill(recording, _Fake())
    assert outcome.counts == {"failed": 1, "filled": 1}
    cross = _rows(recording)[(1.5, "timeout_drops")]
    assert (cross["status"], cross["reason"]) == ("failed", "audio_unreadable")
    retry = _Fake()
    assert run_gap_fill(recording, retry).counts == {"filled": 2}
    assert len(retry.calls) == 1


async def test_failed_retry_budget_survives_relaunch_and_stops_at_three(recording):
    _add_cross_boundary_interval(recording)
    key = (1.5, "timeout_drops")

    for attempts in range(1, 4):
        # Each call is a fresh recovery invocation, as after an app relaunch.
        assert run_gap_fill(recording, _Fake(fail={1: "timeout_drops"})).counts == {
            "failed": 1,
            "filled": 1,
        }
        row = _rows(recording)[key]
        assert row["reason"] == "timeout_drops"
        assert row["provenance"]["retry_attempts"] == attempts

    exhausted = _Fake(fail={1: "timeout_drops"})
    run_gap_fill(recording, exhausted)
    assert exhausted.calls == []
    row = _rows(recording)[key]
    assert row["provenance"]["retry_attempts"] == 3
    assert row["provenance"]["retry_exhausted"] is True


async def test_completed_slices_survive_relaunch_without_retranscription(
    recording,
):
    _add_cross_boundary_interval(recording)
    manifest_path = recording / SIDECAR_NAME
    manifest = json.loads(manifest_path.read_text())
    manifest["intervals"] = [manifest["intervals"][-1]]
    manifest_path.write_text(json.dumps(manifest))
    audio = np.zeros(65 * 16000, dtype=np.float32)
    interrupted_calls = []

    def fail_second(audio_slice, source, elapsed):
        interrupted_calls.append(audio_slice.copy())
        if len(interrupted_calls) == 2:
            raise GapSttError("timeout_drops")
        return "first-slice"

    with patch("scarecrow.gap_fill_job._pcm_pieces", return_value=[audio]):
        first = run_gap_fill(recording, fail_second)
        (row,) = store.load_rows(recording)
        assert first.counts == {"failed": 1}
        assert [item["status"] for item in row["provenance"]["slices"]] == [
            "filled",
            "failed",
        ]
        assert [item["attempts"] for item in row["provenance"]["slices"]] == [1, 1]

        resumed = _Fake()
        second = run_gap_fill(recording, resumed)

    assert second.counts == {"filled": 1}
    assert len(resumed.calls) == 2
    assert [len(call[0]) for call in resumed.calls] == [30 * 16000, 5 * 16000]
    (row,) = store.load_rows(recording)
    assert row["status"] == "filled"
    assert row["text"] == "first-slice recovered 1 recovered 2"
    assert [item["status"] for item in row["provenance"]["slices"]] == [
        "filled",
        "filled",
        "filled",
    ]


async def test_active_capture_yields_between_saved_slices(recording):
    _add_cross_boundary_interval(recording)
    manifest_path = recording / SIDECAR_NAME
    manifest = json.loads(manifest_path.read_text())
    manifest["intervals"] = [manifest["intervals"][-1]]
    manifest_path.write_text(json.dumps(manifest))
    audio = np.zeros(65 * 16000, dtype=np.float32)
    first = _Fake()

    with patch("scarecrow.gap_fill_job._pcm_pieces", return_value=[audio]):
        yielded = run_gap_fill(
            recording,
            first,
            should_yield=lambda: len(first.calls) >= 1,
        )
        (partial,) = store.load_rows(recording)
        assert yielded.yielded is True
        assert yielded.counts == {"not_attempted": 1}
        assert len(first.calls) == 1
        assert partial["reason"] == "capture_active"
        assert len(partial["provenance"]["slices"]) == 1

        resumed = _Fake()
        complete = run_gap_fill(recording, resumed)

    assert complete.counts == {"filled": 1}
    assert len(resumed.calls) == 2
    (row,) = store.load_rows(recording)
    assert row["text"] == "recovered 1 recovered 1 recovered 2"


async def test_interval_longer_than_run_cap_resumes_until_complete(recording):
    _add_cross_boundary_interval(recording)
    manifest_path = recording / SIDECAR_NAME
    manifest = json.loads(manifest_path.read_text())
    manifest["intervals"] = [manifest["intervals"][-1]]
    manifest_path.write_text(json.dumps(manifest))
    audio = np.zeros(200 * 16000, dtype=np.float32)

    with patch("scarecrow.gap_fill_job._pcm_pieces", return_value=[audio]):
        first = _Fake()
        partial = run_gap_fill(recording, first)
        (pending,) = store.load_rows(recording)
        assert partial.counts == {"not_attempted": 1}
        assert len(first.calls) == 6
        assert pending["status"] == "not_attempted"
        assert pending["reason"] == "interval_cap"
        assert pending["audio_seconds"] == pytest.approx(180.0)
        assert pending["truncated_seconds"] == pytest.approx(20.0)
        assert store.recovery_status(recording)["pending"] is True

        second = _Fake()
        complete = run_gap_fill(recording, second)

    assert complete.counts == {"filled": 1}
    assert len(second.calls) == 1
    assert len(second.calls[0][0]) == 20 * 16000
    (row,) = store.load_rows(recording)
    assert row["audio_seconds"] == pytest.approx(200.0)
    assert row["truncated_seconds"] == 0
    assert len(row["provenance"]["slices"]) == 7
    assert store.recovery_status(recording)["pending"] is False


async def test_oversized_slice_text_is_held_without_clipping(recording):
    _add_cross_boundary_interval(recording)
    manifest_path = recording / SIDECAR_NAME
    manifest = json.loads(manifest_path.read_text())
    manifest["intervals"] = [manifest["intervals"][-1]]
    manifest_path.write_text(json.dumps(manifest))
    audio = np.zeros(16000, dtype=np.float32)

    with patch("scarecrow.gap_fill_job._pcm_pieces", return_value=[audio]):
        outcome = run_gap_fill(recording, lambda *_args: "x" * 8001)
        (row,) = store.load_rows(recording)
        assert outcome.counts == {"failed": 1}
        assert row["status"] == "failed"
        assert row["reason"] == "text_capacity"
        assert row["text"] == ""
        assert row["provenance"]["retry_exhausted"] is True
        (slice_row,) = row["provenance"]["slices"]
        assert slice_row["text"] == ""
        assert slice_row["reason"] == "text_capacity"
        assert store.recovery_status(recording)["pending"] is True


async def test_combined_slice_text_overflow_keeps_keyed_text_and_blocks(
    recording,
):
    _add_cross_boundary_interval(recording)
    manifest_path = recording / SIDECAR_NAME
    manifest = json.loads(manifest_path.read_text())
    manifest["intervals"] = [manifest["intervals"][-1]]
    manifest_path.write_text(json.dumps(manifest))
    audio = np.zeros(65 * 16000, dtype=np.float32)

    with patch("scarecrow.gap_fill_job._pcm_pieces", return_value=[audio]):
        outcome = run_gap_fill(recording, lambda *_args: "x" * 5000)

    (row,) = store.load_rows(recording)
    assert outcome.counts == {"failed": 1}
    assert row["status"] == "failed"
    assert row["reason"] == "text_capacity"
    assert row["text"] == ""
    assert len(row["provenance"]["slices"]) == 3
    assert all(len(item["text"]) == 5000 for item in row["provenance"]["slices"])
    assert store.recovery_status(recording)["pending"] is True


async def test_unarchived_audio_is_terminal_but_manifest_capacity_blocks(
    recording,
):
    _add_cross_boundary_interval(recording)
    manifest_path = recording / SIDECAR_NAME
    manifest = json.loads(manifest_path.read_text())
    interval = manifest["intervals"][-1]
    interval["unlocated"] = [
        {"frames": 3200, "sample_rate": 16000, "reason": "archive_write_gap"}
    ]
    manifest["intervals"] = [interval]
    manifest_path.write_text(json.dumps(manifest))
    assert run_gap_fill(recording, _Fake()).counts == {"filled": 1}

    from scarecrow.recording_recovered_intervals import (
        assert_recovery_ready,
        read_recording_recovered_intervals,
    )

    recovered = assert_recovery_ready(recording)
    assert recovered.incomplete_audio_notice == store.INCOMPLETE_AUDIO_NOTICE
    assert "audio_unarchived" in recovered.incomplete_audio_reasons
    assert recovered.recovery_pending is False
    assert recovered.recovery_identity is not None
    empty = read_recording_recovered_intervals(recording / "no-manifest")
    assert empty.recovery_identity is None

    manifest["truncated"] = 1
    manifest_path.write_text(json.dumps(manifest))
    pending = read_recording_recovered_intervals(recording)
    assert pending.recovery_pending is True
    assert pending.capacity_blocked is True
    with pytest.raises(RuntimeError, match="speech_recovery_pending"):
        assert_recovery_ready(recording)

    manifest["truncated"] = 0
    for field in ("ranges_truncated", "unlocated_truncated"):
        manifest["intervals"][0][field] = 1
        manifest_path.write_text(json.dumps(manifest))
        pending = read_recording_recovered_intervals(recording)
        assert pending.recovery_pending is True
        assert pending.capacity_blocked is True
        with pytest.raises(RuntimeError, match="speech_recovery_pending"):
            assert_recovery_ready(recording)
        manifest["intervals"][0][field] = 0


def _daemon_error(name):
    from speech_stack import client

    return getattr(client, name)("synthetic")


@pytest.mark.parametrize(
    ("error", "bucket"),
    [
        ("Busy", "busy_skips"),
        ("DaemonUnavailable", "unavailable_drops"),
        ("Timeout", "timeout_drops"),
    ],
)
def test_production_transcriber_maps_each_loss_without_retry(error, bucket):
    from scarecrow.gap_fill_job import daemon_transcriber

    transcribe = daemon_transcriber()
    audio = np.zeros(16000, np.float32)
    with (
        patch(
            "scarecrow.transcriber.client.stt_pcm", side_effect=_daemon_error(error)
        ) as stt,
        pytest.raises(GapSttError) as raised,
    ):
        transcribe(audio, "sys", 3)
    assert raised.value.bucket == bucket
    assert stt.call_count == 1
    with patch(
        "scarecrow.transcriber.client.stt_pcm", return_value={"text": "back again"}
    ) as stt:
        assert transcribe(audio, "sys", 3) == "back again"
    assert stt.call_count == 1
