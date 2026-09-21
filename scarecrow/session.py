"""Session management — timestamped directories and transcript files."""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import struct
import threading
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

import psutil

if TYPE_CHECKING:
    from scarecrow.config import Config

log = logging.getLogger(__name__)


def segment_wav_is_incomplete(wav_path: Path) -> bool:
    """True if a `.incomplete` marker sits next to *wav_path*.

    A marker present means the writer never durably closed the WAV.
    """
    return wav_path.with_name(wav_path.name + ".incomplete").exists()


def wav_is_durably_closed_and_readable(wav_path: Path) -> bool:
    """Return whether *wav_path* is a complete, structurally readable WAV.

    Recovery must not infer a completed capture from a plausible filename or a
    WAV header alone.  A sibling ``.incomplete``/``.partial`` sentinel wins,
    and the RIFF extent and every contained chunk must fit the actual file.
    This deliberately does not decode audio: it validates the durable
    container boundary before the normal pipeline performs its own decoding.
    """
    if (
        segment_wav_is_incomplete(wav_path)
        or wav_path.with_name(wav_path.name + ".partial").exists()
    ):
        return False
    try:
        size = wav_path.stat().st_size
        if size < 12:
            return False
        with wav_path.open("rb") as handle:
            header = handle.read(12)
            if len(header) != 12 or header[:4] != b"RIFF" or header[8:] != b"WAVE":
                return False
            if struct.unpack("<I", header[4:8])[0] + 8 != size:
                return False
            offset = 12
            has_format = False
            has_data = False
            while offset < size:
                chunk_header = handle.read(8)
                if len(chunk_header) != 8:
                    return False
                chunk_id = chunk_header[:4]
                chunk_size = struct.unpack("<I", chunk_header[4:])[0]
                data_end = offset + 8 + chunk_size
                padded_end = data_end + (chunk_size & 1)
                if data_end > size or padded_end > size:
                    return False
                if chunk_id == b"fmt ":
                    if chunk_size < 16:
                        return False
                    has_format = True
                elif chunk_id == b"data":
                    has_data = True
                handle.seek(chunk_size + (chunk_size & 1), os.SEEK_CUR)
                offset = padded_end
            return offset == size and has_format and has_data
    except OSError:
        return False


def durable_wav_capture_layout(session_dir: Path) -> tuple[int, bool] | None:
    """Return ``(segments, has_system_audio)`` for safe interrupted recovery.

    The complete WAV topology is derived only when the microphone segments are
    contiguous from one and every present system-audio segment matches it.
    Returning ``None`` is intentionally non-mutating: callers keep the
    interrupted row visible and ask for manual recovery.
    """
    mic_segments: set[int] = set()
    sys_segments: set[int] = set()
    mic_pattern = re.compile(r"audio(?:_seg([2-9][0-9]*))?\.wav\Z")
    sys_pattern = re.compile(r"audio_sys(?:_seg([2-9][0-9]*))?\.wav\Z")
    try:
        entries = list(session_dir.iterdir())
    except OSError:
        return None
    for entry in entries:
        if not entry.is_file():
            continue
        if match := mic_pattern.fullmatch(entry.name):
            mic_segments.add(int(match.group(1) or 1))
        elif match := sys_pattern.fullmatch(entry.name):
            sys_segments.add(int(match.group(1) or 1))
    if not mic_segments or mic_segments != set(range(1, max(mic_segments) + 1)):
        return None
    if sys_segments and sys_segments != mic_segments:
        return None
    for segment in mic_segments:
        name = "audio.wav" if segment == 1 else f"audio_seg{segment}.wav"
        if not wav_is_durably_closed_and_readable(session_dir / name):
            return None
    for segment in sys_segments:
        name = "audio_sys.wav" if segment == 1 else f"audio_sys_seg{segment}.wav"
        if not wav_is_durably_closed_and_readable(session_dir / name):
            return None
    return max(mic_segments), bool(sys_segments)


#: Phase-2 (post-exit) stages, stamped into the ``.active`` marker as each
#: begins. A *stale* marker (dead owner PID) carrying one of these names is a
#: post-processing run that never finished — see ``find_interrupted_sessions``.
#: A stale marker with no phase was interrupted during recording itself.
PHASE_COMPRESS = "compress"
PHASE_DIARIZE = "diarize"
PHASE_SUMMARIZE = "summarize"
PHASE_REVIEW = "review"
PHASE_AWAITING_DECISION = "awaiting-decision"

#: Human-readable recovery hint per phase, shown when a stale marker is found.
_PHASE_LABELS = {
    PHASE_COMPRESS: "compressing audio",
    PHASE_DIARIZE: "identifying speakers",
    PHASE_SUMMARIZE: "summarizing",
    PHASE_REVIEW: "rendering the summary",
    PHASE_AWAITING_DECISION: "awaiting a decision",
}


PID_START_GRACE_SECONDS = 5.0


def _this_process_create_time() -> float | None:
    """Owner process start time, or None if it cannot be read."""
    try:
        return psutil.Process().create_time()
    except (psutil.Error, OSError):
        return None


def read_active_marker(session_dir: Path) -> dict | None:
    """Parsed ``.active`` marker for *session_dir*, or None.

    None covers "no marker" and "unreadable/malformed marker" alike — both
    mean the same thing to every caller: there is no trustworthy liveness
    claim here. ``session_is_live`` treats an *existing but unreadable*
    marker as live (fail-safe) without going through this helper.
    """
    try:
        raw = (session_dir / ".active").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _atomic_active_marker(path: Path, data: dict) -> None:
    """Durably replace one active marker without exposing partial JSON."""
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temp.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, sort_keys=True, separators=(",", ":"))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def session_awaits_decision(session_dir: Path) -> bool:
    """True when a durable native decision, not background work, owns it."""
    marker = read_active_marker(session_dir)
    return marker is not None and marker.get("phase") == PHASE_AWAITING_DECISION


def session_is_live(session_dir: Path) -> bool:
    """True if the session's `.active` marker names a still-running owner.

    Liveness is the original process, not merely a live PID: the marker
    records the owner's process start time (``create_time``) so a reused
    PID cannot protect a crashed session. A live session stays live across
    wall-clock steps because that start time is a process identity, not
    the session's ISO ``start`` stamp.

    Fail-safe: an existing marker that cannot be read (permissions, I/O)
    is treated as live so cleanup/report cannot reclaim a session we
    cannot positively prove is dead. A missing marker is not live. A
    readable but malformed marker (truncated JSON, bad UTF-8, missing or
    non-positive PID) keeps the historical "not live" answer so recovery
    can still surface a damaged leftover. Mutation methods independently fail
    closed and will not overwrite or delete such a marker.

    This is the canonical implementation for INV-5; ``scripts/report.py``
    and ``scripts/cleanup.py`` re-export it rather than defining their
    own, so the in-app interrupted-session scan and the external tools
    can never disagree about what "live" means.
    """
    marker_path = session_dir / ".active"
    try:
        if not marker_path.exists():
            return False
    except OSError:
        return True

    try:
        raw = marker_path.read_text(encoding="utf-8")
    except OSError:
        return True  # exists but unreadable → protect
    except ValueError:
        return False  # malformed UTF-8 → interrupted/recoverable

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return False
    if not isinstance(data, dict):
        return False

    try:
        pid = int(data["pid"])
    except (KeyError, TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False  # dead PID → stale marker → cleanable
    except PermissionError:
        return True  # exists, owned by another user → live
    except OSError:
        return False

    try:
        current_ct = psutil.Process(pid).create_time()
    except psutil.NoSuchProcess:
        return False
    except (psutil.Error, OSError):
        return True  # cannot disprove identity → protect

    stored_raw = data.get("create_time")
    if not isinstance(stored_raw, bool) and isinstance(stored_raw, (int, float)):
        stored_ct = float(stored_raw)
        if current_ct == stored_ct:
            return True

    # A stored start time is a confirmer, not an accuser. psutil's macOS
    # create_time can shift across a wall-clock correction, so a mismatch
    # falls back to the file-time rule used for legacy markers. A process that
    # started after the marker was written cannot be the writer; otherwise the
    # safe answer is to keep protecting the session.
    try:
        marker_mtime = marker_path.stat().st_mtime
    except OSError:
        return True
    return current_ct <= marker_mtime + PID_START_GRACE_SECONDS


def find_interrupted_sessions(recordings_dir: Path) -> list[tuple[Path, str | None]]:
    """Interrupted sessions plus imported sessions awaiting a user decision.

    Returns ``(session_dir, phase)`` pairs, oldest first. ``phase`` is the
    post-exit stage that was in flight (see ``PHASE_*``), or None if the
    session was interrupted while still recording. ``awaiting-decision`` is
    returned even for a live owner because it is durable pending UI state,
    not evidence of damage.

    Detection deliberately infers from the ``.active`` marker rather than
    relying on a sentinel written *at* interrupt time: a ``kill -9`` or power
    loss never gets to run cleanup code, so any crash-path write is exactly
    the write that won't happen. Every field this reads is stamped on the
    normal path, ahead of the work it describes.
    """
    try:
        candidates = sorted(p for p in recordings_dir.iterdir() if p.is_dir())
    except FileNotFoundError:
        # First-ever launch: the recordings root is created lazily by the
        # first Session. "Nothing recorded yet" is a normal state, not a
        # failure, and logging it at ERROR with a traceback would put a
        # scary-looking non-event at the top of a fresh install's debug log.
        # Every OTHER OSError (permissions, unreadable mount) still goes to
        # log.exception — INV-6 requires those be surfaced, and silently
        # returning [] there would hide interrupted sessions rather than
        # report none.
        return []
    except OSError:
        log.exception("Could not scan %s for interrupted sessions", recordings_dir)
        return []

    interrupted: list[tuple[Path, str | None]] = []
    for session_dir in candidates:
        # Keyed on the marker *existing*, not on it parsing: a clean session
        # deletes it in ``release_active_marker()``, so a leftover file is the
        # signal regardless of whether its contents survived. A truncated
        # marker (interrupted mid-write) would otherwise read as "no marker"
        # and hide the very session most likely to be damaged.
        if not (session_dir / ".active").exists():
            continue
        # A native import waiting on the user is intentionally durable across
        # relaunch.  Surface it even when its original supervisor is still
        # alive; it is pending work, not a damaged/in-progress recording.
        if session_is_live(session_dir) and not session_awaits_decision(session_dir):
            continue
        data = read_active_marker(session_dir) or {}
        phase = data.get("phase")
        interrupted.append((session_dir, phase if isinstance(phase, str) else None))
    return interrupted


def describe_interruption(phase: str | None) -> str:
    """Short human phrase for what a stale marker's *phase* was doing."""
    if phase is None:
        return "while recording"
    return f"while {_PHASE_LABELS.get(phase, phase)}"


def resolve_audio_path(session_dir: Path, channel: str, segment: int) -> Path | None:
    """Canonical audio file for (channel, segment): a complete `.flac` if
    present, else the `.wav`.

    Never returns an in-progress `.flac.tmp`. Returns None if neither exists.
    `channel` is "mic" or "sys"; `segment` is 1-based.
    """
    if channel == "mic":
        stem = "audio" if segment == 1 else f"audio_seg{segment}"
    elif channel == "sys":
        stem = "audio_sys" if segment == 1 else f"audio_sys_seg{segment}"
    else:
        raise ValueError(f"Unknown channel: {channel!r}")

    flac_path = session_dir / f"{stem}.flac"
    if flac_path.exists():
        return flac_path
    wav_path = session_dir / f"{stem}.wav"
    if wav_path.exists():
        return wav_path
    return None


class Session:
    """Manages a recording session's files."""

    def __init__(
        self,
        base_dir: Path | None = None,
        *,
        cfg: Config | None = None,
        name: str | None = None,
    ) -> None:
        if base_dir is None:
            if cfg is not None:
                base_dir = cfg.DEFAULT_RECORDINGS_DIR
            else:
                base_dir = Path("recordings")

        # ``now`` remains the real creation moment, used below for the
        # session_start event + active-marker timestamps (audit records of when
        # the session was actually created).
        now = datetime.now()
        # Single source of truth for the session's directory *name*. The caller
        # (``ScarecrowApp`` via ``__main__``) generates the launch timestamp
        # ONCE and threads it in as ``name`` so the startup banner's advertised
        # path matches the directory actually created here. Without a shared
        # value the banner computes its own ``datetime.now()`` and this __init__
        # computes another, so the two race across a second boundary and the
        # banner advertises a path that never gets made. ``name=None`` (the
        # default, e.g. tests / direct construction) preserves the original
        # behavior of stamping the creation time into the basename. ``name``
        # must be a single path component (no separators) — it is the sole
        # directory basename.
        base = name if name is not None else now.strftime("%Y-%m-%d_%H-%M-%S")
        session_dir = base_dir / base
        counter = 1
        while True:
            try:
                session_dir.mkdir(parents=True, exist_ok=False)
                break
            except FileExistsError:
                counter += 1
                session_dir = base_dir / f"{base}-{counter}"
        # mkdir(parents=True) may have just created base_dir (the recordings
        # root) too. chmod both EXPLICITLY — mkdir's default mode is subject
        # to umask, which can leave these group/world-readable even though
        # they hold raw audio and transcripts. Idempotent and cheap to repeat
        # on every session.
        with contextlib.suppress(OSError):
            os.chmod(base_dir, 0o700)
        try:
            os.chmod(session_dir, 0o700)
        except OSError:
            # Filesystems without Unix permission bits (exFAT USB, some
            # network mounts) can't chmod. Degrade to default perms with a
            # visible warning rather than blocking recording entirely — a
            # crash here would mean no session at all.
            log.warning(
                "Could not restrict permissions on session dir %s "
                "(recording continues with default perms)",
                session_dir,
                exc_info=True,
            )
        self._session_dir = session_dir

        self._transcript_file = None
        # Every canonical session mutation shares this lock.  In particular,
        # rename/finalize can never close the JSONL handle between an
        # append's write and flush.
        self._mutation_lock = threading.RLock()
        self._finalized = False
        self._write_failed: bool = False
        self._pending_name: str | None = None
        self._pending_slug: str | None = None
        self.append_event(
            {
                "type": "session_start",
                "schema_version": 1,
                "timestamp": now.isoformat(timespec="seconds"),
                "session_dir": str(self._session_dir),
            }
        )
        with contextlib.suppress(OSError):
            marker = {
                "pid": os.getpid(),
                "start": now.isoformat(timespec="seconds"),
                "owner": "local-capture",
            }
            create_time = _this_process_create_time()
            if create_time is not None:
                marker["create_time"] = create_time
            _atomic_active_marker(self.active_marker_path, marker)

    @classmethod
    def open_existing(cls, session_dir: Path) -> Session:
        """Open a durably closed session without creating or appending files."""
        instance = cls.__new__(cls)
        instance._session_dir = Path(session_dir)
        instance._transcript_file = None
        instance._mutation_lock = threading.RLock()
        instance._finalized = True
        instance._write_failed = False
        instance._pending_name = None
        instance._pending_slug = None
        return instance

    @property
    def session_dir(self) -> Path:
        """Returns the session directory."""
        return self._session_dir

    @property
    def audio_path(self) -> Path:
        """Returns path to audio.wav in session dir."""
        return self._session_dir / "audio.wav"

    @property
    def audio_sys_path(self) -> Path:
        """Returns path to system audio WAV in session dir."""
        return self._session_dir / "audio_sys.wav"

    def audio_path_for_segment(self, n: int) -> Path:
        """Return audio WAV path for segment *n* (1-based)."""
        if n == 1:
            return self._session_dir / "audio.wav"
        return self._session_dir / f"audio_seg{n}.wav"

    def audio_sys_path_for_segment(self, n: int) -> Path:
        """Return sys-audio WAV path for segment *n* (1-based)."""
        if n == 1:
            return self._session_dir / "audio_sys.wav"
        return self._session_dir / f"audio_sys_seg{n}.wav"

    @property
    def final_audio_path(self) -> Path:
        """Returns the audio file path — FLAC if compressed, WAV otherwise."""
        return resolve_audio_path(self._session_dir, "mic", 1) or self.audio_path

    @property
    def transcript_path(self) -> Path:
        """Returns path to transcript.jsonl in session dir."""
        return self._session_dir / "transcript.jsonl"

    @property
    def active_marker_path(self) -> Path:
        """Returns path to the .active liveness marker in session dir."""
        return self._session_dir / ".active"

    @property
    def write_failed(self) -> bool:
        """True if a transcript write has failed (e.g. disk full)."""
        return self._write_failed

    def append_event(self, event: dict) -> None:
        """Appends a JSON event to transcript.jsonl, flushes immediately."""
        with self._mutation_lock:
            if self._finalized or self._write_failed:
                return
            try:
                if self._transcript_file is None:
                    self._transcript_file = self.transcript_path.open(
                        "a", encoding="utf-8"
                    )
                self._transcript_file.write(json.dumps(event) + "\n")
                self._transcript_file.flush()
            except (OSError, ValueError):
                log.exception("Failed to write to transcript file")
                self._write_failed = True

    def force_flush(self) -> None:
        """Durably flush the current JSONL handle without finalizing it."""
        with self._mutation_lock:
            if self._write_failed:
                raise OSError("session transcript is unavailable")
            if self._transcript_file is None:
                return
            try:
                self._transcript_file.flush()
                os.fsync(self._transcript_file.fileno())
            except (OSError, ValueError) as exc:
                self._write_failed = True
                raise OSError("could not flush session transcript") from exc

    def rename(self, name: str) -> None:
        """Rename the session directory by appending a slugified name."""
        with self._mutation_lock:
            self._rename_locked(name)

    def _rename_locked(self, name: str) -> None:
        slug = self._slugify(name)
        if not slug:
            return

        # Close transcript file before rename
        if self._transcript_file is not None:
            self._transcript_file.flush()
            self._transcript_file.close()
            self._transcript_file = None

        # Rename directory — always build from the timestamp prefix so
        # repeated /mn commands replace the slug instead of appending.
        dir_name = self._session_dir.name
        # Timestamp prefix is always YYYY-MM-DD_HH-MM-SS (19 chars)
        timestamp_prefix = dir_name[:19]
        new_name = f"{timestamp_prefix}_{slug}"
        new_dir = self._session_dir.parent / new_name
        if new_dir == self._session_dir:
            return
        self._session_dir.rename(new_dir)
        self._session_dir = new_dir

        # Write rename event (lazy open will reopen transcript at new path)
        self.append_event(
            {
                "type": "session_renamed",
                "timestamp": datetime.now().isoformat(timespec="seconds"),
                "name": name,
                "slug": slug,
                "session_dir": str(self._session_dir),
            }
        )

    @staticmethod
    def _slugify(name: str) -> str:
        """Slug logic shared by ``rename()`` and ``set_pending_name()``."""
        slug = re.sub(r"[^a-z0-9-]", "", name.lower().replace(" ", "-"))
        return re.sub(r"-+", "-", slug).strip("-")[:60]

    def set_pending_name(self, name: str | None) -> None:
        """Record *name* to be applied at ``finalize_rename()`` time.

        Deliberately does NOT move the session directory — the live
        directory must never move while a writer may still be appending to
        it (INV-5). Call sites that used to invoke ``rename()`` mid-session
        (e.g. the ``/mn`` command) now call this instead, and the actual
        move happens once via ``finalize_rename()`` after recording has
        durably stopped. A later call replaces the pending name rather than
        stacking, mirroring ``rename()``'s "twice replaces the slug"
        behavior.  Passing ``None`` clears a previously pending name after its
        active Name annotation is deleted.
        """
        with self._mutation_lock:
            if name is None:
                self._pending_name = None
                self._pending_slug = None
                return
            slug = self._slugify(name)
            if not slug:
                return
            self._pending_name = name
            self._pending_slug = slug

    def finalize_rename(self) -> None:
        """Apply a name set via ``set_pending_name()``, moving the session
        directory now that recording has durably stopped.

        No-op if no rename is pending. This performs the same directory
        move ``rename()`` does inline, deferred to finalize time so nothing
        ever moves the live directory out from under an open writer
        (INV-5). Must run before ``release_active_marker()`` so external
        tools (``scripts/cleanup.py``, ``scripts/report.py``) still see the
        ``.active`` marker — and therefore leave the directory alone — for
        the duration of the move.
        """
        with self._mutation_lock:
            self._finalize_rename_locked()

    def _finalize_rename_locked(self) -> None:
        if self._pending_slug is None:
            return
        slug = self._pending_slug
        name = self._pending_name
        self._pending_slug = None
        self._pending_name = None

        # Close the transcript handle before the move, if a caller still
        # has it open — mirrors rename()'s behavior for the still-live
        # case. In the normal flow finalize_rename() runs after finalize()
        # has already closed it.
        transcript_was_live = self._transcript_file is not None and not self._finalized
        if self._transcript_file is not None:
            self._transcript_file.flush()
            self._transcript_file.close()
            self._transcript_file = None

        dir_name = self._session_dir.name
        # Timestamp prefix is always YYYY-MM-DD_HH-MM-SS (19 chars)
        timestamp_prefix = dir_name[:19]
        new_name = f"{timestamp_prefix}_{slug}"
        new_dir = self._session_dir.parent / new_name
        if new_dir == self._session_dir:
            return
        self._session_dir.rename(new_dir)
        self._session_dir = new_dir

        event = {
            "type": "session_renamed",
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "name": name,
            "slug": slug,
            "session_dir": str(self._session_dir),
        }
        if transcript_was_live:
            # Lazy reopen (via append_event) picks the transcript back up
            # at the new path, same as rename()'s live-session path.
            self.append_event(event)
        else:
            # append_event() no-ops once finalize() has run — the normal
            # case, since finalize_rename() runs during phase-2
            # post-processing, after phase-1 finalize() already closed the
            # transcript. Write the event directly so the rename is still
            # recorded even though the session is no longer "live".
            try:
                with self.transcript_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(event) + "\n")
            except OSError:
                log.exception(
                    "Failed to write session_renamed event to transcript file"
                )

    def _compress_wav_to_flac(
        self, wav_path: Path, flac_path: Path, *, streaming: bool
    ) -> Path | None:
        """Compress *wav_path* to *flac_path*, atomically.

        Writes to a `.tmp` sibling of *flac_path* first, then commits it into
        place with `os.replace` (atomic on POSIX and Windows) before removing
        the WAV. This guarantees that an interruption (Ctrl+C / crash / OSError)
        mid-write can only ever leave a stray `.tmp` file behind — never a
        truncated `.flac` that could shadow a good `.wav` (INV-6). The WAV is
        only unlinked *after* the atomic replace succeeds.

        Set *streaming* for block-wise I/O (large sys-audio files); leave it
        unset for a full in-memory read/write (small mic files).
        """
        import soundfile as sf

        tmp_path = flac_path.with_name(flac_path.name + ".tmp")
        try:
            if streaming:
                info = sf.info(wav_path)
                with (
                    sf.SoundFile(wav_path) as src,
                    sf.SoundFile(
                        tmp_path,
                        "w",
                        samplerate=info.samplerate,
                        channels=info.channels,
                        format="FLAC",
                    ) as dst,
                ):
                    while True:
                        chunk = src.read(frames=65536)
                        if len(chunk) == 0:
                            break
                        dst.write(chunk)
            else:
                data, samplerate = sf.read(wav_path)
                sf.write(tmp_path, data, samplerate, format="FLAC")

            os.replace(tmp_path, flac_path)
            with contextlib.suppress(OSError):
                wav_path.unlink()
            log.info("Compressed %s → %s", wav_path.name, flac_path.name)
            return flac_path
        except Exception:
            log.exception("Failed to compress %s to FLAC", wav_path.name)
            return None
        finally:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)

    def compress_audio(self) -> Path | None:
        """Compress audio.wav to audio.flac (lossless).

        Returns FLAC path or None on failure.

        Note: reads the entire WAV into memory for compression. For a 2-hour
        session at 48kHz mono, this is ~690 MB. Acceptable on current hardware
        but could be switched to streaming compression if needed.
        """
        wav_path = self.audio_path
        if not wav_path.exists():
            return None

        flac_path = wav_path.with_suffix(".flac")
        return self._compress_wav_to_flac(wav_path, flac_path, streaming=False)

    def compress_sys_audio(self) -> Path | None:
        """Compress audio_sys.wav → audio_sys.flac using streaming read/write.

        The current writer produces mono at the aggregate's rate.  Streaming
        compression preserves that metadata and continues to read legacy
        stereo system-audio sessions without assuming a channel count.
        """
        sys_wav = self.audio_sys_path
        if not sys_wav.exists():
            return None

        sys_flac = sys_wav.with_suffix(".flac")
        return self._compress_wav_to_flac(sys_wav, sys_flac, streaming=True)

    def compress_audio_segment(self, n: int) -> Path | None:
        """Compress audio for segment *n* to FLAC."""
        wav_path = self.audio_path_for_segment(n)
        if not wav_path.exists():
            return None
        if segment_wav_is_incomplete(wav_path):
            log.error(
                "Segment %d audio was not durably closed (.incomplete marker present); "
                "refusing to compress a partial WAV — preserving raw data as .partial",
                n,
            )
            partial = wav_path.with_name(wav_path.name + ".partial")
            with contextlib.suppress(OSError):
                wav_path.replace(partial)
            return None
        flac_path = wav_path.with_suffix(".flac")
        return self._compress_wav_to_flac(wav_path, flac_path, streaming=False)

    def compress_sys_audio_segment(self, n: int) -> Path | None:
        """Compress mono or legacy stereo sys audio segment *n* to FLAC."""
        wav_path = self.audio_sys_path_for_segment(n)
        if not wav_path.exists():
            return None
        if segment_wav_is_incomplete(wav_path):
            log.error(
                "Segment %d audio was not durably closed (.incomplete marker present); "
                "refusing to compress a partial WAV — preserving raw data as .partial",
                n,
            )
            partial = wav_path.with_name(wav_path.name + ".partial")
            with contextlib.suppress(OSError):
                wav_path.replace(partial)
            return None
        flac_path = wav_path.with_suffix(".flac")
        return self._compress_wav_to_flac(wav_path, flac_path, streaming=True)

    def write_segment_boundary(self, segment: int, elapsed: int) -> None:
        """Write a segment_boundary event to the transcript."""
        self.append_event(
            {
                "type": "segment_boundary",
                "segment": segment,
                "elapsed": elapsed,
                "timestamp": datetime.now().isoformat(timespec="seconds"),
            }
        )

    def write_end_header(self) -> None:
        """Write session end timestamp to transcript."""
        ts = datetime.now().isoformat(timespec="seconds")
        self.append_event({"type": "session_end", "timestamp": ts})

    def finalize(self) -> None:
        """Closes any open file handles (phase-1 / TUI-shutdown teardown).

        Deliberately does NOT release the ``.active`` liveness marker — a
        session's phase-2 post-processing (compress/diarize/summarize, see
        ``ScarecrowApp.post_exit_cleanup``) can still be running after this
        returns, and ``scripts/cleanup.py`` / ``scripts/report.py`` must keep
        treating the session as live until that work finishes (INV-5). Call
        ``release_active_marker()`` once phase-2 has actually completed (or
        been skipped for good, e.g. a discard).
        """
        with self._mutation_lock:
            self._finalized = True
            if self._transcript_file is not None:
                self._transcript_file.close()
                self._transcript_file = None

    def stamp_active_phase(self, phase: str) -> None:
        """Record which phase-2 stage is starting, in the ``.active`` marker.

        Called on the normal path immediately *before* each stage runs, so a
        stale marker names the stage that was in flight when the owner died
        (``find_interrupted_sessions``). Best-effort and never raises: this is
        diagnostics, and a failure to stamp must not take down the pipeline
        stage it was about to describe.

        Rewrites the whole marker rather than patching it, preserving ``pid``,
        ``start``, and ``create_time`` so ``session_is_live()`` — and therefore
        INV-5's protection of this directory — keeps working across the rewrite.
        """
        with self._mutation_lock:
            marker_exists = self.active_marker_path.exists()
            data = read_active_marker(self.active_marker_path.parent)
            if marker_exists and data is None:
                return
            data = data or {}
            if data.get("owner") not in {None, "local-capture"}:
                return
            if "create_time" not in data:
                create_time = _this_process_create_time()
                if create_time is not None:
                    data["create_time"] = create_time
            data.update(
                {
                    "pid": data.get("pid", os.getpid()),
                    "phase": phase,
                    "phase_start": datetime.now().isoformat(timespec="seconds"),
                }
            )
            with contextlib.suppress(OSError, TypeError, ValueError):
                _atomic_active_marker(self.active_marker_path, data)

    def adopt_stale_active_marker(self, expected_marker: dict) -> bool:
        """Atomically adopt one unchanged, stale local-capture marker.

        Recovery callers must pass the marker they inspected while selecting
        the session.  Adoption fails closed if that marker is live, malformed,
        unreadable, or changed before the atomic replacement.  Only the
        process identity fields are replaced; phase, checkpoint, and unknown
        metadata remain intact.
        """
        with self._mutation_lock:
            path = self.active_marker_path
            claim_path = path.with_name(".active.claim.lock")
            try:
                claim_handle = claim_path.open("a+")
            except OSError:
                return False
            with claim_handle:
                try:
                    # The sidecar inode is stable: contenders lock it rather
                    # than the marker inode replaced by successful adoption.
                    # The kernel releases this advisory claim on close or
                    # process death.
                    fcntl.flock(claim_handle.fileno(), fcntl.LOCK_EX)
                    original_raw = path.read_text(encoding="utf-8")
                    data = json.loads(original_raw)
                except (OSError, ValueError, json.JSONDecodeError):
                    return False
                try:
                    if not isinstance(data, dict) or data != expected_marker:
                        return False
                    if data.get("owner") != "local-capture" or session_is_live(
                        self.session_dir
                    ):
                        return False
                    create_time = _this_process_create_time()
                    if create_time is None:
                        return False

                    adopted = dict(data)
                    adopted["pid"] = os.getpid()
                    adopted["create_time"] = create_time
                    temp = path.with_name(f".{path.name}.{os.getpid()}.adopt.tmp")
                    try:
                        with temp.open("x", encoding="utf-8") as handle:
                            json.dump(
                                adopted,
                                handle,
                                sort_keys=True,
                                separators=(",", ":"),
                            )
                            handle.flush()
                            os.fsync(handle.fileno())
                        # Revalidate under the stable cross-process claim.
                        if path.read_text(encoding="utf-8") != original_raw:
                            return False
                        os.replace(temp, path)
                    except (FileExistsError, OSError, TypeError, ValueError):
                        return False
                    finally:
                        with contextlib.suppress(OSError):
                            temp.unlink(missing_ok=True)
                    return session_is_live(self.session_dir)
                finally:
                    with contextlib.suppress(OSError):
                        fcntl.flock(claim_handle.fileno(), fcntl.LOCK_UN)

    def update_active_metadata(self, **updates: object) -> bool:
        """Atomically update a truthful local marker, preserving unknown keys."""
        with self._mutation_lock:
            marker_exists = self.active_marker_path.exists()
            data = read_active_marker(self.active_marker_path.parent)
            if not marker_exists or data is None:
                return False
            if data.get("owner") not in {None, "local-capture"}:
                return False
            data.update(updates)
            try:
                _atomic_active_marker(self.active_marker_path, data)
            except (OSError, TypeError, ValueError):
                return False
            return True

    def release_active_marker(self) -> None:
        """Removes the ``.active`` liveness marker.

        Only call this once nothing further will read or write the session
        directory as "live" — i.e. after phase-2 post-processing has
        finished (or on a discard/error path that guarantees phase-2 will
        never run). Removing it earlier lets external tools
        (``scripts/cleanup.py``, ``scripts/report.py``) move or roll up a
        session that's still being written to (INV-5).
        """
        with self._mutation_lock, contextlib.suppress(OSError):
            if not self.active_marker_path.exists():
                return
            marker = read_active_marker(self.active_marker_path.parent)
            if marker is None or marker.get("owner") not in {None, "local-capture"}:
                return
            self.active_marker_path.unlink(missing_ok=True)
