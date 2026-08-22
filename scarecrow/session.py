"""Session management — timestamped directories and transcript files."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import uuid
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


#: Phase-2 (post-exit) stages, stamped into the ``.active`` marker as each
#: begins. A *stale* marker (dead owner PID) carrying one of these names is a
#: post-processing run that never finished — see ``find_interrupted_sessions``.
#: A stale marker with no phase was interrupted during recording itself.
PHASE_COMPRESS = "compress"
PHASE_DIARIZE = "diarize"
PHASE_SUMMARIZE = "summarize"
PHASE_REVIEW = "review"

#: Human-readable recovery hint per phase, shown when a stale marker is found.
_PHASE_LABELS = {
    PHASE_COMPRESS: "compressing audio",
    PHASE_DIARIZE: "identifying speakers",
    PHASE_SUMMARIZE: "summarizing",
    PHASE_REVIEW: "rendering the summary",
}


def read_active_marker(session_dir: Path) -> dict | None:
    """Parsed ``.active`` marker for *session_dir*, or None.

    None covers "no marker" and "unreadable/malformed marker" alike — both
    mean the same thing to every caller: there is no trustworthy liveness
    claim here.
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


#: ``owner_device.kind`` for a session recorded by this Mac.
LOCAL_DEVICE_KIND = "mac"

#: Owner-only file in the recordings root holding this device's opaque id.
#: Deliberately a dotfile: ``scripts/report.py``'s ``find_sessions()`` only
#: considers directories matching ``YYYY-MM-DD_``, so it is invisible there.
DEVICE_ID_FILENAME = ".device_id"

#: ``active_marker_liveness()`` results.
LIVENESS_LIVE = "live"
LIVENESS_STALE = "stale"
LIVENESS_FOREIGN = "foreign"

# How far a marker's mtime may sit *before* its owner's start time and still be
# read as live. Guards one direction only: a clock stepped backward mid-session,
# followed by a ``stamp_active_phase`` rewrite, backdates the marker below the
# create_time of the process that is still writing it. Without this window that
# live session reads stale and ``scripts/cleanup.py`` moves it. Kept small —
# a genuine cross-boot PID reuse is separated by a reboot, not by clock jitter.
PID_START_GRACE_SECONDS = 5.0


def read_local_device_id(recordings_dir: Path) -> str | None:
    """This device's opaque id, or None if it has never been written.

    Pure read. It never creates the file — a liveness check that wrote to the
    directory it is inspecting would make every ``report.py``/``cleanup.py``
    run mutate the recordings root.
    """
    try:
        value = (
            (recordings_dir / DEVICE_ID_FILENAME).read_text(encoding="utf-8").strip()
        )
    except OSError:
        return None
    return value or None


def ensure_local_device_id(recordings_dir: Path) -> str | None:
    """This device's opaque id, creating it on first use, or None.

    A random UUID4 written ``0600``, scoped to this recordings root. It is
    deliberately *not* a hardware serial, IOPlatformUUID, or account
    identifier: its only job is to answer "did this machine write that
    marker?", and an identifier that also identifies the human is a
    biometric-adjacent liability for no extra capability.

    Returns None when the id could not be persisted (read-only mount, full
    disk, wrong owner). **Never invent one in that case.** An id that exists
    only in this process's memory gets stamped into ``.active`` and then fails
    to match on every subsequent read, so :func:`active_marker_liveness`
    answers ``LIVENESS_FOREIGN`` forever: the session is protected in
    perpetuity, never offered for recovery by ``find_interrupted_sessions``,
    and invisible to both ``report.py`` and ``cleanup.py``. A transient disk
    condition would silently turn every session recorded during it into an
    unreachable directory. Returning None degrades instead to the legacy
    marker shape, which is evaluated locally — correct here, because the
    session *is* local.

    Called by the session writer, never by a read path.
    """
    existing = read_local_device_id(recordings_dir)
    if existing is not None:
        return existing
    device_id = str(uuid.uuid4())
    path = recordings_dir / DEVICE_ID_FILENAME
    try:
        # Exclusive create so two processes starting at once cannot each
        # believe they minted the id; the loser re-reads the winner's.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        # Lost the race, or a previous attempt left an empty file behind.
        return read_local_device_id(recordings_dir)
    except OSError:
        log.warning("Could not create %s; marker will omit owner_device", path)
        return None
    try:
        os.write(fd, device_id.encode("utf-8"))
    except OSError:
        os.close(fd)
        # Remove the empty file so a later run can retry rather than reading
        # it back as an id-less device forever.
        with contextlib.suppress(OSError):
            path.unlink()
        log.warning("Could not write %s; marker will omit owner_device", path)
        return None
    os.close(fd)
    return device_id


def _live_unless_pid_was_recycled(
    pid: int,
    marker_path: Path,
    *,
    missing_means: str = LIVENESS_STALE,
    owner_create_time: float | None = None,
) -> str:
    """LIVE unless the PID's current holder started after the marker was written.

    ``os.kill(pid, 0)`` answers "is some process wearing this number?", which
    is not the question INV-5 asks. PIDs are reissued, so after the owner dies
    without releasing its marker, any later process that inherits the number
    makes the session read live for as long as that process runs — and nothing
    recovers it, because every path that could (the interrupted-session scan,
    ``scripts/cleanup.py``, ``reprocess``) is gated on exactly this predicate.

    A process cannot have written a file that predates it. The owner starts,
    then writes, so ``create_time < mtime`` holds for every genuinely live
    session; ``stamp_active_phase`` rewrites the marker in place and only ever
    moves mtime forward within the owner's own life. A holder whose start time
    is *after* the marker's last write is therefore a different process.

    Both values are absolute epoch seconds, which is why this compares them
    rather than the marker's ``start`` field: that is written by a naive
    ``datetime.now()``, and across a DST fall-back the local wall clock is not
    monotonic — the hour that repeats would read a live session as stale in
    exactly the direction that costs a recording.

    Every unreadable case resolves to LIVE, and ``missing_means`` lets the
    caller that already proved the PID occupied say so too. The bias is the
    charter's: a
    directory wrongly protected costs disk, a directory wrongly released
    costs a recording. (A kernel advisory lock held for the session's life is the
    canonical answer to "is the owner alive" and is immune to clocks entirely,
    but it cannot be applied retroactively to the markers already on disk.)

    ``owner_create_time`` is the marker's record of *which* process wrote it.
    It is a confirmer, never an accuser: a match is proof of the original
    owner and short-circuits to live, while a mismatch only falls through to
    the file-time rule. That asymmetry is not caution for its own sake --
    psutil's ``create_time()`` is documented as affected by clock changes,
    and on macOS ``adjust_proc_create_time()`` shifts it by the difference
    between the boot time captured at *that process's* import and the
    current one. A writer that has been running since before a clock step
    therefore stores an adjusted value which a freshly started reader
    recomputes raw, and the app starts a second session without exiting, so
    that is reachable. Treating such a mismatch as proof of recycling would
    release a live session's directory.
    """
    try:
        marker_mtime = marker_path.stat().st_mtime
    except OSError:
        return LIVENESS_LIVE  # no mtime is not evidence of death
    try:
        started = psutil.Process(pid).create_time()
    except psutil.ZombieProcess:
        # BEFORE NoSuchProcess, which it subclasses -- ordered the other way
        # this branch is unreachable and every zombie reads stale. A zombie
        # has not released its PID, so nothing else can be wearing it, and
        # os.kill(pid, 0) succeeds on one today; stale here would be a
        # behaviour change smuggled in as a fix.
        return LIVENESS_LIVE
    except psutil.NoSuchProcess:
        # os.kill() saw it and psutil did not, so ordinarily it exited between
        # the two calls and is genuinely gone. ``missing_means`` exists for the
        # one caller where that inference is invalid: a PermissionError from
        # os.kill is positive proof the PID is occupied, and psutil failing to
        # find it afterwards is weaker evidence than the proof we already hold.
        return missing_means
    except psutil.AccessDenied:
        return LIVENESS_LIVE  # matches the PermissionError rule below
    except Exception:
        return LIVENESS_LIVE  # unmapped failure → protect
    if owner_create_time is not None and owner_create_time == started:
        # Same PID *and* same start instant: the original owner, not a
        # reissue. Compared exactly because both sides come from the same
        # public accessor and json round-trips a float losslessly; the two
        # values this must tell apart differ by a whole second at minimum.
        return LIVENESS_LIVE
    # Falling through on mismatch is deliberate; see the docstring.
    if started > marker_mtime + PID_START_GRACE_SECONDS:
        return LIVENESS_STALE
    return LIVENESS_LIVE


def active_marker_liveness(
    session_dir: Path, recordings_dir: Path | None = None
) -> str:
    """Tri-state reading of the session's ``.active`` marker.

    Returns one of:

    ``LIVENESS_LIVE``
        The marker names a PID on *this* device that is still running.
    ``LIVENESS_STALE``
        No marker, an unparseable one, or a dead local PID. The session is
        finalized or crashed, and cleanup may act on it.
    ``LIVENESS_FOREIGN``
        The marker names another device. **Not evaluable, therefore
        protected.**

    The foreign case exists because a PID is an identity only within one
    running kernel. Carried across a device boundary it is just an integer
    that collides, and evaluating it locally fails in both directions:

    * *reads dead* — INV-5's guard disappears and cleanup moves a directory
      whose real owner is a phone that is still recording into it;
    * *reads alive* — PIDs are dense and recycled, so a collision with a live
      local process is ordinary. Cleanup then refuses in perpetuity to touch a
      session owned by a device that has been switched off for a week, and the
      symptom presents as a bug in cleanup rather than as a marker that was
      never evaluable.

    A marker carrying no ``owner_device`` is legacy and is evaluated locally,
    exactly as before this rule existed. A marker that *does* name a device
    while this machine has no ``.device_id`` yet is foreign — that is the fresh
    Mac ingesting a transferred iPhone session before it has ever recorded one
    of its own, which is the single most likely real instance of the collision.

    ``recordings_dir`` is where this device's ``.device_id`` lives, defaulting
    to ``session_dir.parent``. That default holds only while the session sits
    in its home directory, which is true for every scan that walks the
    recordings root — and false for ``scarecrow reprocess <dir>`` pointed at a
    session that was copied or moved. Pass the configured root explicitly
    there: the identity being resolved belongs to the *device*, and the
    session's parent is only ever a proxy for it.

    This function, not the booleans below, is the canonical INV-5 primitive.
    ``scripts/report.py`` and ``scripts/cleanup.py`` re-export from here rather
    than defining their own, so the in-app scan and the external tools can
    never disagree.
    """
    data = read_active_marker(session_dir)
    if data is None:
        return LIVENESS_STALE

    owner_device = data.get("owner_device")
    if isinstance(owner_device, dict):
        declared_id = owner_device.get("id")
        root = recordings_dir if recordings_dir is not None else session_dir.parent
        local_id = read_local_device_id(root)
        if not isinstance(declared_id, str) or declared_id != local_id:
            # Includes local_id is None: absent local identity cannot confirm
            # ownership, and the safe direction is to protect. Note the check
            # is on the device id alone — two Macs share a ``kind``.
            return LIVENESS_FOREIGN

    stored_start = data.get("owner_create_time")
    if isinstance(stored_start, bool) or not isinstance(stored_start, (int, float)):
        # bool is an int subclass, and a legacy marker has no field at all.
        stored_start = None

    try:
        pid = int(data["pid"])
    except (KeyError, TypeError, ValueError):
        return LIVENESS_STALE
    if pid <= 0:
        return LIVENESS_STALE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return LIVENESS_STALE  # dead PID → stale marker → cleanable
    except PermissionError:
        # Exists, owned by another user. Still ask whether it is *the owner* —
        # a reissued PID picked up by a root daemon lands here, and returning
        # live unconditionally is what stranded those sessions. But keep the
        # proof of existence: absence from psutil cannot outrank it.
        return _live_unless_pid_was_recycled(
            pid,
            session_dir / ".active",
            missing_means=LIVENESS_LIVE,
            owner_create_time=stored_start,
        )
    except OSError:
        return LIVENESS_STALE
    return _live_unless_pid_was_recycled(
        pid, session_dir / ".active", owner_create_time=stored_start
    )


def session_is_live(session_dir: Path, recordings_dir: Path | None = None) -> bool:
    """True if this session is being recorded **by this device, right now**.

    Strictly a liveness question. A session owned by another device answers
    False here however recently it was recording, because this machine cannot
    know — use :func:`session_is_protected` for the "may I touch this
    directory?" question, which is what INV-5 actually governs.
    """
    return active_marker_liveness(session_dir, recordings_dir) == LIVENESS_LIVE


def session_is_protected(session_dir: Path, recordings_dir: Path | None = None) -> bool:
    """True if nothing may move, rename, delete, or finalize this session.

    This is the INV-5 predicate. It is broader than :func:`session_is_live`:
    it also covers the not-evaluable case, where the marker names a device
    whose PIDs mean nothing here.

    The bias toward protection is not new — ``PermissionError`` from
    ``os.kill`` has always been read as live rather than as "unknown, assume
    dead". A directory wrongly protected costs disk; a directory wrongly
    released costs a recording.
    """
    return active_marker_liveness(session_dir, recordings_dir) != LIVENESS_STALE


def find_interrupted_sessions(recordings_dir: Path) -> list[tuple[Path, str | None]]:
    """Sessions whose owner process died before ``release_active_marker()``.

    Returns ``(session_dir, phase)`` pairs, oldest first. ``phase`` is the
    post-exit stage that was in flight (see ``PHASE_*``), or None if the
    session was interrupted while still recording.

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
        if not (session_dir / ".active").exists() or session_is_protected(session_dir):
            # Protected, not merely live: a marker owned by another device is
            # not this machine's session to recover.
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
        marker: dict[str, object] = {
            "pid": os.getpid(),
            "start": now.isoformat(timespec="seconds"),
        }
        # Names the device, so a PID from a transferred session is never
        # evaluated against this kernel's process table (INV-5, remote-producer
        # rule R4). Omitted entirely when the id could not be persisted: a
        # legacy-shaped marker is evaluated locally, which is right for a local
        # session, whereas an id no reader can reproduce protects it forever.
        device_id = ensure_local_device_id(self._session_dir.parent)
        if device_id is not None:
            marker["owner_device"] = {"kind": LOCAL_DEVICE_KIND, "id": device_id}
        # Pins *which* process holds this PID, not merely that some process
        # does: a reissued PID matches the number but never the start
        # instant. Omitted rather than written null on failure, the same
        # rule ``owner_device`` follows -- a field no reader can trust is
        # worse than a field that is not there.
        with contextlib.suppress(Exception):
            marker["owner_create_time"] = psutil.Process(os.getpid()).create_time()
        with contextlib.suppress(OSError):
            self.active_marker_path.write_text(json.dumps(marker), encoding="utf-8")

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
        if self._finalized or self._write_failed:
            return
        try:
            if self._transcript_file is None:
                self._transcript_file = self.transcript_path.open("a", encoding="utf-8")
            self._transcript_file.write(json.dumps(event) + "\n")
            self._transcript_file.flush()
        except OSError:
            log.exception("Failed to write to transcript file")
            self._write_failed = True

    def rename(self, name: str) -> None:
        """Rename the session directory by appending a slugified name."""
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

    def set_pending_name(self, name: str) -> None:
        """Record *name* to be applied at ``finalize_rename()`` time.

        Deliberately does NOT move the session directory — the live
        directory must never move while a writer may still be appending to
        it (INV-5). Call sites that used to invoke ``rename()`` mid-session
        (e.g. the ``/mn`` command) now call this instead, and the actual
        move happens once via ``finalize_rename()`` after recording has
        durably stopped. A later call replaces the pending name rather than
        stacking, mirroring ``rename()``'s "twice replaces the slug"
        behavior.
        """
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

        Rewrites the whole marker rather than patching it, preserving ``pid``
        and ``start`` (and ``owner_device``) so ``session_is_protected()``
        — and therefore INV-5's protection of this directory — keeps working
        across the rewrite.
        """
        data = read_active_marker(self.active_marker_path.parent) or {}
        data.update(
            {
                "pid": data.get("pid", os.getpid()),
                "phase": phase,
                "phase_start": datetime.now().isoformat(timespec="seconds"),
            }
        )
        with contextlib.suppress(OSError, TypeError, ValueError):
            self.active_marker_path.write_text(json.dumps(data), encoding="utf-8")

    def release_active_marker(self) -> None:
        """Removes the ``.active`` liveness marker.

        Only call this once nothing further will read or write the session
        directory as "live" — i.e. after phase-2 post-processing has
        finished (or on a discard/error path that guarantees phase-2 will
        never run). Removing it earlier lets external tools
        (``scripts/cleanup.py``, ``scripts/report.py``) move or roll up a
        session that's still being written to (INV-5).
        """
        with contextlib.suppress(OSError):
            self.active_marker_path.unlink(missing_ok=True)
