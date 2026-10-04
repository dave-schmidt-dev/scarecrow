"""Explicit, flock-guarded synthetic migration and guarded byte restoration.

No automatic cutover: old unaware writers are not coordinated by this flock.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .identities import (
    COMPATIBILITY_FIELDS,
    legacy_reference,
    qualified,
    stable_id,
)
from .primitives import _library_lock


@dataclass(frozen=True)
class MigrationReceipt:
    """Recovery locations and exact publication guard, not phase acceptance."""

    backup_path: Path
    source_sha256: str
    published_sha256: str


def digest(raw: bytes) -> str:
    """Hash exact disk bytes for backup and compare-before-publication guards."""
    return hashlib.sha256(raw).hexdigest()


def serialize(data: dict) -> bytes:
    """Canonical synthetic publication bytes, without non-finite JSON values."""
    return json.dumps(data, indent=2, allow_nan=False).encode("utf-8")


def migrate_data(data: dict, raw: bytes) -> dict:
    """Transform supported v1 without normalizing vectors or inventing provenance."""
    from .persistence import _unique_object, validate_library_data

    validate_library_data(data)
    if json.loads(raw, object_pairs_hook=_unique_object) != data:
        raise ValueError("migration source bytes/data differ")
    if data["version"] != 1:
        raise ValueError("migration requires schema 1")
    speakers = {}
    identities = {}
    references = {}
    for name, samples in data["speakers"].items():
        key = stable_id("identity", digest(raw) + ":" + name)
        identities[key] = {
            "identity_id": key,
            "name": name,
            "color": None,
            "name_history": [name],
        }
        speakers[key] = copy.deepcopy(samples)
        for sample in samples:
            reference = legacy_reference(key, sample)
            references[reference["reference_id"]] = reference
    return {
        "version": 2,
        "embedding_model": data["embedding_model"],
        "thresholds": copy.deepcopy(data["thresholds"]),
        "speakers": speakers,
        "identities": identities,
        "references": references,
        "migration": {
            "source_sha256": digest(raw),
            "source_bytes_base64": base64.b64encode(raw).decode("ascii"),
        },
    }


def validate_v2(data: dict) -> None:
    """Validate the entire generation, including links and frozen raw evidence."""
    from .persistence import _finite_number, validate_library_data

    def require(condition, message):
        if not condition:
            raise ValueError(message)

    def text(value):
        return isinstance(value, str) and 0 < len(value) <= 4096

    require(
        set(data)
        == {
            "version",
            "embedding_model",
            "thresholds",
            "speakers",
            "identities",
            "references",
            "migration",
        },
        "unsupported schema-2 fields",
    )
    # Reuse the exact supported-v1 numerical and metadata validation contract.
    legacy = {
        key: data[key]
        for key in (
            "version",
            "embedding_model",
            "thresholds",
            "speakers",
        )
    }
    legacy["version"] = 1
    validate_library_data(legacy)
    identities, references = data["identities"], data["references"]
    require(
        isinstance(identities, dict) and set(identities) == set(data["speakers"]),
        "invalid identity links",
    )
    for key, identity in identities.items():
        require(
            isinstance(identity, dict)
            and set(identity)
            == {
                "identity_id",
                "name",
                "color",
                "name_history",
            },
            "invalid identity",
        )
        require(
            identity["identity_id"] == key and text(key) and text(identity["name"]),
            "invalid identity ID/name",
        )
        require(identity["color"] is None or text(identity["color"]), "invalid color")
        history = identity["name_history"]
        require(
            isinstance(history, list)
            and 0 < len(history) <= 10000
            and all(text(n) for n in history)
            and history[-1] == identity["name"],
            "invalid name history",
        )
    require(
        isinstance(references, dict) and len(references) <= 50000, "invalid references"
    )
    links = set()
    for rid, ref in references.items():
        require(
            isinstance(ref, dict)
            and set(ref)
            == {
                "reference_id",
                "identity_id",
                "sample_id",
                "compatibility",
                "config_binding",
                "provenance",
                "status",
                "thresholds",
                "raw_evidence",
            },
            "invalid reference",
        )
        require(text(rid) and ref["reference_id"] == rid, "invalid reference ID")
        key, sid = ref["identity_id"], ref["sample_id"]
        require(text(key) and text(sid) and key in identities, "invalid reference link")
        require(
            rid == stable_id("reference", key + ":" + sid),
            "reference ID must retain its immutable sample link",
        )
        link = (key, sid)
        require(link not in links, "duplicate reference link")
        links.add(link)
        sample = next((s for s in data["speakers"][key] if s["sample_id"] == sid), None)
        require(
            sample is not None and serialize(ref["raw_evidence"]) == serialize(sample),
            "invalid frozen reference evidence",
        )
        compat = ref["compatibility"]
        require(
            isinstance(compat, dict) and set(compat) == set(COMPATIBILITY_FIELDS),
            "invalid compatibility tuple",
        )
        for field, value in compat.items():
            require(
                value is None
                or (
                    type(value) is int and value == 256
                    if field == "dimension"
                    else text(value)
                ),
                "invalid compatibility field",
            )
        require(
            compat["model_id"] == sample["meta"]["embedding_model"]
            and compat["dimension"] == len(sample["embedding"]),
            "reference embedding compatibility mismatch",
        )
        require(
            ref["status"] in {"legacy_ineligible", "pending", "qualified"},
            "invalid reference status",
        )
        for field in ("config_binding", "provenance"):
            require(
                ref[field] is None or isinstance(ref[field], dict),
                "invalid binding/provenance",
            )
        thresholds = ref["thresholds"]
        require(
            thresholds is None
            or (
                isinstance(thresholds, list)
                and len(thresholds) == 2
                and all(_finite_number(t) for t in thresholds)
                and 0 <= thresholds[1] <= thresholds[0] <= 1
            ),
            "invalid reference thresholds",
        )
        require(
            ref["status"] != "qualified" or qualified(ref),
            "unqualified automatic reference",
        )
        require(
            compat["extraction_kind"] != "legacy_centroid" or thresholds is None,
            "legacy centroid cannot inherit thresholds",
        )
    expected = {
        (key, s["sample_id"])
        for key, samples in data["speakers"].items()
        for s in samples
    }
    require(links == expected, "missing reference links")
    migration = data["migration"]
    require(
        isinstance(migration, dict)
        and set(migration)
        == {
            "source_sha256",
            "source_bytes_base64",
        },
        "invalid migration evidence",
    )
    try:
        raw = base64.b64decode(migration["source_bytes_base64"], validate=True)
        require(digest(raw) == migration["source_sha256"], "migration evidence hash")
        source = json.loads(raw)
        require(
            isinstance(source, dict) and source.get("version") == 1,
            "invalid migration source",
        )
        validate_library_data(source)
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid migration evidence") from exc


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_publish(
    path: Path,
    raw: bytes,
    expected: bytes,
    *,
    publication_hook: Callable[[str], None] | None = None,
) -> None:
    """Publish durable bytes with a final supported-target and exact-byte guard.

    Caller holds the sibling flock. Test hooks model a process stopping before
    or after replace; either outcome leaves a complete readable generation.
    """
    from .persistence import (
        MAX_LIBRARY_BYTES,
        LibraryUnavailableError,
        read_library_data,
    )

    if len(raw) > MAX_LIBRARY_BYTES:
        raise ValueError("library exceeds supported size")
    fd, temporary = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=path.parent
    )
    tmp_path = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        read_library_data(path)
        if path.read_bytes() != expected:
            raise LibraryUnavailableError("library changed before publication")
        if publication_hook:
            publication_hook("before_publication")
        os.replace(tmp_path, path)
        _sync_directory(path.parent)
        if publication_hook:
            publication_hook("after_publication")
    finally:
        tmp_path.unlink(missing_ok=True)


def retain_backup(path: Path, raw: bytes) -> Path:
    """Retain an exclusive content-addressed backup, refusing corrupt collisions."""
    backup = path.with_name(path.name + "." + digest(raw) + ".backup")
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".backup.", dir=path.parent)
    tmp_path = Path(temporary)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(tmp_path, backup)
        except FileExistsError:
            if backup.read_bytes() != raw:
                raise ValueError("backup collision or corruption") from None
        _sync_directory(path.parent)
    finally:
        tmp_path.unlink(missing_ok=True)
    return backup


def migrate_library(
    path: Path,
    *,
    publication_hook: Callable[[str], None] | None = None,
) -> MigrationReceipt:
    """Explicit v1-to-v2 migration; restart reuses the original evidence/backup."""
    from .persistence import (
        LibraryUnavailableError,
        read_library_data,
        validate_library_data,
    )

    with _library_lock(path):
        data = read_library_data(path)
        if data is None:
            raise LibraryUnavailableError("migration requires an existing v1 library")
        raw = path.read_bytes()
        if data["version"] == 2:
            prior = base64.b64decode(data["migration"]["source_bytes_base64"])
            backup = retain_backup(path, prior)
            return MigrationReceipt(backup, digest(prior), digest(raw))
        candidate = migrate_data(data, raw)
        validate_library_data(candidate)
        published = serialize(candidate)
        backup = retain_backup(path, raw)
        atomic_publish(path, published, raw, publication_hook=publication_hook)
        return MigrationReceipt(backup, digest(raw), digest(published))


def rollback_library(
    path: Path,
    backup_path: Path,
    *,
    expected_current_sha256: str | None = None,
    allow_later_confirmations: bool = False,
    publication_hook: Callable[[str], None] | None = None,
) -> Path:
    """Restore supported prior bytes, refusing later writes without guarded authority.

    Default rollback accepts only the pristine deterministic migration of this
    exact v1 backup. Explicit restoration of later confirmations (or either
    schema generation) requires both an expected current byte hash and authority.
    Current bytes are themselves retained as a recoverable backup first.
    """
    from .persistence import LibraryUnavailableError, read_library_data

    with _library_lock(path):
        current = read_library_data(path)
        prior = read_library_data(backup_path)
        if current is None or prior is None:
            raise LibraryUnavailableError(
                "restoration requires existing supported data"
            )
        raw, restored = path.read_bytes(), backup_path.read_bytes()
        if backup_path.name != path.name + "." + digest(restored) + ".backup":
            raise ValueError("backup hash/name guard failed")
        pristine = (
            current["version"] == 2
            and prior["version"] == 1
            and digest(raw) == digest(serialize(migrate_data(prior, restored)))
        )
        if (
            expected_current_sha256 is not None
            and digest(raw) != expected_current_sha256
        ):
            raise ValueError("restoration current hash guard failed")
        if not pristine and not (
            allow_later_confirmations and expected_current_sha256 == digest(raw)
        ):
            raise ValueError("restoration would overwrite later confirmations")
        recovery = retain_backup(path, raw)
        atomic_publish(path, restored, raw, publication_hook=publication_hook)
        return recovery
