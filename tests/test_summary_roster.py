"""Roster, voice bind and removed lines through summaries, projection and export.

Members are synthetic: A (mic), B and C (sys), with C silent in most journals.
Covers the live scheduler (journal-only and effective-document paths), the live
projection, the corrected export, the post-stop prompt and its tasks, and the
provenance of roster names.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

from scarecrow.live_speaker_labels import JOURNAL_FILENAME, append_op
from scarecrow.live_speaker_roster import journal_excluded_ids, roster_op_from_names
from scarecrow.live_transcript_projection import project_document
from scarecrow.recording_voice_assignments import live_entry_names
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.stored_snapshot import admission_events, admission_prompts
from tests.test_live_summary import (
    FakeChild,
    append_event,
    batch,
    make_session,
    pass_a_prompts,
    scheduler_for,
    sidecar,
    start,
    transcript_event,
    wait_for,
    words,
)
from tests.test_live_transcript_projection import document, entry
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)

A, B, C = "ls:1", "ls:2", "ls:3"
MEMBERS = [
    {"id": A, "name": "A", "home": "mic"},
    {"id": B, "name": "B", "home": "sys"},
    {"id": C, "name": "C", "home": "sys"},
]
NAMES = [("A", "mic"), ("B", "sys"), ("C", "sys")]
GONE = "zzremovedzz"


def _op(op_id: str, **fields) -> dict:
    return {"op_id": op_id, "ts": 1.0, **fields}


def roster(op_id="r1") -> dict:
    return _op(op_id, op="roster", members=MEMBERS)


def detect(entry_id: str, member: str, cluster: str | None = None, op_id=None):
    fields = {"op": "detect", "entry_id": entry_id, "speaker_id": member}
    fields["confidence"] = 0.9
    if cluster:
        fields["cluster"] = cluster
    return _op(op_id or f"d-{entry_id}", **fields)


def bind(cluster: str, member: str, by: str, entry_id=None, op_id=None) -> dict:
    fields = {"op": "bind", "source": "sys", "cluster": cluster, "by": by}
    fields["member"] = member
    if entry_id:
        fields["entry_id"] = entry_id
    return _op(op_id or f"b-{cluster}-{member}", **fields)


def assign(entry_id: str, member: str) -> dict:
    return _op(
        f"a-{entry_id}", op="assign", entry_id=entry_id, speaker_id=member, scope="turn"
    )


def exclude(entry_id: str, op_id: str = "x1") -> dict:
    return _op(op_id, op="exclude", entry_id=entry_id)


def undo(target: str, op_id: str = "u1") -> dict:
    return _op(op_id, op="undo", target_op_id=target)


class Line:
    def __init__(self, entry_id: str, source: str):
        self.entry_id, self.source, self.entry_type = entry_id, source, "transcript"


# --------------------------------------------------------------- provenance


def test_roster_provenance_is_per_entry_not_per_speaker():
    sources = ["mic"] + ["sys"] * 8
    lines = [Line(f"line_{i}", s) for i, s in enumerate(sources)]
    ops = [
        roster(),
        detect("line_0", A, "c:mic:1"),
        detect("line_1", B, "c:sys:1"),
        detect("line_2", B, "c:sys:1"),
        assign("line_1", B),  # a line-only pick of B
        detect("line_3", C, "c:sys:2"),
        detect("line_4", C, "c:sys:2"),
        detect("line_5", C, "c:sys:2"),
        bind("c:sys:2", C, "human", entry_id="line_4"),  # a voice-wide pick
        detect("line_6", B, "c:sys:3"),
        detect("line_7", B, "c:sys:3"),
        bind("c:sys:3", B, "auto"),
        detect("line_8", B),  # no cluster: detect provenance
    ]
    names = live_entry_names(ops, lines)
    assert names["line_1"] == ("B", False)  # the picked line is human
    assert names["line_2"] == ("B", True)  # same speaker, different line: automatic
    assert names["line_4"] == ("C", False)  # the line a human bind named
    assert names["line_3"] == ("C", True) and names["line_5"] == ("C", True)
    assert [names[f"line_{i}"] for i in (6, 7, 8)] == [("B", True)] * 3
    assert names["line_0"] == ("A", True)


def test_human_bind_relabels_other_lines_of_the_voice_as_automatic():
    lines = [Line(f"line_{i}", "sys") for i in range(3)]
    ops = [roster(), *(detect(f"line_{i}", B, "c:sys:1") for i in range(3))]
    ops.append(bind("c:sys:1", C, "human", entry_id="line_1"))
    assert live_entry_names(ops, lines) == {
        "line_0": ("C", True),
        "line_1": ("C", False),
        "line_2": ("C", True),
    }


def test_open_set_assign_still_marks_the_speaker_human():
    lines = [Line("line_0", "sys"), Line("line_1", "sys")]
    ops = [
        _op("d0", op="detect", entry_id="line_0", speaker_id="ls:50", confidence=0.9),
        _op("l0", op="label", speaker_id="ls:50", name="Open Olly"),
        assign("line_1", "ls:50"),
    ]
    assert live_entry_names(ops, lines)["line_0"] == ("Open Olly", False)


# --------------------------------------------------------- live projection


def _entries():
    entries = [
        entry("line_0", "owner opens"),
        entry("line_1", f"{GONE} words"),
        entry("line_2", "guest closes"),
    ]
    for made in entries[1:]:
        made.source = "sys"
    return entries


def test_excluded_entry_is_omitted_from_projection_and_undo_restores_it():
    ops = [roster(), exclude("line_1")]
    kept = project_document(document(_entries()), ops)
    assert [line.entry_id for line in kept.lines] == ["line_0", "line_2"]
    assert "line_1" not in kept.speakers and "line_1" not in kept.parents
    restored = project_document(document(_entries()), [*ops, undo("x1")])
    assert [line.entry_id for line in restored.lines] == ["line_0", "line_1", "line_2"]


def test_open_set_exclude_is_omitted_from_projection_too():
    kept = project_document(document(_entries()), [exclude("line_1")])
    assert [line.entry_id for line in kept.lines] == ["line_0", "line_2"]


def test_removed_line_does_not_feed_the_inheritance_of_later_lines():
    ops = [roster(), detect("line_1", C), detect("line_2", B), exclude("line_1")]
    speakers = project_document(document(_entries()), ops).speakers
    assert speakers == {"line_0": A, "line_2": B}
    # Without the removal the last kept sys line is what a bare line inherits.
    bare = [roster(), detect("line_1", C), exclude("line_1")]
    assert project_document(document(_entries()), bare).speakers["line_2"] == B
    kept = project_document(document(_entries()), bare[:2]).speakers
    assert kept["line_2"] == C


# ---------------------------------------------------------- corrected export


def _journal(session: Path, ops: list[dict]) -> None:
    (session / JOURNAL_FILENAME).write_text(
        "".join(json.dumps(op) + "\n" for op in ops)
    )


_TEXTS = ["Opening remarks.", f"{GONE} stray line.", "Closing remarks."]


def _seed(root: Path, ops: list[dict]):
    store, session, job = synthetic(root)
    events = [
        {"type": "transcript", "text": text, "source": src, "elapsed": i}
        for i, (text, src) in enumerate(zip(_TEXTS, ["mic", "sys", "sys"], strict=True))
    ]
    events[2].update(speaker="Diarized Dana", run_id="run-A", segment_id="1")
    events[2]["cluster_label"] = "SPEAKER_00"
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events)
    )
    _journal(session, ops)
    return store, session, job


def test_corrected_export_omits_excluded_lines_and_undo_restores(tmp_path):
    ops = [roster(), exclude("line_1")]
    store, session, _ = _seed(tmp_path, ops)
    doc = store.load_document("synthetic")
    assert GONE in doc.get_corrected_transcript_text()  # callers opt in
    hidden = journal_excluded_ids(session)
    assert hidden == {"line_1"}
    text = doc.get_corrected_transcript_text(hidden)
    assert text == "Opening remarks.\nClosing remarks."
    _journal(session, [*ops, undo("x1")])
    assert journal_excluded_ids(session) == frozenset()
    assert GONE in doc.get_corrected_transcript_text(journal_excluded_ids(session))


# ------------------------------------------------------ post-stop summary


def _admit(store, job, revision=0, admission_id="roster"):
    return admit_generation(
        store,
        "synthetic",
        revision,
        job,
        admission_id=admission_id,
        context_budget=8192,
    )


def _events(admission) -> list[dict]:
    return admission_events(admission.to_dict())


ROSTER_OPS = [
    roster(),
    detect("line_0", A, "c:mic:1"),
    detect("line_1", B, "c:sys:1"),
    detect("line_2", B, "c:sys:1"),
]


def test_attendees_line_names_every_member_including_silent_ones(tmp_path):
    store, _, job = _seed(tmp_path, ROSTER_OPS)
    admission = _admit(store, job)
    note = _events(admission)[0]
    assert (note["type"], note["tag"]) == ("note", "CONTEXT")
    assert note["text"] == "Attendees: A, B, C"  # C never spoke
    assert "Attendees: A, B, C" in admission_prompts(admission.to_dict())[0]["system"]


def test_attendees_note_opens_every_segment_prompt(tmp_path):
    store, session, job = synthetic(tmp_path, segments=True)
    _journal(session, [roster()])
    admission = _admit(store, job)
    notes = [e for e in _events(admission) if e.get("tag") == "CONTEXT"]
    assert [n["text"] for n in notes] == ["Attendees: A, B, C"] * 2
    systems = [p["system"] for p in admission_prompts(admission.to_dict())]
    assert len(systems) == 2 and all("Attendees: A, B, C" in x for x in systems)


def test_missing_journal_has_no_excluded_lines(tmp_path):
    assert journal_excluded_ids(tmp_path) == frozenset()


def test_roster_names_override_diarization_with_automatic_provenance(tmp_path):
    store, _, job = _seed(tmp_path, ROSTER_OPS)
    lines = {e["text"]: e for e in _events(_admit(store, job)) if "speaker" in e}
    assert lines[_TEXTS[2]]["speaker"] == "B"  # diarization said Diarized Dana
    assert lines[_TEXTS[0]]["speaker"] == "A"
    assert all(e.get("speaker_auto") is True for e in lines.values())
    assert all(e.get("_human_voice_override") is False for e in lines.values())


def test_human_voice_override_still_wins_over_the_roster(tmp_path):
    store, _, job = _seed(tmp_path, ROSTER_OPS)
    doc = store.load_document("synthetic")
    receipt = store.recording_voice_assign(
        "synthetic",
        run_id="run-A",
        segment_id="1",
        source="sys",
        cluster_label="SPEAKER_00",
        name="Owner Fix",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        mutation_id="owner-fix",
        entry_id="line_2",
        confirm_whole_entry=True,
    )
    assert receipt is not None
    revision = store.load_document("synthetic").revision
    lines = {
        e["text"]: e for e in _events(_admit(store, job, revision)) if "speaker" in e
    }
    assert lines[_TEXTS[2]]["speaker"] == "Owner Fix"  # not the roster's B
    assert lines[_TEXTS[1]]["speaker"] == "B"


def test_excluded_line_reaches_neither_summary_nor_tasks_and_undo_restores(tmp_path):
    ops = [*ROSTER_OPS, exclude("line_1")]
    store, session, job = _seed(tmp_path, ops)
    admission = _admit(store, job, admission_id="removed")
    assert GONE not in json.dumps(_events(admission))
    assert GONE not in "".join(
        p["user"] for p in admission_prompts(admission.to_dict())
    )
    owner = ExistingOwner(FakeCompletion())
    outcome = generate_summary_version(
        store, admission, owner=owner, select=True, pdf_adapter=fake_pdf
    )
    assert outcome.selection == "selected"
    assert GONE not in json.dumps(owner.llm.calls)  # summary and task extraction
    version = session / "summary_versions" / "removed"
    reports = sorted(version.glob("summary*"))
    assert {"summary.html", "summary.md"} <= {p.name for p in reports}
    for path in reports:  # every rendered report and the summary text
        assert GONE.encode() not in path.read_bytes(), path.name
    frozen = json.loads((version / "input.json").read_bytes())
    # The snapshot keeps the entry; the frozen events drop it.
    assert GONE not in json.dumps(admission_events(frozen))
    _journal(session, [*ops, undo("x1")])
    revision = store.load_document("synthetic").revision
    again = _admit(store, job, revision, "restored")
    assert GONE in "".join(p["user"] for p in admission_prompts(again.to_dict()))


def test_open_set_exclude_without_names_still_drops_the_line(tmp_path):
    store, _, job = _seed(tmp_path, [exclude("line_1")])
    admission = _admit(store, job)
    assert GONE not in json.dumps(_events(admission))
    assert all(e.get("tag") != "CONTEXT" for e in _events(admission))


# -------------------------------------------------- live summary scheduler


def _session(tmp_path: Path, lines) -> Path:
    directory = make_session(tmp_path)
    for text, source in lines:
        append_event(directory, transcript_event(text, source))
    append_op(directory, roster_op_from_names(NAMES, []))
    return directory


def _ops(directory: Path, *ops: dict) -> None:
    for op in ops:
        append_op(directory, op)


def _tag(directory: Path, entry_id: str, member: str, cluster: str) -> dict:
    return append_op(
        directory,
        {
            "op": "detect",
            "entry_id": entry_id,
            "speaker_id": member,
            "confidence": 0.9,
            "cluster": cluster,
        },
    )


def _bind(directory: Path, cluster: str, member: str, entry_id: str) -> dict:
    return append_op(
        directory,
        {
            "op": "bind",
            "source": "sys",
            "cluster": cluster,
            "member": member,
            "by": "human",
            "entry_id": entry_id,
        },
    )


def rebase_prompts(child: FakeChild) -> list[str]:
    return [t for _, t in child.prompts if "chunk of a complete context rebase" in t]


def moved_rows(prompt: str) -> list[dict]:
    """Transcript rows the rebase prompt lists as having changed speaker."""
    marker = "assignment changed since the prior summary mapping:\n"
    return json.loads(prompt.split(marker, 1)[1].split("\n\n", 1)[0])


REBASE = {"overview": "Opened the plan", "overview_speaker_ids": [C], "rewrites": []}


def test_bind_after_pass_a_rederives_stored_attribution(tmp_path):
    directory = _session(tmp_path, [(words(75), "sys")])
    _tag(directory, "line_0", B, "c:sys:1")
    child = FakeChild(
        [json.dumps(batch(f"[S:{B}]: Opened the plan")), json.dumps(REBASE)]
    )
    scheduler, _ = scheduler_for(child)
    events: list = []
    start(scheduler, directory, events)
    try:
        wait_for(lambda: events)
        assert events[-1]["sections"]["overview"] == "Opened the plan"
        assert sidecar(directory)["stored_state"]["overview"] == (
            f"[S:{B}]: Opened the plan"
        )
        prior_revision = events[-1]["revision"]
        model_calls = len(child.prompts)
        _bind(directory, "c:sys:1", C, "line_0")
        wait_for(
            lambda: (
                events[-1]["revision"] > prior_revision
                and sidecar(directory)["stored_state"]["overview"]
                == f"[S:{C}]: Opened the plan"
            )
        )
        assert events[-1]["sections"]["overview"] == "Opened the plan"
        assert len(child.prompts) == model_calls + 1
        assert len(rebase_prompts(child)) == 1
        (moved,) = moved_rows(rebase_prompts(child)[0])
        assert (moved["entry_id"], moved["speaker_id"]) == ("line_0", C)
        document_ = sidecar(directory)
        assert document_["stored_state"]["overview"] == f"[S:{C}]: Opened the plan"
        assert "attribution_may_lag" not in document_["warnings"]
    finally:
        scheduler.end()


def test_bind_that_moves_no_summarized_line_changes_nothing(tmp_path):
    directory = _session(tmp_path, [(words(75), "sys")])
    _tag(directory, "line_0", B, "c:sys:1")
    child = FakeChild([json.dumps(batch(f"[S:{B}]: Opened the plan"))])
    scheduler, _ = scheduler_for(child)
    events: list = []
    start(scheduler, directory, events)
    try:
        wait_for(lambda: events)
        seen = scheduler._seen_ops
        _bind(directory, "c:sys:9", C, "line_0")  # an unrelated cluster key
        wait_for(lambda: scheduler._seen_ops == seen + 1)
        time.sleep(0.2)
        assert rebase_prompts(child) == []
        assert "attribution_may_lag" not in sidecar(directory)["warnings"]
    finally:
        scheduler.end()


def test_bind_with_a_dead_child_raises_the_attribution_lag_warning(tmp_path):
    directory = _session(tmp_path, [(words(75), "sys")])
    _tag(directory, "line_0", B, "c:sys:1")
    scheduler, _ = scheduler_for(FakeChild([json.dumps(batch(f"[S:{B}]: Opened"))]))
    events: list = []
    start(scheduler, directory, events)
    try:
        wait_for(lambda: events)
        scheduler._child_failed = True  # re-derivation is impossible from here
        _bind(directory, "c:sys:1", C, "line_0")
        wait_for(lambda: "attribution_may_lag" in sidecar(directory)["warnings"])
    finally:
        scheduler.end()


def test_roster_set_before_any_summary_raises_no_lag_warning(tmp_path):
    directory = _session(tmp_path, [(words(75), "sys")])
    scheduler, _ = scheduler_for(FakeChild([json.dumps(batch("Opened"))]))
    events: list = []
    start(scheduler, directory, events)
    try:
        wait_for(lambda: events)
        assert "attribution_may_lag" not in sidecar(directory)["warnings"]
        assert scheduler._speaker_ids()["line_0"] == B  # roster prior for sys
    finally:
        scheduler.end()


def test_roster_after_pass_a_refreshes_names_and_rederives(tmp_path):
    directory = make_session(tmp_path)
    append_event(directory, transcript_event(words(75), "sys"))
    child = FakeChild([json.dumps(batch("Opened the plan")), json.dumps(REBASE)])
    scheduler, _ = scheduler_for(child)
    events: list = []
    start(scheduler, directory, events)
    try:
        wait_for(lambda: events)
        assert sidecar(directory)["stored_state"]["overview"] == "Opened the plan"
        prior_revision = events[-1]["revision"]
        model_calls = len(child.prompts)
        append_op(directory, roster_op_from_names(NAMES, []))
        wait_for(
            lambda: (
                events[-1]["revision"] > prior_revision
                and sidecar(directory)["stored_state"]["overview"]
                == f"[S:{C}]: Opened the plan"
            )
        )
        assert events[-1]["sections"]["overview"] == "Opened the plan"
        names, canonical = scheduler._name_index()
        assert names == {A: "A", B: "B", C: "C"} and canonical(C) == C
        assert len(child.prompts) == model_calls + 1
        assert len(rebase_prompts(child)) == 1
    finally:
        scheduler.end()


def _lines(count: int, prefix: str = "w") -> str:
    return " ".join(f"{prefix}{i}" for i in range(count))


def test_excluded_line_is_not_sent_to_pass_a_and_returns_on_undo(tmp_path):
    directory = _session(tmp_path, [(_lines(12), "sys"), (_lines(12, GONE), "sys")])
    child = FakeChild()
    scheduler, _ = scheduler_for(child, word_trigger=40, refresh_interval=3600.0)
    events: list = []
    start(scheduler, directory, events)
    try:
        removed = append_op(directory, {"op": "exclude", "entry_id": "line_1"})
        wait_for(lambda: [x.entry_id for x in scheduler._pending_lines] == ["line_0"])
        append_event(directory, transcript_event(_lines(40, "later"), "sys"))
        wait_for(lambda: pass_a_prompts(child) and not scheduler._in_flight)
        assert GONE not in pass_a_prompts(child)[0]
        assert "later0" in pass_a_prompts(child)[0]
        append_op(directory, {"op": "undo", "target_op_id": removed["op_id"]})
        wait_for(lambda: len(pass_a_prompts(child)) == 2)  # the line is back
        assert GONE in pass_a_prompts(child)[1]
        wait_for(lambda: not scheduler._in_flight)
        assert "attribution_may_lag" not in sidecar(directory)["warnings"]
    finally:
        scheduler.end()


def test_removing_an_already_summarized_line_raises_the_lag_warning(tmp_path):
    directory = _session(tmp_path, [(words(75), "sys")])
    scheduler, _ = scheduler_for(FakeChild([json.dumps(batch("Opened"))]))
    events: list = []
    start(scheduler, directory, events)
    try:
        wait_for(lambda: events)
        append_op(directory, {"op": "exclude", "entry_id": "line_0"})
        wait_for(lambda: "attribution_may_lag" in sidecar(directory)["warnings"])
    finally:
        scheduler.end()


def _provider(directory: Path):
    """Effective document over the session transcript, one entry per line."""
    entries = []
    for index, raw in enumerate(
        (directory / "transcript.jsonl").read_text().split("\n")
    ):
        if raw.strip() and json.loads(raw).get("type") == "transcript":
            event = json.loads(raw)
            made = entry(f"line_{index}", event["text"])
            made.source = event["source"]
            entries.append(made)
    return SimpleNamespace(
        entries=entries, has_conflict=False, correction_state_available=True
    )


def test_effective_document_path_rederives_after_bind_and_hides_removed_lines(
    tmp_path,
):
    directory = _session(tmp_path, [(words(75), "sys"), (_lines(8, GONE), "sys")])
    _tag(directory, "line_0", B, "c:sys:1")
    child = FakeChild(
        [json.dumps(batch(f"[S:{B}]: Opened the plan")), json.dumps(REBASE)]
    )
    scheduler, _ = scheduler_for(child, document_provider=_provider)
    removed = append_op(directory, {"op": "exclude", "entry_id": "line_1"})
    events: list = []
    start(scheduler, directory, events)
    try:
        wait_for(lambda: events)
        assert GONE not in pass_a_prompts(child)[0]
        assert events[-1]["sections"]["overview"] == "Opened the plan"
        assert sidecar(directory)["stored_state"]["overview"] == (
            f"[S:{B}]: Opened the plan"
        )
        prior_revision = events[-1]["revision"]
        model_calls = len(child.prompts)
        _bind(directory, "c:sys:1", C, "line_0")
        wait_for(
            lambda: (
                events[-1]["revision"] > prior_revision
                and sidecar(directory)["stored_state"]["overview"]
                == f"[S:{C}]: Opened the plan"
            )
        )
        assert events[-1]["sections"]["overview"] == "Opened the plan"
        assert len(child.prompts) == model_calls + 1
        assert len(rebase_prompts(child)) == 1
        (moved,) = moved_rows(rebase_prompts(child)[0])
        assert (moved["entry_id"], moved["speaker_id"]) == ("line_0", C)
        assert GONE not in rebase_prompts(child)[0]
        append_op(directory, {"op": "undo", "target_op_id": removed["op_id"]})
        wait_for(lambda: GONE in pass_a_prompts(child)[-1])  # the line is back
    finally:
        scheduler.end()
