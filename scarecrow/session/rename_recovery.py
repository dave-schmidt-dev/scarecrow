"""Launch-time recovery for interrupted session rename handoffs."""

from __future__ import annotations

import logging

from scarecrow.recording_document import (
    DocumentCapacityError,
    DocumentReadOnlyError,
)

from .rename_handoff import AddressBook, HandoffReceipt, RecordingFence

log = logging.getLogger(__name__)


def recover_handoff(book: AddressBook, recording_id: str) -> HandoffReceipt:
    """Finish or roll back one interrupted handoff from its durable journal."""
    with book._cond:
        record = book._records[recording_id]
        pending = record["pending"]
        if pending is None:
            current = record["current"]
            return HandoffReceipt("unchanged", recording_id, current, current)
        if recording_id in book._frozen:
            return HandoffReceipt("recovery", recording_id, pending["old"], "", "busy")
        book._frozen.add(recording_id)
    try:
        old, new = pending["old"], pending["new"]
        old_ok, new_ok = (book.root / old).is_dir(), (book.root / new).is_dir()
        if pending["state"] == "moved" or (new_ok and not old_ok):
            pending["state"] = "moved"
            return book._complete(recording_id)
        if old_ok and not new_ok:
            return book._abort(recording_id, old, "rolled back")
        return HandoffReceipt("recovery", recording_id, old, old, "ambiguous")
    finally:
        with book._cond:
            book._frozen.discard(recording_id)


def recover_pending_renames(book: AddressBook) -> None:
    """Recover pending handoffs once without delaying startup on a busy record."""
    for recording_id in book.pending_recording_ids():
        address = book.current_address(recording_id)
        if address is None:
            log.warning(
                "Could not recover session rename %s: no current address",
                recording_id,
            )
            continue
        pending = book._records[recording_id]["pending"]
        old, new = pending["old"], pending["new"]
        if pending["state"] == "moved" or (
            (book.root / new).is_dir() and not (book.root / old).is_dir()
        ):
            address = new
        else:
            address = old
        try:
            fence = RecordingFence(book.root)
            with fence.lease(address, exclusive=True, timeout=1.0):
                fence.check(address)
                receipt = book.recover(recording_id)
        except (DocumentCapacityError, DocumentReadOnlyError):
            log.warning(
                "Skipped session rename recovery for %s; recording fence is busy",
                recording_id,
            )
            continue
        except Exception:
            log.warning(
                "Could not recover session rename for %s",
                recording_id,
                exc_info=True,
            )
            continue
        if receipt.status == "recovery":
            log.warning(
                "Session rename recovery remains ambiguous for %s: %s",
                recording_id,
                receipt.detail,
            )
