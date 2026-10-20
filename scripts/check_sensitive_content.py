#!/usr/bin/env python3
"""Reject checked-in recordings and unapproved synthetic fixtures.

This is a provenance gate, not a semantic PII detector.  It never decodes
audio or attempts to infer whether speech contains a person's words.  Audio
and video are denied by default; a checked-in fixture is permitted only when
its exact SHA-256 and synthetic origin are recorded in the strict provenance
manifest. Structured JSON fixtures under tests/fixtures are different: golden
frames are regenerated routinely, so the manifest lists them by path pattern
(``json_fixtures``) with their synthetic origin instead of by hash. An
allowlisted JSON file must still be valid JSON, must not have a sensitive
path token, and must not carry a sensitive-shaped key beyond the protocol
identifiers the manifest names. A JSON file with an exact ``files`` entry (the
older form, still read from historical manifests) keeps its exact-hash check.
Text/session-path checks protect common raw-export shapes, but credential and
source-text scanning remains the responsibility of a dedicated secret scanner
and human review.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
PROVENANCE_PATH = "scripts/fixtures/audio-provenance.json"

MEDIA_SUFFIXES = frozenset(
    {
        ".aac",
        ".aif",
        ".aiff",
        ".amr",
        ".au",
        ".avi",
        ".caf",
        ".flac",
        ".m4a",
        ".m4v",
        ".mka",
        ".mkv",
        ".mov",
        ".mp3",
        ".mp4",
        ".oga",
        ".ogg",
        ".opus",
        ".pcm",
        ".raw",
        ".3gp",
        ".wav",
        ".webm",
        ".wma",
    }
)
TEXT_FIXTURE_SUFFIXES = frozenset({".csv", ".json", ".jsonl", ".srt", ".txt", ".vtt"})
FIXTURE_PARTS = frozenset({"fixture", "fixtures", "recordings", "logs", ".logs"})
SENSITIVE_FIXTURE_TOKENS = (
    "call",
    "live_bridge",
    "record",
    "recorded",
    "recording",
    "recordings",
    "session",
    "sessions",
    "transcript",
    "transcripts",
    "metric",
    "metrics",
    "log",
    "logs",
)
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
PRIVATE_ORIGIN_MARKERS = (
    ".logs/",
    "real-hardware",
    "real hardware",
    "hardware-captured",
    "hardware captured",
    "recorded baseline",
    "personal recording",
)
ALLOWED_ENTRY_KEYS = frozenset(
    {
        "kind",
        "label",
        "source",
        "generator",
        "description",
        "text",
        "transform",
        "sha256",
    }
)
REQUIRED_ENTRY_KEYS = frozenset({"kind", "label", "source", "generator", "sha256"})
# An allowlisted JSON fixture records origin like a media entry but no digest.
ALLOWLIST_ENTRY_KEYS = ALLOWED_ENTRY_KEYS - {"sha256"} | {"path"}
ALLOWLIST_REQUIRED_KEYS = REQUIRED_ENTRY_KEYS - {"sha256"} | {"path"}
JSON_FIXTURE_ROOT = "tests/fixtures/"
SENSITIVE_KEY_TOKENS = frozenset(
    {
        "call",
        "calls",
        "recording",
        "recordings",
        "session",
        "sessions",
        "transcript",
        "transcripts",
    }
)


class GateError(Exception):
    """A repository content policy violation."""


@dataclass(frozen=True)
class JsonAllowlist:
    """Path patterns of JSON fixtures admitted without an exact hash.

    ``sensitive_keys`` and ``path_tokens`` are the protocol identifiers (for
    example ``session_id``) and file-name words (``recording``) the golden
    frames legitimately carry; anything else sensitive-shaped still fails.
    """

    patterns: tuple[str, ...] = ()
    sensitive_keys: frozenset[str] = frozenset()
    path_tokens: frozenset[str] = frozenset()

    def matches(self, path: str) -> bool:
        return any(_glob_regex(pattern).fullmatch(path) for pattern in self.patterns)


class Manifest(dict):
    """The ``files`` entries keyed by path, plus the JSON fixture allowlist."""

    json_allowlist: JsonAllowlist = JsonAllowlist()


def _glob_regex(pattern: str) -> re.Pattern[str]:
    """Compile a path pattern where ``*`` stays inside one path segment."""
    return re.compile("[^/]*".join(re.escape(part) for part in pattern.split("*")))


def _git(*args: str, input_text: str | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=REPO_ROOT,
        input=input_text,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        detail = result.stderr.strip() or "git command failed"
        raise GateError(detail)
    return result.stdout


def _path_is_fixture(path: str) -> bool:
    parts = {part.lower() for part in PurePosixPath(path).parts}
    return bool(parts & FIXTURE_PARTS)


def _is_sensitive_text_path(
    path: str, waived_tokens: frozenset[str] = frozenset()
) -> bool:
    pure = PurePosixPath(path)
    sensitive_tokens = set(SENSITIVE_FIXTURE_TOKENS) - waived_tokens
    if pure.suffix.lower() not in TEXT_FIXTURE_SUFFIXES:
        return False
    normalized = re.sub(r"[^a-z0-9]+", "_", path.lower()).strip("_")
    tokens = set(normalized.split("_"))
    if _path_is_fixture(path):
        return "live_bridge" in normalized or bool(tokens & sensitive_tokens)

    # Outside fixtures, only the filename is considered for JSON.  This keeps
    # an ordinary config/state JSON under a ``sessions/`` directory from being
    # classified by its parent directory alone.  Other export-oriented text
    # formats are unambiguous enough to use the complete path.
    if pure.suffix.lower() == ".json":
        filename = re.sub(r"[^a-z0-9]+", "_", pure.stem.lower()).strip("_")
        return bool(set(filename.split("_")) & sensitive_tokens)
    return bool(tokens & sensitive_tokens)


def _sensitive_json_keys(content: bytes) -> set[str]:
    """Export-shaped keys in JSON, without scanning arbitrary JSON values."""
    try:
        value = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return set()
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, child in node.items():
                normalized = re.sub(r"[^a-z0-9]+", "_", str(key).lower()).strip("_")
                if set(normalized.split("_")) & SENSITIVE_KEY_TOKENS and isinstance(
                    child, (str, list, dict)
                ):
                    found.add(str(key))
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(value)
    return found


def _json_has_sensitive_keys(content: bytes) -> bool:
    return bool(_sensitive_json_keys(content))


def _is_media_path(path: str) -> bool:
    pure = PurePosixPath(path)
    if pure.suffix.lower() == ".raw" and "__snapshots__" in pure.parts:
        return False
    return pure.suffix.lower() in MEDIA_SUFFIXES


def _is_structured_fixture_path(path: str) -> bool:
    pure = PurePosixPath(path)
    return pure.parts[:2] == ("tests", "fixtures") and pure.suffix.lower() == ".json"


def _read_blob(path: str) -> bytes:
    return subprocess.run(
        ["git", "show", path],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    ).stdout


def _cat_blob(object_id: str) -> bytes:
    return subprocess.run(
        ["git", "cat-file", "blob", object_id],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    ).stdout


def _validate_entry(
    path: str, entry: Any, required: frozenset[str], allowed: frozenset[str]
) -> None:
    """Strict provenance-record checks shared by media and allowlist entries."""
    if not isinstance(entry, dict) or not set(entry) >= required:
        raise GateError(f"{PROVENANCE_PATH}: incomplete provenance for {path}")
    if set(entry) - allowed:
        raise GateError(f"{PROVENANCE_PATH}: unknown provenance field for {path}")
    if entry["kind"] != "synthetic" or not isinstance(entry["label"], str):
        raise GateError(f"{PROVENANCE_PATH}: {path} is not marked synthetic")
    if (
        not isinstance(entry["source"], str)
        or not entry["source"].strip()
        or not isinstance(entry["generator"], str)
        or not entry["generator"].strip()
    ):
        raise GateError(f"{PROVENANCE_PATH}: {path} needs source and generator text")
    if any(
        key in entry and not isinstance(entry[key], str)
        for key in ("description", "transform")
    ):
        raise GateError(
            f"{PROVENANCE_PATH}: optional provenance text is invalid for {path}"
        )
    if "sha256" in required:
        digest = entry["sha256"]
        if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
            raise GateError(f"{PROVENANCE_PATH}: invalid SHA-256 for {path}")
    provenance_text = " ".join(str(value).lower() for value in entry.values())
    if any(marker in provenance_text for marker in PRIVATE_ORIGIN_MARKERS):
        raise GateError(f"{PROVENANCE_PATH}: private origin marker for {path}")


def _validate_normalized_path(path: Any, what: str) -> None:
    if not isinstance(path, str) or not path or Path(path).is_absolute():
        raise GateError(f"{PROVENANCE_PATH}: invalid {what} path entry")
    if PurePosixPath(path).as_posix() != path or ".." in PurePosixPath(path).parts:
        raise GateError(f"{PROVENANCE_PATH}: {what} paths must be normalized: {path}")


def _load_json_allowlist(raw: Any) -> JsonAllowlist:
    if not isinstance(raw, dict) or set(raw) != {
        "allowlist",
        "allowed_sensitive_keys",
        "allowed_path_tokens",
    }:
        raise GateError(
            f"{PROVENANCE_PATH}: json_fixtures needs allowlist, "
            "allowed_sensitive_keys and allowed_path_tokens"
        )
    names: dict[str, frozenset[str]] = {}
    for field in ("allowed_sensitive_keys", "allowed_path_tokens"):
        values = raw[field]
        if not isinstance(values, list) or not all(
            isinstance(v, str) and v for v in values
        ):
            raise GateError(f"{PROVENANCE_PATH}: {field} must be a list of names")
        names[field] = frozenset(values)
    entries = raw["allowlist"]
    if not isinstance(entries, list):
        raise GateError(f"{PROVENANCE_PATH}: json_fixtures.allowlist must be a list")
    patterns = []
    for entry in entries:
        pattern = entry.get("path") if isinstance(entry, dict) else None
        _validate_normalized_path(pattern, "json fixture")
        if (
            not pattern.startswith(JSON_FIXTURE_ROOT)
            or not pattern.endswith(".json")
            or re.search(r"[?\[\]{}]|\*\*", pattern)
        ):
            raise GateError(
                f"{PROVENANCE_PATH}: unsupported json fixture pattern: {pattern}"
            )
        _validate_entry(pattern, entry, ALLOWLIST_REQUIRED_KEYS, ALLOWLIST_ENTRY_KEYS)
        patterns.append(pattern)
    return JsonAllowlist(
        tuple(patterns),
        names["allowed_sensitive_keys"],
        names["allowed_path_tokens"],
    )


def _load_manifest(blob: bytes | None = None) -> Manifest:
    try:
        raw = (
            json.loads(blob.decode("utf-8"))
            if blob is not None
            else json.loads((REPO_ROOT / PROVENANCE_PATH).read_text(encoding="utf-8"))
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GateError(f"{PROVENANCE_PATH}: invalid JSON manifest ({exc})") from exc

    required = {"schema_version", "status", "purpose", "files"}
    if (
        not isinstance(raw, dict)
        or not required <= set(raw)
        or set(raw) - required - {"json_fixtures"}
    ):
        raise GateError(
            f"{PROVENANCE_PATH}: expected schema_version, status, purpose, and files"
        )
    if raw["schema_version"] != 1 or raw["status"] != "synthetic_only":
        raise GateError(f"{PROVENANCE_PATH}: only schema 1 synthetic_only is allowed")
    if not isinstance(raw["purpose"], str) or not raw["purpose"].strip():
        raise GateError(f"{PROVENANCE_PATH}: purpose must be non-empty text")
    files = raw["files"]
    if not isinstance(files, dict):
        raise GateError(
            f"{PROVENANCE_PATH}: files must be an object keyed by repository path"
        )

    validated = Manifest()
    for path, entry in files.items():
        _validate_normalized_path(path, "media")
        _validate_entry(path, entry, REQUIRED_ENTRY_KEYS, ALLOWED_ENTRY_KEYS)
        if not (_is_media_path(path) or _is_structured_fixture_path(path)):
            raise GateError(f"{PROVENANCE_PATH}: unsupported fixture path: {path}")
        validated[path] = entry
    if "json_fixtures" in raw:
        validated.json_allowlist = _load_json_allowlist(raw["json_fixtures"])
    return validated


def _check_allowlisted_json(
    path: str, content: bytes, allowlist: JsonAllowlist
) -> str | None:
    """Content checks for a JSON fixture admitted by path, not by hash."""
    if _is_sensitive_text_path(path, allowlist.path_tokens):
        return f"sensitive fixture path is not permitted: {path}"
    try:
        value = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return f"structured fixture is not valid JSON: {path}"
    if not isinstance(value, (dict, list)):
        return f"structured fixture must be an object or array: {path}"
    extra = _sensitive_json_keys(content) - allowlist.sensitive_keys
    if extra:
        return f"sensitive key {sorted(extra)[0]!r} in allowlisted fixture: {path}"
    return None


def _check_blob(
    path: str, content: bytes, manifest: dict[str, dict[str, Any]]
) -> str | None:
    if path == PROVENANCE_PATH:
        # Metadata has its own strict schema. Validate each staged/historical
        # blob too, rather than treating its fixture path keys as raw exports.
        _load_manifest(content)
        return None
    entry = manifest.get(path)
    allowlist = getattr(manifest, "json_allowlist", JsonAllowlist())
    if entry is None and _is_structured_fixture_path(path) and allowlist.matches(path):
        return _check_allowlisted_json(path, content, allowlist)
    structured = _is_structured_fixture_path(path) and entry is not None
    if not structured and (
        _is_sensitive_text_path(path)
        or (
            PurePosixPath(path).suffix.lower() == ".json"
            and _json_has_sensitive_keys(content)
        )
    ):
        return f"sensitive fixture path is not permitted: {path}"
    if not _is_media_path(path) and not structured:
        return None
    category = "structured fixture" if structured else "media"
    if entry is None:
        return f"media is denied without synthetic provenance: {path}"
    if entry.get("kind") != "synthetic":
        return f"{category} provenance is not synthetic: {path}"
    digest = hashlib.sha256(content).hexdigest()
    if digest != entry["sha256"]:
        return f"{category} hash does not match synthetic provenance: {path}"
    if structured:
        try:
            value = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return f"structured fixture is not valid JSON: {path}"
        if not isinstance(value, (dict, list)):
            return f"structured fixture must be an object or array: {path}"
    return None


def scan_staged() -> list[str]:
    """Scan added/changed staged blobs, including staged media bytes."""
    staged = _git("diff", "--cached", "--name-only", "--diff-filter=ACMR").splitlines()
    try:
        manifest_blob = _read_blob(f":{PROVENANCE_PATH}")
    except subprocess.CalledProcessError as exc:
        raise GateError(
            f"{PROVENANCE_PATH} must be tracked in the index for staged scans"
        ) from exc
    manifest = _load_manifest(manifest_blob)
    failures = []
    for path in staged:
        try:
            content = _read_blob(f":{path}")
        except subprocess.CalledProcessError as exc:
            raise GateError(f"cannot read staged blob: {path}") from exc
        failure = _check_blob(path, content, manifest)
        if failure:
            failures.append(failure)
    return failures


def scan_revision_range(revision_range: str, manifest_ref: str = "HEAD") -> list[str]:
    """Scan every path in every commit selected by a revision expression.

    Walking each commit's tree is intentional.  ``git rev-list --objects``
    deduplicates identical blobs and reports only one path, which can hide an
    unapproved path when the same bytes also exist at an approved path.  Tree
    walking also retains files that were added and deleted during the push.

    Each commit's blobs may match either that commit's own provenance
    manifest or the ``manifest_ref`` manifest.  A fixture regenerated later in
    history was registered with its then-current bytes, so it should not fail
    against the tip's newer hash.  Every manifest blob still passes strict
    validation, so an older manifest grants nothing a tip manifest could not.
    """
    try:
        manifest_blob = _read_blob(f"{manifest_ref}:{PROVENANCE_PATH}")
    except subprocess.CalledProcessError as exc:
        raise GateError(f"{PROVENANCE_PATH} is missing from {manifest_ref}") from exc
    manifest = _load_manifest(manifest_blob)
    manifests: dict[str, dict[str, dict[str, Any]]] = {}
    failures = []
    seen_entries: set[tuple[str, str, str]] = set()
    seen_failures: set[str] = set()
    for commit in _git("rev-list", revision_range).splitlines():
        tree = subprocess.run(
            ["git", "ls-tree", "--full-tree", "-r", "-z", commit],
            cwd=REPO_ROOT,
            capture_output=True,
            check=False,
        )
        if tree.returncode:
            detail = tree.stderr.decode("utf-8", "replace").strip()
            raise GateError(detail or f"cannot read tree for commit {commit}")
        blobs: list[tuple[str, str]] = []
        for record in tree.stdout.split(b"\0"):
            if not record:
                continue
            metadata, separator, raw_path = record.partition(b"\t")
            if not separator:
                raise GateError(f"cannot parse tree entry in commit {commit}")
            fields = metadata.split()
            if len(fields) != 3 or fields[1] != b"blob":
                continue
            blobs.append(
                (fields[2].decode("ascii"), raw_path.decode("utf-8", "surrogateescape"))
            )
        own_manifest_id = next(
            (object_id for object_id, path in blobs if path == PROVENANCE_PATH), ""
        )
        if own_manifest_id and own_manifest_id not in manifests:
            manifests[own_manifest_id] = _load_manifest(_cat_blob(own_manifest_id))
        own_manifest = manifests.get(own_manifest_id)
        for object_id, path in blobs:
            entry_key = (object_id, path, own_manifest_id)
            if entry_key in seen_entries:
                continue
            seen_entries.add(entry_key)
            content = _cat_blob(object_id)
            failure = _check_blob(path, content, manifest)
            if failure and own_manifest is not None:
                failure = failure and _check_blob(path, content, own_manifest)
            if failure and failure not in seen_failures:
                seen_failures.add(failure)
                failures.append(failure)
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged-only", action="store_true")
    mode.add_argument("--range", dest="revision_range")
    parser.add_argument(
        "--manifest-ref",
        default="HEAD",
        help="Revision whose synthetic provenance manifest validates a range scan.",
    )
    args = parser.parse_args(argv)
    try:
        failures = (
            scan_staged()
            if args.staged_only
            else scan_revision_range(args.revision_range, args.manifest_ref)
        )
    except GateError as exc:
        print(f"sensitive-content gate: {exc}", file=sys.stderr)
        return 1
    if failures:
        for failure in failures:
            print(f"sensitive-content gate: {failure}", file=sys.stderr)
        return 1
    print("sensitive-content gate: passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
