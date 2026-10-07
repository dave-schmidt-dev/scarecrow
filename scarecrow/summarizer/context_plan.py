"""Deterministic context-window planning with no silent truncation.

Token use is estimated as ``ceil(codepoints / chars_per_token)``. Overflow is
rejected first (fixed system prompt plus output budget must fit). A user
payload that does not fit is split into ordered chunks whose concatenation is
exactly the original text, so no tail is dropped. Multiple outputs are
combined by deterministic greedy grouping; if grouping cannot reduce the
count, the plan fails explicitly instead of truncating.
"""

from __future__ import annotations

PLAN_VERSION = 1
SYNTHESIS_SEPARATOR = "\n\n"  # joins grouped outputs into one synthesis input


def estimate_tokens(text: str, chars_per_token: int) -> int:
    """Estimate tokens from Unicode codepoints (never bytes)."""
    return -(-len(text) // chars_per_token)


def _capacity_chars(system: str, budget: int, output_budget: int, cpt: int) -> int:
    free = budget - output_budget - estimate_tokens(system, cpt)
    if free < 1:
        raise ValueError("context_overflow")
    return free * cpt


def split_text(text: str, capacity: int) -> list[str]:
    """Split on line boundaries where possible, else codepoints; lossless."""
    if capacity < 1:
        raise ValueError("context_overflow")
    chunks: list[str] = []
    current = ""
    for line in text.splitlines(keepends=True):
        while len(line) > capacity:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:capacity])
            line = line[capacity:]
        if len(current) + len(line) > capacity:
            chunks.append(current)
            current = ""
        current += line
    if current or not chunks:
        chunks.append(current)
    if "".join(chunks) != text:
        raise ValueError("chunk_loss")
    return chunks


def plan_prompts(
    prompts: list[dict],
    synthesis_system: str,
    *,
    context_budget: int,
    output_budget: int,
    chars_per_token: int,
    separator: str = SYNTHESIS_SEPARATOR,
) -> tuple[list[dict], dict]:
    """Return the expanded prompt list and a plan record, or raise.

    Rejection order: fixed-overhead overflow for every request, then chunking,
    then the synthesis feasibility check when more than one output results.
    """
    capacities = [
        _capacity_chars(p["system"], context_budget, output_budget, chars_per_token)
        for p in prompts
    ]
    expanded: list[dict] = []
    rows: list[dict] = []
    for index, (prompt, capacity) in enumerate(zip(prompts, capacities, strict=True)):
        chunks = split_text(prompt["user"], capacity)
        for number, chunk in enumerate(chunks):
            expanded.append({"system": prompt["system"], "user": chunk})
            rows.append(
                {
                    "source": index,
                    "chunk": number,
                    "chunks": len(chunks),
                    "user_chars": len(chunk),
                }
            )
    plan = {
        "version": PLAN_VERSION,
        "estimator": "ceil_codepoints_per_token",
        "chars_per_token": chars_per_token,
        "context_budget": context_budget,
        "output_budget": output_budget,
        "requests": rows,
    }
    if len(expanded) > 1:
        room = _capacity_chars(
            synthesis_system, context_budget, output_budget, chars_per_token
        )
        # Every output is bounded by output_budget tokens, so two maximum
        # outputs plus the separator that joins them must fit.
        if room < 2 * output_budget * chars_per_token + len(separator):
            raise ValueError("synthesis_overflow")
    return expanded, plan


def group_outputs(
    outputs: list[str],
    synthesis_system: str,
    *,
    context_budget: int,
    output_budget: int,
    chars_per_token: int,
    separator: str = SYNTHESIS_SEPARATOR,
) -> list[list[str]]:
    """Greedy ordered grouping that fits the window; fails rather than truncates."""
    room = _capacity_chars(
        synthesis_system, context_budget, output_budget, chars_per_token
    )
    groups: list[list[str]] = []
    size = 0
    for text in outputs:
        if len(text) > room:
            raise ValueError("synthesis_overflow")
        extra = len(text) + (len(separator) if groups and groups[-1] else 0)
        if groups and size + extra <= room:
            groups[-1].append(text)
            size += extra
        else:
            groups.append([text])
            size = len(text)
    if len(outputs) > 1 and len(groups) >= len(outputs):
        raise ValueError("synthesis_overflow")
    return groups
