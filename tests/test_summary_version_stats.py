"""Immutable versions keep generation stats (round-2 audit C7), synthetic only."""

from __future__ import annotations

from scarecrow.summarizer.footer import FOOTER_MARKER, _parse_footer_stats
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.stored_snapshot import admission_prompts
from scarecrow.summarizer.targeted_edits import admit_targeted_edit
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)


def _generate(store, admission):
    return generate_summary_version(
        store, admission, owner=ExistingOwner(FakeCompletion()), pdf_adapter=fake_pdf
    ).version


def test_generated_version_records_footer_and_html_data_band(tmp_path):
    store, session, job = synthetic(tmp_path)
    version = _generate(
        store,
        admit_generation(
            store, "synthetic", 0, job, admission_id="v1", context_budget=4096
        ),
    )
    bundle = session / "summary_versions" / "v1"
    text = (bundle / "summary.md").read_text()
    assert text.count(FOOTER_MARKER) == 1
    stats = _parse_footer_stats(text)
    assert stats["model"] == "synthetic.gguf"
    assert stats["total_tokens"] == 12
    assert stats["summary_words"] == 4  # "## Summary Synthetic summary."
    assert stats["transcript_words"] > 0
    assert "summarize_seconds" in stats
    html = (bundle / "summary.html").read_text()
    assert "<dt>Model</dt><dd>synthetic.gguf</dd>" in html
    assert "<dt>Tokens</dt><dd>12</dd>" in html
    assert version.version_id == "v1"


def test_segmented_version_sums_tokens_and_counts_segments(tmp_path):
    store, session, job = synthetic(tmp_path, segments=True)
    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="seg", context_budget=4096
    )
    n_prompts = len(admission_prompts(admission.to_dict()))
    assert n_prompts > 1
    _generate(store, admission)
    text = (session / "summary_versions" / "seg" / "summary.md").read_text()
    stats = _parse_footer_stats(text)
    # One call per segment plus one synthesis call, 12 tokens each.
    assert stats["total_tokens"] == 12 * (n_prompts + 1)
    assert stats["n_segments"] == n_prompts


def test_targeted_edit_keeps_exactly_the_parent_footer(tmp_path):
    store, session, job = synthetic(tmp_path)
    _generate(
        store,
        admit_generation(
            store, "synthetic", 0, job, admission_id="parent", context_budget=4096
        ),
    )
    parent_path = session / "summary_versions" / "parent" / "summary.md"
    parent_footer = parent_path.read_text().split("\n\n---\n", 1)[1]
    child = admit_targeted_edit(
        store,
        "synthetic",
        0,
        job,
        ["Fix the date"],
        parent_path=parent_path,
        admission_id="edit",
        context_budget=4096,
    )
    _generate(store, child)
    text = (session / "summary_versions" / "edit" / "summary.md").read_text()
    assert text.count(FOOTER_MARKER) == 1
    assert text.endswith(parent_footer)
