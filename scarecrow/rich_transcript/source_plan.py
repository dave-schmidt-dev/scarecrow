"""Source-aware prompt fragments and bounded binary synthesis; no JSON slicing."""

from __future__ import annotations

import json

from scarecrow.summarizer.context_plan import _capacity_chars

MAX_INITIAL_REQUESTS = 16
MAX_SYNTHESIS_LEVELS = 4
MAX_TOTAL_CALLS = 31


def request_text(rows, markers=(), items=None):
    """Encode complete JSON data after all source text fragments are selected."""
    value = {"sources": rows, "markers": list(markers)}
    if items is not None:
        value["items"] = items
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def fits(system, user, sizes):
    """Use the existing context/output reservation without increasing any budget."""
    try:
        return len(user) <= _capacity_chars(
            system,
            sizes["context_budget"],
            sizes["output_budget"],
            sizes["chars_per_token"],
        )
    except ValueError:
        return False


def plan_ranges(system, rows, markers, sizes):
    """Freeze lossless source-ID/range groups, bounded to sixteen requests."""
    requests, current = [], []
    for row in rows:
        cursor = row["start"]
        while cursor < row["end"]:

            def piece(end, row=row, cursor=cursor):
                return {
                    **row,
                    "start": cursor,
                    "end": end,
                    "text": row["text"][cursor - row["start"] : end - row["start"]],
                }

            low, high = cursor, row["end"]
            while low < high:
                middle = (low + high + 1) // 2
                if fits(
                    system, request_text([*current, piece(middle)], markers), sizes
                ):
                    low = middle
                else:
                    high = middle - 1
            if low == cursor:
                if not current:
                    return None
                requests.append(current)
                current = []
                if len(requests) >= MAX_INITIAL_REQUESTS:
                    return None
                continue
            current.append(piece(low))
            cursor = low
            if cursor < row["end"]:
                requests.append(current)
                current = []
                if len(requests) >= MAX_INITIAL_REQUESTS:
                    return None
    if current:
        requests.append(current)
    if not requests or len(requests) > MAX_INITIAL_REQUESTS:
        return None
    return [
        [{key: row[key] for key in ("source_id", "start", "end")} for row in group]
        for group in requests
    ]


def fragment_rows(rows, ranges):
    """Reconstruct exact fragments from admitted rows and absolute codepoint ranges."""
    by_id = {row["source_id"]: row for row in rows}
    result = []
    for span in ranges:
        row = by_id[span["source_id"]]
        start, end = span["start"], span["end"]
        if not row["start"] <= start < end <= row["end"]:
            raise ValueError("source_fragment_outside_admission")
        result.append(
            {
                **row,
                "start": start,
                "end": end,
                "text": row["text"][start - row["start"] : end - row["start"]],
            }
        )
    return result


def run_structured_phases(value, backend, journal, identity, stats, invoke, checked):
    """Run the admitted source plan and at most four binary synthesis levels.

    No stage is retried to recover citations. A continuation that cannot carry
    structured evidence uses its ordinary admitted synthesis before that call;
    every subsequent stage remains explicitly uncited.
    """
    from scarecrow.summarizer.requests import bind_request_journal, digest

    from .production import compact_items, parse_output
    from .render import render_items
    from .source_prompts import source_rows

    spec = value["rich_transcript"]
    requests = spec["requests"]
    if not 1 <= len(requests) <= MAX_INITIAL_REQUESTS:
        raise ValueError("citation_plan_capacity")
    all_rows = source_rows(spec, value["snapshot"])
    sizes = {
        "context_budget": value["context_budget"],
        "output_budget": value["job"]["generation"]["output_budget"],
        "chars_per_token": value["job"]["generation"]["chars_per_token"],
    }
    count, degraded, plain = 0, False, False

    def call(phase, system, user, ranges, structured):
        nonlocal count, degraded
        if count >= MAX_TOTAL_CALLS or not fits(system, user, sizes):
            raise ValueError("citation_call_or_context_capacity")
        count += 1
        phase_identity = {**identity, "citation_ranges": ranges}
        with bind_request_journal(journal, phase_identity, phase):
            raw, tokens = invoke(
                backend,
                journal,
                phase_identity,
                phase,
                system,
                user,
                value["context_budget"],
                schema=spec["schema"] if structured else None,
            )
        stats.add(tokens)
        raw = checked(journal, raw, structured=structured)
        if not structured:
            return {"text": raw, "items": None, "ranges": []}
        items, status, _ = parse_output(raw, value, allowed_ranges=ranges, phase=phase)
        degraded |= status == "partial"
        compact, valid_ranges = compact_items(value, items)
        journal.append(
            {
                "kind": "citation_result",
                "phase": phase,
                "response_digest": digest(raw.encode()),
                "items": compact,
                "allowed_ranges": ranges,
                "status": status,
            }
        )
        return {
            "text": render_items(items).markdown,
            "items": items,
            "ranges": valid_ranges,
        }

    outputs = []
    for index, spans in enumerate(requests):
        phase = "initial" if len(requests) == 1 else f"segment-{index}"
        outputs.append(
            call(
                phase,
                spec["system"],
                request_text(fragment_rows(all_rows, spans), spec["markers"]),
                spans,
                True,
            )
        )
    level = 0
    while len(outputs) > 1:
        if level >= MAX_SYNTHESIS_LEVELS:
            raise ValueError("citation_synthesis_capacity")
        merged = []
        for number in range(0, len(outputs), 2):
            group = outputs[number : number + 2]
            if len(group) == 1:
                merged.append(group[0])
                continue
            ranges, items = [], []
            if not plain:
                for result in group:
                    items.extend(compact_items(value, result["items"])[0])
                    for span in result["ranges"]:
                        if span not in ranges:
                            ranges.append(span)
                user = request_text(fragment_rows(all_rows, ranges), items=items)
                if not fits(spec["synthesis_system"], user, sizes):
                    plain = True
            if plain:
                user = "\n\n".join(result["text"] for result in group)
            system = value["synthesis_prompt"] if plain else spec["synthesis_system"]
            phase = (
                "synthesis"
                if level == 0 and len(outputs) == 2
                else f"synthesis-{level}-{number // 2}"
            )
            merged.append(
                call(phase, system, user, ranges if not plain else [], not plain)
            )
        outputs = merged
        level += 1
    final = outputs[0]
    items = None if plain else final["items"]
    status = (
        "uncited"
        if plain
        else "partial"
        if degraded
        else ("cited" if any(item.source_refs for item in items) else "uncited")
    )
    reason = (
        "continuation_capacity"
        if plain
        else "invalid_refs"
        if degraded
        else "validated"
    )
    return final["text"], items, status, reason
