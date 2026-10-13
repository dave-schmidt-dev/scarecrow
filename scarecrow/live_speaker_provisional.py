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


@dataclass
class ProvisionalVoice:
    centroid: np.ndarray
    speaker_id: str | None = None
    parents: set[str] = field(default_factory=set)
    entries: list[str] = field(default_factory=list)
    published_entries: set[str] = field(default_factory=set)
    suppressed_entries: set[str] = field(default_factory=set)
    count: int = 1

    @property
    def stable(self) -> bool:
        """Whether distinct persisted parents support a numbered candidate."""
        return len(self.parents) >= MIN_STABLE_PARENTS

    @property
    def confirmed(self) -> bool:
        """Whether enough independent parents support confirmed clustering."""
        return len(self.parents) >= MIN_CONFIRMED_PARENTS

    def observe(self, parent: str, entry_id: str, vector: np.ndarray) -> None:
        """Track bounded entries and update evidence once per distinct parent."""
        if entry_id not in self.entries and len(self.entries) < MAX_PROVISIONAL_ENTRIES:
            self.entries.append(entry_id)
        if parent in self.parents or self.confirmed:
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
    """Threshold matches only; capacity outliers never join a nearest voice."""

    def __init__(self):
        self.sources: dict[str, list[ProvisionalVoice]] = {}

    def observe(
        self,
        source: str,
        parent: str,
        entry_id: str,
        vector: np.ndarray,
        threshold: float = PROVISIONAL_MATCH_THRESHOLD,
    ):
        voices = self.sources.setdefault(source, [])
        matches = [(float(np.dot(v.centroid, vector)), v) for v in voices]
        score, voice = (
            max(matches, key=lambda pair: pair[0]) if matches else (-1.0, None)
        )
        if voice is None or score < threshold:
            if len(voices) >= MAX_PROVISIONAL_PER_SOURCE:
                return None, False, False, 0.0
            voice = ProvisionalVoice(vector.copy())
            voices.append(voice)
            score = max(0.0, score)
        voice.observe(parent, entry_id, vector)
        return voice, voice.stable, voice.confirmed, score

    def remove(self, source: str, voice: ProvisionalVoice) -> None:
        """Promotion retires provisional evidence rather than growing both pools."""
        voices = self.sources.get(source, [])
        self.sources[source] = [v for v in voices if v is not voice]
