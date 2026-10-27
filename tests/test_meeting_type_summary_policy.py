"""Recording-bound meeting priorities reach every synthetic summary request."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scarecrow import live_summary as live_summary_module
from scarecrow.live_summary import (
    PASS_A_SYSTEM_UNATTRIBUTED,
    PASS_B_SYSTEM,
    LiveSummaryScheduler,
)
from scarecrow.live_summary_sections import CONTEXT_REBASE_SYSTEM
from scarecrow.meeting_types import summary_policy
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.prompts import _targeted_edit_prompt
from scarecrow.summarizer.stored_snapshot import admission_prompts
from scarecrow.summarizer.targeted_edits import (
    admit_targeted_edit,
    apply_targeted_edits,
)
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)


def _sections(overview: str = "") -> dict:
    return {
        "overview": overview,
        "key_points": [],
        "decisions": [],
        "action_items": [],
        "open_questions": [],
    }


class CapturingChild:
    pid = 41821

    def __init__(self, responses: list[str]) -> None:
        self.responses = list(responses)
        self.prompts: list[tuple[str, str]] = []
        self.closed = False

    def generate(
        self, system: str, prompt: str, *, timeout: float | None = None
    ) -> str:
        self.prompts.append((system, prompt))
        return self.responses.pop(0)

    def close(self) -> None:
        self.closed = True


class ManualScheduler(LiveSummaryScheduler):
    """Use begin() without starting a polling loop in a unit test."""

    def _run(self) -> None:
        return


def _live_event(meeting_type: str | None) -> dict:
    start = {"type": "session_start", "schema_version": 1}
    if meeting_type is not None:
        start["meeting_type"] = meeting_type
    return start


@pytest.mark.parametrize("meeting_type", [None, "class", "work"])
def test_live_passes_freeze_type_and_apply_policy_to_all_request_kinds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, meeting_type: str | None
) -> None:
    directory = tmp_path / "live"
    directory.mkdir()
    events = [
        _live_event(meeting_type),
        {"type": "transcript", "text": "One two three.", "source": "mic", "elapsed": 1},
        {
            "type": "note",
            "tag": "TASK",
            "text": "Prepare the follow-up.",
            "annotation_id": "task-1",
        },
    ]
    (directory / "transcript.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )
    child = CapturingChild(
        [
            json.dumps(
                {
                    "overview_add": "",
                    **{
                        key: []
                        for key in (
                            "key_points",
                            "decisions",
                            "action_items",
                            "open_questions",
                        )
                    },
                }
            ),
            json.dumps(_sections()),
            "invalid context output",
        ]
    )
    scheduler = ManualScheduler(
        gguf_path=Path("synthetic.gguf"),
        spawn_fn=lambda _path: child,
        signal_fn=lambda _pid, _signal: None,
        poll_interval=60,
    )
    scheduler.begin(directory)
    try:
        expected_type = meeting_type or "general"
        assert scheduler._meeting_type == expected_type
        # The first durable event is read only at begin; later prompts use its snapshot.
        monkeypatch.setattr(
            live_summary_module,
            "meeting_type_from_events",
            lambda _events: pytest.fail("live scheduler reread meeting type"),
        )
        scheduler._read_transcript()
        assert scheduler._run_pass_a(
            scheduler._generation, None, list(scheduler._pending_lines)
        )
        scheduler._update_display(scheduler._generation)
        scheduler._annotation_events.append(
            {
                "type": "note",
                "tag": "CONTEXT",
                "text": "Class or work context.",
                "annotation_id": "context-1",
            }
        )
        scheduler._rebase_context(scheduler._generation)

        policy = summary_policy(expected_type)
        assert len(child.prompts) == 3
        expected_systems = (
            PASS_A_SYSTEM_UNATTRIBUTED,
            PASS_B_SYSTEM,
            CONTEXT_REBASE_SYSTEM,
        )
        for (system, _prompt), base in zip(
            child.prompts, expected_systems, strict=True
        ):
            if policy:
                assert system.startswith(base)
                assert policy in system
            else:
                assert system == base
    finally:
        scheduler.end()


def _recording(root: Path, meeting_type: str | None, *, segments: bool = True):
    root.mkdir()
    store, session, job = synthetic(root, segments=segments)
    start = {"type": "session_start", "schema_version": 1}
    if meeting_type is not None:
        start["meeting_type"] = meeting_type
    events = [
        start,
        {"type": "transcript", "text": "First synthetic segment.", "source": "sys"},
        {"type": "note", "tag": "TASK", "text": "Review the study plan."},
    ]
    if segments:
        events.extend(
            [
                {"type": "segment_boundary"},
                {
                    "type": "transcript",
                    "text": "Second synthetic segment.",
                    "source": "mic",
                },
            ]
        )
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events), encoding="utf-8"
    )
    return store, session, job


def _admission(store, job, *, admission_id: str):
    return admit_generation(
        store,
        "synthetic",
        0,
        job,
        admission_id=admission_id,
        context_budget=8192,
    )


@pytest.mark.parametrize("meeting_type", ["class", "work"])
def test_final_segment_and_synthesis_requests_use_admitted_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, meeting_type: str
) -> None:
    store, _session, job = _recording(tmp_path / meeting_type, meeting_type)
    admission = _admission(store, job, admission_id=f"{meeting_type}-final")
    value = admission.to_dict()
    policy = summary_policy(meeting_type)
    assert value["meeting_type"] == meeting_type
    assert len(admission_prompts(value)) == 2
    assert all(policy in prompt["system"] for prompt in admission_prompts(value))
    assert policy in value["synthesis_prompt"]

    # A changed policy source after admission cannot alter any provider request.
    monkeypatch.setattr(
        "scarecrow.summarizer.prompts.summary_policy",
        lambda _meeting_type: "MUTATED CURRENT POLICY",
    )
    owner = ExistingOwner(FakeCompletion())
    outcome = generate_summary_version(
        store, admission, owner=owner, pdf_adapter=fake_pdf
    )
    assert outcome.code == "ok" and outcome.version is not None
    provider_systems = [
        message["content"]
        for call in owner.llm.calls
        for message in call["messages"]
        if message["role"] == "system"
    ]
    assert provider_systems
    assert all(policy in system for system in provider_systems)
    assert all("MUTATED CURRENT POLICY" not in system for system in provider_systems)


def test_general_and_legacy_missing_type_keep_final_prompts_byte_identical(
    tmp_path: Path,
) -> None:
    missing_store, _missing_session, missing_job = _recording(
        tmp_path / "missing", None
    )
    general_store, _general_session, general_job = _recording(
        tmp_path / "general", "general"
    )
    missing = _admission(missing_store, missing_job, admission_id="missing")
    explicit = _admission(general_store, general_job, admission_id="explicit")
    missing_value, explicit_value = missing.to_dict(), explicit.to_dict()
    assert "meeting_type" not in missing_value
    assert "meeting_type" not in explicit_value
    assert (
        missing_value["snapshot"]["source_digest"]
        != explicit_value["snapshot"]["source_digest"]
    )
    assert admission_prompts(missing_value) == admission_prompts(explicit_value)
    assert missing_value["synthesis_prompt"] == explicit_value["synthesis_prompt"]


@pytest.mark.parametrize("meeting_type", ["class", "work"])
def test_targeted_correction_uses_and_freezes_parent_recording_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, meeting_type: str
) -> None:
    store, session, job = _recording(
        tmp_path / "correction", meeting_type, segments=False
    )
    (session / "summary.md").write_text("## Summary\nPrior synthetic notes.\n")
    admission = admit_targeted_edit(
        store,
        "synthetic",
        0,
        job,
        ["Correct the study date."],
        parent_path=session / "summary.md",
        admission_id=f"{meeting_type}-correction",
        context_budget=8192,
    )
    policy = summary_policy(meeting_type)
    assert admission.to_dict()["meeting_type"] == meeting_type
    assert policy in admission_prompts(admission.to_dict())[0]["system"]
    general_prompt = _targeted_edit_prompt("Body", ["Round"])
    assert (
        _targeted_edit_prompt("Body", ["Round"], meeting_type="general")
        == general_prompt
    )
    monkeypatch.setattr(
        "scarecrow.summarizer.prompts.summary_policy",
        lambda _meeting_type: "MUTATED CURRENT POLICY",
    )
    owner = ExistingOwner(FakeCompletion())
    result = apply_targeted_edits(
        session,
        ["Correct the study date."],
        store=store,
        admission=admission,
        owner=owner,
        pdf_adapter=fake_pdf,
    )
    assert result is not None
    system = next(
        message["content"]
        for message in owner.llm.calls[0]["messages"]
        if message["role"] == "system"
    )
    assert policy in system
    assert "MUTATED CURRENT POLICY" not in system


def test_generation_inputs_use_changed_meeting_type_from_events(
    tmp_path: Path,
) -> None:
    root = tmp_path / "changed-type"
    root.mkdir()
    store, session, job = synthetic(root, segments=False)
    events = [
        {"type": "session_start", "schema_version": 1, "meeting_type": "general"},
        {"type": "transcript", "text": "First synthetic segment.", "source": "sys"},
        {"type": "meeting_type", "meeting_type": "class", "elapsed": 10},
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8"
    )
    admission = _admission(store, job, admission_id="class-after-change")
    value = admission.to_dict()
    assert value["meeting_type"] == "class"
    policy = summary_policy("class")
    assert any(policy in prompt["system"] for prompt in admission_prompts(value))
