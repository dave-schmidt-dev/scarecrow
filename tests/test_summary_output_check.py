"""Post-stop output contract (round-2 audit C5, C8), synthetic fixtures only."""

from __future__ import annotations

import sys
from pathlib import Path

from scarecrow.html_report import render_session_report
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.output_check import last_call_truncated, missing_sections
from scarecrow.summarizer.requests import RequestJournal
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from report import extract_action_items, extract_first_summary_para

GOOD = "## Summary\n\nFine.\n\n## Key Points\n- one\n"


class FinishCompletion(FakeCompletion):
    """Fake GGUF completion that reports a finish reason."""

    def __init__(self, outputs, finish_reason):
        super().__init__(outputs=outputs)
        self.finish_reason = finish_reason

    def create_chat_completion(self, **kwargs):
        response = super().create_chat_completion(**kwargs)
        response["choices"][0]["finish_reason"] = self.finish_reason
        return response


def _run(tmp_path, llm, *, template=None, admission_id="v1"):
    store, session, job = synthetic(tmp_path)
    admission = admit_generation(
        store,
        "synthetic",
        0,
        job,
        admission_id=admission_id,
        context_budget=4096,
        template=template,
    )
    outcome = generate_summary_version(
        store, admission, owner=ExistingOwner(llm), pdf_adapter=fake_pdf
    )
    journal = RequestJournal(session / "summary_requests" / f"{admission_id}.jsonl")
    return session, outcome, journal.read()


def test_truncated_completion_is_not_published(tmp_path):
    session, outcome, records = _run(tmp_path, FinishCompletion([GOOD], "length"))
    assert outcome.code == "truncated_output" and outcome.version is None
    assert not (session / "summary_versions" / "v1").exists()
    completed = [r for r in records if r["kind"] == "call_completed"]
    assert completed[-1]["finish_reason"] == "length"
    assert records[-1]["kind"] == "failed"
    assert records[-1]["code"] == "truncated_output"


def test_completed_reply_records_finish_reason_and_publishes(tmp_path):
    _session, outcome, records = _run(tmp_path, FinishCompletion([GOOD], "stop"))
    assert outcome.code == "ok"
    completed = [r for r in records if r["kind"] == "call_completed"]
    assert completed[-1]["finish_reason"] == "stop"


def test_reply_without_summary_section_fails_with_its_own_code(tmp_path):
    _session, outcome, records = _run(
        tmp_path, FakeCompletion(outputs=["## Key Points\n- only bullets"])
    )
    assert outcome.code == "missing_sections" and outcome.version is None
    assert records[-1]["code"] == "missing_sections"


def test_section_names_match_case_insensitively(tmp_path, caplog):
    reply = "## summary\n\nLower case.\n\n## KEY POINTS:\n- one\n"
    _session, outcome, _records = _run(tmp_path, FakeCompletion(outputs=[reply]))
    assert outcome.code == "ok"
    assert "lacks expected sections" not in caplog.text


def test_missing_key_points_is_warned_not_failed(tmp_path, caplog):
    reply = "## Summary\n\nNo bullets here.\n"
    _session, outcome, _records = _run(tmp_path, FakeCompletion(outputs=[reply]))
    assert outcome.code == "ok"
    assert "lacks expected sections: Key Points" in caplog.text


def test_custom_template_defines_its_own_sections(tmp_path):
    template = "Write an overview.\n{summary_guidance}\n{key_points_guidance}"
    reply = "## Overview\n\nTemplate-shaped output.\n"
    _session, outcome, _records = _run(
        tmp_path, FakeCompletion(outputs=[reply]), template=template
    )
    assert outcome.code == "ok"


def test_truncation_only_counts_calls_after_the_latest_owner_request():
    earlier = [
        {"kind": "owner_request"},
        {"kind": "call_completed", "finish_reason": "length"},
        {"kind": "owner_request"},
    ]
    assert not last_call_truncated(earlier)
    assert last_call_truncated(
        [*earlier, {"kind": "call_completed", "finish_reason": "length"}]
    )
    # A retry that finished normally supersedes a truncated first attempt.
    assert not last_call_truncated(
        [
            {"kind": "owner_request"},
            {"kind": "call_completed", "finish_reason": "length"},
            {"kind": "call_completed", "finish_reason": "stop"},
        ]
    )
    assert missing_sections("## SUMMARY\ntext") == []


def test_html_report_and_weekly_report_read_headings_case_insensitively(tmp_path):
    text = (
        "## summary\n\nLower-case summary paragraph.\n\n"
        "## key points\n- a point\n\n## action items\n- [ ] Lower-case task\n"
    )
    render_session_report(tmp_path, summary_md_text=text, events=[], stats={})
    html = (tmp_path / "summary.html").read_text()
    assert "Lower-case summary paragraph." in html
    assert "Lower-case task" in html
    summary_md = tmp_path / "summary.md"
    summary_md.write_text(text)
    assert extract_action_items(summary_md) == ["Lower-case task"]
    assert extract_first_summary_para(summary_md) == "Lower-case summary paragraph."
