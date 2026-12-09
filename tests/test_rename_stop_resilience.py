"""Stop behavior and recovery for journaled session rename handoffs."""

import os
import time
from types import SimpleNamespace

from scarecrow.capture_executor.teardown import TeardownMixin
from scarecrow.session.core import Session
from scarecrow.session.rename_handoff import AddressBook, HandoffReceipt
from scarecrow.session.rename_recovery import recover_pending_renames

RID = "rec-1"
OLD = "2026-01-01_00-00-00"


def stopped_session(tmp_path):
    session = Session(base_dir=tmp_path, name=OLD)
    session.set_pending_name("Team Sync")
    session.finalize()
    return session


def rename_owner(book):
    owner = SimpleNamespace(
        _address_book=book,
        _runtime_status=lambda *args, **kwargs: None,
        _terminal_deadline=lambda: time.monotonic() + 2.0,
    )
    return owner


def test_aborted_handoff_retries_once_and_renames(tmp_path, monkeypatch):
    session = stopped_session(tmp_path)
    book = AddressBook(tmp_path)
    book.register(RID, session.session_dir.name)
    original_handoff = book.handoff
    calls = []

    def abort_then_handoff(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            return HandoffReceipt("aborted", RID, OLD, OLD, "synthetic")
        return original_handoff(*args, **kwargs)

    monkeypatch.setattr(book, "handoff", abort_then_handoff)
    TeardownMixin._finalize_session_rename(rename_owner(book), session)
    assert len(calls) == 2
    assert session.session_dir.name == f"{OLD}_team-sync"
    assert session.pending_rename_target() is None


def test_unchanged_handoff_clears_pending_name(tmp_path):
    session = Session(base_dir=tmp_path, name=f"{OLD}_team-sync")
    session.set_pending_name("Team Sync")
    session.finalize()
    book = AddressBook(tmp_path)
    book.register(RID, session.session_dir.name)

    TeardownMixin._finalize_session_rename(rename_owner(book), session)

    assert session.session_dir.name == f"{OLD}_team-sync"
    assert session.pending_rename_target() is None


def test_recovery_receipt_uses_same_book_recover_once(tmp_path, monkeypatch):
    session = stopped_session(tmp_path)
    publishes = []

    def publish(address):
        publishes.append(address)
        if len(publishes) == 1:
            raise OSError("synthetic publish failure")

    book = AddressBook(tmp_path, publish=publish)
    book.register(RID, session.session_dir.name)
    recoveries = []
    original_recover = book.recover

    def recover(recording_id):
        recoveries.append(recording_id)
        return original_recover(recording_id)

    monkeypatch.setattr(book, "recover", recover)
    TeardownMixin._finalize_session_rename(rename_owner(book), session)
    assert recoveries == [RID]
    assert session.session_dir.name == f"{OLD}_team-sync"
    assert session.pending_rename_target() is None
    assert publishes == [f"{OLD}_team-sync", f"{OLD}_team-sync"]


def test_inflight_handoff_times_out_and_clears_freeze(tmp_path):
    book = AddressBook(tmp_path)
    (tmp_path / OLD).mkdir()
    book.register(RID, OLD)
    with book.admission(OLD):
        receipt = book.handoff(RID, f"{OLD}_named", wait_timeout=0.01)
        assert receipt.status == "aborted" and receipt.detail == "busy"
        assert RID not in book._frozen
    assert book.resolve(OLD).status == "current"


def test_launch_recovers_pending_intent_and_moved_records(tmp_path):
    old_intent, old_moved = "2026-01-01_00-00-00", "2026-01-02_00-00-00"
    new_intent, new_moved = f"{old_intent}_new", f"{old_moved}_new"
    (tmp_path / old_intent).mkdir()
    (tmp_path / old_moved).mkdir()
    book = AddressBook(tmp_path)
    book.register("intent", old_intent)
    book.register("moved", old_moved)
    book._records["intent"]["pending"] = {
        "old": old_intent,
        "new": new_intent,
        "state": "intent",
    }
    book._save(book._records["intent"])
    book._records["moved"]["pending"] = {
        "old": old_moved,
        "new": new_moved,
        "state": "intent",
    }
    book._save(book._records["moved"])
    os.rename(tmp_path / old_moved, tmp_path / new_moved)

    recover_pending_renames(book)

    assert book.pending_recording_ids() == ()
    assert book.resolve(old_intent).status == "current"
    assert book.resolve(old_moved).status == "redirect"
    assert book.current_address("moved") == new_moved
