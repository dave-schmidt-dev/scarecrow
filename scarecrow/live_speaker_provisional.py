"""Finite novelty evidence, separate from confirmed online clusters."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

import numpy as np

from .live_speaker_roster_detection import hidden_entries, is_removed

MAX_PROVISIONAL_PER_SOURCE = 16
MAX_PROVISIONAL_ENTRIES = 64
MIN_STABLE_PARENTS = 2
MIN_CONFIRMED_PARENTS = 3
# Candidate matching keeps the existing live-cluster cosine bar.
PROVISIONAL_MATCH_THRESHOLD = 0.55
# Short fragments (under 3 words or 1.5 s of speech) embed poorly: in the
# LIVE-SPEAKER-UNCONFIRMED retest a second voice's fragments scored only
# 0.34 and 0.33 against each other, so none ever reached the 0.55 bar above and
# the voice stayed Unidentified. A short fragment may therefore join a
# provisional voice at this lower bar (the split-detection floor for "different
# voices", ``SPLIT_SIMILARITY``) when it is also closer to that voice than to any
# confirmed one. A voice that took such a join never confirms (see ``loose``).
FRAGMENT_MATCH_THRESHOLD = 0.30
# Weak-evidence voices stop folding vectors into their centroid at this size.
MAX_LOOSE_PARENTS = 8


@dataclass
class ProvisionalVoice:
    centroid: np.ndarray
    speaker_id: str | None = None
    parents: set[str] = field(default_factory=set)
    entries: list[str] = field(default_factory=list)
    published_entries: set[str] = field(default_factory=set)
    suppressed_entries: set[str] = field(default_factory=set)
    count: int = 1
    # Took a short-fragment join below the strict bar. Never persisted: it only
    # keeps the voice provisional, so no wire change is involved.
    loose: bool = False

    @property
    def stable(self) -> bool:
        """Whether distinct persisted parents support a numbered candidate."""
        return len(self.parents) >= MIN_STABLE_PARENTS

    @property
    def confirmed(self) -> bool:
        """Whether enough strong, independent parents support clustering.

        A ``loose`` voice stays provisional: a confirmed cluster's centroid is
        matched at the strict bar, which averaged short fragments rarely meet,
        so promoting one would split later fragments of the same voice again.
        """
        return len(self.parents) >= MIN_CONFIRMED_PARENTS and not self.loose

    def observe(self, parent: str, entry_id: str, vector: np.ndarray) -> None:
        """Track bounded entries and update evidence once per distinct parent."""
        if entry_id not in self.entries and len(self.entries) < MAX_PROVISIONAL_ENTRIES:
            self.entries.append(entry_id)
        if parent in self.parents or self.confirmed:
            return
        if self.loose and len(self.parents) >= MAX_LOOSE_PARENTS:
            return
        self.parents.add(parent)
        merged = self.centroid * self.count + vector
        norm = float(np.linalg.norm(merged))
        if np.isfinite(norm) and norm > 1e-12:
            self.centroid = merged / norm
            self.count += 1


def human_voice_speaker(
    entries: Iterable[str], ops: Sequence[Mapping[str, object]]
) -> str | None:
    """Speaker id of the latest human assign on any of a voice's ``entries``.

    ``ops`` are undo-resolved. The latest assign over all entries is also the
    latest of each entry's own latest assign. An assign on a removed line, or
    a split part of one, does not name the voice.
    """
    hidden = hidden_entries(ops)
    voice = {entry for entry in entries if not is_removed(hidden, entry)}
    latest = None
    for op in ops:
        if op.get("op") == "assign" and str(op.get("entry_id")) in voice:
            latest = str(op["speaker_id"])
    return latest


class ProvisionalPool:
    """Strict matches, plus short-fragment joins; capacity outliers never join."""

    def __init__(self):
        self.sources: dict[str, list[ProvisionalVoice]] = {}

    def observe(
        self,
        source: str,
        parent: str,
        entry_id: str,
        vector: np.ndarray,
        threshold: float = PROVISIONAL_MATCH_THRESHOLD,
        *,
        short: bool = False,
        confirmed_score: float = 1.0,
    ):
        """Fold one unmatched vector into the pool.

        ``short`` marks a fragment too brief to trust; it may join a voice at
        ``FRAGMENT_MATCH_THRESHOLD`` provided that beats ``confirmed_score``,
        its best similarity to a confirmed cluster (default: never).
        """
        voices = self.sources.setdefault(source, [])
        matches = [(float(np.dot(v.centroid, vector)), v) for v in voices]
        score, voice = (
            max(matches, key=lambda pair: pair[0]) if matches else (-1.0, None)
        )
        loose = (
            voice is not None
            and threshold > score >= FRAGMENT_MATCH_THRESHOLD
            and short
            and score > confirmed_score
        )
        if voice is None or (score < threshold and not loose):
            if len(voices) >= MAX_PROVISIONAL_PER_SOURCE:
                return None, False, False, 0.0
            voice = ProvisionalVoice(vector.copy())
            voices.append(voice)
            score = max(0.0, score)
        if loose and not voice.confirmed:
            voice.loose = True
        voice.observe(parent, entry_id, vector)
        return voice, voice.stable, voice.confirmed, score

    def remove(self, source: str, voice: ProvisionalVoice) -> None:
        """Promotion retires provisional evidence rather than growing both pools."""
        voices = self.sources.get(source, [])
        self.sources[source] = [v for v in voices if v is not voice]
