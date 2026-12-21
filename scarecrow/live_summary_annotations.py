"""Independent, revision-fenced annotation contributions for live summaries."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from copy import deepcopy

from scarecrow.annotations import active_annotations
from scarecrow.live_summary_context import (
    CONTEXT_REBASE_CHUNK_ITEMS,
    MAX_CONTEXT_REBASE_CHUNKS_PER_REFRESH,
    OVERVIEW_REWRITE_CHARS,
    bounded_transcript_tail,
    context_evidence_signature_from_rows,
    context_items_signature,
    context_rebase_chunks,
    context_rebase_prompt,
    context_rebase_system,
    context_signature,
    fit_context_rebase_chunks,
    join_overview_segments,
    split_overview,
    strip_leading_speaker_prefix,
)
from scarecrow.live_summary_dedup import repeats_shown_point
from scarecrow.live_summary_requests import (
    CONTEXT_BYTES,
    MAX_CONTENT_ATTEMPTS,
    MAX_LINES,
    NOTE_BYTES,
    Request,
    context_rebase_schema,
    item_ids,
    output_schema,
    parse_context_rebase_output,
    parse_output,
    recent_context,
)
from scarecrow.live_summary_roster import ATTRIBUTION_MAY_LAG
from scarecrow.live_summary_sections import (
    _LIST_KEYS,
    deduplicate_section_items,
    speaker_name_map,
    stamp_sections,
)
from scarecrow.live_summary_sections import PASS_B_SYSTEM as ANNOTATION_SYSTEM
from scarecrow.meeting_types import summary_policy


def annotation_revisions(events) -> dict[str, tuple[str, dict]]:
    """Identify each current note and its latest effective revision."""
    result = {}
    for index, note in enumerate(active_annotations(events)):
        encoded = json.dumps(
            note, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        revision = hashlib.sha256(encoded.encode()).hexdigest()
        identity = note.get("annotation_id") or f"legacy:{index}:{revision}"
        result[str(identity)] = (revision, note)
    return result


def _context_revisions(current: Mapping[str, tuple[str, dict]]) -> dict:
    """Select context notes; tasks and ordinary notes keep their own pass."""
    return {
        identity: value
        for identity, value in current.items()
        if str(value[1].get("tag", "")).upper() == "CONTEXT"
    }


# Tags that never get their own note pass: context rebases the summary, the
# Participants roster reaches it through speaker names, and the recording name
# is a title. Summarizing either of the last two only echoed shown points.
_NOT_NOTE_TAGS = frozenset({"CONTEXT", "SPEAKERS", "NAME"})

_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+")


def _sentence_key(sentence: str) -> str:
    return " ".join(sentence.split()).casefold()


def _append_overview(base: str, addition: str) -> str:
    """Append only the sentences of ``addition`` that ``base`` does not contain.

    Pass B can echo the transcript overview it was shown; sentences are compared
    with whitespace and case normalized so the echo is not shown twice.
    """
    seen = {_sentence_key(part) for part in _SENTENCE_BREAK.split(base) if part.strip()}
    fresh = []
    for part in _SENTENCE_BREAK.split(addition.strip()):
        key = _sentence_key(part)
        if key and key not in seen:
            seen.add(key)
            fresh.append(part.strip())
    return " ".join([base, *fresh]).strip()


def compose(stored: Mapping | None, overlays: Mapping) -> dict:
    """Rebuild display from immutable transcript history plus independent notes."""
    result = {
        "overview": str((stored or {}).get("overview", "")),
        **{key: list((stored or {}).get(key, []) or []) for key in _LIST_KEYS},
    }
    for record in overlays.values():
        contribution = record.get("sections")
        if not contribution:
            continue
        overview = str(contribution.get("overview", ""))
        if overview:
            result["overview"] = _append_overview(result["overview"], overview)
        for key in _LIST_KEYS:
            for item in contribution.get(key, []) or []:
                text = str(item.get("text", "")) if isinstance(item, Mapping) else ""
                if not repeats_shown_point(text, result[key]):
                    result[key].append(item)
    return result


class LiveSummaryAnnotationMixin:
    """Reconcile a compact job per changed note, retaining every unrelated note."""

    def _context_key(self, contexts: Mapping, speaker_names: Mapping[str, str]) -> str:
        return context_signature(
            contexts, speaker_names, getattr(self, "_prior_digest", "")
        )

    def _sync_annotations(self) -> dict:
        current = {
            identity: value
            for identity, value in annotation_revisions(self._annotation_events).items()
            if str(value[1].get("tag", "")).upper() not in _NOT_NOTE_TAGS
        }
        for identity in list(self._overlays):
            if (
                identity not in current
                or self._overlays[identity]["revision"] != current[identity][0]
            ):
                del self._overlays[identity]
        for identity, (revision, _) in current.items():
            self._overlays.setdefault(
                identity,
                {
                    "revision": revision,
                    "attempts": 0,
                    "status": "pending",
                    "sections": None,
                },
            )
        return current

    def _context_rebase_snapshot(self):
        """Freeze the complete summary prefix and a bounded recent evidence tail."""
        with self._lock:
            stored = deepcopy(self._stored_state)
            included = tuple(sorted(self._included_entries))
            lines = [line for line in self._all_lines if line.entry_id in included]
            entry_speakers = self._speaker_ids()
            events = list(self._annotation_events)
            names, canonical = self._name_index()
            prior_speaker_map = dict(self._context_applied_speaker_map)
            meeting_type = self._meeting_type
            meeting_policy = summary_policy(meeting_type)
        speaker_names = speaker_name_map(names, canonical)
        current_contexts = _context_revisions(annotation_revisions(events))
        signature = self._context_key(current_contexts, speaker_names)
        if not stored or not lines:
            return signature, None, False

        history = item_ids(stored, "transcript")
        context_data = [
            {"annotation_id": identity, "text": note.get("text", "")}
            for identity, (_, note) in sorted(current_contexts.items())
        ]
        if (
            len(json.dumps(context_data, ensure_ascii=False).encode("utf-8"))
            > CONTEXT_BYTES
        ):
            return signature, None, True
        transcript = [
            {
                "entry_id": line.entry_id,
                "elapsed": line.elapsed,
                "speaker_id": canonical(
                    str(entry_speakers.get(line.entry_id, "unknown"))
                ),
                "text": line.text,
            }
            for line in lines
        ]
        tail = bounded_transcript_tail(transcript, MAX_LINES)
        speaker_changes = bounded_transcript_tail(
            [
                row
                for row in transcript
                if row["entry_id"] in prior_speaker_map
                and prior_speaker_map[row["entry_id"]] != row["speaker_id"]
            ],
            MAX_LINES,
        )
        evidence_signature = context_evidence_signature_from_rows(transcript, included)
        items = [
            {
                "id": item["id"],
                "section": section,
                "text": item.get("text", ""),
                "t": item.get("t"),
            }
            for section in _LIST_KEYS
            for item in history.get(section, []) or []
            if isinstance(item, Mapping) and isinstance(item.get("id"), str)
        ]
        if len({item["id"] for item in items}) != len(items):
            return signature, None, True
        item_chunks = [
            items[offset : offset + CONTEXT_REBASE_CHUNK_ITEMS]
            for offset in range(0, len(items), CONTEXT_REBASE_CHUNK_ITEMS)
        ] or [[]]
        raw_overview = str(history.get("overview", ""))
        overview_text, existing_overview_ids = strip_leading_speaker_prefix(
            raw_overview
        )
        overview_segments = split_overview(overview_text)
        chunks = context_rebase_chunks(overview_text, item_chunks)
        return (
            signature,
            {
                "history": history,
                "overview_source": raw_overview,
                "overview_segments": [None] * len(overview_segments),
                "overview_ids_by_segment": [[] for _ in overview_segments],
                "overview_existing_ids": existing_overview_ids,
                "chunks": chunks,
                "tail": tail,
                "speaker_changes": speaker_changes,
                "context_data": context_data,
                "speaker_names": speaker_names,
                "meeting_type": meeting_type,
                "meeting_policy": meeting_policy,
                "prior_block": getattr(self, "_prior_block", ""),
                "evidence_signature": evidence_signature,
                "covered_entry_ids": included,
                "covered_items": items,
            },
            False,
        )

    def _rebase_context(self, generation: int) -> None:
        """Resume a frozen, chunked summary rebase without starving live appends."""
        for _ in range(MAX_CONTEXT_REBASE_CHUNKS_PER_REFRESH):
            with self._lock:
                if not self._valid_generation(generation):
                    return
                events = list(self._annotation_events)
                current_contexts = _context_revisions(annotation_revisions(events))
                names, canonical = self._name_index()
                speaker_names = speaker_name_map(names, canonical)
                signature = self._context_key(current_contexts, speaker_names)
                if (
                    self._context_applied_signature is None
                    and not current_contexts
                    and (
                        not speaker_names or self._last_pass_a_name_map == speaker_names
                    )
                ):
                    self._context_applied_signature = signature
                    ids = tuple(sorted(self._included_entries))
                    self._context_applied_evidence_ids = ids
                    self._context_applied_evidence_signature = (
                        self._context_evidence_signature(ids)
                    )
                    self._context_applied_speaker_map = self._context_speaker_map(ids)
                evidence_changed = bool(self._context_applied_evidence_ids) and (
                    self._context_evidence_signature(self._context_applied_evidence_ids)
                    != self._context_applied_evidence_signature
                )
                needs_rebase = (
                    signature != self._context_applied_signature or evidence_changed
                )
                if not needs_rebase:
                    self._context_rebase_job = None
                    self._warnings.discard("context_rebase_unavailable")
                    return
                failed_evidence_matches = bool(
                    self._context_failed_evidence_ids
                    and self._context_evidence_signature(
                        self._context_failed_evidence_ids
                    )
                    == self._context_failed_evidence_signature
                )
                if (
                    signature == self._context_failed_signature
                    and failed_evidence_matches
                ):
                    return
                if "context_rebase" in self._unavailable_kinds:
                    self._hold_stale_history(signature, failed_evidence_matches)
                    return
                job = self._context_rebase_job
                if job is not None and (
                    job["signature"] != signature
                    or self._context_evidence_signature(job["covered_entry_ids"])
                    != job["evidence_signature"]
                    or context_items_signature(self._stored_state, job["covered_items"])
                    != job["items_signature"]
                    or not str(
                        (self._stored_state or {}).get("overview", "")
                    ).startswith(job["overview_source"])
                ):
                    self._context_rebase_job = None
                    job = None
                if job is None:
                    self._context_rebase_job = None

            if job is None:
                signature, snapshot, exceeds_budget = self._context_rebase_snapshot()
                if snapshot is None:
                    if not exceeds_budget:
                        return
                    with self._lock:
                        self._context_failed_signature = signature
                        self._context_failed_evidence_ids = tuple(
                            sorted(self._included_entries)
                        )
                        self._context_failed_evidence_signature = (
                            self._context_evidence_signature(
                                self._context_failed_evidence_ids
                            )
                        )
                        self._warnings.add("context_rebase_unavailable")
                    return
                snapshot["signature"] = signature
                snapshot["attempts"] = 0
                snapshot["next_index"] = 0
                snapshot["items_signature"] = context_items_signature(
                    snapshot["history"], snapshot["covered_items"]
                )
                if not fit_context_rebase_chunks(snapshot):
                    with self._lock:
                        self._context_failed_signature = signature
                        self._context_failed_evidence_ids = tuple(
                            snapshot["covered_entry_ids"]
                        )
                        self._context_failed_evidence_signature = snapshot[
                            "evidence_signature"
                        ]
                        self._warnings.add("context_rebase_unavailable")
                    return
                with self._lock:
                    if not self._valid_generation(generation):
                        return
                    latest_contexts = _context_revisions(
                        annotation_revisions(self._annotation_events)
                    )
                    latest_names, latest_canonical = self._name_index()
                    latest_signature = self._context_key(
                        latest_contexts,
                        speaker_name_map(latest_names, latest_canonical),
                    )
                    if latest_signature != signature:
                        self._annotation_dirty = True
                        continue
                    if (
                        self._context_evidence_signature(snapshot["covered_entry_ids"])
                        != snapshot["evidence_signature"]
                        or context_items_signature(
                            self._stored_state, snapshot["covered_items"]
                        )
                        != snapshot["items_signature"]
                    ):
                        self._annotation_dirty = True
                        continue
                    self._context_rebase_job = snapshot
                    job = snapshot

            index = job["next_index"]
            prompt, target_state = context_rebase_prompt(job, index)
            if prompt is None:
                with self._lock:
                    self._context_failed_signature = signature
                    self._context_failed_evidence_ids = tuple(job["covered_entry_ids"])
                    self._context_failed_evidence_signature = job["evidence_signature"]
                    self._context_rebase_job = None
                    self._warnings.add("context_rebase_unavailable")
                return
            chunk = job["chunks"][index]
            include_overview = "overview_index" in chunk
            request = Request(
                self._meeting_system_prompt(
                    context_rebase_system(chunk), job["meeting_type"]
                ),
                prompt,
                context_rebase_schema(
                    include_overview=include_overview,
                    overview_max_chars=OVERVIEW_REWRITE_CHARS,
                ),
                kind="context_rebase",
            )
            raw, outcome, child = self._exchange(request, generation)
            parsed = parse_context_rebase_output(
                raw,
                target_state,
                job["speaker_names"],
                include_overview=include_overview,
                overview_max_chars=OVERVIEW_REWRITE_CHARS,
                metadata=getattr(child, "last_completion_metadata", {}),
            )
            with self._lock:
                if not self._valid_generation(generation):
                    return
                latest_contexts = _context_revisions(
                    annotation_revisions(self._annotation_events)
                )
                latest_names, latest_canonical = self._name_index()
                latest_signature = self._context_key(
                    latest_contexts,
                    speaker_name_map(latest_names, latest_canonical),
                )
                if (
                    latest_signature != job["signature"]
                    or self._context_evidence_signature(job["covered_entry_ids"])
                    != job["evidence_signature"]
                    or context_items_signature(self._stored_state, job["covered_items"])
                    != job["items_signature"]
                    or not str(
                        (self._stored_state or {}).get("overview", "")
                    ).startswith(job["overview_source"])
                ):
                    self._context_rebase_job = None
                    self._annotation_dirty = True
                    return
                if outcome == "deferred":
                    self._annotation_dirty = True
                    return
                if outcome == "structural" or parsed is None:
                    if parsed is None and outcome != "structural":
                        self._log_invalid_output(
                            "context_rebase", raw, child, append=False
                        )
                    job["attempts"] += 1
                    if (
                        job["attempts"] >= MAX_CONTENT_ATTEMPTS
                        or outcome == "structural"
                    ):
                        self._context_failed_signature = job["signature"]
                        self._context_failed_evidence_ids = tuple(
                            job["covered_entry_ids"]
                        )
                        self._context_failed_evidence_signature = job[
                            "evidence_signature"
                        ]
                        self._context_rebase_job = None
                        self._warnings.add("context_rebase_unavailable")
                    else:
                        self._annotation_dirty = True
                    return

                job["attempts"] = 0
                if include_overview:
                    overview_index = chunk["overview_index"]
                    job["overview_segments"][overview_index] = parsed["overview"]
                    job["overview_ids_by_segment"][overview_index] = parsed[
                        "overview_speaker_ids"
                    ]
                rewrites = {item["id"]: item for item in parsed["rewrites"]}
                job.setdefault("rewrites", {}).update(rewrites)
                job["next_index"] += 1
                if job["next_index"] < len(job["chunks"]):
                    self._annotation_dirty = True
                    continue

                latest = item_ids(deepcopy(self._stored_state or {}), "transcript")
                baseline_overview = job["overview_source"]
                latest_overview = str(latest.get("overview", ""))
                rebased_overview = self._attribute_names(
                    join_overview_segments(job["overview_segments"]),
                    list(
                        dict.fromkeys(
                            identity
                            for segment_ids in job["overview_ids_by_segment"]
                            for identity in segment_ids
                        )
                    ),
                    latest_names,
                )
                if latest_overview == baseline_overview:
                    latest["overview"] = rebased_overview
                elif latest_overview.startswith(baseline_overview):
                    suffix = latest_overview[len(baseline_overview) :]
                    latest["overview"] = f"{rebased_overview}{suffix}"
                else:
                    self._context_rebase_job = None
                    self._annotation_dirty = True
                    return
                for section in _LIST_KEYS:
                    prior_texts = {
                        item.get("id"): item.get("text")
                        for item in latest.get(section, [])
                        if isinstance(item, Mapping) and "id" in item
                    }
                    updated = []
                    for value in latest.get(section, []) or []:
                        item = dict(value) if isinstance(value, Mapping) else value
                        rewrite = (
                            job.get("rewrites", {}).get(item.get("id"))
                            if isinstance(item, dict)
                            else None
                        )
                        if rewrite is not None and rewrite["section"] == section:
                            item["text"] = self._attribute_names(
                                rewrite["text"],
                                rewrite["speaker_ids"],
                                latest_names,
                            )
                        updated.append(item)
                    modified_ids = {
                        item["id"]
                        for item in updated
                        if isinstance(item, Mapping)
                        and "id" in item
                        and item.get("text") != prior_texts.get(item["id"])
                    }
                    latest[section] = deduplicate_section_items(
                        updated, rewritten_ids=modified_ids
                    )
                self._stored_state = latest
                self._context_applied_signature = job["signature"]
                self._context_applied_evidence_ids = tuple(
                    sorted(self._included_entries)
                )
                self._context_applied_evidence_signature = (
                    self._context_evidence_signature(self._context_applied_evidence_ids)
                )
                self._context_applied_speaker_map = self._context_speaker_map(
                    self._context_applied_evidence_ids
                )
                self._context_failed_signature = None
                self._context_failed_evidence_signature = None
                self._context_failed_evidence_ids = ()
                self._context_rebase_job = None
                self._last_pass_a_name_map = dict(latest_names)
                self._warnings.discard("context_rebase_unavailable")
                return

    def _hold_stale_history(self, signature, failed_evidence_matches: bool) -> None:
        """Flag history no rebase can re-derive after the child rejected one.

        Lock held. A changed speaker on a line the failed rebase covered (a
        merge, assignment or roster move) also flags attribution. Recording the
        current state as failed keeps the change from re-arming the refresh.
        """
        self._warnings.add("context_rebase_unavailable")
        if self._context_failed_evidence_ids and not failed_evidence_matches:
            self._warnings.add(ATTRIBUTION_MAY_LAG)
        ids = tuple(sorted(self._included_entries))
        self._context_failed_signature = signature
        self._context_failed_evidence_ids = ids
        self._context_failed_evidence_signature = self._context_evidence_signature(ids)
        self._context_rebase_job = None

    @staticmethod
    def _attribute_names(text: str, speaker_ids, speaker_names) -> str:
        """Store model-selected IDs so display names remain renameable."""
        identities = list(
            dict.fromkeys(sid for sid in speaker_ids if sid in speaker_names)
        )
        markers = ", ".join(f"[S:{identity}]" for identity in identities)
        if len(identities) == 1 and re.match(r"^['\u2019]s\b", text):
            return f"{markers}{text}"
        return f"{markers}: {text}" if markers else text

    def _context_evidence_signature(self, entry_ids=None) -> str:
        """Fingerprint selected transcript IDs, excluding later live appends."""
        with self._lock:
            included = set(self._included_entries)
            selected = included if entry_ids is None else set(entry_ids)
            lines = [line for line in self._all_lines if line.entry_id in selected]
            speaker_ids = self._speaker_ids()
            _, canonical = self._name_index()
        rows = [
            {
                "entry_id": line.entry_id,
                "speaker_id": canonical(str(speaker_ids.get(line.entry_id, "unknown"))),
                "elapsed": line.elapsed,
                "text": line.text,
            }
            for line in lines
        ]
        return context_evidence_signature_from_rows(rows, selected)

    def _context_speaker_map(self, entry_ids=None) -> dict[str, str]:
        """Capture canonical folded IDs for covered transcript entries."""
        with self._lock:
            selected = (
                set(self._included_entries) if entry_ids is None else set(entry_ids)
            )
            assignments = self._speaker_ids()
            _, canonical = self._name_index()
        return {
            identity: canonical(str(assignments.get(identity, "unknown")))
            for identity in selected
        }

    def _update_display(self, generation: int, **_unused) -> None:
        self._rebase_context(generation)
        with self._lock:
            if not self._valid_generation(generation):
                return
            current = self._sync_annotations()
            stored = self._stored_state
            # Retraction is immediate, even if a replacement job later fails.
            self._annotated = compose(stored, self._overlays)
        for identity, (revision, note) in current.items():
            with self._lock:
                record = self._overlays.get(identity)
                if not record or record["status"] in {"ok", "failed"}:
                    continue
                if "annotation" in self._unavailable_kinds:
                    record["status"] = "failed"  # the child rejects note output
                    continue
            if not self._valid_generation(generation) or self._busy():
                break
            text = str(note.get("text", ""))
            if len(text.encode()) > NOTE_BYTES:
                with self._lock:
                    record["status"] = "failed"
                continue
            annotation_json = json.dumps(
                {"tag": note.get("tag"), "text": text}, ensure_ascii=False
            )
            request = Request(
                self._meeting_system_prompt(ANNOTATION_SYSTEM),
                f"Transcript-only summary (read-only):\n{recent_context(stored)}\n\n"
                f"Current annotation:\n{annotation_json}",
                output_schema(annotation=True),
                kind="annotation",
            )
            with self._lock:
                record["status"] = "running"
                self._set_activity("preparing", reason="updated_notes_tasks")
            raw, outcome, child = self._exchange(request, generation)
            parsed = parse_output(
                raw,
                annotation=True,
                metadata=getattr(child, "last_completion_metadata", {}),
            )
            with self._lock:
                if not self._valid_generation(generation):
                    return
                latest = annotation_revisions(self._annotation_events)
                if latest.get(identity, (None,))[0] != revision:
                    self._sync_annotations()
                    continue
                if outcome == "deferred":
                    record["status"] = "pending"
                    continue
                if outcome == "structural":
                    record["status"] = "failed"
                elif parsed is None:
                    record["attempts"] += 1
                    self._next_allowed = max(
                        self._next_allowed, self._clock() + record["attempts"]
                    )
                    record["status"] = (
                        "failed"
                        if record["attempts"] >= MAX_CONTENT_ATTEMPTS
                        else "pending"
                    )
                    if child is not None:
                        self._log_invalid_output("B", raw, child, append=False)
                else:
                    # Ignore model timestamps; provenance belongs to this note.
                    from scarecrow.live_transcript_projection import finite_elapsed

                    stamp = finite_elapsed(note.get("elapsed"))
                    clean = stamp_sections(parsed, None, stamp)
                    for key in _LIST_KEYS:
                        for item in clean[key]:
                            item["t"] = stamp
                    record.update(
                        status="ok",
                        sections=item_ids(clean, f"note:{identity}:{revision}"),
                    )
        with self._lock:
            if not self._valid_generation(generation):
                return
            self._sync_annotations()
            self._warnings.discard("annotations_unavailable")
            # Stopped notes are not retryable; annotations_stopped covers them.
            if "annotation" not in self._unavailable_kinds and any(
                r["status"] != "ok" for r in self._overlays.values()
            ):
                self._warnings.add("annotations_unavailable")
            current_contexts = _context_revisions(
                annotation_revisions(self._annotation_events)
            )
            names, canonical = self._name_index()
            current_key = self._context_key(
                current_contexts, speaker_name_map(names, canonical)
            )
            evidence_changed = bool(self._context_applied_evidence_ids) and (
                self._context_evidence_signature(self._context_applied_evidence_ids)
                != self._context_applied_evidence_signature
            )
            failed_evidence_matches = bool(
                self._context_failed_evidence_ids
                and self._context_evidence_signature(self._context_failed_evidence_ids)
                == self._context_failed_evidence_signature
            )
            has_context_history = self._stored_state is not None and bool(
                self._included_entries
            )
            self._annotation_dirty = any(
                r["status"] == "pending" for r in self._overlays.values()
            ) or (
                has_context_history
                and (
                    current_key != self._context_applied_signature
                    or evidence_changed
                    or self._context_rebase_job is not None
                )
                and not (
                    current_key == self._context_failed_signature
                    and failed_evidence_matches
                )
            )
            self._annotated = compose(self._stored_state, self._overlays)
            self._publish_locked(
                self._annotated, self._stored_state, self._composed_status()
            )
