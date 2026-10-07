"""Immutable publication, collision and selection/crash recovery regressions."""

import pytest

from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.requests import RequestJournal
from scarecrow.summarizer.versions import (
    list_summary_versions,
    publish_summary_version,
    read_summary_version,
)
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)


def admit(store, job, identity="v1", revision=0):
    return admit_generation(
        store, "synthetic", revision, job, admission_id=identity, context_budget=4096
    )


def test_generation_selection_duplicate_and_read_only_browsing(tmp_path):
    store, session, job = synthetic(tmp_path)
    originals = {p: p.read_bytes() for p in session.iterdir() if p.is_file()}
    owner = ExistingOwner(FakeCompletion())
    admission = admit(store, job)
    outcome = generate_summary_version(
        store, admission, owner=owner, select=True, pdf_adapter=fake_pdf
    )
    assert outcome.selection == "selected"
    assert store.snapshot_for_job("synthetic", 1).selected_summary_version_id == "v1"
    calls = len(owner.llm.calls)
    assert (
        generate_summary_version(store, admission, owner=owner, select=True) == outcome
    )
    assert read_summary_version(session, "v1") == outcome.version
    assert list_summary_versions(session) == (outcome.version,)
    assert len(owner.llm.calls) == calls
    assert all(p.read_bytes() == content for p, content in originals.items())
    with pytest.raises(ValueError, match="collision"):
        generate_summary_version(store, admit(store, job, revision=1), owner=owner)


def test_late_human_edit_preserves_good_bundle_unselected(tmp_path):
    store, session, job = synthetic(tmp_path)
    snapshot = store.snapshot_for_job("synthetic", 0)
    entry = snapshot["entries"][0]

    def edit():
        store.apply_edits(
            "synthetic",
            edits=[
                {
                    "entry_id": entry["entry_id"],
                    "expected_digest": entry["source_digest"],
                    "text": "late human edit",
                }
            ],
            mutation_id="edit",
            expected_revision=0,
            expected_source_sha256=snapshot["source_digest"],
        )

    owner = ExistingOwner(FakeCompletion(hook=edit))
    outcome = generate_summary_version(
        store, admit(store, job), owner=owner, select=True, pdf_adapter=fake_pdf
    )
    assert outcome.selection == "unselected"
    assert read_summary_version(session, "v1") == outcome.version
    assert store.snapshot_for_job("synthetic", 1).selected_summary_version_id is None
    assert (session / "summary.md").read_bytes() == b"legacy synthetic original"


@pytest.mark.parametrize("when", ["before", "after"])
def test_crash_at_publication_reconciles_without_extra_call(
    tmp_path, monkeypatch, when
):
    store, session, job = synthetic(tmp_path)
    owner = ExistingOwner(FakeCompletion())
    admission = admit(store, job)
    original = publish_summary_version

    def crash(*args, **kwargs):
        if when == "after":
            original(*args, **kwargs)
        raise RuntimeError("simulated crash")

    monkeypatch.setattr(
        "scarecrow.summarizer.generation.publish_summary_version", crash
    )
    first = generate_summary_version(
        store, admission, owner=owner, select=True, pdf_adapter=fake_pdf
    )
    assert first.selection == "unknown"
    assert store.snapshot_for_job("synthetic", 0).selected_summary_version_id is None
    monkeypatch.setattr(
        "scarecrow.summarizer.generation.publish_summary_version", original
    )
    retry = generate_summary_version(
        store, admission, owner=owner, select=True, pdf_adapter=fake_pdf
    )
    assert len(owner.llm.calls) == 1
    if when == "after":
        assert retry.selection == "selected"
    else:
        assert retry.code == "incomplete_admission"
        assert list_summary_versions(session) == ()
    assert not list(session.glob(".generation-*"))


def test_exclusive_publication_collision_symlink_and_drift(tmp_path):
    store, session, _ = synthetic(tmp_path)
    kwargs = dict(
        version_id="v1",
        recording_id="synthetic",
        input_digest=store.snapshot_for_job("synthetic", 0).input_digest,
        binding_digest="binding",
        artifacts={"summary.md": b"good"},
        provenance={},
    )
    version = publish_summary_version(session, **kwargs)
    assert publish_summary_version(session, **kwargs) == version
    kwargs["artifacts"] = {"summary.md": b"different"}
    with pytest.raises(ValueError, match="collision"):
        publish_summary_version(session, **kwargs)
    assert read_summary_version(session, "v1").summary == "good"
    path = session / "summary_versions/v1/summary.md"
    path.unlink()
    path.symlink_to(session / "summary.md")
    with pytest.raises(OSError):
        read_summary_version(session, "v1")
    path.unlink()
    path.write_bytes(b"drift")
    with pytest.raises(ValueError, match="drift"):
        read_summary_version(session, "v1")
    assert not list((session / "summary_versions").glob(".staging-*"))


def test_incomplete_tail_and_generation_failure_keep_originals(tmp_path, caplog):
    store, session, job = synthetic(tmp_path)
    admission = admit(store, job)
    owner = ExistingOwner(FakeCompletion(outputs=[RuntimeError("private rounds")]))
    original = (session / "summary.md").read_bytes()
    first = generate_summary_version(store, admission, owner=owner)
    assert first.code == "generation_failed"
    assert "private rounds" not in caplog.text
    assert (session / "summary.md").read_bytes() == original
    assert list_summary_versions(session) == ()
    second = generate_summary_version(store, admission, owner=owner)
    assert second.code == "incomplete_admission"
    assert len(owner.llm.calls) == 1
    journal = RequestJournal(session / "summary_requests/v1.jsonl")
    with journal.path.open("ab") as handle:
        handle.write(b'{"incomplete":')
    with pytest.raises(ValueError, match="incomplete_journal"):
        journal.read()


@pytest.mark.parametrize("when", ["before", "after"])
def test_selection_crash_preserves_and_reconciles_bundle(tmp_path, monkeypatch, when):
    store, session, job = synthetic(tmp_path)
    owner = ExistingOwner(FakeCompletion())
    admission = admit(store, job)
    select = store.select_summary_version

    def crash(*args):
        if when == "after":
            select(*args)
        raise RuntimeError("selection crash")

    monkeypatch.setattr(store, "select_summary_version", crash)
    first = generate_summary_version(
        store, admission, owner=owner, select=True, pdf_adapter=fake_pdf
    )
    assert first.selection == "unknown"
    assert read_summary_version(session, "v1") == first.version
    monkeypatch.setattr(store, "select_summary_version", select)
    retry = generate_summary_version(store, admission, owner=owner, select=True)
    assert retry.selection == "selected"
    assert len(owner.llm.calls) == 1


def test_old_selected_good_output_survives_new_failure(tmp_path):
    store, session, job = synthetic(tmp_path)
    owner = ExistingOwner(FakeCompletion())
    good = generate_summary_version(
        store, admit(store, job), owner=owner, select=True, pdf_adapter=fake_pdf
    )
    bad_owner = ExistingOwner(FakeCompletion(outputs=[RuntimeError("private failure")]))
    result = generate_summary_version(
        store, admit(store, job, "v2", 1), owner=bad_owner, select=True
    )
    assert result.code == "generation_failed"
    assert store.snapshot_for_job("synthetic", 1).selected_summary_version_id == "v1"
    assert read_summary_version(session, "v1") == good.version
    assert list_summary_versions(session) == (good.version,)


def test_publication_os_exclusive_even_for_empty_target(tmp_path):
    from scarecrow.summarizer.versions import _rename_exclusive

    source, target = tmp_path / "staging", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "good").write_bytes(b"good")
    with pytest.raises(OSError):
        _rename_exclusive(source, target)
    assert (source / "good").read_bytes() == b"good"
    assert not list(target.iterdir())


@pytest.mark.parametrize("when", ["before", "after"])
def test_human_publication_crash_recovers_without_fabricated_model_calls(
    tmp_path, monkeypatch, when
):
    from scarecrow.summarizer.generation import publish_human_revision
    from scarecrow.summarizer.requests import RequestJournal

    store, session, _job = synthetic(tmp_path)
    path = session / "summary.md"
    original = path.read_bytes()
    publish = publish_summary_version

    def crash(*args, **kwargs):
        if when == "after":
            publish(*args, **kwargs)
        raise RuntimeError("synthetic crash")

    monkeypatch.setattr(
        "scarecrow.summarizer.generation.publish_summary_version", crash
    )
    first = publish_human_revision(
        store,
        "synthetic",
        path,
        "human text",
        expected_revision=0,
        admission_id="human",
        pdf_adapter=fake_pdf,
    )
    assert first.code == "revision_failed" and path.read_bytes() == original
    monkeypatch.setattr(
        "scarecrow.summarizer.generation.publish_summary_version", publish
    )
    second = publish_human_revision(
        store,
        "synthetic",
        path,
        "human text",
        expected_revision=0,
        admission_id="human",
        pdf_adapter=fake_pdf,
    )
    assert second.code == ("ok" if when == "after" else "incomplete_admission")
    records = RequestJournal(session / "summary_requests/human.jsonl").read()
    assert not any(r["kind"] in ("request", "owner_request") for r in records)
    assert path.read_bytes() == original


def test_synthetic_owner_evidence_does_not_claim_gguf_completion(tmp_path):
    from scarecrow.components.assets import LoadReceipt
    from scarecrow.components.settings_store import Selection
    from scarecrow.summarizer.backends import SummaryJob
    from tests.test_component_job_snapshots import SyntheticOwner

    store, session, job = synthetic(tmp_path)
    owner = SyntheticOwner()
    job = SummaryJob(
        Selection(
            1,
            job.selection.asset,
            LoadReceipt(owner.owner_id, job.selection.asset.sha256, "fixture", True),
        ),
        job.generation,
    )
    outcome = generate_summary_version(
        store, admit(store, job, "synthetic-owner"), owner=owner, pdf_adapter=fake_pdf
    )
    assert outcome.code == "ok"
    assert outcome.version.manifest["evidence_kind"] == "owner_request"
    records = RequestJournal(session / "summary_requests/synthetic-owner.jsonl").read()
    assert not any(r["kind"] == "request" for r in records)
    assert len([r for r in records if r["kind"] == "owner_request"]) == 1


def test_oversize_bundle_rejects_before_reading_artifact_bytes(tmp_path, monkeypatch):
    import hashlib
    import json

    from scarecrow.summarizer import versions

    session = tmp_path / "synthetic"
    bundle = session / "summary_versions" / "big"
    bundle.mkdir(parents=True)
    size = versions.MAX_VALUE_BYTES  # each artifact is individually admissible
    zero = hashlib.sha256(bytes(size)).hexdigest()
    names = ["summary.md", *(f"part{i}.bin" for i in range(8))]
    for name in names:
        with (bundle / name).open("wb") as handle:
            handle.truncate(size)  # sparse: 9 x 8 MiB > 64 MiB total
    manifest = {
        "schema_version": 1,
        "recording_id": "synthetic",
        "version_id": "big",
        "artifacts": dict.fromkeys(names, zero),
    }
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    reads = []
    real = versions._read_regular
    monkeypatch.setattr(
        versions, "_read_regular", lambda p: reads.append(p.name) or real(p)
    )
    for call in (
        lambda: versions.read_summary_version(session, "big"),
        lambda: versions.list_summary_versions(session),
    ):
        reads.clear()
        with pytest.raises(ValueError, match="bundle_capacity"):
            call()
        assert reads == ["manifest.json"]
    payload = {name: bytes(size) for name in names}
    with pytest.raises(ValueError, match="bundle_capacity"):
        publish_summary_version(
            session, version_id="big2", recording_id="synthetic", input_digest="0",
            binding_digest="0", artifacts=payload, provenance={},
        )  # fmt: skip
    assert not (session / "summary_versions" / "big2").exists()
