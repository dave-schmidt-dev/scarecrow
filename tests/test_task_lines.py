"""Owner-prefix task grammar shared by export, report and Mac task rows."""

import pytest

from scarecrow.recording_export.render import _escape
from scarecrow.task_lines import (
    TaskLine,
    format_checkbox,
    join_owner,
    parse_checkbox,
    split_owner,
)
from tests.test_human_summary_compose import md
from tests.test_recording_effective_snapshot import save, seal, seed

# Same cases as ScarecrowTaskRowsTests.testSharedGrammarVectors.
VECTORS = [
    ("- [ ] (Ana) Send the deck", "Ana", "Send the deck", False),
    ("- [x] (Ana) Send the deck", "Ana", "Send the deck", True),
    ("- [X] Plain task", "", "Plain task", True),
    ("- [ ] (A)", "A", "", False),
    ("- [ ] Call Bob (maybe Friday)", "", "Call Bob (maybe Friday)", False),
    ("- [ ] (Ana) Ask about (budget) items", "Ana", "Ask about (budget) items", False),
    ("- [ ] () Empty owner", "", "() Empty owner", False),
    ("- [ ] (Ana)(Bo) nested", "", "(Ana)(Bo) nested", False),
    ("  - [ ]   (Ana)   spaced  ", "Ana", "spaced", False),
    ("- [x]No space", "", "No space", True),
]


@pytest.mark.parametrize(("line", "owner", "text", "done"), VECTORS)
def test_vectors_parse(line, owner, text, done):
    assert parse_checkbox(line) == TaskLine(text=text, owner=owner, done=done)


@pytest.mark.parametrize(("line", "owner", "text", "done"), VECTORS)
def test_prefix_round_trips(line, owner, text, done):
    task = TaskLine(text=text, owner=owner, done=done)
    assert parse_checkbox(format_checkbox(task)) == task
    assert split_owner(join_owner(owner, text)) == (owner, text)


@pytest.mark.parametrize("line", ["- Plain bullet", "Text", "- [] x", "-[ ] x", ""])
def test_non_checkbox_lines_are_not_tasks(line):
    assert parse_checkbox(line) is None


def test_join_keeps_one_line_and_omits_an_empty_owner():
    assert join_owner("  ", "Do it") == "Do it"
    assert join_owner("Ana\nB", "two\nlines") == "(Ana B) two lines"
    assert join_owner("Ana", "") == "(Ana)"


@pytest.mark.parametrize(
    ("owner", "expected"),
    [("Ana (PM)", "Ana PM"), ("((Bo))", "Bo"), ("()", ""), ("x" * 90, "x" * 80)],
)
def test_a_free_typed_owner_still_reads_back_as_the_owner(owner, expected):
    """Same cases as ScarecrowTaskRowsTests.testFreeTypedOwnersReadBack."""
    assert split_owner(join_owner(owner, "Do it")) == (expected, "Do it")


def test_rows_edit_round_trips_through_a_sealed_summary(tmp_path):
    """Owners, done state, removal and an added row survive publication."""
    store, session = seed(tmp_path)
    rows = [
        TaskLine("Send the deck", "Ana", True),
        TaskLine("Book the room"),
        TaskLine("Call (maybe) Bob", "Bo"),
    ]
    save(
        store,
        kind="tasks",
        payload={"tasks": [r.task for r in rows], "done": [0]},
    )
    seal(store)
    text = (session / "summary_versions/human-1-test/summary.md").read_text()
    section = text.split("## Action Items\n\n", 1)[1].splitlines()
    assert [parse_checkbox(line) for line in section] == rows
    assert "Original task" not in text
    export = md(store.snapshot_for_job("recording", 1)).content.decode()
    tasks = export.split("## Tasks\n\n", 1)[1].split("\n\n", 1)[0]
    # Markdown export escapes task text; done state and owners carry through.
    assert tasks.splitlines() == [
        f"- [{'x' if row.done else ' '}] {_escape(row.task)}" for row in rows
    ]


def test_last_row_removed_gives_zero_tasks(tmp_path):
    store, session = seed(tmp_path)
    save(store, kind="tasks", payload={"tasks": [], "done": []})
    seal(store)
    text = (session / "summary_versions/human-1-test/summary.md").read_text()
    assert "## Action Items" not in text
    snapshot = store.snapshot_for_job("recording", 1).to_dict()
    assert snapshot["tasks"] == []


def test_explicit_empty_done_unchecks_a_matching_done_parent(tmp_path):
    store, session = seed(tmp_path)
    parent = (session / "summary.md").read_text().replace("[ ]", "[x]")
    (session / "summary.md").write_text(parent)
    save(store, kind="tasks", payload={"tasks": ["Original task"], "done": []})
    seal(store)
    text = (session / "summary_versions/human-1-test/summary.md").read_text()
    assert "- [ ] Original task" in text
