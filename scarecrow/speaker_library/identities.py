"""Schema-2 immutable identity and explicitly qualified reference operations.

This is library-only infrastructure. No canonical assignment producer is assumed.
"""

from __future__ import annotations

import copy
import functools
import math
from dataclasses import asdict, dataclass
from uuid import NAMESPACE_URL, uuid4, uuid5

import numpy as np

from scarecrow.recording_document_projection import reference_quarantined

from .primitives import (
    EMBEDDING_DIM,
    EMBEDDING_MODEL_ID,
    SampleMeta,
    _normalize,
)

COMPATIBILITY_FIELDS = (
    "model_id",
    "checkpoint_revision",
    "dimension",
    "normalization",
    "extraction_kind",
    "preprocessing_revision",
    "scoring_revision",
    "calibration_receipt_id",
)


@dataclass(frozen=True)
class CompatibilityTuple:
    """Frozen preliminary tuple; missing provenance is never inferred."""

    model_id: str | None
    checkpoint_revision: str | None
    dimension: int | None
    normalization: str | None
    extraction_kind: str | None
    preprocessing_revision: str | None
    scoring_revision: str | None
    calibration_receipt_id: str | None

    @property
    def complete(self) -> bool:
        """Whether all eight compatibility fields have explicit values."""
        return all(
            type(v) is int and v == EMBEDDING_DIM
            if k == "dimension"
            else isinstance(v, str) and bool(v)
            for k, v in asdict(self).items()
        )


class AmbiguousNameError(ValueError):
    """A display name identifies more than one stable identity."""


@dataclass(frozen=True)
class IdentityMatch:
    """Qualified library result carrying stable identity/reference IDs."""

    identity_id: str
    reference_id: str
    name: str
    score: float
    tier: str
    person_id: str | None = None
    member_id: str | None = None
    source: str = "known_speakers"


def stable_id(kind: str, value: str) -> str:
    """Generate a deterministic, namespaced identifier for migrated evidence."""
    return str(uuid5(NAMESPACE_URL, f"scarecrow:{kind}:{value}"))


def legacy_reference(identity_id: str, sample: dict) -> dict:
    """Preserve raw evidence while marking unknown legacy provenance ineligible."""
    return {
        "reference_id": stable_id("reference", identity_id + ":" + sample["sample_id"]),
        "identity_id": identity_id,
        "sample_id": sample["sample_id"],
        "compatibility": asdict(
            CompatibilityTuple(
                sample["meta"]["embedding_model"],
                None,
                len(sample["embedding"]),
                None,
                "legacy_centroid",
                None,
                None,
                None,
            )
        ),
        "config_binding": None,
        "provenance": None,
        "status": "legacy_ineligible",
        "thresholds": None,
        "raw_evidence": copy.deepcopy(sample),
    }


def qualified(reference: dict) -> bool:
    """Fail closed for legacy, pending, or uncalibrated excerpt evidence."""
    compat = CompatibilityTuple(**reference["compatibility"])
    return (
        reference["status"] == "qualified"
        and compat.complete
        and compat.extraction_kind == "exact_excerpt"
        and bool(reference["config_binding"])
        and bool(reference["provenance"])
        and reference["thresholds"] is not None
    )


def _fresh_library_read(method):
    """Refresh preloaded v2 objects after a guarded lifecycle change."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        from scarecrow.voice_reference_lifecycle_storage import store_guard

        from .persistence import read_library_data

        with store_guard(self._path.parent):
            current = read_library_data(self._path)
            if current == self._loaded_data:
                target = self
            else:
                from .core import SpeakerLibrary

                target = SpeakerLibrary._load_unlocked(
                    self._path,
                    current_model=getattr(
                        self, "_current_model_id", EMBEDDING_MODEL_ID
                    ),
                )
            return method(target, *args, **kwargs)

    return wrapper


class IdentityMixin:
    """Identity operations over the sole library's schema-2 storage."""

    @property
    def schema_version(self) -> int:
        """The loaded schema generation; new libraries remain v1."""
        return self._schema_version

    def _require_v2(self) -> None:
        self.require_available()
        if self._schema_version != 2:
            raise ValueError("explicit schema-2 migration required")

    @_fresh_library_read
    def resolve_identity(self, name_or_id: str) -> str:
        """Resolve a stable ID or unique current name, with explicit ambiguity."""
        self._require_v2()
        if name_or_id in self._identities:
            return name_or_id
        candidates = [
            key
            for key, value in self._identities.items()
            if value["name"] == name_or_id
        ]
        if len(candidates) > 1:
            raise AmbiguousNameError(name_or_id)
        if not candidates:
            raise KeyError(name_or_id)
        return candidates[0]

    def create_identity(self, name: str, color: str | None = None) -> str:
        """Create a new identity; names may duplicate but never silently merge."""
        self._require_v2()
        if not isinstance(name, str) or not 0 < len(name) <= 4096:
            raise ValueError("invalid name")
        if color is not None and (
            not isinstance(color, str) or not 0 < len(color) <= 4096
        ):
            raise ValueError("invalid color")
        key = str(uuid4())
        self._identities[key] = {
            "identity_id": key,
            "name": name,
            "color": color,
            "name_history": [name],
        }
        self._speakers[key] = []
        return key

    def rename_identity(self, name_or_id: str, name: str) -> str:
        """Rename while retaining the identity, references and ordered history."""
        self._require_v2()
        if not isinstance(name, str) or not 0 < len(name) <= 4096:
            raise ValueError("invalid name")
        key = self.resolve_identity(name_or_id)
        identity = self._identities[key]
        if identity["name"] != name:
            identity["name"] = name
            identity["name_history"].append(name)
        return key

    @_fresh_library_read
    def reference(self, reference_id: str) -> dict:
        """Return a detached evidence record; edits cannot change frozen fields."""
        self._require_v2()
        return copy.deepcopy(self._references[reference_id])

    def bind_reference(
        self,
        reference_id: str,
        compatibility: CompatibilityTuple,
        *,
        config_binding: dict,
        provenance: dict,
        status: str = "pending",
        thresholds: tuple[float, float] | None = None,
    ) -> None:
        """Explicitly bind synthetic evidence once, without guessing producer APIs.

        A legacy centroid cannot become an excerpt. Pending excerpt references
        remain ineligible. Qualification requires the full tuple, explicit config,
        provenance and receipt-bound thresholds; no legacy thresholds are copied.
        """
        self._require_v2()
        ref = self._references[reference_id]
        if ref["status"] != "legacy_ineligible" or ref["config_binding"] is not None:
            raise ValueError("reference binding is immutable")
        # Legacy evidence may acquire explicit provenance, but remains a centroid.
        if compatibility.extraction_kind != "legacy_centroid":
            raise ValueError("legacy centroid cannot be rebound as excerpt")
        self._bind(ref, compatibility, config_binding, provenance, status, thresholds)

    @staticmethod
    def _bind(
        ref: dict,
        compatibility: CompatibilityTuple,
        config_binding: dict,
        provenance: dict,
        status: str,
        thresholds: tuple[float, float] | None,
    ) -> None:
        if status not in {"pending", "qualified", "legacy_ineligible"}:
            raise ValueError("invalid qualification status")
        bound = copy.deepcopy(ref)
        bound.update(
            compatibility=asdict(compatibility),
            config_binding=copy.deepcopy(config_binding),
            provenance=copy.deepcopy(provenance),
            status=status,
            thresholds=list(thresholds) if thresholds is not None else None,
        )
        if status == "qualified" and not qualified(bound):
            raise ValueError("reference lacks explicit excerpt qualification")
        if thresholds is not None and not (
            len(thresholds) == 2
            and all(math.isfinite(t) for t in thresholds)
            and 0 <= thresholds[1] <= thresholds[0] <= 1
        ):
            raise ValueError("invalid reference thresholds")
        ref.update(bound)

    def add_reference(
        self,
        name_or_id: str,
        embedding: np.ndarray,
        meta: SampleMeta,
        *,
        compatibility: CompatibilityTuple,
        config_binding: dict,
        provenance: dict,
        status: str = "pending",
        thresholds: tuple[float, float] | None = None,
    ) -> str:
        """Add explicitly described synthetic excerpt evidence to a stable identity.

        This API is not wired to review or canonical assignment callers. Binding
        and admission are transactional in memory, including rejected qualification.
        """
        from .matching import validate_admission
        from .primitives import MAX_SAMPLES_PER_PERSON, _make_sample_id

        self._require_v2()
        key = self.resolve_identity(name_or_id)
        reason = validate_admission(embedding, meta, self._embedding_model)
        if reason is not None:
            raise ValueError(reason)
        if compatibility.extraction_kind != "exact_excerpt":
            raise ValueError("new references require explicit excerpt extraction")
        if (
            compatibility.model_id != meta.embedding_model
            or compatibility.dimension != len(embedding)
        ):
            raise ValueError("embedding compatibility mismatch")
        sample = {
            "sample_id": _make_sample_id(key, meta.session, embedding),
            "embedding": embedding.tolist(),
            "meta": asdict(meta),
        }
        ref = legacy_reference(key, sample)
        self._bind(ref, compatibility, config_binding, provenance, status, thresholds)
        rid = ref["reference_id"]
        if rid in self._references:
            raise ValueError("duplicate reference")
        member_refs = self._saved_person_member_refs("known_speakers", key)
        if member_refs is None:
            raise ValueError("member is linked to multiple saved people")
        if self._count_linked_samples(member_refs) >= MAX_SAMPLES_PER_PERSON:
            raise ValueError("reference capacity reached")
        self._speakers[key].append(sample)
        self._references[rid] = ref
        return rid

    @_fresh_library_read
    def match_references(
        self,
        embedding: np.ndarray,
        compatibility: CompatibilityTuple,
        *,
        config_binding: dict,
        corrected_origins: list[dict] | None = None,
    ) -> list[IdentityMatch]:
        """Match exact qualified bindings, excluding corrected raw evidence.

        Canonical correction origins filter suggestions without mutating evidence.
        Callers without a canonical projection may leave corrected_origins unset.
        """
        self._require_v2()
        if (
            not self._model_matches_flag
            or not compatibility.complete
            or compatibility.extraction_kind != "exact_excerpt"
            or not config_binding
            or embedding.shape != (EMBEDDING_DIM,)
            or not np.isfinite(embedding).all()
        ):
            return []
        query = _normalize(embedding.astype(np.float64))
        if query is None:
            return []
        results = []
        for rid, ref in self._references.items():
            if (
                not qualified(ref)
                or ref["compatibility"] != asdict(compatibility)
                or ref["config_binding"] != config_binding
                or reference_quarantined(ref["raw_evidence"], corrected_origins or [])
            ):
                continue
            key = ref["identity_id"]
            sample = next(
                s for s in self._speakers[key] if s["sample_id"] == ref["sample_id"]
            )
            vector = _normalize(np.array(sample["embedding"], dtype=np.float64))
            if vector is None:
                continue
            score = float(np.dot(query, vector))
            high, low = ref["thresholds"]
            tier = "high" if score >= high else "low" if score >= low else "none"
            results.append(
                IdentityMatch(
                    key,
                    rid,
                    self._identities[key]["name"],
                    score,
                    tier,
                    member_id=key,
                )
            )
        results.sort(key=lambda m: -m.score)

        # Apply stable People grouping only after exact qualification and raw
        # correction filtering above. The winning reference remains attached to
        # the result, and its stored tier is preserved verbatim.
        from scarecrow.speaker_identity_projection import (
            load_identity_catalog,
            project_speaker_matches,
        )

        catalog = load_identity_catalog(self._path.parent)
        projected = project_speaker_matches(
            results,
            recordings_root=self._path.parent,
            catalog=catalog,
        )
        strongest_reference: dict[str, IdentityMatch] = {}
        for result in results:
            previous = strongest_reference.get(result.identity_id)
            if previous is None or result.score > previous.score:
                strongest_reference[result.identity_id] = result
        return [
            IdentityMatch(
                item.member_id or "",
                strongest_reference[item.member_id].reference_id,
                item.name,
                item.score,
                item.tier,
                person_id=item.person_id,
                member_id=item.member_id,
                source=item.source,
            )
            for item in projected
            if item.member_id in strongest_reference
        ]

    def _drop_orphan_references(self) -> None:
        """Remove references only after explicit sample eviction/pruning."""
        links = {
            (key, s["sample_id"])
            for key, samples in self._speakers.items()
            for s in samples
        }
        self._references = {
            rid: ref
            for rid, ref in self._references.items()
            if (ref["identity_id"], ref["sample_id"]) in links
        }
