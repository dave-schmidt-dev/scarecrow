"""SpeakerLibrary disk load/save/commit."""

from __future__ import annotations

import contextlib
import copy
import json
from pathlib import Path
from typing import TYPE_CHECKING

from scarecrow.atomic_io import atomic_write_bytes
from scarecrow.config import config

from .primitives import (
    DEFAULT_T_HIGH,
    DEFAULT_T_LOW,
    EMBEDDING_DIM,
    EMBEDDING_MODEL_ID,
    MAX_STORED_SAMPLES_PER_PERSON,
    SCHEMA_VERSION,
    log,
)

if TYPE_CHECKING:
    from .core import SpeakerLibrary


MAX_LIBRARY_BYTES = 16 * 1024 * 1024


class LibraryUnavailableError(OSError):
    """Existing library is unsupported or corrupt; writes are forbidden."""


def _finite_number(value: object) -> bool:
    """Accept finite JSON numbers, excluding booleans."""
    import math

    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and abs(value) <= 1e308
        and math.isfinite(value)
    )


def validate_library_data(data: object) -> None:
    """Validate the supported v1 shape without healing or dropping fields.

    Bounds limit file size, identities, sample counts and embedding dimensions.
    Unknown fields are rejected so no unsupported overlay can be rewritten.
    """

    def require(condition: bool, reason: str) -> None:
        if not condition:
            raise ValueError(reason)

    def text(value: object) -> bool:
        return isinstance(value, str) and 0 < len(value) <= 4096

    if not isinstance(data, dict):
        raise ValueError("root must be an object")
    if type(data.get("version")) is int and data["version"] == 2:
        from .migration import validate_v2

        validate_v2(data)
        return
    require(
        set(data) == {"version", "embedding_model", "thresholds", "speakers"},
        "unsupported root fields",
    )
    require(
        type(data["version"]) is int and data["version"] == SCHEMA_VERSION,
        "unsupported schema version",
    )
    require(text(data["embedding_model"]), "invalid embedding model")
    thresholds = data["thresholds"]
    require(
        isinstance(thresholds, dict) and set(thresholds) == {"T_high", "T_low"},
        "invalid thresholds",
    )
    require(
        all(_finite_number(v) for v in thresholds.values()),
        "invalid or non-finite thresholds",
    )
    speakers = data["speakers"]
    require(isinstance(speakers, dict) and len(speakers) <= 10000, "invalid speakers")
    for name, samples in speakers.items():
        require(text(name), "invalid speaker name")
        require(
            isinstance(samples, list) and len(samples) <= MAX_STORED_SAMPLES_PER_PERSON,
            "invalid sample collection",
        )
        ids = set()
        for sample in samples:
            require(
                isinstance(sample, dict)
                and set(sample) == {"sample_id", "embedding", "meta"},
                "invalid sample",
            )
            sid = sample["sample_id"]
            require(
                text(sid) and sid not in ids, "invalid or duplicate sample identity"
            )
            ids.add(sid)
            embedding = sample["embedding"]
            require(
                isinstance(embedding, list)
                and len(embedding) == EMBEDDING_DIM
                and all(_finite_number(v) for v in embedding),
                "invalid embedding",
            )
            meta = sample["meta"]
            require(
                isinstance(meta, dict)
                and set(meta)
                == {
                    "session",
                    "date",
                    "duration_s",
                    "similarity_at_admission",
                    "embedding_model",
                },
                "invalid sample metadata",
            )
            require(
                all(text(meta[k]) for k in ("session", "date", "embedding_model")),
                "invalid metadata strings",
            )
            require(
                _finite_number(meta["duration_s"]) and meta["duration_s"] >= 0,
                "invalid duration",
            )
            similarity = meta["similarity_at_admission"]
            require(
                similarity is None or _finite_number(similarity), "invalid similarity"
            )


def read_library_data(path: Path) -> dict | None:
    """Read and validate existing data; only an absent path denotes a new library."""
    try:
        with path.open("rb") as fh:
            raw = fh.read(MAX_LIBRARY_BYTES + 1)
    except FileNotFoundError:
        # A dangling symlink is existing, unavailable data, not a new path.
        if not path.is_symlink():
            return None
        raise LibraryUnavailableError(f"{path}: dangling library symlink") from None
    except OSError as exc:
        raise LibraryUnavailableError(f"{path}: unreadable library") from exc
    try:
        if len(raw) > MAX_LIBRARY_BYTES:
            raise ValueError("library exceeds supported size")
        data = json.loads(raw, object_pairs_hook=_unique_object)
        validate_library_data(data)
        return data
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise LibraryUnavailableError(f"{path}: {exc}") from exc


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    """Reject duplicate keys instead of silently discarding stored identities."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


class PersistenceMixin:
    """SpeakerLibrary disk load/save/commit."""

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    @classmethod
    def load(
        cls,
        path: Path,
        current_model: str = EMBEDDING_MODEL_ID,
    ) -> SpeakerLibrary:
        """Load (or create) a library from *path*.

        If *path* does not exist, returns an empty library using defaults.
        Stray ``.tmp`` files next to *path* are silently ignored.

        Args:
            path: Path to ``known_speakers.json``.
            current_model: Embedding model ID in use now.  Compared to the
                stored ``embedding_model``; mismatch sets
                :meth:`model_matches` to ``False``.

        Returns:
            Populated :class:`SpeakerLibrary` instance.
        """
        from scarecrow.voice_reference_lifecycle_storage import store_guard

        with store_guard(path.parent):
            return cls._load_unlocked(path, current_model=current_model)

    @classmethod
    def _load_unlocked(
        cls,
        path: Path,
        current_model: str = EMBEDDING_MODEL_ID,
    ) -> SpeakerLibrary:
        """Load only while the lifecycle coordinator already guards the read."""
        library = cls(
            path=path,
            embedding_model=current_model,
            t_high=DEFAULT_T_HIGH,
            t_low=DEFAULT_T_LOW,
            speakers={},
            model_matches=True,
        )
        library._current_model_id = current_model
        try:
            data = read_library_data(path)
        except LibraryUnavailableError as exc:
            library._unavailable_reason = str(exc)
            library._model_matches_flag = False
            log.warning("SpeakerLibrary unavailable/read-only: %s", exc)
            return library
        if data is None:
            return library
        library._schema_version = data["version"]
        library._loaded_data = copy.deepcopy(data)
        if data["version"] == 2:
            library._identities = data["identities"]
            library._references = data["references"]
            library._migration = data["migration"]
        library._embedding_model = data["embedding_model"]
        library._t_high = data["thresholds"]["T_high"]
        library._t_low = data["thresholds"]["T_low"]
        library._speakers = data["speakers"]
        library._model_matches_flag = data["embedding_model"] == current_model
        return library

    @classmethod
    def default_path(cls, recordings_dir: Path | None = None) -> Path:
        """Return the canonical library path for *recordings_dir*.

        Args:
            recordings_dir: Directory containing session recordings.
                Defaults to :data:`scarecrow.config.config.DEFAULT_RECORDINGS_DIR`.

        Returns:
            ``<recordings_dir>/known_speakers.json``.
        """
        base = (
            recordings_dir
            if recordings_dir is not None
            else config.DEFAULT_RECORDINGS_DIR
        )
        return base / "known_speakers.json"

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _validated_target(self) -> dict | None:
        """Validate disk state and retain an explicit unavailable state on refusal."""
        try:
            return read_library_data(self._path)
        except LibraryUnavailableError as exc:
            self._unavailable_reason = str(exc)
            self._model_matches_flag = False
            log.warning("SpeakerLibrary unavailable/read-only: %s", exc)
            raise

    def save(self) -> None:
        """Atomically write the library to disk (temp-file + rename).

        Raises:
            OSError: If the parent directory is not writable.
            ValueError: If any numeric value in the library (thresholds or
                embedding components) is NaN/Infinity -- INV-8: the library
                never persists non-finite numeric values. This is a
                last-resort guard; ``set_thresholds``/``admit`` should have
                already rejected such input before it reached here.
        """
        self.require_available()
        if getattr(self, "_save_lock_held", False):
            self._save_under_lock()
            return
        from .primitives import _library_lock

        with _library_lock(self._path):
            self._save_under_lock()

    def _save_under_lock(self) -> None:
        """Publish the selected schema while the caller holds the sibling flock."""
        if self._schema_version == 2:
            self._save_v2()
            return
        existing = self._validated_target()
        if existing is not None and existing["version"] != 1:
            raise LibraryUnavailableError("v1 writer cannot replace schema 2")
        if existing != self._loaded_data:
            raise LibraryUnavailableError("stale v1 snapshot; use commit")
        data: dict = {
            "version": SCHEMA_VERSION,
            "embedding_model": self._embedding_model,
            "thresholds": {"T_high": self._t_high, "T_low": self._t_low},
            "speakers": self._speakers,
        }
        validate_library_data(data)
        if existing == data:
            self._loaded_data = copy.deepcopy(data)
            return
        serialized = json.dumps(data, indent=2, allow_nan=False)
        if len(serialized.encode("utf-8")) > MAX_LIBRARY_BYTES:
            raise ValueError("library exceeds supported size")
        self._path.parent.mkdir(parents=True, exist_ok=True)

        @contextlib.contextmanager
        def recheck():
            # Recheck immediately before publication, including external replacements.
            target = self._validated_target()
            if target is not None and target["version"] != 1:
                raise LibraryUnavailableError("v1 writer cannot replace schema 2")
            yield

        # Voice-fingerprint data should never be group/world-readable, and this
        # is the one write site every caller (admit/evict/prune/rebuild/calibrate)
        # funnels through via commit(), so 0o600 applies regardless of caller.
        atomic_write_bytes(
            self._path, serialized.encode("utf-8"), mode=0o600, publish=recheck
        )
        self._loaded_data = copy.deepcopy(data)
        log.debug(
            "SpeakerLibrary: saved %d speaker(s) to %s", len(self._speakers), self._path
        )

    def _save_v2(self) -> None:
        """Publish v2 under flock with stale-snapshot and immutable-field guards."""
        from .migration import atomic_publish, serialize

        existing = self._validated_target()
        if existing is None or existing != self._loaded_data:
            raise LibraryUnavailableError("stale schema-2 snapshot; use commit")
        data = {
            "version": 2,
            "embedding_model": self._embedding_model,
            "thresholds": {"T_high": self._t_high, "T_low": self._t_low},
            "speakers": self._speakers,
            "identities": self._identities,
            "references": self._references,
            "migration": self._migration,
        }
        validate_library_data(data)
        if data["migration"] != existing["migration"]:
            raise ValueError("migration evidence is immutable")
        if not set(existing["identities"]) <= set(self._identities):
            raise ValueError("identity IDs cannot be removed or replaced")
        for key in set(existing["identities"]) & set(self._identities):
            old, new = existing["identities"][key], self._identities[key]
            history = old["name_history"]
            if new["name_history"][: len(history)] != history:
                raise ValueError("identity history is append-only")
        for rid in set(existing["references"]) & set(self._references):
            old, new = existing["references"][rid], self._references[rid]
            if any(
                new["compatibility"][field] != value
                for field, value in old["compatibility"].items()
                if value is not None
            ):
                raise ValueError("known compatibility fields are immutable")
            if serialize(new["raw_evidence"]) != serialize(old["raw_evidence"]):
                raise ValueError("reference numerical evidence is immutable")
            fields = ("identity_id", "sample_id", "raw_evidence")
            if (
                old["status"] != "legacy_ineligible"
                or old["config_binding"] is not None
            ):
                fields += (
                    "compatibility",
                    "config_binding",
                    "provenance",
                    "status",
                    "thresholds",
                )
            if any(new[field] != old[field] for field in fields):
                raise ValueError("reference identity/evidence/binding is immutable")
        if existing == data:
            return
        raw = self._path.read_bytes()
        if json.loads(raw, object_pairs_hook=_unique_object) != existing:
            raise LibraryUnavailableError("library changed before publication")
        atomic_publish(self._path, serialize(data), raw)
        self._loaded_data = copy.deepcopy(data)
