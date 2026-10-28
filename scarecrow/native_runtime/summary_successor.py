"""Build a new immutable admission after the pipeline's speaker stage."""

from __future__ import annotations

import json

from scarecrow.recording_document_mutations import require_guards
from scarecrow.summarizer.attempt_lease import RETRY_SUFFIX
from scarecrow.summarizer.backends import SummaryJob
from scarecrow.summarizer.generation import GenerationAdmission
from scarecrow.summarizer.generation_inputs import _admit_generation
from scarecrow.summarizer.requests import canonical, digest
from scarecrow.summarizer.stored_snapshot import expand_snapshot


def _only_new_legacy_mappings(previous: dict, current: dict) -> bool:
    old = previous.get("effective_mapping", {})
    new = current.get("effective_mapping", {})
    if not isinstance(old, dict) or not isinstance(new, dict):
        return False
    if any(new.get(key) != value for key, value in old.items()):
        return False
    additions = new.keys() - old.keys()
    if not additions:
        return False
    for key in additions:
        try:
            run_id, _segment, source, _cluster = json.loads(key)
        except (TypeError, ValueError):
            return False
        if run_id is not None or source != "unknown" or not isinstance(new[key], dict):
            return False
        if new[key].get("provenance") != "legacy_unknown":
            return False
    return True


def _same_except_speaker(before: list[dict], after: list[dict]) -> bool:
    if len(before) != len(after):
        return False
    for left, right in zip(before, after, strict=True):
        if {k: v for k, v in left.items() if k != "speaker"} != {
            k: v for k, v in right.items() if k != "speaker"
        }:
            return False
    return True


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
            require_guards(
                doc,
                value["expected_revision"],
                value["snapshot"]["source_digest"],
            )
            current = effective_snapshot_for_document(doc, address).to_dict()
            old = expand_snapshot(value["snapshot"])
            if current["input_digest"] == old["input_digest"]:
                return admission
            if (
                not _only_new_legacy_mappings(old, current)
                or not _same_except_speaker(
                    old.get("entries", []), current.get("entries", [])
                )
                or old.get("annotations") != current.get("annotations")
                or old.get("visibility") != current.get("visibility")
                or old.get("source_digest") != current.get("source_digest")
                or old.get("revision") != current.get("revision")
                or old.get("checkpoint") != current.get("checkpoint")
                or old.get("voice_evidence_digest")
                != current.get("voice_evidence_digest")
                or old.get("archive_journal_digest")
                != current.get("archive_journal_digest")
                or old.get("archive_export_unavailable")
                != current.get("archive_export_unavailable")
                or current.get("archive_export_unavailable") is not None
                or old.get("entry_voice_overrides")
                != current.get("entry_voice_overrides")
                or not _same_except_speaker(
                    old.get("effective_transcript", []),
                    current.get("effective_transcript", []),
                )
                or old.get("participant_metadata_digest")
                != current.get("participant_metadata_digest")
            ):
                raise ValueError("summary_input_changed_after_speaker_review")

            from scarecrow.summarizer.versions import _read_regular

            checkpoint = json.loads(_read_regular(address / ".native-pipeline.json"))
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
                value["expected_revision"],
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
