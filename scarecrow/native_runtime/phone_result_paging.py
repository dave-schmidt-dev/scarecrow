"""Canonical result identity and UTF-8-safe page construction."""

from __future__ import annotations

import hashlib
import json

from scarecrow.recording_document import DocumentCapacityError, DocumentValidationError

RESULT_VERSION = 1


def content(
    *,
    pair_id: str,
    session_id: str,
    manifest_digest: str,
    revision: int,
    source_sha256: str,
    summary: str | None,
    summary_currency: str,
    labels: list[list[str]],
) -> dict:
    """Return the full immutable content bound into every result page."""
    return {
        "v": RESULT_VERSION,
        "pair_id": pair_id,
        "session_id": session_id,
        "manifest_digest": manifest_digest,
        "revision": revision,
        "source_sha256": source_sha256,
        "summary": summary,
        "summary_currency": summary_currency,
        "labels": labels,
    }


def _digest(value: dict) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()


def _summary_chunk(summary: str | None, offset: int, max_bytes: int) -> tuple[str, int]:
    """Return one UTF-8-safe summary chunk and its new byte offset."""
    if summary is None:
        return "", 0
    raw = summary.encode("utf-8")
    if not 0 <= offset <= len(raw):
        raise DocumentValidationError("invalid result summary cursor")
    if offset == len(raw):
        return "", offset
    end = min(len(raw), offset + max(1, max_bytes))
    while end > offset:
        try:
            return raw[offset:end].decode("utf-8"), end
        except UnicodeDecodeError:
            end -= 1
    return "", offset


def page(
    content: dict,
    labels: list[list[str]],
    *,
    cursor: int,
    summary_cursor: int,
    byte_budget: int,
    projection_digest: object = None,
) -> dict:
    """Construct a bounded page over one canonical result snapshot."""
    summary = content["summary"]
    summary_bytes = 0 if summary is None else len(summary.encode("utf-8"))
    if type(summary_cursor) is not int or not 0 <= summary_cursor <= summary_bytes:
        raise DocumentValidationError("invalid result summary cursor")
    response: dict[str, object] = {
        "v": RESULT_VERSION,
        "pair_id": content["pair_id"],
        "session_id": content["session_id"],
        "manifest_digest": content["manifest_digest"],
        "revision": content["revision"],
        "source_sha256": content["source_sha256"],
        "summary_currency": content["summary_currency"],
        "extraction_digest": _digest(content),
        "label_total": len(labels),
        "cursor": cursor,
        "summary_cursor": summary_cursor,
        "summary_chunk": "",
        "summary_complete": summary_cursor == summary_bytes,
        "projection_digest": projection_digest,
        "labels": [],
        "next_cursor": None,
        "has_more": False,
    }
    base = len(json.dumps(response, ensure_ascii=False).encode())
    available = byte_budget - base - 128
    if available <= 0:
        raise DocumentCapacityError("result page envelope exceeds the requested budget")
    if summary_cursor < summary_bytes:
        chunk = ""
        new_cursor = summary_cursor
        while available > 0:
            chunk, new_cursor = _summary_chunk(summary, summary_cursor, available)
            response["summary_chunk"] = chunk
            response["summary_cursor"] = new_cursor
            response["summary_complete"] = new_cursor == summary_bytes
            if len(json.dumps(response, ensure_ascii=False).encode()) <= byte_budget:
                break
            available //= 2
            if available <= 0:
                raise DocumentCapacityError("result summary chunk exceeds the budget")
        if new_cursor == summary_cursor:
            raise DocumentCapacityError("result summary chunk made no progress")
        if not response["summary_complete"]:
            response["has_more"] = True
            return response
    selected: list[list[str]] = []
    encoded_base = len(json.dumps(response, ensure_ascii=False).encode())
    label_budget = byte_budget - encoded_base - 64
    total = 0
    index = cursor
    while index < len(labels):
        row = labels[index]
        size = len(json.dumps(row, ensure_ascii=False).encode()) + 1
        if selected and total + size > label_budget:
            break
        if not selected and total + size > label_budget:
            raise DocumentCapacityError(
                "result label exceeds the requested byte budget"
            )
        selected.append(row)
        total += size
        index += 1
    response["labels"] = selected
    response["next_cursor"] = index if index < len(labels) else None
    response["has_more"] = index < len(labels)
    if len(json.dumps(response, ensure_ascii=False).encode()) > byte_budget:
        raise DocumentCapacityError("result page exceeds the requested byte budget")
    return response
