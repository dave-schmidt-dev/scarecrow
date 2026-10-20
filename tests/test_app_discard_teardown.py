"""Actual native abandoned resources, terminal once-effects and stale rollback.

Textual worker cancellation and its lock identity retire; lease expiration and
native terminal admission preserve the no-install/no-leak/once-close oracles.
"""

from __future__ import annotations

import threading
from unittest.mock import patch

from scarecrow.capture_devices import DeviceRebuildTransaction
from scarecrow.capture_rotation import RotationTransaction
from scarecrow.session import Session
from tests.native_pipeline_harness import _bounded_wait, native_pipeline
from tests.test_app import command
from tests.test_app_context_menu import inventory


def _signal_rollback(transaction_type):
    """Patch *transaction_type*.rollback to set an event once it has returned.

    The writer thread marks the recorder durably closed before it exits, and
    ``stop()`` clears ``_writer_thread`` only after joining it. Waiting on the
    durable flag therefore races the rollback's own teardown; waiting on the
    rollback's return does not.
    """
    done = threading.Event()
    rollback = transaction_type.rollback

    def signalled(transaction):
        try:
            return rollback(transaction)
        finally:
            done.set()

    return patch.object(transaction_type, "rollback", signalled), done


async def test_executor_cancel_branch_discards_started_recorder():
    async with native_pipeline(with_runtime=True, sys_audio=True) as owner:
        old = owner.audio_recorder
        built = []
        prepare = DeviceRebuildTransaction.prepare

        def canceled(transaction):
            result = prepare(transaction)
            built.append(result.mic_recorder)
            active = owner._runtime.lifecycle.active
            assert active is not None
            owner._runtime.lifecycle.expire(
                active.token.operation_id, reason="cancel prepared replacement"
            )
            return result

        rollback_patch, rolled_back = _signal_rollback(DeviceRebuildTransaction)
        with (
            patch.object(DeviceRebuildTransaction, "prepare", canceled),
            rollback_patch,
            patch("sounddevice.query_devices", side_effect=inventory),
        ):
            response = command(owner, "switch_input", device_id=7)
            _bounded_wait(rolled_back.is_set, "cancelled replacement rollback")
        assert built and built[0].is_durably_closed
        assert not response.ok
        assert owner.audio_recorder is old
        assert built[0]._writer_thread is None
        owner.session.force_flush()
        from tests.helpers import _read_jsonl

        assert not any(
            e.get("type") == "input_device_changed"
            for e in _read_jsonl(owner.session.transcript_path)
        )


async def test_discard_and_cleanup_serialize_under_shutdown_lock():
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        recorder = owner.audio_recorder
        stream = recorder._stream
        session = owner.session
        original = session.session_dir
        transcript_file = session._transcript_file
        entered, release = threading.Event(), threading.Event()
        finalizations = []
        errors, results = [], []
        finalize = Session.finalize

        def held(current):
            if current is session:
                finalizations.append(current)
                entered.set()
                assert release.wait(2)
            return finalize(current)

        def run(method):
            try:
                results.append(method())
            except BaseException as error:
                errors.append(error)

        with patch.object(Session, "finalize", held):
            discard = threading.Thread(target=run, args=(owner.discard,))
            cleanup = threading.Thread(target=run, args=(owner.stop,))
            discard.start()
            try:
                assert entered.wait(1)
                cleanup.start()
                assert cleanup.is_alive()
            finally:
                release.set()
                discard.join(3)
                if cleanup.ident is not None:
                    cleanup.join(3)
        assert not discard.is_alive() and not cleanup.is_alive() and not errors
        assert len(results) == 2 and results[0] == results[1]
        assert len(finalizations) == 1
        assert stream.stop_count == stream.close_count == 1
        assert recorder.is_durably_closed and recorder._writer_thread is None
        assert not original.exists()
        target = original.parent / ".discarded" / original.name
        assert target.exists() and not (target / ".active").exists()
        assert transcript_file.closed and session._transcript_file is None


async def test_quit_during_successful_rebuild_discards_built_recorder():
    async with native_pipeline(with_runtime=True, raw_only=True) as owner:
        old = owner.audio_recorder
        built = []
        prepare = RotationTransaction.prepare

        def stale(transaction):
            result = prepare(transaction)
            built.append(result.mic_recorder)
            active = owner._runtime.lifecycle.active
            assert active is not None
            owner._runtime.lifecycle.expire(
                active.token.operation_id, reason="quit superseded rotation"
            )
            return result

        rollback_patch, rolled_back = _signal_rollback(RotationTransaction)
        with patch.object(RotationTransaction, "prepare", stale), rollback_patch:
            owner._rotate_segment(60)
            _bounded_wait(rolled_back.is_set, "stale rotation rollback")
        assert built and built[0].is_durably_closed
        assert owner.audio_recorder is old
        assert built[0]._writer_thread is None
        assert old.is_durably_closed
        assert owner._segment == 1
