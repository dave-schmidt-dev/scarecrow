"""Unit tests for agenda document validation, stores, and wrap-up rules."""

from __future__ import annotations

import json
import stat
import threading
from pathlib import Path

import pytest

from scarecrow import session_layout as layout
from scarecrow.agenda import (
    MAX_ID_CHARS,
    MAX_ITEMS,
    MAX_TEXT_CHARS,
    AgendaDocument,
    AgendaItem,
    AgendaStore,
    CoverageStore,
    uncovered_priority,
    validate,
    wrap_up_due,
)
from scarecrow.recording_document import (
    DocumentCapacityError,
    DocumentCorruptError,
    DocumentRevisionConflictError,
    DocumentValidationError,
)
from tests._session_layout_support import make_recording


def _item(
    item_id: str = "item_1",
    text: str = "Confirm project timeline",
    *,
    priority: bool = False,
    manual: str | None = None,
) -> dict[str, object]:
    return {
        "id": item_id,
        "text": text,
        "priority": priority,
        "manual": manual,
    }


def test_validate_accepts_bounds_and_normalizes_document() -> None:
    items = [
        _item(
            f"id_{i}_{'x' * (MAX_ID_CHARS - 8)}",
            "A" * MAX_TEXT_CHARS,
            priority=(i % 2 == 0),
            manual=("done" if i == 0 else "open" if i == 1 else None),
        )
        for i in range(MAX_ITEMS)
    ]
    doc = validate({"schema": 1, "revision": 3, "items": items, "planned_end": 1800})
    assert isinstance(doc, AgendaDocument)
    assert doc.schema == 1
    assert doc.revision == 3
    assert len(doc.items) == MAX_ITEMS
    assert all(isinstance(entry, AgendaItem) for entry in doc.items)
    assert doc.planned_end == 1800.0
    assert isinstance(doc.planned_end, float)


def test_validate_rejects_over_capacity_and_overlong_text() -> None:
    items_41 = [_item(f"item_{i}", f"Topic {i}") for i in range(MAX_ITEMS + 1)]
    with pytest.raises(DocumentCapacityError):
        validate({"items": items_41})

    with pytest.raises(DocumentValidationError):
        validate({"items": [_item("item_1", "B" * (MAX_TEXT_CHARS + 1))]})


@pytest.mark.parametrize(
    "payload",
    [
        "not-a-dict",
        {},
        {"schema": 2, "items": []},
        {"schema": True, "items": []},
        {"revision": -1, "items": []},
        {"revision": True, "items": []},
        {"items": [], "extra": 1},
        {"items": "not-a-list"},
        {"items": [_item("a", "ok"), _item("a", "duplicate")]},
        {"items": [_item("", "empty id")]},
        {"items": [_item("   ", "blank id")]},
        {"items": [_item("x" * (MAX_ID_CHARS + 1), "too long id")]},
        {"items": [_item("id1", "")]},
        {"items": [_item("id1", "   ")]},
        {"items": [{"id": "id1", "text": "ok", "priority": "yes"}]},
        {"items": [{"id": "id1", "text": "ok", "priority": None}]},
        {"items": [_item("id1", "ok", manual="maybe")]},
        {"items": [], "planned_end": True},
        {"items": [], "planned_end": -5},
        {"items": [], "planned_end": float("nan")},
        {"items": [], "planned_end": float("inf")},
    ],
)
def test_validate_rejects_invalid_payloads(payload: object) -> None:
    with pytest.raises(DocumentValidationError):
        validate(payload)  # type: ignore[arg-type]


@pytest.mark.parametrize("layout_kind", ["flat", "hidden"])
def test_agenda_store_load_replace_and_conflict(
    tmp_path: Path, layout_kind: str
) -> None:
    recording = make_recording(tmp_path, layout_kind)
    store = AgendaStore(recording)

    empty = store.load()
    assert empty == AgendaDocument(schema=1, revision=0, items=(), planned_end=None)

    first = store.replace(
        {
            "items": [_item("a1", "Review budget", priority=True)],
            "planned_end": 1700000300.0,
        },
        expected_revision=0,
    )
    assert first.revision == 1
    agenda_path = layout.AGENDA.at(recording)
    assert stat.S_IMODE(agenda_path.stat().st_mode) == 0o600

    second = store.replace(
        {
            "items": [
                _item("a1", "Review budget", priority=True, manual="done"),
                _item("a2", "Confirm dates"),
            ],
            "planned_end": 1700000600.0,
        },
        expected_revision=1,
    )
    assert second.revision == 2
    before_bytes = agenda_path.read_bytes()

    with pytest.raises(DocumentRevisionConflictError):
        store.replace(
            {"items": [_item("a3", "Stale write")]},
            expected_revision=1,
        )
    assert agenda_path.read_bytes() == before_bytes
    assert store.load() == second


def test_agenda_store_refuses_corrupt_or_unknown_schema(tmp_path: Path) -> None:
    recording = make_recording(tmp_path, "hidden")
    store = AgendaStore(recording)
    agenda_path = layout.AGENDA.at(recording)

    truncated = b'{"schema": 1, "revision": 1, "items": [{"id": "a1"'
    agenda_path.write_bytes(truncated)
    with pytest.raises(DocumentCorruptError):
        store.load()
    with pytest.raises(DocumentCorruptError):
        store.replace({"items": [_item("a1", "Overwrite")]}, expected_revision=0)
    assert agenda_path.read_bytes() == truncated

    unknown_schema = json.dumps({"schema": 99, "revision": 0, "items": []}).encode(
        "utf-8"
    )
    agenda_path.write_bytes(unknown_schema)
    with pytest.raises(DocumentCorruptError):
        store.load()
    with pytest.raises(DocumentCorruptError):
        store.replace({"items": [_item("a1", "Overwrite")]}, expected_revision=0)
    assert agenda_path.read_bytes() == unknown_schema


def test_deleting_coverage_does_not_affect_agenda_store(tmp_path: Path) -> None:
    recording = make_recording(tmp_path, "hidden")
    agenda_store = AgendaStore(recording)
    saved = agenda_store.replace(
        {"items": [_item("a1", "Check release checklist", priority=True)]},
        expected_revision=0,
    )

    coverage_store = CoverageStore(recording)
    coverage_store.add_citations(
        "a1", [{"entry_id": "line_1", "elapsed": 1.0, "seconds": 2.0}]
    )
    coverage_path = layout.AGENDA_COVERAGE.at(recording)
    assert coverage_path.exists()

    coverage_path.unlink()
    assert not coverage_path.exists()
    assert agenda_store.load() == saved


def test_coverage_store_unreadable_loads_empty_and_dedups_first_owner(
    tmp_path: Path,
) -> None:
    recording = make_recording(tmp_path, "hidden")
    coverage_path = layout.AGENDA_COVERAGE.at(recording)
    coverage_path.write_bytes(b"{not valid json")

    store = CoverageStore(recording)
    empty = store.load()
    assert empty == {
        "schema": 1,
        "processed_entry_ids": [],
        "horizon_elapsed": 0.0,
        "skipped": 0,
        "citations": {},
        "line_owner": {},
        "reasons_fired": [],
    }

    store.add_citations(
        "item_a",
        [
            {"entry_id": "line_1", "elapsed": 10.0, "seconds": 3.5},
            {"entry_id": "line_1", "elapsed": 10.0, "seconds": 3.5},
        ],
    )
    state = store.add_citations(
        "item_b",
        [
            {"entry_id": "line_1", "elapsed": 10.0, "seconds": 3.5},
            {"entry_id": "line_2", "elapsed": 15.0, "seconds": 2.0},
        ],
    )
    assert state["line_owner"]["line_1"] == "item_a"
    assert state["line_owner"]["line_2"] == "item_b"
    assert len(state["citations"]["item_a"]) == 1
    assert [c["entry_id"] for c in state["citations"]["item_b"]] == ["line_2"]
    assert stat.S_IMODE(coverage_path.stat().st_mode) == 0o600


def test_coverage_store_concurrent_400_citations(tmp_path: Path) -> None:
    recording = make_recording(tmp_path, "hidden")
    store = CoverageStore(recording)
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def worker(prefix: str, item_id: str) -> None:
        try:
            barrier.wait(timeout=5.0)
            for idx in range(200):
                store.add_citations(
                    item_id,
                    [
                        {
                            "entry_id": f"{prefix}_{idx}",
                            "elapsed": float(idx),
                            "seconds": 1.0,
                        }
                    ],
                )
        except BaseException as exc:  # pragma: no cover - surfaced by assertion
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=("t1", "item_1")),
        threading.Thread(target=worker, args=("t2", "item_2")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30.0)
        assert not thread.is_alive()

    assert not errors
    loaded = store.load()
    assert len(loaded["line_owner"]) == 400
    assert len(loaded["citations"]["item_1"]) == 200
    assert len(loaded["citations"]["item_2"]) == 200
    on_disk = json.loads(layout.AGENDA_COVERAGE.at(recording).read_text("utf-8"))
    assert len(on_disk["line_owner"]) == 400


def test_coverage_store_close_drops_writes(tmp_path: Path) -> None:
    recording = make_recording(tmp_path, "hidden")
    store = CoverageStore(recording)
    store.add_citations(
        "item_1", [{"entry_id": "line_1", "elapsed": 1.0, "seconds": 1.0}]
    )
    coverage_path = layout.AGENDA_COVERAGE.at(recording)
    before_bytes = coverage_path.read_bytes()

    store.close()
    assert store.closed is True
    store.add_citations(
        "item_1", [{"entry_id": "line_2", "elapsed": 2.0, "seconds": 1.0}]
    )
    store.mark_processed(["line_2"], horizon_elapsed=12.0, skipped=1)
    assert store.add_reason("wrap_up") is False
    store.release_items(["item_1"])
    assert coverage_path.read_bytes() == before_bytes


def test_coverage_store_release_items_frees_lines_and_parents(tmp_path: Path) -> None:
    recording = make_recording(tmp_path, "hidden")
    store = CoverageStore(recording)
    store.mark_processed(
        ["line_1", "line_2", "line_3"], horizon_elapsed=25.0, skipped=1
    )
    store.add_citations(
        "item_1",
        [
            {"entry_id": "line_1", "elapsed": 2.0, "seconds": 1.5},
            {"entry_id": "line_3~1", "elapsed": 12.0, "seconds": 2.0},
        ],
    )
    store.add_citations(
        "item_2",
        [{"entry_id": "line_2", "elapsed": 6.0, "seconds": 1.0}],
    )
    assert store.add_reason("wrap_up") is True
    assert store.add_reason("wrap_up") is False

    released = store.release_items(["item_1"])
    assert "item_1" not in released["citations"]
    assert "line_1" not in released["line_owner"]
    assert "line_3~1" not in released["line_owner"]
    assert released["line_owner"]["line_2"] == "item_2"
    assert released["processed_entry_ids"] == ["line_2"]

    reassigned = store.add_citations(
        "item_3",
        [
            {"entry_id": "line_1", "elapsed": 2.0, "seconds": 1.5},
            {"entry_id": "line_3~1", "elapsed": 12.0, "seconds": 2.0},
        ],
    )
    assert reassigned["line_owner"]["line_1"] == "item_3"
    assert reassigned["line_owner"]["line_3~1"] == "item_3"


def test_wrap_up_due_and_uncovered_priority() -> None:
    assert wrap_up_due(1000.0, None) is False
    assert wrap_up_due(699.0, 1000.0) is False
    assert wrap_up_due(700.0, 1000.0) is True
    assert wrap_up_due(950.0, 1000.0) is True
    assert wrap_up_due(1000.0, 1000.0) is True
    assert wrap_up_due(1000.1, 1000.0) is False
    assert wrap_up_due(940.0, 1000.0, lead_seconds=60) is True

    doc = validate(
        {
            "items": [
                _item("p_open_override", "Topic A", priority=True, manual="open"),
                _item("p_done_override", "Topic B", priority=True, manual="done"),
                _item("p_discussed", "Topic C", priority=True, manual=None),
                _item("p_uncovered", "Topic D", priority=True, manual=None),
                _item("non_priority", "Topic E", priority=False, manual="open"),
            ]
        }
    )
    states = {
        "p_open_override": "discussed",
        "p_done_override": "uncovered",
        "p_discussed": "discussed",
        "p_uncovered": "mentioned",
        "non_priority": "uncovered",
    }
    assert uncovered_priority(doc, states) == ["p_open_override", "p_uncovered"]
