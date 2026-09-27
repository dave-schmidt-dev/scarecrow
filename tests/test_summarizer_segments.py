"""
Multi-segment summarization (mocked), per-segment synthesis, _fmt_duration, and multi-
segment HTML rendering.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from unittest.mock import MagicMock, patch

from scarecrow.summarizer import (
    _fmt_duration,
    summarize_session_segments,
)
from tests._summarizer_support import _write_transcript

# ---------------------------------------------------------------------------
# Multi-segment summarization (mocked)
# ---------------------------------------------------------------------------


def test_summarize_session_segments_single_delegates(tmp_path: Path) -> None:
    """n_segments=1 delegates to summarize_session, threading model/output_name
    through so a caller passing them for n_segments=1 doesn't silently lose
    them (the same split-brain filename bug this delegation must avoid)."""
    mock_ss = MagicMock(return_value=tmp_path / "summary.md")
    with patch("scarecrow.summarizer.summarize_session", mock_ss):
        result = summarize_session_segments(tmp_path, 1)

    mock_ss.assert_called_once_with(
        tmp_path,
        obsidian_dir=None,
        model=None,
        output_name="summary.md",
        backend=None,
        progress_callback=None,
    )
    assert result == tmp_path / "summary.md"


def test_summarize_session_segments_multi(tmp_path: Path) -> None:
    """Multi-segment produces per-segment files and a synthesized overall summary."""
    events = [
        {"type": "transcript", "text": "Segment one content."},
        {"type": "segment_boundary", "segment": 1, "elapsed": 3600},
        {"type": "transcript", "text": "Segment two content."},
    ]
    _write_transcript(tmp_path, events)

    fake_gguf_dir = tmp_path / "models--test--model-GGUF"
    fake_gguf_dir.mkdir(parents=True)
    fake_gguf = fake_gguf_dir / "snapshots" / "abc" / "model.gguf"
    fake_gguf.parent.mkdir(parents=True)
    fake_gguf.touch()

    call_count = 0

    def mock_generate(gguf, sp, uc, ctx, *, llm=None):
        nonlocal call_count
        call_count += 1
        if call_count <= 2:
            return f"## Summary\nSegment {call_count} summary", 200
        # Synthesis pass
        return "## Summary\nOverall synthesized summary", 200

    with (
        patch(
            "scarecrow.summarizer.gguf_discovery._discover_gguf", return_value=fake_gguf
        ),
        patch("scarecrow.summarizer.backends._generate", side_effect=mock_generate),
        patch("scarecrow.summarizer.backends._load_model", return_value=MagicMock()),
    ):
        result = summarize_session_segments(tmp_path, 2, backend="gguf")

    assert result is not None
    assert result.name == "summary.md"
    content = result.read_text(encoding="utf-8")
    # Overall summary is synthesized, not concatenated segment headers
    assert "Overall synthesized summary" in content
    assert "segments synthesized" in content
    # Per-segment files should exist
    assert (tmp_path / "summary_seg1.md").exists()
    assert (tmp_path / "summary_seg2.md").exists()
    # Synthesis required 3 generate calls (2 segments + 1 synthesis)
    assert call_count == 3


def test_summarize_session_segments_injects_permanent_context_into_synthesis(
    tmp_path: Path, monkeypatch
) -> None:
    """Synthesis pass system prompt must include the permanent-context block."""
    permanent_file = tmp_path / "permanent-context.md"
    permanent_file.write_text("PERMANENT_SYNTH_MARKER", encoding="utf-8")
    monkeypatch.setattr(
        "scarecrow.summarizer.prompts._permanent_context_path", lambda: permanent_file
    )

    events = [
        {"type": "transcript", "text": "Segment one content."},
        {"type": "segment_boundary", "segment": 1, "elapsed": 3600},
        {"type": "transcript", "text": "Segment two content."},
    ]
    _write_transcript(tmp_path, events)

    captured_system_prompts: list[str] = []

    class _FakeBackend:
        name = "fake-model"
        footer_info = "ctx 4096"

        def load(self) -> None:
            return None

        def generate(self, system_prompt: str, user_content: str) -> tuple[str, int]:
            captured_system_prompts.append(system_prompt)
            if "Segment 1" in user_content:
                return "## Summary\nOverall synthesized summary", 300
            return "## Summary\nPer-segment summary", 200

        def close(self) -> None:
            return None

    with patch("scarecrow.summarizer._create_backend", return_value=_FakeBackend()):
        result = summarize_session_segments(tmp_path, 2, backend="gguf")

    assert result is not None
    # 2 segments + 1 synthesis = 3 generate calls
    assert len(captured_system_prompts) == 3
    # All three system prompts (segments via _build_prompt + synthesis directly)
    # must carry the permanent context block.
    assert all("PERMANENT_SYNTH_MARKER" in prompt for prompt in captured_system_prompts)


# ---------------------------------------------------------------------------
# _fmt_duration
# ---------------------------------------------------------------------------


def test_fmt_duration_zero() -> None:
    assert _fmt_duration(0) == "0s"


def test_fmt_duration_sub_minute() -> None:
    assert _fmt_duration(45) == "45s"


def test_fmt_duration_exactly_one_minute() -> None:
    assert _fmt_duration(60) == "1 min"


def test_fmt_duration_minutes() -> None:
    assert _fmt_duration(2520) == "42 min"


def test_fmt_duration_hours() -> None:
    assert _fmt_duration(3900) == "1h 5m"


def test_fmt_duration_exactly_one_hour() -> None:
    assert _fmt_duration(3600) == "1h 0m"


# ---------------------------------------------------------------------------
# Multi-segment HTML: labeled events reach the renderer
# ---------------------------------------------------------------------------


def test_summarize_session_segments_html_carries_data_speaker(
    tmp_path: Path,
) -> None:
    """summary.html for a multi-segment session must carry per-speaker
    data-speaker attributes on transcript lines.

    Before the fix, _render_html_report was handed the original unlabeled
    `events` list (speaker fields absent), so every transcript line rendered
    without a data-speaker attribute and the participant-chip filter hid every
    line.  After the fix the labeled_events list (with speaker fields from
    per-segment sidecars) is passed instead.
    """
    # Segment 1: elapsed 0-10 s; segment 2: elapsed 3610 s
    events = [
        {"type": "transcript", "elapsed": 5, "text": "Seg1 speech.", "source": "sys"},
        {"type": "segment_boundary", "segment": 1, "elapsed": 3600},
        {
            "type": "transcript",
            "elapsed": 3610,
            "text": "Seg2 speech.",
            "source": "sys",
        },
    ]
    _write_transcript(tmp_path, events)

    # Diarization sidecar for segment 1 (diarization_sys.json)
    sidecar_seg1 = {
        "version": 1,
        "channel": "sys",
        "segment": 1,
        "model": "test",
        "speaker_names": ["Alice"],
        "mic_speaker": None,
        "segment_elapsed_offset": 0,
        "segments": [{"start": 0.0, "end": 30.0, "speaker": "SPEAKER_00"}],
    }
    (tmp_path / "diarization_sys.json").write_text(
        json.dumps(sidecar_seg1), encoding="utf-8"
    )

    # Diarization sidecar for segment 2 (diarization_sys_seg2.json)
    sidecar_seg2 = {
        "version": 1,
        "channel": "sys",
        "segment": 2,
        "model": "test",
        "speaker_names": ["Bob"],
        "mic_speaker": None,
        "segment_elapsed_offset": 3600,
        "segments": [{"start": 0.0, "end": 30.0, "speaker": "SPEAKER_00"}],
    }
    (tmp_path / "diarization_sys_seg2.json").write_text(
        json.dumps(sidecar_seg2), encoding="utf-8"
    )

    # Per-segment provenance so segment >1 resolves names correctly.
    (tmp_path / "speakers_segments.json").write_text(
        json.dumps(
            {
                "version": 1,
                "segments": {
                    "1": {"SPEAKER_00": "Alice"},
                    "2": {"SPEAKER_00": "Bob"},
                },
            }
        ),
        encoding="utf-8",
    )

    class _FakeBackend:
        name = "fake-model"
        footer_info = "ctx 4096"

        def load(self) -> None:
            return None

        def generate(self, system_prompt: str, user_content: str) -> tuple[str, int]:
            return ("## Summary\nFake summary.", 100)

        def close(self) -> None:
            return None

    with patch("scarecrow.summarizer._create_backend", return_value=_FakeBackend()):
        result = summarize_session_segments(tmp_path, 2)

    assert result is not None

    html_path = tmp_path / "summary.html"
    assert html_path.exists(), "summary.html must be written"
    html_content = html_path.read_text(encoding="utf-8")

    # Both transcript lines must carry a data-speaker attribute.
    # Before the fix, neither did — speaker fields were absent from the events
    # list passed to the renderer.
    assert 'data-speaker="Alice"' in html_content, (
        'Seg1 transcript line missing data-speaker="Alice"'
    )
    assert 'data-speaker="Bob"' in html_content, (
        'Seg2 transcript line missing data-speaker="Bob"'
    )


def test_sync_to_obsidian_leaves_session_storage_and_dest_owner_only(
    tmp_path: Path,
) -> None:
    """Obsidian copies must not loosen protected session storage, and the
    destination file must be owner-only (0o600)."""
    from scarecrow.summarizer import _sync_to_obsidian

    session_dir = tmp_path / "2026-08-23_10-00-00"
    session_dir.mkdir()
    os.chmod(session_dir, 0o700)
    summary_path = session_dir / "summary.md"
    summary_path.write_text("# Session\n", encoding="utf-8")
    os.chmod(summary_path, 0o600)

    vault = tmp_path / "vault"
    vault.mkdir()

    _sync_to_obsidian(summary_path, session_dir.name, vault)

    dest = vault / f"{session_dir.name}.md"
    assert dest.exists()
    assert dest.read_text(encoding="utf-8") == "# Session\n"
    assert stat.S_IMODE(summary_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(session_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600


def test_sync_to_obsidian_does_not_rechmod_session_storage(tmp_path: Path) -> None:
    """Only the egress copy is tightened; source ownership stays unchanged."""
    from scarecrow.summarizer import _sync_to_obsidian

    session_dir = tmp_path / "session"
    session_dir.mkdir()
    source = session_dir / "summary.md"
    source.write_text("x\n", encoding="utf-8")
    os.chmod(source, 0o644)
    vault = tmp_path / "vault"
    vault.mkdir()
    _sync_to_obsidian(source, "session", vault)
    assert stat.S_IMODE(source.stat().st_mode) == 0o644
    assert stat.S_IMODE((vault / "session.md").stat().st_mode) == 0o600


def test_empty_task_and_context_annotations_task_review_and_snapshot_behavior(
    tmp_path: Path,
) -> None:
    """Task review and live annotation snapshot behavior for empty TASK/CONTEXT."""
    from scarecrow.annotations import active_annotations
    from scarecrow.capture_executor import _annotation_snapshot_item
    from scarecrow.task_review import _extract_explicit_task_notes

    transcript_file = tmp_path / "transcript.jsonl"
    events = [
        {
            "type": "note",
            "tag": "TASK",
            "text": "",
            "annotation_id": "task-empty-1",
            "elapsed": 10,
            "source": "tui",
        },
        {
            "type": "note",
            "tag": "CONTEXT",
            "text": "",
            "annotation_id": "ctx-empty-1",
            "elapsed": 20,
            "source": "tui",
        },
        {
            "type": "note",
            "tag": "NOTE",
            "text": "",
            "annotation_id": "note-empty-1",
            "elapsed": 30,
            "source": "tui",
        },
        {
            "type": "note",
            "tag": "TASK",
            "text": "Review architecture doc",
            "annotation_id": "task-valid-2",
            "elapsed": 40,
            "source": "tui",
        },
        {
            "type": "annotation_update",
            "annotation_id": "task-valid-2",
            "operation_id": "op-empty-update",
            "text": "",
            "source": "tui",
        },
    ]
    with transcript_file.open("w", encoding="utf-8") as f:
        for ev in events:
            f.write(json.dumps(ev) + "\n")

    # 1. Task review extraction: empty-text tasks have no action item text,
    # so only non-empty tasks are returned; empty update did not erase valid task.
    reviewed_tasks = _extract_explicit_task_notes(tmp_path)
    assert len(reviewed_tasks) == 1
    assert reviewed_tasks[0]["text"] == "Review architecture doc"

    # 2. Live annotation snapshot: active_annotations retains empty TASK and CONTEXT,
    # drops empty NOTE, and ignores empty update.
    active = active_annotations(events)
    snapshot_items = [
        _annotation_snapshot_item(note) for note in active if note.get("annotation_id")
    ]
    assert len(snapshot_items) == 3

    by_id = {item["annotation_id"]: item for item in snapshot_items}
    assert by_id["task-empty-1"]["command"] == "task"
    assert by_id["task-empty-1"]["text"] == ""
    assert by_id["ctx-empty-1"]["command"] == "context"
    assert by_id["ctx-empty-1"]["text"] == ""
    assert by_id["task-valid-2"]["command"] == "task"
    assert by_id["task-valid-2"]["text"] == "Review architecture doc"
    assert "note-empty-1" not in by_id
