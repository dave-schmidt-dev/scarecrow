"""Shadow speaker suggestions: evidence in, read-only candidate out.

Nothing here names, hides or enrolls. A candidate is a bounded record that is
never ``applied``, stays visible, and carries the run-scoped identity, the
reason it exists and the bounded history of every state it passed through.
Field precedence is explicit: a protected human speaker always wins, and a
suggestion that arrives after the human label is kept as ``superseded``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from dataclasses import dataclass

from scarecrow.recording_machine_projection import (
    MAX_SUGGESTION_HISTORY,
    SUGGESTION_SCHEMA,
    suggestion_digest,
    validate_suggestion,
)

MAX_REASON = 96


def canonical_digest(value: object) -> str:
    """SHA-256 of the canonical JSON form."""
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


@dataclass(frozen=True)
class SuggestionConfig:
    """Frozen run-scoped configuration snapshot; automatic actions stay OFF."""

    run_id: str
    config_digest: str
    min_score: float = 0.8
    echo_min_similarity: float = 0.99
    calibration_receipt: str = ""
    automatic_naming: bool = False
    automatic_hiding: bool = False
    automatic_enrollment: bool = False

    def __post_init__(self) -> None:
        if self.automatic_naming or self.automatic_hiding or self.automatic_enrollment:
            raise ValueError("automatic naming, hiding and enrollment are not allowed")


@dataclass(frozen=True)
class TurnEvidence:
    """What is known about one turn when a candidate is formed."""

    turn_id: str
    source: str
    clock: dict | None = None
    overlap: bool = False
    aec: str = "available"  # available | missing
    human_fields: frozenset = frozenset()
    human_speaker: str | None = None
    human_revision: int = 0
    basis_revision: int = 0
    deliberate_repeat: bool = False


def _precedence(evidence: TurnEvidence) -> dict:
    return {
        f: "human" if f in evidence.human_fields else "source"
        for f in ("speaker", "visible", "text")
    }


def clock_available(clock: dict | None) -> bool:
    """A usable exact clock span; elapsed-only or unknown spans do not count."""
    return isinstance(clock, dict) and clock.get("availability", "available") == (
        "available"
    )


def _strip(candidate: dict) -> dict:
    return {
        k: copy.deepcopy(v)
        for k, v in candidate.items()
        if k not in ("digest", "history", "folded")
    }


def merge(prior: dict | None, fresh: dict) -> dict:
    """Fold ``fresh`` into ``prior``: identical state is a no-op duplicate.

    The history keeps a bounded tail; older rows are counted in ``folded``. A
    pinned visibility (set by restore) can never be unpinned by later evidence.
    """
    body = _strip(fresh)
    history, folded = [], 0
    if prior is not None:
        history, folded = copy.deepcopy(prior["history"]), prior.get("folded", 0)
    if body.get("visibility_pinned") or (prior or {}).get("visibility_pinned"):
        body["visibility_pinned"], body["visibility"] = True, "visible"
    if prior is not None and _strip(prior) == body:
        return prior
    seq = folded + len(history) + 1
    history.append(
        {
            "seq": seq,
            "status": body["status"],
            "reason": body["reason"],
            "visibility": "visible",
        }
    )
    while len(history) > MAX_SUGGESTION_HISTORY:
        history.pop(0)
        folded += 1
    out = {**body, "schema": SUGGESTION_SCHEMA, "history": history, "folded": folded}
    out["digest"] = suggestion_digest(out)
    validate_suggestion(out)
    return out


def _base(config: SuggestionConfig, kind: str, status: str, reason: str, **extra):
    return {
        "schema": SUGGESTION_SCHEMA,
        "kind": kind,
        "run_id": config.run_id,
        "config_digest": config.config_digest,
        "status": status,
        "reason": reason[:MAX_REASON],
        "applied": False,
        "visibility": "visible",
        **extra,
    }


def cosine(a, b) -> float | None:
    """Cosine similarity, or None for mismatched/degenerate vectors."""
    if len(a) != len(b) or not a:
        return None
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    if not na or not nb:
        return None
    return sum(x * y for x, y in zip(a, b, strict=True)) / (na * nb)


def speaker_candidate(
    config: SuggestionConfig,
    evidence: TurnEvidence,
    *,
    matches: list[tuple[str, float]] | None,
    failure: str | None = None,
    prior: dict | None = None,
) -> dict:
    """Decide one shadow speaker candidate; ``matches`` come from active refs only."""
    extra = {"field_precedence": _precedence(evidence)}
    ids = [{"turn_id": evidence.turn_id, "source": evidence.source}]

    def make(status: str, reason: str, **more) -> dict:
        return merge(
            prior,
            _base(config, "speaker", status, reason, evidence=ids, **extra, **more),
        )

    if failure:
        return make("unavailable", failure)
    if not clock_available(evidence.clock):
        return make("unavailable", "missing_clock")
    if evidence.overlap:
        return make("withheld", "overlap")
    if matches is None:
        return make("unavailable", "no_embedding")
    if not matches:
        return make("withheld", "no_active_reference")
    label, score = matches[0]
    if score < config.min_score:
        return make("withheld", "different_voice")
    human = "speaker" in evidence.human_fields or evidence.human_speaker
    if human:
        reason = (
            "human_edit_race"
            if evidence.basis_revision != evidence.human_revision
            else "human_speaker_precedence"
        )
        return make("superseded", reason, label=label, score=round(score, 4))
    return make("suggested", "reference_match", label=label, score=round(score, 4))


def evidence_digest(candidates: dict) -> str:
    """Digest of every candidate's evidence rows (stable under history growth)."""
    return canonical_digest(
        {k: v.get("evidence", []) for k, v in sorted(candidates.items())}
    )


def visibility_digest(candidates: dict) -> str:
    """Digest of every candidate's visibility and pin state."""
    return canonical_digest(
        {
            k: [v.get("visibility"), v.get("visibility_pinned", False)]
            for k, v in sorted(candidates.items())
        }
    )


def candidate_digest(candidates: dict) -> str:
    """Digest of the whole candidate ledger."""
    return canonical_digest({k: v["digest"] for k, v in sorted(candidates.items())})
