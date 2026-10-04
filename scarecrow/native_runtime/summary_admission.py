"""Immutable summary admission and digest-verified checkpoint helpers."""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from pathlib import Path

from scarecrow.summarizer.backends import (
    GenerationSettings,
    SummaryJob,
    bind_summary_job,
)
from scarecrow.summarizer.generation import (
    GenerationAdmission,
    admit_generation,
)
from scarecrow.summarizer.requests import canonical, digest, safe_id, sync_directory
from scarecrow.summarizer.versions import (
    _read_regular,
    _write_exclusive,
    read_summary_version,
)


def atomic_json(path: Path, value: dict):
    """Fsync bounded metadata then atomically replace in its explicit namespace."""
    raw = canonical(value)
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".summary-metadata-", delete=False
    ) as handle:
        temporary = Path(handle.name)
        try:
            os.chmod(temporary, 0o600)
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temporary, path)
            sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


def persist_admission(store, admission: GenerationAdmission):
    """Exclusive immutable request blob; never pre-populate the call journal."""
    value = admission.to_dict()
    session = store.validate_address(value["recording_id"])
    directory = session / "summary_requests"
    if directory.is_symlink():
        raise ValueError("admission_namespace_symlink")
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / (safe_id(value["admission_id"]) + ".admission.json")
    try:
        _write_exclusive(path, admission.canonical_json)
        sync_directory(directory)
        sync_directory(session)
    except FileExistsError:
        if _read_regular(path) != admission.canonical_json:
            raise ValueError("admission_collision") from None
    return {"admission_id": value["admission_id"], "admission_digest": admission.sha256}


def load_admission(store, recording_id, reference):
    """Read verified immutable bytes without future configuration discovery."""
    session = store.validate_address(recording_id)
    directory = session / "summary_requests"
    if directory.is_symlink():
        raise ValueError("admission_namespace_symlink")
    raw = _read_regular(
        directory / (safe_id(reference["admission_id"]) + ".admission.json")
    )
    try:
        admission = GenerationAdmission(raw)
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("malformed_immutable_admission") from exc
    if (
        admission.sha256 != reference["admission_digest"]
        or admission.to_dict()["recording_id"] != recording_id
    ):
        raise ValueError("admission_identity_mismatch")
    return admission


def capture_summary_job(runtime, source_cfg, session):
    """Recovery job bytes precede future configuration and selection lookup."""
    checkpoint = session.session_dir / ".native-pipeline.json"
    if checkpoint.exists():
        try:
            value = json.loads(_read_regular(checkpoint))
            if value.get("version") == 2 and value.get("admission"):
                admission = load_admission(
                    runtime.document_store, session.session_dir.name, value["admission"]
                )
                return SummaryJob.from_payload(admission.to_dict()["job"])
        except (OSError, KeyError, TypeError, ValueError):
            return None
        return None
    selection = runtime.component_selection_snapshot()
    if selection.asset is None and not selection.invalidated:
        return None
    return SummaryJob(
        selection,
        GenerationSettings(
            source_cfg.SUMMARIZER_OUTPUT_BUDGET,
            chars_per_token=source_cfg.SUMMARIZER_CHARS_PER_TOKEN,
        ),
    )


def prepare_pipeline_admission(
    store,
    session,
    job,
    *,
    skip_summary=False,
    context=None,
    task_guidance=None,
    context_budget=None,
    n_segments=None,
    sys_audio_enabled=False,
):
    """Persist frozen snapshot/job/context before the existing worker is launched."""
    from scarecrow.pipeline import NativePipelineIncompleteError

    if skip_summary:
        return None
    recording_id = session.session_dir.name
    checkpoint = session.session_dir / ".native-pipeline.json"
    if checkpoint.exists():
        prior = json.loads(_read_regular(checkpoint))
        if prior.get("version") != 2:
            raise NativePipelineIncompleteError(
                "legacy pipeline checkpoint requires explicit admission"
            )
        if prior.get("admission"):
            return load_admission(store, recording_id, prior["admission"])
    if job is None or not job.selection.load_verified:
        raise ValueError(
            "Pinned selection is unavailable: qualified_selection_required"
        )
    if store.validate_address(recording_id) != session.session_dir.resolve():
        raise ValueError("recording_address_mismatch")
    from scarecrow.summarizer.prompts import (
        _load_permanent_context,
        _validated_task_guidance,
    )

    if context is None:
        context = _load_permanent_context()
    if task_guidance is None:
        task_guidance = _validated_task_guidance(session.session_dir)
    revision = store.load_document(recording_id).revision
    admission = admit_generation(
        store,
        recording_id,
        revision,
        job,
        admission_id="summary-" + uuid.uuid4().hex,
        context_budget=4096 if context_budget is None else context_budget,
        context=context,
        task_guidance=task_guidance,
    )
    if context_budget is None:
        from scarecrow.summarizer.events import _compute_ctx_size, _estimate_tokens

        value = admission.to_dict()
        with bind_summary_job(job):
            size = max(
                _estimate_tokens(p["system"] + p["user"]) for p in value["prompts"]
            )
            value["context_budget"] = _compute_ctx_size(size)
        admission = GenerationAdmission(canonical(value))
    reference = persist_admission(store, admission)
    atomic_json(
        checkpoint,
        {
            "version": 2,
            "completed": [],
            "summary_job": job.to_payload(),
            "admission": reference,
            "n_segments": n_segments
            or 1
            + sum(
                e.get("type") == "segment_boundary"
                for e in admission.to_dict()["events"]
            ),
            "sys_audio_enabled": sys_audio_enabled,
            "skip_summary": False,
        },
    )
    return admission


def version_reference(session, version_id):
    version = read_summary_version(session, version_id)
    return {
        "version_id": version.version_id,
        "manifest_digest": digest(version.manifest_json),
        "summary_digest": digest(version.summary_bytes),
    }


def reference_path(session, reference):
    actual = version_reference(session, reference["version_id"])
    if actual != reference:
        raise ValueError("checkpoint_version_drift")
    return session / "summary_versions" / reference["version_id"] / "summary.md"


def select_path(store, recording_id, path, expected_revision):
    from scarecrow.summarizer.generation import freeze_parent

    session = store.validate_address(recording_id)
    _, parent = freeze_parent(session, path)
    if parent["origin"] != "version":
        raise ValueError("verified_version_required")
    current = store.snapshot_for_job(recording_id, expected_revision)
    if current.selected_summary_version_id == parent["version_id"]:
        return path
    store.select_summary_version(
        recording_id,
        parent["version_id"],
        expected_revision,
        "pipeline-select-" + digest(parent["version_id"].encode()),
    )
    return path
