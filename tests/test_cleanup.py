"""Tests for session liveness guard (INV-5).

Verifies that find_sessions() and session_is_live() together prevent live
sessions from appearing as cleanup candidates, while stale/dead-PID markers
and missing markers leave sessions cleanable.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

# Mirror the import mechanism from test_report.py
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

import cleanup as cleanup_script  # noqa: E402
from _migrate_session_layout_steps import RefusedError, inspect_recording  # noqa: E402
from report import find_sessions, session_is_live  # noqa: E402

import scarecrow.session as _scarecrow_session  # noqa: E402
from scarecrow.session import Session, audio_compaction  # noqa: E402
from scarecrow.session.audio_compaction import UNFINISHED_SUFFIXES  # noqa: E402
from tests._session_layout_support import make_recording, write_transcript  # noqa: E402

# ---------------------------------------------------------------------------
# INV-5 has ONE definition, in scarecrow.session — report.py (and
# cleanup.py) must re-export it, not carry a second, divergent copy. If this
# ever regresses to a local re-implementation, the TUI's interrupted-session
# scan and this script could disagree about what "live" means.
# ---------------------------------------------------------------------------


def test_report_session_is_live_is_the_canonical_implementation() -> None:
    assert session_is_live is _scarecrow_session.session_is_live


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SESSION_NAME = "2026-07-01_10-00-00"
_DATE_RANGE_START = date(2026, 7, 1)
_DATE_RANGE_END = date(2026, 7, 1)


def _make_session(recordings_dir: Path, name: str = _SESSION_NAME) -> Path:
    """Create a minimal session dir with a low-word-count transcript."""
    sess = recordings_dir / name
    sess.mkdir(parents=True)
    transcript = sess / "transcript.jsonl"
    transcript.write_text(
        json.dumps({"type": "session_start", "timestamp": "2026-07-01T10:00:00"})
        + "\n",
        encoding="utf-8",
    )
    return sess


def _write_active_marker(sess: Path, pid: int) -> None:
    marker = sess / ".active"
    marker.write_text(
        json.dumps({"pid": pid, "start": "2026-07-01T10:00:00"}),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# INV-5 GATE: live session is never returned by find_sessions
# ---------------------------------------------------------------------------


def test_live_session_never_discarded(tmp_path: Path) -> None:
    """INV-5 GATE: a session whose .active PID is this process must be invisible
    to find_sessions (and therefore to cleanup).
    """
    recordings_dir = tmp_path / "recordings"
    recordings_dir.mkdir()
    sess = _make_session(recordings_dir)

    # This process is definitely alive
    _write_active_marker(sess, os.getpid())

    assert session_is_live(sess) is True, (
        "session_is_live must return True when the marker PID is the live current process"  # noqa: E501
    )

    results = find_sessions(recordings_dir, _DATE_RANGE_START, _DATE_RANGE_END)
    assert sess not in results, "find_sessions must NOT include a live session (INV-5)"


def test_awaiting_decision_is_listed_but_never_moved(tmp_path: Path) -> None:
    recordings_dir = tmp_path / "recordings"
    recordings_dir.mkdir()
    sess = _make_session(recordings_dir)
    (sess / ".active").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "phase": "awaiting-decision",
                "start": "2026-07-01T10:00:00",
            }
        ),
        encoding="utf-8",
    )

    assert sess in find_sessions(recordings_dir, _DATE_RANGE_START, _DATE_RANGE_END)
    result = subprocess.run(
        [
            sys.executable,
            str(PROJECT_ROOT / "scripts" / "cleanup.py"),
            "--day",
            "2026-07-01",
            "--dry-run",
        ],
        env={**os.environ, "SCARECROW_DEFAULT_RECORDINGS_DIR": str(recordings_dir)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "decision pending (protected)" in result.stdout
    assert sess.exists()


def test_mutation_guard_rechecks_awaiting_decision_after_enumeration(
    tmp_path: Path,
) -> None:
    """A decision marker appearing after enumeration still blocks the move."""
    recordings_dir = tmp_path / "recordings"
    recordings_dir.mkdir()
    sess = _make_session(recordings_dir)
    checks = iter([False, True])

    with (
        patch.object(cleanup_script, "find_sessions", return_value=[sess]),
        patch.object(
            cleanup_script,
            "session_awaits_decision",
            side_effect=lambda _path: next(checks),
        ),
        patch.object(cleanup_script, "session_is_live", return_value=False),
        patch("builtins.input", return_value="y"),
        patch.object(sys, "argv", ["cleanup.py", "--day", "2026-07-01"]),
    ):
        assert cleanup_script.main() == 0

    assert sess.exists()
    assert not (recordings_dir / ".discarded" / sess.name).exists()


# ---------------------------------------------------------------------------
# INV-5 GATE: phase-1 finalize() must not release the marker while phase-2
# (compress/diarize/summarize) may still be running.
# ---------------------------------------------------------------------------


def test_finalize_alone_does_not_release_live_marker(tmp_path: Path) -> None:
    """A session whose phase-2 is still running must not be reclaimable.

    Regression for INV-5: ``session.finalize()`` (phase-1 / TUI shutdown)
    used to unlink the ``.active`` marker directly, so cleanup/report would
    treat the session as finished the instant the TUI exited — even though
    ``ScarecrowApp.post_exit_cleanup`` (phase-2: compress/diarize/summarize)
    could still be writing to the directory. The marker must now survive
    ``finalize()`` and only be released by ``release_active_marker()``, the
    single call ``post_exit_cleanup`` makes once phase-2 actually finishes.
    """
    recordings_dir = tmp_path / "recordings"
    recordings_dir.mkdir()
    session = Session(base_dir=recordings_dir)
    sess = session.session_dir

    session.finalize()  # phase-1 / TUI shutdown completes

    assert session_is_live(sess) is True, (
        "session must still read as live after phase-1 finalize() — phase-2 "
        "may still be running against this directory (INV-5)"
    )
    results = find_sessions(recordings_dir, date.today(), date.today())
    assert sess not in results, (
        "find_sessions must not reclaim a session whose phase-2 is still running"
    )

    session.release_active_marker()  # phase-2 (post_exit_cleanup) completes

    assert session_is_live(sess) is False, (
        "marker must be released once phase-2 actually completes"
    )
    results = find_sessions(recordings_dir, date.today(), date.today())
    assert sess in results, (
        "find_sessions must reclaim the session once phase-2 has released the marker"
    )


# ---------------------------------------------------------------------------
# Dead-PID marker leaves the session cleanable
# ---------------------------------------------------------------------------


def test_dead_pid_session_is_cleanable(tmp_path: Path) -> None:
    """A .active marker whose PID has exited must not protect the session."""
    recordings_dir = tmp_path / "recordings"
    recordings_dir.mkdir()
    sess = _make_session(recordings_dir)

    # Spawn a trivial process and wait for it to exit — its PID is now dead
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    dead_pid = p.pid

    _write_active_marker(sess, dead_pid)

    assert session_is_live(sess) is False, (
        "session_is_live must return False for a dead PID"
    )

    results = find_sessions(recordings_dir, _DATE_RANGE_START, _DATE_RANGE_END)
    assert sess in results, (
        "find_sessions must include a session with a stale (dead-PID) marker"
    )


# ---------------------------------------------------------------------------
# Missing marker leaves the session cleanable
# ---------------------------------------------------------------------------


def test_no_marker_session_is_cleanable(tmp_path: Path) -> None:
    """A session dir with a transcript but no .active marker is cleanable."""
    recordings_dir = tmp_path / "recordings"
    recordings_dir.mkdir()
    sess = _make_session(recordings_dir)

    # No marker written
    assert not (sess / ".active").exists()

    assert session_is_live(sess) is False, (
        "session_is_live must return False when no .active marker is present"
    )

    results = find_sessions(recordings_dir, _DATE_RANGE_START, _DATE_RANGE_END)
    assert sess in results, (
        "find_sessions must include a session with no .active marker"
    )


def test_archived_task_and_corrupt_sidecar_are_protected(tmp_path: Path) -> None:
    from scarecrow.recording_document_store import RecordingDocumentStore

    session = _make_session(tmp_path)
    store = RecordingDocumentStore(tmp_path)
    doc = store.load_document(session.name)
    store.apply_edits(
        session.name,
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="test-task",
        edits=[
            {
                "entry_id": "archived-task",
                "entry_type": "note",
                "text": "Follow up",
                "tag": "TASK",
            }
        ],
    )
    assert cleanup_script.cleanup_protection(session, force=False) == "archived Tasks"
    assert cleanup_script.cleanup_protection(session, force=True) is None
    (session / "recording_document.json").write_text("broken", encoding="utf-8")
    assert (
        cleanup_script.cleanup_protection(session, force=False)
        == "unreadable correction sidecar"
    )
    assert (
        cleanup_script.cleanup_protection(session, force=True)
        == "unreadable correction sidecar"
    )


def test_task_added_during_confirmation_blocks_move(tmp_path: Path) -> None:
    from scarecrow import config as cfg
    from scarecrow.recording_document_store import RecordingDocumentStore

    session = _make_session(tmp_path)
    store = RecordingDocumentStore(tmp_path)

    def confirm(_prompt: str) -> str:
        doc = store.load_document(session.name)
        store.apply_edits(
            session.name,
            expected_revision=doc.revision,
            expected_source_sha256=doc.source_sha256,
            mutation_id="confirmation-task",
            edits=[
                {
                    "entry_id": "late-task",
                    "entry_type": "note",
                    "text": "Keep",
                    "tag": "TASK",
                }
            ],
        )
        return "y"

    with (
        patch.object(cfg.config, "DEFAULT_RECORDINGS_DIR", tmp_path),
        patch.object(cleanup_script, "find_sessions", return_value=[session]),
        patch("builtins.input", side_effect=confirm),
        patch.object(sys, "argv", ["cleanup.py", "--all"]),
    ):
        assert cleanup_script.main() == 0
    assert session.exists()
    assert not (tmp_path / ".discarded" / session.name).exists()


def test_absent_transcript_has_no_archive_evidence_but_main_skips_it(
    tmp_path, monkeypatch
):
    from report import read_session_meta

    from scarecrow import config as cfg

    session = _make_session(tmp_path)
    (session / "transcript.jsonl").unlink()
    assert read_session_meta(session) is None
    monkeypatch.setattr(cfg.config, "DEFAULT_RECORDINGS_DIR", tmp_path)
    for force in (False, True):
        assert cleanup_script.cleanup_protection(session, force=force) is None
        monkeypatch.setattr(
            sys, "argv", ["cleanup.py", "--all"] + (["--force"] if force else [])
        )
        assert cleanup_script.main() == 0
        assert session.exists()
    (session / "recording_document.json").write_text(
        json.dumps(
            {
                "version": 1,
                "session_id": session.name,
                "source_sha256": "0" * 64,
                "revision": 0,
                "corrections": {},
                "history": [],
                "receipts": [],
            }
        )
    )
    for force in (False, True):
        assert (
            cleanup_script.cleanup_protection(session, force=force)
            == "unreadable archived notes"
        )


def test_normal_candidate_moves_with_and_without_force(tmp_path, monkeypatch):
    from scarecrow import config as cfg

    for force in (False, True):
        root = tmp_path / str(force)
        session = _make_session(root)
        monkeypatch.setattr(cfg.config, "DEFAULT_RECORDINGS_DIR", root)
        monkeypatch.setattr("builtins.input", lambda _: "y")
        monkeypatch.setattr(
            sys, "argv", ["cleanup.py", "--all"] + (["--force"] if force else [])
        )
        assert cleanup_script.main() == 0
        assert not session.exists()
        assert (root / ".discarded" / session.name).is_dir()


def test_unreadable_transcript_evidence_stays_protected_even_force(
    tmp_path, monkeypatch
):
    session = _make_session(tmp_path)
    transcript = session / "transcript.jsonl"
    transcript.unlink()
    transcript.symlink_to(session / "missing")
    for force in (False, True):
        assert (
            cleanup_script.cleanup_protection(session, force=force)
            == "unreadable archived notes"
        )
    transcript.unlink()
    transcript.mkdir()
    assert (
        cleanup_script.cleanup_protection(session, force=True)
        == "unreadable archived notes"
    )
    transcript.rmdir()
    transcript.write_text("{}\n")
    original = os.open

    def inaccessible(path, flags, *args, **kwargs):
        if Path(path) == transcript:
            raise PermissionError("synthetic permission denial")
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(cleanup_script.os, "open", inaccessible)
    for force in (False, True):
        assert (
            cleanup_script.cleanup_protection(session, force=force)
            == "unreadable archived notes"
        )


# ---------------------------------------------------------------------------
# AUDIT-20261018-DATA-SAFETY: summary versions, human edits, phone imports and
# the fenced move.
# ---------------------------------------------------------------------------

_ACTION_SUMMARY = "## Summary\n\nShort.\n\n## Action Items\n\n- [ ] Send the deck\n"


def _publish_version(session: Path, name: str, text: str) -> Path:
    bundle = session / "summary_versions" / name
    bundle.mkdir(parents=True)
    (bundle / "summary.md").write_text(text, encoding="utf-8")
    return bundle


def test_action_items_only_in_summary_versions_are_protected(tmp_path: Path) -> None:
    session = _make_session(tmp_path)
    assert not cleanup_script.has_any_summary(session)
    _publish_version(session, ".staging-1", _ACTION_SUMMARY)  # unpublished
    assert cleanup_script.cleanup_protection(session, force=False) is None
    assert not cleanup_script.has_any_summary(session)
    _publish_version(session, "v1", "## Summary\n\nNothing to do.\n")
    assert cleanup_script.has_any_summary(session)
    assert cleanup_script.cleanup_protection(session, force=False) is None
    _publish_version(session, "v2", _ACTION_SUMMARY)
    assert cleanup_script.cleanup_protection(session, force=False) == "action items"
    assert cleanup_script.cleanup_protection(session, force=True) is None


def test_unreadable_summary_version_stays_protected_even_force(tmp_path: Path) -> None:
    session = _make_session(tmp_path)
    elsewhere = _publish_version(tmp_path / "other", "v1", _ACTION_SUMMARY)
    (session / "summary_versions").mkdir()
    (session / "summary_versions" / "v1").symlink_to(elsewhere)
    for force in (False, True):
        assert (
            cleanup_script.cleanup_protection(session, force=force)
            == "unreadable summary versions"
        )


def test_no_summary_mode_counts_summary_versions(tmp_path, monkeypatch) -> None:
    from scarecrow import config as cfg

    session = _make_session(tmp_path)
    (session / "transcript.jsonl").write_text(
        json.dumps({"type": "session_start", "timestamp": "2026-07-01T10:00:00"})
        + "\n"
        + json.dumps({"type": "session_metrics", "word_count": 400})
        + "\n",
        encoding="utf-8",
    )
    _publish_version(session, "v1", "## Summary\n\nDone.\n")
    monkeypatch.setattr(cfg.config, "DEFAULT_RECORDINGS_DIR", tmp_path)
    monkeypatch.setattr("builtins.input", lambda _: "y")
    monkeypatch.setattr(sys, "argv", ["cleanup.py", "--all", "--no-summary"])
    assert cleanup_script.main() == 0
    assert session.exists()


def test_human_transcript_edit_is_protected_unless_forced(tmp_path: Path) -> None:
    from scarecrow.recording_document_store import RecordingDocumentStore

    session = _make_session(tmp_path)
    store = RecordingDocumentStore(tmp_path)
    doc = store.load_document(session.name)
    store.apply_edits(
        session.name,
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="owner-note",
        edits=[
            {
                "entry_id": "owner-note",
                "entry_type": "note",
                "text": "Context the owner typed",
            }
        ],
    )
    assert cleanup_script.cleanup_protection(session, force=False) == "human edits"
    assert cleanup_script.cleanup_protection(session, force=True) is None


def test_phone_import_is_protected_even_force(tmp_path: Path) -> None:
    for name in ("phone_import.json", "iphone_events.jsonl"):
        session = _make_session(tmp_path, f"2026-07-01_10-00-0{len(name) % 10}")
        (session / name).write_text("{}\n", encoding="utf-8")
        for force in (False, True):
            assert cleanup_script.cleanup_protection(session, force=force) == (
                "phone import (use Scarecrow's Trash)"
            )


def test_discard_respects_app_fence_document_lock_and_existing_target(
    tmp_path: Path,
) -> None:
    import fcntl

    from scarecrow.recording_document import RECORDING_DOCUMENT_LOCK_FILENAME
    from scarecrow.session.rename_handoff import RecordingFence

    session = _make_session(tmp_path)
    (tmp_path / ".discarded").mkdir()

    # An app reader permit blocks the exclusive drain.
    permit = RecordingFence(tmp_path).acquire(session.name)
    try:
        reason = cleanup_script.discard_session(tmp_path, session, force=False)
    finally:
        permit.release()
    assert reason is not None and "in use" in reason
    assert session.is_dir()

    # A held document-store lock blocks the move.
    fd = os.open(session / RECORDING_DOCUMENT_LOCK_FILENAME, os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert cleanup_script.discard_session(tmp_path, session, force=False) == (
            "recording is in use"
        )
    finally:
        os.close(fd)
    assert session.is_dir()

    # An existing discarded copy is never nested into or replaced.
    (tmp_path / ".discarded" / session.name).mkdir()
    assert cleanup_script.discard_session(tmp_path, session, force=False) == (
        "already present in .discarded/"
    )
    assert session.is_dir()
    assert not (tmp_path / ".discarded" / session.name / session.name).exists()
    (tmp_path / ".discarded" / session.name).rmdir()

    assert cleanup_script.discard_session(tmp_path, session, force=False) is None
    assert not session.exists()
    assert (tmp_path / ".discarded" / session.name / "transcript.jsonl").exists()


def test_discard_refuses_a_trash_quarantined_recording(tmp_path: Path) -> None:
    from scarecrow.session.rename_handoff import RecordingFence

    session = _make_session(tmp_path)
    (tmp_path / ".discarded").mkdir()
    fence = RecordingFence(tmp_path)
    with fence.transaction():
        fence.write({"schema": 1, "address": session.name, "state": "preparing"})
    reason = cleanup_script.discard_session(tmp_path, session, force=True)
    assert reason is not None and "quarantined" in reason
    assert session.is_dir()


def _short_cleanup_recording(root: Path, layout: str) -> Path:
    if layout == "flat":
        return _make_session(root)
    session = make_recording(root, layout, _SESSION_NAME)
    write_transcript(session)
    return session


@pytest.mark.parametrize("suffix", UNFINISHED_SUFFIXES)
@pytest.mark.parametrize(
    ("layout", "leaf"),
    [
        pytest.param("flat", "audio.wav", id="flat-root-audio"),
        pytest.param("hidden", "audio.wav", id="hidden-root-audio"),
        pytest.param(
            "hidden", ".scarecrow/archive_turn_spans.jsonl", id="hidden-nested-archive"
        ),
    ],
)
@pytest.mark.parametrize("force", [False, True], ids=["normal", "forced"])
def test_discard_refuses_staging_files(
    tmp_path: Path, suffix: str, layout: str, leaf: str, force: bool
) -> None:
    session = _short_cleanup_recording(tmp_path, layout)
    discarded = tmp_path / ".discarded"
    discarded.mkdir()
    staging = session / f"{leaf}{suffix}"
    staging.write_bytes(b"unfinished")

    protection = cleanup_script.cleanup_protection(session, force=True)
    reason = cleanup_script.discard_session(tmp_path, session, force=force)

    assert reason is not None and "staging files present" in reason
    assert protection is not None and "staging files present" in protection
    assert protection in reason
    assert session.is_dir()
    assert staging.is_file()
    assert not (discarded / session.name).exists()


@pytest.mark.parametrize("suffix", UNFINISHED_SUFFIXES)
@pytest.mark.parametrize(
    ("layout", "leaf"),
    [
        pytest.param("flat", "audio.wav", id="flat-root"),
        pytest.param("hidden", "audio.wav", id="hidden-root"),
        pytest.param(
            "hidden", ".scarecrow/archive_turn_spans.jsonl", id="hidden-nested"
        ),
    ],
)
def test_unfinished_file_at_either_level_refuses_cleanup_compression_and_migration(
    tmp_path: Path, suffix: str, layout: str, leaf: str
) -> None:
    session = make_recording(tmp_path, layout, "rec")
    write_transcript(session)
    (session / "audio.wav").write_bytes(
        b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00"
        b"\x80>\x00\x00\x00}\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
    )
    staging = session / f"{leaf}{suffix}"
    staging.parent.mkdir(parents=True, exist_ok=True)
    staging.write_bytes(b"unfinished")

    # 1. Cleanup refuses / skips
    protection = cleanup_script.cleanup_protection(session, force=True)
    assert protection is not None and "staging files present" in protection
    discarded = tmp_path / ".discarded"
    discarded.mkdir()
    reason = cleanup_script.discard_session(tmp_path, session, force=True)
    assert reason is not None and "staging files present" in reason
    assert not (discarded / session.name).exists()

    # 2. Compression refuses / skips
    assert audio_compaction._session_eligibility(session) == "unfinished audio marker"
    result = audio_compaction.compact_recording(session)
    assert result.skipped == {"audio": "unfinished audio marker"}

    # 3. Folder mover refuses
    target_dir = "hidden" if layout == "flat" else "flat"
    with pytest.raises(RefusedError, match="unfinished file present"):
        inspect_recording(session, target_dir, root=tmp_path)


@pytest.mark.parametrize("layout", ["flat", "hidden"])
def test_discard_moves_short_recording_without_staging_files(
    tmp_path: Path, layout: str
) -> None:
    session = _short_cleanup_recording(tmp_path, layout)
    discarded = tmp_path / ".discarded"
    discarded.mkdir()

    assert cleanup_script.discard_session(tmp_path, session, force=False) is None
    assert not session.exists()
    assert (discarded / session.name / "transcript.jsonl").is_file()
