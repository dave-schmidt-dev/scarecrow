"""Canonical device identity helpers and actual native topology baseline."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.devices import DeviceTopology
from scarecrow.devices.identity import external_device_count, self_excluded_uids
from tests.native_pipeline_harness import native_pipeline


def _owner(*, aec=None, mic_tap_handle=None):
    """Identity unit inputs include the original duck-typed partial handles."""
    owner = HeadlessCaptureExecutor(sys_audio=False)
    owner._aec_capture = aec
    owner._mic_tap_handle = mic_tap_handle
    return owner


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
    owner = _owner(
        aec=SimpleNamespace(aggregate_uid="live-aggregate"),
        mic_tap_handle=SimpleNamespace(aggregate_uid="cold-start-handle"),
    )

    assert owner._topology_identity()[0] == "live-aggregate"


def test_aggregate_uid_falls_back_to_the_handle_before_the_first_aec() -> None:
    owner = _owner(mic_tap_handle=SimpleNamespace(aggregate_uid="cold-start-handle"))

    assert owner._topology_identity()[0] == "cold-start-handle"


def test_aggregate_uid_tolerates_a_duck_typed_capture_without_the_attribute() -> None:
    """The AEC slot is duck-typed, so fakes and partials may omit the UID."""
    owner = _owner(
        aec=SimpleNamespace(),
        mic_tap_handle=SimpleNamespace(aggregate_uid="cold-start-handle"),
    )

    assert owner._topology_identity()[0] == "cold-start-handle"


def test_aggregate_uid_is_none_when_nothing_is_live() -> None:
    assert _owner()._topology_identity()[0] is None


def test_aggregate_device_id_reads_through_the_nested_handle() -> None:
    """The AEC wraps its handle; the ID lives one level down."""
    owner = _owner(aec=SimpleNamespace(_handle=SimpleNamespace(aggregate_id=99)))

    assert owner._topology_identity()[1] == 99


def test_aggregate_device_id_skips_a_non_integer_id() -> None:
    """A MagicMock-ish attribute must not be mistaken for a real device ID."""
    owner = _owner(
        aec=SimpleNamespace(_handle=SimpleNamespace(aggregate_id="not-an-int")),
        mic_tap_handle=SimpleNamespace(aggregate_id=5),
    )

    assert owner._topology_identity()[1] == 5


# ---------------------------------------------------------------------------
# snapshot_device_topology — computes a baseline, never assigns app state
# ---------------------------------------------------------------------------


async def test_snapshot_returns_a_self_excluded_baseline() -> None:
    async with native_pipeline(
        sys_audio=True,
        with_runtime=True,
        aggregate_uid_prefix="com.scarecrow.mictap-",
    ) as owner:
        topo = _topo(owner.aec_capture.aggregate_uid, "BuiltInMicrophoneDevice")
        with patch("scarecrow.devices.snapshot_device_topology", return_value=topo):
            assert not owner.sync_audio_devices_if_stale()
        assert owner._ca_device_count == 1
        assert owner._ca_device_uids == frozenset({"BuiltInMicrophoneDevice"})
        assert owner._ca_baseline_session is owner.session


async def test_snapshot_returns_none_on_enumeration_failure() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        with patch("scarecrow.devices.snapshot_device_topology", return_value=None):
            assert not owner.sync_audio_devices_if_stale()
        assert owner._ca_device_count is owner._ca_device_uids is None


async def test_snapshot_of_an_empty_topology_is_a_real_baseline_not_none() -> None:
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        with patch("scarecrow.devices.snapshot_device_topology", return_value=_topo()):
            assert not owner.sync_audio_devices_if_stale()
        assert owner._ca_device_count == 0
        assert owner._ca_device_uids == frozenset()
