"""Admission-only exact prior-summary evidence; signature caches are ranking only."""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict

from scarecrow.prior_context.identity import recording_key
from scarecrow.prior_context.library import resolve
from scarecrow.prior_context.text import tokens
from scarecrow.prior_context.title import recording_title
from scarecrow.recording_document import RecordingDocumentError
from scarecrow.recording_effective_snapshot import effective_snapshot_for_document
from scarecrow.summarizer.requests import canonical, digest
from scarecrow.summarizer.versions import read_summary_version

from .models import SummaryExcerptRef

MAX_CONNECTED_RECORDINGS = 8
MAX_CONNECTED_EXCERPTS = 64
MAX_CONNECTED_BYTES = 64 * 1024
MAX_EXCERPT_CHARS = 300


def model_row(source: dict) -> dict:
    """Render exact admitted excerpt data without exposing storage addresses."""
    ref = source["reference"]
    return {
        "source_id": source["source_id"],
        "origin": "prior_summary",
        "title": ref["title"],
        "version_id": ref["version_id"],
        "start": ref["start"],
        "end": ref["end"],
        "text": ref["quote"],
        "stale_at_admission": ref["stale_at_admission"],
    }


def excerpt_ranges(summary: str, terms) -> list[tuple[int, int]]:
    """Select raw ranges while scanning original bytes' decoded codepoints.

    No NFKC, whitespace rewriting, cache strings or prose lookup is involved.
    Exact raw lines too long for the contract are skipped whole.
    """
    sections = list(
        re.finditer(r"(?m)^## (Summary|Key Points|Action Items)[ \t]*$", summary)
    )
    candidates = []
    wanted = set(terms)
    for index, heading in enumerate(sections):
        end = sections[index + 1].start() if index + 1 < len(sections) else len(summary)
        body = summary[heading.end() : end]
        cap = 2 if heading[1] == "Summary" else 3
        rows = []
        for line in re.finditer(r"[^\r\n]+", body):
            text = line[0]
            if text.startswith(("---", "*Generated")):
                break
            if heading[1] == "Action Items" and text.lstrip().startswith("- [x]"):
                continue
            prefix = re.match(r"\s*(?:[-*]\s+(?:\[[ xX]\]\s*)?)?", text)
            left = prefix.end()
            right = len(text.rstrip())
            if not left < right or right - left > MAX_EXCERPT_CHARS:
                continue
            start = heading.end() + line.start() + left
            stop = heading.end() + line.start() + right
            score = len(wanted & set(tokens(summary[start:stop])))
            rows.append((-score, start, stop))
        candidates.extend((start, stop) for _, start, stop in sorted(rows)[:cap])
    return sorted(candidates)


def freeze_connected_sources(
    store, links, used_keys, terms, *, deadline, budget_chars, clock=time.monotonic
):
    """Capture verified selected sources within existing admission/lock deadlines.

    Call before taking the current recording's session lock. Missing versions,
    stale addresses, unavailable keys or exhausted bounds leave hints uncited.
    Only selected excerpts and their identity proof are copied into admission.
    """
    result = []
    considered = 0
    for link in links:
        if link.target_key not in used_keys:
            continue
        if considered >= MAX_CONNECTED_RECORDINGS or clock() >= deadline:
            break
        considered += 1
        path = resolve(
            store, link.target_key, link.address, deadline=deadline, clock=clock
        )
        if path is None or deadline - clock() < 0.1:
            continue
        try:
            with (
                store.trash_fence.acquire(path.name) as permit,
                store._lock_session(path, timeout=min(1.0, deadline - clock())),
            ):
                if recording_key(path) != link.target_key:
                    continue
                doc = store.load_document(path.name)
                version_id = doc.summary_selection.get("version_id")
                if not version_id:
                    continue
                version = read_summary_version(path, version_id)
                snapshot = effective_snapshot_for_document(doc, path).to_dict()
                title = recording_title(path) or "Untitled recording"
                manifest = version.manifest
                ranges = excerpt_ranges(version.summary, terms)
                permit.check_current()
                for start, end in ranges:
                    if len(result) >= MAX_CONNECTED_EXCERPTS or clock() >= deadline:
                        break
                    ref = SummaryExcerptRef(
                        link.target_key,
                        title,
                        version_id,
                        digest(version.manifest_json),
                        digest(version.summary_bytes),
                        manifest["input_digest"],
                        manifest["binding_digest"],
                        start,
                        end,
                        version.summary[start:end],
                        manifest["input_digest"] != snapshot["input_digest"],
                    )
                    source_id = "prior-" + digest(
                        canonical(
                            [ref.recording_key, ref.version_id, ref.start, ref.end]
                        )
                    )
                    source = {"source_id": source_id, "reference": asdict(ref)}
                    proposed = [*result, source]
                    prompt_text = json.dumps(
                        list(map(model_row, proposed)), ensure_ascii=False
                    )
                    if (
                        len(prompt_text) > budget_chars
                        or len(canonical(proposed)) > MAX_CONNECTED_BYTES
                    ):
                        break
                    result.append(source)
        except (OSError, ValueError, RecordingDocumentError):
            continue
    return tuple(result)
