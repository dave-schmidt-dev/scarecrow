"""Shared helpers and fixtures for the test_session_* test modules."""

import json
from pathlib import Path


def _read_jsonl(path: Path) -> list[dict]:
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    return [json.loads(line) for line in lines]
