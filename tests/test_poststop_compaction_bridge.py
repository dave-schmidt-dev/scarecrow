"""Diarization receipts bridge only a verified, recorded WAV-to-FLAC compaction.

Every negative case first proves the compacted recording still carries real
names, so a dropped name is caused by the single mutation under test.
"""

from __future__ import annotations

import hashlib
import json

import numpy as np
import soundfile as sf

from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.session.audio_compaction import (
    RECORD_NAME,
    RECORD_SCHEMA,
    WORK_DIR_NAME,
    compact_recording,
)
from tests.test_diarizer_channel_cleanup import (
    qualified_producer,
    run_qualified_producer,
)

ASSETS = ("audio_sys", "audio_sys_seg2")
NAMED = [("Avery", True), ("Blair", True)]
DROPPED = [(None, False), (None, False)]
FIRST_DROPPED = [(None, False), ("Blair", True)]


def _state(root):
    """Speaker name and proven membership per entry, from a fresh store."""
    doc = RecordingDocumentStore(root).load_document("recording")
    return [(entry.speaker, entry.membership_proven) for entry in doc.entries]


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _produced(tmp_path, monkeypatch):
    """A finished recording whose real producer receipts yield real names."""
    directory = qualified_producer(tmp_path, monkeypatch)
    assert run_qualified_producer(directory)
    assert _state(tmp_path) == NAMED
    return directory


def _compacted(tmp_path, monkeypatch):
    """The same recording after a real compaction, names still proven."""
    directory = _produced(tmp_path, monkeypatch)
    result = compact_recording(directory)
    assert result.compacted == ASSETS
    assert result.skipped == {}
    assert result.problems == {}
    for asset in ASSETS:
        assert not (directory / (asset + ".wav")).exists()
        assert (directory / (asset + ".flac")).is_file()
    assert _state(tmp_path) == NAMED
    return directory


def _edit_record(directory, change):
    path = directory / RECORD_NAME
    record = json.loads(path.read_bytes())
    change(record)
    path.write_text(json.dumps(record))


def test_compaction_preserves_names_and_membership(tmp_path, monkeypatch):
    directory = _produced(tmp_path, monkeypatch)
    before = _state(tmp_path)
    assert before == NAMED

    result = compact_recording(directory)

    assert result.compacted == ASSETS
    assert (result.skipped, result.problems) == ({}, {})
    for asset in ASSETS:
        assert not (directory / (asset + ".wav")).exists()
        assert (directory / (asset + ".flac")).is_file()
    record = (directory / RECORD_NAME).read_bytes()
    assert _state(tmp_path) == before
    assert (directory / RECORD_NAME).read_bytes() == record
    assert not (directory / WORK_DIR_NAME).exists()


def test_missing_compaction_record_drops_names(tmp_path, monkeypatch):
    directory = _compacted(tmp_path, monkeypatch)

    (directory / RECORD_NAME).unlink()

    assert _state(tmp_path) == DROPPED


def test_different_lossless_flac_drops_names(tmp_path, monkeypatch):
    directory = _compacted(tmp_path, monkeypatch)
    flac = directory / "audio_sys.flac"
    recorded = json.loads((directory / RECORD_NAME).read_bytes())["assets"]

    sf.write(flac, np.full(30, 0.25), 1000, subtype="PCM_16", format="FLAC")

    info = sf.info(flac)
    assert (info.frames, info.samplerate, info.channels) == (30, 1000, 1)
    assert _sha256(flac) != recorded["audio_sys"]["flac"]["sha256"]
    assert _state(tmp_path) == FIRST_DROPPED


def test_edited_original_sha256_drops_names(tmp_path, monkeypatch):
    directory = _compacted(tmp_path, monkeypatch)

    def change(record):
        original = record["assets"]["audio_sys"]["original"]
        assert original["sha256"] != "0" * 64
        original["sha256"] = "0" * 64

    _edit_record(directory, change)

    assert _state(tmp_path) == FIRST_DROPPED


def test_hand_made_flac_swap_without_record_drops_names(tmp_path, monkeypatch):
    directory = _produced(tmp_path, monkeypatch)
    for asset in ASSETS:
        wav, flac = directory / (asset + ".wav"), directory / (asset + ".flac")
        samples, rate = sf.read(wav, dtype="int16")
        sf.write(flac, samples, rate, subtype="PCM_16", format="FLAC")
        assert np.array_equal(sf.read(flac, dtype="int16")[0], samples)
        wav.unlink()

    assert not (directory / RECORD_NAME).exists()
    assert _state(tmp_path) == DROPPED


def test_uncompacted_recording_is_unchanged(tmp_path, monkeypatch):
    directory = _produced(tmp_path, monkeypatch)

    assert _state(tmp_path) == NAMED

    assert not (directory / RECORD_NAME).exists()
    assert not (directory / WORK_DIR_NAME).exists()
    for asset in ASSETS:
        assert (directory / (asset + ".wav")).is_file()
        assert not (directory / (asset + ".flac")).exists()


def test_forged_record_cannot_bridge_a_changed_wav(tmp_path, monkeypatch):
    """The bridge never applies while the resolved raw input is still a WAV."""
    directory = _produced(tmp_path, monkeypatch)
    binding = json.loads((directory / "diarization_sys.json").read_bytes())[
        "archive_reconciliation"
    ]["binding"]
    wav = directory / "audio_sys.wav"
    sf.write(wav, np.full(30, 0.25), 1000, subtype="PCM_16")
    assert _sha256(wav) != binding["input_sha256"]
    entry = {
        "original": {
            "sha256": binding["input_sha256"],
            "descriptor": binding["input_descriptor"],
            "byte_count": wav.stat().st_size,
        },
        "pcm_sha256": "0" * 64,
        "frames": 30,
        "sample_rate": 1000,
        "channels": 1,
        "subtype": "PCM_16",
        "flac": {"sha256": _sha256(wav), "byte_count": wav.stat().st_size},
    }
    (directory / RECORD_NAME).write_text(
        json.dumps(
            {"schema": RECORD_SCHEMA, "assets": {"audio_sys": entry}, "blocked": {}}
        )
    )

    assert _state(tmp_path) == FIRST_DROPPED


def test_record_entry_binds_only_its_own_asset(tmp_path, monkeypatch):
    """Identical audio: only the per-asset original descriptor tells them apart."""
    directory = _compacted(tmp_path, monkeypatch)

    def swap(record):
        first, second = (record["assets"][asset] for asset in ASSETS)
        assert first["flac"]["sha256"] == second["flac"]["sha256"]
        assert first["original"]["sha256"] == second["original"]["sha256"]
        assert first["original"]["descriptor"] != second["original"]["descriptor"]
        record["assets"] = dict(zip(ASSETS, (second, first), strict=True))

    _edit_record(directory, swap)

    assert _state(tmp_path) == DROPPED


def test_deeply_nested_record_drops_names_without_raising(tmp_path, monkeypatch):
    directory = _compacted(tmp_path, monkeypatch)

    (directory / RECORD_NAME).write_text("[" * 100_000 + "]" * 100_000)

    assert _state(tmp_path) == DROPPED
