"""Opt-in immutable generation using the canonical snapshot and existing owner.

Legacy adapters and revisions share this publication and selection service.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from scarecrow.meeting_types import meeting_type_from_events
from scarecrow.recording_document_projection import project_events
from scarecrow.session_layout import SPEAKER_OPS

from .backends import (
    SummaryJob,
    bind_summary_job,
)
from .context_plan import plan_prompts
from .footer import log
from .prompts import (
    _SYNTHESIS_PROMPT,
    _append_meeting_policy,
    _build_prompt,
    _guidance_blocks,
)
from .requests import (
    canonical,
    digest,
    safe_id,
)
from .segments import _extract_segment_events
from .stored_snapshot import (
    compact_events,
    compact_prompts,
    compact_snapshot,
)
from .templates import validate_template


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
    event speaker. A missing journal is a legacy no-op; post-stop consumers
    reject malformed or partial journal views.
    """
    from scarecrow.live_speaker_journal_reads import (
        JournalUnavailable,
        read_journal_strict,
    )
    from scarecrow.live_speaker_labels import validate_op
    from scarecrow.mic_speaker_defaults import (
        is_generic_speaker_name,
        read_session_mic_speaker_default_identity,
    )
    from scarecrow.recording_voice_assignments import live_journal_view

    try:
        ops, _raw, journal_exists = read_journal_strict(
            SPEAKER_OPS.at(session), validate_op
        )
        default_identity = read_session_mic_speaker_default_identity(session)
        if not journal_exists and default_identity is None:
            return events
        entries = [
            SimpleNamespace(
                entry_id=v["entry_id"],
                source=v.get("source") or "mic",
                entry_type=v["entry_type"],
            )
            for v in projection["entries"]
        ]
        view = (
            live_journal_view(ops, entries, session_dir=session)
            if ops or default_identity
            else None
        )
    except JournalUnavailable:
        raise
    except Exception:
        log.warning("live speaker names unavailable for summary", exc_info=True)
        return events
    if view is None or not (
        view.names or view.excluded or view.attendees or view.configured_entries
    ):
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
        elif entry_id in view.configured_entries:
            current = event.get("speaker")
            if (
                hit[1]
                and isinstance(current, str)
                and not is_generic_speaker_name(current)
            ):
                result.append(event)
            else:
                result.append(
                    {
                        **{k: v for k, v in event.items() if k != "speaker_auto"},
                        "speaker": hit[0],
                        **({"speaker_auto": True} if hit[1] else {}),
                        **({"_human_voice_override": True} if not hit[1] else {}),
                    }
                )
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
    recovered_intervals=None,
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
    result = project_events(events, projection)
    recovered = (
        recovered_intervals
        if recovered_intervals is not None
        else assert_recovery_ready(session)
    )
    for interval in sorted(
        recovered.intervals, key=lambda item: (item.start_s, item.interval_id)
    ):
        event = {
            "type": "transcript",
            "elapsed": interval.start_s,
            "text": interval.text,
            "recovered_interval_id": interval.interval_id,
        }
        # Match the Mac timeline. Equal-time source events stay before recovered
        # speech, and recovered intervals use interval-id order.
        index = next(
            (
                i
                for i, existing in enumerate(result)
                if isinstance(existing.get("elapsed"), (int, float))
                and existing["elapsed"] > interval.start_s
            ),
            len(result),
        )
        result.insert(index, event)
    if recovered.incomplete_audio_notice:
        result.append(
            {
                "type": "note",
                "tag": "NOTE",
                "text": recovered.incomplete_audio_notice,
            }
        )
    return overlay_live_speakers(result, projection, session)


def assert_recovery_ready(session_dir: Path | str):
    """Return the verified speech recovery snapshot or reject partial input."""
    from scarecrow.recording_recovered_intervals import (
        assert_recovery_ready as read_recovery_ready,
    )

    try:
        return read_recovery_ready(session_dir)
    except RuntimeError as error:
        raise ValueError(str(error)) from error


def _admit_generation(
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
    citations: bool = True,
    frozen_snapshot=None,
    stable_key=None,
    connected_sources=(),
    rich_context=None,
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
    snapshot = frozen_snapshot
    projection = snapshot.to_dict()
    if projection.get("archive_export_unavailable") is not None:
        raise ValueError("speaker_journal_unavailable")
    session = store.validate_address(recording_id)
    transcript = session / "transcript.jsonl"
    if transcript.is_symlink():
        raise ValueError("source_symlink")
    from scarecrow.recording_document import _read_file_safe

    raw = _read_file_safe(transcript)
    if digest(raw) != projection["source_digest"]:
        raise ValueError("source_drift")
    recovered = assert_recovery_ready(session)
    source_events = [json.loads(line) for line in raw.splitlines() if line]
    meeting_type = meeting_type_from_events(source_events)
    events = summary_events(
        raw,
        projection,
        session,
        source_events=source_events,
        recovered_intervals=recovered,
    )
    n_segments = 1 + sum(e.get("type") == "segment_boundary" for e in events)
    parts = _extract_segment_events(events, n_segments)

    def segment_prompts(draft: str, frozen_context=context) -> list[dict]:
        built = []
        for part in parts:
            system, user, _ = _build_prompt(
                part,
                frozen_context=frozen_context,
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
        "speech_recovery": recovered.recovery_identity,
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
    if connected_sources and rich_context is not None:
        value["rich_context"] = rich_context
    if meeting_type != "general":
        value["meeting_type"] = meeting_type
    from scarecrow.rich_transcript.source_prompts import prepare_spec

    rich_system, _, _ = _build_prompt(
        events,
        frozen_context=(rich_context or "") if connected_sources else context,
        task_guidance=task_guidance,
        live_draft=live_draft,
        template=template,
        meeting_type=meeting_type,
    )
    rich_synthesis = _append_meeting_policy(
        _SYNTHESIS_PROMPT
        + (
            "\n\nPermanent context:\n" + (rich_context or "")
            if connected_sources and rich_context
            else "\n\nPermanent context:\n" + context
            if context and not connected_sources
            else ""
        )
        + _guidance_blocks(task_guidance, live_draft),
        meeting_type,
    )

    spec = prepare_spec(
        projection,
        events,
        prompts,
        template=template,
        enabled=citations,
        sizes=sizes,
        connected_sources=connected_sources,
        rich_prompts=[{"system": rich_system}],
        synthesis_system=rich_synthesis,
    )
    if live_draft and spec["mode"] != "uncited" and len(spec["requests"]) > 1:
        # As in ordinary multi-request generation, only synthesis sees the draft.
        initial_system, _, _ = _build_prompt(
            events,
            frozen_context=(rich_context or "") if connected_sources else context,
            task_guidance=task_guidance,
            live_draft="",
            template=template,
            meeting_type=meeting_type,
        )
        from scarecrow.rich_transcript.source_prompts import INSTRUCTION

        spec["system"] = initial_system + INSTRUCTION
    if spec["mode"] != "uncited" and stable_key is None:
        spec = {"mode": "uncited", "reason": "missing_recording_key"}
    if spec["mode"] != "uncited":
        spec["recording_key"] = stable_key
    value["rich_transcript"] = spec
    return GenerationAdmission(canonical(value))


def admit_generation(store, recording_id, expected_revision, job, **options):
    """Freeze effective input and stable identity under existing recording guards."""
    from scarecrow.prior_context.identity import recording_key
    from scarecrow.recording_document_mutations import require_guards
    from scarecrow.recording_effective_snapshot import effective_snapshot_for_document

    with store.trash_fence.acquire(recording_id) as permit:
        session = store.validate_address(recording_id)
        with store.session_lock(recording_id):
            doc = store.load_document(recording_id)
            require_guards(doc, expected_revision, doc.source_sha256)
            snapshot = effective_snapshot_for_document(doc, session)
            key = recording_key(session)
            result = _admit_generation(
                store,
                recording_id,
                expected_revision,
                job,
                frozen_snapshot=snapshot,
                stable_key=key,
                **options,
            )
            permit.check_current()
            return result
