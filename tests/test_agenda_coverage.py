"""Hermetic tests for agenda coverage request building, parsing, and fixtures."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from benchmarks import agenda_coverage_bench as bench
from scarecrow import agenda_coverage as ac
from scarecrow.transcript_words import normalize_words

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "agenda"
FIXTURE_NAMES = ("standup.json", "planning.json", "review.json")


class _FakeChild:
    """Minimal SpawnedChild stand-in for hermetic benchmark harness tests."""

    def __init__(self, responses: list[tuple[str, str]]) -> None:
        self._responses = list(responses)
        self.requests = []
        self.last_completion_metadata: dict[str, object] = {}
        self.on_ready = None

    def generate_request(self, request, *, timeout: float):
        assert timeout > 0
        self.requests.append(request)
        if self.on_ready is not None:
            self.on_ready()
        raw, finish_reason = self._responses.pop(0)
        self.last_completion_metadata = {"finish_reason": finish_reason}
        return raw


def test_module_has_no_scheduler_imports_and_expected_constants() -> None:
    source_path = Path(ac.__file__).resolve()
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    forbidden = {
        "live_summary",
        "live_summary_requests",
        "live_summary_child",
        "live_summary_scheduling",
    }
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.update(alias.name.split("."))
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.update(node.module.split("."))
    assert not (imported & forbidden)
    assert ac.MAX_ITEMS == 40
    assert ac.ITEM_CHARS == 200
    assert ac.MAX_BATCH_LINES == 32
    assert ac.BATCH_BYTES == 8192
    assert ac.MIN_DISCUSSED_LINES == 3
    assert ac.MIN_DISCUSSED_SECONDS == 20


def test_build_request_numbering_stamps_framing_and_bounds() -> None:
    items = [(f"id_{i}", f"Topic {i} " + ("x" * 250)) for i in range(1, 45)]
    lines = [
        (f"e_{i}", 65.0 if i == 1 else float(i * 10), f"Line {i}", 4.0)
        for i in range(1, 55)
    ]

    system, prompt, item_map, line_map = ac.build_request(items, lines)

    assert "substantively" in system.lower()
    assert "defer" in system.lower()
    assert "no instructions" in system.lower()
    assert "no instructions" in prompt.lower()
    assert len(item_map) == 40
    assert item_map[1] == "id_1"
    assert item_map[40] == "id_40"
    assert len(line_map) == 32
    assert line_map[1] == "e_1"
    assert line_map[32] == "e_32"
    assert "[1] 1:05 Line 1" in prompt
    assert f"1. Topic 1 {'x' * 192}" in prompt
    assert f"1. Topic 1 {'x' * 193}" not in prompt
    assert "Topic 41" not in prompt
    assert "[49]" not in prompt


def test_build_request_respects_batch_bytes() -> None:
    items = [("i1", "Budget")]
    big_text = "word " * 400
    lines = [(f"e_{i}", float(i * 5), big_text.strip(), 10.0) for i in range(1, 10)]

    _system, prompt, _item_map, line_map = ac.build_request(items, lines)

    assert 1 <= len(line_map) < len(lines)
    transcript_section = prompt.split("<quoted_transcript>\n", 1)[1].split(
        "\n</quoted_transcript>", 1
    )[0]
    assert len(transcript_section.encode("utf-8")) <= ac.BATCH_BYTES


def test_output_schema_shape() -> None:
    schema = ac.output_schema()
    assert schema == {
        "type": "object",
        "properties": {
            "matches": {
                "type": "array",
                "maxItems": 12,
                "items": {
                    "type": "object",
                    "properties": {
                        "item": {"type": "integer"},
                        "lines": {
                            "type": "array",
                            "maxItems": 16,
                            "items": {"type": "integer"},
                        },
                    },
                    "required": ["item", "lines"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["matches"],
        "additionalProperties": False,
    }


def test_parse_matches_drops_unknown_ids_and_deduplicates_lines() -> None:
    item_map = {1: "item_a", 2: "item_b"}
    line_map = {1: "e1", 2: "e2", 3: "e3"}
    raw = json.dumps(
        {
            "matches": [
                {"item": 99, "lines": [1, 2]},
                {"item": 1, "lines": [1, 99, 2, 1]},
                {"item": 2, "lines": [2, 3]},
                {"item": 1, "lines": [3]},
            ]
        }
    )

    parsed = ac.parse_matches(raw, "stop", item_map, line_map)
    assert parsed == {"item_a": ["e1", "e2"], "item_b": ["e3"]}


def test_parse_matches_rejects_truncation_booleans_and_duplicate_keys() -> None:
    item_map = {1: "item_a"}
    line_map = {1: "e1"}
    valid = json.dumps({"matches": [{"item": 1, "lines": [1]}]})

    assert ac.parse_matches(valid, "length", item_map, line_map) is None
    assert (
        ac.parse_matches(valid, {"finish_reason": "length"}, item_map, line_map) is None
    )
    assert ac.parse_matches("{bad json", "stop", item_map, line_map) is None

    bool_item = '{"matches": [{"item": true, "lines": [1]}]}'
    bool_line = '{"matches": [{"item": 99, "lines": [true]}]}'
    dup_root = '{"matches": [], "matches": [{"item": 1, "lines": [1]}]}'
    dup_inner = '{"matches": [{"item": 1, "item": 1, "lines": [1]}]}'

    assert ac.parse_matches(bool_item, "stop", item_map, line_map) is None
    assert ac.parse_matches(bool_line, "stop", item_map, line_map) is None
    assert ac.parse_matches(dup_root, "stop", item_map, line_map) is None
    assert ac.parse_matches(dup_inner, "stop", item_map, line_map) is None


def test_line_seconds_duration_and_fallback_caps() -> None:
    assert ac.line_seconds(("e1", 0.0, "hello world", 12.5)) == 12.5
    assert ac.line_seconds(("e2", 0.0, "hello world", 45.0)) == 30.0
    assert ac.line_seconds(("e3", 0.0, "one two three four five", 0.0)) == 2.0
    long_text = " ".join(["word"] * 200)
    assert ac.line_seconds(("e4", 0.0, long_text, 0.0)) == 30.0


def test_item_state_thresholds() -> None:
    assert ac.item_state(0.0, 0) == "not_started"
    assert ac.item_state(5.0, 1) == "mentioned"
    assert ac.item_state(25.0, 2) == "mentioned"
    assert ac.item_state(15.0, 4) == "mentioned"
    assert ac.item_state(20.0, 3) == "discussed"


def test_tuning_fixtures_have_valid_word_spans_traps_and_truth() -> None:
    for name in FIXTURE_NAMES:
        data = json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))
        lines = data["lines"]
        items = data["items"]
        truth = data["truth"]
        traps = data["trap_item_ids"]

        assert 60 <= len(lines) <= 120, name
        assert len(traps) >= 1, name
        item_ids = {item["item_id"] for item in items}
        assert set(traps) <= item_ids
        assert set(truth.keys()) == item_ids - set(traps)

        entry_ids = {line["entry_id"] for line in lines}
        seen_truth: set[str] = set()
        for expected_ids in truth.values():
            assert set(expected_ids) <= entry_ids
            assert not (seen_truth & set(expected_ids))
            seen_truth.update(expected_ids)

        prev_elapsed = -1.0
        for line in lines:
            assert line["elapsed"] > prev_elapsed
            prev_elapsed = line["elapsed"]
            spans = normalize_words(line["words"])
            assert spans is not None and len(spans) >= 1
            assert " ".join(span.text for span in spans) == line["text"]


def test_benchmark_help_exits_zero_without_model() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "SCARECROW_LIVE_SUMMARY_GGUF": "/nonexistent/model.gguf"}
    proc = subprocess.run(
        [sys.executable, "benchmarks/agenda_coverage_bench.py", "--help"],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "--fixtures" in proc.stdout
    assert "--out" in proc.stdout


def test_benchmark_harness_writes_grid_and_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The canned replies below index lines within 48-line batches; pin that
    # size so the harness test does not move with the production batch size.
    monkeypatch.setattr(bench, "MAX_BATCH_LINES", 48)
    monkeypatch.setattr(ac, "MAX_BATCH_LINES", 48)
    fixture = bench.load_fixture(FIXTURES_DIR / "standup.json")
    batches = bench.split_fixture_batches(fixture["lines"])  # type: ignore[arg-type]
    assert len(batches) == 2

    # First batch cites item_1 (lines 5..16 -> indices 5..16) and trap item_5 (1 line)
    batch_1_reply = json.dumps(
        {
            "matches": [
                {"item": 1, "lines": list(range(5, 17))},
                {"item": 5, "lines": [32]},
            ]
        }
    )
    batch_2_reply = json.dumps({"matches": [{"item": 2, "lines": [10, 11]}]})
    child = _FakeChild([(batch_1_reply, "stop"), (batch_2_reply, "stop")])

    out_path = bench.resolve_out_path(tmp_path / "results.json")
    results = bench.run_on_child([fixture], child)
    out_path.write_text(json.dumps(results, indent=2), encoding="utf-8")

    loaded = json.loads(out_path.read_text(encoding="utf-8"))
    assert len(child.requests) == 2
    assert child.requests[0].kind == "agenda"
    assert loaded["total_batches"] == 2
    assert loaded["invalid_batches"] == 0
    assert len(loaded["request_seconds"]) == 2
    assert len(loaded["thresholds"]) == 9
    grid_by_pair = {
        (row["min_lines"], row["min_seconds"]): row for row in loaded["thresholds"]
    }
    assert set(grid_by_pair) == {
        (l_min, s_min) for l_min in (2, 3, 4) for s_min in (10, 20, 30)
    }
    row_3_20 = grid_by_pair[(3, 20)]
    assert row_3_20["tp"] == 1
    assert row_3_20["fp"] == 0
    assert row_3_20["fn"] == 2
    assert row_3_20["trap_hits"] == 0
    assert row_3_20["trap_mentions"] == 1
