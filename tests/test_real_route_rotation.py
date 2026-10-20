"""REAL-ROUTE decision (a): what segment rotation does to an app filter today.

Rotation keeps the tap and aggregate but swaps the system-audio writer. Until the
owner decides whether identity-preserving events keep qualification, a filtered
recording fails closed at its first rotation: the tap no longer reads as the
global baseline, so it stays unqualified and system audio stays fenced. These
tests pin that default on the M4 chain rig (fake CoreAudio properties only).
"""

from __future__ import annotations

from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.config import Config
from tests import native_pipeline_harness as harness
from tests import test_real_route_chain as chain
from tests.native_pipeline_harness import native_pipeline
from tests.test_real_route_chain import (
    APP,
    _assert_applied,
    _assert_fenced,
    _prepare,
    _update,
)

env = chain.env  # the M4 chain rig's fake-HAL fixture


async def test_a_filtered_recording_fails_closed_at_its_first_rotation(env):
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        _prepare(owner)
        assert _update(owner, "include", 0).ok
        _assert_applied(owner, "include", [APP])
        tap = owner._aec_capture._handle
        owner._rotate_segment(60)
        assert owner._segment == 2 and owner._aec_capture._handle is tap
        assert owner._qualified_app_audio_route is None
        assert owner._routing_candidate_id == ""
        _assert_fenced(owner)
        routing = owner._tap_routing
        routing.request_refresh()
        routing.flush_requested()
        if routing._pending is not None:
            routing._pending.wait(5)
        _assert_fenced(owner)  # never All, never re-applied without qualification
        assert env.hal.descriptions[tap.tap_id].fields["bundles"] == (APP,)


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
    """A saved Only with the shipped closed gate: rotation stays inert and fenced."""
    env.monkeypatch.setattr(harness, "Config", Config)  # closed gate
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
