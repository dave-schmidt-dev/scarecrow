"""Pure, deterministic scoring of how connected two recordings look.

Signals are names and words only, never voice embeddings, so INV-7 and INV-8
are unaffected. Each signal family yields a similarity in ``[0, 1]``; the
weighted sum is the score. A suggestion needs the score threshold AND at
least two families with any overlap, so one shared speaker alone never
suggests a link.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

WEIGHTS = {
    "participants": 0.40,
    "title": 0.25,
    "context": 0.20,
    "transcript": 0.15,
}
THRESHOLD = 0.45
MIN_FAMILIES = 2


@dataclass(frozen=True)
class Participant:
    """A participant: a library person id when known, else a normalized name.

    ``organization`` and ``organization_role`` are what the owner recorded for
    this person in that recording's Participants metadata. They never take part
    in matching or scoring; names that only appear in the transcript carry an
    empty organization and the ``"absent"`` role.
    """

    name: str
    person_id: str = ""
    organization: str = ""
    organization_role: str = "absent"

    def matches(self, other: Participant) -> bool:
        """Same library person, else the same normalized name."""
        if self.person_id and other.person_id:
            return self.person_id == other.person_id
        return bool(self.name) and self.name == other.name


@dataclass(frozen=True)
class Profile:
    """The comparable signals of one recording."""

    participants: tuple[Participant, ...] = ()
    title_tokens: tuple[str, ...] = ()
    context_keywords: tuple[str, ...] = ()
    transcript_keywords: tuple[str, ...] = ()


@dataclass(frozen=True)
class Match:
    """A scored comparison."""

    score: float
    families: tuple[str, ...] = field(default_factory=tuple)

    @property
    def suggested(self) -> bool:
        """Whether this comparison is strong enough to suggest a link."""
        return self.score >= THRESHOLD and len(self.families) >= MIN_FAMILIES


def _overlap(left: Iterable[str], right: Iterable[str]) -> float:
    a, b = set(left), set(right)
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def _jaccard(left: Iterable[str], right: Iterable[str]) -> float:
    a, b = set(left), set(right)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _participants(left: Sequence[Participant], right: Sequence[Participant]) -> float:
    if not left or not right:
        return 0.0
    small, large = (left, right) if len(left) <= len(right) else (right, left)
    matched = sum(1 for person in small if any(person.matches(o) for o in large))
    return matched / len(small)


def similarities(query: Profile, candidate: Profile) -> dict[str, float]:
    """Return the per-family similarity of *candidate* to *query*."""
    return {
        "participants": _participants(query.participants, candidate.participants),
        "title": _overlap(query.title_tokens, candidate.title_tokens),
        "context": _overlap(query.context_keywords, candidate.context_keywords),
        "transcript": _jaccard(
            query.transcript_keywords, candidate.transcript_keywords
        ),
    }


def score(query: Profile, candidate: Profile) -> Match:
    """Score *candidate* against *query* with the default weights."""
    values = similarities(query, candidate)
    total = sum(WEIGHTS[name] * value for name, value in values.items())
    families = tuple(name for name in WEIGHTS if values[name] > 0)
    return Match(round(total, 4), families)


def rank(
    query: Profile,
    candidates: Iterable[tuple[str, Profile]],
    *,
    exclude: Iterable[str] = (),
) -> list[tuple[str, Match]]:
    """Return suggested candidates, best first (ties keep input order).

    Args:
        query: The current recording's profile.
        candidates: ``(recording_key, profile)`` pairs, newest first.
        exclude: Keys already decided (confirmed, denied or removed).
    """
    skip = set(exclude)
    scored = []
    for index, (key, profile) in enumerate(candidates):
        if key in skip:
            continue
        match = score(query, profile)
        if match.suggested:
            scored.append((-match.score, index, key, match))
    return [(key, match) for _, _, key, match in sorted(scored)]
