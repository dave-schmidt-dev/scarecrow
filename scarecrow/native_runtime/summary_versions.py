"""Bounded immutable summary admission, archive transport and pipeline adapters."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from scarecrow.processing_steps import DIARIZE_FAILED, ProcessingSteps, warn_failure
from scarecrow.recording_document import (
    DocumentCapacityError,
    DocumentConflictError,
    RecordingDocumentError,
    validate_fields,
)
from scarecrow.rich_transcript.navigation import CITATION_FIELDS, VIEWS, citation_page
from scarecrow.runtime_protocol import CommandName, RuntimeErrorCode, RuntimeResponse
from scarecrow.session_layout import NATIVE_PIPELINE
from scarecrow.summarizer.backends import (
    GenerationSettings,
    SummaryJob,
)
from scarecrow.summarizer.generation import (
    admit_generation,
    generate_summary_version,
)
from scarecrow.summarizer.requests import safe_id
from scarecrow.summarizer.versions import (
    _read_regular,
    read_summary_version,
)

from .summary_admission import (
    atomic_json as atomic_json,
)
from .summary_admission import (
    capture_summary_job as capture_summary_job,
)
from .summary_admission import (
    load_admission as load_admission,
)
from .summary_admission import (
    persist_admission as persist_admission,
)
from .summary_admission import (
    prepare_pipeline_admission as prepare_pipeline_admission,
)
from .summary_admission import (
    reference_path as reference_path,
)
from .summary_admission import (
    resume_admission,
)
from .summary_admission import (
    select_path as select_path,
)
from .summary_admission import (
    version_reference as version_reference,
)
from .summary_pages import summary_list_page, summary_request_page
from .summary_regeneration import dispatch_summary_regeneration
from .summary_successor import finalize_speaker_admission

SUMMARY_COMMANDS = frozenset(
    {
        CommandName.RECORDING_SUMMARY_ADMIT,
        CommandName.RECORDING_SUMMARY_REGENERATE,
        CommandName.RECORDING_SUMMARY_LIST,
        CommandName.RECORDING_SUMMARY_READ,
    }
)


class SummaryVersionsMixin:
    """Archive services share the existing bounded executor and canonical store."""

    def dispatch_archive_command(self, command):
        if command.name not in SUMMARY_COMMANDS:
            return super().dispatch_archive_command(command)
        if self._archive_shutting_down:
            return RuntimeResponse(
                command.request_id,
                False,
                self.state,
                error_code=RuntimeErrorCode.SHUTTING_DOWN,
                error="summary_service_closed",
                command=command.name.value,
            )
        try:
            if command.name is CommandName.RECORDING_SUMMARY_REGENERATE:
                return dispatch_summary_regeneration(self, command)
            payload = command.payload
            validate_fields(
                payload,
                {"recording_id": str, "expected_revision": int},
                {
                    "expected_input_digest": str,
                    "admission_id": str,
                    "context": str,
                    "task_guidance": str,
                    "context_budget": int,
                    "version_id": str,
                    "manifest_digest": str,
                    "summary_digest": str,
                    "list_digest": str,
                    "cursor": int,
                    "byte_budget": int,
                    "view": str,
                    "request_index": int,
                    "request_digest": str,
                    **CITATION_FIELDS,
                },
            )
            recording_id = payload["recording_id"]
            snapshot = self.document_store.snapshot_for_job(
                recording_id, payload["expected_revision"]
            )
            if (
                payload.get("expected_input_digest", snapshot.input_digest)
                != snapshot.input_digest
            ):
                raise DocumentConflictError("summary_input_changed")
            session = self.document_store.validate_address(recording_id)
            if command.name is CommandName.RECORDING_SUMMARY_ADMIT:
                selection = self.component_selection_snapshot()
                from scarecrow import config

                job = SummaryJob(
                    selection,
                    GenerationSettings.for_asset(
                        selection.asset,
                        config.SUMMARIZER_OUTPUT_BUDGET,
                        chars_per_token=config.SUMMARIZER_CHARS_PER_TOKEN,
                    ),
                )
                if (
                    not job.selection.load_verified
                    or getattr(self.component_processing_owner, "owner_id", None)
                    != selection.receipt.owner_id
                ):
                    raise ValueError("qualified_existing_owner_required")
                from scarecrow.summarizer.live_draft import load_live_draft

                admission = admit_generation(
                    self.document_store,
                    recording_id,
                    payload["expected_revision"],
                    job,
                    admission_id=safe_id(payload["admission_id"]),
                    context_budget=payload.get("context_budget"),
                    context=payload.get("context", ""),
                    task_guidance=payload.get("task_guidance", ""),
                    live_draft=load_live_draft(session),
                    template=self.component_template_snapshot(),
                )
                result = {
                    **persist_admission(self.document_store, admission),
                    "recording_id": recording_id,
                    "revision": payload["expected_revision"],
                    "input_digest": snapshot.input_digest,
                    "synthetic": selection.receipt.synthetic,
                }
            else:
                result = self._summary_read_page(command, snapshot, session)
            response = RuntimeResponse(
                command.request_id,
                True,
                self.state,
                payload=result,
                command=command.name.value,
            )
            from scarecrow.native_bridge.framing import encode_frame

            budget = payload.get("byte_budget", 120000)
            if (
                type(budget) is not int
                or not 256 <= budget <= 256 * 1024
                or len(encode_frame(response.to_message())) > budget
            ):
                raise DocumentCapacityError("summary_frame_capacity")
            return response
        except DocumentConflictError:
            code = RuntimeErrorCode.STALE
        except DocumentCapacityError:
            code = RuntimeErrorCode.DOCUMENT_CAPACITY
        except (ValueError, KeyError, TypeError, RecordingDocumentError, OSError):
            code = RuntimeErrorCode.INVALID_COMMAND
        return RuntimeResponse(
            command.request_id,
            False,
            self.state,
            error_code=code,
            error="summary_request_rejected",
            command=command.name.value,
        )

    def _summary_read_page(self, command, snapshot, session):
        p = command.payload
        cursor = p.get("cursor", 0)
        if type(cursor) is not int or cursor < 0:
            raise ValueError("invalid_summary_cursor")
        base = {
            "recording_id": session.name,
            "revision": snapshot["revision"],
            "input_digest": snapshot.input_digest,
            "selected_version_id": snapshot.selected_summary_version_id,
        }
        if command.name is CommandName.RECORDING_SUMMARY_READ:
            version = read_summary_version(session, safe_id(p["version_id"]))
            reference = version_reference(session, version.version_id)
            for key in ("manifest_digest", "summary_digest"):
                if key not in p or p[key] != reference[key]:
                    raise DocumentConflictError("summary_read_identity_changed")
            if p.get("view") in VIEWS:
                return citation_page(self.document_store, session, snapshot, version, p)
            if p.get("view", "summary") == "request":
                return summary_request_page(
                    p, base, version, reference, snapshot, session, cursor
                )
            if p.get("view", "summary") != "summary":
                raise ValueError("invalid_summary_view")
            text = version.summary
            end = min(len(text), cursor + 8192)
            if cursor > len(text):
                raise ValueError("invalid_summary_cursor")
            return {
                **base,
                **reference,
                "summary_chunk": text[cursor:end],
                "next_cursor": end,
                "has_more": end < len(text),
                "version_input_digest": version.manifest["input_digest"],
                "stale": version.manifest["input_digest"] != snapshot.input_digest,
            }
        return summary_list_page(p, base, session, snapshot, cursor)


def _run_native_pipeline(
    session: Any,
    *,
    n_segments: int,
    sys_audio_enabled: bool,
    cfg: Any,
    request_decision: Callable[..., Any],
    progress_callback: Callable[[str], None],
    skip_summary: bool = False,
    processing_control: Callable[[], str | None] | None = None,
    summary_job=None,
    component_processing_owner=None,
    summary_admission=None,
    document_store=None,
    admission_error=None,
    html_renderer=None,
    pdf_adapter=None,
    step_callback=None,
):
    """Run the canonical pipeline without stdin, editors, or bridge blocking.

    This is the native presentation adapter over the same ordered step runner
    used by the TUI. Human choices travel exclusively through
    ``request_decision``. Unified review expiry keeps generated work and completes;
    rejected decisions still raise :class:`NativePipelineIncompleteError`.

    ``step_callback`` (the owner's ``ProcessingSteps`` tracker) is forwarded to
    the ordered runner; every decision shows its step as ``waiting``.
    """
    import time

    from scarecrow.pipeline import (
        NativePipelineControlRequestedError,
        NativePipelineIncompleteError,
        SummaryIncompleteError,
        incomplete_generation_error,
        review_version,
        run_post_session_pipeline,
    )

    steps = step_callback if step_callback is not None else ProcessingSteps()
    session_dir = session.session_dir
    checkpoint_path = NATIVE_PIPELINE.at(session_dir)
    checkpoint = (
        json.loads(_read_regular(checkpoint_path)) if checkpoint_path.exists() else {}
    )
    completed = set(checkpoint.get("completed", []))
    diarize_failures: list[str] = []
    if checkpoint and checkpoint.get("version") != 2 and not skip_summary:
        raise NativePipelineIncompleteError(
            "legacy pipeline checkpoint requires explicit admission"
        )
    if not skip_summary:
        if admission_error:
            raise NativePipelineIncompleteError(admission_error)
        if document_store is None:
            raise NativePipelineIncompleteError("immutable document admission required")
        if checkpoint.get("admission"):
            summary_admission = resume_admission(
                document_store, session_dir.name, checkpoint["admission"]
            )
        if summary_admission is None:
            raise NativePipelineIncompleteError(
                "qualified immutable admission required"
            )
        value = summary_admission.to_dict()
        summary_job = SummaryJob.from_payload(value["job"])
        if value["recording_id"] != session_dir.name:
            raise NativePipelineIncompleteError("admission recording mismatch")
        if (
            getattr(component_processing_owner, "owner_id", None)
            != summary_job.selection.receipt.owner_id
        ):
            raise NativePipelineIncompleteError("qualified existing owner required")

    def write_checkpoint():
        checkpoint.update(
            version=2,
            completed=sorted(completed),
            n_segments=n_segments,
            sys_audio_enabled=sys_audio_enabled,
            skip_summary=skip_summary,
            summary_job=summary_job.to_payload() if summary_job else None,
        )
        if summary_admission is not None:
            checkpoint["admission"] = persist_admission(
                document_store, summary_admission
            )
        atomic_json(checkpoint_path, checkpoint)

    def mark_completed(step: str) -> None:
        completed.add(step)
        write_checkpoint()

    def check_processing_control() -> None:
        action = processing_control() if processing_control is not None else None
        if action in {"skip", "discard", "hold"}:
            raise NativePipelineControlRequestedError(action)

    def controlled_request_decision(*args, **kwargs):
        check_processing_control()
        with steps.waiting():
            result = request_decision(*args, **kwargs)
        check_processing_control()
        return result

    if not checkpoint_path.exists():
        write_checkpoint()

    def diarize() -> tuple[bool, list[dict], float]:
        from scarecrow.diarizer import diarize_session, read_events
        from scarecrow.session import PHASE_DIARIZE

        session.stamp_active_phase(PHASE_DIARIZE)
        started = time.monotonic()
        events: list[dict] = []
        try:
            if (transcript := session_dir / "transcript.jsonl").exists():
                events = read_events(transcript)
                ran = diarize_session(
                    session_dir,
                    n_segments,
                    events,
                    sys_audio_enabled=sys_audio_enabled,
                    progress_callback=progress_callback,
                    strict=True,  # a failure must not checkpoint as done
                )
                return ran, events, time.monotonic() - started
        except Exception:
            diarize_failures.append("diarize")
            warn_failure(progress_callback, DIARIZE_FAILED)
        return False, events, time.monotonic() - started

    def speaker_review(events: list[dict]) -> None:
        from scarecrow.speaker_review import review_speakers_with_decisions

        review_speakers_with_decisions(
            session_dir,
            n_segments,
            events,
            request_decision=controlled_request_decision,
        )

    def summarize():
        from scarecrow.session import PHASE_SUMMARIZE

        current_doc = document_store.load_document(session_dir.name)
        from scarecrow.recording_human_drafts import read_draft

        draft = read_draft(session_dir)
        selected = current_doc.summary_selection.get("version_id")
        if (draft and draft["state"] in {"saved", "sealing"}) or (
            selected
            and read_summary_version(session_dir, selected).manifest.get("origin")
            == "human"
        ):
            raise SummaryIncompleteError("owner_edits_rebase")
        session.stamp_active_phase(PHASE_SUMMARIZE)
        outcome = generate_summary_version(
            document_store,
            summary_admission,
            owner=component_processing_owner,
            select=True,
            html_renderer=html_renderer,
            pdf_adapter=pdf_adapter,
            progress=progress_callback,
        )
        if (
            outcome.code != "ok"
            or outcome.version is None
            or outcome.selection != "selected"
        ):
            error = incomplete_generation_error(outcome.code)
            progress_callback(
                f"Summary generation incomplete ({error.step_detail}); "
                "recording remains protected"
            )
            raise error
        checkpoint["summary_version"] = version_reference(
            session_dir, outcome.version.version_id
        )
        return reference_path(session_dir, checkpoint["summary_version"])

    def review(result):
        from scarecrow.session import PHASE_REVIEW

        session.stamp_active_phase(PHASE_REVIEW)
        child = review_version(
            document_store,
            summary_admission,
            component_processing_owner,
            result,
            request_decision=controlled_request_decision,
            progress=progress_callback,
            html_renderer=html_renderer,
            pdf_adapter=pdf_adapter,
        )
        checkpoint["review_version"] = version_reference(session_dir, child.parent.name)
        return child

    cached_events: list[dict] = []

    def resumable_diarize() -> tuple[bool, list[dict], float]:
        nonlocal cached_events
        check_processing_control()
        if "diarize" in completed:
            from scarecrow.diarizer import read_events

            transcript = session_dir / "transcript.jsonl"
            cached_events = read_events(transcript) if transcript.exists() else []
            return True, cached_events, 0.0
        result = diarize()
        check_processing_control()
        cached_events = result[1]
        if not diarize_failures:  # a failed run is retried on resume
            mark_completed("diarize")
        return result

    def resumable_speaker_review(events: list[dict]) -> None:
        check_processing_control()
        if "speaker_review" not in completed:
            speaker_review(events)
            check_processing_control()
            mark_completed("speaker_review")

    def resumable_summarize() -> Path | None:
        nonlocal summary_admission
        check_processing_control()
        if "summarize" in completed:
            try:
                return reference_path(session_dir, checkpoint["summary_version"])
            except (KeyError, ValueError, OSError) as exc:
                raise NativePipelineIncompleteError(
                    "verified summary checkpoint missing"
                ) from exc
        if "speaker_review" in completed and not checkpoint.get(
            "speaker_inputs_finalized"
        ):
            from scarecrow.session import PHASE_SUMMARIZE

            session.stamp_active_phase(PHASE_SUMMARIZE)
            summary_admission = finalize_speaker_admission(
                document_store, session_dir.name, summary_admission
            )
            checkpoint["speaker_inputs_finalized"] = True
            write_checkpoint()
        result = summarize()
        check_processing_control()
        if result is not None:
            mark_completed("summarize")
        return result

    def resumable_review(result: Path) -> Path | None:
        check_processing_control()
        if "review" not in completed:
            result = review(result) or result
            check_processing_control()
            mark_completed("review")
        elif checkpoint.get("review_version"):
            result = reference_path(session_dir, checkpoint["review_version"])
        return result

    check_processing_control()
    result = run_post_session_pipeline(
        session_dir,
        progress_callback=progress_callback,
        summarize_fn=resumable_summarize,
        defer_compress=True,
        skip_summary=skip_summary,
        diarize_fn=resumable_diarize,
        speaker_review_hook=resumable_speaker_review,
        review_fn=resumable_review,
        step_callback=steps,
    )
    check_processing_control()
    from scarecrow.review_receipts import selected_review_timed_out

    result.review_timed_out = selected_review_timed_out(
        session_dir, result.summary_path
    )
    return result


def run_native_pipeline(session, **options):
    """Fence raw version/checkpoint I/O throughout the existing native pipeline."""
    store = options.get("document_store")
    if store is None:
        # The original implementation owns rejection of unqualified admissions;
        # quick-stop's no-summary path may deliberately have no store.
        return _run_native_pipeline(session, **options)
    with store.trash_fence.acquire(session.session_dir.name) as permit:
        permit.check_current()
        result = _run_native_pipeline(session, **options)
        permit.check_current()
        return result
