"""REAL-ROUTE decision (a): an app filter across rotation and AEC tier 1.

Both events keep the tap and aggregate; rotation also swaps the system-audio
writer. Owner decision (2026-10-20): the kept tap re-qualifies only while it
reads back exactly the filter behind the current receipt, the receipt is
dropped, and system audio stays fenced until a new reconcile re-verifies and
re-admits it. Anything else stays unqualified and fenced, never All. Runs on the
M4 chain rig (fake CoreAudio properties only).
"""

from __future__ import annotations

from functools import partial

import pytest

from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.config import Config
from tests import native_pipeline_harness as harness
from tests import test_real_route_chain as chain
from tests._app_aec_routing_support import _native_aec_observation
from tests.native_pipeline_harness import native_pipeline
from tests.test_real_route_chain import (
    APP,
    _assert_applied,
    _assert_fenced,
    _prepare,
    _update,
)

env = chain.env  # the M4 chain rig's fake-HAL fixture


def _filtered(owner):
    _prepare(owner)
    assert _update(owner, "include", 0).ok
    _assert_applied(owner, "include", [APP])
    return owner._aec_capture._handle, owner._routing_candidate_id


def _reconcile(owner):
    routing = owner._tap_routing
    routing.flush_requested()
    assert routing._pending.wait(5).ok


def _never_wrote_all(env, tap):
    assert env.hal.descriptions[tap.tap_id].fields["bundles"] == (APP,)


async def test_a_filtered_recording_keeps_its_filter_across_a_rotation(env):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        tap, candidate = _filtered(owner)
        routing = owner._tap_routing
        requested = routing._requested
        owner._rotate_segment(60)
        assert owner._segment == 2 and owner._aec_capture._handle is tap
        assert owner._qualified_app_audio_route == "same-tap"
        assert owner._routing_candidate_id == candidate
        assert routing._binding_receipt is None  # never trusted without re-verify
        assert routing._requested > requested
        _assert_fenced(owner)  # the gap until the reconcile: fenced, never All
        _never_wrote_all(env, tap)
        _reconcile(owner)
        _assert_applied(owner, "include", [APP])
        _never_wrote_all(env, tap)


@pytest.mark.parametrize(
    "field,value",
    [("bundles", ("com.example.other",)), ("exclusive", "flip"), ("UUID", "other")],
)
async def test_a_kept_tap_that_no_longer_reads_the_verified_filter_fails_closed(
    env, field, value
):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        tap, _candidate = _filtered(owner)
        fields = env.hal.descriptions[tap.tap_id].fields
        fields[field] = not fields[field] if value == "flip" else value  # Only→Except
        routing = owner._tap_routing
        writes = len(env.hal.writes())
        owner._rotate_segment(60)
        assert owner._qualified_app_audio_route is None
        assert owner._routing_candidate_id == ""
        _assert_fenced(owner)
        routing.request_refresh()
        routing.flush_requested()
        if routing._pending is not None:
            routing._pending.wait(5)
        _assert_fenced(owner)  # nothing re-applied without qualification
        assert len(env.hal.writes()) == writes  # the tap was never rewritten


async def test_a_second_rotation_before_any_reconcile_fails_closed(env):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _filtered(owner)
        owner._rotate_segment(60)
        assert owner._qualified_app_audio_route == "same-tap"
        owner._rotate_segment(120)  # the receipt was dropped and not yet re-minted
        assert owner._qualified_app_audio_route is None
        _assert_fenced(owner)


async def test_aec_tier1_restart_keeps_the_filter_like_a_rotation(env):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        tap, candidate = _filtered(owner)
        aec = _native_aec_observation(owner)
        assert owner.recover_aec_if_dead()
        assert owner._aec_capture is aec and aec._handle is tap
        assert owner._qualified_app_audio_route == "same-tap"
        assert owner._routing_candidate_id == candidate
        assert owner._tap_routing._binding_receipt is None
        _assert_fenced(owner)
        _reconcile(owner)
        _assert_applied(owner, "include", [APP])


async def test_rotation_after_restoring_all_re_admits_system_audio(env):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _prepare(owner)
        assert _update(owner, "include", 0).ok
        _assert_applied(owner, "include", [APP])
        assert _update(owner, "all", 1, bundles=()).ok
        _assert_applied(owner, "all", [])
        routing = owner._tap_routing
        requested = routing._requested
        owner._rotate_segment(60)
        assert owner._segment == 2
        assert owner._qualified_app_audio_route == "same-tap"
        assert routing._requested == requested + 1  # the new writer needs re-admission
        routing.flush_requested()
        assert routing._pending.wait(5).ok
        _assert_applied(owner, "all", [])


async def test_a_gate_closed_rotation_adds_no_routing_work(env, tmp_path):
    """A saved Only with an explicitly closed gate stays inert and fenced."""
    env.monkeypatch.setattr(
        harness, "Config", partial(Config, ROUTING_HOST_GATE_OPEN=False)
    )  # explicit closed-gate control
    store = CapturePreferencesStore(tmp_path / "prefs.json")
    store.update({"routing_mode": "include", "include_bundle_ids": [APP]}, 0)
    async with native_pipeline(
        sys_audio=True, with_runtime=True, preferences_store=store
    ) as owner:
        routing = owner._tap_routing
        requested = routing._requested
        owner._rotate_segment(60)
        assert owner._segment == 2
        assert routing._requested == requested  # no refresh queued
        assert owner._qualified_app_audio_route is None
        assert env.hal.calls == []
        _assert_fenced(owner)
