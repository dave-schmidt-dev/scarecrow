"""Real synthetic admission/worker/review composition, no inference or audio."""

import json
from types import SimpleNamespace

import pytest

from scarecrow.native_runtime.summary_versions import (
    load_admission,
    prepare_pipeline_admission,
)
from scarecrow.pipeline import (
    NativePipelineControlRequestedError,
    NativePipelineIncompleteError,
    run_native_post_session_pipeline,
)
from scarecrow.summarizer.generation import admit_generation, generate_summary_version
from scarecrow.summarizer.versions import read_summary_version
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)


class Session:
    def __init__(self, path):
        self.session_dir = path
        self.phases = []

    def stamp_active_phase(self, phase):
        self.phases.append(phase)

    def audio_path_for_segment(self, segment):
        return self.session_dir / "audio.wav"


def run(store, session, job, owner, admission, **kwargs):
    return run_native_post_session_pipeline(
        Session(session),
        n_segments=1,
        sys_audio_enabled=False,
        cfg=SimpleNamespace(OBSIDIAN_VAULT_DIR=None),
        request_decision=lambda kind, *a, **k: SimpleNamespace(
            accepted=True,
            value=(
                {"action": "accept", "tasks": ["human synthetic task"]}
                if kind == "summary"
                else "accept"
            ),
            note="",
        ),
        progress_callback=lambda _: None,
        summary_job=job,
        document_store=store,
        component_processing_owner=owner,
        summary_admission=admission,
        pdf_adapter=fake_pdf,
        **kwargs,
    )


def test_summary_guard_failure_stamps_summary_phase(tmp_path, monkeypatch):
    store, session, job = synthetic(tmp_path)
    admission = prepare_pipeline_admission(
        store, Session(session), job, context="", context_budget=4096
    )
    checkpoint_path = session / ".native-pipeline.json"
    checkpoint = json.loads(checkpoint_path.read_text())
    checkpoint["completed"] = ["diarize", "speaker_review"]
    checkpoint_path.write_text(json.dumps(checkpoint))
    phases = []
    monkeypatch.setattr(
        Session, "stamp_active_phase", lambda self, phase: phases.append(phase)
    )

    def reject(*args):
        assert phases[-1] == "summarize"
        raise ValueError("synthetic_guard_rejection")

    monkeypatch.setattr(
        "scarecrow.native_runtime.summary_versions.finalize_speaker_admission", reject
    )
    with pytest.raises(ValueError, match="synthetic_guard_rejection"):
        run(store, session, job, ExistingOwner(FakeCompletion()), admission)


def test_actual_pipeline_protects_originals_selects_task_child_and_resumes(
    tmp_path, monkeypatch
):
    store, session, job = synthetic(tmp_path)
    originals = {p.name: p.read_bytes() for p in session.iterdir() if p.is_file()}
    admission = prepare_pipeline_admission(
        store,
        Session(session),
        job,
        context="frozen synthetic context",
        task_guidance="frozen synthetic guidance",
        context_budget=4096,
    )
    owner = ExistingOwner(FakeCompletion())
    monkeypatch.setattr("scarecrow.diarizer.diarize_session", lambda *a, **k: False)
    result = run(store, session, job, owner, admission)
    assert result.summary_path.parent.parent.name == "summary_versions"
    assert "human synthetic task" in result.summary_path.read_text()
    child = read_summary_version(session, result.summary_path.parent.name)
    assert child.manifest["origin"] == "human"
    assert child.manifest["parent"]["origin"] == "version"
    assert (
        store.snapshot_for_job(
            session.name, store.load_document(session.name).revision
        ).selected_summary_version_id
        == child.version_id
    )
    assert all(
        (session / name).read_bytes() == data for name, data in originals.items()
    )
    assert len(owner.llm.calls) == 1
    checkpoint = json.loads((session / ".native-pipeline.json").read_text())
    assert load_admission(store, session.name, checkpoint["admission"]) == admission
    assert checkpoint["review_version"]["version_id"] == child.version_id
    assert run(store, session, job, owner, None).summary_path == result.summary_path
    assert len(owner.llm.calls) == 1
    assert not list(session.glob(".*.tmp"))


def test_pipeline_re_admits_after_speaker_review_without_rereading_guidance(
    tmp_path, monkeypatch
):
    store, session, job = synthetic(tmp_path)
    (session / "speakers_segments.json").write_text(json.dumps({"segments": {}}))
    admission = prepare_pipeline_admission(
        store,
        Session(session),
        job,
        context="frozen synthetic context",
        task_guidance="frozen synthetic guidance",
        context_budget=4096,
    )
    owner = ExistingOwner(FakeCompletion())
    monkeypatch.setattr("scarecrow.diarizer.diarize_session", lambda *a, **k: True)

    def review_speakers(_directory, *_args, **_kwargs):
        (session / "speakers_segments.json").write_text(
            json.dumps({"segments": {"1": {"SPEAKER_00": "Reviewed Name"}}})
        )
        return True

    monkeypatch.setattr(
        "scarecrow.speaker_review.review_speakers_with_decisions", review_speakers
    )
    result = run(store, session, job, owner, admission)
    checkpoint = json.loads((session / ".native-pipeline.json").read_text())
    successor = load_admission(store, session.name, checkpoint["admission"])
    assert successor.to_dict()["admission_id"] != admission.to_dict()["admission_id"]
    assert successor.to_dict()["context"] == admission.to_dict()["context"]
    assert successor.to_dict()["task_guidance"] == admission.to_dict()["task_guidance"]
    assert successor.to_dict().get("prior_context") == admission.to_dict().get(
        "prior_context"
    )
    assert checkpoint["speaker_inputs_finalized"] is True
    assert read_summary_version(session, checkpoint["summary_version"]["version_id"])
    current = store.load_document(session.name)
    assert store.snapshot_for_job(
        session.name, current.revision
    ).selected_summary_version_id
    calls = len(owner.llm.calls)
    assert (
        run(store, session, job, owner, admission).summary_path == result.summary_path
    )
    assert len(owner.llm.calls) == calls


def test_failed_pre_speaker_admission_recovers_with_successor(tmp_path, monkeypatch):
    store, session, job = synthetic(tmp_path)
    (session / "speakers_segments.json").write_text(json.dumps({"segments": {}}))
    admission = prepare_pipeline_admission(
        store,
        Session(session),
        job,
        context="frozen recovery context",
        task_guidance="frozen recovery guidance",
        context_budget=4096,
    )
    (session / "speakers_segments.json").write_text(
        json.dumps({"segments": {"1": {"SPEAKER_00": "Reviewed Name"}}})
    )
    owner = ExistingOwner(FakeCompletion())
    first = generate_summary_version(
        store, admission, owner=owner, select=True, pdf_adapter=fake_pdf
    )
    assert first.selection == "unselected"
    old_version = read_summary_version(session, admission.to_dict()["admission_id"])
    checkpoint_path = session / ".native-pipeline.json"
    checkpoint = json.loads(checkpoint_path.read_text())
    checkpoint["completed"] = ["diarize", "speaker_review"]
    checkpoint_path.write_text(json.dumps(checkpoint))
    monkeypatch.setattr("scarecrow.diarizer.diarize_session", lambda *a, **k: False)

    result = run(store, session, job, owner, admission)
    updated = json.loads(checkpoint_path.read_text())
    successor = load_admission(store, session.name, updated["admission"])
    assert successor.to_dict()["admission_id"] != admission.to_dict()["admission_id"]
    assert read_summary_version(session, old_version.version_id) == old_version
    assert (
        updated["summary_version"]["version_id"] == successor.to_dict()["admission_id"]
    )
    current = store.load_document(session.name)
    assert store.snapshot_for_job(
        session.name, current.revision
    ).selected_summary_version_id
    calls = len(owner.llm.calls)
    assert (
        run(store, session, job, owner, admission).summary_path == result.summary_path
    )
    assert len(owner.llm.calls) == calls


@pytest.mark.parametrize(
    "journal",
    [
        json.dumps({"op": "snapshot", "op_id": "changed-after-admission"}) + "\n",
        '{"op":"invalid"}\n',
    ],
)
def test_successor_rejects_journal_change_with_speaker_mapping(tmp_path, journal):
    from scarecrow.live_speaker_labels import JOURNAL_FILENAME
    from scarecrow.native_runtime.summary_successor import finalize_speaker_admission

    store, session, job = synthetic(tmp_path)
    (session / "speakers_segments.json").write_text(json.dumps({"segments": {}}))
    admission = prepare_pipeline_admission(
        store, Session(session), job, context_budget=4096
    )
    checkpoint_path = session / ".native-pipeline.json"
    checkpoint = json.loads(checkpoint_path.read_text())
    checkpoint["completed"] = ["diarize", "speaker_review"]
    checkpoint_path.write_text(json.dumps(checkpoint))
    (session / "speakers_segments.json").write_text(
        json.dumps({"segments": {"1": {"SPEAKER_00": "Reviewed Name"}}})
    )
    (session / JOURNAL_FILENAME).write_text(journal)

    with pytest.raises(ValueError, match="summary_input_changed_after_speaker_review"):
        finalize_speaker_admission(store, session.name, admission)


def test_successor_persistence_crash_reuses_same_admission_and_generation(
    tmp_path, monkeypatch
):
    store, session, job = synthetic(tmp_path)
    (session / "speakers_segments.json").write_text(json.dumps({"segments": {}}))
    admission = prepare_pipeline_admission(
        store, Session(session), job, context_budget=4096
    )
    monkeypatch.setattr("scarecrow.diarizer.diarize_session", lambda *a, **k: True)
    monkeypatch.setattr(
        "scarecrow.speaker_review.review_speakers_with_decisions",
        lambda *_args, **_kwargs: (
            (session / "speakers_segments.json").write_text(
                json.dumps({"segments": {"1": {"SPEAKER_00": "Reviewed Name"}}})
            )
            or True
        ),
    )

    import scarecrow.native_runtime.summary_versions as summary_runtime

    write_checkpoint = summary_runtime.atomic_json

    def crash_after_successor_persist(path, value):
        if value.get("speaker_inputs_finalized"):
            raise OSError("simulated checkpoint replacement crash")
        write_checkpoint(path, value)

    monkeypatch.setattr(summary_runtime, "atomic_json", crash_after_successor_persist)
    owner = ExistingOwner(FakeCompletion())
    with pytest.raises(OSError, match="simulated checkpoint replacement crash"):
        run(store, session, job, owner, admission)
    assert owner.llm.calls == []
    persisted = sorted(
        path.name for path in (session / "summary_requests").glob("*.admission.json")
    )
    assert len(persisted) == 2
    original_name = admission.to_dict()["admission_id"] + ".admission.json"
    successor_name = next(name for name in persisted if name != original_name)

    monkeypatch.setattr(summary_runtime, "atomic_json", write_checkpoint)
    result = run(store, session, job, owner, admission)
    checkpoint = json.loads((session / ".native-pipeline.json").read_text())
    assert checkpoint["admission"]["admission_id"] + ".admission.json" == successor_name
    generated = read_summary_version(
        session, checkpoint["summary_version"]["version_id"]
    )
    assert generated.version_id == checkpoint["summary_version"]["version_id"]
    assert (
        store.load_document(session.name).summary_selection["version_id"]
        == checkpoint["review_version"]["version_id"]
    )
    assert len(owner.llm.calls) == 1
    assert len(list((session / "summary_requests").glob("*.admission.json"))) == 2
    assert run(store, session, job, owner, None).summary_path == result.summary_path
    assert len(owner.llm.calls) == 1


def test_saved_successor_checkpoint_resumes_from_original_caller_admission(
    tmp_path, monkeypatch
):
    store, session, job = synthetic(tmp_path)
    (session / "speakers_segments.json").write_text(json.dumps({"segments": {}}))
    admission = prepare_pipeline_admission(
        store, Session(session), job, context_budget=4096
    )
    monkeypatch.setattr("scarecrow.diarizer.diarize_session", lambda *a, **k: True)

    def review_speakers(_directory, *_args, **_kwargs):
        (session / "speakers_segments.json").write_text(
            json.dumps({"segments": {"1": {"SPEAKER_00": "Reviewed Name"}}})
        )

    monkeypatch.setattr(
        "scarecrow.speaker_review.review_speakers_with_decisions", review_speakers
    )
    import scarecrow.native_runtime.summary_versions as summary_runtime

    owner = ExistingOwner(FakeCompletion())
    generate = summary_runtime.generate_summary_version

    def stop_before_generation(*_args, **_kwargs):
        raise OSError("simulated stop after finalized checkpoint")

    monkeypatch.setattr(
        summary_runtime,
        "generate_summary_version",
        stop_before_generation,
    )
    with pytest.raises(OSError, match="stop after finalized checkpoint"):
        run(store, session, job, owner, admission)
    saved = json.loads((session / ".native-pipeline.json").read_text())
    successor_id = saved["admission"]["admission_id"]
    assert saved["speaker_inputs_finalized"] is True
    assert owner.llm.calls == []

    monkeypatch.setattr(summary_runtime, "generate_summary_version", generate)
    run(store, session, job, owner, admission)
    resumed = json.loads((session / ".native-pipeline.json").read_text())
    assert resumed["admission"]["admission_id"] == successor_id
    assert len(owner.llm.calls) == 1


def test_selection_conflict_preserves_good_unselected_bundle(tmp_path, monkeypatch):
    store, session, job = synthetic(tmp_path)
    admission = prepare_pipeline_admission(
        store, Session(session), job, context_budget=4096
    )
    snapshot = store.snapshot_for_job(session.name, 0)
    entry = snapshot["entries"][0]
    store.apply_edits(
        session.name,
        edits=[
            {
                "entry_id": entry["entry_id"],
                "expected_digest": entry["source_digest"],
                "text": "later correction",
            }
        ],
        mutation_id="later",
        expected_revision=0,
        expected_source_sha256=snapshot["source_digest"],
    )
    owner = ExistingOwner(FakeCompletion())
    monkeypatch.setattr("scarecrow.diarizer.diarize_session", lambda *a, **k: False)
    with pytest.raises(NativePipelineIncompleteError, match="selection_rejected"):
        run(store, session, job, owner, admission)
    assert (
        read_summary_version(session, admission.to_dict()["admission_id"]).manifest[
            "input_digest"
        ]
        == admission.to_dict()["snapshot"]["input_digest"]
    )
    assert store.snapshot_for_job(session.name, 1).selected_summary_version_id is None
    assert (session / "summary.md").read_bytes() == b"legacy synthetic original"


def test_control_and_quick_stop_do_not_require_generation(tmp_path):
    session = Session(tmp_path)
    with pytest.raises(NativePipelineControlRequestedError):
        run_native_post_session_pipeline(
            session,
            n_segments=1,
            sys_audio_enabled=False,
            cfg=SimpleNamespace(),
            request_decision=lambda *a, **k: None,
            progress_callback=lambda _: None,
            skip_summary=True,
            processing_control=lambda: "skip",
        )
    assert not (tmp_path / "summary_versions").exists()


def test_legacy_review_fails_closed_before_task_mutation(tmp_path, monkeypatch):
    from scarecrow.pipeline import run_summary_task_review

    old = tmp_path / "summary.md"
    old.write_text("protected original")

    def forbidden(*a, **k):
        pytest.fail("unadmitted task or derivative writer called")

    monkeypatch.setattr("scarecrow.task_review.prompt_for_task_review", forbidden)
    monkeypatch.setattr("scarecrow.summarizer.render_html_and_pdf_from_disk", forbidden)
    assert run_summary_task_review(
        tmp_path, old, regenerate_fn=forbidden, obsidian_dir=None
    ) == (old, False, False)
    assert old.read_text() == "protected original"


def test_targeted_and_manual_review_carry_children_without_mutating_parents(tmp_path):
    from scarecrow.pipeline import review_version

    store, session, job = synthetic(tmp_path)
    admission = admit_generation(
        store, session.name, 0, job, admission_id="review-fixture", context_budget=4096
    )
    owner = ExistingOwner(
        FakeCompletion(outputs=["## Summary\n\nInitial.", "## Summary\n\nRevised."])
    )
    first = generate_summary_version(
        store, admission, owner=owner, select=True, pdf_adapter=fake_pdf
    ).version
    path = session / "summary_versions" / first.version_id / "summary.md"
    parent_bytes = {p.name: p.read_bytes() for p in path.parent.iterdir()}
    rounds = []

    def decision(kind, *a, **kwargs):
        assert kind == "summary"
        if not rounds:
            rounds.append(kwargs["request_id"])
            value = {"action": "edit", "feedback": "synthetic revision request"}
        else:
            assert kwargs["request_id"] != rounds[0]
            value = {
                "action": "accept",
                "summary": "## Summary\n\nHuman visible replacement.",
                "tasks": ["reviewed synthetic task"],
            }
        return SimpleNamespace(accepted=True, value=value, note="")

    child = review_version(
        store, admission, owner, path, request_decision=decision, pdf_adapter=fake_pdf
    )
    assert child != path and "Human visible replacement" in child.read_text()
    assert "reviewed synthetic task" in child.read_text()
    assert all(
        (path.parent / name).read_bytes() == raw for name, raw in parent_bytes.items()
    )
    assert len(owner.llm.calls) == 2
    assert "synthetic revision request" in owner.llm.calls[-1]["messages"][1]["content"]
    verified = read_summary_version(session, child.parent.name)
    assert verified.manifest["origin"] == "human"
    assert (
        len(
            [
                p
                for p in (session / "summary_versions").iterdir()
                if not p.name.startswith(".")
            ]
        )
        == 4
    )
    assert (session / "task_review.json").exists()


def test_automatic_pipeline_refuses_to_regenerate_selected_human_text(
    tmp_path, monkeypatch
):
    from scarecrow.summarizer.targeted_edits import publish_human_revision

    store, session, job = synthetic(tmp_path)
    admission = prepare_pipeline_admission(
        store, Session(session), job, context_budget=4096
    )
    owner = ExistingOwner(FakeCompletion())
    parent = generate_summary_version(
        store, admission, owner=owner, select=True, pdf_adapter=fake_pdf
    ).version
    edited = publish_human_revision(
        store,
        session.name,
        session / "summary_versions" / parent.version_id / "summary.md",
        "Owner edited synthetic body",
        expected_revision=1,
        admission_id="human-edited",
        select=True,
        pdf_adapter=fake_pdf,
    )
    assert edited.selection == "selected"
    monkeypatch.setattr("scarecrow.diarizer.diarize_session", lambda *a, **k: False)
    with pytest.raises(NativePipelineIncompleteError, match="owner_edits_rebase"):
        run(store, session, job, owner, admission)
    assert len(owner.llm.calls) == 1
    assert (
        store.load_document(session.name).summary_selection["version_id"]
        == "human-edited"
    )
