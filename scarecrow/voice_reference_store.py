"""Pending voice references with frozen compatibility and fail-closed matching.

Names persist independently of embeddings. Remember ON plus explicit
confirmation records at most one pending reference per name. A reference is
matchable only after activation against an exact calibration receipt, and only
for queries with identical frozen compatibility.
"""

from __future__ import annotations

import fcntl
import functools
import hashlib
import json
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from scarecrow.atomic_io import atomic_write_bytes
from scarecrow.diarizer.excerpt_embeddings import (
    EXTRACTION_EXCERPT,
    ExcerptEmbedding,
    ExcerptProvenance,
)

if TYPE_CHECKING:
    from scarecrow.speaker_identity_projection import ProjectedMatch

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


_COLOR = re.compile(r"#[0-9a-f]{6}")
_MAX_IMPORT = 200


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


def _locked(method):
    """Run a mutation under the thread lock and an exclusive file lock.

    State is reloaded from disk after the lock is taken, so concurrent writers
    (threads or processes) never overwrite each other with stale data.
    """

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        from scarecrow.voice_reference_lifecycle_storage import store_guard

        with store_guard(self.path.parent, create=True), self._thread_lock:
            if self._depth:  # re-entrant call from another locked method
                return method(self, *args, **kwargs)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path.with_name(self.path.name + ".lock"), "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                self._depth += 1
                try:
                    self._load()
                    return method(self, *args, **kwargs)
                finally:
                    self._depth -= 1
                    fcntl.flock(lock, fcntl.LOCK_UN)

    return wrapper


def _read_locked(method):
    """Read a current snapshot under the lifecycle recovery gate."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        from scarecrow.voice_reference_lifecycle_storage import store_guard

        with store_guard(self.path.parent), self._thread_lock:
            if self._depth:
                return method(self, *args, **kwargs)
            self._load()
            self._depth += 1
            try:
                return method(self, *args, **kwargs)
            finally:
                self._depth -= 1

    return wrapper


class VoiceReferenceStore:
    """JSON-backed store; every mutation is an atomic whole-file replace."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._thread_lock = threading.RLock()
        self._depth = 0
        from scarecrow.voice_reference_lifecycle_storage import store_guard

        with store_guard(self.path.parent):
            self._load()

    def _load(self) -> None:
        self._data = self._empty()
        if self.path.exists():
            raw = json.loads(self.path.read_text())
            if isinstance(raw, dict) and isinstance(raw.get("names"), dict):
                self._data = {
                    "names": dict(raw["names"]),
                    "references": dict(raw.get("references", {})),
                }
                # Management state is additive: files written before it load as-is.
                for key in ("colors", "removed", "prefs"):
                    if isinstance(raw.get(key), dict):
                        self._data[key] = dict(raw[key])
                if type(raw.get("revision")) is int:
                    self._data["revision"] = raw["revision"]

    @staticmethod
    def _empty() -> dict:
        return {"names": {}, "references": {}}

    def _save(self) -> None:
        self._data["revision"] = self._data.get("revision", 0) + 1
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(
            self.path, json.dumps(self._data, sort_keys=True).encode(), mode=0o600
        )

    # -- names and pending references -------------------------------------
    @_read_locked
    def names(self) -> dict[str, str]:
        """Return label -> display name."""
        return dict(self._data["names"])

    @_locked
    def record_name(self, label: str, name: str) -> None:
        """Persist a name without any embedding (survives every failure)."""
        self._data["names"][label] = name
        self._save()

    @_locked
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

    @_read_locked
    def reference(self, label: str) -> dict | None:
        """Return a copy of the stored reference record."""
        ref = self._data["references"].get(label)
        return json.loads(json.dumps(ref)) if ref else None

    @_read_locked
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

    @_read_locked
    def pending_count(self, label: str | None = None) -> int:
        """Number of pending references (optionally for one label)."""
        return sum(
            1
            for k, r in self._data["references"].items()
            if r["state"] == "pending" and (label is None or k == label)
        )

    # -- activation and matching ------------------------------------------
    @_locked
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

    @_read_locked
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

    @_read_locked
    def suggest_projected(self, query: ExcerptEmbedding) -> list[ProjectedMatch]:
        """Qualified suggestions projected onto enabled stable local people."""
        q = query.vector
        scores: list[tuple[str, float]] = []
        for label, vec in self.matchable(query.provenance).items():
            if len(vec) != len(q):
                continue
            dot = sum(a * b for a, b in zip(q, vec, strict=True))
            norm = (sum(a * a for a in q) ** 0.5) * (sum(b * b for b in vec) ** 0.5)
            if norm:
                scores.append((label, dot / norm))
        from types import SimpleNamespace

        from scarecrow.speaker_identity_projection import (
            load_identity_catalog,
            project_speaker_matches,
        )

        catalog = load_identity_catalog(self.path.parent)
        matches = [
            SimpleNamespace(
                name=label,
                member_id=label,
                source="voice_references",
                score=score,
                tier="high",
            )
            for label, score in scores
        ]
        return project_speaker_matches(
            matches,
            recordings_root=self.path.parent,
            source="voice_references",
            catalog=catalog,
        )

    @_read_locked
    def suggest(self, query: ExcerptEmbedding) -> list[tuple[str, float]]:
        """Cosine suggestions from qualified references, grouped by enabled people."""
        return [(match.name, match.score) for match in self.suggest_projected(query)]

    # -- management: identity, preference, removal, import -----------------
    @property
    @_read_locked
    def revision(self) -> int:
        """Monotonic count of persisted mutations."""
        return self._data.get("revision", 0)

    @_read_locked
    def remember_on(self) -> bool:
        """Remember preference; ON until the owner explicitly turns it OFF."""
        return self._data.get("prefs", {}).get("remember_on", True) is True

    @_locked
    def set_remember_on(self, value: bool) -> None:
        """Persist the preference explicitly (OFF survives reload)."""
        if type(value) is not bool:
            raise ReferenceError("remember_on must be a boolean")
        self._data.setdefault("prefs", {})["remember_on"] = value
        self._save()

    @_read_locked
    def colors(self) -> dict[str, str]:
        """Label -> identity color (``#rrggbb``)."""
        return dict(self._data.get("colors", {}))

    @_locked
    def set_color(self, label: str, color: str) -> None:
        """Set one identity color; references and names are untouched."""
        if not isinstance(color, str) or not _COLOR.fullmatch(color):
            raise ReferenceError("color must be #rrggbb lowercase hex")
        self._known(label)
        self._data.setdefault("colors", {})[label] = color
        self._save()

    @_locked
    def rename(self, label: str, name: str) -> None:
        """Rename one identity; only this label's library entry changes."""
        if not isinstance(name, str) or not name.strip():
            raise ReferenceError("name must be non-empty")
        self._known(label)
        self._data["names"][label] = name
        ref = self._data["references"].get(label)
        if ref is not None:
            ref["name"] = name
        self._save()

    def _known(self, label: str) -> None:
        if label not in self._data["names"] and label not in self._data["references"]:
            raise ReferenceError("unknown identity")

    @_locked
    def reassign(self, label: str, to_label: str, *, confirmed: bool) -> None:
        """Move one reference to another identity; no other record changes."""
        if confirmed is not True:
            raise ReferenceError("reassignment requires explicit confirmation")
        refs = self._data["references"]
        if label not in refs or label == to_label:
            raise ReferenceError("no reference to reassign")
        if to_label in refs:
            raise ReferenceError("target identity already holds a reference")
        self._known(to_label)
        ref = refs.pop(label)
        ref["name"] = self._data["names"].get(to_label, ref["name"])
        refs[to_label] = ref
        self._save()

    @_locked
    def remove(self, label: str, *, confirmed: bool) -> None:
        """Delete one reference vector after explicit confirmation.

        Names (and therefore every historical label) stay; only future
        suggestions lose this reference. A tombstone keeps the revision.
        """
        if confirmed is not True:
            raise ReferenceError("removal requires explicit confirmation")
        ref = self._data["references"].get(label)
        if ref is None:
            raise ReferenceError("no reference to remove")
        digest = hashlib.sha256(
            json.dumps(ref["provenance"], sort_keys=True).encode()
        ).hexdigest()
        del self._data["references"][label]
        self._data.setdefault("removed", {})[label] = {
            "name": ref["name"],
            "prior_state": ref["state"],
            "provenance_sha256": digest,
            "revision": self.revision + 1,
        }
        self._save()

    @_read_locked
    def removed(self) -> dict[str, dict]:
        """Removal tombstones (label -> metadata)."""
        return json.loads(json.dumps(self._data.get("removed", {})))

    @_read_locked
    def import_preview(self, entries: list[dict]) -> dict:
        """Read-only plan for importing historical names (never references)."""
        if not isinstance(entries, list) or not 0 < len(entries) <= _MAX_IMPORT:
            raise ReferenceError(f"import needs 1..{_MAX_IMPORT} entries")
        seen: dict[str, str] = {}
        for item in entries:
            label = item.get("label") if isinstance(item, dict) else None
            name = item.get("name") if isinstance(item, dict) else None
            if not (isinstance(label, str) and isinstance(name, str)):
                raise ReferenceError("entries need string label and name")
            if not label or not name.strip() or seen.setdefault(label, name) != name:
                raise ReferenceError("entries need unique non-empty labels and names")
        names = self._data["names"]
        plan: dict = {"add": [], "unchanged": [], "conflicts": []}
        for label in sorted(seen):
            if label not in names:
                bucket = "add"
            elif names[label] == seen[label]:
                bucket = "unchanged"
            else:
                bucket = "conflicts"
            plan[bucket].append({"label": label, "name": seen[label]})
        plan["digest"] = hashlib.sha256(
            json.dumps([plan, self.revision], sort_keys=True).encode()
        ).hexdigest()
        return plan

    @_locked
    def import_confirm(
        self, entries: list[dict], *, preview_digest: str, confirmed: bool
    ) -> int:
        """Apply exactly the previewed additions; conflicts never overwrite."""
        if confirmed is not True:
            raise ReferenceError("import requires explicit confirmation")
        plan = self.import_preview(entries)
        if plan["digest"] != preview_digest:
            raise ReferenceError("preview is stale; preview again")
        for item in plan["add"]:
            self._data["names"][item["label"]] = item["name"]
        if plan["add"]:
            self._save()
        return len(plan["add"])
