"""Durable root-scoped recoverable Trash intents; native alone moves directories."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import uuid
from functools import partial

from scarecrow.atomic_io import full_fsync
from scarecrow.recording_document import (
    DocumentConflictError,
    DocumentReadOnlyError,
    DocumentValidationError,
    _read_file_safe,
    validate_fields,
    validate_session_address,
)
from scarecrow.recording_document_store import source_identity, trash_location
from scarecrow.runtime_protocol import RuntimeResponse
from scarecrow.session.empty_capture import trash_may_waive_marker
from scarecrow.session.rename_handoff import RecordingFence

TOKEN_FILE = ".scarecrow-trash-action.json"
COMMANDS = frozenset(
    f"recording_trash_{s}" for s in ("prepare", "status", "move", "result", "reconcile")
)


def _identifier(value: str) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 128
        or any(
            c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
            for c in value
        )
    ):
        raise DocumentValidationError("invalid Trash intent identity")
    return value


class RootTrashLedger(RecordingFence):
    """Own durable movement authorization and indefinite recording quarantine."""

    def __init__(self, root, *, store=None):
        super().__init__(root)
        self.store = store

    def prepare(
        self,
        *,
        address,
        intent_id,
        native_handles_drained,
        bookmark,
        resource_identity,
        expected_source_sha256,
        interrupted_unrecovered=False,
        phone_import_receipt_sha256=None,
    ):
        """Freeze before draining and issue one ticket only after source validation.

        ``interrupted_unrecovered`` is native's explicit, typed statement that the
        owner confirmed moving an interrupted, never-recovered recording to
        Trash. Only then is a dead phaseless ``local-capture`` marker with audio
        admitted; live, phased, foreign-owner or evidence-bearing sessions and
        every other marker still refuse.
        """
        if not isinstance(interrupted_unrecovered, bool):
            raise DocumentValidationError("interrupted_unrecovered must be boolean")
        if phone_import_receipt_sha256 is not None and (
            not isinstance(phone_import_receipt_sha256, str)
            or len(phone_import_receipt_sha256) != 64
            or any(
                char not in "0123456789abcdef" for char in phone_import_receipt_sha256
            )
        ):
            raise DocumentValidationError("invalid phone import receipt digest")

        _identifier(intent_id)
        try:
            if str(uuid.UUID(intent_id)) != intent_id:
                raise ValueError("noncanonical UUID")
        except ValueError as exc:
            raise DocumentValidationError(
                "canonical lowercase UUID intent required"
            ) from exc
        if native_handles_drained is not True:
            raise DocumentReadOnlyError("native handles must be frozen and drained")
        if not isinstance(bookmark, str) or not 1 <= len(bookmark) <= 32768:
            raise DocumentValidationError("bounded ordinary-file bookmark required")
        if not isinstance(resource_identity, str) or len(resource_identity) > 128:
            raise DocumentValidationError("invalid native resource identity")
        directory = validate_session_address(self.root, address)
        prior = self.read(address)
        if self.store is not None and (
            prior is None or prior.get("state") in self.released
        ):
            document = self.store.load_document(address)
            if document.has_conflict:
                raise DocumentReadOnlyError("protected recording cannot be moved")
            if document.is_read_only:
                allowed_phone_marker = (
                    phone_import_receipt_sha256 is not None
                    and document.conflict_reason
                    in {
                        "recording has active or interrupted marker",
                        "phone import transcript is not available",
                    }
                )
                if not allowed_phone_marker and not trash_may_waive_marker(
                    directory, interrupted_unrecovered
                ):
                    raise DocumentReadOnlyError("protected recording cannot be moved")
        with self.transaction():
            existing = self.read(address)
            if existing and existing.get("state") not in self.released:
                if existing.get("intent_id") != intent_id:
                    raise DocumentReadOnlyError("recording has pending Trash intent")
                if any(
                    existing.get(key) != value
                    for key, value in (
                        ("bookmark", bookmark),
                        ("resource_identity", resource_identity),
                        ("expected_source_sha256", expected_source_sha256),
                        ("phone_import_receipt_sha256", phone_import_receipt_sha256),
                    )
                ):
                    raise DocumentConflictError("Trash intent guards changed")
                return self._receipt(existing)
            if self.status(intent_id)["intents"]:
                raise DocumentConflictError("Trash intent is already bound")
            record = {
                "schema": 1,
                "intent_id": intent_id,
                "address": address,
                "recording_id": (existing or {}).get("recording_id", uuid.uuid4().hex),
                "state": "preparing",
                "generation": (existing or {}).get("generation", uuid.uuid4().hex),
                "bookmark": bookmark,
                "expected_source_sha256": expected_source_sha256,
                "resource_identity": resource_identity,
                "detail": "draining owners",
            }
            if phone_import_receipt_sha256 is not None:
                record["phone_import_receipt_sha256"] = phone_import_receipt_sha256
            if interrupted_unrecovered:
                record["interrupted_unrecovered"] = True
            self.write(record)
        try:
            drain = getattr(self.store, "trash_drain", None)
            if drain is not None:
                drain(address)
            with self.lease(address, exclusive=True):
                marker = directory / ".active"
                if (
                    (marker.exists() or marker.is_symlink())
                    and phone_import_receipt_sha256 is None
                    and not trash_may_waive_marker(directory, interrupted_unrecovered)
                ):
                    raise DocumentReadOnlyError(
                        "active, unreadable or decision marker protects recording"
                    )
                lock = (
                    self.store._lock_session(directory, _trash_owner=True)
                    if self.store
                    else contextlib.nullcontext()
                )
                # Import contributor validates and retains the exact committed
                # receipt here; absence of its hook is fail-closed for phones.
                if (directory / "phone_import.json").exists() or (
                    directory / "iphone_events.jsonl"
                ).exists():
                    from scarecrow.trash_tombstones import (
                        prepare_trash_tombstone,
                    )

                    phone_admission = partial(
                        prepare_trash_tombstone,
                        allow_stale_phone_processing=(
                            phone_import_receipt_sha256 is not None
                        ),
                    )
                else:
                    phone_admission = None
                with lock:
                    transcript = directory / "transcript.jsonl"
                    if transcript.exists() or transcript.is_symlink():
                        source_sha256 = hashlib.sha256(
                            _read_file_safe(transcript)
                        ).hexdigest()
                    elif phone_import_receipt_sha256 is not None:
                        source_sha256 = phone_import_receipt_sha256
                    else:
                        source_sha256 = hashlib.sha256(
                            _read_file_safe(transcript)
                        ).hexdigest()
                    if source_sha256 != expected_source_sha256:
                        raise DocumentConflictError("Trash source guard changed")
                    digest, identity = source_identity(
                        directory,
                        require_transcript=phone_import_receipt_sha256 is None,
                        expected_phone_import_receipt_sha256=(
                            phone_import_receipt_sha256
                        ),
                    )
                    if identity != resource_identity:
                        raise DocumentConflictError("native source identity changed")
                    phone_proof = None
                    if phone_admission is not None:
                        phone_proof = phone_admission(
                            self.root, address, intent_id, digest
                        )
                    if phone_import_receipt_sha256 is not None and phone_proof is None:
                        raise DocumentReadOnlyError(
                            "verified phone import proof is unavailable"
                        )
                    if phone_proof is not None and (
                        phone_import_receipt_sha256 is not None
                        and phone_proof["receipt_sha256"] != phone_import_receipt_sha256
                    ):
                        raise DocumentConflictError(
                            "phone import receipt changed since catalog review"
                        )
                    if phone_proof is not None:
                        record["phone_receipt"] = phone_proof
                    record.update(
                        source_digest=digest,
                        action_token=uuid.uuid4().hex,
                        movement_ticket=uuid.uuid4().hex,
                        state="prepared",
                        detail="ready",
                    )
                    token = {
                        key: record[key]
                        for key in (
                            "schema",
                            "intent_id",
                            "recording_id",
                            "source_digest",
                            "action_token",
                        )
                    }
                    path = directory / TOKEN_FILE
                    if path.exists() or path.is_symlink():
                        raise DocumentReadOnlyError(
                            "existing Trash action token requires recovery"
                        )
                    fd = os.open(
                        path,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o600,
                    )
                    with os.fdopen(fd, "w") as handle:
                        json.dump(token, handle, sort_keys=True, separators=(",", ":"))
                        handle.flush()
                        full_fsync(handle.fileno())
                    session_fd = os.open(
                        directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    )
                    try:
                        full_fsync(session_fd)
                    finally:
                        os.close(session_fd)
                    with self.transaction():
                        self.write(record)
        except Exception as exc:
            # No movement ticket has escaped. A durable token without a published
            # prepared receipt remains quarantined rather than being overwritten.
            with self.transaction():
                record.update(
                    state="recovery" if (directory / TOKEN_FILE).exists() else "failed",
                    detail=str(exc)[:512],
                )
                self.write(record)
            raise
        return self._receipt(record)

    def move(self, *, intent_id, movement_ticket):
        """Consume one movement permit durably before any native filesystem move."""
        with self.intent_transaction(intent_id) as record:
            if (
                record.get("movement_ticket") != movement_ticket
                or record["state"] != "prepared"
            ):
                raise DocumentConflictError(
                    "Trash movement ticket already consumed or invalid"
                )
            self._verify(record, self.root / record["address"])
            self._native_journal(record, {"moving"})
            record.update(state="moving", detail="native outcome pending")
            self.write(record)
            return self._receipt(record)

    def _verify(self, record, location):
        location = trash_location(location)
        phone_receipt_sha256 = record.get("phone_import_receipt_sha256")
        if phone_receipt_sha256 is not None and (
            not isinstance(phone_receipt_sha256, str)
            or len(phone_receipt_sha256) != 64
            or any(char not in "0123456789abcdef" for char in phone_receipt_sha256)
        ):
            raise DocumentConflictError("invalid phone import receipt guard")
        digest, identity = source_identity(
            location,
            require_transcript=phone_receipt_sha256 is None,
            expected_phone_import_receipt_sha256=phone_receipt_sha256,
        )
        if (
            digest != record.get("source_digest")
            or identity != record["resource_identity"]
        ):
            raise DocumentConflictError(
                "Trash source bytes or resource identity changed"
            )
        if not (location / TOKEN_FILE).exists() and record.get("final_outcome") in {
            "cancelled",
            "failed",
            "restored",
        }:
            return location
        token = json.loads(_read_file_safe(location / TOKEN_FILE, max_bytes=4096))
        if token != {
            key: record[key]
            for key in (
                "schema",
                "intent_id",
                "recording_id",
                "source_digest",
                "action_token",
            )
        }:
            raise DocumentConflictError("Trash action token mismatch")
        return location

    def _native_journal(self, record, states, *, result_url=None, restore=False):
        """Verify the native durable result, rather than trusting an ACK boolean."""
        folder = self.root / ".native-trash-local"
        if folder.is_symlink():
            raise DocumentValidationError("native Trash journal directory is symlink")
        raw = _read_file_safe(
            folder / (record["intent_id"] + ".json"), max_bytes=131072
        )
        journal = json.loads(raw)
        keys = (
            "schema",
            "intent_id",
            "recording_id",
            "source_digest",
            "action_token",
            "resource_identity",
            "bookmark",
            "movement_ticket",
        )
        if not isinstance(journal, dict) or any(
            journal.get(key) != record.get(key) for key in keys
        ):
            raise DocumentConflictError("native Trash journal binding mismatch")
        if (
            journal.get("state") not in states
            or trash_location(journal.get("original_url", ""))
            != self.root / record["address"]
        ):
            raise DocumentConflictError("native Trash journal state/location mismatch")
        if restore and journal.get("restore_ticket") != record.get("restore_ticket"):
            raise DocumentConflictError("native restore journal ticket mismatch")
        if result_url is not None and trash_location(
            journal.get("result_url", "")
        ) != trash_location(result_url):
            raise DocumentConflictError("native Trash result location mismatch")

    def result(
        self,
        *,
        intent_id,
        movement_ticket,
        outcome,
        native_result_persisted,
        trash_url=None,
    ):
        """Acknowledge only a locally durable, correlated and verified native result."""
        if native_result_persisted is not True or outcome not in {
            "trashed",
            "cancelled",
            "failed",
            "unknown",
        }:
            raise DocumentValidationError("durable native result required")
        with self.intent_transaction(intent_id) as record:
            if record.get("movement_ticket") != movement_ticket:
                raise DocumentConflictError("Trash result ticket mismatch")
            if (
                record["state"] == "trashed"
                and outcome == "trashed"
                and record.get("trash_url") == trash_url
            ):
                return self._receipt(record)
            if record["state"] not in {"moving", "prepared", "recovery"}:
                raise DocumentConflictError("Trash intent is terminal")
            try:
                self._native_journal(
                    record,
                    {outcome},
                    result_url=trash_url if outcome == "trashed" else None,
                )
                if outcome == "trashed":
                    if (
                        record["state"] == "prepared"
                        or not isinstance(trash_url, str)
                        or len(trash_url) > 4096
                    ):
                        raise DocumentValidationError(
                            "consumed ticket and destination required"
                        )
                    if (self.root / record["address"]).exists():
                        raise DocumentConflictError("original address still occupied")
                    self._verify(record, trash_url)
                    record.update(
                        state="trashed",
                        trash_url=trash_url,
                        detail="recoverable Trash verified",
                    )
                elif outcome in {"cancelled", "failed"}:
                    location = self._verify(record, self.root / record["address"])
                    self.finish_release(record, outcome, location)
                else:
                    record.update(
                        state="recovery",
                        detail="native outcome unknown; explicit recovery required",
                    )
            except (OSError, ValueError) as exc:
                record.update(state="recovery", detail=str(exc)[:512])
                self.write(record)
                raise
            self.write(record)
            return self._receipt(record)

    def reconcile(
        self,
        *,
        intent_id,
        action,
        location=None,
        confirmed=False,
        restore_ticket=None,
        native_result_persisted=False,
        outcome=None,
    ):
        """Verify an owner-selected location; never move, scan or delete anything."""
        with self.intent_transaction(intent_id) as record:
            if record["state"] in self.released or record["state"] == "removed":
                raise DocumentConflictError("Trash intent already resolved")
            if action == "cancel_prepare":
                return self.cancel_prepare(record, confirmed=confirmed)
            if action == "finish_release":
                final = record.get("final_outcome")
                if confirmed is not True or final not in {
                    "cancelled",
                    "failed",
                    "restored",
                }:
                    raise DocumentValidationError("verified terminal proof required")
                target = self._verify(record, self.root / record["address"])
                self._native_journal(record, {final}, restore=final == "restored")
                self.finish_release(record, final, target)
                return self._receipt(record)
            if action == "confirm_removed":
                if confirmed is not True or (self.root / record["address"]).exists():
                    raise DocumentValidationError(
                        "explicit removal confirmation and vacant address required"
                    )
                record.update(state="removed", detail="owner confirmed removal")
            elif action in {"locate", "prepare_restore", "restore_result"}:
                if action == "restore_result":
                    if (
                        (
                            record["state"] != "restoring"
                            and record.get("final_outcome") != "restored"
                        )
                        or record.get("restore_ticket") != restore_ticket
                        or native_result_persisted is not True
                        or outcome not in {"restored", "failed", "unknown"}
                    ):
                        raise DocumentConflictError(
                            "invalid durable native restore result"
                        )
                    self._native_journal(
                        record,
                        {"restored"} if outcome == "restored" else {"unknown"},
                        result_url=str(self.root / record["address"])
                        if outcome == "restored"
                        else None,
                        restore=True,
                    )
                    if outcome != "restored":
                        record.update(
                            state="recovery", detail="native restore outcome unresolved"
                        )
                        self.write(record)
                        return self._receipt(record)
                    location = str(self.root / record["address"])
                if not isinstance(location, str) or len(location) > 4096:
                    raise DocumentValidationError("explicit recovery location required")
                target = self._verify(record, location)
                original = self.root / record["address"]
                if original.exists() and target != original:
                    raise DocumentConflictError("recovery address collision")
                if action == "restore_result":
                    self.finish_release(record, "restored", target)
                elif action == "prepare_restore":
                    if record["state"] == "restoring":
                        raise DocumentConflictError("restore ticket already issued")
                    record.update(
                        state="restoring",
                        restore_ticket=uuid.uuid4().hex,
                        trash_url=str(target),
                        detail="native restore pending",
                    )
                else:
                    record.update(
                        state="recovery",
                        trash_url=str(target),
                        detail="located; explicit restore or removal required",
                    )
            else:
                raise DocumentValidationError("invalid Trash recovery action")
            self.write(record)
            return self._receipt(record)


def trash_response(store, command, state):
    """Validate one bounded command and return its canonical receipt."""
    ledger = RootTrashLedger(store.recordings_root, store=store)
    operation = command.name.value.removeprefix("recording_trash_")
    fields = {
        "prepare": (
            {
                "address": str,
                "intent_id": str,
                "native_handles_drained": bool,
                "expected_source_sha256": str,
                "bookmark": str,
                "resource_identity": str,
            },
            {
                "interrupted_unrecovered": bool,
                "phone_import_receipt_sha256": str,
            },
        ),
        "status": ({}, {"intent_id": str}),
        "move": ({"intent_id": str, "movement_ticket": str}, {}),
        "result": (
            {
                "intent_id": str,
                "movement_ticket": str,
                "outcome": str,
                "native_result_persisted": bool,
            },
            {"trash_url": str},
        ),
        "reconcile": (
            {"intent_id": str, "action": str},
            {
                "location": str,
                "confirmed": bool,
                "restore_ticket": str,
                "native_result_persisted": bool,
                "outcome": str,
            },
        ),
    }
    required, optional = fields[operation]
    validate_fields(command.payload, required, optional)
    payload = getattr(ledger, operation)(**command.payload)
    return RuntimeResponse(
        command.request_id, True, state, payload=payload, command=command.name.value
    )


def archive_file_response(store, command, state):
    """Route bounded export and Trash leaves within the document error boundary."""
    if command.name.value == "recording_export":
        from scarecrow.recording_export.storage import export_response

        return export_response(store, command, state)
    return trash_response(store, command, state)
