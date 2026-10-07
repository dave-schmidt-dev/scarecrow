"""Span-aware drain entry points with a legacy fallback for plain capture fakes."""

from __future__ import annotations

from typing import Any

from scarecrow.source_span_buffer import SourceDrain


def _spans_first(ledger: Any, cap: object, spans_name: str, legacy_name: str, kw: dict):
    spans_drain = getattr(cap, spans_name, None)
    if callable(spans_drain):
        result = spans_drain(**kw)
        if result is None or isinstance(result, SourceDrain):
            return ledger.unpack(result)
    return getattr(cap, legacy_name)(**kw)


def flush_drain(ledger: Any, cap: object):
    """Flush-all drain: ``(audio, energies)`` with its span map in *ledger*."""
    return _spans_first(
        ledger, cap, "drain_buffer_with_spans", "drain_buffer_with_energies", {}
    )


def silence_drain(ledger: Any, cap: object, **kw: object):
    """VAD drain: ``(audio, energies)`` with its span map in *ledger*."""
    return _spans_first(
        ledger, cap, "drain_to_silence_with_spans", "drain_to_silence", kw
    )
