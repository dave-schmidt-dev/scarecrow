"""Explicit-All restore of ordinary unqualified capture after saved Include.

Synthetic writer/clock/PCM fixtures only: no HAL, tap, service, model or
device call is made. The production adapter stays unqualified and the host
gate stays closed, so no native filter transition can ever be attempted.
"""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest
import soundfile as sf

from scarecrow.aec_capture import FarFrameSinkHolder
from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.capture_executor.routing_restore import (
    baseline_restore_reason,
    restore_ordinary_baseline,
)
from scarecrow.capture_lifecycle import OperationKind
from scarecrow.capture_preferences import CapturePreferencesStore
from tests._native_runtime_support import command
from tests.test_routing_activation import production_owner as production_owner
from tests.test_system_routing_boundary import (
    FixtureProvenance,
    failed_stop,
)
from tests.test_system_routing_boundary import (
    staged_capture as staged_capture,
)

PREFERENCES = {
    "schema_version": 1,
    "revision": 0,
    "routing_mode": "include",
    "include_bundle_ids": [],
    "exclude_bundle_ids": [],
    "mic_gain": "normal",
    "sys_gain": "normal",
}


def _include_store(path):
    path.write_text(json.dumps(PREFERENCES), encoding="utf-8")
    return CapturePreferencesStore(path)


@pytest.fixture
def saved_include_prefs(tmp_path):
    path = tmp_path / "prefs.json"
    path.write_text(json.dumps(PREFERENCES), encoding="utf-8")
    return path


def _wire(owner, capture):
    boundary = owner._system_boundary
    holder = FarFrameSinkHolder(required=True)
    holder.target = capture.ingest_frames
    if boundary is not None:
        boundary.bind(
            capture,
            generation=owner._capture_generation,
            segment=1,
            revision=owner._preferences_store.snapshot().revision,
        )
        holder.boundary = boundary
    else:
        capture.bind_routing_boundary(None)
    owner._sys_capture = capture
    owner._far_sink_holder = holder
    return holder


@pytest.fixture
def restore_rig(saved_include_prefs, request, staged_capture):
    production_owner = request.getfixturevalue("production_owner")
    capture = staged_capture[0]
    owner = production_owner.owner
    assert owner._preferences_store.path == saved_include_prefs
    boundary = owner._system_boundary
    assert boundary is not None and owner._system_capture_mode == "strict"
    holder = _wire(owner, capture)
    yield SimpleNamespace(
        rig=production_owner,
        owner=owner,
        routing=owner._tap_routing,
        boundary=boundary,
        capture=capture,
        holder=holder,
        session=owner._session,
        ledger=capture.source_clock_ledger,
    )


def _all_update(rig, expected_revision):
    return rig.runtime.dispatch(
        command(
            "capture_preferences_update",
            changes={"routing_mode": "all"},
            expected_revision=expected_revision,
        )
    )


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "synthetic wait expired"
        time.sleep(0.005)


def test_saved_include_empty_then_explicit_all_restores_ordinary_baseline(
    restore_rig,
):
    rig, owner = restore_rig.rig, restore_rig.owner
    capture, boundary, holder = (
        restore_rig.capture,
        restore_rig.boundary,
        restore_rig.holder,
    )
    assert owner._preferences_store.snapshot().routing_mode == "include"
    assert boundary.provenance is None
    assert not restore_rig.routing._filter_attempted
    assert restore_rig.routing._binding_receipt is None

    # Include(empty) fences arriving far PCM into truthful archive silence.
    assert not holder.deliver(np.full(160, 0.75, np.float32))
    assert (
        capture.routing_writer_barrier(
            current=lambda: True, deadline=time.monotonic() + 2
        )
        == 160
    )
    assert capture.source_clock_ack.archive_sample_start == 0
    assert capture.drain_buffer() is None

    response = _all_update(rig, 0)
    assert response.ok
    assert owner._preferences_store.snapshot().routing_mode == "all"
    assert owner._system_boundary is None
    assert owner._system_capture_mode == "legacy_unqualified"
    assert holder.boundary is None and capture._routing_boundary is None
    assert restore_rig.routing._filter_attempted is False
    assert restore_rig.routing._binding_receipt is None
    # The archive clock/ledger survive the detach; positions are never inferred.
    assert capture.source_clock_ledger is restore_rig.ledger

    assert holder.deliver(np.full(160, 0.5, np.float32)) is True
    drained = capture.drain_buffer()
    assert drained is not None and np.allclose(drained, 0.5)
    _wait_for(
        lambda: (
            capture.source_clock_ack is not None
            and capture.source_clock_ack.archive_sample_start == 160
        )
    )
    capture.stop()
    samples, rate = sf.read(capture._output_path, dtype="int16")
    assert rate == 16000 and len(samples) == 320
    assert not np.any(samples[:160]) and np.all(samples[160:] == 16384)
    assert [event["state"] for event in capture.placeholder_events] == [
        "durably_archived"
    ]


def test_default_all_stays_ordinary_unqualified(production_owner, staged_capture):
    capture = staged_capture[0]
    owner = production_owner.owner
    assert owner._preferences_store.snapshot().routing_mode == "all"
    assert owner._system_boundary is None
    holder = _wire(owner, capture)
    response = _all_update(production_owner, 0)
    assert response.ok and owner._system_boundary is None
    assert holder.boundary is None and capture._routing_boundary is None
    assert holder.deliver(np.full(160, 0.5, np.float32)) is True
    assert capture.drain_buffer() is not None


@pytest.mark.parametrize(
    "field,value",
    [
        ("_filter_attempted", True),
        ("_binding_receipt", object()),
        ("_expected_binding", object()),
        ("_clock_ledger", object()),
        ("_baseline_restored", True),
    ],
)
def test_native_filter_or_receipt_evidence_keeps_policy_fence(
    restore_rig, field, value
):
    setattr(restore_rig.routing, field, value)
    response = _all_update(restore_rig.rig, 0)
    assert response.ok
    assert restore_rig.owner._system_boundary is restore_rig.boundary
    assert restore_rig.holder.boundary is restore_rig.boundary
    assert restore_rig.capture._routing_boundary is restore_rig.boundary


def test_strict_opt_in_and_injected_provenance_are_never_restorable(tmp_path):
    strict = HeadlessCaptureExecutor(
        preferences_store=_include_store(tmp_path / "strict.json"),
        strict_system_routing=True,
    )
    fixture = HeadlessCaptureExecutor(
        preferences_store=_include_store(tmp_path / "provenance.json"),
        system_provenance=FixtureProvenance(),
    )
    try:
        for owner in (strict, fixture):
            boundary = owner._system_boundary
            assert boundary is not None and not boundary.baseline_restorable
            assert owner._system_capture_mode == "strict"
            reason = baseline_restore_reason(
                owner,
                boundary,
                owner._tap_routing,
                SimpleNamespace(routing_mode="all", revision=1),
                session=None,
                capture_generation=None,
            )
            assert reason == "boundary was not created for desired nonAll intent"
    finally:
        strict.close_capture_controls()
        fixture.close_capture_controls()


def test_restore_refuses_missing_expired_or_nonfinite_deadline(restore_rig):
    for token in (
        None,
        SimpleNamespace(deadline=float("nan")),
        SimpleNamespace(deadline=time.monotonic() - 1.0),
    ):
        assert not restore_ordinary_baseline(
            restore_rig.owner,
            restore_rig.boundary,
            restore_rig.routing,
            SimpleNamespace(routing_mode="all", revision=0),
            token=token,
            session=restore_rig.owner._session,
            capture_generation=restore_rig.owner._capture_generation,
        )
    assert restore_rig.owner._system_boundary is restore_rig.boundary
    assert restore_rig.holder.boundary is restore_rig.boundary


def test_barrier_failure_keeps_fence_and_reports_failure(restore_rig, monkeypatch):
    def expired(*, current, deadline, context=None):
        raise TimeoutError("synthetic routing writer barrier timeout")

    monkeypatch.setattr(restore_rig.capture, "routing_writer_barrier", expired)
    response = _all_update(restore_rig.rig, 0)
    assert not response.ok and response.error_code.value == "capture_failure"
    assert restore_rig.owner._system_boundary is restore_rig.boundary
    assert restore_rig.holder.boundary is restore_rig.boundary


def test_boundary_drain_failure_keeps_fence(restore_rig):
    def drain(*_args, **_kwargs):
        raise RuntimeError("synthetic boundary drain failure")

    restore_rig.owner._batch = SimpleNamespace(boundary_drain=drain)
    response = _all_update(restore_rig.rig, 0)
    assert not response.ok
    assert restore_rig.owner._system_boundary is restore_rig.boundary
    assert restore_rig.holder.boundary is restore_rig.boundary


def test_writer_failure_keeps_fence_and_surfaces_disk_error(restore_rig, monkeypatch):
    capture = restore_rig.capture

    def fail(_data):
        raise OSError("synthetic disk write failure")

    monkeypatch.setattr(capture._sound_file, "write", fail)
    assert not restore_rig.holder.deliver(np.full(160, 0.75, np.float32))
    _wait_for(lambda: capture.disk_write_failed)
    response = _all_update(restore_rig.rig, 0)
    assert not response.ok
    assert restore_rig.owner._system_boundary is restore_rig.boundary
    failed_stop(capture)


def test_stop_race_cannot_resurrect_restored_boundary(restore_rig, monkeypatch):
    owner = restore_rig.owner
    original = restore_rig.capture.routing_writer_barrier

    def raced(*, current, deadline, context=None):
        cursor = original(current=current, deadline=deadline, context=context)
        owner._recording = False
        owner._session = SimpleNamespace(append_event=lambda event: None)
        return cursor

    monkeypatch.setattr(restore_rig.capture, "routing_writer_barrier", raced)
    try:
        response = _all_update(restore_rig.rig, 0)
        assert response.ok
        assert owner._system_boundary is restore_rig.boundary
        assert restore_rig.holder.boundary is restore_rig.boundary
        assert restore_rig.capture._routing_boundary is restore_rig.boundary
    finally:
        owner._recording = True
        owner._session = restore_rig.session


@pytest.mark.parametrize(
    "newer",
    [
        {"routing_mode": "exclude", "exclude_bundle_ids": ["com.example.other"]},
        {"routing_mode": "include", "include_bundle_ids": ["com.example.other"]},
    ],
)
def test_stale_cas_blocks_all_until_current_revision(restore_rig, newer):
    owner = restore_rig.owner
    owner._preferences_store.update(newer, 0)
    stale = _all_update(restore_rig.rig, 0)
    assert not stale.ok and stale.error_code.value == "stale"
    assert owner._system_boundary is restore_rig.boundary
    current = _all_update(restore_rig.rig, 1)
    assert current.ok and owner._system_boundary is None
    assert restore_rig.holder.boundary is None


@pytest.mark.parametrize("stop_source", [False, True])
def test_expired_operation_cannot_detach_before_owner_state_changes(
    restore_rig, monkeypatch, stop_source
):
    runtime, capture = restore_rig.rig.runtime, restore_rig.capture
    original = capture.routing_writer_barrier

    def expired(*, current, deadline, context=None):
        cursor = original(current=current, deadline=deadline, context=context)
        lease = runtime.lifecycle.active
        assert runtime.lifecycle.expire(lease.token.operation_id)
        if stop_source:
            stopped = runtime.dispatch_capture_operation(
                OperationKind.STOP,
                lambda token: capture.stop(deadline=token.deadline),
            ).wait(2)
            assert stopped.ok and capture.is_durably_closed
        return cursor

    monkeypatch.setattr(capture, "routing_writer_barrier", expired)
    _all_update(restore_rig.rig, 0)
    assert restore_rig.owner._system_boundary is restore_rig.boundary
    assert restore_rig.holder.boundary is restore_rig.boundary
    assert capture._routing_boundary is restore_rig.boundary


@pytest.mark.parametrize(
    "held",
    ["holder", "controls", "source", "processing", "owner", "preferences", "lifecycle"],
)
def test_restore_lock_wait_obeys_operation_deadline(restore_rig, monkeypatch, held):
    owner, holder = restore_rig.owner, restore_rig.holder
    preferences = owner._preferences_store.update({"routing_mode": "all"}, 0)
    lock = {
        "holder": holder._lock,
        "controls": owner._controls_lock,
        "source": restore_rig.capture._source_condition,
        "processing": restore_rig.boundary.processing_lock,
        "owner": owner._lock,
        "preferences": owner._preferences_store._lock,
        "lifecycle": restore_rig.rig.runtime.lifecycle._lock,
    }[held]
    locked, release, returned = threading.Event(), threading.Event(), threading.Event()
    admitted, proceed = threading.Event(), threading.Event()
    entered_in_budget = []

    def hold():
        if held == "preferences":
            original = owner._preferences_store._encode_update

            def updating(desired, current):
                locked.set()
                release.wait(2)
                return original(desired, current)

            monkeypatch.setattr(owner._preferences_store, "_encode_update", updating)
            owner._preferences_store.update({"routing_mode": "include"}, 1)
            return
        with lock:
            locked.set()
            release.wait(2)

    def attempt(token):
        try:
            if held == "lifecycle":
                admitted.set()
                assert proceed.wait(1)
            entered_in_budget.append(time.monotonic() < token.deadline)
            if held == "processing":
                return owner._tap_routing.reconcile(token, preferences)
            return restore_ordinary_baseline(
                owner,
                restore_rig.boundary,
                owner._tap_routing,
                preferences,
                token=token,
                session=owner._session,
                capture_generation=owner._capture_generation,
            )
        finally:
            returned.set()

    thread = threading.Thread(target=hold)
    try:
        if held == "lifecycle":
            restore_rig.rig.runtime.dispatch_capture_operation(
                OperationKind.COMMAND, attempt, deadline=0.25
            )
            assert admitted.wait(1)
        thread.start()
        assert locked.wait(1)
        if held == "lifecycle":
            proceed.set()
        else:
            restore_rig.rig.runtime.dispatch_capture_operation(
                OperationKind.COMMAND, attempt, deadline=0.25
            )
        assert returned.wait(1), "restore held an expired operation lock"
        assert entered_in_budget == [True]
        assert owner._system_boundary is restore_rig.boundary
        assert holder.boundary is restore_rig.boundary
        assert restore_rig.capture._routing_boundary is restore_rig.boundary
    finally:
        proceed.set()
        release.set()
        if thread.ident is not None:
            thread.join(2)
        assert returned.wait(2)
    if held == "preferences":
        assert owner._preferences_store.snapshot().routing_mode == "include"


@pytest.mark.parametrize("mode", ["include", "exclude"])
def test_reselecting_apps_reinstalls_fence_and_can_restore_again(restore_rig, mode):
    rig, owner, capture = restore_rig.rig, restore_rig.owner, restore_rig.capture
    wrapper = owner._tap_routing.reconcile
    for revision in (0, 2):
        assert _all_update(rig, revision).ok
        assert restore_rig.holder.deliver(np.full(160, 0.5, np.float32))
        assert capture.drain_buffer() is not None
        selected = rig.runtime.dispatch(
            command(
                "capture_preferences_update",
                changes={"routing_mode": mode},
                expected_revision=revision + 1,
            )
        )
        assert selected.ok
        boundary = owner._system_boundary
        assert boundary is not None
        assert restore_rig.holder.boundary is boundary
        assert capture._routing_boundary is boundary
        assert not restore_rig.holder.deliver(np.full(160, 0.75, np.float32))
        assert capture.drain_buffer() is None
        assert owner._tap_routing.reconcile is wrapper
    assert _all_update(rig, 4).ok and owner._system_boundary is None
    assert not rig.api.calls and not rig.observations


@pytest.mark.parametrize(
    "kind",
    [None, OperationKind.START, OperationKind.RESUME, OperationKind.AEC_REPLACEMENT],
)
def test_completed_or_non_command_token_cannot_restore(restore_rig, caplog, kind):
    owner, runtime = restore_rig.owner, restore_rig.rig.runtime
    preferences = owner._preferences_store.update({"routing_mode": "all"}, 0)

    def refused(token):
        assert not restore_ordinary_baseline(
            owner,
            restore_rig.boundary,
            owner._tap_routing,
            preferences,
            token=token,
            session=owner._session,
            capture_generation=owner._capture_generation,
        )
        diagnostic = owner._tap_routing.reconcile(token, preferences)
        assert diagnostic["state"] == "unavailable"
        assert diagnostic["error"] == "All restore requires a current control update"

    if kind is None:
        handle = runtime.dispatch_capture_operation(
            OperationKind.COMMAND, lambda _: True
        )
        assert handle.wait(1).ok
        refused(handle.token)
    else:
        assert runtime.dispatch_capture_operation(kind, refused).wait(1).ok
    assert owner._system_boundary is restore_rig.boundary
    assert restore_rig.holder.boundary is restore_rig.boundary
    assert "All system-audio restoration refused" in caplog.text
    assert _all_update(restore_rig.rig, 1).ok and owner._system_boundary is None
