"""Tests for the audio-plane helpers extracted from ScarecrowApp (Phase 7.1).

Focus: the aggregate-identity and device-topology functions, which had NO
direct coverage while they were private ScarecrowApp methods — they were
exercised only incidentally, through the device-refresh paths in
``test_app_aec_routing.py``. They are the CR-1 guard: the app re-mints its
mic+tap aggregate UID on every rebuild, so a staleness compare that fails to
exclude Scarecrow's OWN virtual devices reads each self-rebuild as an external
hot-plug and drives an infinite refresh loop. Pinning the exclusion directly is
much cheaper than re-deriving it from a full refresh journey.

The far-sink, gap-accounting, and diagnostic helpers on the same module keep
their existing coverage in ``test_aec_far_tee.py``, ``test_app_sys_audio.py``,
and ``test_restart_phase_hook.py``, which now drive them through
``app._plane``.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from scarecrow.audio_plane import (
    AudioPlane,
    AudioPlaneBindings,
    DeviceBaseline,
    external_device_count,
    self_excluded_uids,
)
from scarecrow.devices import DeviceTopology


def _plane(*, aec=None, mic_tap_handle=None, sys_audio_enabled=True) -> AudioPlane:
    """Build a plane whose only live bindings are the two aggregate slots."""
    return AudioPlane(
        AudioPlaneBindings(
            sys_audio_enabled=sys_audio_enabled,
            far_sink_holder=SimpleNamespace(target=None),
            session=lambda: None,
            elapsed=lambda: 0,
            aec_capture=lambda: aec,
            sys_capture=lambda: None,
            audio_recorder=lambda: None,
            mic_tap_handle=lambda: mic_tap_handle,
            on_warning=lambda *a, **k: None,
            on_error=lambda *a, **k: None,
            on_status=lambda *a, **k: None,
            run_teardown_off_loop=lambda *a, **k: None,
        )
    )


def _topo(*uids: str, count: int | None = None) -> DeviceTopology:
    return DeviceTopology(
        count=len(uids) if count is None else count, uids=frozenset(uids)
    )


# ---------------------------------------------------------------------------
# self_excluded_uids — the CR-1 exclusion
# ---------------------------------------------------------------------------


def test_excludes_every_scarecrow_owned_uid_namespace() -> None:
    """Both current and legacy Scarecrow virtual-device prefixes are dropped.

    Filtering only the CURRENTLY installed UID is the bug this guards: the
    replacement aggregate carries a fresh UID that would otherwise look like
    an external hot-plug for the duration of the handover.
    """
    topo = _topo(
        "com.scarecrow.mictap-AAAA",
        "com.scarecrow.tap-BBBB",
        "BuiltInMicrophoneDevice",
        "AppleUSBAudioEngine:Shure",
    )

    assert self_excluded_uids(topo, self_uid=None) == frozenset(
        {"BuiltInMicrophoneDevice", "AppleUSBAudioEngine:Shure"}
    )


def test_excludes_a_duck_typed_self_uid_outside_the_namespace() -> None:
    """A handle whose UID doesn't match the prefixes is still excluded by name."""
    topo = _topo("fake-test-aggregate", "BuiltInMicrophoneDevice")

    assert self_excluded_uids(topo, self_uid="fake-test-aggregate") == frozenset(
        {"BuiltInMicrophoneDevice"}
    )


def test_excludes_the_id_fallback_sentinel_during_an_unstable_uid_read() -> None:
    """``id:<device_id>`` stands in when a CoreAudio UID read fails briefly.

    Without this, an aggregate mid-teardown drops out of the excluded set and
    the very next staleness tick sees a phantom device change.
    """
    topo = _topo("id:42", "BuiltInMicrophoneDevice")

    assert self_excluded_uids(topo, self_uid=None, self_device_id=42) == frozenset(
        {"BuiltInMicrophoneDevice"}
    )


# ---------------------------------------------------------------------------
# external_device_count — sourced independently of the UID set
# ---------------------------------------------------------------------------


def test_external_count_subtracts_scarecrow_devices_from_the_reported_count() -> None:
    topo = _topo("com.scarecrow.mictap-AAAA", "BuiltInMicrophoneDevice")

    assert external_device_count(topo) == 1


def test_external_count_subtracts_the_id_fallback_only_when_present() -> None:
    """The sentinel is subtracted when it's really in the set, never blindly."""
    present = _topo("id:7", "BuiltInMicrophoneDevice")
    absent = _topo("BuiltInMicrophoneDevice")

    assert external_device_count(present, 7) == 1
    assert external_device_count(absent, 7) == 1


def test_external_count_never_goes_negative() -> None:
    """``count`` is sourced independently of ``uids`` and can legitimately lag.

    DeviceTopology documents that the two fields are gathered separately so a
    per-device UID-read failure can't desync them — which means the excluded
    set can outnumber ``count``. Clamping at zero keeps a transient skew from
    turning into a negative baseline that never compares equal again.
    """
    topo = _topo("com.scarecrow.mictap-A", "com.scarecrow.tap-B", count=1)

    assert external_device_count(topo) == 0


# ---------------------------------------------------------------------------
# Aggregate identity — live AEC first, one-shot handle as fallback
# ---------------------------------------------------------------------------


def test_aggregate_uid_prefers_the_live_aec_over_the_one_shot_handle() -> None:
    """Sourcing live from the AEC covers rebuild paths the refresh never sees."""
    plane = _plane(
        aec=SimpleNamespace(aggregate_uid="live-aggregate"),
        mic_tap_handle=SimpleNamespace(aggregate_uid="cold-start-handle"),
    )

    assert plane.self_aggregate_uid() == "live-aggregate"


def test_aggregate_uid_falls_back_to_the_handle_before_the_first_aec() -> None:
    plane = _plane(mic_tap_handle=SimpleNamespace(aggregate_uid="cold-start-handle"))

    assert plane.self_aggregate_uid() == "cold-start-handle"


def test_aggregate_uid_tolerates_a_duck_typed_capture_without_the_attribute() -> None:
    """The AEC slot is duck-typed, so fakes and partials may omit the UID."""
    plane = _plane(
        aec=SimpleNamespace(),
        mic_tap_handle=SimpleNamespace(aggregate_uid="cold-start-handle"),
    )

    assert plane.self_aggregate_uid() == "cold-start-handle"


def test_aggregate_uid_is_none_when_nothing_is_live() -> None:
    assert _plane().self_aggregate_uid() is None


def test_aggregate_device_id_reads_through_the_nested_handle() -> None:
    """The AEC wraps its handle; the ID lives one level down."""
    plane = _plane(aec=SimpleNamespace(_handle=SimpleNamespace(aggregate_id=99)))

    assert plane.self_aggregate_device_id() == 99


def test_aggregate_device_id_skips_a_non_integer_id() -> None:
    """A MagicMock-ish attribute must not be mistaken for a real device ID."""
    plane = _plane(
        aec=SimpleNamespace(_handle=SimpleNamespace(aggregate_id="not-an-int")),
        mic_tap_handle=SimpleNamespace(aggregate_id=5),
    )

    assert plane.self_aggregate_device_id() == 5


# ---------------------------------------------------------------------------
# snapshot_device_topology — computes a baseline, never assigns app state
# ---------------------------------------------------------------------------


def test_snapshot_returns_a_self_excluded_baseline() -> None:
    topo = _topo("com.scarecrow.mictap-AAAA", "BuiltInMicrophoneDevice")
    plane = _plane(aec=SimpleNamespace(aggregate_uid="com.scarecrow.mictap-AAAA"))

    with patch("scarecrow.devices.snapshot_device_topology", return_value=topo):
        baseline = plane.snapshot_device_topology()

    assert baseline == DeviceBaseline(
        count=1, uids=frozenset({"BuiltInMicrophoneDevice"})
    )


def test_snapshot_returns_none_on_enumeration_failure() -> None:
    """None (not a zeroed baseline) preserves the reset-BOTH-to-None contract.

    An empty device list is a real topology; only an enumeration failure is
    None, and the caller re-bootstraps on the next staleness tick.
    """
    with patch("scarecrow.devices.snapshot_device_topology", return_value=None):
        assert _plane().snapshot_device_topology() is None


def test_snapshot_of_an_empty_topology_is_a_real_baseline_not_none() -> None:
    with patch("scarecrow.devices.snapshot_device_topology", return_value=_topo()):
        assert _plane().snapshot_device_topology() == DeviceBaseline(
            count=0, uids=frozenset()
        )
