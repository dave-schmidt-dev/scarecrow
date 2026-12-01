"""Frozen pre-checkpoint writer and synthetic compatibility regression oracles."""

from __future__ import annotations

import base64
import hashlib
import json
import zlib
from pathlib import Path

import pytest

from scarecrow.speaker_library import SpeakerLibrary
from scarecrow.speaker_library.persistence import LibraryUnavailableError

# Exact baseline persistence.py; never update this fixture to the new writer.
FROZEN_SHA256 = "26fd9bd54f47c0b1d0ce7b4bce2ba9e7c0218efd79133237fe5e1981b1baeced"
FROZEN_SOURCE = (
    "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"
)


def _v1() -> dict:
    return {
        "version": 1,
        "embedding_model": "pyannote/wespeaker-voxceleb-resnet34-LM",
        "thresholds": {"T_high": 0.70, "T_low": 0.55},
        "speakers": {},
    }


def test_frozen_writer_unsafely_rewrites_newer_schema(tmp_path: Path) -> None:
    """Execute exact old load/save code, showing that flock cannot fix it."""
    source = zlib.decompress(base64.b64decode(FROZEN_SOURCE))
    assert len(source) == 6051
    assert hashlib.sha256(source).hexdigest() == FROZEN_SHA256
    namespace = {"__package__": "scarecrow.speaker_library"}
    exec(compile(source, "frozen-persistence.py", "exec"), namespace)
    frozen = type("FrozenLibrary", (namespace["PersistenceMixin"], SpeakerLibrary), {})
    path = tmp_path / "library.json"
    newer = _v1()
    newer.update(version=2, identities={"opaque-id": {"name": "Synthetic"}})
    before = json.dumps(newer).encode()
    path.write_bytes(before)
    old = frozen.load(path)
    old.save()
    rewritten = json.loads(path.read_bytes())
    assert path.read_bytes() != before
    assert rewritten["version"] == 1
    assert "identities" not in rewritten
    # Same synthetic input, compatible reader refuses publication verbatim.
    path.write_bytes(before)
    compatible = SpeakerLibrary.load(path)
    assert not compatible.available
    with pytest.raises(LibraryUnavailableError):
        compatible.save()
    assert path.read_bytes() == before


def _bad_payloads() -> list[bytes]:
    bad = [b"{", b"[]", b"null", b"\xff", b'{"version":1,"version":2}']
    for key, value in [
        ("version", 2),
        ("version", True),
        ("version", "1"),
        ("version", None),
        ("embedding_model", []),
        ("thresholds", []),
        ("speakers", []),
        ("thresholds", {"T_high": "0.7", "T_low": 0.55}),
        ("thresholds", {"T_high": float("nan"), "T_low": 0.55}),
        ("thresholds", {"T_high": float("inf"), "T_low": 0.55}),
        ("speakers", {"Synthetic": {}}),
        ("speakers", {"Synthetic": [{"sample_id": "opaque"}]}),
        ("overlay", {"identity": "opaque"}),
    ]:
        payload = _v1()
        payload[key] = value
        bad.append(json.dumps(payload).encode())
    missing = _v1()
    del missing["version"]
    bad.append(json.dumps(missing).encode())
    return bad


@pytest.mark.parametrize("raw", _bad_payloads())
def test_reject_load_save_commit_and_external_replacement(
    tmp_path: Path, raw: bytes
) -> None:
    """Previously loaded writable state must not overwrite an external replacement."""
    from tests._speaker_library_support import _meta, _vec

    path = tmp_path / "library.json"
    stale = SpeakerLibrary.load(path)
    stale.save()
    path.write_bytes(raw)
    unavailable = SpeakerLibrary.load(path)
    assert not unavailable.available
    assert unavailable.unavailable_reason
    assert unavailable.stats()["available"] is False
    assert unavailable.thresholds == (0.70, 0.55)
    assert unavailable.match(_vec(1)) == []
    assert (
        unavailable.admit("Synthetic", _vec(1), _meta()).reason == "library_unavailable"
    )
    for lib in (unavailable, stale):
        called = []
        with pytest.raises(LibraryUnavailableError):
            lib.commit(lambda fresh, called=called: called.append(fresh))
        assert not called
        with pytest.raises(LibraryUnavailableError):
            lib.save()
        assert path.read_bytes() == raw
        assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("raw", _bad_payloads())
def test_rebuild_rejects_before_scan_and_cli_is_visible(
    tmp_path: Path,
    raw: bytes,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from scarecrow.speaker_bootstrap import calibration_collect
    from scarecrow.speaker_bootstrap.cmd_library import _cmd_list, _cmd_prune, _cmd_show
    from scarecrow.speaker_bootstrap.cmd_rebuild import _cmd_rebuild

    path = tmp_path / "known_speakers.json"
    path.write_bytes(raw)

    def forbidden_scan(*args: object) -> None:
        pytest.fail("rebuild scanned before validating target")

    monkeypatch.setattr(calibration_collect, "collect_labeled_samples", forbidden_scan)
    args = ["--recordings-dir", str(tmp_path)]
    assert _cmd_rebuild(args) == 1
    assert _cmd_rebuild([*args, "--dry-run"]) == 1
    assert _cmd_list(args) == 1
    assert _cmd_show(["Synthetic", *args]) == 1
    assert _cmd_prune(["Synthetic", "--yes", *args]) == 1
    assert "unavailable/read-only" in capsys.readouterr().err
    assert path.read_bytes() == raw


def test_missing_path_and_valid_v1_noop_preserve_bytes(tmp_path: Path) -> None:
    from tests._speaker_library_support import _admit_ok

    path = tmp_path / "new" / "library.json"
    lib = SpeakerLibrary.load(path)
    assert lib.available
    assert not path.exists()
    _admit_ok(lib, "Synthetic", 1)
    lib.save()
    data = json.loads(path.read_bytes())
    assert data["version"] == 1
    # Noncanonical but supported v1 bytes are preserved on no-op save/commit.
    raw = json.dumps(data, separators=(",", ":")).encode() + b"\n"
    path.write_bytes(raw)
    loaded = SpeakerLibrary.load(path)
    loaded.save()
    loaded.commit(lambda fresh: None)
    assert path.read_bytes() == raw


def test_invalid_sample_values_are_unavailable(tmp_path: Path) -> None:
    from tests._speaker_library_support import _admit_ok

    path = tmp_path / "library.json"
    good = SpeakerLibrary.load(path)
    _admit_ok(good, "Synthetic", 1)
    good.save()
    data = json.loads(path.read_bytes())
    sample = data["speakers"]["Synthetic"][0]
    for value in ([0.0], [True] * 256, [float("nan")] * 256, "wrong"):
        sample["embedding"] = value
        raw = json.dumps(data).encode()
        path.write_bytes(raw)
        loaded = SpeakerLibrary.load(path)
        assert not loaded.available
        with pytest.raises(LibraryUnavailableError):
            loaded.save()
        assert path.read_bytes() == raw


def test_external_replacement_during_rebuild_is_retained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scarecrow.speaker_bootstrap import calibration_collect
    from scarecrow.speaker_bootstrap.cmd_rebuild import _cmd_rebuild
    from tests._speaker_library_support import _vec

    path = tmp_path / "known_speakers.json"
    SpeakerLibrary.load(path).save()
    raw = b'{"version":2,"opaque_identity":"synthetic"}'

    def replace_during_scan(
        _recordings_dir: Path, *, exclusion_cache=None
    ) -> tuple[list, int]:
        path.write_bytes(raw)
        sample = calibration_collect.LabeledEmbedding(
            session_name="synthetic-session",
            channel="sys",
            source="sys",
            segment=1,
            run_id=None,
            cluster_label="SPEAKER_00",
            name="Synthetic",
            embedding=_vec(1),
        )
        return [sample], 1

    monkeypatch.setattr(
        calibration_collect, "collect_labeled_samples", replace_during_scan
    )
    assert _cmd_rebuild(["--recordings-dir", str(tmp_path)]) == 1
    assert path.read_bytes() == raw


def test_external_replacement_during_commit_is_retained(tmp_path: Path) -> None:
    path = tmp_path / "library.json"
    lib = SpeakerLibrary.load(path)
    lib.save()
    raw = b'{"version":2,"opaque_identity":"synthetic"}'

    def replace_during_operation(fresh: SpeakerLibrary) -> None:
        fresh.set_thresholds(0.72, 0.58)
        path.write_bytes(raw)

    with pytest.raises(LibraryUnavailableError):
        lib.commit(replace_during_operation)
    assert path.read_bytes() == raw


def test_recheck_at_publication_retains_external_corruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scarecrow.speaker_library import persistence

    path = tmp_path / "library.json"
    lib = SpeakerLibrary.load(path)
    lib.save()
    lib.set_thresholds(0.72, 0.58)
    raw = b"corrupted-external-replacement"
    write = persistence.atomic_write_bytes

    def replace_before_rename(target, data, **kwargs) -> None:
        path.write_bytes(raw)
        write(target, data, **kwargs)

    monkeypatch.setattr(persistence, "atomic_write_bytes", replace_before_rename)
    with pytest.raises(LibraryUnavailableError):
        lib.save()
    assert not lib.available
    assert path.read_bytes() == raw
    assert not list(tmp_path.glob("*.tmp"))


def test_schema1_cli_reads_preserve_identity_bytes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from scarecrow.speaker_bootstrap.cmd_library import _cmd_list, _cmd_show
    from tests._speaker_library_support import _admit_ok

    path = tmp_path / "known_speakers.json"
    library = SpeakerLibrary.load(path)
    _admit_ok(library, "Synthetic", 1)
    library.save()
    raw = path.read_bytes()
    assert _cmd_list(["--recordings-dir", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["available"] is True
    assert _cmd_show(["Synthetic", "--recordings-dir", str(tmp_path), "--json"]) == 0
    assert (
        json.loads(capsys.readouterr().out)[0]["sample_id"]
        == (json.loads(raw)["speakers"]["Synthetic"][0]["sample_id"])
    )
    assert path.read_bytes() == raw


def test_accepted_name_keeps_schema1_identity_and_noop_bytes(tmp_path: Path) -> None:
    from scarecrow.speaker_review import review_speakers_with_decisions
    from tests.test_speaker_review_decisions import (
        _library_with_mira,
        _one_cluster_session,
        _ScriptedDecisions,
    )

    path, vector = _library_with_mira(tmp_path)
    original = json.loads(path.read_bytes())["speakers"]["Mira"][0]
    session = tmp_path / "2026-06-01_11-00-00"
    events = _one_cluster_session(session, vector.copy())
    library = SpeakerLibrary.load(path)
    assert review_speakers_with_decisions(
        session,
        1,
        events,
        request_decision=_ScriptedDecisions(["Mira"]),
        library=library,
    )
    data = json.loads(path.read_bytes())
    assert data["version"] == 1
    assert data["speakers"]["Mira"][0] == original
    assert len(data["speakers"]["Mira"]) == 2
    before = path.read_bytes()
    library.save()
    assert path.read_bytes() == before


def test_unavailable_review_preserves_library_and_reports_state(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from scarecrow.speaker_review import review_speakers_with_decisions
    from tests._speaker_library_support import _vec
    from tests.test_speaker_review_decisions import (
        _one_cluster_session,
        _ScriptedDecisions,
    )

    path = tmp_path / "library.json"
    raw = b'{"version":2,"identity":"opaque"}'
    path.write_bytes(raw)
    session = tmp_path / "2026-06-01_11-00-00"
    events = _one_cluster_session(session, _vec(1))
    decisions = _ScriptedDecisions(["Synthetic"])
    assert review_speakers_with_decisions(
        session,
        1,
        events,
        request_decision=decisions,
        library=SpeakerLibrary.load(path),
    )
    assert decisions.contexts[0]["suggestion"] is None
    assert "unavailable/read-only" in capsys.readouterr().out
    assert path.read_bytes() == raw


def test_concurrent_schema1_commits_keep_both_identities(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from tests._speaker_library_support import _meta, _vec

    path = tmp_path / "library.json"
    SpeakerLibrary.load(path).save()
    barrier = Barrier(2)

    def write(seed: int) -> str:
        library = SpeakerLibrary.load(path)
        barrier.wait(timeout=5)
        result = library.commit(
            lambda fresh: fresh.admit(f"Synthetic-{seed}", _vec(seed), _meta())
        )
        assert result.ok
        return result.sample_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(write, (1, 2)))
    data = json.loads(path.read_bytes())
    assert data["version"] == 1
    assert [
        data["speakers"][f"Synthetic-{seed}"][0]["sample_id"] for seed in (1, 2)
    ] == ids
    before = path.read_bytes()
    SpeakerLibrary.load(path).commit(lambda fresh: None)
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("session", []),
        ("date", None),
        ("duration_s", float("inf")),
        ("duration_s", True),
        ("similarity_at_admission", "invalid"),
        ("similarity_at_admission", float("nan")),
        ("embedding_model", {}),
    ],
)
def test_malformed_metadata_retains_bytes(
    tmp_path: Path, field: str, value: object
) -> None:
    from tests._speaker_library_support import _admit_ok

    path = tmp_path / "library.json"
    library = SpeakerLibrary.load(path)
    _admit_ok(library, "Synthetic", 1)
    library.save()
    data = json.loads(path.read_bytes())
    data["speakers"]["Synthetic"][0]["meta"][field] = value
    raw = json.dumps(data).encode()
    path.write_bytes(raw)
    loaded = SpeakerLibrary.load(path)
    assert not loaded.available
    with pytest.raises(LibraryUnavailableError):
        library.commit(lambda fresh: None)
    assert not library.available
    assert path.read_bytes() == raw
