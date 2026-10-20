"""Pure bounded helpers for context-aware live-summary rebases."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping

from scarecrow.live_summary_sections import (
    _LIST_KEYS,
    _PLACEHOLDER,
    CONTEXT_REBASE_CONTINUATION_SYSTEM,
    CONTEXT_REBASE_SYSTEM,
)

# Leave output-token and chat-template headroom inside the child's 16K context.
CONTEXT_REBASE_INPUT_BYTES = 12 * 1024
CONTEXT_REBASE_TAIL_BYTES = 4_096
CONTEXT_REBASE_CHUNK_ITEMS = 12
MAX_CONTEXT_REBASE_CHUNKS_PER_REFRESH = 4
MAX_CONTEXT_REWRITES = CONTEXT_REBASE_CHUNK_ITEMS
OVERVIEW_SEGMENT_CHARS = 512
# llama.cpp grammar repetition limit; measured boundary 1000 (llama-cpp-python 0.3.33)
OVERVIEW_REWRITE_CHARS = 960

_LEADING_SPEAKER_PREFIX = re.compile(
    r"^(?P<markers>(?:\[S:[^\]]+\](?:,\s*)?)+)(?::\s*|\s+|$)"
)
_LEADING_POSSESSIVE_SPEAKER_PREFIX = re.compile(
    r"^(?P<markers>\[S:[^\]]+\])(?=['\u2019]s\b)"
)


def strip_leading_speaker_prefix(text: str) -> tuple[str, list[str]]:
    """Separate canonical leading speaker markers from stored text."""
    candidate = text.lstrip()
    match = _LEADING_SPEAKER_PREFIX.match(candidate)
    if match is None:
        match = _LEADING_POSSESSIVE_SPEAKER_PREFIX.match(candidate)
    if match is None:
        return text, []
    return candidate[match.end() :], _PLACEHOLDER.findall(match.group("markers"))


def context_signature(
    contexts: Mapping, speaker_names: Mapping[str, str], prior_digest: str = ""
) -> str:
    """Fingerprint active context revisions and the current explicit name map.

    ``prior_digest`` identifies the confirmed earlier-recordings block; it is
    included only when non-empty, so signatures without links are unchanged.
    """
    payload = {
        "contexts": sorted((key, value[0]) for key, value in contexts.items()),
        "speaker_names": sorted(speaker_names.items()),
    }
    if prior_digest:
        payload["prior_digest"] = prior_digest
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def split_overview(text: str) -> list[str]:
    """Split overview text into bounded pieces without dropping any characters."""
    if not text:
        return [""]
    parts = []
    start = 0
    while start < len(text):
        end = min(start + OVERVIEW_SEGMENT_CHARS, len(text))
        if end < len(text):
            boundary = text.rfind(" ", start + OVERVIEW_SEGMENT_CHARS // 2, end)
            if boundary > start:
                end = boundary + 1
        parts.append(text[start:end])
        start = end
    assert "".join(parts) == text
    assert all(len(part) <= OVERVIEW_SEGMENT_CHARS for part in parts)
    return parts


def context_rebase_chunks(overview: str, item_chunks: list[list[dict]]) -> list[dict]:
    """Interleave overview segments with item chunks while pairing the first pair."""
    segments = split_overview(overview)
    items = item_chunks or [[]]
    chunks = []
    for index, segment in enumerate(segments):
        chunk = {
            "overview_index": index,
            "overview_count": len(segments),
            "overview_text": segment,
            "items": items[index] if index == 0 else [],
        }
        chunks.append(chunk)
    chunks.extend({"items": items[index]} for index in range(1, len(items)))
    return chunks


def context_rebase_system(chunk: Mapping) -> str:
    """Select the system contract from whether this chunk rewrites overview."""
    return (
        CONTEXT_REBASE_SYSTEM
        if chunk.get("overview_index") is not None
        else CONTEXT_REBASE_CONTINUATION_SYSTEM
    )


def bounded_transcript_tail(transcript: list[dict], max_lines: int) -> list[dict]:
    """Keep whole recent transcript entries within the finite evidence budget."""
    selected, used = [], 0
    for row in reversed(transcript):
        cost = len(
            json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        if len(selected) >= max_lines:
            break
        if cost > CONTEXT_REBASE_TAIL_BYTES or used + cost > CONTEXT_REBASE_TAIL_BYTES:
            continue
        selected.append(row)
        used += cost
    return list(reversed(selected))


def context_evidence_signature_from_rows(rows, entry_ids) -> str:
    """Fingerprint covered transcript evidence while excluding later appends."""
    by_id = {row["entry_id"]: row for row in rows}
    payload = [
        (
            identity,
            None
            if identity not in by_id
            else (
                by_id[identity]["speaker_id"],
                by_id[identity]["elapsed"],
                by_id[identity]["text"],
            ),
        )
        for identity in sorted(entry_ids)
    ]
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def context_items_signature(state, covered_items) -> str:
    """Fingerprint frozen summary items and their original section/timestamp."""
    by_id = {}
    duplicates = set()
    for section in _LIST_KEYS:
        for item in (state or {}).get(section, []) or []:
            if not isinstance(item, Mapping) or not isinstance(item.get("id"), str):
                continue
            identity = item["id"]
            if identity in by_id:
                duplicates.add(identity)
            by_id[identity] = (section, item.get("text", ""), item.get("t"))
    payload = [
        (
            item["id"],
            item["section"],
            None if item["id"] in duplicates else by_id.get(item["id"]),
        )
        for item in covered_items
    ]
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def context_rebase_prompt(job: Mapping, index: int) -> tuple[str | None, dict]:
    """Build one bounded overview-segment or stable-ID item rewrite request."""
    chunk = job["chunks"][index]
    system = context_rebase_system(chunk)
    meeting_policy = str(job.get("meeting_policy", ""))
    if meeting_policy:
        system += "\n\nMeeting type summary priorities:\n" + meeting_policy
    target_state = {key: [] for key in _LIST_KEYS}
    overview_index = chunk.get("overview_index")
    if overview_index is not None:
        target_state["overview"] = chunk["overview_text"]
    for item in chunk.get("items", []):
        text, existing_speaker_ids = strip_leading_speaker_prefix(
            str(item.get("text", ""))
        )
        target_state[item["section"]].append(
            {
                "id": item["id"],
                "text": text,
                "t": item.get("t"),
                "speaker_ids": [
                    speaker_id
                    for speaker_id in existing_speaker_ids
                    if speaker_id in job["speaker_names"]
                ],
            }
        )
    total_items = len(job["covered_items"])
    total_chunks = len(job["chunks"])
    if overview_index is None:
        target_description = (
            f"Rewrite only the {len(chunk.get('items', []))} item IDs below. "
            "Overview rewriting is handled in separate bounded segments."
        )
        overview_text = ""
        framing_instruction = "Do not produce or alter overview text."
    else:
        target_description = (
            f"Rewrite overview segment {overview_index + 1} of "
            f"{chunk['overview_count']} and only the item IDs below. Join the "
            "rewritten overview segments in order after all succeed; preserve "
            "the complete meaning and every fact represented in this segment."
        )
        overview_text = chunk["overview_text"]
        framing_instruction = (
            "Apply CONTEXT to the meaning in this overview segment. When it adds "
            "meaningful framing, reflect that in the segment and return supported "
            "participant IDs in overview_speaker_ids. Do not add commentary about "
            "the note itself."
        )
    prompt = (
        "This is one bounded chunk of a complete context rebase. The job processes "
        f"all {total_items} existing summary item IDs across {total_chunks} disjoint "
        f"chunks. {target_description} Preserve every unprovided ID, section, and "
        "timestamp.\n\n"
        "Current speaker ID/name map from the speaker fold:\n"
        f"{json.dumps(job['speaker_names'], ensure_ascii=False)}\n\n"
        "Active CONTEXT notes (empty means none remain):\n"
        f"{json.dumps(job['context_data'], ensure_ascii=False)}\n\n"
        "Bounded recent transcript evidence (not the complete raw transcript):\n"
        f"{json.dumps(job['tail'], ensure_ascii=False)}\n\n"
        "Additional transcript entries whose operator-confirmed speaker "
        "assignment changed since the prior summary mapping:\n"
        f"{json.dumps(job['speaker_changes'], ensure_ascii=False)}\n\n"
        "Only the current bounded overview segment (empty when this chunk does "
        "not rewrite overview):\n"
        f"{json.dumps(overview_text, ensure_ascii=False)}\n\n"
        "Previously supported IDs attached to the full overview before this "
        "rebase:\n"
        f"{json.dumps(job['overview_existing_ids'], ensure_ascii=False)}\n\n"
        "Existing summary items for this disjoint chunk, with stable IDs and "
        "timestamps:\n"
        f"{json.dumps(target_state, ensure_ascii=False)}\n\n"
        "Existing summary text may have carried a leading [S:id] marker; that "
        "marker has already been removed and its supported ID is listed separately "
        "in speaker_ids. Return marker-free item text. For supported speaker "
        "attribution, return the exact ID in speaker_ids and keep names out of "
        "free text. Unknown or ambiguous speakers have no speaker ID. "
        f"{framing_instruction}"
    )
    request_bytes = (
        len(system.encode("utf-8"))
        + len(prompt.encode("utf-8"))
        + len(str(job.get("prior_block", "")).encode("utf-8"))
    )
    if request_bytes > CONTEXT_REBASE_INPUT_BYTES:
        return None, target_state
    return prompt, target_state


def fit_context_rebase_chunks(job: dict) -> bool:
    """Split oversized item requests until each complete prompt fits its budget."""
    while True:
        changed = False
        for index, chunk in enumerate(job["chunks"]):
            prompt, _ = context_rebase_prompt(job, index)
            if prompt is not None:
                continue
            items = chunk.get("items", [])
            if len(items) > 1:
                midpoint = len(items) // 2
                first = {**chunk, "items": items[:midpoint]}
                second = {"items": items[midpoint:]}
                job["chunks"][index : index + 1] = [first, second]
                changed = True
                break
            if items and "overview_index" in chunk:
                overview_chunk = {**chunk, "items": []}
                item_chunk = {"items": items}
                job["chunks"][index : index + 1] = [overview_chunk, item_chunk]
                changed = True
                break
            if job["tail"]:
                job["tail"] = job["tail"][1:]
                changed = True
                break
            if job["speaker_changes"]:
                job["speaker_changes"] = job["speaker_changes"][1:]
                changed = True
                break
            return False
        if not changed:
            return True


def join_overview_segments(segments) -> str:
    """Join rewritten parts without fusing words or sentence boundaries."""
    result = ""
    for segment in segments:
        part = str(segment)
        if result and part and not result[-1].isspace() and not part[0].isspace():
            result += " "
        result += part
    return result
