"""
Active-session phase constants/labels, process-liveness checks, active-marker read/write
helpers, interrupted-session discovery, and the Session phase/active-marker mixin
(SessionMarkerMixin).
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import stat
from pathlib import Path

import psutil

from scarecrow.atomic_io import atomic_write_bytes, fsync_directory, full_fsync
from scarecrow.session_layout import (
    NATIVE_DECISIONS,
    NATIVE_PIPELINE,
    NATIVE_PROCESSING_CONTROL,
    LayoutInTransitionError,
    open_state_dir_fd,
)

from . import audio_layout
from .audio_layout import log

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
    from .rename_handoff import RecordingFence

    with RecordingFence(path.parent.parent).admission(path.parent.name):
        _replace_active_marker(path, data)


def _replace_active_marker(path: Path, data: dict) -> None:
    """Replace after root admission; callers retain their session mutation lock."""
    atomic_write_bytes(
        path, json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    )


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


class SessionMarkerMixin:
    """
    Active-session phase constants/labels, process-liveness checks, active-marker
    read/write helpers, interrupted-session discovery, and the Session phase/active-
    marker mixin (SessionMarkerMixin).
    """

    @property
    def active_marker_path(self) -> Path:
        """Returns path to the .active liveness marker in session dir."""
        return self._session_dir / ".active"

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
                    "phase_start": audio_layout.datetime.now().isoformat(
                        timespec="seconds"
                    ),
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
                            full_fsync(handle.fileno())
                        # Revalidate under the stable cross-process claim.
                        if path.read_text(encoding="utf-8") != original_raw:
                            return False
                        os.replace(temp, path)
                        # Adoption is already visible; a failed fence must not
                        # report it as refused.
                        with contextlib.suppress(OSError):
                            fsync_directory(path.parent)
                    except (FileExistsError, OSError, TypeError, ValueError):
                        return False
                    finally:
                        with contextlib.suppress(OSError):
                            temp.unlink(missing_ok=True)
                    return session_is_live(self.session_dir)
                finally:
                    with contextlib.suppress(OSError):
                        fcntl.flock(claim_handle.fileno(), fcntl.LOCK_UN)

    def claim_legacy_reprocessing_marker(self, original: bytes) -> bytes | None:
        """Claim exact stale legacy evidence only for explicit reprocessing."""
        try:
            data = json.loads(original)
            create_time = _this_process_create_time()
            if (
                not isinstance(data, dict)
                or type(data.get("pid")) is not int
                or data["pid"] <= 0
                or data.get("owner") is not None
                or data.get("phase") not in {None, *_PHASE_LABELS}
                or create_time is None
            ):
                return None
            adopted = dict(data)
            adopted.update(
                owner="local-capture",
                pid=os.getpid(),
                create_time=create_time,
                phase=PHASE_COMPRESS,
                legacy_reprocessing={
                    "original_marker_digest": hashlib.sha256(original).hexdigest(),
                    "previous_phase": data.get("phase"),
                },
            )
            claimed = json.dumps(
                adopted, sort_keys=True, separators=(",", ":")
            ).encode()
            return claimed if self._replace_legacy_marker(original, claimed) else None
        except (ValueError, TypeError):
            return None

    def rollback_legacy_reprocessing_marker(
        self, original: bytes, claimed: bytes, checkpoint: bytes | None
    ) -> bool:
        """Restore failed startup only while this exact claim is still ours."""
        try:
            data = json.loads(claimed)
            if (
                data.get("owner") != "local-capture"
                or data.get("pid") != os.getpid()
                or data.get("create_time") != _this_process_create_time()
            ):
                return False
        except (ValueError, TypeError, AttributeError):
            return False
        return self._replace_legacy_marker(
            claimed, original, rollback=True, checkpoint=checkpoint
        )

    def _replace_legacy_marker(
        self, expected: bytes, replacement: bytes, *, rollback=False, checkpoint=None
    ) -> bool:
        """Pin regular files and serialize legacy claim/rollback across processes."""
        with self._mutation_lock:
            directory = state_fd = lock_fd = None
            created_temporary = False
            temporary = f".active.{os.getpid()}.legacy.tmp"
            pipeline = NATIVE_PIPELINE.name  # layout-ok: name: leaf for state-dir fd
            try:
                directory = os.open(
                    self.session_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                )
                # Native evidence lives in the state directory (the root itself
                # when flat); the root keeps the marker, lock and import names.
                state_fd = open_state_dir_fd(directory)
                lock_fd = os.open(
                    ".active.claim.lock",
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                    0o600,
                    dir_fd=directory,
                )
                if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
                    return False
                fcntl.flock(lock_fd, fcntl.LOCK_EX)

                def read_regular(name, holder=directory):
                    fd = os.open(
                        name,
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=holder,
                    )
                    with os.fdopen(fd, "rb") as handle:
                        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                            raise ValueError("nonregular legacy evidence")
                        return handle.read(1024 * 1024 + 1)

                if read_regular(".active") != expected:
                    return False
                if not rollback:
                    if session_is_live(self.session_dir):
                        return False
                    native = (NATIVE_PIPELINE, NATIVE_PROCESSING_CONTROL)
                    native += (NATIVE_DECISIONS,)
                    root_names = ("phone_import.json", "iphone_events.jsonl")
                    for holder, name in (
                        *((state_fd, item.name) for item in native),
                        *((directory, leaf) for leaf in root_names),
                    ):
                        try:
                            os.stat(name, dir_fd=holder, follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        return False
                else:
                    try:
                        current_checkpoint = read_regular(pipeline, state_fd)
                    except FileNotFoundError:
                        current_checkpoint = None
                    if current_checkpoint != checkpoint:
                        return False
                fd = os.open(
                    temporary,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=directory,
                )
                created_temporary = True
                with os.fdopen(fd, "wb") as handle:
                    handle.write(replacement)
                    handle.flush()
                    full_fsync(handle.fileno())
                if read_regular(".active") != expected:
                    return False
                if (
                    rollback
                    and checkpoint is not None
                    and read_regular(pipeline, state_fd) != checkpoint
                ):
                    return False
                os.replace(
                    temporary, ".active", src_dir_fd=directory, dst_dir_fd=directory
                )
                fsync_directory(dir_fd=directory)
                if rollback and checkpoint is not None:
                    # Retire evidence only after the restored marker is durable.
                    if (
                        read_regular(".active") != replacement
                        or read_regular(pipeline, state_fd) != checkpoint
                    ):
                        return False
                    os.unlink(pipeline, dir_fd=state_fd)
                    fsync_directory(dir_fd=state_fd)
                return True
            except (OSError, ValueError, TypeError, LayoutInTransitionError):
                return False
            finally:
                if directory is not None and created_temporary:
                    with contextlib.suppress(OSError):
                        os.unlink(temporary, dir_fd=directory)
                if lock_fd is not None:
                    with contextlib.suppress(OSError):
                        fcntl.flock(lock_fd, fcntl.LOCK_UN)
                    os.close(lock_fd)
                if state_fd is not None:
                    os.close(state_fd)
                if directory is not None:
                    os.close(directory)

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
