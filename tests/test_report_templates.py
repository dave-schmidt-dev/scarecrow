"""Synthetic evidence for closed templates and source-grounded report prose."""

import json

import pytest

from scarecrow.recording_document import DocumentCorruptError
from scarecrow.report_templates.jobs import SYSTEM, freeze_template, model_request
from scarecrow.report_templates.render import grounded_sections, render_report
from scarecrow.report_templates.schema import (
    builtins,
    load_templates,
    validate_template,
)


def snapshot():
    transcript = {
        "entry_id": "speech1",
        "entry_type": "transcript",
        "text": "I will send the draft on Friday for 12 teams.",
        "speaker": "Alice",
        "elapsed": 1,
        "timestamp": "2026-10-14T15:30:00Z",
        "is_deleted": False,
    }
    note = {
        "entry_id": "note1",
        "entry_type": "note",
        "text": "Discuss launch plans.",
        "tag": "NOTE",
        "elapsed": 2,
    }
    context = {
        "entry_id": "context1",
        "entry_type": "note",
        "text": "private context secret",
        "tag": "CONTEXT",
        "elapsed": 0,
    }
    return {
        "entries": [transcript, note, context],
        "effective_transcript": [transcript],
        "annotations": [note, context],
        "summary_text": "unverified summary",
        "tasks": [],
        "participant_metadata": {
            "participants": [
                {
                    "name": "Alice",
                    "organization": "Synthetic Co",
                    "organizationRole": "host",
                }
            ]
        },
        "entry_voice_overrides": {"speech1": {"provenance": "human", "name": "Alice"}},
        "effective_mapping": {},
        "human_draft": {"private": "not model input"},
    }


def completion(*claims):
    return json.dumps({"sections": [{"id": "open_items", "claims": list(claims)}]})


def claim(text, *, refs=None, owner=None):
    return {"text": text, "source_refs": refs or ["speech1"], "owner": owner}


def test_builtin_meeting_headings_metadata_and_configured_cadence():
    template = builtins()[0]
    text, warnings, refs = render_report(
        snapshot(),
        template,
        completion(
            claim("I will send the draft on Friday for 12 teams.", owner="Alice")
        ),
        goal="Prepare launch",
        cadence=None,
    )
    body = text.decode()
    for title in (
        "Executive Summary",
        "Key Discussion Topics & Strategic Insights",
        "Open Items",
        "Meeting Cadence",
    ):
        assert "## " + title in body
    assert "2026-10-14" in body and "Alice · Synthetic Co · host" in body
    assert "Goal: Prepare launch" in body
    assert "## Meeting Cadence\n\nNot supplied" in body
    assert "Owner: Alice" in body
    assert not warnings and refs == ["speech1"]
    text, _, _ = render_report(
        snapshot(), template, completion(), cadence="Every other Tuesday"
    )
    assert b"Every other Tuesday" in text
    assert [item["label"] for item in builtins()] == [
        "Meeting Report",
        "Brief Recap",
        "Decisions and Actions",
        "External Call",
    ]


@pytest.mark.parametrize(
    "text",
    [
        "Bob will send the draft",
        "I will send the draft for 999 teams.",
        "I will send the draft on Monday",
    ],
)
def test_invented_name_number_and_claim_omitted_with_warning(text):
    rendered, warnings, refs = render_report(
        snapshot(), builtins()[0], completion(claim(text))
    )
    assert text.encode() not in rendered
    assert "unsupported_claim_omitted" in warnings
    assert refs == []


def test_only_human_grounded_labeled_owner_survives():
    data = snapshot()
    text = "I will send the draft on Friday for 12 teams."
    result, warnings, _ = grounded_sections(
        data, builtins()[0], completion(claim(text, owner="Bob"))
    )
    assert result["open_items"][0]["owner"] is None
    assert warnings == ["unsupported_owner_omitted"]
    data["entry_voice_overrides"] = {}
    result, warnings, _ = grounded_sections(
        data, builtins()[0], completion(claim(text, owner="Alice"))
    )
    assert result["open_items"][0]["owner"] is None
    assert warnings == ["unsupported_owner_omitted"]


def test_context_and_private_state_excluded_from_model_and_report():
    data = snapshot()
    _, prompt = model_request(
        {"template": freeze_template(builtins()[0]), "snapshot": data, "system": SYSTEM}
    )
    assert "private context secret" not in prompt
    assert "not model input" not in prompt
    assert "unverified summary" not in prompt
    assert "Discuss launch plans." in prompt
    text, warnings, _ = render_report(
        data,
        builtins()[0],
        completion(claim("private context secret", refs=["context1"])),
    )
    assert b"private context secret" not in text
    assert warnings == ["unsupported_claim_omitted"]


def test_canonical_journal_exclusion_and_split_visibility_never_expose_parent_text():
    data = snapshot()
    parent = data["entries"][0]
    parent["text"] = "Visible public words. Hidden original private phrase."
    parent["source_digest"] = "a" * 64
    hidden = {
        **parent,
        "entry_id": "excluded",
        "text": "Journal excluded private words.",
    }
    data["entries"].append(hidden)
    child = {
        **parent,
        "entry_id": "speech1:split:visible",
        "parent_entry_id": "speech1",
        "text": "Visible public words.",
    }
    data["effective_transcript"] = [child]
    _, prompt = model_request(
        {"template": freeze_template(builtins()[0]), "snapshot": data, "system": SYSTEM}
    )
    assert "Visible public words." in prompt
    assert "Hidden original private phrase" not in prompt
    assert "Journal excluded private words" not in prompt
    text, warnings, refs = render_report(
        data,
        builtins()[0],
        completion(
            claim("Hidden original private phrase.", refs=["speech1"]),
            claim("Journal excluded private words.", refs=["excluded"]),
            claim("Visible public words.", refs=[child["entry_id"]], owner="Alice"),
        ),
    )
    assert b"Hidden original" not in text and b"Journal excluded" not in text
    assert b"Visible public words." in text and b"Owner: Alice" in text
    assert refs == [child["entry_id"]]
    assert warnings == ["unsupported_claim_omitted"]


def test_owner_requires_same_source_that_supports_task_text():
    data = snapshot()
    bob = {
        **data["entries"][0],
        "entry_id": "bob",
        "speaker": "Bob",
        "text": "I will review the budget.",
    }
    data["entries"].append(bob)
    data["effective_transcript"].append(bob)
    data["entry_voice_overrides"]["bob"] = {"provenance": "human", "name": "Bob"}
    result, warnings, refs = grounded_sections(
        data,
        builtins()[0],
        completion(
            claim(
                "I will send the draft on Friday for 12 teams.",
                refs=["speech1", "bob"],
                owner="Bob",
            )
        ),
    )
    assert result["open_items"][0]["owner"] is None
    assert result["open_items"][0]["source_refs"] == ["speech1"]
    assert warnings == ["unsupported_owner_omitted"] and refs == ["speech1"]


def test_declarative_custom_files_are_bounded_and_do_not_override_builtins(tmp_path):
    directory = tmp_path / ".report-templates"
    directory.mkdir()
    custom = {
        "schema_version": 1,
        "id": "review",
        "label": "Review",
        "sections": [{"id": "notes", "title": "Notes"}],
    }
    (directory / "custom.json").write_text(json.dumps(custom))
    assert load_templates(tmp_path)[-1] == custom
    custom["execute"] = "not executable"
    with pytest.raises(ValueError):
        validate_template(custom)
    (directory / "custom.json").write_text(json.dumps(builtins()[0]))
    with pytest.raises(ValueError):
        load_templates(tmp_path)


def test_custom_template_symlink_and_capacity_rejected(tmp_path):
    directory = tmp_path / ".report-templates"
    directory.mkdir()
    target = tmp_path / "outside.json"
    target.write_text(json.dumps(builtins()[0]))
    (directory / "custom.json").symlink_to(target)
    with pytest.raises(OSError):
        load_templates(tmp_path)
    (directory / "custom.json").unlink()
    (directory / "custom.json").write_bytes(b" " * 16385)
    with pytest.raises(DocumentCorruptError):
        load_templates(tmp_path)


def test_negation_stripped_fragment_is_not_a_grounded_statement():
    data = snapshot()
    data["effective_transcript"][0]["text"] = (
        "Do not spend 99 dollars. Keep the current budget."
    )
    text, warnings, _ = render_report(
        data, builtins()[0], completion(claim("spend 99 dollars."))
    )
    assert b"- spend 99 dollars." not in text
    assert warnings == ["unsupported_claim_omitted"]
