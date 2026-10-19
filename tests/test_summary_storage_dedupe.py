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
