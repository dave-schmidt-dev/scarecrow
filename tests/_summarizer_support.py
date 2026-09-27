"""Shared helpers and fixtures for the test_summarizer_* test modules."""

from __future__ import annotations

import json
from pathlib import Path

# ---------------------------------------------------------------------------
# End-to-End (mocked)
# ---------------------------------------------------------------------------


def _write_transcript(session_dir: Path, events: list[dict]) -> Path:
    transcript = session_dir / "transcript.jsonl"
    lines = [json.dumps(e) for e in events]
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return transcript
