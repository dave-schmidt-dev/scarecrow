"""Stop/rename handoff: fenced admission, durable intent, address rebinding.

Lock order is always: admission fence, session mutation lock, document store
lock. The fence is held only to flip state or count in-flight work; waiting for
in-flight operations and publication happens with no other lock held. The
directory move is journalled (``<root>/.handoff/<recording_id>.json``) before it
happens, so a failed handoff is recoverable: ``recover`` either rolls back (old
directory intact) or completes (new directory present). Old addresses resolve
to ``redirect``/``stale``/``recovery`` and never recreate a directory.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from scarecrow.atomic_io import atomic_write_bytes, full_fsync
from scarecrow.recording_document import (
    DocumentValidationError,
    validate_address_format,
)

STATE_DIR = ".handoff"


@dataclass(frozen=True, slots=True)
class Resolution:
    """Where an address points now; ``address`` is set for current/redirect."""

    status: str  # current | redirect | stale | recovery
    recording_id: str | None = None
    address: str | None = None


@dataclass(frozen=True, slots=True)
class SidecarReceipt:
    """Outcome of a sidecar publication attempt."""

    status: str  # durable | redirect | stale | recovery
    recording_id: str | None = None
    address: str | None = None
    path: Path | None = None


@dataclass(frozen=True, slots=True)
class HandoffReceipt:
    """Outcome of a rename handoff or its recovery."""

    status: str  # renamed | unchanged | aborted | recovery
    recording_id: str
    address: str
    old_address: str
    detail: str = ""


def _contained(root: Path, address: str) -> str:
    """Return ``address`` when it names one direct child of ``root``, else raise.

    Uses the document store's address format rules (no separators, traversal
    or hidden names), refuses padded names and symlinks, and checks that the
    resolved path stays directly under the resolved root.
    """
    if validate_address_format(address) != address:
        raise DocumentValidationError(f"invalid recording address: {address!r}")
    path = root / address
    if path.is_symlink():
        raise DocumentValidationError(
            f"symlinks rejected for recording address: {address}"
        )
    if path.resolve().parent != root.resolve():
        raise DocumentValidationError(f"address escapes recording root: {address!r}")
    return address


class AddressBook:
    """Stable recording_id to current directory address, with fenced handoff."""

    def __init__(
        self,
        root: Path | str,
        *,
        drain: Callable[[], object] | None = None,
        publish: Callable[[str], object] | None = None,
        store_lock: Callable[[str], contextlib.AbstractContextManager] | None = None,
    ) -> None:
        self.root = Path(root)
        self._drain = drain or (lambda: None)
        self._publish = publish or (lambda address: None)
        self._store_lock = store_lock or (lambda _address: contextlib.nullcontext())
        self._cond = threading.Condition(threading.Lock())  # admission fence
        self._frozen: set[str] = set()
        self._inflight: dict[str, int] = {}
        self._records: dict[str, dict] = {}
        self._load()

    # -- durable records ------------------------------------------------
    def _load(self) -> None:
        for path in sorted((self.root / STATE_DIR).glob("*.json")):
            with contextlib.suppress(
                OSError, ValueError, KeyError, TypeError, DocumentValidationError
            ):
                record = json.loads(path.read_bytes())
                pending = record["pending"] or {}
                for value in (
                    record["recording_id"],
                    record["current"],
                    *record["redirects"],
                    *record["redirects"].values(),
                    *(pending.get(k) for k in ("old", "new") if k in pending),
                ):
                    _contained(self.root, value)  # tampered journals are skipped
                self._records[record["recording_id"]] = record

    def _save(self, record: dict) -> None:
        path = self.root / STATE_DIR / f"{record['recording_id']}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, json.dumps(record, sort_keys=True).encode())
        self._records[record["recording_id"]] = record

    def register(self, recording_id: str, address: str) -> None:
        """Bind a stable id to its current address (idempotent)."""
        _contained(self.root, recording_id)
        _contained(self.root, address)
        with self._cond:
            if recording_id not in self._records:
                self._save(
                    {
                        "recording_id": recording_id,
                        "current": address,
                        "redirects": {},
                        "pending": None,
                    }
                )

    def current_address(self, recording_id: str) -> str | None:
        """Stable id to its current address, or None when unknown."""
        record = self._records.get(recording_id)
        return record["current"] if record else None

    def _resolve_locked(self, address: str) -> Resolution:
        try:
            _contained(self.root, address)
        except DocumentValidationError:
            return Resolution("stale")
        for rid, record in self._records.items():
            pending = record["pending"]
            if address in (record["current"], (pending or {}).get("new")):
                if pending is not None:
                    return Resolution("recovery", rid, None)
                if rid in self._frozen:
                    return Resolution("stale", rid, None)
                if (self.root / address).is_dir():
                    return Resolution("current", rid, address)
                return Resolution("stale", rid, None)
            if address in record["redirects"]:
                if pending is not None:
                    return Resolution("recovery", rid, None)
                return Resolution("redirect", rid, record["current"])
        return Resolution("stale")

    def resolve(self, address: str) -> Resolution:
        """Pure lookup; never touches or creates a directory."""
        with self._cond:
            return self._resolve_locked(address)

    # -- admission ------------------------------------------------------
    @contextlib.contextmanager
    def _book_admission(self, address: str):
        """Admit one operation at ``address`` or yield its stale/redirect result."""
        with self._cond:
            resolution = self._resolve_locked(address)
            if resolution.status == "current":
                rid = resolution.recording_id
                self._inflight[rid] = self._inflight.get(rid, 0) + 1
        try:
            yield resolution
        finally:
            if resolution.status == "current":
                with self._cond:
                    self._inflight[rid] -= 1
                    self._cond.notify_all()

    @contextlib.contextmanager
    def admission(self, address: str):
        """Resolve current identity before granting root-scoped admission."""
        with self._cond:
            resolved = self._resolve_locked(address)
        if resolved.status != "current":
            yield resolved
            return
        with (
            RecordingFence(self.root).acquire(
                resolved.address, identity=resolved.recording_id
            ),
            self._book_admission(resolved.address) as resolution,
        ):
            yield resolution

    def write_sidecar(self, address: str, name: str, data: bytes) -> SidecarReceipt:
        """Publish ``name`` inside an existing, current directory only."""
        if "/" in name or name.startswith("."):
            raise ValueError("invalid sidecar name")
        with self.admission(address) as res:
            if res.status != "current":
                return SidecarReceipt(res.status, res.recording_id, res.address)
            directory = self.root / address
            if not directory.is_dir():  # never recreate
                return SidecarReceipt("stale", res.recording_id)
            atomic_write_bytes(directory / name, data)
            return SidecarReceipt(
                "durable", res.recording_id, address, directory / name
            )

    # -- handoff --------------------------------------------------------
    def handoff(self, recording_id, new_address, *, session_lock=None, mover=None):
        """Retain root admission throughout the existing rename transaction."""
        address = self._records[recording_id]["current"]
        with RecordingFence(self.root).admission(address):
            return self._handoff(
                recording_id, new_address, session_lock=session_lock, mover=mover
            )

    def _handoff(
        self,
        recording_id: str,
        new_address: str,
        *,
        session_lock: contextlib.AbstractContextManager | None = None,
        mover: Callable[[Path, Path], object] | None = None,
    ) -> HandoffReceipt:
        """Freeze, drain, move, rebind and publish; recoverable on any failure."""
        record = self._records[recording_id]
        old = record["current"]
        RecordingFence(self.root).check(old)
        try:
            _contained(self.root, new_address)
        except DocumentValidationError as exc:
            return HandoffReceipt("aborted", recording_id, old, old, str(exc))
        if new_address == old:
            return HandoffReceipt("unchanged", recording_id, old, old)
        with self._cond:  # 1. admission fence: freeze, then wait for in-flight
            if recording_id in self._frozen or record["pending"] is not None:
                return HandoffReceipt("recovery", recording_id, old, old, "busy")
            self._frozen.add(recording_id)
            self._cond.wait_for(lambda: self._inflight.get(recording_id, 0) == 0)
        try:
            self._drain()  # publication drain with no lock held
            old_dir, new_dir = self.root / old, self.root / new_address
            if not old_dir.is_dir() or new_dir.exists():
                return self._abort(recording_id, old, "target unavailable")
            with session_lock or contextlib.nullcontext():  # 2. session lock
                with self._cond:
                    record["pending"] = {
                        "old": old,
                        "new": new_address,
                        "state": "intent",
                    }
                    self._save(record)
                try:
                    (mover or os.rename)(old_dir, new_dir)
                except Exception as exc:
                    return self._after_move_failure(recording_id, old, str(exc))
                if not new_dir.is_dir() or old_dir.exists():
                    return self._after_move_failure(recording_id, old, "move not seen")
                with self._cond:
                    record["pending"]["state"] = "moved"
                    self._save(record)
            return self._complete(recording_id)
        finally:
            with self._cond:
                self._frozen.discard(recording_id)
                self._cond.notify_all()

    def _abort(self, recording_id: str, old: str, why: str) -> HandoffReceipt:
        with self._cond:
            record = self._records[recording_id]
            record["pending"] = None
            self._save(record)
        return HandoffReceipt("aborted", recording_id, old, old, why)

    def _after_move_failure(self, rid: str, old: str, why: str) -> HandoffReceipt:
        pending = self._records[rid]["pending"]
        if (self.root / old).is_dir() and not (self.root / pending["new"]).exists():
            return self._abort(rid, old, why)
        return HandoffReceipt("recovery", rid, old, old, why)

    def _complete(self, recording_id: str) -> HandoffReceipt:
        """Rebind and publish under the store lock; failure leaves state 'moved'."""
        record = self._records[recording_id]
        pending = record["pending"]
        old, new = pending["old"], pending["new"]
        try:
            with self._store_lock(new):  # 3. document store lock, last
                with self._cond:
                    record["redirects"][old] = new
                    record["current"] = new
                    self._save(record)
                self._publish(new)
        except Exception as exc:
            return HandoffReceipt("recovery", recording_id, new, old, str(exc))
        with self._cond:
            record["pending"] = None
            self._save(record)
        return HandoffReceipt("renamed", recording_id, new, old)

    def recover(self, recording_id: str) -> HandoffReceipt:
        """Finish or roll back an interrupted handoff from its durable journal."""
        with self._cond:
            record = self._records[recording_id]
            pending = record["pending"]
            if pending is None:
                cur = record["current"]
                return HandoffReceipt("unchanged", recording_id, cur, cur)
            if recording_id in self._frozen:
                return HandoffReceipt(
                    "recovery", recording_id, pending["old"], "", "busy"
                )
            self._frozen.add(recording_id)
        try:
            old, new = pending["old"], pending["new"]
            old_ok, new_ok = (self.root / old).is_dir(), (self.root / new).is_dir()
            if pending["state"] == "moved" or (new_ok and not old_ok):
                pending["state"] = "moved"
                return self._complete(recording_id)
            if old_ok and not new_ok:
                return self._abort(recording_id, old, "rolled back")
            return HandoffReceipt("recovery", recording_id, old, old, "ambiguous")
        finally:
            with self._cond:
                self._frozen.discard(recording_id)


class RecordingFence:
    """Root-scoped durable quarantine and cross-process reader drain.

    Lock order: root intent transaction, admission lease, archive/summary owner,
    session mutation, store publication. Never wait for leases while holding the
    transaction or session/store locks. Native freezes its handle registry before
    prepare and retains that freeze until a verified terminal receipt.
    """

    directory = ".trash-intents"
    released = frozenset({"current", "cancelled", "failed", "restored"})
    # Native shows these as pending recovery; a listing must never drop one.
    unfinished = frozenset({"preparing", "prepared", "moving", "recovery", "restoring"})
    listing_limit = 256

    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()

    def _key(self, address: str) -> str:
        import hashlib

        _contained(self.root, address)
        return hashlib.sha256(address.encode()).hexdigest()

    @contextlib.contextmanager
    def directory_fd(self):
        """Pin a nonsymlink ledger directory for every durable operation."""
        import stat

        path = self.root / self.directory
        path.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not stat.S_ISDIR(os.fstat(fd).st_mode):
                raise DocumentValidationError("invalid Trash ledger directory")
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _open_lock(directory, name):
        """Create exclusively before opening an existing nonsymlink lock."""
        import stat

        try:
            fd = os.open(
                name,
                os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
                0o600,
                dir_fd=directory,
            )
        except FileExistsError:
            fd = os.open(name, os.O_RDWR | os.O_NOFOLLOW, dir_fd=directory)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise DocumentValidationError("Trash lease lock must be regular")
        return fd

    @contextlib.contextmanager
    def transaction(self):
        """Serialize durable intent transitions across processes and threads."""
        import fcntl

        with self.directory_fd() as directory:
            fd = self._open_lock(directory, "transaction.lock")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)

    def read(self, address: str) -> dict | None:
        """Read one bounded intent; malformed evidence quarantines this address."""
        import stat

        key = self._key(address)
        if not (self.root / self.directory).exists():
            return None
        with self.directory_fd() as directory:
            try:
                fd = os.open(
                    key + ".json", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory
                )
            except FileNotFoundError:
                return None
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError("intent is not regular")
                raw = os.read(fd, 65537)
                if len(raw) > 65536:
                    raise ValueError("intent exceeds bound")
                record = json.loads(raw)
                if not isinstance(record, dict) or record.get("address") != address:
                    raise ValueError("intent identity mismatch")
                return record
            except (ValueError, OSError) as exc:
                from scarecrow.recording_document import DocumentReadOnlyError

                raise DocumentReadOnlyError(
                    "Trash recovery evidence unreadable"
                ) from exc
            finally:
                os.close(fd)

    def write(self, record: dict) -> None:
        """Atomically persist and fsync an intent under the transaction lock."""
        name = self._key(record["address"]) + ".json"
        raw = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
        if len(raw) > 65536:
            raise DocumentValidationError("Trash intent exceeds bound")
        with self.directory_fd() as directory:
            atomic_write_bytes(name, raw, mode=0o600, dir_fd=directory)

    def check(self, address: str) -> None:
        """Reject every new owner of a pending or tombstoned recording."""
        from scarecrow.recording_document import DocumentReadOnlyError

        record = self.read(address)
        if record is not None and record.get("state") not in self.released:
            raise DocumentReadOnlyError("recording is quarantined for Trash recovery")

    @contextlib.contextmanager
    def lease(self, address: str, *, exclusive=False, timeout=5.0):
        """Hold a reader permit, or finitely drain readers after durable freeze."""
        import fcntl
        import time

        from scarecrow.recording_document import DocumentCapacityError

        key = self._key(address)
        with self.directory_fd() as directory:
            fd = self._open_lock(directory, key + ".lock")
            try:
                deadline = time.monotonic() + timeout
                mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
                while True:
                    try:
                        fcntl.flock(fd, mode | fcntl.LOCK_NB)
                        break
                    except BlockingIOError as exc:
                        if time.monotonic() >= deadline:
                            raise DocumentCapacityError(
                                "Trash reader drain pending"
                            ) from exc
                        time.sleep(0.01)
                if not exclusive:
                    self.check(address)
                yield
            finally:
                os.close(fd)

    def status(self, intent_id=None) -> dict:
        """Return bounded durable rows, including unknown movement outcomes."""
        if intent_id is not None:
            validate_address_format(intent_id)
        if not (self.root / self.directory).exists():
            return {
                "schema": 1,
                "intents": [],
                "unreadable_intents": [],
                "has_more": False,
            }
        rows, unreadable = [], []
        # Terminal receipts are retained, so the ledger outgrows any read cap:
        # scan every row, then bound only the listing, unfinished intents first
        # (owner library 2026-10-22 hid a prepared intent behind 1607 receipts).
        with self.directory_fd() as directory:
            names = sorted(n for n in os.listdir(directory) if n.endswith(".json"))
            for name in names:
                fd = None
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
                    raw = os.read(fd, 65537)
                    if len(raw) > 65536:
                        raise ValueError("intent exceeds bound")
                    row = json.loads(raw)
                    if self._key(row["address"]) + ".json" != name:
                        raise ValueError("intent address mismatch")
                    if "intent_id" in row and (
                        intent_id is None or row["intent_id"] == intent_id
                    ):
                        rows.append(self._receipt(row))
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    unreadable.append(
                        {
                            "ledger_key": name[:64],
                            "state": "recovery",
                            "detail": str(exc)[:256],
                        }
                    )
                finally:
                    if fd is not None:
                        os.close(fd)
        if intent_id is not None:
            return {
                "schema": 1,
                "intents": rows,
                "unreadable_intents": unreadable,
                "has_more": False,
            }
        rows.sort(key=lambda row: row.get("state") not in self.unfinished)
        return {
            "schema": 1,
            "intents": rows[: self.listing_limit],
            "unreadable_intents": unreadable[: self.listing_limit],
            "has_more": len(rows) + len(unreadable) > self.listing_limit,
        }

    def _find(self, intent_id):
        rows = self.status(validate_address_format(intent_id))["intents"]
        if len(rows) != 1:
            raise DocumentValidationError("unknown Trash intent")
        return self.read(rows[0]["address"])

    @staticmethod
    def _receipt(record):
        # Native receives recovery proof, never the retained phone receipt payload.
        return {key: value for key, value in record.items() if key != "phone_receipt"}

    @contextlib.contextmanager
    def intent_transaction(self, intent_id):
        """Serialize one intent's verification without blocking unrelated readers."""
        record = self._find(intent_id)
        with self.lease(record["address"], exclusive=True):
            current = self.read(record["address"])
            if current is None or current.get("intent_id") != intent_id:
                raise DocumentValidationError("Trash intent binding changed")
            yield current

    def finish_release(self, record, outcome, directory):
        """Journal verified terminal proof before retiring the movement token."""
        if "phone_receipt" in record:
            from scarecrow.trash_tombstones import restore_trash_tombstone

            restore_trash_tombstone(
                self.root,
                record["address"],
                record["intent_id"],
                record["source_digest"],
                record["phone_receipt"],
            )
        record.update(
            state="recovery",
            final_outcome=outcome,
            detail="verified original; completing durable release",
        )
        self.write(record)
        (directory / ".scarecrow-trash-action.json").unlink(missing_ok=True)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            full_fsync(fd)
        finally:
            os.close(fd)
        record.update(state=outcome, detail="original canonical source verified")
        self.write(record)

    def cancel_prepare(self, record, *, confirmed):
        """Recover interrupted admission only when no movement ticket escaped."""
        import hashlib

        from scarecrow.recording_document import DocumentConflictError, _read_file_safe
        from scarecrow.recording_document_store import source_identity

        if confirmed is not True or record.get("movement_ticket") is not None:
            raise DocumentValidationError(
                "explicit unticketed admission cancellation required"
            )
        directory = self.root / record["address"]
        phone_receipt_sha256 = record.get("phone_import_receipt_sha256")
        marker = directory / ".active"
        token = directory / ".scarecrow-trash-action.json"
        if (
            phone_receipt_sha256 is not None
            and record.get("movement_ticket") is None
            and not token.exists()
            and not token.is_symlink()
        ):
            record.update(
                state="cancelled",
                detail="confirmed before a Trash movement ticket was issued",
            )
            self.write(record)
            return self._receipt(record)
        if phone_receipt_sha256 is None and (marker.exists() or marker.is_symlink()):
            raise DocumentValidationError("active marker prevents admission recovery")
        digest, resource = source_identity(
            directory,
            require_transcript=phone_receipt_sha256 is None,
            expected_phone_import_receipt_sha256=phone_receipt_sha256,
        )
        phone_proof = None
        if phone_receipt_sha256 is not None:
            from scarecrow.trash_tombstones import prepare_trash_tombstone

            phone_proof = prepare_trash_tombstone(
                self.root,
                record["address"],
                record["intent_id"],
                digest,
                allow_stale_phone_processing=True,
            )
            if phone_proof["receipt_sha256"] != phone_receipt_sha256:
                raise DocumentConflictError(
                    "phone import receipt changed since catalog review"
                )
        transcript = directory / "transcript.jsonl"
        if (
            phone_receipt_sha256 is not None
            and not transcript.exists()
            and not transcript.is_symlink()
        ):
            current_source_sha256 = phone_proof["receipt_sha256"]
        else:
            current_source_sha256 = hashlib.sha256(
                _read_file_safe(transcript)
            ).hexdigest()
        if (
            resource != record["resource_identity"]
            or current_source_sha256 != record["expected_source_sha256"]
        ):
            raise DocumentConflictError("original admission proof changed")
        if token.exists() or token.is_symlink():
            proof = json.loads(_read_file_safe(token, max_bytes=4096))
            expected = {
                key: record[key] for key in ("schema", "intent_id", "recording_id")
            }
            if (
                any(proof.get(key) != value for key, value in expected.items())
                or proof.get("source_digest") != digest
            ):
                raise DocumentConflictError("interrupted admission token changed")
        record["source_digest"] = digest
        if phone_proof is not None:
            phone_proof["source_digest"] = digest
            record["phone_receipt"] = phone_proof
        elif (directory / "phone_import.json").exists():
            from scarecrow.trash_tombstones import prepare_trash_tombstone

            record["phone_receipt"] = prepare_trash_tombstone(
                self.root, record["address"], record["intent_id"], digest
            )
        self.finish_release(record, "cancelled", directory)
        return self._receipt(record)

    def acquire(self, address: str, *, identity=None):
        """Register stable identity before granting a transferable reader lease."""
        import fcntl
        import uuid

        key = self._key(address)
        with self.directory_fd() as directory:
            fd = self._open_lock(directory, key + ".lock")
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                from scarecrow.recording_document import DocumentReadOnlyError

                raise DocumentReadOnlyError(
                    "recording movement holds exclusive permit"
                ) from exc
            with self.transaction():
                self.check(address)
                record = self.read(address)
                if record is None:
                    record = {
                        "schema": 1,
                        "address": address,
                        "state": "current",
                        "recording_id": identity or uuid.uuid4().hex,
                        "generation": uuid.uuid4().hex,
                    }
                    self.write(record)
            return RecordingPermit(self, address, fd, record)
        except BaseException:
            os.close(fd)
            raise

    def admission(self, address: str):
        """Reader permit held through operation completion and queued callbacks."""
        return self.acquire(address)


class RecordingPermit:
    """Transferable admission lease; release after child reap and final callback."""

    def __init__(self, fence, address, fd, record):
        self._fence, self._fd = fence, fd
        self._lock = threading.Lock()
        self.address = address
        self.identity = record["recording_id"]
        self.generation = record["generation"]

    def check_current(self):
        """Fence delayed publication even when this permit predates prepare."""
        with self._lock:
            if self._fd is None:
                from scarecrow.recording_document import DocumentReadOnlyError

                raise DocumentReadOnlyError("recording permit already released")
            self._fence.check(self.address)
            record = self._fence.read(self.address)
            if record is None or record.get("generation") != self.generation:
                from scarecrow.recording_document import DocumentReadOnlyError

                raise DocumentReadOnlyError("recording permit generation changed")

    def release(self):
        """Idempotently release the cross-process lease from any worker thread."""
        with self._lock:
            fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.release()
