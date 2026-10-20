"""Opt-in immutable generation using the canonical snapshot and existing owner.

Legacy adapters and revisions share this publication and selection service.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from scarecrow.atomic_io import fsync_directory
from scarecrow.meeting_types import meeting_type_from_events
from scarecrow.recording_document import RecordingDocumentError
from scarecrow.recording_document_projection import project_events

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
from .context_plan import SYNTHESIS_SEPARATOR, group_outputs, plan_prompts
from .footer import _parse_footer_stats, log
from .output_check import (
    OUTPUT_FAILURE_CODES,
    check_phase_output,
    check_summary_sections,
)
from .postprocess import deferred_version_exports, render_version_exports
from .prompts import (
    _SYNTHESIS_PROMPT,
    _append_meeting_policy,
    _build_prompt,
    _guidance_blocks,
)
from .requests import (
    RequestJournal,
    bind_request_journal,
    canonical,
    digest,
    safe_id,
    validate_call_evidence,
)
from .segments import _extract_segment_events
from .stored_snapshot import (
    admission_events,
    admission_prompts,
    compact_events,
    compact_prompts,
    compact_snapshot,
)
from .templates import validate_template
from .version_footer import GenerationStats
from .versions import SummaryVersion, publish_summary_version, read_summary_version


@dataclass(frozen=True, slots=True)
class GenerationAdmission:
    """All inputs and prompts copied at admission; no live config/context reads."""

    canonical_json: bytes

    def __post_init__(self):
        if type(self.canonical_json) is not bytes:
            raise ValueError("immutable_bytes_required")
        value = self.to_dict()
        if canonical(value) != self.canonical_json:
            raise ValueError("noncanonical_admission")
        safe_id(value["admission_id"])
        SummaryJob.from_payload(value["job"])

    def to_dict(self) -> dict:
        """Return a detached wire value."""
        return json.loads(self.canonical_json)

    @property
    def sha256(self) -> str:
        return digest(self.canonical_json)


@dataclass(frozen=True, slots=True)
class GenerationOutcome:
    """A bundle may be complete while selection is rejected or unknown."""

    version: SummaryVersion | None
    selection: str
    code: str


def overlay_live_speakers(events: list[dict], projection: dict, session: Path):
    """Name events from the session's live speaker journal (``speaker_ops.jsonl``).

    Process otherwise sees only human voice overrides and Process-time
    diarization, so speakers the live system identified (from the voice
    library or by human label) would be summarized by role. Events with a
    human voice override are left alone; a live human name sets ``speaker``; a
    library-matched (automatic) name sets ``speaker`` plus ``speaker_auto``
    only where no speaker exists. Lines the owner removed are dropped, so they
    reach neither summary nor tasks.

    With a roster a CONTEXT note lists every attendee in roster order (silent
    members included). Attendee names override diarization; unmatched
    placeholder names follow the automatic open-set rule and only fill an empty
    event speaker. A missing or unusable journal is a no-op.
    """
    from scarecrow.live_speaker_labels import JOURNAL_FILENAME, read_ops
    from scarecrow.recording_voice_assignments import live_journal_view

    if not (session / JOURNAL_FILENAME).is_file():
        return events
    try:
        ops, _skipped = read_ops(session)
        entries = [
            SimpleNamespace(
                entry_id=v["entry_id"],
                source=v.get("source") or "mic",
                entry_type=v["entry_type"],
            )
            for v in projection["entries"]
        ]
        view = live_journal_view(ops, entries) if ops else None
    except Exception:
        log.warning("live speaker names unavailable for summary", exc_info=True)
        return events
    if view is None or not (view.names or view.excluded or view.attendees):
        return events
    entry_ids = {
        v["source_digest"]: v["entry_id"]
        for v in projection["entries"]
        if v.get("source_digest")
    }
    attendees = []
    if view.attendees:  # a segment boundary starts a new prompt, so repeat it there
        note = "Attendees: " + ", ".join(view.attendees)
        attendees = [{"type": "note", "tag": "CONTEXT", "text": note}]
    result = list(attendees)
    for event in events:
        is_line = event.get("type") == "transcript"
        entry_id = entry_ids.get(event.get("_source_entry_digest"))
        if is_line and entry_id in view.excluded:
            continue
        hit = view.names.get(entry_id)
        keep = not is_line or event.get("_human_voice_override")
        if hit is None or keep:
            result.append(event)
        elif view.attendees and hit[0] in view.attendees:
            result.append(
                {
                    **{k: v for k, v in event.items() if k != "speaker_auto"},
                    "speaker": hit[0],
                    **({"speaker_auto": True} if hit[1] else {}),
                    "_human_voice_override": not hit[1],
                }
            )
        elif not hit[1]:
            result.append(
                {
                    **{k: v for k, v in event.items() if k != "speaker_auto"},
                    "speaker": hit[0],
                    "_human_voice_override": True,
                }
            )
        elif event.get("speaker"):
            result.append(event)
        else:
            result.append({**event, "speaker": hit[0], "speaker_auto": True})
        if event.get("type") == "segment_boundary":
            result.extend(attendees)
    return result


def summary_events(
    raw: bytes,
    projection: dict,
    session: Path,
    *,
    source_events: list[dict] | None = None,
) -> list[dict]:
    """Effective events every summary version is built from and exported with.

    The recording projection plus the live journal overlay (roster names,
    attendees note, removed lines). Model generation and human or non-model
    revisions share this one path, so a correction round never brings back a
    removed line or drops roster names.
    """
    events = (
        source_events
        if source_events is not None
        else [json.loads(line) for line in raw.splitlines() if line]
    )
    return overlay_live_speakers(
        project_events(events, projection), projection, session
    )


def admit_generation(
    store,
    recording_id: str,
    expected_revision: int,
    job: SummaryJob,
    *,
    admission_id: str,
    context_budget: int | None,
    context: str = "",
    task_guidance: str = "",
    live_draft: str = "",
    template: str | None = None,
    prior_context: dict | None = None,
) -> GenerationAdmission:
    """Freeze the actual guarded projection, raw source and explicit guidance.

    An invalid template or a context overflow is rejected here, before any
    admission is persisted or backend is created. ``context_budget=None``
    derives the window from the admitted job's own token heuristics.
    ``prior_context`` is evidence for an earlier-recordings block already in
    ``context``; it is recorded only when given, so admissions without one
    are unchanged.
    """
    safe_id(admission_id)
    if template is not None:
        validate_template(template)
    if context_budget is not None and (
        type(context_budget) is not int or not 0 < context_budget <= 524288
    ):
        raise ValueError("invalid_context_budget")
    snapshot = store.snapshot_for_job(recording_id, expected_revision)
    projection = snapshot.to_dict()
    session = store.validate_address(recording_id)
    transcript = session / "transcript.jsonl"
    if transcript.is_symlink():
        raise ValueError("source_symlink")
    raw = transcript.read_bytes()
    if digest(raw) != projection["source_digest"]:
        raise ValueError("source_drift")
    source_events = [json.loads(line) for line in raw.splitlines() if line]
    meeting_type = meeting_type_from_events(source_events)
    events = summary_events(raw, projection, session, source_events=source_events)
    n_segments = 1 + sum(e.get("type") == "segment_boundary" for e in events)
    parts = _extract_segment_events(events, n_segments)

    def segment_prompts(draft: str) -> list[dict]:
        built = []
        for part in parts:
            system, user, _ = _build_prompt(
                part,
                frozen_context=context,
                task_guidance=task_guidance,
                live_draft=draft,
                template=template,
                meeting_type=meeting_type,
            )
            if user.strip():
                built.append({"system": system, "user": user})
        return built

    prompts = segment_prompts(live_draft)
    if not prompts:
        raise ValueError("empty_input")
    frozen_job = SummaryJob.from_payload(job.to_payload())
    if not frozen_job.selection.load_verified:
        raise ValueError("qualified_selection_required")
    if context_budget is None:
        from .context_window import context_cap
        from .events import _compute_ctx_size, _estimate_tokens

        with bind_summary_job(frozen_job):
            context_budget = _compute_ctx_size(
                max(_estimate_tokens(p["system"] + p["user"]) for p in prompts)
            )
        cap = context_cap(Path(frozen_job.selection.asset.path))
        if cap:
            context_budget = min(context_budget, cap)
    synthesis_prompt = _append_meeting_policy(
        (
            _SYNTHESIS_PROMPT
            + ("\n\nPermanent context:\n" + context if context else "")
            + _guidance_blocks(task_guidance, live_draft)
        ),
        meeting_type,
    )
    sizes = {
        "context_budget": context_budget,
        "output_budget": frozen_job.generation.output_budget,
        "chars_per_token": frozen_job.generation.chars_per_token,
    }
    # A run of several requests reads the live draft once, in synthesis. A
    # single request has no synthesis, so the draft stays in its prompt.
    planned = None
    if live_draft:
        planned = plan_prompts(segment_prompts(""), synthesis_prompt, **sizes)
        if len(planned[0]) == 1:
            planned = None
    prompts, context_plan = planned or plan_prompts(prompts, synthesis_prompt, **sizes)
    value = {
        "admission_id": admission_id,
        "recording_id": recording_id,
        "expected_revision": expected_revision,
        "snapshot": compact_snapshot(projection),
        **compact_events(events, projection),
        "job": frozen_job.to_payload(),
        "context_budget": context_budget,
        "context": context,
        "task_guidance": task_guidance,
        "template": template,
        **compact_prompts(prompts, projection),
        "context_plan": context_plan,
        "synthesis_prompt": synthesis_prompt,
    }
    if live_draft:
        value["live_draft"] = live_draft
    if prior_context:
        value["prior_context"] = prior_context
    if meeting_type != "general":
        value["meeting_type"] = meeting_type
    return GenerationAdmission(canonical(value))


def _journal(session: Path, admission_id: str) -> RequestJournal:
    root = session / "summary_requests"
    if root.is_symlink():
        raise ValueError("journal_root_symlink")
    root.mkdir(mode=0o700, exist_ok=True)
    fsync_directory(session)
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


def _checked_output(journal, raw: str) -> str:
    """Return the reasoning-stripped output of one phase, or raise on failure."""
    check_phase_output(journal.read())
    text = _strip_reasoning(raw)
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
    journal = _journal(session, value["admission_id"])
    version_id = value["admission_id"]
    target = session / "summary_versions" / version_id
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
        with bind_summary_job(job, owner=owner, progress=progress):
            backend = _create_backend(ctx_size=value["context_budget"])
            backend.load()
            started = time.monotonic()
            stats = GenerationStats(
                backend, prompts, Path(job.selection.asset.path).name
            )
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
                    )
                stats.add(tokens)
                outputs.append(_checked_output(journal, output))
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
            records, job=value["job"], context_budget=value["context_budget"]
        )
        # Targeted edits keep the parent's footer; fresh generations record
        # their own so every export re-renders the same Data band.
        if "footer_suffix" in value:
            summary += value["footer_suffix"]
        else:
            summary += stats.footer(summary, time.monotonic() - started)
        version = publish_admitted_summary(
            session,
            value,
            summary,
            records,
            requests_digest,
            html_renderer=html_renderer,
            pdf_adapter=pdf_adapter,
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


def invoke_admitted_backend(backend, journal, identity, phase, system, user, budget):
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
