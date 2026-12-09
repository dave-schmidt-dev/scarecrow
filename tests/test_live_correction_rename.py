"""Headless coverage for the stop/rename handoff and address rebinding."""

import os
import threading
import time

import pytest

from scarecrow.recording_document import DocumentNotFoundError, RecordingEntryEdit
from scarecrow.recording_document_history import state_at
from scarecrow.recording_document_live import LiveRecording, LiveTurn
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.session.core import Session
from scarecrow.session.rename_handoff import AddressBook

RID = "rec-1"


def make_book(tmp_path, **kw):
    (tmp_path / "2026-01-01_00-00-00").mkdir()
    book = AddressBook(tmp_path, **kw)
    book.register(RID, "2026-01-01_00-00-00")
    return book


def test_barrier_before_rename_returns_durable_receipt_at_moving_directory(tmp_path):
    book = make_book(tmp_path)
    inside, release = threading.Event(), threading.Event()
    receipts = []

    def slow_writer():
        with book.admission("2026-01-01_00-00-00") as res:
            assert res.status == "current"
            inside.set()
            release.wait(5)
            (tmp_path / "2026-01-01_00-00-00" / "a.json").write_text("{}")
            receipts.append(res.status)

    writer = threading.Thread(target=slow_writer)
    writer.start()
    inside.wait(5)
    out = []
    mover = threading.Thread(
        target=lambda: out.append(book.handoff(RID, "2026-01-01_00-00-00_named"))
    )
    mover.start()
    # Admission is frozen while the in-flight writer drains.
    for _ in range(200):
        if book.resolve("2026-01-01_00-00-00").status == "stale":
            break
        threading.Event().wait(0.01)
    assert book.write_sidecar("2026-01-01_00-00-00", "b.json", b"{}").status == "stale"
    assert not out
    release.set()
    writer.join(5)
    mover.join(5)
    assert receipts == ["current"] and out[0].status == "renamed"
    new = tmp_path / "2026-01-01_00-00-00_named"
    assert (new / "a.json").exists() and not (new / "b.json").exists()
    assert not (tmp_path / "2026-01-01_00-00-00").exists()


def test_barrier_after_rename_is_redirect_and_never_recreates(tmp_path):
    book = make_book(tmp_path)
    assert (
        book.write_sidecar("2026-01-01_00-00-00", "a.json", b"{}").status == "durable"
    )
    receipt = book.handoff(RID, "2026-01-01_00-00-00_named")
    assert receipt.status == "renamed"
    late = book.write_sidecar("2026-01-01_00-00-00", "late.json", b"{}")
    assert (late.status, late.address) == ("redirect", "2026-01-01_00-00-00_named")
    assert not (tmp_path / "2026-01-01_00-00-00").exists()
    assert book.write_sidecar(late.address, "ok.json", b"{}").status == "durable"
    assert book.write_sidecar("never-existed", "x.json", b"{}").status == "stale"
    assert not (tmp_path / "never-existed").exists()
    # The redirect survives a process restart.
    again = AddressBook(tmp_path)
    assert again.resolve("2026-01-01_00-00-00").status == "redirect"


def test_lock_order_and_drain_precede_move(tmp_path):
    trace = []
    import contextlib

    @contextlib.contextmanager
    def lock(name):
        trace.append(f"+{name}")
        yield
        trace.append(f"-{name}")

    book = make_book(
        tmp_path,
        drain=lambda: trace.append("drain"),
        publish=lambda address: trace.append(f"publish:{address}"),
        store_lock=lambda _address: lock("store"),
    )
    book.handoff(
        RID,
        "2026-01-01_00-00-00_n",
        session_lock=lock("session"),
        mover=lambda a, b: (trace.append("move"), os.rename(a, b)),
    )
    assert trace == [
        "drain",
        "+session",
        "move",
        "-session",
        "+store",
        "publish:2026-01-01_00-00-00_n",
        "-store",
    ]


def test_failed_move_before_rename_aborts_and_stays_writable(tmp_path):
    book = make_book(tmp_path)

    def boom(old, new):
        raise OSError("disk")

    receipt = book.handoff(RID, "2026-01-01_00-00-00_n", mover=boom)
    assert receipt.status == "aborted"
    assert book.resolve("2026-01-01_00-00-00").status == "current"
    assert (
        book.write_sidecar("2026-01-01_00-00-00", "a.json", b"{}").status == "durable"
    )


def test_failed_handoff_after_move_is_recoverable_across_restart(tmp_path):
    book = make_book(tmp_path)

    def move_then_crash(old, new):
        os.rename(old, new)
        raise OSError("crash after move")

    receipt = book.handoff(RID, "2026-01-01_00-00-00_n", mover=move_then_crash)
    assert receipt.status == "recovery"
    old = "2026-01-01_00-00-00"
    assert book.resolve(old).status == "recovery"
    assert book.write_sidecar(old, "x.json", b"{}").status == "recovery"
    assert not (tmp_path / old).exists()
    published = []
    restarted = AddressBook(tmp_path, publish=published.append)
    done = restarted.recover(RID)
    assert done.status == "renamed" and published == ["2026-01-01_00-00-00_n"]
    assert restarted.resolve(old).status == "redirect"


def test_failed_publish_is_recoverable(tmp_path):
    calls = []

    def publish(address):
        calls.append(address)
        if len(calls) == 1:
            raise OSError("publish failed")

    book = make_book(tmp_path, publish=publish)
    assert book.handoff(RID, "2026-01-01_00-00-00_n").status == "recovery"
    assert book.recover(RID).status == "renamed"
    assert len(calls) == 2


def test_recover_rolls_back_when_old_directory_intact(tmp_path):
    book = make_book(tmp_path)
    book._records[RID]["pending"] = {
        "old": "2026-01-01_00-00-00",
        "new": "z",
        "state": "intent",
    }
    assert book.recover(RID).status == "aborted"
    assert book.resolve("2026-01-01_00-00-00").status == "current"


def test_session_stop_with_name_then_restart_reuses_human_history(tmp_path):
    session = Session(base_dir=tmp_path)
    old = session.session_dir.name
    ev = {"type": "transcript", "text": "hello", "source": "mic", "elapsed": 0.0}
    session.append_event(ev)
    book = AddressBook(tmp_path)
    book.register(RID, old)
    session.set_pending_name("My Meeting")
    session.finalize()
    session.release_active_marker()
    target = session.pending_rename_target()
    assert target == f"{old[:19]}_my-meeting"
    receipt = book.handoff(
        RID,
        target,
        session_lock=session._mutation_lock,
        mover=lambda a, b: session.finalize_rename(),
    )
    assert receipt.status == "renamed" and session.session_dir.name == target
    assert b"session_renamed" in (tmp_path / target / "transcript.jsonl").read_bytes()
    # Old address: redirect; the store sees no directory; nothing is recreated.
    store = RecordingDocumentStore(tmp_path)
    assert book.resolve(old).address == target
    with pytest.raises(DocumentNotFoundError):
        store.load_document(old)
    assert not (tmp_path / old).exists()
    # Human edit lands at the stable id's current address ...
    address = book.current_address(RID)
    doc = store.load_document(address)
    entry = next(e for e in doc.entries if e.original_text == "hello")
    store.apply_edits(
        address,
        mutation_id="m1",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
        edits=[
            RecordingEntryEdit(
                entry.entry_id, expected_digest=entry.source_digest, text="HUMAN"
            )
        ],
    )
    # ... and a restart resolving the old address reuses the same history.
    again = AddressBook(tmp_path)
    reopened = store.load_document(again.resolve(old).address)
    assert [e.text for e in reopened.entries if e.original_text == "hello"] == ["HUMAN"]
    assert not reopened.has_conflict and reopened.revision == doc.revision + 1
    # The live prefix binds that history to the same turn without re-anchoring.
    live = LiveRecording(RID)
    live.append_turn(
        LiveTurn("t0", ev),
        generation=0,
        expected_count=0,
        expected_prefix_digest=live.prefix_digest,
    )
    assert state_at(
        reopened.history_checkpoint, reopened.base_revision, reopened.history, 2
    )


def test_session_rename_never_recreates_missing_directory(tmp_path):
    session = Session(base_dir=tmp_path)
    old = session.session_dir
    session.set_pending_name("gone")
    session.finalize()
    os.rename(old, tmp_path / "moved-away")
    old_name = old.name
    session.finalize_rename()
    assert not (tmp_path / old_name).exists()
    assert not any(p.name.endswith("_gone") for p in tmp_path.iterdir())


@pytest.mark.parametrize(
    "bad", ["../escaped", "/abs/escaped", "a/b", "..", ".hidden", " pad"]
)
def test_address_book_rejects_addresses_outside_the_recordings_root(tmp_path, bad):
    from scarecrow.recording_document import DocumentValidationError

    root = tmp_path / "root"
    root.mkdir()
    book = make_book(root)
    receipt = book.handoff(RID, bad, mover=lambda *_: pytest.fail("moved"))
    assert receipt.status == "aborted"
    assert (root / "2026-01-01_00-00-00").is_dir()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["root"]
    with pytest.raises(DocumentValidationError):
        book.register("other", bad)
    with pytest.raises(DocumentValidationError):
        book.register(bad, "2026-01-01_00-00-00")
    assert book.resolve(bad).status == "stale"
    assert book.write_sidecar(bad, "x.json", b"{}").status == "stale"


# AUDIT-20261018-DATA-SAFETY: rename ordering, collisions and the journaled path.


def _stopped_session_with_name(tmp_path, name="Team Sync"):
    session = Session(base_dir=tmp_path)
    session.append_event(
        {"type": "transcript", "text": "hi", "source": "mic", "elapsed": 0.0}
    )
    session.set_pending_name(name)
    session.finalize()
    session.release_active_marker()
    return session


def test_failed_rename_move_keeps_the_pending_name(tmp_path, monkeypatch):
    import scarecrow.session.rename as rename_module

    session = _stopped_session_with_name(tmp_path)
    original = session.session_dir

    def refuse(_source, _target):
        raise OSError("synthetic move failure")

    monkeypatch.setattr(rename_module, "rename_noreplace", refuse)
    with pytest.raises(OSError):
        session.finalize_rename()
    assert session.session_dir == original and original.is_dir()
    assert session.pending_rename_target() == f"{original.name[:19]}_team-sync"
    monkeypatch.undo()
    session.finalize_rename()
    assert session.session_dir.name == f"{original.name[:19]}_team-sync"


def test_rename_never_replaces_an_existing_recording(tmp_path):
    session = _stopped_session_with_name(tmp_path)
    original = session.session_dir
    taken = tmp_path / f"{original.name[:19]}_team-sync"
    taken.mkdir()  # empty: plain rename(2) would silently replace it
    (tmp_path / f"{taken.name}-2").mkdir()
    (tmp_path / f"{taken.name}-2" / "keep").write_text("other recording")
    target = session.pending_rename_target()
    assert target == f"{taken.name}-3"
    session.finalize_rename()
    assert session.session_dir.name == target
    assert taken.is_dir() and not any(taken.iterdir())
    assert (tmp_path / f"{taken.name}-2" / "keep").read_text() == "other recording"
    assert b"session_renamed" in (session.session_dir / "transcript.jsonl").read_bytes()


def test_finalize_rename_rejects_a_target_that_differs_from_the_journal(tmp_path):
    session = _stopped_session_with_name(tmp_path)
    original = session.session_dir
    expected = session.pending_rename_target()
    with pytest.raises(RuntimeError, match="journaled address"):
        session.finalize_rename(target=f"{expected}-other")
    assert session.session_dir == original
    assert original.is_dir()
    assert session.pending_rename_target() == expected

    session.finalize_rename(target=expected)
    assert session.session_dir.name == expected


def test_unregistered_session_rename_is_journaled(tmp_path):
    from types import SimpleNamespace

    from scarecrow.capture_executor.teardown import TeardownMixin

    session = _stopped_session_with_name(tmp_path)
    old = session.session_dir.name
    book = AddressBook(tmp_path)
    assert book.resolve(old).recording_id is None
    owner = SimpleNamespace(
        _address_book=book,
        _terminal_deadline=lambda: time.monotonic() + 30.0,
        _runtime_status=lambda *_args, **_kwargs: None,
    )
    TeardownMixin._finalize_session_rename(owner, session)
    new = session.session_dir.name
    assert new == f"{old[:19]}_team-sync"
    reopened = AddressBook(tmp_path)  # durable journal, not memory
    assert reopened.resolve(old).status == "redirect"
    assert reopened.resolve(old).address == new


def test_session_outside_the_book_root_renames_inline(tmp_path):
    from types import SimpleNamespace

    from scarecrow.capture_executor.teardown import TeardownMixin

    session = _stopped_session_with_name(tmp_path / "recordings")
    old = session.session_dir.name
    other = tmp_path / "other-root"
    other.mkdir()
    book = AddressBook(other)
    TeardownMixin._finalize_session_rename(SimpleNamespace(_address_book=book), session)
    assert session.session_dir.name == f"{old[:19]}_team-sync"
    assert book.resolve(old).recording_id is None
