"""Pending voice references with frozen compatibility and fail-closed matching.

Names persist independently of embeddings. Remember ON plus explicit
confirmation records at most one pending reference per name. A reference is
matchable only after activation against an exact calibration receipt, and only
for queries with identical frozen compatibility.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from scarecrow.diarizer.excerpt_embeddings import (
    EXTRACTION_EXCERPT,
    ExcerptEmbedding,
    ExcerptProvenance,
)

# Fields that must be equal for activation (calibration handled apart).
COMPAT_FIELDS = (
    "artifact_sha256",
    "source_digest",
    "source_start_frame",
    "frame_count",
    "sample_rate",
    "channels",
    "overlap_policy",
    "model_id",
    "model_revision",
    "config_digest",
    "extraction_kind",
    "preprocessing_rev",
    "scoring_rev",
    "pcm_spec",
)
# Subset that defines the matching route (artifact/span identity excluded).
ROUTE_FIELDS = (
    "sample_rate",
    "overlap_policy",
    "model_id",
    "model_revision",
    "config_digest",
    "extraction_kind",
    "preprocessing_rev",
    "scoring_rev",
    "pcm_spec",
)


class ReferenceError(ValueError):
    """Activation or persistence refused; ``mismatches`` names rejected fields."""

    def __init__(self, message: str, mismatches: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.mismatches = mismatches


@dataclass(frozen=True)
class Admission:
    """Result of a remember/admit attempt; names persist regardless."""

    status: str  # "pending" | "unavailable" | "names_only"
    reason: str
    name_persisted: bool
    reference_created: bool


class VoiceReferenceStore:
    """JSON-backed store; every mutation is an atomic whole-file replace."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._data = {"names": {}, "references": {}}
        if self.path.exists():
            raw = json.loads(self.path.read_text())
            if isinstance(raw, dict) and isinstance(raw.get("names"), dict):
                self._data = {
                    "names": dict(raw["names"]),
                    "references": dict(raw.get("references", {})),
                }

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".voiceref-")
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(self._data, handle, sort_keys=True)
            os.replace(tmp, self.path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    # -- names and pending references -------------------------------------
    def names(self) -> dict[str, str]:
        """Return label -> display name."""
        return dict(self._data["names"])

    def record_name(self, label: str, name: str) -> None:
        """Persist a name without any embedding (survives every failure)."""
        self._data["names"][label] = name
        self._save()

    def remember(
        self,
        label: str,
        name: str,
        *,
        remember_on: bool,
        confirmed: bool,
        embedding: ExcerptEmbedding | None,
    ) -> Admission:
        """Persist the name; one pending reference only on ON + confirm + artifact."""
        self.record_name(label, name)
        if not (remember_on and confirmed):
            return Admission("names_only", "remember_off_or_unconfirmed", True, False)
        if embedding is None:
            return Admission("unavailable", "missing_artifact", True, False)
        if embedding.provenance.extraction_kind != EXTRACTION_EXCERPT:
            raise ReferenceError("only exact-excerpt references are admitted")
        existing = self._data["references"].get(label)
        record = {
            "name": name,
            "state": "pending",
            "vector": list(embedding.vector),
            "provenance": embedding.provenance.as_dict(),
        }
        if existing is not None:
            if (
                existing["state"] == "pending"
                and existing["provenance"] == record["provenance"]
            ):
                return Admission("pending", "already_pending", True, False)
            raise ReferenceError("a reference already exists for this label")
        self._data["references"][label] = record
        self._save()
        return Admission("pending", "created", True, True)

    def reference(self, label: str) -> dict | None:
        """Return a copy of the stored reference record."""
        ref = self._data["references"].get(label)
        return json.loads(json.dumps(ref)) if ref else None

    def summary(self) -> dict[str, dict]:
        """Label -> name/state/provenance, without vectors."""
        return {
            label: {
                "name": ref["name"],
                "state": ref["state"],
                "provenance": dict(ref["provenance"]),
            }
            for label, ref in self._data["references"].items()
        }

    def pending_count(self, label: str | None = None) -> int:
        """Number of pending references (optionally for one label)."""
        return sum(
            1
            for k, r in self._data["references"].items()
            if r["state"] == "pending" and (label is None or k == label)
        )

    # -- activation and matching ------------------------------------------
    def activate(self, label: str, expected: ExcerptProvenance) -> None:
        """Activate only when every frozen field equals ``expected`` exactly.

        ``expected.calibration_receipt`` must be a non-empty exact 32.1 receipt.
        """
        ref = self._data["references"].get(label)
        if ref is None or ref["state"] != "pending":
            raise ReferenceError("no pending reference to activate")
        stored, want = ref["provenance"], expected.as_dict()
        bad = [f for f in COMPAT_FIELDS if stored.get(f) != want[f]]
        receipt, held = expected.calibration_receipt, stored.get("calibration_receipt")
        if not receipt or held not in ("", receipt):
            bad.append("calibration_receipt")
        if bad:
            raise ReferenceError(
                "compatibility mismatch: " + ", ".join(bad), tuple(bad)
            )
        ref["state"] = "active"
        stored["calibration_receipt"] = expected.calibration_receipt
        self._save()

    def matchable(self, query: ExcerptProvenance) -> dict[str, tuple[float, ...]]:
        """Active references on the query's exact route and calibration receipt."""
        if not query.calibration_receipt:
            return {}
        want = query.as_dict()
        out = {}
        for label, ref in self._data["references"].items():
            prov = ref["provenance"]
            if (
                ref["state"] == "active"
                and prov.get("calibration_receipt") == query.calibration_receipt
                and all(prov.get(f) == want[f] for f in ROUTE_FIELDS)
            ):
                out[label] = tuple(ref["vector"])
        return out

    def suggest(self, query: ExcerptEmbedding) -> list[tuple[str, float]]:
        """Cosine suggestions drawn only from ``matchable`` references."""
        q = query.vector
        scores = []
        for label, vec in self.matchable(query.provenance).items():
            if len(vec) != len(q):
                continue
            dot = sum(a * b for a, b in zip(q, vec, strict=True))
            norm = (sum(a * a for a in q) ** 0.5) * (sum(b * b for b in vec) ** 0.5)
            if norm:
                scores.append((label, dot / norm))
        return sorted(scores, key=lambda s: -s[1])
