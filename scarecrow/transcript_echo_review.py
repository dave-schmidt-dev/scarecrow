"""Echo candidates: retained, visible, reversible evidence of a possible echo.

An echo candidate marks a turn that may duplicate another source's turn. It
never hides anything: visibility stays ``visible`` until a separate
candidate-bound qualification and activation, none of which exists yet. Every
decision keeps source, evidence, reason and visibility history. ``restore``
pins visibility so later evidence cannot change what the user restored.
"""

from __future__ import annotations

from dataclasses import dataclass

from scarecrow.live_speaker_reconciliation import (
    SuggestionConfig,
    TurnEvidence,
    _base,
    clock_available,
    cosine,
    merge,
)


@dataclass(frozen=True)
class EchoSide:
    """One side of a possible duplicate pair."""

    evidence_id: str
    vector: tuple[float, ...] | None = None


def _rows(duplicate: TurnEvidence, original: TurnEvidence, a: EchoSide, b: EchoSide):
    return [
        {
            "turn_id": duplicate.turn_id,
            "source": duplicate.source,
            "evidence_id": a.evidence_id,
        },
        {
            "turn_id": original.turn_id,
            "source": original.source,
            "evidence_id": b.evidence_id,
        },
    ]


def echo_candidate(
    config: SuggestionConfig,
    duplicate: TurnEvidence,
    original: TurnEvidence,
    sides: tuple[EchoSide, EchoSide],
    *,
    prior: dict | None = None,
) -> dict:
    """Candidate for ``duplicate`` being an echo of ``original`` (shadow only)."""
    rows = _rows(duplicate, original, *sides)
    precedence = {
        f: "human" if f in duplicate.human_fields else "source"
        for f in ("speaker", "visible", "text")
    }

    def make(status: str, reason: str, **more) -> dict:
        fresh = _base(
            config,
            "echo",
            status,
            reason,
            evidence=rows,
            field_precedence=precedence,
            **more,
        )
        return merge(prior, fresh)

    if not clock_available(duplicate.clock) or not clock_available(original.clock):
        return make("unavailable", "missing_clock")
    if duplicate.aec != "available" or original.aec != "available":
        return make("unavailable", "missing_aec")
    if duplicate.overlap or original.overlap:
        return make("withheld", "overlap")
    if duplicate.deliberate_repeat:
        return make("withheld", "deliberate_repeat")
    score = (
        cosine(sides[0].vector, sides[1].vector)
        if sides[0].vector and sides[1].vector
        else None
    )
    if score is None:
        return make("unavailable", "no_embedding")
    if score < config.echo_min_similarity:
        return make("withheld", "different_voice", score=round(score, 4))
    return make("suggested", "possible_echo_duplicate", score=round(score, 4))


def restore(prior: dict) -> dict:
    """User restored the turn: visibility is pinned and the history says so."""
    fresh = {k: v for k, v in prior.items() if k not in ("digest", "history", "folded")}
    fresh.update(reason="restored_by_user", visibility_pinned=True)
    return merge(prior, fresh)
