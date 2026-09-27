"""Package/asset/event-stream content validation for NativeImportStore."""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path

from .models import (
    NativeImportContentError,
    PhonePackage,
    _canonical_event_json,
    _canonical_json,
    _known_event_kind,
    _sha256,
    _validate_event_metadata,
)


class _ValidationMixin:
    """Package/asset/event-stream content validation for NativeImportStore."""

    def _validate_identity(self, package: PhonePackage) -> None:
        if not self._SAFE_ID.fullmatch(package.session_id):
            raise NativeImportContentError("unsafe phone session identity")
        if not re.fullmatch(r"[0-9a-f]{64}", package.manifest_digest):
            raise NativeImportContentError("invalid manifest digest")
        if package.events_path is None != (package.events_sha256 is None):
            raise NativeImportContentError(
                "events path and digest must appear together"
            )
        if package.events_path is None != (package.events_bytes is None):
            raise NativeImportContentError(
                "events path and byte count must appear together"
            )

    @staticmethod
    def _copy_and_verify(source: Path, target: Path, digest: str, size: int) -> None:
        if size <= 0 or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise NativeImportContentError("asset identity is invalid")
        with source.open("rb") as src, target.open("wb") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
            dst.flush()
            os.fsync(dst.fileno())
        actual_size = target.stat().st_size
        actual_digest = _sha256(target)
        if actual_size != size or actual_digest != digest:
            raise NativeImportContentError("staged asset does not match its manifest")

    @staticmethod
    def _validate_jsonl(path: Path) -> list[dict[str, object]]:
        """Validate canonical source bytes without re-encoding them."""
        events: list[dict[str, object]] = []
        annotation_rows: dict[str, bytes] = {}
        with path.open(encoding="utf-8") as handle:
            for number, line in enumerate(handle, start=1):
                try:
                    value = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise NativeImportContentError(
                        f"events line {number} is not JSON"
                    ) from exc
                if not isinstance(value, dict):
                    raise NativeImportContentError(
                        f"events line {number} is not an object"
                    )
                kind = _known_event_kind(value.get("kind", value.get("type")))
                # An unknown future kind is syntactically durable input.  Keep
                # it in the immutable transcript but do not project or count it.
                if kind is not None:
                    _validate_event_metadata(value, number)
                canonical = _canonical_event_json(value)
                # Legacy Python rows used ASCII escaping. They remain valid
                # imports while new event rows use raw UTF-8 like Swift.
                legacy_canonical = _canonical_json(value)
                actual = line.rstrip("\n").encode("utf-8")
                if actual not in {canonical, legacy_canonical}:
                    raise NativeImportContentError(
                        f"events line {number} is not canonical JSON"
                    )
                if kind in {"note", "context", "task"}:
                    metadata = value.get("metadata")
                    source = (
                        metadata.get("annotation_source_id")
                        if isinstance(metadata, dict)
                        else None
                    )
                    identity = source if isinstance(source, str) else value.get("id")
                    if (
                        not isinstance(identity, str)
                        or not identity.strip()
                        or len(identity.strip()) > 128
                    ):
                        raise NativeImportContentError(
                            f"events line {number} has invalid annotation source ID"
                        )
                    stable_id = identity.strip()
                    text = value.get("text")
                    if not isinstance(text, str) or not text.strip():
                        raise NativeImportContentError(
                            f"events line {number} has invalid annotation text"
                        )
                    tag = value.get("tag")
                    expected_tag = {
                        "note": "NOTE",
                        "context": "CONTEXT",
                        "task": "TASK",
                    }[kind]
                    if tag is not None and tag != expected_tag:
                        raise NativeImportContentError(
                            f"events line {number} has invalid annotation tag"
                        )
                    prior = annotation_rows.get(stable_id)
                    if prior is not None:
                        if prior != actual:
                            raise NativeImportContentError(
                                f"events line {number} conflicts with annotation "
                                f"{stable_id}"
                            )
                        continue
                    annotation_rows[stable_id] = actual
                events.append(value)
        return events
