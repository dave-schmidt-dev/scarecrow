"""Live journal speaker names reach the post-stop summary prompt (synthetic data)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scarecrow.live_speaker_labels import JOURNAL_FILENAME
from scarecrow.recording_voice_assignments import live_entry_names
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.prompts import (
    _SYNTHESIS_PROMPT,
    _SYSTEM_PROMPT_TEMPLATE,
    _build_prompt,
)
from scarecrow.summarizer.stored_snapshot import admission_events, admission_prompts
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)

_TEXTS = [
    "I will draft the agenda.",
    "Let us reconnect Tuesday at 3 PM Eastern.",
    "Provisional voice line.",
    "Human labelled line.",
    "Owner corrected line.",
    "Split line one two three four.",
    "Unnamed detected line.",
    "Raw diarized line.",
]
_SOURCES = ["mic"] + ["sys"] * 7


def _op(op_id: str, **fields) -> dict:
    return {"op_id": op_id, "ts": 1.0, **fields}


def _detect(op_id: str, line: int, speaker: str, name: str | None = None, **extra):
    fields = {
        "op": "detect",
        "entry_id": f"line_{line}",
        "speaker_id": speaker,
        "confidence": 0.9,
        **extra,
    }
    if name:
        fields["name"] = name
    return _op(op_id, **fields)


JOURNAL = [
    _detect("d1", 1, "ls:50", "Library Lee"),
    _detect("d2", 2, "ls:51", "Provisional Pat", provisional=True),
    _detect("d3", 3, "ls:52", "Library Kai"),
    _detect("d4", 4, "ls:53", "Library Max"),
    _detect("d5", 5, "ls:54", "Library Split"),
    _op("s1", op="split", entry_id="line_5", at_words=[2]),
    _detect("d6", 6, "ls:55"),
    _detect("d7", 7, "ls:56", "Library Quinn"),
    # A later human label confirms ls:52 only; it never reaches later detections.
    _op("l1", op="label", speaker_id="ls:52", name="Human Hana"),
]


class _Entry:
    def __init__(self, entry_id: str, source: str):
        self.entry_id, self.source, self.entry_type = entry_id, source, "transcript"


def _entries() -> list[_Entry]:
    return [_Entry(f"line_{i}", s) for i, s in enumerate(_SOURCES)]


def _events() -> list[dict]:
    events = []
    for i, (text, source) in enumerate(zip(_TEXTS, _SOURCES, strict=True)):
        event = {"type": "transcript", "text": text, "source": source, "elapsed": i}
        if i == 4:
            event.update(run_id="run-A", segment_id="1", cluster_label="SPEAKER_00")
        if i == 7:
            event["speaker"] = "Diarized Dana"
        events.append(event)
    return events


def _seed(root: Path, *, journal: bool = True):
    store, session, job = synthetic(root)
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in _events())
    )
    if journal:
        (session / JOURNAL_FILENAME).write_text(
            "".join(json.dumps(op) + "\n" for op in JOURNAL)
        )
    return store, session, job


def _admit(store, job, revision: int = 0, admission_id: str = "live-names"):
    return admit_generation(
        store,
        "synthetic",
        revision,
        job,
        admission_id=admission_id,
        context_budget=8192,
    )


def _lines(admission) -> dict[str, dict]:
    return {
        e["text"]: e
        for e in admission_events(admission.to_dict())
        if e.get("type") == "transcript"
    }


def test_automatic_versus_human_classification():
    names = live_entry_names(JOURNAL, _entries())
    assert names["line_1"] == ("Library Lee", True)
    assert names["line_3"] == ("Human Hana", False)
    assert names["line_4"] == ("Library Max", True)
    assert names["line_7"] == ("Library Quinn", True)


def test_default_provisional_and_split_lines_are_unnamed():
    names = live_entry_names(JOURNAL, _entries())
    assert "line_0" not in names  # default mic speaker
    assert "line_2" not in names  # provisional detection
    assert "line_6" not in names  # unnamed detection stays a default speaker
    assert not any(k == "line_5" or "~" in k for k in names)  # split line


def test_assigned_library_name_is_human():
    ops = [
        *JOURNAL,
        _op("a1", op="assign", entry_id="line_6", speaker_id="ls:50", scope="turn"),
    ]
    assert live_entry_names(ops, _entries())["line_6"] == ("Library Lee", False)


def test_admission_events_carry_names_and_auto_flag(tmp_path):
    store, _session, job = _seed(tmp_path)
    lines = _lines(_admit(store, job))
    lee = lines[_TEXTS[1]]
    assert (lee["speaker"], lee["speaker_auto"]) == ("Library Lee", True)
    hana = lines[_TEXTS[3]]
    assert hana["speaker"] == "Human Hana" and "speaker_auto" not in hana
    for text in (_TEXTS[0], _TEXTS[2], _TEXTS[5], _TEXTS[6]):
        assert "speaker" not in lines[text], text


def test_automatic_name_never_replaces_existing_speaker(tmp_path):
    store, _session, job = _seed(tmp_path)
    dana = _lines(_admit(store, job))[_TEXTS[7]]
    assert dana["speaker"] == "Diarized Dana" and "speaker_auto" not in dana


def test_human_voice_override_wins(tmp_path):
    store, _session, job = _seed(tmp_path)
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
        entry_id="line_4",
        confirm_whole_entry=True,
    )
    assert receipt is not None
    revision = store.load_document("synthetic").revision
    line = _lines(_admit(store, job, revision))[_TEXTS[4]]
    assert line["speaker"] == "Owner Fix" and "speaker_auto" not in line


def test_missing_journal_is_a_noop(tmp_path):
    store, _session, job = _seed(tmp_path, journal=False)
    lines = _lines(_admit(store, job))
    assert [e.get("speaker") for e in lines.values()].count(None) == 7
    assert lines[_TEXTS[7]]["speaker"] == "Diarized Dana"
    assert not any("speaker_auto" in e for e in lines.values())


def test_corrupt_journal_does_not_block_admission(tmp_path):
    store, session, job = _seed(tmp_path, journal=False)
    (session / JOURNAL_FILENAME).write_text("{not json\n[1]\n")
    assert not any("speaker_auto" in e for e in _lines(_admit(store, job)).values())


def test_admission_is_deterministic_and_prompt_has_names(tmp_path):
    store, _session, job = _seed(tmp_path)
    first = _admit(store, job)
    again = _admit(store, job)
    assert first.canonical_json == again.canonical_json
    prompt = admission_prompts(first.to_dict())[0]
    assert f"[Library Lee]: {_TEXTS[1]}" in prompt["user"]
    assert "unconfirmed" in prompt["system"]


def test_prompt_adds_auto_names_line_only_for_automatic_speakers():
    auto = {"type": "transcript", "text": "x", "speaker": "Lee", "speaker_auto": True}
    human = {"type": "transcript", "text": "y", "speaker": "Hana"}
    with_auto, _, _ = _build_prompt([auto, human], frozen_context="")
    without, _, _ = _build_prompt([human], frozen_context="")
    plain, _, _ = _build_prompt(
        [{"type": "transcript", "text": "z", "speaker_auto": True}], frozen_context=""
    )
    marker = "matched by voice from the speaker library and are unconfirmed"
    assert marker in with_auto
    assert "unless the transcript contradicts them" in with_auto
    assert marker not in without and marker not in plain


@pytest.mark.parametrize("prompt", [_SYSTEM_PROMPT_TEMPLATE, _SYNTHESIS_PROMPT])
def test_action_item_instructions_cover_owners_and_follow_ups(prompt):
    action = prompt.split("## Action Items", 1)[1]
    assert "(Name)" in action
    assert "follow-up" in action and "time zone" in action


def test_task_instructions_forbid_literal_task_tag():
    assert "`- [ ] (Name) task`" in _SYSTEM_PROMPT_TEMPLATE
    assert "never output the literal [TASK] tag" in _SYSTEM_PROMPT_TEMPLATE
    assert "owner" in _SYSTEM_PROMPT_TEMPLATE


def test_unchanged_live_names_survive_postprocessing_speaker_guard(tmp_path):
    from types import SimpleNamespace

    from scarecrow.native_runtime.summary_successor import finalize_speaker_admission
    from scarecrow.native_runtime.summary_versions import prepare_pipeline_admission

    store, session, job = synthetic(tmp_path)
    events = [
        {"type": "session_start", "mic_speaker_default_identity": "Configured Person"},
        {
            "type": "transcript",
            "source": "mic",
            "elapsed": 1.0,
            "text": "A brief question.",
        },
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    source = (session / "transcript.jsonl").read_bytes()
    admission = prepare_pipeline_admission(
        store, SimpleNamespace(session_dir=session), job, context_budget=8192
    )
    checkpoint_path = session / ".native-pipeline.json"
    checkpoint = json.loads(checkpoint_path.read_text())
    checkpoint["completed"] = ["diarize", "speaker_review"]
    checkpoint_path.write_text(json.dumps(checkpoint))
    frozen_checkpoint = checkpoint_path.read_bytes()

    result = finalize_speaker_admission(store, session.name, admission)

    assert result.canonical_json == admission.canonical_json
    assert checkpoint_path.read_bytes() == frozen_checkpoint
    assert (session / "transcript.jsonl").read_bytes() == source


def test_named_admission_publishes_and_selection_resolves(tmp_path):
    store, _session, job = _seed(tmp_path)
    owner = ExistingOwner(FakeCompletion())
    admission = _admit(store, job)
    outcome = generate_summary_version(
        store, admission, owner=owner, select=True, pdf_adapter=fake_pdf
    )
    assert outcome.selection == "selected"
    request = owner.llm.calls[0]["messages"]
    assert f"[Library Lee]: {_TEXTS[1]}" in request[1]["content"]
    assert "unconfirmed" in request[0]["content"]
    doc = store.load_document("synthetic")  # resolves the selected bundle bytes
    assert doc.summary_selection["version_id"] == "live-names"
    assert doc.summary_text
    assert store.snapshot_for_job("synthetic", doc.revision).selected_summary_version_id


@pytest.mark.parametrize(
    "text", ["Split line one two three four.", "Split  line one two three four."]
)
@pytest.mark.parametrize("human", [False, True])
def test_timed_live_split_admission_preserves_children_without_inventing_ranges(
    tmp_path, text, human
):
    from scarecrow.recording_effective_snapshot import effective_snapshot_for_document

    store, session, job = _seed(tmp_path)
    if human:
        with (session / JOURNAL_FILENAME).open("a") as journal:
            journal.write(
                json.dumps(
                    _op(
                        "confirm-split",
                        op="label",
                        speaker_id="ls:54",
                        name="Confirmed Split",
                    )
                )
                + "\n"
            )
    events = _events()
    events[5]["text"] = text
    events[5]["words"] = [[i, i + 0.5, word] for i, word in enumerate(text.split())]
    raw = "".join(json.dumps(event) + "\n" for event in events).encode()
    (session / "transcript.jsonl").write_bytes(raw)
    snapshot = effective_snapshot_for_document(
        store.load_document("synthetic"), session
    )
    children = [
        row
        for row in snapshot["effective_transcript"]
        if row.get("parent_entry_id") == "line_5"
    ]
    assert len(children) == 2
    assert all("source_start" not in row for row in children)
    admission = _admit(store, job)
    assert admission.to_dict()["rich_transcript"]["mode"] == "uncited"
    projected = [
        row
        for row in admission_events(admission.to_dict())
        if row.get("parent_entry_id") == "line_5"
    ]
    assert [row["text"] for row in projected] == [row["text"] for row in children]
    assert [row["speaker"] for row in projected] == [row["speaker"] for row in children]
    assert [row["elapsed"] for row in projected] == [row["elapsed"] for row in children]
    assert all("_source_range" not in row for row in projected)
    assert projected[0]["_human_voice_override"] is human
    for row, expected in zip(projected, children, strict=True):
        confirmed = expected.get("speaker_auto") is False
        assert row["_human_voice_override"] is confirmed
        assert bool(row.get("speaker_auto")) is not confirmed
    assert bool(projected[0].get("speaker_auto")) is not human
    outcome = generate_summary_version(
        store,
        admission,
        owner=ExistingOwner(FakeCompletion()),
        select=True,
        pdf_adapter=fake_pdf,
    )
    assert outcome.selection == "selected"
    assert (session / "transcript.jsonl").read_bytes() == raw
    current = store.load_document("synthetic")
    assert not effective_snapshot_for_document(current, session)[
        "selected_summary_stale"
    ]
    with (session / JOURNAL_FILENAME).open("a") as journal:
        journal.write(
            json.dumps(
                _op("later-label", op="label", speaker_id="ls:54", name="Later Name")
            )
            + "\n"
        )
    assert effective_snapshot_for_document(current, session)["selected_summary_stale"]


def test_configured_human_split_child_keeps_confirmation_separate_from_sibling(
    tmp_path,
):
    store, session, job = synthetic(tmp_path)
    events = [
        {"type": "session_start", "mic_speaker_default_identity": "Configured Person"},
        {
            "type": "transcript",
            "source": "sys",
            "elapsed": 1.0,
            "text": "One two three four",
            "words": [
                [i, i + 0.5, word]
                for i, word in enumerate(["One", "two", "three", "four"])
            ],
        },
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events)
    )
    parent = next(
        e.entry_id
        for e in store.load_document("synthetic").entries
        if e.entry_type == "transcript"
    )
    ops = [
        _op(
            "detect-split",
            op="detect",
            entry_id=parent,
            speaker_id="ls:70",
            confidence=0.9,
            name="Automatic Person",
        ),
        _op("split-configured", op="split", entry_id=parent, at_words=[2]),
        _op(
            "assign-child",
            op="assign",
            entry_id=f"{parent}~1",
            speaker_id="ls:mic",
            scope="turn",
        ),
    ]
    (session / JOURNAL_FILENAME).write_text(
        "".join(json.dumps(op) + "\n" for op in ops)
    )
    admission = _admit(store, job)
    children = [
        row
        for row in admission_events(admission.to_dict())
        if row.get("parent_entry_id") == parent
    ]
    assert len(children) == 2
    assert children[0]["speaker"] == "Configured Person"
    assert children[0]["_human_voice_override"] is True
    assert not children[0].get("speaker_auto")
    assert children[1]["_human_voice_override"] is False
    assert children[1]["speaker_auto"] is True


@pytest.mark.parametrize("known_name", [None, "Library Person"])
def test_unnamed_live_split_child_admits_and_preserves_named_sibling(
    tmp_path, known_name
):
    store, session, job = synthetic(tmp_path)
    event = {
        "type": "transcript",
        "source": "sys",
        "elapsed": 1.0,
        "text": "One two three four",
        "words": [
            [i, i + 0.5, word] for i, word in enumerate(["One", "two", "three", "four"])
        ],
    }
    raw = (json.dumps(event) + "\n").encode()
    (session / "transcript.jsonl").write_bytes(raw)
    parent = store.load_document("synthetic").entries[0].entry_id
    ops = [
        _detect("detect-parent", 0, "ls:80", known_name),
        _op("split-parent", op="split", entry_id=parent, at_words=[2]),
        _op("label-sibling", op="label", speaker_id="ls:81", name="Confirmed Person"),
        _op(
            "assign-sibling",
            op="assign",
            entry_id=f"{parent}~1",
            speaker_id="ls:81",
            scope="turn",
        ),
    ]
    journal = "".join(json.dumps(op) + "\n" for op in ops).encode()
    (session / JOURNAL_FILENAME).write_bytes(journal)

    admission = _admit(store, job)
    children = [
        row
        for row in admission_events(admission.to_dict())
        if row.get("parent_entry_id") == parent
    ]
    assert [row["text"] for row in children] == ["One two", "three four"]
    assert children[0]["speaker"] == "Confirmed Person"
    assert children[0]["_human_voice_override"] is True
    assert not children[0].get("speaker_auto")
    assert children[1].get("speaker") == known_name
    assert children[1]["_human_voice_override"] is False
    assert not any("_source_range" in row for row in children)
    from scarecrow.recording_document_projection import project_events

    snapshot = store.snapshot_for_job("synthetic", 0).to_dict()
    inherited = {
        **event,
        "speaker": "Stale parent name",
        "_source_entry_digest": snapshot["entries"][0]["source_digest"],
    }
    resolved = project_events([inherited], snapshot)
    assert [row.get("speaker") for row in resolved] == ["Confirmed Person", known_name]
    assert (session / "transcript.jsonl").read_bytes() == raw
    assert (session / JOURNAL_FILENAME).read_bytes() == journal
