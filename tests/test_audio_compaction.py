"""Verified sample-exact WAV-to-FLAC compaction: eligibility, encoding, records.

Every test builds a synthetic finished recording in ``tmp_path``: a small WAV
written with soundfile plus an ``archive_spans.json`` that the committed
registry validator accepts. The original WAV may only be deleted by the
verified deletion path in ``scarecrow.session.audio_compaction``.
"""

import copy
import hashlib
import json
import os
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

import scarecrow.session.audio_compaction as ac
from scarecrow.session.audio_compaction import (
    compact_recording,
    original_input,
    resume_candidates,
)

SESSION_NAME = "2026-11-11-09-00-00"


class _CrashError(Exception):
    """Simulated process death at one durable step."""


def _context(recording_id, asset="audio", source="mic", rate=16000, channels=("ch0",)):
    """One valid ClockContext wire identity for the synthetic registry."""
    return {
        "recording_id": recording_id,
        "capture_generation": 0,
        "source": source,
        "segment_id": "1",
        "audio_asset_id": asset,
        "clock_epoch_id": f"{asset}-epoch",
        "sample_rate": rate,
        "channel_layout": list(channels),
        "config_digest": "0" * 64,
        "routing_revision": None,
        "aec_revision": None,
    }


def _write_registry(session, recording_id, entries):
    """Write an archive_spans.json that load_archive_spans accepts."""
    assets = [
        {
            "audio_asset_id": asset_id,
            "source": source,
            "segment_id": "1",
            "sample_rate": rate,
            "channel_layout": list(channels),
            "written_frames": frames,
            "terminal_status": status,
            "unknown_reason": None if status == "complete" else "writer failed",
            "contexts": [_context(recording_id, asset_id, source, rate, channels)],
        }
        for asset_id, frames, rate, channels, source, status in entries
    ]
    registry = {"schema_version": 1, "recording_id": recording_id, "assets": assets}
    (session / "archive_spans.json").write_text(json.dumps(registry))


def _make_session(
    root,
    name=SESSION_NAME,
    *,
    frames=300,
    rate=16000,
    channels=1,
    subtype="PCM_16",
    asset="audio",
    source="mic",
):
    """Build a synthetic finished recording with one complete raw WAV asset."""
    session = root / name
    session.mkdir(parents=True)
    rng = np.random.default_rng(frames + channels)
    if subtype == "PCM_16":
        data = rng.integers(-(2**15), 2**15, size=(frames, channels), dtype=np.int16)
    else:
        raw = rng.integers(-(2**23), 2**23, size=(frames, channels), dtype=np.int64)
        data = (raw << 8).astype(np.int32)
    sf.write(session / f"{asset}.wav", data, rate, format="WAV", subtype=subtype)
    _write_registry(
        session,
        name,
        [(asset, frames, rate, ("ch0", "ch1")[:channels], source, "complete")],
    )
    return session


def _sha256(path):
    """SHA-256 of a file's whole bytes."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _install_resume_state(session, asset="audio"):
    """Place a matching FLAC and record entry: the crash-before-unlink state."""
    wav = session / f"{asset}.wav"
    flac = session / f"{asset}.flac"
    info = sf.info(wav)
    dtype = "int16" if info.subtype == "PCM_16" else "int32"
    data = sf.read(wav, dtype=dtype, always_2d=True)[0]
    sf.write(flac, data, info.samplerate, format="FLAC", subtype=info.subtype)
    wav_sha256, descriptor, byte_count = ac._pinned_digest(wav)
    flac_sha256, _, flac_bytes = ac._pinned_digest(flac)
    record = {
        "schema": ac.RECORD_SCHEMA,
        "assets": {
            asset: {
                "original": {
                    "sha256": wav_sha256,
                    "descriptor": descriptor,
                    "byte_count": byte_count,
                },
                "pcm_sha256": hashlib.sha256(data.tobytes()).hexdigest(),
                "frames": info.frames,
                "sample_rate": info.samplerate,
                "channels": info.channels,
                "subtype": info.subtype,
                "flac": {"sha256": flac_sha256, "byte_count": flac_bytes},
            }
        },
        "blocked": {},
    }
    (session / ac.RECORD_NAME).write_text(json.dumps(record))
    (session / ac.WORK_DIR_NAME).mkdir()
    return record


# ---------------------------------------------------------------------------
# Eligibility, fail closed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("marker", [".active", ".resume", ".discarded", ".incomplete"])
def test_lifecycle_marker_blocks_compaction(tmp_path, marker):
    """Any lifecycle marker leaves the WAV and removes the work directory."""
    session = _make_session(tmp_path)
    (session / marker).write_text("")
    result = compact_recording(session)
    assert result.compacted == ()
    assert result.skipped == {"audio": f"marker {marker}"}
    assert result.problems == {}
    assert (session / "audio.wav").exists()
    assert not (session / "audio.flac").exists()
    assert not (session / ac.WORK_DIR_NAME).exists()


@pytest.mark.parametrize(
    "sibling", ["audio.wav.partial", "audio.wav.incomplete", "notes.partial"]
)
def test_unfinished_sibling_blocks_compaction(tmp_path, sibling):
    """An unfinished audio marker anywhere in the session fails closed."""
    session = _make_session(tmp_path)
    (session / sibling).write_text("")
    result = compact_recording(session)
    assert result.skipped == {"audio": "unfinished audio marker"}
    assert result.problems == {}
    assert (session / "audio.wav").exists()
    assert not (session / ac.WORK_DIR_NAME).exists()


@pytest.mark.parametrize("name", ["phone_import.json", "iphone_events.jsonl"])
def test_phone_import_blocks_compaction(tmp_path, name):
    """A phone-imported recording is never compacted."""
    session = _make_session(tmp_path)
    (session / name).write_text("{}")
    result = compact_recording(session)
    assert result.skipped == {"audio": "phone import"}
    assert (session / "audio.wav").exists()
    assert not (session / ac.WORK_DIR_NAME).exists()


def test_pending_native_decision_blocks_compaction(tmp_path):
    """A pending decision request in .native-decisions fails closed."""
    session = _make_session(tmp_path)
    (session / ".native-decisions").mkdir()
    (session / ".native-decisions" / "request.json").write_text("{}")
    result = compact_recording(session)
    assert result.skipped == {"audio": "pending native decision"}
    assert (session / "audio.wav").exists()
    assert not (session / ac.WORK_DIR_NAME).exists()


def test_empty_decisions_directory_still_compacts(tmp_path):
    """A decisions directory without pending requests does not block."""
    session = _make_session(tmp_path)
    (session / ".native-decisions").mkdir()
    (session / ".native-decisions" / "notes.txt").write_text("")
    result = compact_recording(session)
    assert result.compacted == ("audio",)


def test_missing_registry_skips_assets(tmp_path):
    """Without a loadable registry no asset is compacted."""
    session = _make_session(tmp_path)
    (session / "archive_spans.json").unlink()
    result = compact_recording(session)
    assert result.skipped == {"audio": "registry unavailable"}
    assert result.problems == {}
    assert (session / "audio.wav").exists()
    assert not (session / ac.WORK_DIR_NAME).exists()


def test_incomplete_asset_is_not_compacted(tmp_path):
    """An asset that is not complete makes the registry unloadable."""
    session = _make_session(tmp_path)
    _write_registry(
        session, session.name, [("audio", 300, 16000, ("ch0",), "mic", "incomplete")]
    )
    result = compact_recording(session)
    assert result.skipped == {"audio": "registry unavailable"}
    assert (session / "audio.wav").exists()


def test_registry_frame_mismatch_is_skipped(tmp_path):
    """A registry that disagrees with the WAV's extent is not trusted."""
    session = _make_session(tmp_path)
    _write_registry(
        session, session.name, [("audio", 299, 16000, ("ch0",), "mic", "complete")]
    )
    result = compact_recording(session)
    assert result.skipped == {"audio": "registry unavailable"}
    assert (session / "audio.wav").exists()


def test_unregistered_asset_is_skipped(tmp_path):
    """A raw WAV absent from the registry is left alone."""
    session = _make_session(tmp_path)
    sf.write(
        session / "audio_seg2.wav",
        np.zeros((50, 1), np.int16),
        16000,
        subtype="PCM_16",
    )
    result = compact_recording(session)
    assert result.compacted == ("audio",)
    assert result.skipped == {"audio_seg2": "asset not complete in registry"}
    assert (session / "audio_seg2.wav").exists()
    assert not (session / "audio.wav").exists()


@pytest.mark.parametrize("hidden", [False, True])
def test_support_asset_is_compacted_beside_its_wav(tmp_path, hidden):
    """Support audio becomes a verified FLAC in the directory that held its WAV."""
    session = _make_session(tmp_path)
    support = "aec_near_input"
    home = session
    if hidden:
        home = session / ".scarecrow"
        home.mkdir()
        (session / "archive_spans.json").rename(home / "archive_spans.json")
    samples = np.arange(50, dtype=np.int16).reshape(-1, 1)
    sf.write(home / f"{support}.wav", samples, 16000, subtype="PCM_16")
    (home / f"{support}.provenance.jsonl").write_text("ledger\n")
    registry = home / "archive_spans.json"
    document = json.loads(registry.read_text())
    row = copy.deepcopy(document["assets"][0])
    row.update(audio_asset_id=support, written_frames=50)
    document["assets"].append(row)
    before = json.dumps(document)
    with pytest.MonkeyPatch.context() as patch:
        # The registry validator's own support rules are covered elsewhere.
        patch.setattr(ac, "_load_registry", lambda _session: document)
        result = compact_recording(session)
    assert result.compacted == (support, "audio")
    assert not result.problems
    assert not (home / f"{support}.wav").exists()
    decoded = sf.read(home / f"{support}.flac", dtype="int16", always_2d=True)[0]
    assert np.array_equal(decoded, samples)
    if hidden:
        assert not (session / f"{support}.flac").exists()
    assert (home / f"{support}.provenance.jsonl").read_text() == "ledger\n"
    record = json.loads((home / "audio_compaction.json").read_text())
    assert set(record["assets"]) == {"audio", support}
    assert json.dumps(document) == before


def test_unregistered_support_asset_keeps_its_wav(tmp_path):
    """Support audio the registry does not list is left alone."""
    session = _make_session(tmp_path)
    wav = session / "aec_near_input.wav"
    sf.write(wav, np.zeros((50, 1), np.int16), 16000, subtype="PCM_16")
    result = compact_recording(session)
    assert result.compacted == ("audio",)
    assert result.skipped == {"aec_near_input": "asset not complete in registry"}
    assert wav.exists()


def test_unsupported_subtype_is_skipped(tmp_path):
    """Only PCM_16 and PCM_24 WAVs are compaction candidates."""
    session = tmp_path / SESSION_NAME
    session.mkdir()
    sf.write(
        session / "audio.wav", np.zeros((300, 1), np.float32), 16000, subtype="FLOAT"
    )
    _write_registry(
        session, session.name, [("audio", 300, 16000, ("ch0",), "mic", "complete")]
    )
    result = compact_recording(session)
    assert result.skipped == {"audio": "wav format mismatch"}
    assert (session / "audio.wav").exists()


def test_symlinked_wav_is_skipped(tmp_path):
    """A symlinked raw asset is not a regular file and is left alone."""
    session = _make_session(tmp_path)
    target = tmp_path / "elsewhere.wav"
    sf.write(target, np.zeros((50, 1), np.int16), 16000, subtype="PCM_16")
    (session / "audio_seg2.wav").symlink_to(target)
    result = compact_recording(session)
    assert result.compacted == ("audio",)
    assert result.skipped == {"audio_seg2": "audio asset is not a regular file"}
    assert (session / "audio_seg2.wav").is_symlink()


# ---------------------------------------------------------------------------
# Sample-exact success and the deletion gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("subtype", ["PCM_16", "PCM_24"])
@pytest.mark.parametrize("channels", [1, 2])
def test_compaction_is_sample_exact(tmp_path, subtype, channels):
    """The placed FLAC decodes to the exact original samples."""
    session = _make_session(tmp_path, channels=channels, subtype=subtype)
    wav = session / "audio.wav"
    dtype = "int16" if subtype == "PCM_16" else "int32"
    original, rate = sf.read(wav, dtype=dtype, always_2d=True)
    wav_sha256, descriptor, byte_count = ac._pinned_digest(wav)
    result = compact_recording(session)
    assert result.compacted == ("audio",)
    assert result.skipped == {}
    assert result.problems == {}
    assert not wav.exists()
    flac = session / "audio.flac"
    decoded, decoded_rate = sf.read(flac, dtype=dtype, always_2d=True)
    np.testing.assert_array_equal(decoded, original)
    assert decoded_rate == rate
    entry = json.loads((session / ac.RECORD_NAME).read_text())["assets"]["audio"]
    assert entry["original"] == {
        "sha256": wav_sha256,
        "descriptor": descriptor,
        "byte_count": byte_count,
    }
    assert entry["pcm_sha256"] == hashlib.sha256(decoded.tobytes()).hexdigest()
    assert entry["frames"] == original.shape[0]
    assert entry["sample_rate"] == rate
    assert entry["channels"] == channels
    assert entry["subtype"] == subtype
    assert entry["flac"] == {"sha256": _sha256(flac), "byte_count": flac.stat().st_size}
    assert original_input(session, "audio", _sha256(flac)) == (wav_sha256, descriptor)
    assert not (session / ac.WORK_DIR_NAME).exists()


def test_original_deleted_only_after_sample_exact_verification(tmp_path, monkeypatch):
    """A FLAC that decodes differently leaves the WAV in place."""
    session = _make_session(tmp_path)
    real_encode = ac._encode_flac

    def tampered_encode(wav_path, flac_path, info):
        pcm = real_encode(wav_path, flac_path, info)
        data, rate = sf.read(flac_path, dtype="int16", always_2d=True)
        data[0, 0] ^= 1
        sf.write(flac_path, data, rate, format="FLAC", subtype=info.subtype)
        return pcm

    monkeypatch.setattr(ac, "_encode_flac", tampered_encode)
    result = compact_recording(session)
    assert result.problems == {"audio": "flac verification failed"}
    assert (session / "audio.wav").exists()
    assert not (session / "audio.flac").exists()
    assert not (session / ac.RECORD_NAME).exists()
    assert (session / ac.WORK_DIR_NAME).exists()


def test_wav_changed_during_encode_leaves_wav(tmp_path, monkeypatch):
    """A WAV that changes after hashing is never replaced by the new FLAC."""
    session = _make_session(tmp_path)
    real_encode = ac._encode_flac

    def shifting_encode(wav_path, flac_path, info):
        pcm = real_encode(wav_path, flac_path, info)
        with open(wav_path, "ab") as handle:
            handle.write(b"\0")
        return pcm

    monkeypatch.setattr(ac, "_encode_flac", shifting_encode)
    result = compact_recording(session)
    assert result.problems == {"audio": "wav changed during encode"}
    assert (session / "audio.wav").exists()
    assert not (session / "audio.flac").exists()


@pytest.mark.parametrize(
    "step",
    ["_encode_flac", "_verify_flac", "_write_record", "_place_flac", "_unlink_wav"],
)
def test_crash_at_each_step_converges(tmp_path, monkeypatch, step):
    """Every crash point is selected by resume_candidates and converges."""
    session = _make_session(tmp_path)

    def crash(*args, **kwargs):
        raise _CrashError(step)

    monkeypatch.setattr(ac, step, crash)
    with pytest.raises(_CrashError):
        compact_recording(session)
    assert (session / "audio.wav").exists()
    assert (session / ac.WORK_DIR_NAME).exists()
    assert resume_candidates(tmp_path, limit=1) == [session]
    monkeypatch.undo()
    result = compact_recording(session)
    assert result.compacted == ("audio",)
    assert result.problems == {}
    assert not (session / "audio.wav").exists()
    assert (session / "audio.flac").exists()
    assert not (session / ac.WORK_DIR_NAME).exists()


# ---------------------------------------------------------------------------
# Guards, status, and the receipt bridge
# ---------------------------------------------------------------------------


def test_check_refusal_before_place_keeps_every_file(tmp_path):
    """A guard refusal before the rename is a transient problem."""
    session = _make_session(tmp_path)
    calls = []

    def check():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("trash fence")

    result = compact_recording(session, check=check)
    assert result.problems == {"audio": "check rejected: trash fence"}
    assert result.compacted == ()
    assert (session / "audio.wav").exists()
    assert not (session / "audio.flac").exists()
    assert (session / ac.WORK_DIR_NAME).exists()
    result = compact_recording(session, check=lambda: None)
    assert result.compacted == ("audio",)
    assert not (session / "audio.wav").exists()


def test_check_refusal_before_unlink_keeps_wav(tmp_path):
    """A guard refusal after the rename keeps both files for resume."""
    session = _make_session(tmp_path)
    calls = []

    def check():
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("trash fence")

    result = compact_recording(session, check=check)
    assert result.problems == {"audio": "check rejected: trash fence"}
    assert (session / "audio.wav").exists()
    assert (session / "audio.flac").exists()
    assert (session / ac.WORK_DIR_NAME).exists()
    result = compact_recording(session, check=lambda: None)
    assert result.compacted == ("audio",)
    assert not (session / "audio.wav").exists()


def test_status_receives_progress_text(tmp_path):
    """The status callable receives short per-asset progress text."""
    session = _make_session(tmp_path)
    messages = []
    result = compact_recording(session, status=messages.append)
    assert result.compacted == ("audio",)
    assert messages == ["Compacting audio"]


def test_recorded_original_matches_diarizer_input_digest(tmp_path):
    """The stored original hash and descriptor equal _input_digest's."""
    from scarecrow.poststop_speaker_reconciliation import _input_digest

    session = _make_session(tmp_path)
    wav_sha256, descriptor = _input_digest(session / "audio.wav")
    result = compact_recording(session)
    assert result.compacted == ("audio",)
    entry = json.loads((session / ac.RECORD_NAME).read_text())["assets"]["audio"]
    assert entry["original"]["sha256"] == wav_sha256
    assert entry["original"]["descriptor"] == descriptor


def test_original_input_rejects_wrong_hash_and_malformed_records(tmp_path):
    """Only a schema-valid entry naming the exact FLAC bytes resolves."""
    session = _make_session(tmp_path)
    wav_sha256, descriptor, _ = ac._pinned_digest(session / "audio.wav")
    compact_recording(session)
    flac_sha = _sha256(session / "audio.flac")
    assert original_input(session, "audio", flac_sha) == (wav_sha256, descriptor)
    assert original_input(session, "audio", "0" * 64) is None
    assert original_input(session, "audio_seg2", flac_sha) is None
    good = json.loads((session / ac.RECORD_NAME).read_text())

    def mutate(fn):
        record = copy.deepcopy(good)
        fn(record)
        (session / ac.RECORD_NAME).write_text(json.dumps(record))
        assert original_input(session, "audio", flac_sha) is None

    mutate(lambda r: r.update(schema="scarecrow.other.v1"))
    mutate(lambda r: r["assets"]["audio"].pop("frames"))
    mutate(lambda r: r["assets"]["audio"]["original"].update(descriptor=[1, 2, 3]))
    mutate(lambda r: r["assets"]["audio"]["original"].update(sha256="not-hex"))
    mutate(lambda r: r["assets"]["audio"]["flac"].update(byte_count="7"))
    mutate(lambda r: r["assets"]["audio"].update(extra=1))
    (session / ac.RECORD_NAME).write_text("{not json")
    assert original_input(session, "audio", flac_sha) is None
    (session / ac.RECORD_NAME).unlink()
    assert original_input(session, "audio", flac_sha) is None
    (session / ac.RECORD_NAME).write_text(json.dumps(good))
    assert original_input(session, "audio", flac_sha) == (wav_sha256, descriptor)


def test_no_temporary_file_names_are_created(tmp_path):
    """No created name ends .tmp, .partial or .incomplete."""
    session = _make_session(tmp_path)
    compact_recording(session)
    for path in session.rglob("*"):
        assert not path.name.endswith(ac.UNFINISHED_SUFFIXES)


# ---------------------------------------------------------------------------
# Resume ordering
# ---------------------------------------------------------------------------


def test_resume_candidates_order_oldest_attempt_first(tmp_path):
    """Candidates are ordered by work-directory mtime, oldest first."""
    first = _make_session(tmp_path, name="2026-11-11-08-00-00")
    second = _make_session(tmp_path, name="2026-11-11-09-00-00")
    for session in (first, second):
        (session / ac.WORK_DIR_NAME).mkdir()
    os.utime(first / ac.WORK_DIR_NAME, (1000, 1000))
    os.utime(second / ac.WORK_DIR_NAME, (2000, 2000))
    assert resume_candidates(tmp_path) == [first]
    assert resume_candidates(tmp_path, limit=2) == [first, second]


def test_resume_candidates_ignores_non_directories(tmp_path):
    """A plain-file marker and a symlinked recording are not candidates."""
    session = _make_session(tmp_path)
    (session / ac.WORK_DIR_NAME).touch()
    target = tmp_path / "target"
    target.mkdir()
    (target / ac.WORK_DIR_NAME).mkdir()
    (tmp_path / "link").symlink_to(target)
    assert resume_candidates(tmp_path, limit=10) == [target]
