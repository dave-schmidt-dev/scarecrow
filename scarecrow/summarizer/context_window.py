"""Cap a summary context window by the model and available RAM (audit C11).

The window an admission asks for still comes from its largest prompt, so a
recording that fits today keeps exactly the same window. This module only
caps it: never past the model's trained ``context_length``, and never past
the context whose KV cache fits in half of the RAM left after the weights.
A transcript longer than the cap is split by ``plan_prompts`` and merged by
synthesis instead of asking llama.cpp for a window it cannot hold.

An unreadable model (or a test fixture) yields no cap, so the admission keeps
its demand-sized window.
"""

from __future__ import annotations

from pathlib import Path

from scarecrow.components.gguf_metadata import read_context_facts

from .footer import log

KV_BYTES = 2  # llama.cpp keeps its default f16 KV cache (config.py)
RAM_SHARE = 0.5  # share of the RAM left after the weights given to the KV cache
SWA_SLACK = 512  # llama.cpp keeps one micro-batch beyond a sliding window
WINDOW_STEP = 1024


def _per_layer(value, layers: int) -> list[int]:
    if isinstance(value, list):
        if len(value) != layers:
            raise ValueError("per_layer_shape")
        return [int(v) for v in value]
    return [int(value)] * layers


def kv_cache_bytes(facts: dict, ctx: int) -> int:
    """Return the f16 KV cache size for *ctx* tokens of the model in *facts*.

    Sliding-window layers hold at most their window (plus one micro-batch);
    every other layer holds the whole context.
    """
    layers = int(facts["block_count"])
    heads = int(facts["attention.head_count"])
    key = int(facts.get("attention.key_length", facts["embedding_length"] // heads))
    value = int(facts.get("attention.value_length", key))
    kv_heads = _per_layer(facts.get("attention.head_count_kv", heads), layers)
    window = facts.get("attention.sliding_window")
    sliding = _per_layer(
        facts.get("attention.sliding_window_pattern", 0) if window else 0, layers
    )
    total = 0
    for layer in range(layers):
        if sliding[layer]:
            width = int(facts.get("attention.key_length_swa", key)) + int(
                facts.get("attention.value_length_swa", value)
            )
            tokens = min(ctx, int(window) + SWA_SLACK)
        else:
            width, tokens = key + value, ctx
        total += kv_heads[layer] * width * KV_BYTES * tokens
    return total


def available_memory() -> int:
    """Return the bytes of RAM the OS reports as available right now."""
    import psutil

    return int(psutil.virtual_memory().available)


def context_cap(model: Path, available: int | None = None) -> int | None:
    """Return the largest window *model* supports in RAM, or None if unknown.

    The result is a multiple of 1024 tokens. *available* defaults to
    ``available_memory()``; the model's file size is subtracted from it.
    """
    try:
        with open(model, "rb") as stream:
            facts = read_context_facts(stream)
        trained = int(facts["context_length"])
        weights = model.stat().st_size
        kv_cache_bytes(facts, WINDOW_STEP)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        log.debug("No context cap for %s: %s", model.name, type(exc).__name__)
        return None
    if available is None:
        available = available_memory()
    budget = (available - weights) * RAM_SHARE
    low, high = 0, max(0, trained) // WINDOW_STEP
    while low < high:  # largest step count whose cache fits the budget
        middle = (low + high + 1) // 2
        if kv_cache_bytes(facts, middle * WINDOW_STEP) <= budget:
            low = middle
        else:
            high = middle - 1
    return low * WINDOW_STEP
