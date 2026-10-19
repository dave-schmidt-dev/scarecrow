"""Synthetic recoverable Trash admission, durable proof and per-recording fences."""

import hashlib
import json
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from scarecrow.native_runtime.recording_trash import (
    TOKEN_FILE,
    RootTrashLedger,
    source_identity,
    trash_response,
)
from scarecrow.recording_document import (
    DocumentConflictError,
    DocumentReadOnlyError,
    DocumentValidationError,
)
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.runtime_protocol import CommandName, RuntimeCommand, RuntimeState
from scarecrow.session.rename_handoff import RecordingFence


def seed(root, name="recording"):
    directory = root / name
    directory.mkdir()
    (directory / "transcript.jsonl").write_text(
        '{"type":"transcript","source":"sys","text":"Synthetic"}\n'
    )
    (directory / "audio.opus").write_bytes(b"synthetic audio bytes")
    return directory


def setup(tmp_path):
    directory = seed(tmp_path)
    store = RecordingDocumentStore(tmp_path)
    return RootTrashLedger(tmp_path, store=store), store, directory


def prepare(ledger, directory, **changes):
    info = directory.stat()
    payload = dict(
        address=directory.name,
        intent_id=str(uuid.uuid4()),
        native_handles_drained=True,
        bookmark="c3ludGhldGlj",
        resource_identity=f"{info.st_dev}:{info.st_ino}",
        expected_source_sha256=hashlib.sha256(
            (directory / "transcript.jsonl").read_bytes()
        ).hexdigest(),
    )
    payload.update(changes)
    return ledger.prepare(**payload)


def journal(ledger, record, state, destination=None, **changes):
    folder = ledger.root / ".native-trash-local"
    folder.mkdir(exist_ok=True)
    keys = (
        "schema",
        "intent_id",
        "recording_id",
        "source_digest",
        "action_token",
        "resource_identity",
        "bookmark",
        "movement_ticket",
        "restore_ticket",
    )
    data = {key: record[key] for key in keys if key in record}
    data.update(state=state, original_url=(ledger.root / record["address"]).as_uri())
    if destination is not None:
        data["result_url"] = Path(destination).as_uri()
    data.update(changes)
    (folder / (record["intent_id"] + ".json")).write_text(json.dumps(data))


def begin(ledger, record):
    journal(ledger, record, "moving")
    return ledger.move(
        intent_id=record["intent_id"], movement_ticket=record["movement_ticket"]
    )


def result(ledger, record, outcome, destination=None):
    journal(ledger, record, outcome, destination)
    return ledger.result(
        intent_id=record["intent_id"],
        movement_ticket=record["movement_ticket"],
        outcome=outcome,
        native_result_persisted=True,
        trash_url=str(destination) if destination else None,
    )


def test_prepare_registers_identity_and_fences_store_search_and_stale_permit(tmp_path):
    ledger, store, directory = setup(tmp_path)
    seed(tmp_path, "unrelated")
    permit = store.trash_fence.acquire("recording")
    identity = permit.identity
    permit.release()
    record = prepare(ledger, directory)
    assert record["state"] == "prepared" and record["recording_id"] == identity
    assert (
        json.loads((directory / TOKEN_FILE).read_bytes())["source_digest"]
        == record["source_digest"]
    )
    with pytest.raises(DocumentReadOnlyError):
        store.load_document("recording")
    with pytest.raises(DocumentReadOnlyError):
        permit.check_current()
    assert store.load_document("unrelated").session_id == "unrelated"
    assert [row.session_id for row in store.search("Synthetic").results] == [
        "unrelated"
    ]


@pytest.mark.parametrize("marker", [b"", b"invalid", b'{"phase":"awaiting-decision"}'])
def test_any_active_marker_refuses_without_ticket(tmp_path, marker):
    ledger, _, directory = setup(tmp_path)
    (directory / ".active").write_bytes(marker)
    with pytest.raises(DocumentReadOnlyError):
        prepare(ledger, directory)
    assert not (directory / TOKEN_FILE).exists()


def _owner_marker(pid, create_time):
    return json.dumps(
        {"pid": pid, "create_time": create_time, "start": "2026-10-19T12:00:00"}
    ).encode()


def test_live_owner_marker_refuses_library_trash(tmp_path):
    """INV-5: the running owner (PID plus start time) keeps the recording."""
    import psutil

    from scarecrow.session.active_marker import session_is_live

    ledger, _, directory = setup(tmp_path)
    marker = _owner_marker(os.getpid(), psutil.Process().create_time())
    (directory / ".active").write_bytes(marker)
    assert session_is_live(directory)
    with pytest.raises(DocumentReadOnlyError):
        prepare(ledger, directory)
    assert not (directory / TOKEN_FILE).exists()
    assert (directory / ".active").read_bytes() == marker
    assert (directory / "audio.opus").read_bytes() == b"synthetic audio bytes"


def test_stale_owner_marker_still_refuses_until_recovery_clears_it(tmp_path):
    """A dead owner's marker stays protected; Trash never adopts recovery."""
    from scarecrow.session.active_marker import session_is_live

    ledger, _, directory = setup(tmp_path)
    (directory / ".active").write_bytes(_owner_marker(2**22 + 7, 1.0))
    assert not session_is_live(directory)
    with pytest.raises(DocumentReadOnlyError):
        prepare(ledger, directory)
    assert not (directory / TOKEN_FILE).exists()


def test_bridge_trash_prepare_refuses_live_owner_through_swift_envelope(tmp_path):
    """The Mac library's real frame reaches the refusal, not a payload error."""
    import psutil

    from scarecrow.native_bridge import BRIDGE_PROTOCOL, BRIDGE_VERSION
    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.runtime_protocol import RuntimeErrorCode

    directory = seed(tmp_path)
    marker = _owner_marker(os.getpid(), psutil.Process().create_time())
    (directory / ".active").write_bytes(marker)
    info = directory.stat()
    frame = {
        "protocol": BRIDGE_PROTOCOL,
        "version": BRIDGE_VERSION,
        "type": "command",
        "command": "recording_trash_prepare",
        "request_id": "library-trash-1",
        "recording_document_epoch": "epoch-1",
        "payload": {
            "address": directory.name,
            "intent_id": str(uuid.uuid4()),
            "native_handles_drained": True,
            "bookmark": "c3ludGhldGlj",
            "resource_identity": f"{info.st_dev}:{info.st_ino}",
            "expected_source_sha256": hashlib.sha256(
                (directory / "transcript.jsonl").read_bytes()
            ).hexdigest(),
        },
    }
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        response = runtime.dispatch(RuntimeCommand.from_message(frame))
    finally:
        runtime.shutdown()
    assert response.ok is False
    assert response.error_code is RuntimeErrorCode.INVALID_STATE
    assert "protect" in (response.error or "")
    assert not (directory / TOKEN_FILE).exists()
    assert (directory / ".active").read_bytes() == marker


@pytest.mark.parametrize("bad_address", ["../recording", " recording", "/recording"])
def test_address_escape_refuses(tmp_path, bad_address):
    ledger, _, directory = setup(tmp_path)
    with pytest.raises(DocumentValidationError):
        prepare(ledger, directory, address=bad_address)


def test_symlink_and_unreadable_source_refuse(tmp_path):
    ledger, _, directory = setup(tmp_path)
    (directory / "escape").symlink_to(directory / "audio.opus")
    with pytest.raises(DocumentValidationError):
        prepare(ledger, directory)
    (directory / "escape").unlink()
    (directory / "audio.opus").chmod(0)
    try:
        with pytest.raises((DocumentValidationError, OSError)):
            prepare(ledger, directory)
    finally:
        (directory / "audio.opus").chmod(0o600)


@pytest.mark.parametrize("guard", ["resource_identity", "expected_source_sha256"])
def test_source_guards_are_verified_not_trusted(tmp_path, guard):
    ledger, _, directory = setup(tmp_path)
    with pytest.raises(DocumentConflictError):
        prepare(ledger, directory, **{guard: "0" * 64})
    assert ledger.read("recording")["state"] == "failed"
    assert not (directory / TOKEN_FILE).exists()


def test_prepare_drains_transferable_permit_and_rejects_late_publication(tmp_path):
    ledger, store, directory = setup(tmp_path)
    held = store.trash_fence.acquire("recording")
    observed = []

    def drain(address):
        observed.append(ledger.read(address)["state"])
        with pytest.raises(DocumentReadOnlyError):
            held.check_current()
        with pytest.raises(DocumentReadOnlyError):
            store.trash_fence.acquire(address)
        held.release()  # Models child reap and final queued callback completion.

    store.trash_drain = drain
    record = prepare(ledger, directory)
    assert observed == ["preparing"] and record["state"] == "prepared"


def test_unreaped_child_cannot_grant_ticket(tmp_path):
    ledger, store, directory = setup(tmp_path)
    held = store.trash_fence.acquire("recording")
    store.trash_drain = lambda _address: (_ for _ in ()).throw(
        DocumentReadOnlyError("child not reaped")
    )
    with pytest.raises(DocumentReadOnlyError, match="child not reaped"):
        prepare(ledger, directory)
    assert not (directory / TOKEN_FILE).exists()
    held.release()


def test_prepare_waits_until_reader_releases_across_thread(tmp_path):
    ledger, store, directory = setup(tmp_path)
    held = store.trash_fence.acquire("recording")
    entered = threading.Event()
    store.trash_drain = lambda _: entered.set()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(prepare, ledger, directory)
        assert entered.wait(1)
        assert not pending.done()
        held.release()
        assert pending.result(timeout=2)["state"] == "prepared"


def test_movement_ticket_is_one_use_and_actual_journal_required(tmp_path):
    ledger, _, directory = setup(tmp_path)
    record = prepare(ledger, directory)
    with pytest.raises((OSError, DocumentValidationError)):
        ledger.move(
            intent_id=record["intent_id"], movement_ticket=record["movement_ticket"]
        )
    assert begin(ledger, record)["state"] == "moving"
    with pytest.raises(DocumentConflictError):
        begin(ledger, record)


def test_fake_move_ack_retains_receipt_and_tombstone(tmp_path):
    ledger, store, directory = setup(tmp_path)
    record = prepare(ledger, directory)
    begin(ledger, record)
    destination = tmp_path / ".synthetic-trash"
    directory.rename(destination)
    receipt = result(ledger, record, "trashed", destination)
    assert receipt["state"] == "trashed" and receipt["trash_url"] == str(destination)
    assert ledger.status(record["intent_id"])["intents"] == [receipt]
    with pytest.raises(DocumentReadOnlyError):
        store.load_document("recording")


@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
def test_proven_failed_move_releases_only_intact_original(tmp_path, outcome):
    ledger, store, directory = setup(tmp_path)
    record = prepare(ledger, directory)
    begin(ledger, record)
    assert result(ledger, record, outcome)["state"] == outcome
    assert not (directory / TOKEN_FILE).exists()
    assert store.load_document("recording").source_sha256


def test_failed_claim_with_changed_original_remains_fenced(tmp_path):
    ledger, store, directory = setup(tmp_path)
    record = prepare(ledger, directory)
    begin(ledger, record)
    (directory / "audio.opus").write_bytes(b"changed")
    with pytest.raises(DocumentConflictError):
        result(ledger, record, "failed")
    with pytest.raises(DocumentReadOnlyError):
        store.load_document("recording")


@pytest.mark.parametrize("stage", ["prepared", "moving", "moved", "acked"])
def test_restart_never_expires_or_retries_unknown_move(tmp_path, stage):
    ledger, _, directory = setup(tmp_path)
    record = prepare(ledger, directory)
    if stage != "prepared":
        begin(ledger, record)
    if stage in {"moved", "acked"}:
        destination = tmp_path / ".synthetic-trash"
        directory.rename(destination)
        if stage == "acked":
            result(ledger, record, "trashed", destination)
    restarted = RootTrashLedger(tmp_path)
    with pytest.raises(DocumentReadOnlyError):
        restarted.acquire("recording")
    assert restarted.status(record["intent_id"])["intents"][0]["state"] in {
        "prepared",
        "moving",
        "trashed",
    }


def test_unknown_bookmark_failure_and_explicit_two_phase_restore(tmp_path):
    ledger, store, directory = setup(tmp_path)
    record = prepare(ledger, directory)
    begin(ledger, record)
    destination = tmp_path / ".synthetic-trash"
    directory.rename(destination)
    assert result(ledger, record, "unknown")["state"] == "recovery"
    # Bookmarks are hints; explicit Locate verifies the actual token and bytes.
    located = ledger.reconcile(
        intent_id=record["intent_id"], action="locate", location=destination.as_uri()
    )
    assert located["state"] == "recovery"
    restoring = ledger.reconcile(
        intent_id=record["intent_id"],
        action="prepare_restore",
        location=str(destination),
    )
    with pytest.raises(DocumentReadOnlyError):
        store.load_document("recording")
    destination.rename(directory)
    journal(ledger, restoring, "restored", directory)
    restored = ledger.reconcile(
        intent_id=record["intent_id"],
        action="restore_result",
        restore_ticket=restoring["restore_ticket"],
        native_result_persisted=True,
        outcome="restored",
    )
    assert restored["state"] == "restored"
    assert store.load_document("recording").source_sha256


def test_restore_collision_and_unverified_location_do_not_release(tmp_path):
    ledger, _, directory = setup(tmp_path)
    record = prepare(ledger, directory)
    begin(ledger, record)
    destination = tmp_path / ".synthetic-trash"
    directory.rename(destination)
    seed(tmp_path)
    with pytest.raises(DocumentConflictError):
        ledger.reconcile(
            intent_id=record["intent_id"],
            action="prepare_restore",
            location=str(destination),
        )
    with pytest.raises(DocumentConflictError):
        ledger.reconcile(
            intent_id=record["intent_id"], action="locate", location=str(directory)
        )
    assert ledger.read("recording")["state"] == "moving"


def test_explicit_confirm_removed_never_deletes_source(tmp_path):
    ledger, _, directory = setup(tmp_path)
    record = prepare(ledger, directory)
    with pytest.raises(DocumentValidationError):
        ledger.reconcile(
            intent_id=record["intent_id"], action="confirm_removed", confirmed=True
        )
    directory.rename(tmp_path / ".synthetic-trash")
    assert (
        ledger.reconcile(
            intent_id=record["intent_id"], action="confirm_removed", confirmed=True
        )["state"]
        == "removed"
    )
    assert (tmp_path / ".synthetic-trash" / "audio.opus").exists()


def test_one_corrupt_intent_does_not_quarantine_unrelated_recording(tmp_path):
    ledger, store, directory = setup(tmp_path)
    prepare(ledger, directory)
    key = hashlib.sha256(b"recording").hexdigest()
    (tmp_path / ".trash-intents" / (key + ".json")).write_bytes(b"broken")
    seed(tmp_path, "unrelated")
    assert store.load_document("unrelated").source_sha256
    with pytest.raises(DocumentReadOnlyError):
        store.load_document("recording")
    assert ledger.status()["unreadable_intents"][0]["ledger_key"] == key


def test_source_manifest_bounds_and_exact_exclusions(tmp_path, monkeypatch):
    from scarecrow import recording_document_store

    _, _, directory = setup(tmp_path)
    digest, _ = source_identity(directory)
    (directory / ".recording_document.lock").write_bytes(b"lock changes")
    assert source_identity(directory)[0] == digest
    monkeypatch.setattr(recording_document_store, "MAX_SOURCE_BYTES", 1)
    with pytest.raises(DocumentValidationError, match="bound"):
        source_identity(directory)


def test_native_journal_correlation_and_boolean_alone_never_prove_move(tmp_path):
    ledger, _, directory = setup(tmp_path)
    record = prepare(ledger, directory)
    begin(ledger, record)
    destination = tmp_path / ".synthetic-trash"
    directory.rename(destination)
    journal(ledger, record, "trashed", destination, action_token="wrong")
    with pytest.raises(DocumentConflictError):
        ledger.result(
            intent_id=record["intent_id"],
            movement_ticket=record["movement_ticket"],
            outcome="trashed",
            native_result_persisted=True,
            trash_url=str(destination),
        )
    assert ledger.read("recording")["state"] == "moving"


def test_command_contract_status_is_registered_and_strict(tmp_path):
    ledger, store, directory = setup(tmp_path)
    record = prepare(ledger, directory)
    command = RuntimeCommand(
        CommandName.RECORDING_TRASH_STATUS, "status", {"intent_id": record["intent_id"]}
    )
    response = trash_response(store, command, RuntimeState.IDLE)
    assert response.ok and response.payload["intents"][0]["state"] == "prepared"


def test_held_verification_does_not_block_unrelated_admission(tmp_path, monkeypatch):
    ledger, store, directory = setup(tmp_path)
    seed(tmp_path, "unrelated")
    record = prepare(ledger, directory)
    journal(ledger, record, "moving")
    entered, release = threading.Event(), threading.Event()
    verify = ledger._verify

    def held_verify(*args):
        entered.set()
        assert release.wait(2)
        return verify(*args)

    monkeypatch.setattr(ledger, "_verify", held_verify)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(
            ledger.move,
            intent_id=record["intent_id"],
            movement_ticket=record["movement_ticket"],
        )
        assert entered.wait(1)
        try:
            other = pool.submit(store.load_document, "unrelated")
            assert other.result(timeout=0.5).session_id == "unrelated"
        finally:
            release.set()
        assert pending.result(timeout=2)["state"] == "moving"


def test_phone_tombstone_retains_exact_receipt_through_ledger(tmp_path):
    from tests.test_trash_tombstones import phone_recording

    root, address, _package, original = phone_recording(tmp_path)
    store = RecordingDocumentStore(root)
    ledger = RootTrashLedger(root, store=store)
    record = prepare(ledger, root / address)
    retained = ledger.read(address)["phone_receipt"]
    assert retained["receipt_sha256"] == hashlib.sha256(original).hexdigest()
    with pytest.raises(DocumentReadOnlyError):
        store.load_document(address)
    assert ledger.read(address)["state"] == record["state"]


def test_transferable_permit_concurrent_release_closes_once(tmp_path, monkeypatch):
    ledger, _, _ = setup(tmp_path)
    permit = ledger.acquire("recording")
    owned_fd = permit._fd
    other_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    barrier = threading.Barrier(2)
    original_close, closes = os.close, []

    def observed_close(fd):
        if fd == owned_fd:
            closes.append(fd)
        original_close(fd)

    monkeypatch.setattr(os, "close", observed_close)

    def release(_):
        barrier.wait(timeout=1)
        permit.release()

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(release, range(2)))
        assert closes == [owned_fd]
        assert os.fstat(other_fd).st_ino == tmp_path.stat().st_ino
    finally:
        original_close(other_fd)


def test_address_book_stale_alias_does_not_mint_root_identity(tmp_path):
    from scarecrow.session.rename_handoff import AddressBook

    _, store, _ = setup(tmp_path)
    book = AddressBook(tmp_path, store_lock=store.session_lock)
    book.register("stable-recording", "recording")
    with book.admission("stale-alias") as resolution:
        assert resolution.status == "stale"
    assert RecordingFence(tmp_path).read("stale-alias") is None
    with book.admission("recording") as resolution:
        assert resolution.recording_id == "stable-recording"
    assert (
        RecordingFence(tmp_path).read("recording")["recording_id"] == "stable-recording"
    )


def test_restart_before_ticket_has_explicit_original_cancellation(tmp_path):
    ledger, store, directory = setup(tmp_path)

    def interrupted(_):
        raise KeyboardInterrupt("synthetic prepare crash")

    store.trash_drain = interrupted
    with pytest.raises(KeyboardInterrupt):
        prepare(ledger, directory)
    record = ledger.read("recording")
    assert record["state"] == "preparing" and "movement_ticket" not in record
    restarted = RootTrashLedger(tmp_path, store=store)
    cancelled = restarted.reconcile(
        intent_id=record["intent_id"], action="cancel_prepare", confirmed=True
    )
    assert cancelled["state"] == "cancelled"
    assert store.load_document("recording").source_sha256


def test_crash_during_token_retirement_retries_verified_original(tmp_path, monkeypatch):
    ledger, store, directory = setup(tmp_path)
    record = prepare(ledger, directory)
    begin(ledger, record)
    unlink = Path.unlink

    def interrupted(path, *args, **kwargs):
        value = unlink(path, *args, **kwargs)
        if path == directory / TOKEN_FILE:
            raise OSError("synthetic interruption after token unlink")
        return value

    monkeypatch.setattr(Path, "unlink", interrupted)
    with pytest.raises(OSError):
        result(ledger, record, "cancelled")
    assert ledger.read("recording")["state"] == "recovery"
    monkeypatch.setattr(Path, "unlink", unlink)
    assert (
        ledger.reconcile(
            intent_id=record["intent_id"], action="finish_release", confirmed=True
        )["state"]
        == "cancelled"
    )
    assert store.load_document("recording").source_sha256


def test_actual_coordinator_admitted_job_drains_before_ticket(tmp_path):
    from tests.test_archive_component_jobs import admit, fixture

    runtime, _, directory = fixture(tmp_path)
    try:
        assert admit(runtime, directory)["state"] == "admitted"
        job = runtime._archive_jobs["fixture"]
        assert job.get("permit") is not None
        ledger = RootTrashLedger(tmp_path, store=runtime.document_store)
        assert prepare(ledger, directory)["state"] == "prepared"
        assert job["state"] == "cancelled" and job.get("permit") is None
    finally:
        runtime.shutdown()


def test_actual_running_owner_reaped_before_ticket_and_never_publishes(tmp_path):
    from tests.test_archive_component_jobs import Child, admit, fixture

    runtime, _, directory = fixture(tmp_path)
    hold = threading.Event()
    child = Child(hold=hold)
    runtime._archive_model_child_factory = lambda *_: child
    try:
        admit(runtime, directory)
        runtime.start_archive_job("fixture")
        assert child.entered.wait(1)
        ledger = RootTrashLedger(tmp_path, store=runtime.document_store)
        assert prepare(ledger, directory)["state"] == "prepared"
        job = runtime._archive_jobs["fixture"]
        assert child.closed and job["reaped"] and not job["worker"].is_alive()
        assert job.get("permit") is None and job.get("result_path") is None
    finally:
        hold.set()
        runtime.shutdown()


def test_actual_owner_failed_reap_keeps_permit_until_explicit_retry(tmp_path):
    from tests.test_archive_component_jobs import Child, admit, fixture

    runtime, _, directory = fixture(tmp_path)
    hold = threading.Event()

    class Unreaped(Child):
        can_reap = False

        def terminate_and_reap(self, timeout):
            return super().terminate_and_reap(timeout) if self.can_reap else False

    child = Unreaped(hold=hold)
    runtime._archive_model_child_factory = lambda *_: child
    try:
        admit(runtime, directory)
        runtime.start_archive_job("fixture")
        assert child.entered.wait(1)
        ledger = RootTrashLedger(tmp_path, store=runtime.document_store)
        with pytest.raises(RuntimeError, match="unproven"):
            prepare(ledger, directory)
        job = runtime._archive_jobs["fixture"]
        assert job.get("permit") is not None and not (directory / TOKEN_FILE).exists()
        child.can_reap = True
        hold.set()
        runtime.drain_archive_jobs_for_trash(directory.name)
        assert job.get("permit") is None and job["reaped"]
    finally:
        child.can_reap = True
        hold.set()
        runtime.shutdown()


def test_intent_only_status_permit_is_retained_through_queue_callback(tmp_path):
    from scarecrow.native_runtime.archive_operations import dispatch_archive_operation
    from tests.test_archive_component_jobs import admit, fixture

    runtime, _, directory = fixture(tmp_path)
    entered, release, drained = threading.Event(), threading.Event(), threading.Event()
    try:
        admit(runtime, directory)
        command = RuntimeCommand(
            CommandName.ARCHIVE_JOB_STATUS, payload={"intent_id": "fixture"}
        )

        def completed(_):
            entered.set()
            assert release.wait(2)

        handle = dispatch_archive_operation(
            runtime, command, "status-operation", on_complete=completed
        )
        assert entered.wait(1)
        runtime.drain_archive_jobs_for_trash(directory.name)

        def exclusive():
            with runtime.document_store.trash_fence.lease(
                directory.name, exclusive=True
            ):
                drained.set()

        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(exclusive)
            assert not drained.wait(0.05)
            release.set()
            pending.result(timeout=2)
        assert handle.done and drained.is_set()
    finally:
        release.set()
        runtime.shutdown()
