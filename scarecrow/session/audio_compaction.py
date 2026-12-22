"""Verified sample-exact WAV-to-FLAC compaction for finished raw archive assets.

The only permitted WAV deletion: a WAV is unlinked only after a fresh FLAC
re-decodes to the exact same PCM bytes and the WAV is still the hashed file.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import stat
from dataclasses import dataclass
from pathlib import Path

import soundfile as sf

from scarecrow.atomic_io import fsync_directory, full_fsync, rename_noreplace
from scarecrow.recording_document import RecordingDocumentError
from scarecrow.recording_document_io import _identity, _read_file_safe
from scarecrow.session.archive_asset_files import SUPPORT_ASSET_RE
from scarecrow.session.archive_spans import (
    ASSET_RE,
    ArchiveSpanError,
    load_archive_spans,
)
from scarecrow.session.audio_layout import is_never_produced_stub
from scarecrow.session.wav_extent import header_covers_file
from scarecrow.session_layout import (
    ARCHIVE_SPANS,
    ARCHIVE_TURN_SPANS_INCOMPLETE,
    AUDIO_COMPACTION,
    AUDIO_COMPACTION_DIR,
    NATIVE_DECISIONS,
    LayoutInTransitionError,
    audio_asset_dir,
    recording_entries,
    state_dir,
)

logger = logging.getLogger(__name__)

# Name aliases kept for test imports; paths go through session_layout.
WORK_DIR_NAME = AUDIO_COMPACTION_DIR.name
RECORD_NAME = AUDIO_COMPACTION.name
RECORD_SCHEMA = "scarecrow.audio_compaction.v1"
_LIFECYCLE_MARKERS = (".active", ".resume", ".discarded", ".incomplete")
_PHONE_IMPORT_NAMES = ("phone_import.json", "iphone_events.jsonl")
UNFINISHED_SUFFIXES = (".incomplete", ".partial", ".tmp")
_SUPPORTED_SUBTYPES = ("PCM_16", "PCM_24")
_READ_BLOCK_FRAMES = 1 << 16
_MAX_ASSET_BYTES = 16 * 1024**3
_MAX_RECORD_BYTES = 1024 * 1024
_ENTRY_KEYS = frozenset(
    ("original", "pcm_sha256", "frames", "sample_rate", "channels", "subtype", "flac")
)
_ORIGINAL_KEYS = frozenset(("sha256", "descriptor", "byte_count"))
_FLAC_KEYS = frozenset(("sha256", "byte_count"))


@dataclass(frozen=True)
class CompactionResult:
    """Outcome of one compaction attempt: compacted, skipped, and problems.

    Attributes:
        compacted: Asset ids whose WAV was replaced by a verified FLAC.
        skipped: Asset id to reason for untouched assets.
        problems: Asset id to reason for assets needing attention.
    """

    compacted: tuple[str, ...]
    skipped: dict[str, str]
    problems: dict[str, str]


def _hex64(value):
    """True for a lowercase 64-character hex digest string."""
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(c in "0123456789abcdef" for c in value)
    )


def _pinned_digest(path):
    """Hash whole regular-file bytes, fstat-fenced; ``(sha256, descriptor, size)``."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > _MAX_ASSET_BYTES:
            raise OSError("not a bounded regular file")
        digest = hashlib.sha256()
        total = 0
        while chunk := os.read(fd, 1 << 20):
            total += len(chunk)
            if total > before.st_size or total > _MAX_ASSET_BYTES:
                raise OSError("asset grew beyond its pinned size")
            digest.update(chunk)
        after = os.fstat(fd)
        if (
            total != before.st_size
            or _identity(before) != _identity(after)
            or _identity(before) != _identity(Path(path).lstat())
        ):
            raise OSError("asset changed during read")
        return digest.hexdigest(), list(_identity(before)), before.st_size
    finally:
        os.close(fd)


def _regular_file(path: Path) -> str | None:
    """Classify a path as "regular", "irregular", or None when absent."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return "irregular"
    return "regular" if stat.S_ISREG(info.st_mode) else "irregular"


def _capture_file(session, asset: str, suffix: str) -> Path:
    """Path of one audio asset: capture audio in the root, support audio as state."""
    return audio_asset_dir(Path(session), asset) / (asset + suffix)


def _candidate_assets(session):
    """Capture and support asset stems present as a WAV or FLAC file.

    Support audio (``aec_near_input*``, the microphone before echo cancellation)
    lives in the state directory. It is left out while a layout migration is in
    progress, which the eligibility check then refuses.
    """
    homes = [(session, ASSET_RE)]
    with contextlib.suppress(LayoutInTransitionError):
        homes.append((state_dir(session), SUPPORT_ASSET_RE))
    stems = set()
    for home, pattern in homes:
        try:
            names = os.listdir(home)
        except OSError:
            continue
        stems.update(
            name[: -len(suffix)]
            for name in names
            for suffix in (".wav", ".flac")
            if name.endswith(suffix) and pattern.fullmatch(name[: -len(suffix)])
        )
    return sorted(stems)


def _session_eligibility(session):
    """Return None when the recording may be compacted, else the refusal reason."""
    try:
        return _eligibility_refusal(session)
    except LayoutInTransitionError:
        return "layout migration in progress"


def _eligibility_refusal(session):
    """Refusal reason from the root and state-directory scans; raises mid-migration."""
    if session.is_symlink() or not session.is_dir():
        return "not a recording directory"
    if session.name.endswith("_phone"):
        return "phone import"
    for name in (*_LIFECYCLE_MARKERS, *_PHONE_IMPORT_NAMES):
        if os.path.lexists(session / name):
            return "phone import" if name in _PHONE_IMPORT_NAMES else f"marker {name}"
    decisions = NATIVE_DECISIONS.at(session)
    if decisions.is_symlink() or decisions.is_dir():
        try:
            names = os.listdir(decisions)
        except OSError:
            names = ("",)
        if decisions.is_symlink() or any(n.endswith(".json") for n in names):
            return "pending native decision"
    try:
        names = [entry.name for entry in recording_entries(session)]
    except OSError:
        return "session unreadable"
    if any(
        name.endswith(UNFINISHED_SUFFIXES)
        # A recovered recording keeps its turn journal's marker for good.
        and name != ARCHIVE_TURN_SPANS_INCOMPLETE.name  # layout-ok: name: scans both
        and not (
            name.endswith(".wav.incomplete")
            and is_never_produced_stub(session / name[: -len(".incomplete")])
        )
        for name in names
    ):
        return "unfinished audio marker"
    return None


def _encode_flac(wav_path, flac_path, info):
    """Stream-encode a WAV to a FLAC, hashing the source PCM; returns its hash."""
    dtype = "int16" if info.subtype == "PCM_16" else "int32"
    pcm = hashlib.sha256()
    with (
        sf.SoundFile(wav_path) as source,
        sf.SoundFile(
            flac_path,
            mode="w",
            samplerate=info.samplerate,
            channels=info.channels,
            format="FLAC",
            subtype=info.subtype,
        ) as target,
    ):
        while len(
            block := source.read(_READ_BLOCK_FRAMES, dtype=dtype, always_2d=True)
        ):
            pcm.update(block.tobytes())
            target.write(block)
    with open(flac_path, "rb") as handle:
        full_fsync(handle.fileno())
    fsync_directory(flac_path.parent)
    return pcm.hexdigest()


def _verify_flac(flac_path, source_info, pcm_sha256):
    """Reopen a work FLAC and require a sample-exact match with its source."""
    try:
        info = sf.info(flac_path)
        if (
            info.frames != source_info.frames
            or info.samplerate != source_info.samplerate
            or info.channels != source_info.channels
            or info.subtype != source_info.subtype
        ):
            return False
        dtype = "int16" if info.subtype == "PCM_16" else "int32"
        pcm = hashlib.sha256()
        with sf.SoundFile(flac_path) as source:
            while len(
                block := source.read(_READ_BLOCK_FRAMES, dtype=dtype, always_2d=True)
            ):
                pcm.update(block.tobytes())
    except (OSError, RuntimeError):
        return False
    return pcm.hexdigest() == pcm_sha256


def _valid_entry(entry):
    """Strictly validate one per-asset record entry (schema v1)."""
    if not isinstance(entry, dict) or set(entry) != _ENTRY_KEYS:
        return False
    original, flac = entry["original"], entry["flac"]
    if not isinstance(original, dict) or set(original) != _ORIGINAL_KEYS:
        return False
    if not isinstance(flac, dict) or set(flac) != _FLAC_KEYS:
        return False
    descriptor = original["descriptor"]
    return all(
        (
            _hex64(original["sha256"]),
            _hex64(entry["pcm_sha256"]),
            _hex64(flac["sha256"]),
            isinstance(entry["subtype"], str),
            isinstance(descriptor, list)
            and len(descriptor) == 5
            and all(type(value) is int for value in descriptor),
            all(type(entry[k]) is int for k in ("frames", "sample_rate", "channels")),
            type(original["byte_count"]) is int,
            type(flac["byte_count"]) is int,
        )
    )


def _load_record(session, *, missing=None):
    """Load and shape-check ``audio_compaction.json``; None when unusable.

    ``missing`` is returned only when the file does not exist, so a caller that
    will write can tell "no record yet" from "unreadable record, do not replace".
    """
    try:
        # Bounded, no-follow, regular-file read: this runs on every document load.
        value = json.loads(
            _read_file_safe(AUDIO_COMPACTION.at(session), _MAX_RECORD_BYTES)
        )
    except FileNotFoundError:
        return missing
    except (
        OSError,
        ValueError,
        RecursionError,
        RecordingDocumentError,
        LayoutInTransitionError,
    ):
        return None
    valid = isinstance(value, dict) and value.get("schema") == RECORD_SCHEMA
    valid = valid and isinstance(value.get("assets"), dict)
    valid = valid and isinstance(value.get("blocked"), dict)
    if not valid:
        return None
    return value


def _write_record(session, work, record):
    """Stage the record in the work dir, fsync, replace, fsync the session dir."""
    staged = work / "record.json.new"
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(json.dumps(record, sort_keys=True).encode("utf-8"))
        handle.flush()
        full_fsync(handle.fileno())
    os.replace(staged, AUDIO_COMPACTION.at(session))
    fsync_directory(state_dir(session))


def _place_flac(session: Path, work: Path, asset: str) -> None:
    """Rename the verified work FLAC beside its original WAV, exclusively."""
    flac = _capture_file(session, asset, ".flac")
    rename_noreplace(work / (asset + ".flac"), flac)
    fsync_directory(flac.parent)


def _same_file(path: Path, descriptor, *, fields: int = 5) -> bool:
    """True while ``path`` is still the regular file ``descriptor`` was taken from."""
    current = path.lstat()
    return (
        stat.S_ISREG(current.st_mode)
        and list(_identity(current))[:fields] == descriptor[:fields]
    )


def _unlink_wav(session: Path, asset: str, descriptor) -> None:
    """Delete the original WAV -- the only permitted WAV deletion -- durably.

    The file must still be the one that was hashed (same inode, size, times).
    """
    wav = _capture_file(session, asset, ".wav")
    if not _same_file(wav, descriptor):
        raise OSError("wav changed before deletion")
    os.unlink(wav)
    fsync_directory(wav.parent)


def _remove_work_directory(work):
    """Remove the work directory once every asset has ended."""
    with contextlib.suppress(OSError):
        for name in os.listdir(work):
            os.unlink(work / name)
        os.rmdir(work)


def _lock_work_directory(work):
    """Create the work directory and lock it exclusively, or None when busy."""
    fd = None
    try:
        work.mkdir(exist_ok=True)
        fd = os.open(work, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        locked = os.fstat(fd)
        current = os.stat(work, follow_symlinks=False)
    except OSError:
        if fd is not None:
            os.close(fd)
        return None
    if (locked.st_dev, locked.st_ino) != (current.st_dev, current.st_ino):
        os.close(fd)
        return None
    return fd


def _load_registry(session):
    """Load the archive registry for fresh encodes, or None when unavailable."""
    from scarecrow.poststop_speaker_reconciliation import archive_recording_id

    try:
        return load_archive_spans(session, archive_recording_id(session, session.name))
    except ArchiveSpanError:
        logger.warning("archive registry unavailable for compaction: %s", session.name)
        return None


def _block_asset(session, work, record, asset, reason):
    """Persist a blocked reason for a damaged asset; both files are kept."""
    record["blocked"][asset] = reason
    try:
        _write_record(session, work, record)
    except OSError as exc:
        return "problem", f"blocked record write failed: {exc}"
    logger.warning("audio compaction blocked %s in %s: %s", asset, session.name, reason)
    return "blocked", reason


def _process_asset(session, work, asset, registry, record, check, status, no_registry):
    """Finish or encode one asset: resume from the files, else fresh encode.

    ``no_registry`` is the opt-in for a recording that never had a registry:
    the header-against-file-size check replaces the registry cross-check.
    """
    wav = _capture_file(session, asset, ".wav")
    flac = _capture_file(session, asset, ".flac")
    entry = record["assets"].get(asset)
    if _regular_file(wav) is None:
        return "skipped", "no wav to compact"
    if is_never_produced_stub(wav):
        return "skipped", "never-produced stub"
    if _regular_file(flac) == "regular":
        if not _valid_entry(entry):
            return _block_asset(
                session, work, record, asset, "in-place flac without a valid record"
            )
        try:
            wav_sha256, wav_descriptor, _ = _pinned_digest(wav)
            flac_sha256, _, _ = _pinned_digest(flac)
        except OSError as exc:
            return _block_asset(session, work, record, asset, f"resume files: {exc}")
        if wav_sha256 != entry["original"]["sha256"]:
            return _block_asset(session, work, record, asset, "original wav changed")
        if flac_sha256 != entry["flac"]["sha256"]:
            return _block_asset(session, work, record, asset, "in-place flac changed")
        try:
            if check is not None:
                check()
        except Exception as exc:
            return "problem", f"check rejected: {exc}"
        if status is not None:
            status(f"Verifying {asset}")
        try:
            # The interrupted attempt may not have made the FLAC's entry durable.
            fsync_directory(flac.parent)
            _unlink_wav(session, asset, wav_descriptor)
        except OSError as exc:
            return "problem", f"wav unlink failed: {exc}"
        return "compacted", ""
    asset_entry = None
    if not no_registry:
        if registry is None:
            return "skipped", "registry unavailable"
        asset_entry = next(
            (item for item in registry["assets"] if item["audio_asset_id"] == asset),
            None,
        )
        if asset_entry is None or asset_entry["terminal_status"] != "complete":
            return "skipped", "asset not complete in registry"
    try:
        info = sf.info(wav)
    except (OSError, RuntimeError) as exc:
        return "skipped", f"wav unreadable: {exc}"
    if info.frames == 0:
        # A header-only segment has nothing to compress, and libsndfile
        # cannot reopen a zero-frame FLAC to verify it.
        return "skipped", "empty wav"
    if info.subtype not in _SUPPORTED_SUBTYPES or (
        asset_entry is not None
        and (
            info.frames != asset_entry["written_frames"]
            or info.samplerate != asset_entry["sample_rate"]
            or info.channels != len(asset_entry["channel_layout"])
        )
    ):
        return "skipped", "wav format mismatch"
    try:
        original_sha256, descriptor, byte_count = _pinned_digest(wav)
    except OSError as exc:
        return "problem", f"wav unreadable: {exc}"
    if asset_entry is None and not header_covers_file(wav, info, byte_count):
        return "skipped", "wav size does not match its header"
    with contextlib.suppress(FileNotFoundError):
        os.unlink(work / (asset + ".flac"))
    if status is not None:
        status(f"Compacting {asset}")
    try:
        work_flac = work / (asset + ".flac")
        pcm_sha256 = _encode_flac(wav, work_flac, info)
        # Hash first, verify, then require the same file: one FLAC is both.
        flac_sha256, flac_descriptor, flac_bytes = _pinned_digest(work_flac)
        if not _verify_flac(work_flac, info, pcm_sha256):
            return "problem", "flac verification failed"
        if not _same_file(work_flac, flac_descriptor):
            return "problem", "work flac changed during verification"
        if not _same_file(wav, descriptor):
            return "problem", "wav changed during encode"
        record["assets"][asset] = {
            "original": dict(
                sha256=original_sha256, descriptor=descriptor, byte_count=byte_count
            ),
            "pcm_sha256": pcm_sha256,
            "frames": info.frames,
            "sample_rate": info.samplerate,
            "channels": info.channels,
            "subtype": info.subtype,
            "flac": dict(sha256=flac_sha256, byte_count=flac_bytes),
        }
        _write_record(session, work, record)
        try:
            if check is not None:
                check()
        except Exception as exc:
            return "problem", f"check rejected: {exc}"
        _place_flac(session, work, asset)
        # A rename changes ctime only: device, inode, size and mtime must hold.
        if not _same_file(flac, flac_descriptor, fields=4):
            return "problem", "placed flac is not the verified file"
        try:
            if check is not None:
                check()
        except Exception as exc:
            return "problem", f"check rejected: {exc}"
        _unlink_wav(session, asset, descriptor)
    except (OSError, RuntimeError) as exc:
        return "problem", f"compaction failed: {exc}"
    return "compacted", ""


def _compact_locked(session, work, assets, check, status, allow_missing_registry):
    """Run one compaction attempt while holding the work-directory lock."""
    skipped, problems, compacted = {}, {}, []
    reason = _session_eligibility(session)
    record = _load_record(
        session, missing={"schema": RECORD_SCHEMA, "assets": {}, "blocked": {}}
    )
    if reason is None and record is None:
        reason = "compaction record unreadable"
    if reason is not None:
        _remove_work_directory(work)
        return CompactionResult((), {asset: reason for asset in assets}, {})
    registry = _load_registry(session) if assets else None
    # Only a recording that never had a registry; a damaged one stays refused.
    # Both layouts are checked: a stray state directory must not hide one.
    no_registry = (
        allow_missing_registry
        and registry is None
        and not any(
            os.path.lexists(session / name) for name in ARCHIVE_SPANS.relative_names()
        )
    )
    unfinished = False
    try:
        for asset in assets:
            if asset in record["blocked"]:
                skipped[asset] = "blocked"
                continue
            wav_state = _regular_file(_capture_file(session, asset, ".wav"))
            flac_state = _regular_file(_capture_file(session, asset, ".flac"))
            if wav_state is None and flac_state is None:
                skipped[asset] = "missing audio"
                continue
            if "irregular" in (wav_state, flac_state):
                if wav_state is None or flac_state is None:
                    skipped[asset] = "audio asset is not a regular file"
                    continue
                outcome, detail = _block_asset(
                    session, work, record, asset, "audio asset is not a regular file"
                )
                problems[asset] = detail
                unfinished = unfinished or outcome == "problem"
                continue
            outcome, detail = _process_asset(
                session, work, asset, registry, record, check, status, no_registry
            )
            if outcome == "compacted":
                compacted.append(asset)
            elif outcome == "skipped":
                skipped[asset] = detail
            else:
                problems[asset] = detail
                unfinished = unfinished or outcome == "problem"
    except BaseException:
        with contextlib.suppress(OSError):
            os.utime(work, None)
        raise
    if unfinished:
        with contextlib.suppress(OSError):
            os.utime(work, None)
    else:
        _remove_work_directory(work)
    return CompactionResult(tuple(compacted), skipped, problems)


def compact_recording(
    session_dir, *, check=None, status=None, allow_missing_registry=False
):
    """Compact one recording's raw WAV assets into verified FLACs, fail closed.

    An attempt locks ``.audio-compaction/`` exclusively for the whole call; a
    concurrent attempt sees every asset as ``busy``.

    Args:
        session_dir: The recording directory to compact.
        check: Optional guard called before the FLAC rename and the WAV unlink.
        status: Optional callable receiving short progress text.
        allow_missing_registry: Manual backlog runs only. Compact a recording
            that has no ``archive_spans.json`` at all, requiring the WAV header
            to account for the whole file instead. The automatic paths never
            pass it, and a registry that exists but fails to load still skips.

    Returns:
        A :class:`CompactionResult`; expected failures are reported, not raised.
    """
    session = Path(session_dir)
    assets = _candidate_assets(session)
    try:
        work = AUDIO_COMPACTION_DIR.at(session)
    except LayoutInTransitionError:
        reason = "layout migration in progress"
        return CompactionResult((), {asset: reason for asset in assets}, {})
    if not os.path.lexists(work):
        reason = _session_eligibility(session)
        if reason is None and not any(
            _regular_file(_capture_file(session, asset, ".wav")) for asset in assets
        ):
            reason = "no wav to compact"
        if reason is not None:
            return CompactionResult((), {asset: reason for asset in assets}, {})
    lock = _lock_work_directory(work)
    if lock is None:
        return CompactionResult((), {asset: "busy" for asset in assets}, {})
    try:
        return _compact_locked(
            session, work, assets, check, status, allow_missing_registry
        )
    finally:
        os.close(lock)


def original_input(session_dir, asset_id, flac_sha256):
    """Return the recorded original ``(sha256, descriptor)`` behind a FLAC.

    Args:
        session_dir: Recording directory holding ``audio_compaction.json``.
        asset_id: Raw asset stem whose original WAV was compacted.
        flac_sha256: SHA-256 of the current in-place FLAC bytes.

    Returns:
        The recorded pair only when a schema-valid entry for ``asset_id``
        names exactly ``flac_sha256``; else None.
    """
    record = _load_record(Path(session_dir))
    if record is None:
        return None
    entry = record["assets"].get(asset_id)
    if not _valid_entry(entry) or entry["flac"]["sha256"] != flac_sha256:
        return None
    return entry["original"]["sha256"], entry["original"]["descriptor"]


def resume_candidates(recordings_root, *, limit=1):
    """Recording directories with unfinished compaction, oldest attempt first.

    Args:
        recordings_root: Directory holding recording directories.
        limit: Maximum number of results.

    Returns:
        Children holding a non-symlink ``.audio-compaction/`` directory,
        ordered by its modification time, oldest first.
    """
    try:
        children = list(Path(recordings_root).iterdir())
    except OSError:
        return []
    found = []
    for child in children:
        if child.is_symlink() or not child.is_dir():
            continue
        with contextlib.suppress(OSError, LayoutInTransitionError):
            info = AUDIO_COMPACTION_DIR.at(child).lstat()
            if stat.S_ISDIR(info.st_mode):
                found.append((info.st_mtime_ns, child))
    found.sort()
    return [child for _, child in found[:limit]]
