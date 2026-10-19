"""Real HTML renderer and deterministic PDF adapter use the same frozen version."""

import hashlib

import pytest

from scarecrow.html_report import render_session_report
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.stored_snapshot import admission_events
from tests.test_summary_requests import ExistingOwner, FakeCompletion, synthetic


@pytest.mark.parametrize("failure", [None, "pdf", "html", "print"])
def test_exports_bind_exact_inputs_and_exclude_failed_derivatives(tmp_path, failure):
    store, session, job = synthetic(tmp_path)
    originals = {p: p.read_bytes() for p in session.iterdir() if p.is_file()}
    calls = []
    pdf_inputs = []

    def renderer(directory, **kwargs):
        calls.append(kwargs)
        result = render_session_report(directory, **kwargs)
        if (failure == "html" and not kwargs["print_mode"]) or (
            failure == "print" and kwargs["print_mode"]
        ):
            raise RuntimeError("private render payload")
        return result

    def pdf_adapter(html, pdf):
        pdf_inputs.append(html.read_bytes())
        pdf.write_bytes(b"synthetic PDF:" + html.read_bytes())
        return failure != "pdf"

    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="v1", context_budget=4096
    )
    outcome = generate_summary_version(
        store,
        admission,
        owner=ExistingOwner(FakeCompletion()),
        html_renderer=renderer,
        pdf_adapter=pdf_adapter,
    )
    assert outcome.code == "ok"
    manifest = outcome.version.manifest
    provenance = manifest["provenance"]
    bundle = session / "summary_versions/v1"
    assert all(call["summary_md_text"] == outcome.version.summary for call in calls)
    assert all(
        call["events"] == admission_events(admission.to_dict()) for call in calls
    )
    assert (
        provenance["summary_digest"]
        == hashlib.sha256(outcome.version.summary_bytes).hexdigest()
    )
    for name, receipt in manifest["derivatives"].items():
        if receipt["available"]:
            assert receipt["sha256"] == manifest["artifacts"][name]
            assert all(receipt[key] == value for key, value in provenance.items())
        else:
            assert name not in manifest["artifacts"]
            assert not (bundle / name).exists()
            assert "sha256" not in receipt and "path" not in receipt
    if failure != "print":
        assert pdf_inputs == [(bundle / "summary.print.html").read_bytes()]
    else:
        assert pdf_inputs == []
    if failure != "html":
        assert b"Synthetic summary" in (bundle / "summary.html").read_bytes()
    assert all(path.read_bytes() == raw for path, raw in originals.items())


def test_reexport_publishes_child_and_never_renders_completed_bundle(tmp_path):
    from scarecrow.summarizer import render_html_and_pdf_from_disk
    from scarecrow.summarizer.postprocess import render_version_exports
    from scarecrow.summarizer.targeted_edits import reexport_summary_version
    from scarecrow.summarizer.versions import list_summary_versions
    from tests.test_summary_requests import fake_pdf

    store, session, job = synthetic(tmp_path)
    owner = ExistingOwner(FakeCompletion())
    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="parent", context_budget=4096
    )
    first = generate_summary_version(
        store, admission, owner=owner, pdf_adapter=fake_pdf
    )
    bundle = session / "summary_versions/parent"
    originals = {p: p.read_bytes() for p in bundle.iterdir()}
    calls = []

    def renderer(directory, **kwargs):
        assert directory != bundle
        calls.append(kwargs)
        return render_session_report(directory, **kwargs)

    assert not render_html_and_pdf_from_disk(session)
    with pytest.raises(ValueError, match="fresh_export"):
        render_version_exports(
            bundle,
            summary_text="bad",
            events=[],
            stats={},
            provenance={},
            html_renderer=renderer,
        )
    child = reexport_summary_version(
        store,
        "synthetic",
        "parent",
        expected_revision=0,
        admission_id="export",
        html_renderer=renderer,
        pdf_adapter=fake_pdf,
    )
    assert child.version.manifest["origin"] == "export"
    assert child.version.manifest["parent"]["version_id"] == "parent"
    assert (
        child.version.manifest["input_digest"] == first.version.manifest["input_digest"]
    )
    assert child.version.summary_bytes == first.version.summary_bytes
    assert (
        child.version.manifest["provenance"]["request_digest"]
        == first.version.manifest["provenance"]["request_digest"]
    )
    assert len(calls) == 2 and len(owner.llm.calls) == 1
    assert len(list_summary_versions(session)) == 2
    assert len(calls) == 2
    assert all(p.read_bytes() == raw for p, raw in originals.items())


def test_explicit_sync_binds_selected_identity_and_rejects_stale_or_failed(tmp_path):
    from scarecrow.summarizer.generation import GenerationOutcome
    from scarecrow.summarizer.postprocess import sync_selected_version
    from tests.test_summary_requests import fake_pdf

    store, _session, job = synthetic(tmp_path)
    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="selected", context_budget=4096
    )
    outcome = generate_summary_version(
        store,
        admission,
        owner=ExistingOwner(FakeCompletion()),
        select=True,
        pdf_adapter=fake_pdf,
    )
    sent = []

    def sink(identity, raw):
        sent.append((identity, raw))

    assert not sync_selected_version(store, "synthetic", outcome, sink=sink)
    assert sync_selected_version(store, "synthetic", outcome, sink=sink, enabled=True)
    assert sent[0][0]["version_id"] == "selected"
    assert sent[0][0]["input_digest"] == outcome.version.manifest["input_digest"]
    assert sent[0][0]["summary_digest"] == hashlib.sha256(sent[0][1]).hexdigest()
    assert not sync_selected_version(
        store,
        "synthetic",
        GenerationOutcome(outcome.version, "unselected", "ok"),
        sink=sink,
        enabled=True,
    )
    assert not sync_selected_version(
        store,
        "synthetic",
        GenerationOutcome(outcome.version, "selected", "failed"),
        sink=sink,
        enabled=True,
    )
    snapshot = store.snapshot_for_job("synthetic", 1)
    entry = snapshot["entries"][0]
    store.apply_edits(
        "synthetic",
        edits=[
            {
                "entry_id": entry["entry_id"],
                "expected_digest": entry["source_digest"],
                "text": "new correction",
            }
        ],
        mutation_id="change",
        expected_revision=1,
        expected_source_sha256=snapshot["source_digest"],
    )
    assert not sync_selected_version(
        store, "synthetic", outcome, sink=sink, enabled=True
    )
    assert len(sent) == 1
