"""Version exports honour PDF_REPORT_ENABLED (round-2 audit C13), synthetic only."""

from __future__ import annotations

import json

from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.versions import read_summary_version
from tests.test_summary_requests import ExistingOwner, FakeCompletion, synthetic


def test_disabled_pdf_is_an_explicit_unavailable_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr("scarecrow.config.PDF_REPORT_ENABLED", False)

    def forbidden_pdf(*_args, **_kwargs):
        raise AssertionError("PDF renderer must not run when disabled")

    monkeypatch.setattr("scarecrow.pdf_report.render_pdf", forbidden_pdf)
    store, session, job = synthetic(tmp_path)
    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="v1", context_budget=4096
    )
    outcome = generate_summary_version(
        store, admission, owner=ExistingOwner(FakeCompletion())
    )
    assert outcome.code == "ok"
    bundle = session / "summary_versions" / "v1"
    assert not (bundle / "summary.pdf").exists()
    manifest = json.loads((bundle / "manifest.json").read_text())
    assert manifest["derivatives"]["summary.pdf"] == {
        "available": False,
        "code": "pdf_disabled",
    }
    assert manifest["derivatives"]["summary.html"]["available"] is True
    assert read_summary_version(session, "v1").version_id == "v1"


def test_pdf_failure_log_names_the_exception_type(tmp_path, caplog):
    store, _session, job = synthetic(tmp_path)

    def broken_pdf(_html, _pdf):
        raise OSError("synthetic pdf failure")

    admission = admit_generation(
        store, "synthetic", 0, job, admission_id="v1", context_budget=4096
    )
    outcome = generate_summary_version(
        store, admission, owner=ExistingOwner(FakeCompletion()), pdf_adapter=broken_pdf
    )
    assert outcome.code == "ok"
    assert "pdf_failed OSError" in caplog.text
    assert "synthetic pdf failure" not in caplog.text
