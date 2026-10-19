"""Contained immutable summary bundles; publication never selects a version."""

from __future__ import annotations

import ctypes
import fcntl
import json
import os
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from scarecrow.atomic_io import fsync_directory, full_fsync

from .requests import MAX_VALUE_BYTES, canonical, digest, safe_id

# Whole-bundle bound: 8 x the per-artifact limit, far below 64 x 8 MiB.
MAX_BUNDLE_BYTES = 64 * 1024 * 1024
# Only these artifacts are inspected after digest verification; others are
# hashed one at a time and dropped, never held for the whole bundle.
_RETAINED = frozenset({"summary.md", "input.json", "requests.json"})


@dataclass(frozen=True, slots=True)
class SummaryVersion:
    """A verified frozen manifest and summary, independent of live selection."""

    manifest_json: bytes
    summary_bytes: bytes

    def __post_init__(self):
        if (
            type(self.manifest_json) is not bytes
            or type(self.summary_bytes) is not bytes
        ):
            raise ValueError("immutable_bytes_required")

    @property
    def manifest(self) -> dict:
        return json.loads(self.manifest_json)

    @property
    def version_id(self) -> str:
        return self.manifest["version_id"]

    @property
    def summary(self) -> str:
        return self.summary_bytes.decode("utf-8")


def _root(session: Path, *, create: bool = False) -> Path:
    session = Path(session).resolve(strict=True)
    root = session / "summary_versions"
    if root.is_symlink():
        raise ValueError("symlink_bundle_root")
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
        fsync_directory(session)
    if root.exists() and (not root.is_dir() or root.resolve().parent != session):
        raise ValueError("invalid_bundle_root")
    return root


def _read_regular(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("invalid_artifact")
        raw = os.read(fd, MAX_VALUE_BYTES + 1)
        if len(raw) > MAX_VALUE_BYTES:
            raise ValueError("artifact_capacity")
        return raw
    finally:
        os.close(fd)


def _check_bundle_size(bundle: Path, names) -> None:
    """Reject invalid names and oversized bundles from metadata, before any read."""
    total = 0
    for name in names:
        # Stage A publishes flat bundles only. No path traversal or nested links.
        if Path(name).name != name or name in (".", "..", "manifest.json"):
            raise ValueError("invalid_artifact_path")
        info = os.lstat(bundle / name)
        # Links and non-regular entries are refused by ``_read_regular``.
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
        if total > MAX_BUNDLE_BYTES:
            raise ValueError("bundle_capacity")


def evidence_kind(records: list[dict]) -> str:
    """Distinguish exact model calls, owner invocations and nonmodel revisions."""
    if any(r["kind"] == "request" for r in records):
        return "request"
    return (
        "owner_request"
        if any(r["kind"] == "owner_request" for r in records)
        else "none"
    )


def read_summary_version(session: Path, version_id: str) -> SummaryVersion:
    """Verify contained regular bytes without inference, selection or vault sync."""
    root = _root(session)
    bundle = root / safe_id(version_id)
    if bundle.is_symlink() or not bundle.is_dir():
        raise ValueError("invalid_bundle")
    raw = _read_regular(bundle / "manifest.json")
    manifest = json.loads(raw)
    if (
        manifest.get("schema_version") != 1
        or manifest.get("version_id") != version_id
        or manifest.get("recording_id") != Path(session).name
    ):
        raise ValueError("invalid_manifest")
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict) or not 1 <= len(artifacts) <= 64:
        raise ValueError("invalid_artifacts")
    _check_bundle_size(bundle, artifacts)
    contents = {}
    total = 0
    for name, sha256 in artifacts.items():
        content = _read_regular(bundle / name)
        total += len(content)  # a file may grow after the metadata check
        if total > MAX_BUNDLE_BYTES:
            raise ValueError("bundle_capacity")
        if digest(content) != sha256:
            raise ValueError("artifact_drift")
        if name in _RETAINED:
            contents[name] = content
    if "summary.md" not in contents:
        raise ValueError("missing_summary")
    provenance = manifest.get("provenance", {})
    if provenance:
        admission = json.loads(contents["input.json"])
        records = json.loads(contents["requests.json"])
        expected = {
            "version_id": version_id,
            "input_digest": manifest["input_digest"],
            "summary_digest": digest(contents["summary.md"]),
            "events_digest": digest(canonical(admission["events"])),
            "settings_digest": digest(canonical(admission["job"])),
            "request_digest": admission.get("source_provenance", {}).get(
                "request_digest"
            )
            or digest(
                canonical(
                    [
                        record["digest"]
                        for record in records
                        if record["kind"] == evidence_kind(records)
                    ]
                )
            ),
        }
        if (
            provenance != expected
            or digest(contents["input.json"]) != manifest["binding_digest"]
            or admission["snapshot"]["input_digest"] != manifest["input_digest"]
        ):
            raise ValueError("provenance_drift")
        origin = admission.get("origin", "model")
        if manifest.get("origin", "model") != origin or manifest.get(
            "parent"
        ) != admission.get("parent"):
            raise ValueError("lineage_drift")
        if origin not in ("model", "targeted", "human", "export"):
            raise ValueError("invalid_origin")
        if manifest.get("evidence_kind", evidence_kind(records)) != evidence_kind(
            records
        ):
            raise ValueError("evidence_kind_drift")
        parent = admission.get("parent")
        if parent and parent["origin"] == "version":
            parent_bundle = root / safe_id(parent["version_id"])
            if parent_bundle.is_symlink():
                raise ValueError("parent_symlink")
            parent_manifest_raw = _read_regular(parent_bundle / "manifest.json")
            parent_summary_raw = _read_regular(parent_bundle / "summary.md")
            if (
                digest(parent_manifest_raw) != parent["manifest_digest"]
                or digest(parent_summary_raw) != parent["summary_digest"]
            ):
                raise ValueError("parent_drift")
            if origin == "export":
                parent_manifest = json.loads(parent_manifest_raw)
                parent_input = _read_regular(parent_bundle / "input.json")
                if (
                    admission.get("source_provenance") != parent_manifest["provenance"]
                    or digest(parent_input) != admission["export_input_digest"]
                    or any(
                        admission[k] != json.loads(parent_input)[k]
                        for k in ("snapshot", "events", "job")
                    )
                ):
                    raise ValueError("export_input_drift")
        if origin in ("human", "export"):
            if origin == "human" and admission["job"] is not None:
                raise ValueError("human_model_claim")
            if any(r["kind"] in ("request", "owner_request") for r in records):
                raise ValueError("nonmodel_call_claim")
            if not any(
                r["kind"] == origin + "_revision"
                and r.get("summary_digest") == expected["summary_digest"]
                and r.get("parent") == parent
                for r in records
            ):
                raise ValueError("missing_revision_evidence")
        else:
            from .requests import validate_call_evidence

            validate_call_evidence(
                records,
                job=admission["job"],
                context_budget=admission["context_budget"],
            )
        for name, receipt in manifest["derivatives"].items():
            if receipt["available"]:
                if receipt.get("sha256") != artifacts.get(name) or any(
                    receipt.get(k) != v for k, v in expected.items()
                ):
                    raise ValueError("derivative_provenance_drift")
            elif name in artifacts or "sha256" in receipt or "path" in receipt:
                raise ValueError("unavailable_artifact_claim")
    if _read_regular(bundle / "manifest.json") != raw:
        raise ValueError("manifest_drift")
    return SummaryVersion(raw, contents["summary.md"])


def list_summary_versions(session: Path) -> tuple[SummaryVersion, ...]:
    """List verified completed bundles; hidden staging directories stay hidden."""
    root = _root(session)
    if not root.exists():
        return ()
    return tuple(
        read_summary_version(session, path.name)
        for path in sorted(root.iterdir())
        if not path.name.startswith(".")
    )


def _write_exclusive(path: Path, raw: bytes) -> None:
    if len(raw) > MAX_VALUE_BYTES:
        raise ValueError("artifact_capacity")
    with path.open("xb") as handle:
        os.chmod(path, 0o600)
        handle.write(raw)
        handle.flush()
        full_fsync(handle.fileno())


def _rename_exclusive(source: Path, target: Path) -> None:
    """Publish atomically with the OS no-replace flag, including empty targets."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = rename(os.fsencode(source), os.fsencode(target), 4)
    elif sys.platform.startswith("linux"):
        rename = libc.renameat2
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        result = rename(-100, os.fsencode(source), -100, os.fsencode(target), 1)
    else:
        raise RuntimeError("exclusive_publication_unsupported")
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, "exclusive_publication_failed")


def publish_summary_version(
    session: Path,
    *,
    version_id: str,
    recording_id: str,
    input_digest: str,
    binding_digest: str,
    artifacts: dict[str, bytes],
    provenance: dict,
    derivatives: dict | None = None,
    publication_guard=None,
) -> SummaryVersion:
    """Stage/fsync a complete bundle, then publish exclusively under a root lock.

    A duplicate reconciles only identical complete manifests and verified bytes.
    A collision never replaces output. Selection is a separate store operation.
    """
    root = _root(session, create=True)
    safe_id(version_id)
    if recording_id != Path(session).name or "summary.md" not in artifacts:
        raise ValueError("invalid_publication")
    if not 1 <= len(artifacts) <= 64:
        raise ValueError("artifact_capacity")
    if any(type(raw) is not bytes for raw in artifacts.values()):
        raise ValueError("immutable_artifact_bytes_required")
    if sum(len(raw) for raw in artifacts.values()) > MAX_BUNDLE_BYTES:
        raise ValueError("bundle_capacity")
    for name in artifacts:
        if Path(name).name != name or name in (".", "..", "manifest.json"):
            raise ValueError("invalid_artifact_path")
    manifest = canonical(
        {
            "schema_version": 1,
            "recording_id": recording_id,
            "version_id": version_id,
            "input_digest": input_digest,
            "binding_digest": binding_digest,
            "artifacts": {name: digest(raw) for name, raw in artifacts.items()},
            "provenance": provenance,
            "derivatives": derivatives or {},
            **(
                {
                    "origin": json.loads(artifacts["input.json"]).get(
                        "origin", "model"
                    ),
                    "parent": json.loads(artifacts["input.json"]).get("parent"),
                    "evidence_kind": evidence_kind(
                        json.loads(artifacts["requests.json"])
                    ),
                }
                if "input.json" in artifacts
                else {}
            ),
        }
    )
    if publication_guard is not None:
        publication_guard(SummaryVersion(manifest, artifacts["summary.md"]))
    staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=root))
    try:
        for name, raw in artifacts.items():
            _write_exclusive(staging / name, raw)
        _write_exclusive(staging / "manifest.json", manifest)
        fsync_directory(staging)
        fd = os.open(
            root / ".publication.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            target = root / version_id
            if target.exists() or target.is_symlink():
                existing = read_summary_version(session, version_id)
                if existing.manifest_json != manifest:
                    raise ValueError("version_collision")
                return existing
            _rename_exclusive(staging, target)
            fsync_directory(root)
        finally:
            os.close(fd)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return read_summary_version(session, version_id)
