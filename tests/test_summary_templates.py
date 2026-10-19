"""One-pass allowlisted templates: pre-admission rejection and no expansion."""

import pytest

from scarecrow.components.settings_store import SettingsStore
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.prompts import _SYSTEM_PROMPT_TEMPLATE, _scale_prompt
from scarecrow.summarizer.stored_snapshot import admission_prompts
from scarecrow.summarizer.templates import render_template, validate_template
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)

VALUES = {"summary_guidance": "SG", "key_points_guidance": "KG"}


def test_default_template_matches_legacy_rendering():
    legacy = _SYSTEM_PROMPT_TEMPLATE.format(
        summary_guidance="1-2 short paragraphs: what was discussed, decided, "
        "or accomplished.",
        key_points_guidance="3-5 bullets.",
    )
    assert _scale_prompt(10) == legacy


@pytest.mark.parametrize(
    ("template", "code"),
    [
        ("", "template_blank"),
        (" \n\t", "template_blank"),
        ("{summary_guidance} {nope}", "template_unknown_variable"),
        ("{summary_guidance.__class__}", "template_stray_brace"),
        ("{summary_guidance", "template_stray_brace"),
        ("}{summary_guidance}", "template_stray_brace"),
        ("{}", "template_unknown_variable"),
        ("no variables here", "template_no_variables"),
        ("{summary_guidance}" + "x" * 20000, "template_capacity"),
        (7, "template_invalid"),
    ],
)
def test_invalid_templates_fail_before_rendering(template, code):
    with pytest.raises(ValueError, match=code):
        validate_template(template)
    with pytest.raises(ValueError, match=code):
        render_template(template, VALUES)


def test_render_is_single_pass_and_values_never_expand():
    out = render_template(
        "A {summary_guidance} B {{key_points_guidance}} C {key_points_guidance}",
        {
            "summary_guidance": "{key_points_guidance}",
            "key_points_guidance": "{summary_guidance}",
        },
    )
    assert out == (
        "A {key_points_guidance} B {key_points_guidance} C {summary_guidance}"
    )


def test_invalid_template_rejected_before_any_admission_or_call(tmp_path):
    store, session, job = synthetic(tmp_path)
    owner = ExistingOwner(FakeCompletion())
    for bad in ("", "{unknown}", "{{only escaped}}"):
        with pytest.raises(ValueError, match="template_"):
            admit_generation(
                store,
                session.name,
                0,
                job,
                admission_id="bad",
                context_budget=4096,
                template=bad,
            )
    assert not (session / "summary_requests").exists()
    assert not (session / "summary_versions").exists()
    assert owner.jobs == [] and owner.llm.calls == []


def test_transcript_text_cannot_execute_or_expand_placeholders(tmp_path):
    store, session, job = synthetic(tmp_path)
    (session / "transcript.jsonl").write_text(
        '{"type":"transcript","text":"{summary_guidance} {unknown} {{x}} {0}",'
        '"source":"sys"}\n'
    )
    template = "TEMPLATE {summary_guidance} / {key_points_guidance}"
    admission = admit_generation(
        store,
        session.name,
        0,
        job,
        admission_id="inject",
        context_budget=4096,
        template=template,
    )
    prompt = admission_prompts(admission.to_dict())[0]
    assert prompt["user"] == "{summary_guidance} {unknown} {{x}} {0}"
    assert prompt["system"].startswith("TEMPLATE 1-2 short paragraphs")
    assert "{summary_guidance}" not in prompt["system"]
    assert admission.to_dict()["template"] == template


def test_stored_and_invoked_requests_use_the_admitted_template(tmp_path):
    store, session, job = synthetic(tmp_path)
    llm = FakeCompletion()
    template = "CUSTOM {summary_guidance} | {key_points_guidance}"
    admission = admit_generation(
        store,
        session.name,
        0,
        job,
        admission_id="custom",
        context_budget=4096,
        template=template,
    )
    version = generate_summary_version(
        store, admission, owner=ExistingOwner(llm), pdf_adapter=fake_pdf
    ).version
    from scarecrow.summarizer.inspection import read_version_requests

    entries = read_version_requests(session, version.version_id)
    assert [e["messages"] for e in entries] == [c["messages"] for c in llm.calls]
    assert entries[0]["messages"][0]["content"].startswith("CUSTOM ")


def test_template_store_validates_and_uses_revision_cas(tmp_path):
    state = tmp_path / "state"
    store = SettingsStore(project_root=tmp_path, state_root=state)
    assert store.template_snapshot() == (0, None)
    with pytest.raises(ValueError, match="template_unknown_variable"):
        store.save_template("{bad}", expected_revision=0)
    assert (
        store.save_template(
            "T {summary_guidance} {key_points_guidance}", expected_revision=0
        )
        == 1
    )
    with pytest.raises(ValueError, match="Stale"):
        store.save_template(None, expected_revision=0)
    assert store.save_template(None, expected_revision=1) == 2
    assert store.template_snapshot() == (2, None)


def test_component_settings_template_read_save_stale_and_invalid(tmp_path):
    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.runtime_protocol import RuntimeErrorCode

    store = SettingsStore(project_root=tmp_path, state_root=tmp_path / "state")
    runtime = RuntimeCoordinator(
        recordings_root=tmp_path, component_settings_store=store
    )
    generation = iter(range(1, 100))

    def send(**payload):
        return runtime.dispatch(
            {
                "command": "component_settings",
                "request_id": f"tpl-{next(generation)}",
                "payload": {"generation": next(generation), "deadline": 2, **payload},
            }
        )

    good = "G {summary_guidance} / {key_points_guidance}"
    try:
        read = send(template_action="read")
        assert read.ok, read
        assert read.payload["summary_template"] == {
            "status": "unchanged",
            "code": None,
            "revision": 0,
            "template": None,
        }
        saved = send(
            template_action="save", template=good, expected_template_revision=0
        )
        assert saved.payload["summary_template"]["status"] == "saved"
        assert saved.payload["summary_template"]["revision"] == 1
        stale = send(
            template_action="save", template=good + "x", expected_template_revision=0
        )
        assert stale.ok and stale.payload["summary_template"]["status"] == "stale"
        assert stale.payload["summary_template"]["template"] == good
        for bad, code in (
            ("{nope}", "template_unknown_variable"),
            ("  ", "template_blank"),
        ):
            rejected = send(
                template_action="save", template=bad, expected_template_revision=1
            )
            assert rejected.ok
            assert rejected.payload["summary_template"]["status"] == "rejected"
            assert rejected.payload["summary_template"]["code"] == code
            assert rejected.payload["summary_template"]["revision"] == 1
        assert store.template_snapshot() == (1, good)
        for malformed in (
            {"template_action": "bogus"},
            {"template_action": "save", "template": good},
            {"template_action": "save", "template": 5, "expected_template_revision": 1},
            {"template_action": "read", "extra": 1},
        ):
            result = send(**malformed)
            assert result.error_code == RuntimeErrorCode.INVALID_COMMAND
    finally:
        runtime.shutdown()
