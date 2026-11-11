"""Verified, bounded archive citation reads over the existing summary transport."""

from __future__ import annotations

import contextlib
import json
import os
import stat

from scarecrow.prior_context.identity import recording_key
from scarecrow.recording_document import DocumentCapacityError, DocumentConflictError
from scarecrow.session_layout import SUMMARY_VERSIONS, open_state_dir_fd
from scarecrow.summarizer.requests import MAX_VALUE_BYTES, canonical, digest, safe_id

from .evidence import AdmissionEvidence, validate_artifact
from .models import MAX_ARTIFACT_BYTES, CitationError, VersionIdentity
from .schema import _unique_object, decode_artifact, fields

VIEWS = frozenset({"citation_status", "citations", "citation_locations"})
CURRENT_FIELDS = (
    "revision",
    "source_digest",
    "projection_digest",
    "mapping_digest",
    "input_digest",
    "selected_version_id",
)
PIN_FIELDS = (
    "recording_key",
    *CURRENT_FIELDS,
    "version_id",
    "manifest_digest",
    "summary_digest",
    "version_input_digest",
    "admission_digest",
    "citation_digest",
    "citation_status_digest",
)

CITATION_FIELDS = {
    key: int if key == "revision" else str for key in (*PIN_FIELDS, "locations_digest")
}


def _read_at(fd, name, limit):
    """Read one regular file from a pinned directory without following links."""
    child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        if not stat.S_ISREG(os.fstat(child).st_mode):
            raise CitationError("navigation_not_regular")
        raw = bytearray()
        while chunk := os.read(child, min(65536, limit + 1 - len(raw))):
            raw.extend(chunk)
            if len(raw) > limit:
                raise DocumentCapacityError("citation_artifact_capacity")
        return bytes(raw)
    finally:
        os.close(child)


def bundle_files(session, version):
    """Recheck exact verified version bytes through no-follow directory handles."""
    with contextlib.ExitStack() as stack:
        recording_fd = os.open(session, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, recording_fd)
        parent = open_state_dir_fd(recording_fd)
        stack.callback(os.close, parent)
        fd = os.open(
            SUMMARY_VERSIONS.name,  # layout-ok: name: state-dir fd
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=parent,
        )
        stack.callback(os.close, fd)
        parent = fd
        fd = os.open(
            safe_id(version.version_id),
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=parent,
        )
        stack.callback(os.close, fd)
        manifest = _read_at(fd, "manifest.json", MAX_VALUE_BYTES)
        if manifest != version.manifest_json:
            raise DocumentConflictError("citation_manifest_changed")
        artifacts = version.manifest["artifacts"]
        result = {}
        for name, limit in (
            ("summary.md", MAX_VALUE_BYTES),
            ("input.json", MAX_VALUE_BYTES),
            ("citations.json", MAX_ARTIFACT_BYTES),
            ("citation_status.json", 65536),
        ):
            try:
                raw = _read_at(fd, name, limit)
            except FileNotFoundError:
                if name in artifacts:
                    raise CitationError("missing_navigation_artifact") from None
                continue
            if name not in artifacts or digest(raw) != artifacts[name]:
                raise CitationError("navigation_artifact_drift")
            result[name] = raw
        if result.get("summary.md") != version.summary_bytes:
            raise DocumentConflictError("citation_summary_changed")
        if _read_at(fd, "manifest.json", MAX_VALUE_BYTES) != manifest:
            raise DocumentConflictError("citation_manifest_changed")
        return result


def current_identity(snapshot):
    """Project only current snapshot fields relevant to navigation consistency."""
    value = snapshot.to_dict()
    return {
        **{k: value[k] for k in CURRENT_FIELDS if k != "selected_version_id"},
        "selected_version_id": value["selected_summary_version_id"],
    }


def _load(session, version, key):
    files = bundle_files(session, version)
    manifest = version.manifest
    raw, status_raw = files.get("citations.json"), files.get("citation_status.json")
    artifact = evidence = None
    status, reason = "uncited", "missing_artifact"
    admission_digest = manifest.get("binding_digest")
    if "input.json" in files and digest(files["input.json"]) != admission_digest:
        raise CitationError("navigation_admission_drift")
    if raw is not None:
        if "input.json" not in files:
            raise CitationError("citation_admission_missing")
        evidence = AdmissionEvidence.from_admission(key, files["input.json"])
        if evidence.identity.input_digest != manifest["input_digest"]:
            raise CitationError("citation_version_input_mismatch")
        artifact = decode_artifact(raw)
        validate_artifact(
            artifact,
            expected=VersionIdentity(
                evidence.identity, version.version_id, digest(version.summary_bytes)
            ),
            evidence=evidence,
            summary_bytes=version.summary_bytes,
        )
    if status_raw is not None:
        value = fields(
            json.loads(status_raw, object_pairs_hook=_unique_object),
            {
                "schema_version",
                "version_id",
                "admission_digest",
                "input_digest",
                "summary_digest",
                "status",
                "reason",
            },
        )
        if (
            type(value["schema_version"]) is not int
            or value["schema_version"] != 1
            or value["version_id"] != version.version_id
            or value["admission_digest"] != admission_digest
            or value["input_digest"] != manifest["input_digest"]
            or value["summary_digest"] != digest(version.summary_bytes)
            or value["status"] not in ("cited", "partial", "uncited")
            or type(value["reason"]) is not str
            or not value["reason"].isascii()
            or not value["reason"].isidentifier()
            or not 0 < len(value["reason"]) <= 128
        ):
            raise CitationError("citation_status_mismatch")
        status, reason = value["status"], value["reason"]
        if status in ("cited", "partial") and artifact is None:
            raise CitationError("citation_status_without_artifact")
        if artifact is not None:
            refs = sum(len(i.source_refs) for i in artifact.items)
            if (status == "cited" and not refs) or (status == "uncited" and refs):
                raise CitationError("citation_status_ref_mismatch")
    elif artifact is not None:
        raise CitationError("citation_status_missing")
    return files, artifact, evidence, status, reason


def citation_page(store, session, snapshot, version, request):
    """Read one fully guarded page; no capture/admission hooks or mutable store."""
    allowed = {
        "recording_id",
        "expected_revision",
        "expected_input_digest",
        "view",
        "cursor",
        "byte_budget",
        "locations_digest",
        *PIN_FIELDS,
    }
    if set(request) - allowed or "expected_input_digest" not in request:
        raise CitationError("invalid_citation_fields")
    budget = request.get("byte_budget", 120000)
    if type(budget) is not int or not 256 <= budget <= 256 * 1024:
        raise DocumentCapacityError("citation_frame_capacity")
    view, cursor = request["view"], request.get("cursor", 0)
    if view not in VIEWS or type(cursor) is not int or cursor < 0:
        raise CitationError("invalid_citation_page")
    with store.trash_fence.acquire(session.name) as permit:
        key = recording_key(session)
        if key is None:
            raise CitationError("citation_recording_identity_unavailable")
        files, artifact, evidence, status, reason = _load(session, version, key)
        identity = {
            "recording_id": session.name,
            "recording_key": key,
            **current_identity(snapshot),
            "version_id": version.version_id,
            "manifest_digest": digest(version.manifest_json),
            "summary_digest": digest(version.summary_bytes),
            "version_input_digest": version.manifest["input_digest"],
            "admission_digest": version.manifest.get("binding_digest"),
            "citation_digest": digest(files["citations.json"])
            if artifact is not None
            else None,
            "citation_status_digest": digest(files["citation_status.json"])
            if "citation_status.json" in files
            else None,
        }
        # Status bootstraps pins; all data pages must carry its exact tuple,
        # including explicit null selection and absent artifact identities.
        if view != "citation_status" and any(k not in request for k in PIN_FIELDS):
            raise CitationError("citation_page_pins_required")
        for field in PIN_FIELDS:
            if field in request and request[field] != identity[field]:
                raise DocumentConflictError("citation_page_identity_changed")
        counts = {
            "item_count": len(artifact.items) if artifact else 0,
            "ref_count": sum(len(i.source_refs) for i in artifact.items)
            if artifact
            else 0,
        }
        result = {
            **identity,
            **counts,
            "schema_version": 1,
            "view": view,
            "status": status,
            "reason": reason,
            "origin": version.manifest.get("origin", "unknown"),
            "stale": identity["version_input_digest"] != identity["input_digest"],
            "cursor": cursor,
        }
        if view == "citation_status":
            if cursor:
                raise CitationError("invalid_status_cursor")
            result.update(next_cursor=0, has_more=False)
        elif view == "citations":
            text = files.get("citations.json", b"").decode("utf-8")
            if cursor > len(text) or cursor % 4096:
                raise CitationError("invalid_artifact_cursor")
            end = min(len(text), cursor + 4096)
            result.update(
                citation_chunk=text[cursor:end],
                next_cursor=end,
                has_more=end < len(text),
            )
        else:
            from .locations import citation_locations

            rows = citation_locations(store, session, snapshot, artifact, evidence)
            locations_digest = digest(canonical(rows, limit=None))
            if (cursor or "locations_digest" in request) and request.get(
                "locations_digest"
            ) != locations_digest:
                raise DocumentConflictError("citation_locations_changed")
            if cursor > len(rows) or cursor % 8:
                raise CitationError("invalid_locations_cursor")
            end = min(len(rows), cursor + 8)
            result.update(
                locations=rows[cursor:end],
                locations_digest=locations_digest,
                next_cursor=end,
                has_more=end < len(rows),
            )
        fresh = store.snapshot_for_job(session.name, snapshot["revision"])
        if (
            current_identity(fresh) != current_identity(snapshot)
            or recording_key(session) != key
        ):
            raise DocumentConflictError("citation_snapshot_changed")
        permit.check_current()
        return result
