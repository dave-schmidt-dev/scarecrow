"""Library management verbs (list/rename/merge/rebuild and friends)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scarecrow.speaker_bootstrap import (
    _CURRENT_MODEL,
)
from tests._speaker_bootstrap_support import _seed_library, _write_rebuild_fixture


class TestManagementVerbs:
    """Tests for ``speakers list``, ``show``, ``prune``, and ``rebuild``."""

    # ------------------------------------------------------------------ #
    # list — 1. Empty library → "no speakers" message; exit 0             #
    # ------------------------------------------------------------------ #

    def test_list_empty_library(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Empty library → print no-speakers message; exit 0."""
        import scarecrow.speaker_bootstrap as sb

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_list([])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        captured = capsys.readouterr()
        assert "no speakers" in captured.out.lower()

    # ------------------------------------------------------------------ #
    # list — 2. 2 speakers, 4 samples → table with correct counts         #
    # ------------------------------------------------------------------ #

    def test_list_populated_library(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Library with 2 speakers shows correct counts and threshold values."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 3, "Alice": 1})

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_list([])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        out = capsys.readouterr().out
        assert "Mike" in out
        assert "Alice" in out
        assert "3" in out
        assert "1" in out
        # Threshold values present
        assert "T_high" in out
        assert "T_low" in out

    # ------------------------------------------------------------------ #
    # list — 3. --json → valid JSON matching library.stats()              #
    # ------------------------------------------------------------------ #

    def test_list_json_mode(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """--json prints library.stats() as valid JSON."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 2, "Justin": 3})

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_list(["--json"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        out = capsys.readouterr().out
        parsed = json.loads(out)
        assert parsed["total_speakers"] == 2
        assert parsed["samples_per_speaker"]["Mike"] == 2
        assert parsed["samples_per_speaker"]["Justin"] == 3
        assert "T_high" in parsed["thresholds"]

    # ------------------------------------------------------------------ #
    # show — 4. show Mike (2 samples) → table with sample_ids, session    #
    # ------------------------------------------------------------------ #

    def test_show_existing_speaker(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """show Mike with 2 samples → table rows with sample_id, session, date."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 2})

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_show(["Mike"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        out = capsys.readouterr().out
        assert "Mike" in out
        # Both sample rows printed (indexed [1] and [2])
        assert "[1]" in out
        assert "[2]" in out
        assert "session=" in out
        assert "date=" in out
        assert "duration=" in out

    # ------------------------------------------------------------------ #
    # show — 5. show Bob (not in library) → exit 1                        #
    # ------------------------------------------------------------------ #

    def test_show_unknown_speaker(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Unknown name → exit 1 with 'no samples' message."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 1})

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_show(["Bob"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 1
        out = capsys.readouterr().out
        assert "no samples" in out.lower()

    # ------------------------------------------------------------------ #
    # show — 6. show Mike --json → valid JSON list with expected keys      #
    # ------------------------------------------------------------------ #

    def test_show_json_mode(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """show Mike --json → JSON list of 2 samples with required keys."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 2})

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_show(["Mike", "--json"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        out = capsys.readouterr().out
        samples = json.loads(out)
        assert isinstance(samples, list)
        assert len(samples) == 2
        for s in samples:
            assert "sample_id" in s
            assert "embedding" in s
            assert "meta" in s
            meta = s["meta"]
            assert "session" in meta
            assert "date" in meta
            assert "duration_s" in meta

    # ------------------------------------------------------------------ #
    # prune — 7. prune Mike --yes → all samples removed, no Mike key      #
    # ------------------------------------------------------------------ #

    def test_prune_all_yes(self, tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
        """prune Mike --yes removes all Mike samples; library file updated."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 2, "Alice": 1})
        library_path = tmp_path / "known_speakers.json"

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_prune(["Mike", "--yes"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        data = json.loads(library_path.read_text(encoding="utf-8"))
        assert "Mike" not in data["speakers"]
        assert "Alice" in data["speakers"]
        out = capsys.readouterr().out
        assert "removed" in out.lower()

    # ------------------------------------------------------------------ #
    # prune — 8. prune Mike then type 'n' → library unchanged             #
    # ------------------------------------------------------------------ #

    def test_prune_cancelled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """User types 'n' at confirmation → library unchanged."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 2})
        library_path = tmp_path / "known_speakers.json"
        before = json.loads(library_path.read_text(encoding="utf-8"))

        monkeypatch.setattr("builtins.input", lambda _prompt: "n")

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_prune(["Mike"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        after = json.loads(library_path.read_text(encoding="utf-8"))
        assert after["speakers"] == before["speakers"]

    # ------------------------------------------------------------------ #
    # prune — 8b. EOFError at confirmation prompt → clean exit, no crash  #
    # ------------------------------------------------------------------ #

    def test_prune_eof_at_confirmation_exits_cleanly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """input() raising EOFError (non-interactive/piped stdin) at the
        confirmation prompt must not propagate — _cmd_prune should treat it
        as a decline and return cleanly instead of crashing."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 2})
        library_path = tmp_path / "known_speakers.json"
        before = json.loads(library_path.read_text(encoding="utf-8"))

        def _raise_eof(_prompt):
            raise EOFError

        monkeypatch.setattr("builtins.input", _raise_eof)

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_prune(["Mike"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        after = json.loads(library_path.read_text(encoding="utf-8"))
        assert after["speakers"] == before["speakers"]

    # ------------------------------------------------------------------ #
    # prune — 9. prune Mike --sample <real_id> --yes → only that removed  #
    # ------------------------------------------------------------------ #

    def test_prune_single_sample(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """prune --sample <id> --yes removes only that sample; others intact."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 2})
        library_path = tmp_path / "known_speakers.json"
        data = json.loads(library_path.read_text(encoding="utf-8"))
        samples_before = data["speakers"]["Mike"]
        assert len(samples_before) == 2
        target_id = samples_before[0]["sample_id"]

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_prune(["Mike", "--sample", target_id, "--yes"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        data_after = json.loads(library_path.read_text(encoding="utf-8"))
        remaining = data_after["speakers"]["Mike"]
        assert len(remaining) == 1
        assert remaining[0]["sample_id"] != target_id

    # ------------------------------------------------------------------ #
    # prune — 10. prune Mike --sample fakeid --yes → exit 1, unchanged    #
    # ------------------------------------------------------------------ #

    def test_prune_unknown_sample_id(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """prune --sample <nonexistent-id> → exit 1 with 'not found'; unchanged."""
        import scarecrow.speaker_bootstrap as sb

        _seed_library(tmp_path, {"Mike": 1})
        library_path = tmp_path / "known_speakers.json"
        before = json.loads(library_path.read_text(encoding="utf-8"))

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_prune(["Mike", "--sample", "deadbeef" * 5, "--yes"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 1
        out = capsys.readouterr().out
        assert "not found" in out.lower()
        after = json.loads(library_path.read_text(encoding="utf-8"))
        assert after["speakers"] == before["speakers"]

    # ------------------------------------------------------------------ #
    # rebuild — 11. 1 labeled session → speaker present after rebuild     #
    # ------------------------------------------------------------------ #

    def test_rebuild_single_session(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """1 labeled session (1 speaker, 2 clusters) → library rebuilt with speaker."""
        import scarecrow.speaker_bootstrap as sb

        session_dir = tmp_path / "2026-05-01_10-00-00"
        session_dir.mkdir()
        _write_rebuild_fixture(session_dir, "Mike", n_clusters=2, duration_s=10.0)

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_rebuild([])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        library_path = tmp_path / "known_speakers.json"
        assert library_path.exists()
        data = json.loads(library_path.read_text(encoding="utf-8"))
        assert "Mike" in data["speakers"]
        # At most 2 samples (may be fewer if gates reject)
        assert len(data["speakers"]["Mike"]) <= 2
        assert len(data["speakers"]["Mike"]) >= 1

        out = capsys.readouterr().out
        assert "rebuilt" in out.lower()
        assert "candidates" in out.lower()

    @pytest.mark.parametrize(
        "segments",
        [
            [
                {"start": 0.0, "end": 6.0, "speaker": "SPEAKER_00"},
                {"start": 7.0, "end": 13.0, "speaker": "SPEAKER_00"},
            ],
            None,
        ],
        ids=["separate-short-turns", "missing-sidecar"],
    )
    def test_rebuild_requires_one_resolvable_ten_second_turn(
        self, tmp_path: Path, capsys: pytest.CaptureFixture, segments
    ) -> None:
        """Aggregate duration and missing sidecars cannot fabricate evidence."""
        import scarecrow.speaker_bootstrap as sb

        session = tmp_path / "2026-05-10_10-00-00"
        session.mkdir()
        _write_rebuild_fixture(session, "Mike", n_clusters=1, duration_s=6.0)
        diar_path = session / "diarization_sys.json"
        if segments is None:
            diar_path.unlink()
        else:
            diar = json.loads(diar_path.read_text(encoding="utf-8"))
            diar["segments"] = segments
            diar_path.write_text(json.dumps(diar), encoding="utf-8")

        code = sb._cmd_rebuild(["--dry-run", "--recordings-dir", str(tmp_path)])

        assert code == 0
        assert "0 samples (1 candidate, 1 rejected by admit gates)" in (
            capsys.readouterr().out
        )
        assert not (tmp_path / "known_speakers.json").exists()

    @pytest.mark.parametrize("history", ["short", "over_cap"])
    def test_rebuild_refuses_to_replace_protected_legacy_profile(
        self, tmp_path: Path, capsys: pytest.CaptureFixture, history: str
    ) -> None:
        """An explicit rebuild cannot discard old short or above-cap samples."""
        import copy

        import numpy as np

        import scarecrow.speaker_bootstrap as sb
        from scarecrow.speaker_library import _make_sample_id

        library = _seed_library(tmp_path, {"Mike": 1 if history == "short" else 10})
        if history == "short":
            library._speakers["Mike"][0]["meta"]["duration_s"] = 6.0
        else:
            extra = copy.deepcopy(library._speakers["Mike"][0])
            session_name = "2026-01-11_10-00-00"
            extra["meta"]["session"] = session_name
            extra["meta"]["date"] = "2026-01-11"
            extra["sample_id"] = _make_sample_id(
                "Mike", session_name, np.asarray(extra["embedding"])
            )
            library._speakers["Mike"].append(extra)
        library.save()
        library_path = tmp_path / "known_speakers.json"
        before = library_path.read_bytes()

        session = tmp_path / "2026-05-11_10-00-00"
        session.mkdir()
        _write_rebuild_fixture(session, "Mike", n_clusters=1, duration_s=10.0)

        code = sb._cmd_rebuild(["--recordings-dir", str(tmp_path)])

        assert code == 1
        assert "historical above-cap or short samples" in capsys.readouterr().err
        assert library_path.read_bytes() == before

    def test_rebuild_refuses_more_than_ten_candidates_without_truncating(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        import scarecrow.speaker_bootstrap as sb

        for index in range(11):
            session = tmp_path / f"2026-05-{index + 1:02d}_10-00-00"
            session.mkdir()
            _write_rebuild_fixture(session, "Mike", n_clusters=1, duration_s=10.0)

        code = sb._cmd_rebuild(["--recordings-dir", str(tmp_path)])

        assert code == 1
        assert "10-reference limit" in capsys.readouterr().err
        assert not (tmp_path / "known_speakers.json").exists()

    # ------------------------------------------------------------------ #
    # rebuild — 12. Two labeled sessions → both speaker sets collected    #
    # ------------------------------------------------------------------ #

    def test_rebuild_two_sessions(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Two labeled sessions → speakers from both sessions admitted."""
        import scarecrow.speaker_bootstrap as sb

        for name, sess_name in [
            ("Alice", "2026-05-01_10-00-00"),
            ("Bob", "2026-05-02_10-00-00"),
        ]:
            d = tmp_path / sess_name
            d.mkdir()
            _write_rebuild_fixture(d, name, n_clusters=1, duration_s=10.0)

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_rebuild([])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        data = json.loads(
            (tmp_path / "known_speakers.json").read_text(encoding="utf-8")
        )
        assert "Alice" in data["speakers"]
        assert "Bob" in data["speakers"]
        out = capsys.readouterr().out
        assert "2 speakers" in out

    # ------------------------------------------------------------------ #
    # rebuild — 13. --dry-run → library file unchanged; summary printed   #
    # ------------------------------------------------------------------ #

    def test_rebuild_dry_run(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """--dry-run: library file NOT written; summary still printed."""
        import scarecrow.speaker_bootstrap as sb

        session_dir = tmp_path / "2026-05-03_10-00-00"
        session_dir.mkdir()
        _write_rebuild_fixture(session_dir, "Carol", n_clusters=1, duration_s=10.0)

        library_path = tmp_path / "known_speakers.json"
        # Seed a library so there's a file to compare against
        _seed_library(tmp_path, {"ExistingPerson": 1})
        before = library_path.read_bytes()

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_rebuild(["--dry-run"])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        # Library file unchanged
        assert library_path.read_bytes() == before
        out = capsys.readouterr().out
        assert "dry-run" in out.lower()
        assert "rebuilt" in out.lower()

    # ------------------------------------------------------------------ #
    # rebuild — 14. Zero labeled sessions → warning; exit 0               #
    # ------------------------------------------------------------------ #

    def test_rebuild_no_labeled_sessions(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """No labeled sessions → print 'No labeled sessions found'; exit 0."""
        import scarecrow.speaker_bootstrap as sb

        # Empty recordings dir — no sessions at all
        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_rebuild([])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        out = capsys.readouterr().out
        assert "no labeled sessions" in out.lower()
        # Library file must NOT be created
        assert not (tmp_path / "known_speakers.json").exists()

    def test_rebuild_reports_unverifiable_recording_count(
        self, tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch
    ) -> None:
        """Fail-closed rebuild skips are visible without exposing recording IDs."""
        import scarecrow.speaker_bootstrap as sb

        def collect_unverifiable(_recordings_dir, *, exclusion_cache):
            exclusion_cache.unverifiable_sessions.add(
                tmp_path / "private-recording-name"
            )
            return [], 0

        monkeypatch.setattr(
            sb.calibration_collect, "collect_labeled_samples", collect_unverifiable
        )
        code = sb._cmd_rebuild(["--dry-run", "--recordings-dir", str(tmp_path)])

        assert code == 0
        out = capsys.readouterr().out
        assert "skipped speaker data from 1 recording" in out
        assert "correction metadata could not be verified" in out
        assert "private-recording-name" not in out

    # ------------------------------------------------------------------ #
    # rebuild — 15. Model mismatch cleared by rebuild                     #
    # ------------------------------------------------------------------ #

    def test_rebuild_clears_model_mismatch(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Old embedding_model in library file is replaced by rebuild."""
        import scarecrow.speaker_bootstrap as sb

        # Write a mismatched library
        library_path = tmp_path / "known_speakers.json"
        mismatched = {
            "version": 1,
            "embedding_model": "old-model/v0",
            "thresholds": {"T_high": 0.70, "T_low": 0.55},
            "speakers": {},
        }
        library_path.write_text(json.dumps(mismatched), encoding="utf-8")

        # Write one labeled session with the CURRENT model embeddings
        session_dir = tmp_path / "2026-05-04_10-00-00"
        session_dir.mkdir()
        _write_rebuild_fixture(session_dir, "Dave", n_clusters=1, duration_s=10.0)

        original_rdir = sb._cfg.DEFAULT_RECORDINGS_DIR
        sb._cfg.DEFAULT_RECORDINGS_DIR = tmp_path
        try:
            code = sb._cmd_rebuild([])
        finally:
            sb._cfg.DEFAULT_RECORDINGS_DIR = original_rdir

        assert code == 0
        data = json.loads(library_path.read_text(encoding="utf-8"))
        # Model mismatch cleared — embedding_model is now the current model
        assert data["embedding_model"] == _CURRENT_MODEL, (
            f"Expected {_CURRENT_MODEL!r}, got {data['embedding_model']!r}"
        )
        assert "Dave" in data["speakers"]

    @pytest.mark.parametrize("layout", ["merged", "duplicate_names"])
    def test_rebuild_refuses_ambiguous_grouped_ownership_without_replacing_library(
        self, tmp_path: Path, capsys: pytest.CaptureFixture, layout: str
    ) -> None:
        """Ownership ambiguity stops the replacement before any file write."""
        import scarecrow.speaker_bootstrap as sb
        from scarecrow.speaker_identities import get_identity_store

        library_path = tmp_path / "known_speakers.json"
        _seed_library(tmp_path, {"Alice": 1, "Bob": 1})
        identities = get_identity_store(tmp_path)
        if layout == "merged":
            identities.create_person(
                "Combined",
                members=[
                    {"member_id": "Alice"},
                    {"member_id": "Bob"},
                ],
            )
        else:
            identities.create_person("Combined", members=[{"member_id": "Alice"}])
            identities.create_person("Combined", members=[{"member_id": "Bob"}])

        before = library_path.read_bytes()
        session = tmp_path / "2026-05-05_10-00-00"
        session.mkdir()
        _write_rebuild_fixture(session, "Combined", n_clusters=1, duration_s=10.0)

        code = sb._cmd_rebuild(["--recordings-dir", str(tmp_path)])

        assert code == 1
        assert "ownership" in capsys.readouterr().err.lower()
        assert library_path.read_bytes() == before

    def test_rebuild_after_forget_does_not_restore_historical_labels(
        self, tmp_path: Path, capsys: pytest.CaptureFixture
    ) -> None:
        """Private lifecycle history prevents rebuild from reviving old labels."""
        import scarecrow.speaker_bootstrap as sb
        from scarecrow.speaker_identities import get_identity_store
        from scarecrow.voice_reference_lifecycle import ReferenceLifecycle

        library_path = tmp_path / "known_speakers.json"
        _seed_library(tmp_path, {"Forgotten": 1})
        person_id = get_identity_store(tmp_path).create_person(
            "Forgotten", members=[{"member_id": "Forgotten"}]
        )
        lifecycle = ReferenceLifecycle(tmp_path)
        preview = lifecycle.preview(person_id, "forget")
        lifecycle.apply(
            person_id,
            "forget",
            preview["preview_digest"],
            confirmed=True,
        )
        after_forget = library_path.read_bytes()

        session = tmp_path / "2026-05-06_10-00-00"
        session.mkdir()
        _write_rebuild_fixture(session, "Forgotten", n_clusters=1, duration_s=10.0)

        code = sb._cmd_rebuild(["--recordings-dir", str(tmp_path)])

        assert code == 1
        assert "managed voice-reference history" in capsys.readouterr().err.lower()
        assert library_path.read_bytes() == after_forget
