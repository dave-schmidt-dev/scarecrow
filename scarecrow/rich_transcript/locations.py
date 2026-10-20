"""Current citation destinations, derived only from proven immutable evidence."""

from __future__ import annotations

import time
from dataclasses import asdict
from itertools import islice

from scarecrow.prior_context.identity import recording_key
from scarecrow.prior_context.library import is_available
from scarecrow.recording_document import DocumentCapacityError, RecordingDocumentError
from scarecrow.summarizer.requests import digest
from scarecrow.summarizer.versions import read_summary_version
from scarecrow.transcript_spans import Span

from .models import MAX_TOTAL_REFS, SourceRef


def _transcript(ref, admitted, current):
    row = {
        "origin": "transcript",
        "entry_id": ref.entry_id,
        "provenance": ref.provenance,
        "state": "unavailable",
        "effective_start": None,
        "effective_end": None,
        "original_span": None,
        "entry_source_digest": None,
    }
    entry, old = current.get(ref.entry_id), admitted.get(ref.entry_id)
    if entry is None or old is None:
        return row
    row["entry_source_digest"] = entry.get("source_digest")
    if entry.get("is_deleted"):
        return {**row, "state": "deleted"}
    if (
        entry.get("source_digest") != old.get("source_digest")
        or entry["original_text"] != old["original_text"]
    ):
        return row
    anchor = ref.original_span
    if ref.projection == "original":
        anchor = Span(ref.entry_id, ref.start, ref.end)
    elif (
        anchor is None
        and old["text"] == old["original_text"]
        and not old.get("is_sidecar_addition")
    ):
        # Equal admitted projections prove these exact offsets, without a quote search.
        anchor = Span(ref.entry_id, ref.start, ref.end)
    if anchor is not None:
        mapped = anchor.map(entry["original_text"], entry["text"])
        row["original_span"] = asdict(anchor)
        if mapped.status in ("exact", "shifted"):
            if entry["text"][mapped.start : mapped.end] != ref.quote:
                return row
            return {
                **row,
                "state": mapped.status,
                "effective_start": mapped.start,
                "effective_end": mapped.end,
            }
        return {**row, "state": "changed"}
    if entry["text"] == old["text"] and entry["text"][ref.start : ref.end] == ref.quote:
        return {
            **row,
            "state": "exact",
            "effective_start": ref.start,
            "effective_end": ref.end,
        }
    return {**row, "state": "changed"}


def _prior(store, ref, deadline):
    """Resolve one peer with no current session lock held and bounded discovery."""
    row = {
        "origin": "prior_summary",
        "recording_key": ref.recording_key,
        "title": ref.title,
        "version_id": ref.version_id,
        "state": "unavailable",
        "address": None,
        "stale_at_admission": ref.stale_at_admission,
        "summary_start": None,
        "summary_end": None,
    }
    matches = []
    paths = list(islice(store.recordings_root.iterdir(), 201))
    if len(paths) > 200:
        return row
    for path in paths:
        if time.monotonic() >= deadline:
            raise DocumentCapacityError("citation_location_deadline")
        if path.is_symlink() or not path.is_dir() or path.name.startswith("."):
            continue
        if recording_key(path) == ref.recording_key:
            matches.append(path)
    if len(matches) != 1:
        return row
    path = matches[0]
    if not is_available(store, path):
        return row
    try:
        with store.trash_fence.acquire(path.name) as permit:
            from .navigation import bundle_files

            version = read_summary_version(path, ref.version_id)
            files = bundle_files(path, version)
            manifest = version.manifest
            if (
                digest(version.manifest_json) != ref.manifest_digest
                or digest(version.summary_bytes) != ref.summary_digest
                or manifest["input_digest"] != ref.input_digest
                or manifest.get("binding_digest") != ref.admission_digest
                or digest(files["input.json"]) != ref.admission_digest
                or version.summary[ref.start : ref.end] != ref.quote
                or recording_key(path) != ref.recording_key
            ):
                return row
            permit.check_current()
            if not is_available(store, path):
                return row
            return {
                **row,
                "state": "exact",
                "address": path.name,
                "summary_start": ref.start,
                "summary_end": ref.end,
            }
    except (OSError, ValueError, KeyError, RecordingDocumentError):
        return row


def citation_locations(store, session, snapshot, artifact, evidence):
    """Derive a bounded reverse-navigable set; unavailable peers never get spans."""
    if artifact is None:
        return []
    deadline = time.monotonic() + 3.0
    admitted = evidence._source_entries()
    current = {entry["entry_id"]: entry for entry in snapshot["entries"]}
    rows, cache = [], {}
    for item in artifact.items:
        for index, ref in enumerate(item.source_refs):
            if time.monotonic() >= deadline or len(rows) >= MAX_TOTAL_REFS:
                raise DocumentCapacityError("citation_location_capacity")
            if ref not in cache:
                cache[ref] = (
                    _transcript(ref, admitted, current)
                    if isinstance(ref, SourceRef)
                    else _prior(store, ref, deadline)
                )
            rows.append({"item_id": item.item_id, "ref_index": index, **cache[ref]})
    if time.monotonic() >= deadline:
        raise DocumentCapacityError("citation_location_deadline")
    return rows
