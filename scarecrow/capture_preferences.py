"""Revision-checked capture intent; no audio or model imports."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path

GAIN_PRESETS = {"low": 0.5, "normal": 1.0, "high": 2.0}
SELF_BUNDLE_IDS = frozenset({"com.zerodelta.scarecrow.mac"})
MAX_PREFERENCES_BYTES = 64 * 1024


@dataclass(frozen=True, slots=True)
class CapturePreferences:
    """Saved bundle identities are independent of transient process IDs."""

    schema_version: int = 1
    revision: int = 0
    routing_mode: str = "all"
    include_bundle_ids: tuple[str, ...] = ()
    exclude_bundle_ids: tuple[str, ...] = ()
    mic_gain: str = "normal"
    sys_gain: str = "normal"

    def to_dict(self) -> dict[str, object]:
        result = asdict(self)
        result["include_bundle_ids"] = list(self.include_bundle_ids)
        result["exclude_bundle_ids"] = list(self.exclude_bundle_ids)
        return result


def validate_preferences(
    values: Mapping[str, object], *, self_bundle_ids=SELF_BUNDLE_IDS
) -> CapturePreferences:
    """Reject unknown schema, malformed values and self-selection."""
    fields = CapturePreferences.__dataclass_fields__
    if set(values) != set(fields):
        raise ValueError("invalid capture preferences fields")
    if type(values["schema_version"]) is not int or values["schema_version"] != 1:
        raise ValueError("unsupported capture preferences schema")
    if type(values["revision"]) is not int or values["revision"] < 0:
        raise ValueError("invalid preferences revision")
    if values["routing_mode"] not in ("all", "include", "exclude"):
        raise ValueError("routing_mode must be all, include, or exclude")
    for field in ("mic_gain", "sys_gain"):
        if values[field] not in tuple(GAIN_PRESETS):
            raise ValueError("gain preset must be low, normal, or high")
    normalized = dict(values)
    for field in ("include_bundle_ids", "exclude_bundle_ids"):
        raw = values[field]
        if not isinstance(raw, (list, tuple)) or len(raw) > 256:
            raise ValueError("bundle selections must be bounded lists")
        for identity in raw:
            if (
                not isinstance(identity, str)
                or not identity
                or len(identity) > 255
                or identity.strip() != identity
                or any(char.isspace() or ord(char) < 32 for char in identity)
            ):
                raise ValueError("invalid bundle identity")
            if identity in self_bundle_ids:
                raise ValueError("self identity cannot be selected")
        normalized[field] = tuple(sorted(set(raw)))
    return CapturePreferences(**normalized)


class CapturePreferencesStore:
    """Atomic owner-only storage, preserving unreadable/corrupt bytes in place.

    Reads never create a directory. Failed loads block writes until the owner
    recovers the original file. Cross-instance updates lock then re-read the
    disk revision, so a stale caller cannot replace newer intent.
    """

    def __init__(self, path: Path | str | None = None, *, self_bundle_ids=()) -> None:
        self.path = (
            Path(path)
            if path is not None
            else (
                Path(__file__).resolve().parents[1] / ".state/capture-preferences.json"
            )
        )
        self.self_bundle_ids = SELF_BUNDLE_IDS | frozenset(self_bundle_ids)
        self._lock = threading.RLock()

    def snapshot(self) -> CapturePreferences:
        """Read current intent or raise a visible unavailable error."""
        with self._lock:
            try:
                with self.path.open("rb") as stream:
                    raw = stream.read(MAX_PREFERENCES_BYTES + 1)
            except FileNotFoundError:
                return CapturePreferences()
            except OSError as exc:
                raise RuntimeError("capture preferences load unavailable") from exc
            try:
                if len(raw) > MAX_PREFERENCES_BYTES:
                    raise ValueError("capture preferences exceed capacity")
                values = json.loads(raw)
                if not isinstance(values, dict):
                    raise ValueError("capture preferences must be an object")
                return validate_preferences(
                    values, self_bundle_ids=self.self_bundle_ids
                )
            except (ValueError, TypeError, UnicodeError) as exc:
                raise RuntimeError(
                    "capture preferences corrupt; original preserved"
                ) from exc

    def update(
        self, changes: Mapping[str, object], expected_revision: int
    ) -> CapturePreferences:
        """Persist validated desired state only after a revision comparison."""
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError("expected_revision must be a nonnegative integer")
        if not isinstance(changes, Mapping) or not changes:
            raise ValueError("preferences changes must be a nonempty object")
        allowed = set(CapturePreferences.__dataclass_fields__) - {
            "revision",
            "schema_version",
        }
        if set(changes) - allowed:
            raise ValueError("unknown capture preference")
        with self._lock:
            # Validate before creating any filesystem state, including on corrupt loads.
            current = self.snapshot()
            if current.revision != expected_revision:
                raise RuntimeError("stale capture preferences revision")
            desired = validate_preferences(
                {**current.to_dict(), **changes}, self_bundle_ids=self.self_bundle_ids
            )
            self._encode_update(desired, current)
            temporary = None
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                os.chmod(self.path.parent, 0o700)
                lock_fd = os.open(
                    self.path.with_suffix(".lock"),
                    os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
                    0o600,
                )
                with os.fdopen(lock_fd, "w") as lock_file:
                    os.fchmod(lock_file.fileno(), 0o600)
                    try:
                        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except OSError as exc:
                        if exc.errno in (errno.EACCES, errno.EAGAIN):
                            raise RuntimeError("capture preferences busy") from exc
                        raise
                    current = self.snapshot()
                    if current.revision != expected_revision:
                        raise RuntimeError("stale capture preferences revision")
                    desired = validate_preferences(
                        {**current.to_dict(), **changes},
                        self_bundle_ids=self.self_bundle_ids,
                    )
                    if desired == current:
                        return current
                    desired, data = self._encode_update(desired, current)
                    fd, temporary = tempfile.mkstemp(
                        dir=self.path.parent, prefix=".capture-preferences-"
                    )
                    with os.fdopen(fd, "wb") as stream:
                        os.fchmod(stream.fileno(), 0o600)
                        stream.write(data)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temporary, self.path)
                    temporary = None
                    # Replacement is visible even if this durability fence fails.
                    directory_fd = os.open(
                        self.path.parent, os.O_RDONLY | os.O_DIRECTORY
                    )
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
                    return desired
            except OSError as exc:
                raise RuntimeError("capture preferences write unavailable") from exc
            finally:
                if temporary is not None:
                    Path(temporary).unlink(missing_ok=True)

    @staticmethod
    def _encode_update(desired, current) -> tuple[CapturePreferences, bytes]:
        """Budget the complete revision-bumped document before filesystem writes."""
        if desired != current:
            desired = replace(desired, revision=current.revision + 1)
        data = json.dumps(desired.to_dict(), sort_keys=True).encode() + b"\n"
        if len(data) > MAX_PREFERENCES_BYTES:
            raise ValueError("capture preferences exceed capacity")
        return desired, data
