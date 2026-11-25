"""Size-bounded wire paging for one canonical recording document."""

from __future__ import annotations

import math


def budget_document_response_payload(
    doc,
    cursor: int,
    byte_budget: int,
    request_id: str,
    command_name: str,
    state_str: str,
    recovered_intervals: list[dict] | None = None,
    recovered_intervals_identity: dict | None = None,
    entry_enrichment=None,
) -> dict[str, object]:
    """Page sections by encoded size, with optional detail-only row fields."""
    from .native_bridge.framing import BRIDGE_PROTOCOL, encode_frame
    from .recording_document import (
        MAX_DOCUMENT_BYTES,
        MAX_FRAME_BYTES,
        DocumentCapacityError,
        DocumentValidationError,
    )
    from .runtime_protocol import RuntimeResponse, RuntimeState

    units = [("entries", entry.to_dict()) for entry in doc.entries]
    units += [("history", item.to_dict()) for item in doc.history]
    units += [("receipts", item.to_dict()) for item in doc.receipts]
    units += [
        ("retained_corrections", {"entry_id": key, **value})
        for key, value in doc.retained_corrections.items()
    ]
    summary = doc.summary_text or ""
    units += [
        ("summary_chunks", summary[index : index + 8192])
        for index in range(0, len(summary), 8192)
    ]
    if recovered_intervals is not None:
        if not isinstance(recovered_intervals_identity, dict) or set(
            recovered_intervals_identity
        ) != {"state", "sha256"}:
            raise DocumentValidationError("invalid recovered interval identity")
        sidecar_state = recovered_intervals_identity["state"]
        sidecar_sha = recovered_intervals_identity["sha256"]
        valid_sha = (
            isinstance(sidecar_sha, str)
            and len(sidecar_sha) == 64
            and all(character in "0123456789abcdef" for character in sidecar_sha)
        )
        if (
            not isinstance(sidecar_state, str)
            or sidecar_state not in {"absent", "present", "unavailable"}
            or (sidecar_state == "present" and not valid_sha)
            or (sidecar_state != "present" and sidecar_sha is not None)
        ):
            raise DocumentValidationError("invalid recovered interval identity")
        if not isinstance(recovered_intervals, list) or len(recovered_intervals) > 512:
            raise DocumentCapacityError("recovered interval capacity exceeded")
        seen_ids = set()
        previous_start = -math.inf

        def finite_number(value):
            try:
                return type(value) in (int, float) and math.isfinite(value)
            except OverflowError:
                return False

        for row in recovered_intervals:
            if not isinstance(row, dict) or set(row) != {
                "interval_id",
                "start_s",
                "duration_s",
                "text",
            }:
                raise DocumentValidationError("invalid recovered interval row")
            interval_id, start, duration, text = (
                row["interval_id"],
                row["start_s"],
                row["duration_s"],
                row["text"],
            )
            if (
                not isinstance(interval_id, str)
                or not interval_id
                or len(interval_id.encode("utf-8")) > 128
                or interval_id in seen_ids
                or not finite_number(start)
                or start < previous_start
                or not finite_number(duration)
                or duration < 0
                or not isinstance(text, str)
                or len(text.encode("utf-8")) > 32_000
                or "\x00" in text
            ):
                raise DocumentValidationError("invalid recovered interval row")
            seen_ids.add(interval_id)
            previous_start = start
        if recovered_intervals and sidecar_state != "present":
            raise DocumentValidationError("recovered rows require a present sidecar")
        units += [("recovered_intervals", row) for row in recovered_intervals]
    if type(cursor) is not int or cursor < 0 or cursor > len(units):
        raise DocumentValidationError("invalid document cursor")
    if type(byte_budget) is not int or byte_budget <= 0:
        raise DocumentValidationError("invalid byte budget")
    budget = min(byte_budget, MAX_FRAME_BYTES)
    payload = {
        **doc.to_summary_dict(),
        "session_id": doc.session_id,
        "source_sha256": doc.source_sha256,
        "revision": doc.revision,
        "has_conflict": doc.has_conflict,
        "conflict_reason": doc.conflict_reason,
        "is_read_only": doc.is_read_only,
        "entries": [],
        "history": [],
        **(
            {"history_version": 2, "history_metadata": doc.history_metadata()}
            if doc.correction_state_available
            else {"history_version": 1}
        ),
        "receipts": [],
        "retained_corrections": [],
        "summary_chunks": [],
        "summary_available": doc.summary_text is not None,
        "next_cursor": None,
        "has_more": False,
    }
    if recovered_intervals is not None:
        payload["recovered_intervals"] = []
        payload["recovered_intervals_identity"] = recovered_intervals_identity

    def size() -> int:
        response = RuntimeResponse(
            request_id=request_id,
            command=command_name,
            ok=True,
            state=RuntimeState(state_str),
            payload=payload,
        )
        return len(
            encode_frame(
                {"protocol": BRIDGE_PROTOCOL, **response.to_message()},
                max_bytes=MAX_DOCUMENT_BYTES * 2,
            )
        )

    index = cursor
    payload["has_more"] = index < len(units)
    payload["next_cursor"] = index if index < len(units) else None
    if size() > budget:
        raise DocumentCapacityError("byte budget too small for response envelope")
    while index < len(units):
        section, value = units[index]
        candidate = value
        if section == "entries" and entry_enrichment is not None:
            extra = entry_enrichment(dict(value))
            if extra is not None:
                if (
                    not isinstance(extra, dict)
                    or set(extra) & set(value)
                    or len(extra) > 4
                ):
                    raise DocumentValidationError("invalid entry page enrichment")
                candidate = {**value, **extra}
        payload[section].append(candidate)
        payload["has_more"] = index + 1 < len(units)
        payload["next_cursor"] = index + 1 if index + 1 < len(units) else None
        if size() > budget:
            payload[section].pop()
            if index == cursor and "effective_speaker_parts" in candidate:
                # First give the complete row a fresh page. If even that is
                # too small, omit split display text while retaining audio
                # evidence and the resolved marker that suppresses stale names.
                compact = dict(candidate)
                del compact["effective_speaker_parts"]
                payload[section].append(compact)
                if size() <= budget:
                    index += 1
                    continue
                payload[section].pop()
            payload["has_more"] = True
            payload["next_cursor"] = index
            if index == cursor:
                raise DocumentCapacityError(
                    f"{section} row exceeds complete frame budget"
                )
            break
        index += 1
    return payload
