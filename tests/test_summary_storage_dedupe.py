"""Summary versions keep one admission copy (round-2 audit C11), synthetic only."""

from __future__ import annotations

import json

from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.requests import RequestJournal, canonical
from scarecrow.summarizer.versions import read_summary_version
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)


def test_journal_binds_the_admission_by_digest_only(tmp_path):
    store, session, job = synthetic(tmp_path, segments=True)
    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="v1", context_budget=4096
    )
    outcome = generate_summary_version(
        store, admission, owner=ExistingOwner(FakeCompletion()), pdf_adapter=fake_pdf
    )
    assert outcome.code == "ok"
    journal = RequestJournal(session / "summary_requests" / "v1.jsonl").read()
    assert journal[0] == {"kind": "admitted", "binding_digest": admission.sha256}
    bundle = session / "summary_versions" / "v1"
    requests = json.loads((bundle / "requests.json").read_text())
    assert requests[0] == journal[0]
    # input.json is the single full copy, and the bundle still verifies.
    assert (bundle / "input.json").read_bytes() == canonical(admission.to_dict())
    assert read_summary_version(session, "v1").version_id == "v1"


_WORDS = [
    "alpha",
    "beta",
    "gamma",
    "delta",
    "budget",
    "vendor",
    "pricing",
    "review",
    "timeline",
    "owner",
    "action",
    "follow",
    "up",
    "quarterly",
    "contract",
    "renewal",
]


def _long_recording(session, lines):
    """Write a synthetic recording of *lines* ~180-character transcript lines."""
    events = []
    for i in range(lines):
        if i == lines // 2:
            events.append({"type": "segment_boundary"})
        if i % 500 == 0:
            events.append({"type": "note", "tag": "TASK", "text": f"task {i}"})
        event = {
            "type": "transcript",
            "text": " ".join(_WORDS[(i * 7 + k) % len(_WORDS)] for k in range(28)),
            "source": "mic" if i % 2 else "sys",
            "elapsed": i * 3,
            "timestamp": "2026-10-19T10:00:00",
        }
        if i % 3 == 0:
            event["speaker"] = f"Speaker {i % 4}"
        events.append(event)
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )


def test_ten_thousand_line_recording_admits_and_summarizes(tmp_path):
    from scarecrow.recording_live_publication import _summary_saw
    from scarecrow.summarizer.generation import summary_events
    from scarecrow.summarizer.requests import MAX_VALUE_BYTES, digest
    from scarecrow.summarizer.stored_snapshot import (
        admission_events,
        admission_prompts,
    )

    store, session, job = synthetic(tmp_path)
    _long_recording(session, 10_000)
    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="v1", context_budget=None
    )
    value = admission.to_dict()
    assert value["rich_transcript"] == {"mode": "uncited", "reason": "source_capacity"}
    # The transcript is stored once: compact forms were used, with headroom.
    assert {"event_refs", "prompt_refs"} <= set(value)
    assert not {"events", "prompts"} & set(value)
    assert "entry_table" in value["snapshot"]
    assert len(admission.canonical_json) < 0.6 * MAX_VALUE_BYTES
    refs = [p for prompt in value["prompt_refs"] for p in prompt["user"]]
    assert sum(isinstance(p, int) for p in refs) == 10_000
    projection = store.snapshot_for_job("synthetic", 0).to_dict()
    raw = (session / "transcript.jsonl").read_bytes()
    assert admission_events(value) == summary_events(raw, projection, session)

    llm = FakeCompletion()
    outcome = generate_summary_version(
        store, admission, owner=ExistingOwner(llm), pdf_adapter=fake_pdf
    )
    assert outcome.code == "ok"
    sent = [call["messages"][1]["content"] for call in llm.calls]
    assert sent[: len(value["prompt_refs"])] == [
        p["user"] for p in admission_prompts(value)
    ]
    version = read_summary_version(session, "v1")
    selected = {
        "version_id": "v1",
        "manifest_digest": digest(version.manifest_json),
        "artifacts": version.manifest["artifacts"],
    }
    assert _summary_saw(selected, session, projection)
    assert version.manifest["artifacts"]["input.json"] == digest(
        admission.canonical_json
    )


def _projection_fixture():
    entry = {
        "entry_id": "line_0",
        "entry_type": "transcript",
        "is_deleted": False,
        "is_modified": False,
        "original_text": "same text",
        "text": "same text",
        "elapsed": 3.0,
        "source": "mic",
        "source_digest": "a" * 64,
        "timestamp": "t",
    }
    edited = {
        **entry,
        "entry_id": "line_1",
        "is_modified": True,
        "original_text": "before edit",
        "text": " after edit ",
        "source_digest": "b" * 64,
    }
    deleted = {**entry, "entry_id": "line_2", "is_deleted": True, "source_digest": ""}
    note = {"entry_id": "n", "entry_type": "note", "is_deleted": False, "text": "n"}
    return {"input_digest": "i", "entries": [entry, edited, deleted, note]}


def test_compact_forms_round_trip_exactly_or_stay_verbatim():
    from scarecrow.summarizer.stored_snapshot import (
        admission_events,
        admission_prompts,
        compact_events,
        compact_prompts,
        compact_snapshot,
        expand_snapshot,
    )

    projection = _projection_fixture()
    stored = compact_snapshot(projection)
    assert "entries" not in stored
    assert canonical(expand_snapshot(stored)["entries"]) == canonical(
        projection["entries"]
    )
    events = [
        # elapsed 3 (int) differs from the entry's 3.0: kept, not inherited.
        {"type": "transcript", "text": "same text", "elapsed": 3,
         "_source_entry_digest": "a" * 64, "_recording_projection_digest": "p"},
        {"type": "transcript", "text": " after edit ", "speaker": "Ann",
         "_source_entry_digest": "b" * 64, "_recording_projection_digest": "p"},
        {"type": "segment_boundary"},
    ]  # fmt: skip
    value = {"snapshot": stored, **compact_events(events, projection)}
    assert "event_refs" in value
    assert canonical(admission_events(value)) == canonical(events)
    prompts = [{"system": "s", "user": "same text\n[Ann]: after edit\nchunked same te"}]
    value.update(compact_prompts(prompts, projection))
    assert value["prompt_refs"][0]["user"] == [0, "\n[Ann]: ", 1, "\nchunked same te"]
    assert admission_prompts(value) == prompts
    # A shape the reference format cannot express is stored verbatim.
    odd = [{**events[0], "@": 1}]
    assert compact_events(odd, projection) == {"events": odd}


def _legacy_value(store, session, job, *, c11):
    """A literal pre-capacity admission: full events and prompt strings."""
    from scarecrow.summarizer.generation import summary_events

    projection = store.snapshot_for_job("synthetic", 0).to_dict()
    raw = (session / "transcript.jsonl").read_bytes()
    snapshot = dict(projection)
    if c11:  # C11 (18a3f426) dropped the plain-filter lists, kept entries
        snapshot.pop("effective_transcript")
        snapshot.pop("annotations")
    return {
        "admission_id": "legacy-c11" if c11 else "legacy-full",
        "recording_id": "synthetic",
        "expected_revision": 0,
        "snapshot": snapshot,
        "events": summary_events(raw, projection, session),
        "job": job.to_payload(),
        "context_budget": 4096,
        "context": "",
        "task_guidance": "",
        "template": None,
        "prompts": [{"system": "Summarize.", "user": "raw fixture"}],
        "synthesis_prompt": "Merge.",
    }


def test_old_format_admissions_still_load_and_generate(tmp_path):
    from scarecrow.native_runtime.summary_admission import (
        load_admission,
        persist_admission,
    )
    from scarecrow.summarizer.generation import GenerationAdmission

    store, session, job = synthetic(tmp_path)
    for c11 in (False, True):
        value = _legacy_value(store, session, job, c11=c11)
        reference = persist_admission(store, GenerationAdmission(canonical(value)))
        admission = load_admission(store, "synthetic", reference)
        assert admission.to_dict() == value
        llm = FakeCompletion()
        outcome = generate_summary_version(
            store, admission, owner=ExistingOwner(llm), pdf_adapter=fake_pdf
        )
        assert outcome.code == "ok"
        assert llm.calls[0]["messages"][1]["content"] == "raw fixture"
        bundle = read_summary_version(session, value["admission_id"])
        assert bundle.manifest["binding_digest"] == admission.sha256
