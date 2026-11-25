"""Resume behavior of the verified compaction module.

Every test builds a synthetic recording in ``tmp_path`` (the shared fixtures
live in ``tests/test_audio_compaction.py``) and drives crash, damage, and
concurrency scenarios against ``scarecrow.session.audio_compaction``.
"""

import fcntl
import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest
import soundfile as sf

import scarecrow.session.audio_compaction as ac
from scarecrow.session.audio_compaction import compact_recording, resume_candidates
from tests.test_audio_compaction import _install_resume_state, _make_session


def test_resume_state_completes_by_unlinking_the_wav(tmp_path):
    """A crash before the unlink resumes and finishes without re-encoding."""
    session = _make_session(tmp_path)
    _install_resume_state(session)
    result = compact_recording(session)
    assert result.compacted == ("audio",)
    assert result.skipped == {}
    assert result.problems == {}
    assert not (session / "audio.wav").exists()
    assert (session / "audio.flac").exists()
    assert not (session / ac.WORK_DIR_NAME).exists()


@pytest.mark.parametrize(
    "damage", ["swapped", "truncated", "wrong_rate", "changed_wav"]
)
def test_damaged_inplace_flac_becomes_blocked(tmp_path, damage):
    """A damaged resume is blocked once, keeps both files, and is not retried."""
    session = _make_session(tmp_path)
    _install_resume_state(session)
    wav = session / "audio.wav"
    flac = session / "audio.flac"
    if damage == "swapped":
        data, rate = sf.read(flac, dtype="int16", always_2d=True)
        data[0, 0] ^= 1
        sf.write(flac, data, rate, format="FLAC", subtype="PCM_16")
    elif damage == "truncated":
        raw = flac.read_bytes()
        flac.write_bytes(raw[: len(raw) // 2])
    elif damage == "wrong_rate":
        data, _ = sf.read(flac, dtype="int16", always_2d=True)
        sf.write(flac, data, 22050, format="FLAC", subtype="PCM_16")
    else:
        with open(wav, "ab") as handle:
            handle.write(b"\0")
    result = compact_recording(session)
    assert list(result.problems) == ["audio"]
    assert wav.exists()
    assert flac.exists()
    saved = json.loads((session / ac.RECORD_NAME).read_text())
    assert saved["blocked"] == {"audio": result.problems["audio"]}
    assert not (session / ac.WORK_DIR_NAME).exists()
    assert resume_candidates(tmp_path) == []
    result = compact_recording(session)
    assert result.skipped == {"audio": "blocked"}
    assert result.problems == {}


def test_inplace_flac_without_record_is_blocked(tmp_path):
    """An in-place FLAC with no record entry is blocked, not trusted."""
    session = _make_session(tmp_path)
    _install_resume_state(session)
    (session / ac.RECORD_NAME).unlink()
    result = compact_recording(session)
    assert result.problems == {"audio": "in-place flac without a valid record"}
    assert (session / "audio.wav").exists()
    assert (session / "audio.flac").exists()
    saved = json.loads((session / ac.RECORD_NAME).read_text())
    assert saved["blocked"] == {"audio": "in-place flac without a valid record"}
    assert resume_candidates(tmp_path) == []


def test_symlinked_inplace_flac_keeps_audio_and_persists_block_reason(tmp_path):
    """An unsafe candidate is blocked once, without following or deleting it."""
    session = _make_session(tmp_path)
    target = tmp_path / "outside.flac"
    target.write_bytes(b"synthetic external audio")
    flac = session / "audio.flac"
    flac.symlink_to(target)
    wav = session / "audio.wav"

    result = compact_recording(session)

    assert result.problems == {"audio": "audio asset is not a regular file"}
    assert wav.is_file()
    assert flac.is_symlink()
    assert target.read_bytes() == b"synthetic external audio"
    saved = json.loads((session / ac.RECORD_NAME).read_text())
    assert saved["blocked"] == {"audio": result.problems["audio"]}
    assert resume_candidates(tmp_path) == []

    retried = compact_recording(session)
    assert retried.skipped == {"audio": "blocked"}
    retried_record = json.loads((session / ac.RECORD_NAME).read_text())
    assert retried_record["blocked"] == saved["blocked"]


def test_recreated_work_directory_is_busy(tmp_path, monkeypatch):
    """A work directory removed and recreated between open and lock is busy."""
    session = _make_session(tmp_path)
    work = session / ac.WORK_DIR_NAME
    work.mkdir()
    real_flock = fcntl.flock

    def recreating_flock(fd, operation):
        real_flock(fd, operation)
        shutil.rmtree(work)
        work.mkdir()

    monkeypatch.setattr(fcntl, "flock", recreating_flock)
    result = compact_recording(session)
    assert result.compacted == ()
    assert result.skipped == {"audio": "busy"}
    assert result.problems == {}
    assert (session / "audio.wav").exists()
    assert not (session / "audio.flac").exists()
    assert not (session / ac.RECORD_NAME).exists()


def test_concurrent_call_is_skipped_busy(tmp_path):
    """A call made while another writer holds the lock changes no file."""
    session = _make_session(tmp_path)
    work = session / ac.WORK_DIR_NAME
    work.mkdir()
    fd = os.open(work, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        before = {p.name: p.stat().st_mtime_ns for p in session.iterdir()}
        result = compact_recording(session)
        assert result.compacted == ()
        assert result.skipped == {"audio": "busy"}
        assert result.problems == {}
        after = {p.name: p.stat().st_mtime_ns for p in session.iterdir()}
        assert after == before
    finally:
        os.close(fd)


def test_failing_recording_does_not_monopolize_resume(tmp_path, monkeypatch):
    """A recording whose encode keeps failing goes to the back of the order."""
    failing = _make_session(tmp_path, name="2026-11-11-08-00-00")
    healthy = _make_session(tmp_path, name="2026-11-11-09-00-00")
    real_encode = ac._encode_flac

    def failing_encode(wav_path, flac_path, info):
        if Path(wav_path).parent == failing:
            raise OSError("encoder fault")
        return real_encode(wav_path, flac_path, info)

    monkeypatch.setattr(ac, "_encode_flac", failing_encode)
    for session, stamp in ((failing, 1000), (healthy, 2000)):
        work = session / ac.WORK_DIR_NAME
        work.mkdir()
        os.utime(work, (stamp, stamp))
    assert resume_candidates(tmp_path, limit=1) == [failing]
    result = compact_recording(failing)
    assert list(result.problems) == ["audio"]
    assert resume_candidates(tmp_path, limit=1) == [healthy]
    result = compact_recording(healthy)
    assert result.compacted == ("audio",)
    assert resume_candidates(tmp_path, limit=1) == [failing]


def test_finished_recording_is_a_noop(tmp_path):
    """A second call on a finished recording reports already compacted."""
    session = _make_session(tmp_path)
    assert compact_recording(session).compacted == ("audio",)
    result = compact_recording(session)
    assert result.compacted == ()
    assert result.skipped == {"audio": "no wav to compact"}
    assert result.problems == {}
    assert (session / "audio.flac").exists()
    assert not (session / ac.WORK_DIR_NAME).exists()


def test_transient_oserror_leaves_work_directory(tmp_path, monkeypatch):
    """A full disk keeps the WAV and the work directory; a retry succeeds."""
    session = _make_session(tmp_path)
    real_encode = ac._encode_flac
    calls = []

    def flaky_encode(wav_path, flac_path, info):
        if not calls:
            calls.append(1)
            raise OSError("disk full")
        return real_encode(wav_path, flac_path, info)

    monkeypatch.setattr(ac, "_encode_flac", flaky_encode)
    result = compact_recording(session)
    assert result.problems == {"audio": "compaction failed: disk full"}
    assert (session / "audio.wav").exists()
    assert (session / ac.WORK_DIR_NAME).exists()
    assert resume_candidates(tmp_path, limit=1) == [session]
    result = compact_recording(session)
    assert result.compacted == ("audio",)
    assert result.problems == {}
    assert not (session / "audio.wav").exists()
    assert not (session / ac.WORK_DIR_NAME).exists()


def test_stale_work_file_is_discarded_and_reencoded(tmp_path):
    """A stale work FLAC is discarded and the asset is encoded again."""
    session = _make_session(tmp_path)
    work = session / ac.WORK_DIR_NAME
    work.mkdir()
    (work / "audio.flac").write_bytes(b"stale")
    result = compact_recording(session)
    assert result.compacted == ("audio",)
    assert result.problems == {}
    data, rate = sf.read(session / "audio.flac", dtype="int16", always_2d=True)
    assert data.shape == (300, 1)
    assert rate == 16000
    entry = json.loads((session / ac.RECORD_NAME).read_text())["assets"]["audio"]
    assert entry["pcm_sha256"] == hashlib.sha256(data.tobytes()).hexdigest()
    assert not work.exists()


def test_legacy_flac_only_recording_is_never_touched(tmp_path):
    """A recording holding only a FLAC and no record gains no file at all."""
    session = _make_session(tmp_path)
    wav = session / "audio.wav"
    data, rate = sf.read(wav, dtype="int16", always_2d=True)
    sf.write(session / "audio.flac", data, rate, format="FLAC", subtype="PCM_16")
    wav.unlink()
    before = sorted(path.name for path in session.iterdir())
    result = compact_recording(session)
    assert result.compacted == ()
    assert result.problems == {}
    assert result.skipped == {"audio": "no wav to compact"}
    assert sorted(path.name for path in session.iterdir()) == before


def test_unreadable_record_is_never_replaced(tmp_path):
    """A damaged record stops the attempt; its bytes and the WAV both stay."""
    session = _make_session(tmp_path)
    record = session / ac.RECORD_NAME
    record.write_text("{not json")
    result = compact_recording(session)
    assert result.compacted == ()
    assert result.skipped == {"audio": "compaction record unreadable"}
    assert record.read_text() == "{not json"
    assert (session / "audio.wav").exists()
    assert not (session / "audio.flac").exists()
    assert not (session / ac.WORK_DIR_NAME).exists()


def test_phone_named_directory_is_never_compacted(tmp_path):
    """A directory named like a phone import is refused by name alone."""
    session = _make_session(tmp_path, name="2026-11-11_10-00-00_phone")
    result = compact_recording(session)
    assert result.skipped == {"audio": "phone import"}
    assert (session / "audio.wav").exists()
    assert not (session / ac.WORK_DIR_NAME).exists()


def test_pinned_digest_rejects_a_file_replaced_during_read(tmp_path, monkeypatch):
    """Replacing the path while it is hashed is detected, not hashed through."""
    session = _make_session(tmp_path)
    wav = session / "audio.wav"
    real_read = os.read
    swapped = []

    def swapping_read(fd, size):
        chunk = real_read(fd, size)
        if not swapped:
            swapped.append(True)
            replacement = wav.with_name("replacement")
            replacement.write_bytes(wav.read_bytes())
            os.replace(replacement, wav)
        return chunk

    monkeypatch.setattr(ac.os, "read", swapping_read)
    with pytest.raises(OSError, match="changed during read"):
        ac._pinned_digest(wav)


def test_record_that_is_not_a_bounded_regular_file_is_unusable(tmp_path):
    """A symlinked, oversized or deeply nested record reads as unusable."""
    session = _make_session(tmp_path)
    record = session / ac.RECORD_NAME
    target = tmp_path / "elsewhere.json"
    target.write_text(
        json.dumps({"schema": ac.RECORD_SCHEMA, "assets": {}, "blocked": {}})
    )
    record.symlink_to(target)
    assert ac._load_record(session, missing="absent") is None
    record.unlink()
    record.write_text(" " * (ac._MAX_RECORD_BYTES + 1))
    assert ac._load_record(session, missing="absent") is None
    record.write_text("[" * 200_000)
    assert ac._load_record(session, missing="absent") is None
    record.unlink()
    assert ac._load_record(session, missing="absent") == "absent"


def _swap_for_copy(path):
    """Replace ``path`` with a same-bytes copy: a different file, new inode."""
    copy = path.with_name(path.name + ".swap")
    shutil.copyfile(path, copy)
    os.replace(copy, path)


def test_wav_replaced_before_deletion_is_kept(tmp_path, monkeypatch):
    """Only the file that was hashed may be deleted, never its replacement."""
    session = _make_session(tmp_path)
    real_place = ac._place_flac

    def place_then_swap_wav(*args):
        real_place(*args)
        _swap_for_copy(session / "audio.wav")

    monkeypatch.setattr(ac, "_place_flac", place_then_swap_wav)
    result = compact_recording(session)
    assert result.compacted == ()
    assert "wav changed before deletion" in result.problems["audio"]
    assert (session / "audio.wav").exists()


def test_work_flac_swapped_during_verification_is_rejected(tmp_path, monkeypatch):
    """The hashed FLAC and the sample-verified FLAC must be one file."""
    session = _make_session(tmp_path)

    def verify_then_swap(flac_path, *_args):
        _swap_for_copy(Path(flac_path))
        return True

    monkeypatch.setattr(ac, "_verify_flac", verify_then_swap)
    result = compact_recording(session)
    assert result.problems == {"audio": "work flac changed during verification"}
    assert (session / "audio.wav").exists()
    assert not (session / "audio.flac").exists()
    assert not (session / ac.RECORD_NAME).exists()


def test_placed_flac_must_be_the_verified_file(tmp_path, monkeypatch):
    """A FLAC swapped at publication keeps the original WAV."""
    session = _make_session(tmp_path)
    real_place = ac._place_flac

    def place_then_swap_flac(*args):
        real_place(*args)
        _swap_for_copy(session / "audio.flac")

    monkeypatch.setattr(ac, "_place_flac", place_then_swap_flac)
    result = compact_recording(session)
    assert result.problems == {"audio": "placed flac is not the verified file"}
    assert (session / "audio.wav").exists()


def test_resume_syncs_the_directory_before_unlinking(tmp_path, monkeypatch):
    """The resumed FLAC's directory entry is made durable before the WAV goes."""
    session = _make_session(tmp_path)
    _install_resume_state(session)
    order: list[str] = []
    real_unlink, real_sync = os.unlink, ac.fsync_directory

    def sync(directory):
        if Path(directory) == session:
            order.append("sync")
        real_sync(directory)

    def unlink(path, *args, **kwargs):
        if Path(path) == session / "audio.wav":
            order.append("unlink")
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(ac, "fsync_directory", sync)
    monkeypatch.setattr(ac.os, "unlink", unlink)
    assert compact_recording(session).compacted == ("audio",)
    assert order[:2] == ["sync", "unlink"]


def test_empty_wav_is_skipped_and_never_retried(tmp_path):
    """A header-only segment stays WAV without a warning or a resume retry."""
    session = _make_session(tmp_path, frames=0)
    result = compact_recording(session)
    assert result.compacted == ()
    assert result.problems == {}
    assert result.skipped == {"audio": "empty wav"}
    assert (session / "audio.wav").exists()
    assert not (session / "audio.flac").exists()
    assert not (session / ac.WORK_DIR_NAME).exists()
    assert resume_candidates(tmp_path, limit=1) == []
