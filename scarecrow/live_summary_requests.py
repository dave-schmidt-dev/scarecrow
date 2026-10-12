"""Finite, model-independent budgets and validation for summary requests."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from scarecrow.live_summary_context import (
    MAX_CONTEXT_REWRITES,
)
from scarecrow.live_summary_context import (
    context_signature as _context_signature,
)
from scarecrow.live_summary_context import (
    strip_leading_speaker_prefix as _strip_leading_speaker_prefix,
)
from scarecrow.live_summary_sections import (
    _LIST_KEYS,
    _PLACEHOLDER,
    _Line,
    _render_stored_summary,
    speaker_name_map,
)

log = logging.getLogger(__name__)

INPUT_BYTES = 4096
CONTEXT_BYTES = 2048
NOTE_BYTES = 2048
OUTPUT_BYTES = 8192
ITEM_CHARS = 240
ITEMS_PER_SECTION = 3
MAX_LINES = 16
MAX_CONTENT_ATTEMPTS = 3
MAX_TRANSPORT_ATTEMPTS = 3
BACKOFF_SECONDS = 1.0
MAX_SYSTEMATIC_BACKOFF_SECONDS = 30.0
# Valid JSON that fails validation says nothing about the batch's transcript text,
# so shrinking or quarantining the batch cannot cure it.
SYSTEMATIC_REJECTIONS = frozenset({"invalid_section_shape", "invalid_speaker_label"})
WARNING_VALIDATION_REJECTED = "summary_validation_rejected"
SEED_FILENAME = "live_summary_seed.json"

_UNSUPPORTED_SPEAKER_LABEL = re.compile(
    r"^\s*(?:speaker\s*(?:\d+)?|unidentified(?:\s+speaker)?|"
    r"unknown(?:\s+speaker)?)\s*:",
    re.IGNORECASE,
)


def _leading_display_label(text: str, speaker_names) -> tuple[str, str] | None:
    """Recognize only a leading label matching an explicit roster display name."""
    for name in dict.fromkeys(str(name) for name in speaker_names.values() if name):
        match = re.match(
            r"^\s*" + re.escape(name) + r"\s*:\s*(?P<body>\S.*)$",
            text,
            re.IGNORECASE,
        )
        if match is not None:
            return name, match.group("body")
    return None


def _speaker_label_ids(label: str, speaker_names: Mapping[str, str]) -> list[str]:
    """Return all exact display-name mappings so collisions fail closed."""
    folded = label.casefold()
    return [
        identity
        for identity, name in speaker_names.items()
        if name and str(name).casefold() == folded
    ]


def _strip_unmapped_markers(text: str, speaker_ids: set[str]) -> str:
    """Drop ``[S:id]`` markers for unmapped speakers and keep the summary text."""
    stripped = _PLACEHOLDER.sub(
        lambda match: match.group(0) if match.group(1) in speaker_ids else "", text
    )
    stripped = re.sub(r"[ \t]{2,}", " ", stripped).strip()
    return re.sub(r"^:\s*", "", stripped)


def _canonicalize_pass_a_text(text: str, speaker_ids: set[str], speaker_names):
    """Validate markers and convert a unique explicit name label to its ID.

    A marker for a speaker outside the name map cannot be rendered, so it is
    removed (the item text stays) instead of invalidating the whole batch.
    """
    if any(identity not in speaker_ids for identity in _PLACEHOLDER.findall(text)):
        text = _strip_unmapped_markers(text, speaker_ids)
    marker_ids = _PLACEHOLDER.findall(text)
    _, leading_ids = _strip_leading_speaker_prefix(text)
    if marker_ids:
        if marker_ids != leading_ids or len(set(marker_ids)) != len(marker_ids):
            return None
        return text

    label = _leading_display_label(text, speaker_names or {})
    if label is not None:
        identity_matches = _speaker_label_ids(label[0], speaker_names or {})
        if len(identity_matches) != 1 or identity_matches[0] not in speaker_ids:
            return None
        return f"[S:{identity_matches[0]}]: {label[1]}"
    if _UNSUPPORTED_SPEAKER_LABEL.match(text):
        return None
    return text


class StructuralError(RuntimeError):
    """A child cannot honor the bounded generation contract."""


@dataclass(frozen=True)
class Request:
    """A bounded summary, context rebase, note, or formatting request."""

    system: str
    prompt: str
    schema: dict
    max_tokens: int = 2048
    kind: str = "summary"
    grammar: str | None = None


def output_schema(*, annotation: bool = False) -> dict:
    """Return a capped schema; every field is required and extras are forbidden."""
    overview = "overview" if annotation else "overview_add"
    properties = {overview: {"type": "string", "maxLength": ITEM_CHARS}}
    properties.update(
        {
            key: {
                "type": "array",
                "maxItems": ITEMS_PER_SECTION,
                "items": {"type": "string", "maxLength": ITEM_CHARS},
            }
            for key in _LIST_KEYS
        }
    )
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def context_rebase_schema(
    *, include_overview: bool = True, overview_max_chars: int = ITEM_CHARS
) -> dict:
    """Return a bounded schema for one chunk of a context rebase."""
    rewrite = {
        "type": "object",
        "properties": {
            "id": {"type": "string", "maxLength": 128},
            "section": {"type": "string", "enum": list(_LIST_KEYS)},
            "text": {"type": "string", "maxLength": ITEM_CHARS},
            "speaker_ids": {
                "type": "array",
                "maxItems": 8,
                "items": {"type": "string", "maxLength": 128},
            },
        },
        "required": ["id", "section", "text", "speaker_ids"],
        "additionalProperties": False,
    }
    properties = {
        "rewrites": {
            "type": "array",
            "maxItems": MAX_CONTEXT_REWRITES,
            "items": rewrite,
        }
    }
    if include_overview:
        properties = {
            "overview": {"type": "string", "maxLength": overview_max_chars},
            "overview_speaker_ids": {
                "type": "array",
                "maxItems": 8,
                "items": {"type": "string", "maxLength": 128},
            },
            **properties,
        }
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def parse_context_rebase_output(
    raw: object,
    state: Mapping,
    speaker_names: Mapping[str, str],
    *,
    include_overview: bool = True,
    overview_max_chars: int = ITEM_CHARS,
    metadata=None,
) -> dict | None:
    """Validate one bounded rewrite chunk against existing IDs and speakers."""
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > OUTPUT_BYTES:
        return None
    if (metadata or {}).get("finish_reason") == "length":
        return None

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    try:
        value = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, TypeError):
        return None
    schema = context_rebase_schema(
        include_overview=include_overview,
        overview_max_chars=overview_max_chars,
    )
    if not isinstance(value, dict) or set(value) != set(schema["required"]):
        return None
    rewrites = value["rewrites"]
    overview = value.get("overview")
    overview_ids = value.get("overview_speaker_ids", [])
    known_speakers = set(speaker_names)

    def canonical_text(text: str, speaker_ids: list[str]) -> str | None:
        marker_ids = _PLACEHOLDER.findall(text)
        clean_text, leading_ids = _strip_leading_speaker_prefix(text)
        if marker_ids:
            if (
                marker_ids != leading_ids
                or leading_ids != speaker_ids
                or len(set(marker_ids)) != len(marker_ids)
            ):
                return None
            return clean_text
        label = _leading_display_label(text, speaker_names)
        if label is not None:
            identity_matches = _speaker_label_ids(label[0], speaker_names)
            if len(identity_matches) != 1 or identity_matches != speaker_ids:
                return None
            return label[1]
        if _UNSUPPORTED_SPEAKER_LABEL.match(text):
            return None
        return clean_text

    if include_overview:
        if not isinstance(overview, str) or len(overview) > overview_max_chars:
            return None
        if not isinstance(overview_ids, list) or len(overview_ids) > 8:
            return None
        if any(
            not isinstance(sid, str) or sid not in known_speakers
            for sid in overview_ids
        ):
            return None
        if len(set(overview_ids)) != len(overview_ids):
            return None
        overview = canonical_text(overview, overview_ids)
        if overview is None:
            return None
    if not isinstance(rewrites, list) or len(rewrites) > MAX_CONTEXT_REWRITES:
        return None

    allowed: dict[str, str | None] = {}
    for key in _LIST_KEYS:
        items = state.get(key, []) or []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, Mapping) or not isinstance(item.get("id"), str):
                continue
            identity = item["id"]
            allowed[identity] = key if identity not in allowed else None

    seen: set[str] = set()
    clean_rewrites = []
    for rewrite in rewrites:
        if not isinstance(rewrite, dict) or set(rewrite) != set(
            schema["properties"]["rewrites"]["items"]["required"]
        ):
            return None
        identity, section, text = (
            rewrite.get("id"),
            rewrite.get("section"),
            rewrite.get("text"),
        )
        speaker_ids = rewrite.get("speaker_ids")
        if (
            not isinstance(identity, str)
            or len(identity) > 128
            or section not in _LIST_KEYS
            or allowed.get(identity) != section
            or identity in seen
            or not isinstance(text, str)
            or len(text) > ITEM_CHARS
            or not isinstance(speaker_ids, list)
            or len(speaker_ids) > 8
            or any(
                not isinstance(sid, str) or sid not in known_speakers
                for sid in speaker_ids
            )
            or len(set(speaker_ids)) != len(speaker_ids)
        ):
            return None
        text = canonical_text(text, speaker_ids)
        if text is None:
            return None
        seen.add(identity)
        clean_rewrites.append(
            {
                "id": identity,
                "section": section,
                "text": text,
                "speaker_ids": list(speaker_ids),
            }
        )
    if include_overview and state.get("overview") and not overview.strip():
        return None
    result = {"rewrites": clean_rewrites}
    if include_overview:
        result["overview"] = overview
        result["overview_speaker_ids"] = list(overview_ids)
    return result


def diagnose_output(
    raw: object,
    *,
    annotation: bool = False,
    metadata=None,
    speaker_ids: set[str] | None = None,
    speaker_names: Mapping[str, str] | None = None,
) -> tuple[dict | None, str | None]:
    """Validate a model reply; return ``(value, None)`` or ``(None, category)``.

    The category names the actual rejection (never generated content) so a log or
    the scheduler can tell a systematic validator mismatch from a poison batch.
    """
    if not isinstance(raw, str):
        return None, "non_string"
    if len(raw.encode("utf-8")) > OUTPUT_BYTES:
        return None, "output_too_large"
    if (metadata or {}).get("finish_reason") == "length":
        return None, "truncated_output"

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    try:
        value = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, TypeError):
        has_object = raw.find("{") >= 0 and raw.rfind("}") > raw.find("{")
        return None, "malformed_json" if has_object else "missing_json_object"
    schema = output_schema(annotation=annotation)
    if not isinstance(value, dict) or set(value) != set(schema["required"]):
        return None, "missing_section_keys"
    overview = "overview" if annotation else "overview_add"
    shape = "invalid_section_shape"
    if not isinstance(value[overview], str) or len(value[overview]) > ITEM_CHARS:
        return None, shape
    for key in _LIST_KEYS:
        items = value[key]
        if not isinstance(items, list) or len(items) > ITEMS_PER_SECTION:
            return None, shape
        if any(not isinstance(item, str) or len(item) > ITEM_CHARS for item in items):
            return None, shape
    if speaker_ids is not None:
        value[overview] = _canonical_or_none(
            value[overview], speaker_ids, speaker_names
        )
        for key in _LIST_KEYS:
            value[key] = [
                _canonical_or_none(item, speaker_ids, speaker_names)
                for item in value[key]
            ]
        if value[overview] is None or any(
            item is None for key in _LIST_KEYS for item in value[key]
        ):
            return None, "invalid_speaker_label"
    return value, None


def _canonical_or_none(text: str, speaker_ids: set[str], speaker_names):
    return _canonicalize_pass_a_text(text, speaker_ids, speaker_names or {})


def parse_output(
    raw: object,
    *,
    annotation: bool = False,
    metadata=None,
    speaker_ids: set[str] | None = None,
    speaker_names: Mapping[str, str] | None = None,
) -> dict | None:
    """Independently validate exact JSON, duplicate keys, caps and truncation."""
    return diagnose_output(
        raw,
        annotation=annotation,
        metadata=metadata,
        speaker_ids=speaker_ids,
        speaker_names=speaker_names,
    )[0]


def clip_bytes(text: str, limit: int) -> str:
    """Bound context on UTF-8 bytes without introducing a partial character."""
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def recent_context(state: Mapping | None, limit: int = CONTEXT_BYTES) -> str:
    """Use recent items only for dedupe; the durable full state is never clipped."""
    if not state:
        return "(empty)"
    recent = {"overview": clip_bytes(str(state.get("overview", ""))[-480:], 480)}
    recent.update({key: list(state.get(key, []) or [])[-6:] for key in _LIST_KEYS})
    return clip_bytes(_render_stored_summary(recent), limit)


def select_batch(lines: Sequence[_Line], failures: int = 0) -> list[_Line]:
    """Take a finite prefix, shrinking both count and bytes after content failure.

    A single oversized entry returns an empty prefix, so the scheduler visibly
    quarantines it instead of silently truncating or inventing entry identities.
    """
    byte_limit = max(256, INPUT_BYTES // (2**failures))
    if lines:
        first_cost = len(lines[0].text.encode()) + len(lines[0].entry_id.encode()) + 96
        if first_cost <= INPUT_BYTES:
            byte_limit = max(byte_limit, first_cost)
    count_limit = max(1, MAX_LINES // (2**failures))
    selected, used = [], 0
    for line in lines[:count_limit]:
        cost = len(line.text.encode("utf-8")) + len(line.entry_id.encode()) + 96
        if used + cost > byte_limit:
            break
        selected.append(line)
        used += cost
    return selected


def item_ids(sections: Mapping, namespace: str) -> dict:
    """Add persistent IDs to stamped items without modifying their text/time."""
    result = dict(sections)
    for key in _LIST_KEYS:
        result[key] = []
        for index, item in enumerate(sections.get(key, []) or []):
            if not isinstance(item, dict):
                continue
            copy = dict(item)
            token = json.dumps(
                [namespace, key, index, copy.get("t"), copy.get("text")],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            copy.setdefault("id", hashlib.sha256(token.encode()).hexdigest()[:24])
            result[key].append(copy)
    return result


def bounded_seed(sections: Mapping, budget: int = 12000) -> dict:
    """Produce a schema2 compatible recent hint while retaining disk history."""
    seed = {
        "overview": clip_bytes(str(sections.get("overview", "")), 1000),
        **{key: [] for key in _LIST_KEYS},
    }
    # Round-robin protects commitments/questions from a large key-point history.
    for index in range(1, 1000):
        any_added = False
        for key in _LIST_KEYS:
            items = sections.get(key, []) or []
            if index > len(items):
                continue
            candidate = items[-index]
            trial = dict(seed)
            trial[key] = [candidate, *seed[key]]
            if len(json.dumps(trial, ensure_ascii=False).encode()) <= budget:
                seed = trial
                any_added = True
        if not any_added:
            break
    return seed


class LiveSummaryRequestMixin:
    """Serialize bounded jobs through the scheduler's single resident child."""

    def _composed_status(self) -> str:
        for status in (
            "summary_gap",
            "context_rebase_unavailable",
            "annotations_unavailable",
            "attribution_may_lag",
            "invalid_output",
        ):
            if status in self._warnings:
                return status
        return "ok"

    def _exchange(self, request: Request, generation: int):
        formatting = request.kind == "format"
        child = self._child_handle()
        if child is None:
            return None, "structural", None
        try:
            with self._lock:
                if not self._valid_generation(generation):
                    return None, "deferred", child
                self._prepare_inference(child, generation)
                suspended = self._suspended_now()

            def active_clock():
                with self._lock:
                    return self._clock() - (self._suspended_now() - suspended)

            if formatting and (
                not request.grammar or not hasattr(child, "generate_request")
            ):
                raise StructuralError("exact-token punctuation grammar unavailable")
            if hasattr(child, "generate_request"):
                raw = child.generate_request(
                    request, timeout=self._child_timeout, active_clock=active_clock
                )
            else:
                raw = child.generate(
                    request.system, request.prompt, timeout=self._child_timeout
                )
            if not self._valid_generation(generation):
                return None, "deferred", child
            if formatting:
                self._format_transport_failures = 0
            else:
                self._transport_failures = 0
            return raw, "content", child
        except StructuralError:
            self._drop_child(child)
            if formatting:
                self._format_unavailable = True
            else:
                self._child_failed = True
            return None, "structural", child
        except Exception:
            valid = self._valid_generation(generation)
            self._drop_child(child)  # a late reply must never answer a later job
            if valid:
                if formatting:
                    self._format_next = max(
                        self._format_next, self._clock() + BACKOFF_SECONDS
                    )
                    self._format_transport_failures += 1
                    if self._format_transport_failures >= MAX_TRANSPORT_ATTEMPTS:
                        self._format_unavailable = True
                        return None, "structural", child
                else:
                    self._next_allowed = max(
                        self._next_allowed, self._clock() + BACKOFF_SECONDS
                    )
                    self._transport_failures += 1
                    if self._transport_failures >= MAX_TRANSPORT_ATTEMPTS:
                        self._child_failed = True
                        return None, "structural", child
            return None, "deferred", child

    def _quarantine(self, lines) -> None:
        """Record a bounded coverage gap and let later pending entries proceed."""
        if not lines:
            return
        sent = {line.entry_id for line in lines}
        self._summary_gaps.append(
            {
                "first_entry_id": lines[0].entry_id,
                "last_entry_id": lines[-1].entry_id,
                "elapsed": lines[0].elapsed,
                "count": len(lines),
            }
        )
        self._summary_gaps = self._summary_gaps[-32:]
        self._warnings.add("summary_gap")
        self._pending_lines = [
            line for line in self._pending_lines if line.entry_id not in sent
        ]
        self._included_entries |= sent
        self._pending_words = sum(
            len(line.text.split()) for line in self._pending_lines
        )
        self._content_failures = 0
        self._failure_anchor = None
        self._last_rejection, self._rejection_streak = None, 0

    def _log_rejection(self, pass_name, raw, child, category: str) -> None:
        """Log the true rejection category and size, never generated content."""
        metadata = getattr(child, "last_completion_metadata", None) or {}
        log.warning(
            "Live summary pass %s invalid output: category=%s output_length=%s "
            "finish_reason=%s",
            pass_name,
            category,
            len(raw) if isinstance(raw, str) else 0,
            metadata.get("finish_reason"),
        )

    def _record_rejection(self, anchor, category: str, selected) -> None:
        """Shrink and quarantine only for batch-dependent rejections.

        A validation rejection that repeats across shrink levels cannot be cured by
        a smaller batch, so it stops shrinking, raises a typed warning and keeps
        every transcript line pending with an escalating backoff.
        """
        self._warnings.add("invalid_output")
        self._failure_anchor = anchor
        systematic = category in SYSTEMATIC_REJECTIONS
        if systematic and self._last_rejection == category:
            self._rejection_streak += 1
            self._warnings.add(WARNING_VALIDATION_REJECTED)
            delay = min(
                MAX_SYSTEMATIC_BACKOFF_SECONDS,
                BACKOFF_SECONDS * 2 ** min(self._rejection_streak, 6),
            )
        else:
            self._rejection_streak = 0
            self._content_failures += 1
            delay = BACKOFF_SECONDS * self._content_failures
        self._last_rejection = category
        self._next_allowed = max(self._next_allowed, self._clock() + delay)
        if self._content_failures >= MAX_CONTENT_ATTEMPTS and not systematic:
            self._quarantine(selected)

    def _run_pass_a(self, generation, state, lines) -> bool:
        from scarecrow.live_summary_annotations import (
            _context_revisions,
            annotation_revisions,
        )
        from scarecrow.live_summary_sections import (
            PASS_A_SYSTEM,
            PASS_A_SYSTEM_UNATTRIBUTED,
            _build_pass_a_prompt,
            append_new_items,
        )

        with self._lock:
            anchor = (lines[0].entry_id, lines[0].text) if lines else None
            if self._failure_anchor is not None and anchor != self._failure_anchor:
                self._content_failures = 0
                self._failure_anchor = None
                self._last_rejection, self._rejection_streak = None, 0
            selected = select_batch(lines, self._content_failures)
            if not selected:
                self._quarantine(lines[:1])
                return False
            speaker_ids = self._speaker_ids()
            names, canonical = self._name_index()
            speaker_names = speaker_name_map(names, canonical)
            contexts = _context_revisions(annotation_revisions(self._annotation_events))
            context_notes = [
                {"annotation_id": identity, "text": note.get("text", "")}
                for identity, (_, note) in sorted(contexts.items())
            ]
            context_signature = _context_signature(contexts, speaker_names)
            selected_speakers = {
                line.entry_id: speaker_ids.get(line.entry_id, "unknown")
                for line in selected
            }
        # This context is only a finite read-only dedupe hint, never the history.
        context = {"overview": recent_context(state), **{key: [] for key in _LIST_KEYS}}
        request = Request(
            PASS_A_SYSTEM if speaker_names else PASS_A_SYSTEM_UNATTRIBUTED,
            _build_pass_a_prompt(
                context,
                selected,
                speaker_ids,
                speaker_names,
                context_notes,
            ),
            output_schema(),
        )
        raw, outcome, child = self._exchange(request, generation)
        parsed, category = diagnose_output(
            raw,
            metadata=getattr(child, "last_completion_metadata", {}),
            speaker_ids=set(speaker_names),
            speaker_names=speaker_names,
        )
        with self._lock:
            if not self._valid_generation(generation):
                return False
            if outcome == "deferred":
                self._warnings.add("invalid_output")
                return False
            if outcome == "structural":
                self._warnings.add("invalid_output")
                return False
            if parsed is None:
                self._log_rejection("A", raw, child, category or "unknown")
                self._record_rejection(anchor, category or "unknown", selected)
                return False
            current = {line.entry_id: line for line in self._pending_lines}
            if any(current.get(line.entry_id) != line for line in selected):
                # Human edits/deletes arriving during inference fence the result.
                return False
            current_speaker_ids = self._speaker_ids()
            current_names, current_canonical = self._name_index()
            current_contexts = _context_revisions(
                annotation_revisions(self._annotation_events)
            )
            current_context_signature = _context_signature(
                current_contexts,
                speaker_name_map(current_names, current_canonical),
            )
            if (
                any(
                    current_speaker_ids.get(identity, "unknown") != speaker_id
                    for identity, speaker_id in selected_speakers.items()
                )
                or speaker_name_map(current_names, current_canonical) != speaker_names
                or current_context_signature != context_signature
            ):
                return False
            had_history = self._stored_state is not None
            self._content_failures = 0
            self._failure_anchor = None
            self._last_rejection, self._rejection_streak = None, 0
            self._warnings.discard("invalid_output")
            self._warnings.discard(WARNING_VALIDATION_REJECTED)
            stored, _ = append_new_items(
                self._stored_state, parsed, selected[0].elapsed
            )
            self._stored_state = item_ids(stored, "transcript")
            self._last_pass_a_name_map = dict(speaker_names)
            if not had_history and not any(
                str(note.get("tag", "")).upper() == "CONTEXT"
                for note in self._annotation_events
            ):
                self._context_applied_signature = self._context_key({}, speaker_names)
            sent = {line.entry_id for line in selected}
            self._included_entries |= sent
            self._pending_lines = [
                line for line in self._pending_lines if line.entry_id not in sent
            ]
            self._pending_words = sum(
                len(line.text.split()) for line in self._pending_lines
            )
        return True
