"""Build a new immutable admission after the pipeline's speaker stage."""

from __future__ import annotations

import json

from scarecrow.recording_document import (
    DocumentRevisionConflictError,
    DocumentSourceConflictError,
)
from scarecrow.session_layout import NATIVE_PIPELINE
from scarecrow.speaker_review_successor import (
    _review_actions_after,
    speaker_review_inputs_preserved,
)
from scarecrow.summarizer.attempt_lease import RETRY_SUFFIX
from scarecrow.summarizer.backends import SummaryJob
from scarecrow.summarizer.generation import GenerationAdmission
from scarecrow.summarizer.generation_inputs import _admit_generation
from scarecrow.summarizer.requests import canonical, digest
from scarecrow.summarizer.stored_snapshot import expand_snapshot


def finalize_speaker_admission(store, session: str, admission: GenerationAdmission):
    """Re-admit changed speaker labels after verifying the pinned document.

    Only additive, unscoped legacy names created by speaker review are accepted
    as stage drift. Transcript text, annotation, visibility, source, revision,
    and all previously effective mappings remain guarded.
    """
    from scarecrow.recording_effective_snapshot import effective_snapshot_for_document

    value = admission.to_dict()
    recording_id = value["recording_id"]
    if session != recording_id:
        raise ValueError("summary_admission_session_mismatch")
    with store.trash_fence.acquire(recording_id) as permit:
        address = store.validate_address(recording_id)
        with store.session_lock(recording_id):
            doc = store.load_document(recording_id)
            if value.get("expected_revision") != value.get("snapshot", {}).get(
                "revision"
            ):
                raise DocumentRevisionConflictError(
                    "summary admission revision does not match its snapshot"
                )
            if doc.source_sha256 != value["snapshot"]["source_digest"]:
                raise DocumentSourceConflictError(
                    "summary source changed after speaker review"
                )
            review_rows = _review_actions_after(doc, value["expected_revision"])
            if review_rows is None:
                raise DocumentRevisionConflictError(
                    "unrelated or unretained change after summary admission"
                )
            current = effective_snapshot_for_document(doc, address).to_dict()
            old = expand_snapshot(value["snapshot"])
            if not speaker_review_inputs_preserved(
                old,
                current,
                doc,
                value["expected_revision"],
                review_rows,
                session_dir=address,
            ):
                raise ValueError("summary_input_changed_after_speaker_review")
            if current["input_digest"] == old["input_digest"]:
                return admission

            from scarecrow.summarizer.versions import _read_regular

            checkpoint = json.loads(_read_regular(NATIVE_PIPELINE.at(address)))
            retry_match = RETRY_SUFFIX.search(value["admission_id"])
            original_id = (
                value["admission_id"][: retry_match.start()]
                if retry_match
                else value["admission_id"]
            )
            if retry_match and int(retry_match.group(1)) < 1:
                raise ValueError("summary_admission_checkpoint_changed")
            checkpoint_ref = checkpoint.get("admission")
            checkpoint_id = (
                checkpoint_ref.get("admission_id")
                if isinstance(checkpoint_ref, dict)
                else None
            )
            if checkpoint_id != original_id:
                raise ValueError("summary_admission_checkpoint_changed")
            from scarecrow.native_runtime.summary_admission import load_admission

            checkpoint_admission = load_admission(store, recording_id, checkpoint_ref)
            candidate_value = {**value, "admission_id": checkpoint_id}
            if canonical(candidate_value) != checkpoint_admission.canonical_json:
                raise ValueError("summary_admission_checkpoint_changed")
            if not {"diarize", "speaker_review"} <= set(
                checkpoint.get("completed", [])
            ) or {"summarize", "review"} & set(checkpoint.get("completed", [])):
                raise ValueError("speaker_review_not_checkpointed")

            spec = value.get("rich_transcript", {})
            if spec.get("connected_sources"):
                if "rich_context" not in value:
                    raise ValueError("frozen_rich_context_unavailable")
                rich_context = value["rich_context"]
            else:
                rich_context = value.get("rich_context", value.get("context", ""))
            admission_id = (
                "speaker-"
                + digest(canonical([value["admission_id"], current["input_digest"]]))[
                    :32
                ]
            )
            next_admission = _admit_generation(
                store,
                recording_id,
                current["revision"],
                job=SummaryJob.from_payload(value["job"]),
                admission_id=admission_id,
                context_budget=value["context_budget"],
                context=value.get("context", ""),
                task_guidance=value.get("task_guidance", ""),
                live_draft=value.get("live_draft", ""),
                template=value.get("template"),
                prior_context=value.get("prior_context"),
                citations=spec.get("mode") != "uncited",
                frozen_snapshot=effective_snapshot_for_document(doc, address),
                stable_key=spec.get("recording_key"),
                connected_sources=spec.get("connected_sources", ()),
                rich_context=rich_context,
            )
            permit.check_current()
            return next_admission
