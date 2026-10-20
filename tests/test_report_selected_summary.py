"""The daily/weekly report reads the selected summary version (round-2 audit C6)."""

from __future__ import annotations

import json
import os
import sys
from datetime import date, datetime
from pathlib import Path

from scarecrow.report_summary_source import selected_summary_path
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from tests.test_recording_effective_snapshot import save, seal, seed
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from report import (
    extract_action_items,
    extract_session_brief,
    format_report,
    read_session_meta,
)

BUNDLE_SUMMARY = (
    "## Summary\n\nThe bundle brief sentence. A second sentence.\n\n"
    "## Key Points\n- one\n\n"
    "## Action Items\n- [ ] (Ana) Send the bundle task\n"
)


def _selected_session(tmp_path):
    store, session, job = synthetic(tmp_path)
    with (session / "transcript.jsonl").open("a") as fh:
        start = {"type": "session_start", "timestamp": "2026-10-12T10:00:00"}
        fh.write(json.dumps(start) + "\n")
    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="v1", context_budget=4096
    )
    outcome = generate_summary_version(
        store,
        admission,
        owner=ExistingOwner(FakeCompletion(outputs=[BUNDLE_SUMMARY])),
        select=True,
        pdf_adapter=fake_pdf,
    )
    assert outcome.selection == "selected"
    return session


def test_selected_version_feeds_report_tasks_and_brief(tmp_path):
    session = _selected_session(tmp_path)
    path = selected_summary_path(session)
    assert path == session / "summary_versions" / "v1" / "summary.md"
    meta = read_session_meta(session)
    assert meta is not None and meta["summary_md"] == path
    assert extract_action_items(meta["summary_md"]) == ["(Ana) Send the bundle task"]
    assert extract_session_brief(meta["summary_md"]).startswith("The bundle brief")
    # The legacy root file has no tasks, so the report used to show none.
    assert extract_action_items(session / "summary.md") == []


def test_legacy_session_reads_root_summary(tmp_path):
    session = tmp_path / "2026-10-12_10-00-00_legacy"
    session.mkdir()
    (session / "transcript.jsonl").write_text(
        json.dumps({"type": "transcript", "text": "hello"}) + "\n"
    )
    (session / "summary.md").write_text("## Action Items\n- [ ] Legacy task\n")
    path = selected_summary_path(session)
    assert path == session / "summary.md"
    assert extract_action_items(path) == ["Legacy task"]


def test_tampered_selected_bundle_is_skipped_without_legacy_fallback(tmp_path):
    session = _selected_session(tmp_path)
    bundle_summary = session / "summary_versions" / "v1" / "summary.md"
    os.chmod(bundle_summary, 0o600)
    bundle_summary.write_text("## Action Items\n- [ ] Forged task\n")
    assert selected_summary_path(session) is None
    meta = read_session_meta(session)
    assert meta is not None and meta["summary_md"] is None
    assert extract_action_items(meta["summary_md"]) == []
    assert extract_session_brief(meta["summary_md"]) == ""


def _report_tasks(session):
    meta = {
        "dir": session,
        "summary_md": selected_summary_path(session),
        "start_dt": datetime(2026, 10, 12, 10, 0, 0),
        "elapsed_seconds": 1800,
        "word_count": 3000,
        "slug": "synthetic",
    }
    content = format_report({date(2026, 10, 12): [meta]}, "test", is_daily=True)
    section = content.split("## Action Items\n\n", 1)[1]
    return [line for line in section.splitlines() if line.startswith("- [")]


def test_report_shows_rows_edited_tasks_with_owner_and_done(tmp_path):
    """Task rows: the parent task removed, owners kept, a done row and an added row."""
    store, session = seed(tmp_path)
    save(
        store,
        kind="tasks",
        payload={"tasks": ["(Ana) Send the deck", "Book the room"], "done": [0]},
    )
    seal(store)
    assert _report_tasks(session) == [
        "- [x] (Ana) Send the deck",
        "- [ ] Book the room",
    ]
