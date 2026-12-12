"""Contained artifact I/O and bounded process-local import integrity proofs."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
import uuid
from collections import OrderedDict
from pathlib import Path

from .atomic_io import atomic_write_bytes
from .recording_document import (
    MAX_DOCUMENT_BYTES,
    SUPPORTED_DOCUMENT_VERSIONS,
    DocumentCapacityError,
    DocumentCorruptError,
    DocumentUnsupportedVersionError,
    DocumentValidationError,
    RecordingDocumentError,
)
from .session_layout import (
    ARCHIVE_TURN_SPANS,
    ARCHIVE_TURN_SPANS_INCOMPLETE,
    RECORDING_DOCUMENT,
    RECORDING_DOCUMENT_PREVIOUS,
    SPEAKERS_SEGMENTS,
    document_predecessor_path,
    open_state_dir_fd,
    state_glob,
    warn_if_stray_state_dir,
)

# The last parseable generation, kept so one bad write cannot strand every
# human correction. Loading never promotes it: it is shown read-only.
PREVIOUS_GENERATION_FILENAME = RECORDING_DOCUMENT_PREVIOUS.name


def _read_file_safe(path: Path, max_bytes: int = MAX_DOCUMENT_BYTES) -> bytes:
    """Read a regular file without following symlinks and bounded by max_bytes."""
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(
            path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    except OSError as exc:
        if isinstance(exc, FileNotFoundError):
            raise
        raise DocumentValidationError(f"invalid regular artifact: {path.name}") from exc
    finally:
        os.close(directory)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise DocumentValidationError(f"expected regular file: {path.name}")
        if st.st_size > max_bytes:
            raise DocumentCapacityError(
                f"file exceeds maximum allowed size ({st.st_size} > {max_bytes}): "
                f"{path.name}"
            )
        with os.fdopen(fd, "rb", closefd=False) as f:
            content = f.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise DocumentCapacityError(f"file grew beyond size limit: {path.name}")
        if _identity(os.fstat(fd)) != _identity(st):
            raise DocumentValidationError("artifact changed during read")
        return content
    finally:
        os.close(fd)


def has_retained_upgrade(session_dir: Path) -> bool:
    """Detect only the two known bounded predecessor artifacts, including links."""
    return any(
        document_predecessor_path(session_dir, version).exists()
        or document_predecessor_path(session_dir, version).is_symlink()
        for version in (1, 2)
    )


def read_sidecar_or_recovery(session_dir: Path) -> bytes | None:
    """Fail visibly when a crash leaves only a retained upgrade predecessor.

    Recovery never promotes a predecessor over an absent successor: the new
    edits may have existed, so only an owner-managed recovery can choose state.
    """
    try:
        return _read_file_safe(RECORDING_DOCUMENT.at(session_dir))
    except FileNotFoundError:
        warn_if_stray_state_dir(session_dir)
        for version in (2, 1):
            try:
                prior = _read_file_safe(document_predecessor_path(session_dir, version))
            except FileNotFoundError:
                continue
            from .recording_document import parse_sidecar_data

            revision, digest, _, _, _ = parse_sidecar_data(prior)
            raise DocumentUnsupportedVersionError(
                revision,
                digest,
                "interrupted upgrade; retained predecessor requires explicit recovery",
            ) from None
        return None


def read_previous_generation(session_dir: Path) -> bytes | None:
    """Return the retained previous sidecar generation only when it parses."""
    from .recording_document import parse_sidecar_data

    try:
        raw = _read_file_safe(RECORDING_DOCUMENT_PREVIOUS.at(session_dir))
        parse_sidecar_data(raw, session_dir.name)
    except (FileNotFoundError, RecordingDocumentError):
        return None
    return raw


def _retain_previous_generation(session_dir: Path, directory: int) -> None:
    """Keep the current sidecar as the previous generation before replacing it.

    Only a generation that parses is retained, so a corrupt sidecar never
    displaces a good backup. A hard link keeps the exact prior inode without
    rewriting its bytes; the caller's publication commits the directory.
    """
    from .recording_document import parse_sidecar_data

    try:
        prior = _read_file_safe(RECORDING_DOCUMENT.at(session_dir))
    except FileNotFoundError:
        return
    try:
        parse_sidecar_data(prior)
    except RecordingDocumentError:
        return
    sidecar = RECORDING_DOCUMENT.name  # layout-ok: name: sidecar leaf name
    previous = RECORDING_DOCUMENT_PREVIOUS.name  # layout-ok: name: previous leaf
    staged = f".{previous}.{uuid.uuid4().hex}.tmp"
    try:
        os.link(
            sidecar,
            staged,
            src_dir_fd=directory,
            dst_dir_fd=directory,
            follow_symlinks=False,
        )
    except OSError:
        # Filesystems without hard links get a durable copy instead.
        atomic_write_bytes(previous, prior, mode=0o600, dir_fd=directory)
        return
    try:
        os.replace(
            staged,
            previous,
            src_dir_fd=directory,
            dst_dir_fd=directory,
        )
    except BaseException:
        os.unlink(staged, dir_fd=directory)
        raise


def _write_sidecar_atomic(
    session_dir: Path, payload: dict[str, object], publish=None
) -> None:
    """Persist exclusive owner-only bytes atomically through a no-follow dir fd."""
    encoded = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    if len(encoded) > MAX_DOCUMENT_BYTES:
        raise DocumentCapacityError("resulting document exceeds maximum byte budget")
    recording_fd = os.open(session_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        directory = open_state_dir_fd(recording_fd)
    finally:
        os.close(recording_fd)
    sidecar = RECORDING_DOCUMENT.name  # layout-ok: name: sidecar leaf name
    try:
        try:
            existing = os.stat(sidecar, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(existing.st_mode):
                raise DocumentValidationError("sidecar must be a regular file")
        except FileNotFoundError:
            pass
        if payload.get("version") == 3:
            try:
                prior = _read_file_safe(RECORDING_DOCUMENT.at(session_dir))
            except FileNotFoundError:
                prior = None
            if prior is not None:
                envelope = parse_sidecar_envelope(prior)
                if envelope["version"] < 3:
                    # The verified predecessor is durable before successor publication.
                    # A failed upgrade leaves the canonical predecessor untouched;
                    # a crash after publication retains these exact prior bytes.
                    from .recording_document import parse_sidecar_data

                    parse_sidecar_data(prior)
                    backup_path = document_predecessor_path(
                        session_dir, envelope["version"]
                    )
                    try:
                        saved = _read_file_safe(backup_path)
                    except FileNotFoundError:
                        saved = None
                    if saved is not None and saved != prior:
                        raise DocumentValidationError(
                            "upgrade predecessor differs from retained backup"
                        )
                    if saved is None:
                        atomic_write_bytes(
                            backup_path.name,
                            prior,
                            mode=0o600,
                            dir_fd=directory,
                        )
        _retain_previous_generation(session_dir, directory)
        atomic_write_bytes(
            sidecar,
            encoded,
            mode=0o600,
            dir_fd=directory,
            publish=publish,
        )
    finally:
        os.close(directory)


def _identity(info: os.stat_result) -> tuple[int, ...]:
    """Include change time to detect edits with restored modification times."""
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class ImportVerificationCache:
    """Bound successful proofs to freshly checked dependency identities."""

    def __init__(self, capacity: int = 64) -> None:
        self.capacity = capacity
        self.proofs: OrderedDict[str, tuple] = OrderedDict()
        self.audio_proofs: OrderedDict[str, tuple] = OrderedDict()
        self.lock = threading.Lock()


def _dependency(path: Path, limit: int) -> tuple[bytes, tuple]:
    before = path.stat(follow_symlinks=False)
    content = _read_file_safe(path, limit)
    after = path.stat(follow_symlinks=False)
    if _identity(before) != _identity(after):
        raise DocumentValidationError("import dependency changed during read")
    return content, (*_identity(after), hashlib.sha256(content).hexdigest())


def verify_import_provenance(
    root: Path,
    session: Path,
    cache: ImportVerificationCache | None = None,
    *,
    phone_index_snapshot=None,
) -> None:
    """Verify current receipt/source/index and reuse only exact verified asset proofs.

    No proof is persisted. Every lookup reopens regular assets without following
    links, checks all dependency bytes and metadata, and fences reads with fstat.
    A changed dependency or failed verification invalidates the previous proof.
    """
    cache = cache if cache is not None else ImportVerificationCache()
    address = str(session)
    with cache.lock:
        descriptors: list[tuple[int, Path, tuple[int, ...]]] = []
        directory = None
        try:
            directory = os.open(session, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            receipt_bytes, receipt_identity = _dependency(
                session / "phone_import.json", 1024**2
            )
            if phone_index_snapshot is None:
                index_bytes, index_identity = _dependency(
                    root / ".native-import-index.json", MAX_DOCUMENT_BYTES
                )
            else:
                if Path(phone_index_snapshot.root) != Path(root).resolve():
                    raise DocumentValidationError(
                        "phone import index snapshot belongs to another root"
                    )
                index_bytes = phone_index_snapshot.raw
                index_identity = phone_index_snapshot.identity
            try:
                _, source_identity = _dependency(
                    session / "transcript.jsonl", MAX_DOCUMENT_BYTES
                )
            except FileNotFoundError:
                # A committed iPhone import can precede generation of the Mac
                # transcript. Its exact receipt and immutable assets still
                # form a verified source identity for the recording document.
                source_identity = None
            receipt = json.loads(receipt_bytes)
            index = (
                json.loads(index_bytes)
                if phone_index_snapshot is None
                else phone_index_snapshot.entries
            )
            if (
                not isinstance(receipt, dict)
                or receipt.get("v") != 1
                or receipt.get("status") != "imported"
                or not isinstance(receipt.get("session_id"), str)
            ):
                raise DocumentValidationError("invalid import receipt")
            prior = (
                index.get(receipt.get("session_id"))
                if isinstance(index, dict)
                else None
            )
            if not isinstance(prior, dict) or prior.get("directory") != session.name:
                raise DocumentValidationError("import identity index mismatch")
            if (
                not receipt.get("manifest_digest")
                or prior.get("manifest_digest") != receipt["manifest_digest"]
            ):
                raise DocumentValidationError("import manifest identity mismatch")
            assets = []
            for filename, prefix in (
                ("audio.wav", "audio"),
                ("iphone_events.jsonl", "events"),
            ):
                size, digest = (
                    receipt.get(f"{prefix}_byte_count"),
                    receipt.get(f"{prefix}_sha256"),
                )
                if prefix == "events" and size is None and digest is None:
                    size, digest = 0, hashlib.sha256(b"").hexdigest()
                else:
                    if type(size) is not int or not 0 <= size <= 2 * 1024**3:
                        raise DocumentValidationError("invalid import asset size")
                    if not isinstance(digest, str) or len(digest) != 64:
                        raise DocumentValidationError("invalid import asset hash")
                    if (
                        prior.get(f"{prefix}_bytes") != size
                        or prior.get(f"{prefix}_sha256") != digest
                    ):
                        raise DocumentValidationError("import index asset mismatch")
                path = session / filename
                fd = os.open(
                    filename,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=directory,
                )
                info = os.fstat(fd)
                identity = _identity(info)
                descriptors.append((fd, path, identity))
                if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                    raise DocumentValidationError("import asset changed")
                assets.append((filename, size, digest, identity))
            proof = (receipt_identity, index_identity, source_identity, tuple(assets))
            hit = cache.proofs.get(address) == proof
            cache.proofs.pop(address, None)
            if not hit:
                for (fd, _, _), (_, size, expected, _) in zip(
                    descriptors, assets, strict=True
                ):
                    digest, consumed = hashlib.sha256(), 0
                    while chunk := os.read(fd, min(1024**2, size - consumed + 1)):
                        consumed += len(chunk)
                        if consumed > size:
                            raise DocumentValidationError("import asset grew")
                        digest.update(chunk)
                    if consumed != size or digest.hexdigest() != expected:
                        raise DocumentValidationError("import asset digest mismatch")
            for fd, path, identity in descriptors:
                if (
                    _identity(os.fstat(fd)) != identity
                    or _identity(path.stat(follow_symlinks=False)) != identity
                ):
                    raise DocumentValidationError(
                        "import asset changed during verification"
                    )
            dependencies = (
                (session / "phone_import.json", receipt_identity, 1024**2),
                (
                    root / ".native-import-index.json",
                    index_identity,
                    MAX_DOCUMENT_BYTES,
                ),
                (session / "transcript.jsonl", source_identity, MAX_DOCUMENT_BYTES),
            )
            for path, identity, limit in dependencies:
                if (
                    phone_index_snapshot is not None
                    and path.name == ".native-import-index.json"
                ):
                    # The operation-scoped snapshot is re-read by its owner at
                    # the next effect/return boundary. Generic callers retain
                    # per-proof reads and checks below.
                    continue
                if identity is None:
                    try:
                        path.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    raise DocumentValidationError(
                        "import proof dependency appeared during verification"
                    )
                if _dependency(path, limit)[1] != identity:
                    raise DocumentValidationError("import proof dependency changed")
            cache.proofs[address] = proof
            while len(cache.proofs) > cache.capacity:
                cache.proofs.popitem(last=False)
        except Exception:
            cache.proofs.pop(address, None)
            raise
        finally:
            for fd, _, _ in descriptors:
                os.close(fd)
            if directory is not None:
                os.close(directory)


def parse_sidecar_envelope(raw: bytes) -> dict:
    """Validate shared bounded envelope without interpreting unknown corrections."""
    if len(raw) > MAX_DOCUMENT_BYTES:
        raise DocumentCapacityError("sidecar exceeds maximum byte budget")

    def reject_constant(value: str) -> None:
        raise ValueError(f"invalid JSON constant: {value}")

    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=reject_constant)
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise DocumentCorruptError("malformed recording document sidecar") from exc
    if not isinstance(data, dict):
        raise DocumentCorruptError("sidecar root must be a JSON object")
    for key in ("version", "revision", "history_version"):
        if key == "history_version" and key not in data:
            continue
        if type(data.get(key)) is not int or data[key] < (
            0 if key == "revision" else 1
        ):
            raise DocumentCorruptError(f"invalid sidecar {key}")
    digest = data.get("source_sha256")
    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(c not in "0123456789abcdef" for c in digest)
    ):
        raise DocumentCorruptError("invalid source digest")
    if not isinstance(data.get("session_id"), str):
        raise DocumentCorruptError("sidecar session address must be a string")
    for key, kind in (("corrections", dict), ("history", list), ("receipts", list)):
        if key in data and not isinstance(data[key], kind):
            raise DocumentCorruptError(f"invalid sidecar {key} type")
    for entry in data.get("history", []):
        if (
            isinstance(entry, dict)
            and "version" in entry
            and (type(entry["version"]) is not int or entry["version"] < 1)
        ):
            raise DocumentCorruptError("invalid history wire version type")
    if data["version"] not in SUPPORTED_DOCUMENT_VERSIONS:
        raise DocumentUnsupportedVersionError(
            data["revision"], digest, f"unsupported document schema {data['version']}"
        )
    from .recording_document_metadata import FEATURE_KEYS, V4_FEATURE_KEYS

    feature_states = [data.get("corrections", {}), data.get("history_checkpoint", {})]
    for item in data.get("history", []):
        details = item.get("details", {}) if isinstance(item, dict) else {}
        if isinstance(details, dict):
            feature_states.extend(
                [details.get("snapshot", {}), details.get("delta", {})]
            )
    if data["version"] < 3 and any(
        isinstance(state, dict) and FEATURE_KEYS.intersection(state)
        for state in feature_states
    ):
        raise DocumentCorruptError("feature metadata requires document schema 3")
    if data["version"] < 4 and any(
        isinstance(state, dict) and V4_FEATURE_KEYS.intersection(state)
        for state in feature_states
    ):
        raise DocumentCorruptError("speaker split metadata requires document schema 4")
    return data


def load_source_entries(
    session_dir: Path,
    *,
    audio_import_receipt: dict | None = None,
    verification_cache=None,
    phone_admission_evidence: dict | None = None,
    phone_index_snapshot=None,
):
    """Load immutable source anchors and explicit producer membership fields."""
    from .recording_document import (
        MAX_DOCUMENT_BYTES,
        DocumentCorruptError,
        DocumentNotFoundError,
        DocumentValidationError,
    )

    transcript_path = session_dir / "transcript.jsonl"
    if not transcript_path.exists():
        if transcript_path.is_symlink():
            raise DocumentCorruptError("transcript.jsonl is an unsafe symlink")
        receipt_path = session_dir / "phone_import.json"
        if receipt_path.exists() and not receipt_path.is_symlink():
            try:
                receipt_bytes = _read_file_safe(receipt_path, max_bytes=1024**2)
                receipt = json.loads(receipt_bytes)
            except (OSError, ValueError) as exc:
                raise DocumentCorruptError(
                    "could not read phone import receipt for source identity"
                ) from exc
            if not isinstance(receipt, dict) or receipt.get("status") != "imported":
                raise DocumentValidationError("invalid phone import source receipt")
            return hashlib.sha256(receipt_bytes).hexdigest(), []
        raise DocumentNotFoundError(f"transcript.jsonl missing in {session_dir.name}")

    try:
        transcript_bytes = _read_file_safe(
            transcript_path, max_bytes=MAX_DOCUMENT_BYTES
        )
    except FileNotFoundError as exc:
        raise DocumentNotFoundError(
            f"transcript.jsonl missing in {session_dir.name}"
        ) from exc
    except OSError as exc:
        raise DocumentCorruptError(f"could not read transcript.jsonl: {exc}") from exc

    from .recording_audio_import_document import (
        bind_audio_import_memberships,
        resolve_audio_import_receipt,
    )

    receipt = resolve_audio_import_receipt(session_dir, audio_import_receipt)
    source, entries = parse_source_entries(transcript_bytes)

    if receipt is not None:
        entries = bind_audio_import_memberships(
            session_dir, transcript_bytes, entries, receipt
        )
    elif (session_dir / "phone_import.json").exists() or (
        session_dir / "phone_import.json"
    ).is_symlink():
        from .phone_import_speaker_evidence import (
            project_phone_import_speaker_evidence,
        )

        entries, _evidence = project_phone_import_speaker_evidence(
            session_dir,
            entries,
            verification_cache=verification_cache,
            admission_evidence=phone_admission_evidence,
            phone_index_snapshot=phone_index_snapshot,
        )
    elif any(
        path.exists() or path.is_symlink()
        for path in (
            ARCHIVE_TURN_SPANS.at(session_dir),
            ARCHIVE_TURN_SPANS_INCOMPLETE.at(session_dir),
        )
    ):
        from .poststop_speaker_reconciliation import bind_archive_memberships

        entries = bind_archive_memberships(session_dir, session_dir.name, entries)
    return source, entries


def parse_source_entries(transcript_bytes: bytes):
    """Pure anchor parse shared by archive loads and live-prefix materialization."""
    from .annotations import project_annotations
    from .recording_document import (
        DocumentCorruptError,
        RecordingEntry,
        compute_digest,
        compute_entry_digest,
        validate_fields,
    )
    from .transcript_words import normalize_words

    source_sha256 = compute_digest(transcript_bytes)
    try:
        raw_lines = transcript_bytes.decode("utf-8").splitlines()
    except UnicodeDecodeError as exc:
        raise DocumentCorruptError("transcript is not valid UTF-8") from exc

    parsed_events: list[tuple[int, str, dict[str, object]]] = []
    for idx, line in enumerate(raw_lines):
        line_str = line.strip()
        if not line_str:
            continue
        try:
            event = json.loads(line_str)
        except json.JSONDecodeError as exc:
            raise DocumentCorruptError(
                f"malformed jsonl record in transcript.jsonl at line {idx}"
            ) from exc
        if not isinstance(event, dict):
            raise DocumentCorruptError(
                f"invalid jsonl record type (expected object) at line {idx}"
            )
        parsed_events.append((idx, line_str, event))

    raw_event_dicts: list[dict[str, object]] = []
    for idx, _line_str, ev in parsed_events:
        ev_copy = dict(ev)
        ev_copy["_raw_line_index"] = idx
        ev_copy["_raw_digest"] = compute_entry_digest(ev)
        raw_event_dicts.append(ev_copy)

    projected = project_annotations(raw_event_dicts)

    entries: list[RecordingEntry] = []
    for ev in projected:
        event_type = str(ev.get("type", ""))
        if event_type not in {"transcript", "note"}:
            continue
        idx = int(ev.get("_raw_line_index", 0))
        digest = str(ev.get("_raw_digest", compute_entry_digest(ev)))
        validate_fields(
            ev,
            {"text": str},
            {
                "source": str,
                "elapsed": float,
                "timestamp": str,
                "speaker": str,
                "annotation_id": str,
                "tag": str,
            },
        )
        text = ev["text"]
        ann_id = (
            str(ev["annotation_id"]) if ev.get("annotation_id") is not None else None
        )
        entry_id = f"note_{ann_id}" if ann_id else f"line_{idx}"
        default_src = "mic" if event_type == "transcript" else "note"
        entries.append(
            RecordingEntry(
                entry_id=entry_id,
                line_index=idx,
                source_digest=digest,
                entry_type=event_type,
                source=str(ev.get("source", default_src)),
                elapsed=float(ev.get("elapsed", 0.0)),
                timestamp=str(ev.get("timestamp", "")),
                text=text,
                original_text=text,
                speaker=(str(ev["speaker"]) if ev.get("speaker") is not None else None),
                annotation_id=ann_id,
                tag=str(ev["tag"]) if ev.get("tag") is not None else None,
                run_id=ev.get("run_id") if isinstance(ev.get("run_id"), str) else None,
                segment_id=str(ev.get("segment_id", "unknown")),
                cluster_label=ev.get("cluster_label")
                if isinstance(ev.get("cluster_label"), str)
                else None,
                membership_proven=ev.get("membership_proven") is True,
                words=normalize_words(ev.get("words")),
            )
        )

    return source_sha256, entries


def source_entry_anchors(transcript_bytes: bytes) -> dict:
    """Bind C journal line hashes to original canonical document entry anchors."""
    from .recording_document import compute_digest, compute_entry_digest

    result = {}
    for index, raw in enumerate(transcript_bytes.splitlines(keepends=True)):
        if not raw.strip():
            continue
        event = json.loads(raw)
        if event.get("type") == "transcript":
            result[f"line_{index}"] = {
                "source_digest": compute_entry_digest(event),
                "raw_line_digest": compute_digest(raw),
            }
    return result


def display_segments_of(source: str) -> dict:
    """Map each event digest to its 1-based display segment (pure)."""
    from .recording_document import compute_entry_digest

    result, segment = {}, 1
    for line in source.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        if event.get("type") == "segment_boundary":
            segment += 1
        result[compute_entry_digest(event)] = segment
    return result


def load_display_evidence(
    session_dir: Path,
    *,
    audio_import_receipt: dict | None = None,
    entries: list | None = None,
    verification_cache=None,
    phone_admission_evidence: dict | None = None,
    phone_index_snapshot=None,
) -> dict:
    """Load legacy display inputs without promoting them to membership evidence."""
    from .recording_audio_import_document import (
        audio_import_display_evidence,
        resolve_audio_import_receipt,
    )

    receipt = resolve_audio_import_receipt(session_dir, audio_import_receipt)
    if receipt is not None:
        return audio_import_display_evidence(session_dir, receipt)
    if (session_dir / "phone_import.json").exists() or (
        session_dir / "phone_import.json"
    ).is_symlink():
        from .phone_import_speaker_evidence import (
            project_phone_import_speaker_evidence,
        )

        if entries is None:
            source_bytes = _read_file_safe(
                session_dir / "transcript.jsonl", MAX_DOCUMENT_BYTES
            )
            _source_sha256, entries = parse_source_entries(source_bytes)
        _bound_entries, evidence = project_phone_import_speaker_evidence(
            session_dir,
            entries,
            verification_cache=verification_cache,
            admission_evidence=phone_admission_evidence,
            phone_index_snapshot=phone_index_snapshot,
        )
        return evidence
    journal = ARCHIVE_TURN_SPANS.at(session_dir)
    if journal.exists() or journal.is_symlink():
        from .poststop_speaker_reconciliation import reconcile_recording

        receipt = reconcile_recording(session_dir, session_dir.name)
        # Qualified-clock recordings never use legacy elapsed/nearest/ordinal
        # diarization display fallback when exact membership is unavailable.
        return {
            "display_segments": {},
            "sidecars": {},
            "segment_map_present": True,
            "poststop_reconciliation": receipt,
        }
    source = _read_file_safe(session_dir / "transcript.jsonl").decode("utf-8")
    display_segments = display_segments_of(source)
    sidecars = {}
    paths = sorted(
        state_glob(
            session_dir,
            "diarization_*.json",  # layout-ok: inside: family glob
        )
    )
    if len(paths) > 256:
        raise DocumentCapacityError("too many diarization display sidecars")
    for path in paths:
        stem = path.stem
        parts = stem.split("_seg")
        channel = parts[0].partition("_")[2]
        if channel not in {"mic", "sys"}:
            continue
        try:
            seg = int(parts[1]) if len(parts) == 2 else 1
            data = json.loads(_read_file_safe(path))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        key = str(seg)
        if key not in sidecars or channel == "sys":
            sidecars[key] = data
    return {
        "display_segments": display_segments,
        "sidecars": sidecars,
        "segment_map_present": SPEAKERS_SEGMENTS.at(session_dir).exists(),
    }
