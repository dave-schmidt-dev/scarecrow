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


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("wb") as handle:
        handle.write(json.dumps(value, sort_keys=True).encode())
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _contained(root: Path, address: str) -> str:
    """Return ``address`` when it names one direct child of ``root``, else raise.

    Uses the document store's address format rules (no separators, traversal
    or hidden names), refuses padded names and symlinks, and checks that the
    resolved path stays directly under the resolved root.
    """
    if validate_address_format(address) != address:
        raise DocumentValidationError(f"invalid recording address: {address!r}")
    path = root / address
    if path.is_symlink() or path.resolve().parent != root.resolve():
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
        _write_json(self.root / STATE_DIR / f"{record['recording_id']}.json", record)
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
    def admission(self, address: str):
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
            tmp = directory / f".{name}.tmp"
            with tmp.open("wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, directory / name)
            return SidecarReceipt(
                "durable", res.recording_id, address, directory / name
            )

    # -- handoff --------------------------------------------------------
    def handoff(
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
