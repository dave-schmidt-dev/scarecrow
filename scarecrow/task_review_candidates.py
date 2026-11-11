"""Task review receipts and legacy candidate extraction."""

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from scarecrow.annotations import project_annotations
from scarecrow.atomic_io import atomic_write_text
from scarecrow.session_layout import TASK_REVIEW

TASK_REVIEW_FILENAME = TASK_REVIEW.name
_TASK_TAG_RE = re.compile(r"\s*\[TASK\]\s*$", re.IGNORECASE)


def _strip_task_tag(text: str) -> str:
    """Drop a trailing literal ``[TASK]`` tag the capture layer may leave behind."""
    return _TASK_TAG_RE.sub("", text).strip()


def task_review_path(session_dir: Path) -> Path:
    """Return the persisted task review path for a session."""
    return TASK_REVIEW.at(session_dir)


def load_task_review(session_dir: Path) -> dict[str, Any] | None:
    """Load a persisted task review if present."""
    path = task_review_path(session_dir)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def load_reviewed_tasks(session_dir: Path) -> list[str] | None:
    """Return reviewed task texts, or None if no review exists."""
    if (session_dir / "transcript.jsonl").exists():
        from scarecrow.recording_document_store import RecordingDocumentStore
        from scarecrow.recording_effective_snapshot import action_items
        from scarecrow.summarizer.versions import read_summary_version

        store = RecordingDocumentStore(session_dir.parent)
        doc = store.load_document(session_dir.name)
        selected = doc.summary_selection.get("version_id")
        if (
            selected
            and read_summary_version(session_dir, selected).manifest.get("origin")
            == "human"
        ):
            return action_items(
                store.snapshot_for_job(session_dir.name, doc.revision)["summary_text"]
            )
    review = load_task_review(session_dir)
    if review is None or review.get("review_timed_out") is True:
        return None
    tasks = review.get("tasks", [])
    return [
        task.get("text", "").strip() for task in tasks if task.get("text", "").strip()
    ]


def save_task_review(session_dir: Path, tasks: list[dict[str, Any]]) -> Path:
    """Persist reviewed tasks for reuse by later reprocess runs."""
    payload = {
        "reviewed_at": datetime.now().isoformat(timespec="seconds"),
        "tasks": tasks,
    }
    path = task_review_path(session_dir)
    atomic_write_text(path, json.dumps(payload, indent=2) + "\n")
    return path


def collect_task_candidates(
    session_dir: Path, summary_path: Path, *, explicit: bool = True
) -> list[dict[str, Any]]:
    """Return merged task candidates from explicit notes and summary output.

    ``explicit=False`` returns the summary's generated action items only.
    """
    merged: dict[str, dict[str, Any]] = {}

    for item in _extract_explicit_task_notes(session_dir) if explicit else ():
        normalized = item["normalized"]
        if not normalized:
            continue
        merged[normalized] = {
            "text": item["text"],
            "normalized": normalized,
            "sources": ["explicit"],
        }

    for item in _extract_action_item_details(summary_path):
        normalized = item["normalized"]
        if not normalized:
            continue
        entry = merged.setdefault(
            normalized,
            {
                "text": item["text"],
                "normalized": normalized,
                "sources": [],
            },
        )
        if "generated" not in entry["sources"]:
            entry["sources"].append("generated")
        if not entry["text"].strip():
            entry["text"] = item["text"]

    return list(merged.values())


def _normalize_action_item(text: str) -> str:
    normalized = text.casefold().strip()
    normalized = re.sub(r"^[\-\*\d\.\)\s]+", "", normalized)
    normalized = re.sub(r"[^\w\s]", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip()


def _extract_action_item_details(summary_md: Path) -> list[dict[str, str]]:
    if not summary_md.exists():
        return []
    try:
        text = summary_md.read_text(encoding="utf-8")
    except OSError:
        return []

    items: list[dict[str, str]] = []
    for match in re.finditer(
        r"^## Action Items\n(.*?)(?=^##|\Z)", text, re.M | re.DOTALL
    ):
        for line in match.group(1).splitlines():
            stripped = line.strip()
            if not stripped.startswith("- ["):
                continue
            item_text = _strip_task_tag(re.sub(r"^- \[[ xX]\]\s*", "", stripped))
            items.append(
                {
                    "text": item_text,
                    "normalized": _normalize_action_item(item_text),
                }
            )
    return items


def _extract_explicit_task_notes(session_dir: Path) -> list[dict[str, str]]:
    transcript = session_dir / "transcript.jsonl"
    if not transcript.exists():
        return []

    events: list[dict] = []
    try:
        with transcript.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                events.append(event)
    except OSError:
        return []

    items: list[dict[str, str]] = []
    for event in project_annotations(events):
        if event.get("type") != "note":
            continue
        if event.get("tag", "").upper() != "TASK":
            continue
        text = _strip_task_tag(event.get("text", ""))
        if not text:
            continue
        items.append({"text": text, "normalized": _normalize_action_item(text)})
    return items


def rewrite_summary_action_items(
    summary_path: Path, tasks: list[str], *, done=None
) -> None:
    """Replace the Action Items section in summary.md with reviewed tasks."""
    try:
        text = summary_path.read_text(encoding="utf-8")
    except OSError:
        return
    atomic_write_text(summary_path, reviewed_tasks_text(text, tasks, done=done))


def reviewed_tasks_text(
    text: str, tasks: list[str], done: list[int] | None = None
) -> str:
    """Build reviewed action items without touching a generated original.

    Tasks that still match a done (``- [x]``) line keep that state unless
    ``done`` names the checked indices explicitly.
    """
    from scarecrow.summary_compose import (
        compose_human_summary,
        split_footer,
        summary_body,
    )

    composed = compose_human_summary(text, summary_body(text), tasks, done=done)
    return composed if split_footer(text)[1] else composed + "\n"
