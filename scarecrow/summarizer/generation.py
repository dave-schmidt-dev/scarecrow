"""Opt-in immutable generation using the canonical snapshot and existing owner.

Legacy adapters and revisions share this publication and selection service.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from scarecrow.atomic_io import fsync_directory
from scarecrow.recording_document import RecordingDocumentError
from scarecrow.session_layout import SUMMARY_REQUESTS, SUMMARY_VERSIONS, state_dir

from .attempt_lease import (
    acquire_lease,
    attempt_state,
    existing_attempt_code,
    read_attempt,
)
from .backends import (
    _REASONING_ONLY_PLACEHOLDER,
    SummaryJob,
    _create_backend,
    _strip_reasoning,
    bind_summary_job,
)
from .context_plan import SYNTHESIS_SEPARATOR, group_outputs
from .footer import _parse_footer_stats, log
from .generation_inputs import (
    GenerationAdmission as GenerationAdmission,
)
from .generation_inputs import (
    admit_generation as admit_generation,
)
from .generation_inputs import (
    assert_recovery_ready as assert_recovery_ready,
)
from .generation_inputs import (
    overlay_live_speakers as overlay_live_speakers,
)
from .generation_inputs import (
    summary_events as summary_events,
)
from .output_check import (
    OUTPUT_FAILURE_CODES,
    check_phase_output,
    check_summary_sections,
)
from .postprocess import deferred_version_exports, render_version_exports
from .requests import (
    RequestJournal,
    bind_request_journal,
    canonical,
    digest,
    safe_id,
    validate_call_evidence,
)
from .stored_snapshot import (
    admission_events,
    admission_prompts,
)
from .version_footer import GenerationStats
from .versions import SummaryVersion, publish_summary_version, read_summary_version


@dataclass(frozen=True, slots=True)
class GenerationOutcome:
    """A bundle may be complete while selection is rejected or unknown."""

    version: SummaryVersion | None
    selection: str
    code: str


def _journal(session: Path, admission_id: str) -> RequestJournal:
    root = SUMMARY_REQUESTS.at(session)
    if root.is_symlink():
        raise ValueError("journal_root_symlink")
    root.mkdir(mode=0o700, exist_ok=True)
    fsync_directory(state_dir(session))
    return RequestJournal(root / (safe_id(admission_id) + ".jsonl"))


def _select(
    store, value: dict, version: SummaryVersion, journal: RequestJournal
) -> GenerationOutcome:
    try:
        journal.append(
            {"kind": "selection_requested", "version_id": version.version_id}
        )
        store.select_summary_version(
            value["recording_id"],
            version.version_id,
            value["expected_revision"],
            "select-" + digest(value["admission_id"].encode()),
        )
        journal.append({"kind": "selected", "version_id": version.version_id})
    except Exception as exc:
        # Retain the good unselected bundle, without logging human/source payload.
        log.warning(
            "Version selection rejected: selection_rejected digest=%s",
            digest(str(exc).encode()),
        )
        return GenerationOutcome(
            version,
            "unselected" if isinstance(exc, RecordingDocumentError) else "unknown",
            "selection_rejected",
        )
    return GenerationOutcome(version, "selected", "ok")


def _checked_output(journal, raw: str, *, structured=False) -> str:
    """Return the reasoning-stripped output of one phase, or raise on failure."""
    check_phase_output(journal.read())
    text = raw if structured else _strip_reasoning(raw)
    if not text or text == _REASONING_ONLY_PLACEHOLDER.strip():
        raise ValueError("empty_generation")
    return text


def generate_summary_version(
    store,
    admission: GenerationAdmission,
    *,
    owner,
    select: bool = False,
    html_renderer=None,
    pdf_adapter=None,
    progress=lambda _: None,
) -> GenerationOutcome:
    """Generate on the calling worker using the explicit existing owner only.

    Duplicate/incomplete admissions never start another model call. A published
    bundle reconciles independently of selection, including after a crash.
    """
    if not callable(getattr(owner, "create_backend", None)):
        progress("Generation unavailable: existing owner required")
        raise ValueError("existing_owner_required")
    value = admission.to_dict()
    job = SummaryJob.from_payload(value["job"])
    if (
        not job.selection.load_verified
        or getattr(owner, "owner_id", None) != job.selection.receipt.owner_id
    ):
        progress("Generation unavailable: qualified existing owner required")
        raise ValueError("qualified_existing_owner_required")
    session = store.validate_address(value["recording_id"])
    recovered = assert_recovery_ready(session)
    if value.get("speech_recovery") != recovered.recovery_identity:
        raise ValueError("speech_recovery_changed")
    journal = _journal(session, value["admission_id"])
    version_id = value["admission_id"]
    target = SUMMARY_VERSIONS.at(session) / version_id
    if target.exists() or target.is_symlink():
        version = read_summary_version(session, version_id)
        if version.manifest["binding_digest"] != admission.sha256:
            raise ValueError("admission_collision")
        return (
            _select(store, value, version, journal)
            if select
            else GenerationOutcome(version, "unselected", "ok")
        )
    records = read_attempt(journal)
    if records != []:
        if records and records[0].get("binding_digest") != admission.sha256:
            raise ValueError("admission_collision")
        state = attempt_state(journal, records)
        return GenerationOutcome(
            None, "unknown", existing_attempt_code(state, version_id)
        )
    # The lease is held until the terminal record is durable, so a crashed
    # worker's journal is recognisably stale (see attempt_lease).
    lease = acquire_lease(journal)
    if lease is None:
        return GenerationOutcome(None, "unknown", "generation_in_progress")
    try:
        # The bundle's input.json is the admission; the journal binds it by
        # digest only, so requests.json carries no second full copy (audit C11).
        journal.append(
            {"kind": "admitted", "binding_digest": admission.sha256},
            require_empty=True,
        )
    except BaseException:
        os.close(lease)
        raise
    backend = None
    version = None
    try:
        # The digests are kept verbatim in the stored snapshot; rebuilding the
        # whole projection here would only re-copy the transcript.
        snapshot = value["snapshot"]
        prompts = admission_prompts(value)
        raw_path = session / "transcript.jsonl"
        if (
            raw_path.is_symlink()
            or digest(raw_path.read_bytes()) != snapshot["source_digest"]
        ):
            raise ValueError("source_drift")
        job = SummaryJob.from_payload(value["job"])
        identity = {
            "admission_digest": admission.sha256,
            "job": value["job"],
            "input_digest": snapshot["input_digest"],
        }
        progress("Generating immutable summary version")
        from scarecrow.rich_transcript.production import (
            output_artifacts,
            select_call,
        )

        rich_items, citation_status = None, "uncited"
        with bind_summary_job(job, owner=owner, progress=progress):
            backend = _create_backend(ctx_size=value["context_budget"])
            prompts, schema, citation_reason = select_call(value, backend)
            backend.load()
            if schema is not None and not backend.prepare_json(schema):
                prompts, schema, citation_reason = (
                    admission_prompts(value),
                    None,
                    "grammar_unsupported",
                )
            if schema is not None:
                identity["citation_contract"] = value["rich_transcript"]
            journal.append(
                {
                    "kind": "citation_mode",
                    "mode": "structured" if schema else "uncited",
                    "reason": citation_reason,
                }
            )
            started = time.monotonic()
            stats = GenerationStats(
                backend, prompts, Path(job.selection.asset.path).name
            )
            if schema is not None:
                from scarecrow.rich_transcript.source_plan import run_structured_phases

                summary, rich_items, citation_status, citation_reason = (
                    run_structured_phases(
                        value,
                        backend,
                        journal,
                        identity,
                        stats,
                        invoke_admitted_backend,
                        _checked_output,
                    )
                )
            else:
                outputs = []
                for index, prompt in enumerate(prompts):
                    phase = "initial" if len(prompts) == 1 else f"segment-{index}"
                    with bind_request_journal(journal, identity, phase):
                        output, tokens = invoke_admitted_backend(
                            backend,
                            journal,
                            identity,
                            phase,
                            prompt["system"],
                            prompt["user"],
                            value["context_budget"],
                            schema=schema,
                        )
                    stats.add(tokens)
                    outputs.append(
                        _checked_output(journal, output, structured=schema is not None)
                    )
                summary = outputs[0]
                level = 0
                while len(outputs) > 1:
                    groups = group_outputs(
                        outputs,
                        value["synthesis_prompt"],
                        context_budget=value["context_budget"],
                        output_budget=job.generation.output_budget,
                        chars_per_token=job.generation.chars_per_token,
                    )
                    merged = []
                    for number, group in enumerate(groups):
                        phase = (
                            "synthesis"
                            if len(groups) == 1 and level == 0
                            else f"synthesis-{level}-{number}"
                        )
                        with bind_request_journal(journal, identity, phase):
                            text, tokens = invoke_admitted_backend(
                                backend,
                                journal,
                                identity,
                                phase,
                                value["synthesis_prompt"],
                                SYNTHESIS_SEPARATOR.join(group),
                                value["context_budget"],
                            )
                        stats.add(tokens)
                        merged.append(_checked_output(journal, text))
                    outputs = merged
                    level += 1
                    summary = outputs[0]
        if value.get("template") is None and value.get("origin") != "targeted":
            # Custom templates define their own sections; targeted edits keep
            # whatever structure the parent had.
            check_summary_sections(summary)
        records = journal.read()
        requests_digest = validate_call_evidence(
            records,
            job=value["job"],
            context_budget=value["context_budget"],
            citation_contract=value.get("rich_transcript"),
        )
        # Targeted edits keep the parent's footer; fresh generations record
        # their own so every export re-renders the same Data band.
        if "footer_suffix" in value:
            summary += value["footer_suffix"]
        else:
            summary += stats.footer(summary, time.monotonic() - started)
        citation_artifacts = output_artifacts(
            value, summary, rich_items, citation_status, citation_reason
        )
        if citation_status != "cited":
            progress("Source citations: " + citation_status)
        version = publish_admitted_summary(
            session,
            value,
            summary,
            records,
            requests_digest,
            html_renderer=html_renderer,
            pdf_adapter=pdf_adapter,
            extra_artifacts=citation_artifacts,
        )
        journal.append(
            {
                "kind": "published",
                "version_id": version_id,
                "manifest_digest": digest(version.manifest_json),
            }
        )
    except Exception as exc:
        reason = exc.args[0] if isinstance(exc, ValueError) and exc.args else None
        if exc.args and exc.args[0] == "archive_output_truncated":
            reason = "truncated_output"
        code = reason if reason in OUTPUT_FAILURE_CODES else "generation_failed"
        # A bounded owner backend raises TimeoutError after stopping its model.
        if isinstance(exc, TimeoutError):
            code = "generation_timeout"
            progress("Summary model timed out; generation stopped")
        try:
            journal.append(
                {
                    "kind": "failed",
                    "code": code,
                    "exception_digest": digest(str(exc).encode()),
                }
            )
        except Exception:
            log.warning("Generation terminal journal unavailable: journal_failed")
        log.warning(
            "Immutable generation failed: %s digest=%s",
            code,
            digest(str(exc).encode()),
        )
        # Publication might have succeeded before fsync/journal failure. Report
        # unknown until a subsequent read reconciles it; never claim selection.
        return GenerationOutcome(version, "unknown", code)
    finally:
        os.close(lease)
        if backend is not None:
            try:
                backend.close()
            except Exception as exc:
                log.warning(
                    "Backend close failed: close_failed digest=%s",
                    digest(str(exc).encode()),
                )
    return (
        _select(store, value, version, journal)
        if select
        else GenerationOutcome(version, "unselected", "ok")
    )


def invoke_admitted_backend(
    backend, journal, identity, phase, system, user, budget, *, schema=None
):
    """Record actual owner invocation; GGUF adds its exact completion records."""
    request = {
        "identity": identity,
        "phase": phase,
        "system": system,
        "user": user,
        "context_budget": budget,
    }
    journal.append(
        {
            "kind": "owner_request",
            "request": request,
            "digest": digest(canonical(request)),
        }
    )
    if schema is not None:
        import json

        return backend.complete_json(
            system,
            user,
            json.loads(canonical(schema)),
            identity["job"]["generation"]["output_budget"],
        ), 0
    return backend.generate(system, user)


def publish_admitted_summary(
    session,
    value,
    summary,
    records,
    request_digest,
    *,
    html_renderer=None,
    pdf_adapter=None,
    publication_guard=None,
    defer_derivatives=False,
    extra_artifacts=None,
):
    """Publish matching derivatives from one frozen input without legacy IO.

    ``defer_derivatives`` publishes ``summary.md`` alone with deferred receipts so
    no renderer runs; see :func:`deferred_version_exports`.
    """
    events = admission_events(value)
    provenance = {
        "version_id": value["admission_id"],
        "input_digest": value["snapshot"]["input_digest"],
        "request_digest": request_digest,
        "summary_digest": digest(summary.encode()),
        "events_digest": digest(canonical(events, limit=None)),
        "settings_digest": digest(canonical(value["job"])),
    }
    staging = (
        None
        if defer_derivatives
        else Path(tempfile.mkdtemp(prefix=".generation-", dir=session))
    )
    try:
        if staging is None:
            artifacts, receipts = deferred_version_exports(summary, provenance)
        else:
            artifacts, receipts = render_version_exports(
                staging,
                summary_text=summary,
                events=events,
                stats=_parse_footer_stats(summary),
                provenance=provenance,
                html_renderer=html_renderer,
                pdf_adapter=pdf_adapter,
            )
        artifacts["input.json"] = canonical(value)
        artifacts["requests.json"] = canonical(records)
        if extra_artifacts:
            if set(extra_artifacts) - {"citations.json", "citation_status.json"}:
                raise ValueError("invalid_citation_artifacts")
            artifacts.update(extra_artifacts)
        return publish_summary_version(
            session,
            version_id=value["admission_id"],
            recording_id=value["recording_id"],
            input_digest=value["snapshot"]["input_digest"],
            binding_digest=digest(canonical(value)),
            artifacts=artifacts,
            provenance=provenance,
            derivatives=receipts,
            publication_guard=publication_guard,
        )
    finally:
        if staging is not None:
            shutil.rmtree(staging)
