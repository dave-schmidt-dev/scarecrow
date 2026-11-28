"""Strict path-free models and validators for managed voice references."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from scarecrow.recording_document import compute_entry_digest
from scarecrow.speaker_identities import SpeakerIdentityStore
from scarecrow.speaker_identity_model import Person, validate_bounded_text
from scarecrow.speaker_library import EMBEDDING_DIM, EMBEDDING_MODEL_ID
from scarecrow.voice_reference_lifecycle_storage import read_bounded

_MAX_TEXT = 256
_MAX_ROWS = 10_000
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_LOCATOR_KEYS = {
    "source_kind",
    "recording_id",
    "entry_id",
    "source_digest",
    "document_revision",
    "projection_digest",
    "turn_audio_map_digest",
    "evidence_digest",
    "library_person_id",
    "human_confirmed",
    "remember",
    "overlap_status",
    "speaker_label",
    "speaker_corrected_from",
    "source_audio_sha256",
    "stored_asset_sha256",
    "source_audio_identity",
    "stored_asset_identity",
    "pcm_sha256",
    "channel",
    "source",
    "segment_id",
    "audio_asset_id",
    "start_frame",
    "end_frame",
    "sample_rate",
    "channels",
    "precision",
}
_LOCATOR_REQUIRED = _LOCATOR_KEYS
_MODEL_PIN_KEYS = {
    "model_id",
    "checkpoint_revision",
    "dimension",
    "normalization",
    "extraction_kind",
    "preprocessing_revision",
    "scoring_revision",
    "config_digest",
}


class ReferenceLifecycleError(ValueError):
    """The requested local reference change is invalid or unavailable."""


class StaleLifecyclePreviewError(ReferenceLifecycleError):
    """The source content touched by a preview has changed."""


StaleLifecyclePreview = StaleLifecyclePreviewError


class UndoUnavailableError(ReferenceLifecycleError):
    """No current, conflict-free undo record exists for this person."""


@dataclass(frozen=True)
class EnrollmentGuard:
    """Serializable snapshot binding an enrollment to exact current inputs."""

    person_id: str
    identity_revision: int
    membership_fingerprint: str
    member_id: str
    target_sample_ids: tuple[str, ...]
    library_revision: str
    locator_index_revision: str
    evidence_fingerprints: tuple[str, ...]
    holdout_partition_digest: str
    model_pin: dict[str, str]
    existing_reference_fingerprints: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-safe detached snapshot."""
        return {
            **asdict(self),
            "target_sample_ids": list(self.target_sample_ids),
            "evidence_fingerprints": list(self.evidence_fingerprints),
            "model_pin": dict(self.model_pin),
            "existing_reference_fingerprints": list(
                self.existing_reference_fingerprints
            ),
        }


def _json_bytes(value: Any, *, pretty: bool = False) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        indent=2 if pretty else None,
        separators=None if pretty else (",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_json_bytes(value)).hexdigest()


def _sha_bytes(value: bytes | None) -> str:
    return hashlib.sha256(value or b"").hexdigest()


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ReferenceLifecycleError("managed voice data has duplicate keys")
        result[key] = value
    return result


def _read_json(path: Path, limit: int, default: Any) -> Any:
    raw = read_bounded(path, limit)
    if raw is None:
        return copy.deepcopy(default)
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise ReferenceLifecycleError("managed voice data is unreadable") from exc


def _library_bytes(data: dict) -> bytes:
    raw = _json_bytes(data, pretty=True)
    if len(raw) > 16 * 1024 * 1024:
        raise ReferenceLifecycleError("speaker library exceeds its supported size")
    return raw


def _voice_data(root: Path) -> dict:
    value = _read_json(
        root / "voice_references.json",
        16 * 1024 * 1024,
        {"names": {}, "references": {}},
    )
    allowed = {"names", "references", "colors", "removed", "prefs", "revision"}
    if (
        not isinstance(value, dict)
        or set(value) - allowed
        or not isinstance(value.get("names"), dict)
        or not isinstance(value.get("references"), dict)
        or any(
            key in value and not isinstance(value[key], dict)
            for key in ("colors", "removed", "prefs")
        )
        or ("revision" in value and type(value["revision"]) is not int)
    ):
        raise ReferenceLifecycleError("voice-reference store format is unsupported")
    return value


def _identity_data(root: Path) -> dict | None:
    path = root / "speaker_identities.json"
    raw = read_bounded(path, 4 * 1024 * 1024)
    if raw is None:
        return None
    store = SpeakerIdentityStore(root)
    if store.path != path:
        raise ReferenceLifecycleError("identity store path changed")
    value = _read_json(path, 4 * 1024 * 1024, {})
    if not isinstance(value, dict) or not isinstance(value.get("people"), dict):
        raise ReferenceLifecycleError("identity store format is unsupported")
    return value


def _person(person_id: str, row: dict) -> Person:
    try:
        person = Person.from_dict(row)
    except (ValueError, TypeError, KeyError) as exc:
        raise ReferenceLifecycleError("person metadata is unsupported") from exc
    if person.person_id != person_id:
        raise ReferenceLifecycleError("person key does not match its identity")
    return person


def _managed_reference_id(
    person_id: str,
    source: str,
    member_id: str,
    evidence_id: str,
) -> str:
    return str(
        uuid5(
            NAMESPACE_URL,
            f"scarecrow:managed-reference:{person_id}:{source}:{member_id}:{evidence_id}",
        )
    )


def _index_key(source: str, member_id: str, sample_id: str) -> str:
    """Address provenance by stable source-member/sample identity, not owner."""
    if source not in {"known_speakers", "voice_references"}:
        raise ReferenceLifecycleError("private reference source is invalid")
    validate_bounded_text(member_id, "member_id")
    validate_bounded_text(sample_id, "sample_id")
    return _digest({"source": source, "member_id": member_id, "sample_id": sample_id})


def _locator(value: object) -> dict:
    if not isinstance(value, dict) or set(value) - _LOCATOR_KEYS:
        raise ReferenceLifecycleError("exact source locator has an unsupported shape")
    if not set(value) >= _LOCATOR_REQUIRED:
        raise ReferenceLifecycleError("exact source locator is incomplete")
    for key in (
        "recording_id",
        "entry_id",
        "library_person_id",
        "segment_id",
        "audio_asset_id",
        "speaker_label",
    ):
        item = value.get(key)
        if not isinstance(item, str) or not 0 < len(item.encode("utf-8")) <= _MAX_TEXT:
            raise ReferenceLifecycleError("exact source locator has invalid identity")
    corrected_from = value.get("speaker_corrected_from")
    if corrected_from is not None and (
        not isinstance(corrected_from, str)
        or not 0 < len(corrected_from.encode("utf-8")) <= _MAX_TEXT
    ):
        raise ReferenceLifecycleError(
            "exact source locator has invalid correction binding"
        )
    for key in (
        "source_digest",
        "projection_digest",
        "turn_audio_map_digest",
        "evidence_digest",
        "source_audio_sha256",
        "stored_asset_sha256",
        "pcm_sha256",
    ):
        if not isinstance(value.get(key), str) or not _SHA256.fullmatch(value[key]):
            raise ReferenceLifecycleError("exact source locator has invalid digest")
    for key in (
        "document_revision",
        "start_frame",
        "end_frame",
        "sample_rate",
    ):
        if type(value.get(key)) is not int or value[key] < 0:
            raise ReferenceLifecycleError("exact source locator has invalid range")
    if value["end_frame"] <= value["start_frame"] or value["sample_rate"] <= 0:
        raise ReferenceLifecycleError("exact source locator has an empty range")
    if value.get("human_confirmed") is not True:
        raise ReferenceLifecycleError("exact source locator is not human confirmed")
    if type(value.get("remember")) is not bool or value["remember"] is not True:
        raise ReferenceLifecycleError(
            "exact source locator was not explicitly remembered"
        )
    if value.get("source_kind") != "exact":
        raise ReferenceLifecycleError("source locator is not exact")
    if value.get("overlap_status") != "no_overlap":
        raise ReferenceLifecycleError("exact source locator has overlap")
    for key in ("source_audio_identity", "stored_asset_identity"):
        item = value.get(key)
        if (
            not isinstance(item, list)
            or len(item) != 5
            or any(type(part) is not int or part < 0 for part in item)
        ):
            raise ReferenceLifecycleError(
                "exact source locator has invalid asset identity"
            )
    if type(value.get("channels")) is not int or value["channels"] not in (1, 2):
        raise ReferenceLifecycleError("exact source locator has invalid channel count")
    if value.get("precision") not in {"exact", "stt_chunk"}:
        raise ReferenceLifecycleError("exact source locator has unsupported precision")
    if (
        value.get("source") not in {"mic", "sys"}
        or value.get("channel") != value["source"]
    ):
        raise ReferenceLifecycleError("exact source locator has invalid source channel")
    for key in ("channel", "source"):
        if key in value and (
            not isinstance(value[key], str)
            or not 0 < len(value[key].encode("utf-8")) <= _MAX_TEXT
        ):
            raise ReferenceLifecycleError("exact source locator has invalid channel")
    for key in ("speaker_label", "speaker_corrected_from"):
        if key in value and (
            not isinstance(value[key], str)
            or not 0 < len(value[key].encode("utf-8")) <= _MAX_TEXT
        ):
            raise ReferenceLifecycleError(
                "exact source locator has invalid speaker binding"
            )
    if "stored_asset_sha256" in value and not _SHA256.fullmatch(
        str(value["stored_asset_sha256"])
    ):
        raise ReferenceLifecycleError(
            "exact source locator has invalid stored asset digest"
        )
    if len(_json_bytes(value)) > 8192:
        raise ReferenceLifecycleError("exact source locator exceeds its size bound")
    base = {key: item for key, item in value.items() if key != "evidence_digest"}
    if compute_entry_digest(base) != value["evidence_digest"]:
        raise ReferenceLifecycleError("exact source locator digest mismatch")
    result = copy.deepcopy(value)
    result["source_kind"] = "exact"
    return result


def _sample_duration(sample: dict) -> float | None:
    meta = sample.get("meta")
    if not isinstance(meta, dict):
        return None
    value = meta.get("duration_s")
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    ):
        return float(value)
    return None


def _validate_model_pin(value: object) -> dict:
    if not isinstance(value, dict) or set(value) != _MODEL_PIN_KEYS:
        raise ReferenceLifecycleError("enrollment model pin fields are invalid")
    if (
        value["model_id"] != EMBEDDING_MODEL_ID
        or type(value["dimension"]) is not int
        or value["dimension"] != EMBEDDING_DIM
        or value["normalization"] != "l2_at_score.v1"
        or value["extraction_kind"] != "exact_excerpt"
        or not isinstance(value["config_digest"], str)
        or not _SHA256.fullmatch(value["config_digest"])
        or not all(
            isinstance(value[key], str) and 0 < len(value[key]) <= _MAX_TEXT
            for key in (
                "checkpoint_revision",
                "preprocessing_revision",
                "scoring_revision",
            )
        )
    ):
        raise ReferenceLifecycleError("enrollment model pin is incomplete")
    return copy.deepcopy(value)


def make_enrollment_guard(
    person_id: str,
    target: dict,
    evidence: list[dict] | tuple[dict, ...],
    positive_partition: object,
    model_pin: dict[str, str],
) -> EnrollmentGuard:
    """Build the immutable target/evidence guard used by enrollment preview."""
    fingerprints = []
    for item in evidence:
        if isinstance(item, dict):
            fingerprints.append(_digest(item))
        elif isinstance(item, str) and _SHA256.fullmatch(item):
            fingerprints.append(item)
        else:
            raise ReferenceLifecycleError("enrollment evidence fingerprint is invalid")
    return EnrollmentGuard(
        person_id=validate_bounded_text(person_id, "person_id"),
        identity_revision=target["identity_revision"],
        membership_fingerprint=target["membership_fingerprint"],
        member_id=target["member_id"],
        target_sample_ids=tuple(target["target_sample_ids"]),
        library_revision=target["library_revision"],
        locator_index_revision=target["locator_index_revision"],
        evidence_fingerprints=tuple(sorted(fingerprints)),
        holdout_partition_digest=_digest(positive_partition),
        model_pin=copy.deepcopy(model_pin),
        existing_reference_fingerprints=tuple(
            sorted(target.get("existing_reference_fingerprints", []))
        ),
    )
