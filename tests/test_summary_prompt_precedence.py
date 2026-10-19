"""Task-prompt precedence and frozen edit context (round-2 audit C4, C9)."""

from __future__ import annotations

from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.live_draft import _INSTRUCTION
from scarecrow.summarizer.prompts import _TASK_PRECEDENCE, _build_prompt
from scarecrow.summarizer.stored_snapshot import admission_prompts
from scarecrow.summarizer.targeted_edits import admit_targeted_edit
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)

EVENTS = [
    {"type": "transcript", "text": "We agreed to ship on Friday."},
    {"type": "note", "tag": "TASK", "text": "Send the release notes"},
]
GUIDANCE = (
    "\n\nValidated action items:\nThe user reviewed the task list for this "
    "session. Use EXACTLY the items below.\n\n- [ ] Send the release notes"
)
DRAFT = "Live notes draft (synthetic):\nOverview: release\n\n" + _INSTRUCTION


def test_validated_tasks_take_precedence_over_draft_and_base_rules():
    system, _user, _ = _build_prompt(EVENTS, task_guidance=GUIDANCE, live_draft=DRAFT)
    precedence = system.index(_TASK_PRECEDENCE)
    assert precedence > system.index("Validated action items")
    assert precedence > system.index(DRAFT)
    assert system.count(_TASK_PRECEDENCE) == 1


def test_prompt_without_guidance_has_no_precedence_and_is_unchanged():
    plain, _user, _ = _build_prompt(EVENTS)
    assert _TASK_PRECEDENCE not in plain
    drafted, _user, _ = _build_prompt(EVENTS, live_draft=DRAFT)
    assert _TASK_PRECEDENCE not in drafted
    assert drafted == plain + "\n\n" + DRAFT


def test_live_draft_correction_note_stays_inside_the_summary_section():
    assert "Corrected from live notes:" in _INSTRUCTION
    assert "## Summary section" in _INSTRUCTION
    assert "final line" not in _INSTRUCTION
    system, _user, _ = _build_prompt(EVENTS, live_draft=DRAFT)
    # The base contract still allows exactly three sections; the note is no
    # longer a fourth block the model has to drop.
    assert "Output ONLY the three sections above." in system


def test_synthesis_prompt_carries_the_same_precedence(tmp_path):
    store, _session, job = synthetic(tmp_path, segments=True)
    value = admit_generation(
        store,
        "synthetic",
        0,
        job,
        admission_id="seg",
        context_budget=4096,
        task_guidance=GUIDANCE,
        live_draft=DRAFT,
    ).to_dict()
    assert value["synthesis_prompt"].count(_TASK_PRECEDENCE) == 1
    assert all(
        p["system"].count(_TASK_PRECEDENCE) == 1 for p in admission_prompts(value)
    )


def test_targeted_edit_uses_only_the_frozen_permanent_context(tmp_path, monkeypatch):
    live = tmp_path / "permanent-context.md"
    live.write_text("LIVE-CONTEXT-ON-DISK")
    monkeypatch.setattr(
        "scarecrow.summarizer.prompts._permanent_context_path", lambda: live
    )
    store, session, job = synthetic(tmp_path)
    parent = generate_summary_version(
        store,
        admit_generation(
            store,
            "synthetic",
            0,
            job,
            admission_id="parent",
            context_budget=4096,
            context="FROZEN-CONTEXT",
        ),
        owner=ExistingOwner(FakeCompletion()),
        pdf_adapter=fake_pdf,
    ).version
    child = admit_targeted_edit(
        store,
        "synthetic",
        0,
        job,
        ["Fix the date"],
        parent_path=session / "summary_versions" / parent.version_id / "summary.md",
        admission_id="edit",
        context_budget=4096,
        context="FROZEN-CONTEXT",
    ).to_dict()
    system = admission_prompts(child)[0]["system"]
    assert system.count("FROZEN-CONTEXT") == 1
    assert "LIVE-CONTEXT-ON-DISK" not in system
