"""Targeted feedback is frozen at admission and publishes an immutable child."""

from __future__ import annotations

import json
from pathlib import Path

from scarecrow.recording_root_summary import legacy_root_summary
from scarecrow.session_layout import (
    SUMMARY_VERSIONS,
    is_within_recording,
)

from .footer import _split_summary_footer, log
from .generation import (
    GenerationAdmission,
    GenerationOutcome,
    _journal,
    _select,
    admit_generation,
    generate_summary_version,
    publish_admitted_summary,
    summary_events,
)
from .prompts import _targeted_edit_prompt
from .requests import canonical, digest, safe_id
from .stored_snapshot import EVENT_KEYS, compact_events, compact_snapshot
from .versions import read_summary_version


def admit_targeted_edit(
    store,
    recording_id,
    expected_revision,
    job,
    rounds,
    *,
    parent_path,
    admission_id,
    context_budget,
    context="",
    task_guidance="",
    live_draft="",
) -> GenerationAdmission:
    """Freeze parent identity, every feedback round, context and guarded input."""
    if (
        not isinstance(rounds, list)
        or not rounds
        or any(not isinstance(r, str) or not r.strip() for r in rounds)
    ):
        raise ValueError("invalid_feedback_rounds")
    base = admit_generation(
        store,
        recording_id,
        expected_revision,
        job,
        admission_id=admission_id,
        context_budget=context_budget,
        context=context,
        task_guidance=task_guidance,
        live_draft=live_draft,
    ).to_dict()
    text, parent = freeze_parent(store.validate_address(recording_id), parent_path)
    body, footer = _split_summary_footer(text)
    system, user = _targeted_edit_prompt(
        body,
        list(rounds),
        meeting_type=base.get("meeting_type", "general"),
        frozen_context=context,
    )
    system += "\n\nTask guidance:\n" + task_guidance if task_guidance else ""
    base.pop("prompt_refs", None)
    base.update(
        {
            "origin": "targeted",
            "parent": parent,
            "rounds": list(rounds),
            "parent_text": text,
            "footer_suffix": footer,
            "prompts": [{"system": system, "user": user}],
        }
    )
    return GenerationAdmission(canonical(base))


def apply_targeted_edits(
    session_dir: Path,
    rounds: list[str],
    *,
    obsidian_dir=None,
    output_name="summary.md",
    backend=None,
    progress_callback=None,
    store=None,
    admission: GenerationAdmission | None = None,
    owner=None,
    select=False,
    legacy=False,
    parent_path=None,
    html_renderer=None,
    pdf_adapter=None,
) -> Path | None:
    """Consume an admitted targeted request; never rewrite parent or raw output."""
    if store is None and admission is None and owner is None and not select:
        from scarecrow.legacy_summary.pipeline import run_legacy_edit
        from scarecrow.legacy_summary.targeted_edits import (
            apply_targeted_edits as legacy_edit,
        )

        return run_legacy_edit(
            legacy_edit,
            session_dir,
            rounds,
            obsidian_dir=obsidian_dir,
            output_name=output_name,
            backend=backend,
            progress_callback=progress_callback,
            parent_path=parent_path,
        )
    if store is None or admission is None:
        log.warning("Targeted edit unavailable: admission_required")
        if progress_callback:
            progress_callback("Targeted edit unavailable: qualified admission required")
        return None
    value = admission.to_dict()
    if (
        value.get("origin") != "targeted"
        or value["rounds"] != rounds
        or store.validate_address(value["recording_id"]) != session_dir.resolve()
    ):
        raise ValueError("targeted_admission_mismatch")
    if owner is None:
        from .backends import current_summary_binding

        binding = current_summary_binding()
        if binding is not None:
            job, _, owner = binding
            if job.to_payload() != value["job"]:
                raise ValueError("bound_job_mismatch")
    if owner is None:
        return None
    outcome = generate_summary_version(
        store,
        admission,
        owner=owner,
        select=select,
        html_renderer=html_renderer,
        pdf_adapter=pdf_adapter,
        progress=progress_callback or (lambda _: None),
    )
    if outcome.version is None or outcome.code != "ok":
        return None
    return SUMMARY_VERSIONS.at(session_dir) / outcome.version.version_id / "summary.md"


def freeze_parent(session: Path, summary_path: Path) -> tuple[str, dict]:
    """Read a verified version or label a contained legacy source as unknown."""
    from .versions import _read_regular

    summary_path = Path(summary_path)
    if summary_path.is_symlink():
        raise ValueError("parent_symlink")
    resolved = summary_path.resolve(strict=True)
    session = session.resolve(strict=True)
    if resolved.parent.parent == SUMMARY_VERSIONS.at(session):
        version = read_summary_version(session, resolved.parent.name)
        if resolved.name != "summary.md":
            raise ValueError("invalid_parent_summary")
        return version.summary, {
            "origin": "version",
            "version_id": version.version_id,
            "manifest_digest": digest(version.manifest_json),
            "summary_digest": digest(version.summary_bytes),
        }
    if not is_within_recording(session, resolved):
        raise ValueError("parent_outside_recording")
    leaf, holder = resolved.name, resolved.parent
    if leaf == "summary.md" and holder == session and not legacy_root_summary(session):
        raise ValueError("parent_is_owned_copy")
    raw = _read_regular(resolved)
    return raw.decode(), {"origin": "unknown-legacy", "summary_digest": digest(raw)}


def publish_human_revision(
    store,
    recording_id,
    summary_path,
    edited_body,
    *,
    expected_revision,
    admission_id,
    select=False,
    html_renderer=None,
    pdf_adapter=None,
    parent_identity=None,
    admitted_input_digest=None,
    tasks=None,
    done=None,
    publication_guard=None,
    defer_derivatives=None,
):
    """Publish a truthful human child with no model ownership or calls.

    The text comes from ``compose_human_summary``: ``edited_body`` replaces the
    body, the parent's footer is kept and the parent's Action Items are kept
    unless ``tasks`` (with optional ``done`` indices) replaces them.
    """
    from scarecrow.summary_compose import compose_human_summary, summary_body

    session = store.validate_address(recording_id)
    parent_text, parent = freeze_parent(session, summary_path)
    if parent_identity is not None and parent != parent_identity:
        raise ValueError("parent_drift")
    if (
        admitted_input_digest is not None
        and store.snapshot_for_job(recording_id, expected_revision).input_digest
        != admitted_input_digest
    ):
        raise ValueError("input_drift")
    if tasks is None and not summary_body(edited_body):
        raise ValueError("empty_human_revision")
    summary = compose_human_summary(parent_text, edited_body, tasks, done=done)
    if not summary.strip():
        raise ValueError("empty_human_revision")
    return publish_nonmodel_revision(
        store,
        recording_id,
        summary,
        parent=parent,
        expected_revision=expected_revision,
        admission_id=admission_id,
        origin="human",
        select=select,
        html_renderer=html_renderer,
        pdf_adapter=pdf_adapter,
        publication_guard=publication_guard,
        defer_derivatives=defer_derivatives,
    )


def publish_nonmodel_revision(
    store,
    recording_id,
    summary,
    *,
    parent,
    expected_revision,
    admission_id,
    origin,
    select=False,
    frozen_input=None,
    source_provenance=None,
    html_renderer=None,
    pdf_adapter=None,
    publication_guard=None,
    defer_derivatives=None,
):
    """Journal human/export identity, publish exclusively, then guard selection.

    Human-origin versions defer their HTML and PDF derivatives by default (they are
    created on first need, see ``ensure_version_derivatives``); pass
    ``defer_derivatives=False`` to render them while publishing.
    """
    if defer_derivatives is None:
        defer_derivatives = origin == "human"
    safe_id(admission_id)
    session = store.validate_address(recording_id)
    journal = _journal(session, admission_id)
    if journal.path.exists() and journal.read():
        prior = journal.read()[0]
        value = prior["admission"]
        if (
            value.get("origin") != origin
            or value.get("parent") != parent
            or value.get("summary_digest") != digest(summary.encode())
            or value.get("expected_revision") != expected_revision
        ):
            raise ValueError("admission_collision")
        target = SUMMARY_VERSIONS.at(session) / admission_id
        if target.exists() or target.is_symlink():
            version = read_summary_version(session, admission_id)
            if version.manifest["binding_digest"] != digest(canonical(value)):
                raise ValueError("admission_collision")
            return (
                _select(store, value, version, journal)
                if select
                else GenerationOutcome(version, "unselected", "ok")
            )
        return GenerationOutcome(None, "unknown", "incomplete_admission")
    snapshot = store.snapshot_for_job(recording_id, expected_revision).to_dict()
    from .versions import _read_regular

    raw = _read_regular(session / "transcript.jsonl")
    if digest(raw) != snapshot["source_digest"]:
        raise ValueError("source_drift")
    value = {
        "admission_id": admission_id,
        "recording_id": recording_id,
        "expected_revision": expected_revision,
        "snapshot": compact_snapshot(snapshot),
        **compact_events(summary_events(raw, snapshot, session), snapshot),
        "job": None,
        "origin": origin,
        "parent": parent,
        "summary_digest": digest(summary.encode()),
    }
    if frozen_input is not None:
        # Export preserves the parent's exact input identity rather than attaching
        # an old body to today's corrected snapshot.
        for key in ("snapshot", *EVENT_KEYS, "job"):
            value.pop(key, None)
            if key in frozen_input:
                value[key] = frozen_input[key]
        value["export_input_digest"] = digest(canonical(frozen_input))
        value["source_provenance"] = source_provenance
    journal = _journal(session, admission_id)
    binding = digest(canonical(value))
    target = SUMMARY_VERSIONS.at(session) / admission_id
    if target.exists() or target.is_symlink():
        version = read_summary_version(session, admission_id)
        if version.manifest["binding_digest"] != binding:
            raise ValueError("admission_collision")
        return (
            _select(store, value, version, journal)
            if select
            else GenerationOutcome(version, "unselected", "ok")
        )
    if journal.path.exists() and journal.read():
        return GenerationOutcome(None, "unknown", "incomplete_admission")
    admitted_record = {
        "kind": "admitted",
        "binding_digest": binding,
        "admission": value,
    }
    revision_record = {
        "kind": origin + "_revision",
        "summary_digest": value["summary_digest"],
        "parent": parent,
    }

    def admit_before_publication(candidate):
        # Durable human drafts may reject capacity before any admission or
        # immutable child exists, allowing continued typing with the same intent.
        publication_guard(candidate)
        journal.append(admitted_record, require_empty=True)
        journal.append(revision_record)

    version = None
    try:
        if publication_guard is None:
            journal.append(admitted_record, require_empty=True)
            journal.append(revision_record)
            records = journal.read()
        else:
            records = [admitted_record, revision_record]
        version = publish_admitted_summary(
            session,
            value,
            summary,
            records,
            source_provenance["request_digest"]
            if source_provenance
            else digest(canonical([])),
            html_renderer=html_renderer,
            pdf_adapter=pdf_adapter,
            publication_guard=admit_before_publication
            if publication_guard is not None
            else None,
            defer_derivatives=defer_derivatives,
        )
        journal.append(
            {
                "kind": "published",
                "version_id": admission_id,
                "manifest_digest": digest(version.manifest_json),
            }
        )
    except Exception as exc:
        from scarecrow.recording_document import DocumentCapacityError

        if isinstance(exc, DocumentCapacityError) and (
            not journal.path.exists() or not journal.read()
        ):
            raise
        journal.append(
            {
                "kind": "failed",
                "code": "revision_failed",
                "exception_digest": digest(str(exc).encode()),
            }
        )
        log.warning("Revision failed: revision_failed")
        return GenerationOutcome(version, "unknown", "revision_failed")
    return (
        _select(store, value, version, journal)
        if select
        else GenerationOutcome(version, "unselected", "ok")
    )


def reexport_summary_version(
    store,
    recording_id,
    version_id,
    *,
    expected_revision,
    admission_id,
    select=False,
    html_renderer=None,
    pdf_adapter=None,
):
    """Publish a new export child from verified frozen parent inputs."""
    from .versions import _read_regular

    session = store.validate_address(recording_id)
    path = SUMMARY_VERSIONS.at(session) / safe_id(version_id) / "summary.md"
    summary, parent = freeze_parent(session, path)
    frozen_input = json.loads(_read_regular(path.parent / "input.json"))
    return publish_nonmodel_revision(
        store,
        recording_id,
        summary,
        parent=parent,
        origin="export",
        expected_revision=expected_revision,
        admission_id=admission_id,
        select=select,
        frozen_input=frozen_input,
        source_provenance=read_summary_version(session, version_id).manifest[
            "provenance"
        ],
        html_renderer=html_renderer,
        pdf_adapter=pdf_adapter,
    )
