"""Offline observed-schema conversion, refusal and extracted direct-path coverage."""

from __future__ import annotations

import datetime
import hashlib
import plistlib

import pytest

from benchmarks._pipeline_qualification import device_probe, resources
from benchmarks._pipeline_qualification.manifest import EvidenceError


def frame(*, stamp=0, energy=5000, idle=0.25, elapsed_ns=1_000_000_000, **changes):
    """Generate a fixture shaped like the captured frame; never read a collector."""
    data = {
        "timestamp": datetime.datetime(2026, 10, 16)
        + datetime.timedelta(seconds=stamp),
        "elapsed_ns": elapsed_ns,
        "is_delta": True,
        "gpu": {"gpu_energy": energy, "idle_ratio": idle},
    }
    data.update(changes)
    return data


def encoded(data):
    return plistlib.dumps(data)


@pytest.mark.parametrize(
    "energy,elapsed_ns,idle,power,active",
    [
        (5000, 1_000_000_000, 0.25, 5000, 75),
        (42, 2_000_000_000, 0, 21, 100),
        (0, 1_000_000_000, 1, 0, 0),
    ],
)
def test_observed_source_units_and_real_zero(energy, elapsed_ns, idle, power, active):
    result = device_probe.parse_observed_device_frame(
        encoded(frame(energy=energy, elapsed_ns=elapsed_ns, idle=idle))
    )
    assert result["power_mw"] == power
    assert result["occupancy_percent"] == active
    assert result["interval_energy_joules"] == energy / 1000
    assert result["elapsed_ns"] == elapsed_ns
    assert result["interval_seconds"] == elapsed_ns / 1_000_000_000
    assert result["timestamp_semantics"] == "unresolved_delta_interval"


def test_delta_energy_is_never_subtracted_as_cumulative():
    rows = [
        device_probe.parse_observed_device_frame(encoded(frame(stamp=i, energy=e)))
        for i, e in enumerate((10, 4))
    ]
    assert [r["interval_energy_joules"] for r in rows] == [0.01, 0.004]
    assert sum(r["interval_energy_joules"] for r in rows) == 0.014


@pytest.mark.parametrize("field", ["gpu_energy", "idle_ratio"])
def test_missing_optional_counter_stays_unavailable(field):
    data = frame()
    data["gpu"].pop(field)
    result = device_probe.parse_observed_device_frame(encoded(data))
    key = "power_mw" if field == "gpu_energy" else "occupancy_percent"
    assert result[key] is None


@pytest.mark.parametrize("delta", [False, None, 1, "true"])
def test_only_actual_delta_boolean_is_supported(delta):
    with pytest.raises(EvidenceError, match="observed interval delta required"):
        data = frame(is_delta=delta)
        if delta is None:
            data.pop("is_delta")
        device_probe.parse_observed_device_frame(encoded(data))


@pytest.mark.parametrize("elapsed", [0, -1, True, float("nan"), float("inf"), 1e-320])
def test_nonpositive_nonfinite_or_underflow_interval_refuses(elapsed):
    with pytest.raises(
        EvidenceError, match=r"observed .*interval|observed .*elapsed_ns"
    ):
        device_probe.parse_observed_device_frame(encoded(frame(elapsed_ns=elapsed)))


@pytest.mark.parametrize("energy", [-1, True, float("nan"), float("inf")])
def test_energy_range_and_finiteness(energy):
    with pytest.raises(EvidenceError, match="observed mJ energy range"):
        device_probe.parse_observed_device_frame(encoded(frame(energy=energy)))


def test_finite_input_with_overflowing_converted_power_refuses():
    with pytest.raises(EvidenceError, match="observed finite converted power"):
        device_probe.parse_observed_device_frame(
            encoded(frame(energy=1e308, elapsed_ns=1))
        )


@pytest.mark.parametrize("idle", [-0.1, 1.1, True, float("nan"), float("inf")])
def test_idle_ratio_range_and_finiteness(idle):
    with pytest.raises(EvidenceError, match="observed idle ratio range"):
        device_probe.parse_observed_device_frame(encoded(frame(idle=idle)))


@pytest.mark.parametrize("key", ["timestamp", "elapsed_ns", "is_delta", "gpu"])
def test_missing_required_observed_shape_refuses(key):
    data = frame()
    data.pop(key)
    with pytest.raises(EvidenceError):
        device_probe.parse_observed_device_frame(encoded(data))


@pytest.mark.parametrize("payload", [b"not a plist", b"", plistlib.dumps([])])
def test_malformed_frame_refuses(payload):
    with pytest.raises((EvidenceError, plistlib.InvalidFileException, ValueError)):
        device_probe.parse_observed_device_frame(payload)


def test_observed_schema_refuses_before_stream_effects_and_never_claims_owner_review():
    payload = encoded(frame())
    schema = device_probe.observed_device_schema(payload)
    assert schema["verification"] == "observed_frame_source_units"
    assert schema["sample_sha256"] == hashlib.sha256(payload).hexdigest()
    assert schema["energy_unit"] == "mJ" and schema["elapsed_unit"] == "ns"
    assert schema["timestamp_semantics"] == "unresolved_delta_interval"
    with pytest.raises(
        EvidenceError,
        match="observed producer timestamp endpoint/resolution unavailable",
    ):
        resources.NulPlistDeviceProbe(lambda: pytest.fail("stream read"), schema=schema)
    schema["timestamp_semantics"] = "interval_end_average"
    with pytest.raises(EvidenceError, match="unverified observed timestamp semantics"):
        resources.NulPlistDeviceProbe(lambda: pytest.fail("stream read"), schema=schema)


def test_unknown_units_remain_unavailable():
    schema = device_probe.observed_device_schema(encoded(frame()))
    schema["energy_unit"] = "unknown"
    with pytest.raises(EvidenceError, match="observed source units unavailable"):
        resources.NulPlistDeviceProbe(lambda: pytest.fail("stream read"), schema=schema)


@pytest.mark.parametrize("interval", [2_014_210_125, 2_000_000_000])
def test_chronology_does_not_invent_endpoint_even_when_durations_match(interval):
    rows = [
        device_probe.parse_observed_device_frame(
            encoded(frame(stamp=i * 2, elapsed_ns=interval))
        )
        for i in range(3)
    ]
    result = device_probe.observed_interval_contiguity(rows)
    assert not result["qualified"]
    assert result["interval_end_alignment_within_microsecond"] == (
        interval == 2_000_000_000
    )
    assert result["reason"] == "producer timestamp endpoint/resolution unavailable"


@pytest.mark.parametrize("stamp", [0, -1])
def test_observed_chronology_rejects_duplicate_or_reversed_time(stamp):
    rows = [
        device_probe.parse_observed_device_frame(encoded(frame(stamp=i)))
        for i in (0, stamp)
    ]
    with pytest.raises(EvidenceError, match="observed producer order"):
        device_probe.observed_interval_contiguity(rows)


def direct_schema():
    """Previously supported direct-schema fixture, explicitly synthetic."""
    return dict(
        schema_version=1,
        verification="owner_verified_sample",
        sample_sha256="f" * 64,
        timestamp_kind="unix_seconds",
        timestamp_key="producer",
        timestamp_semantics="instantaneous",
        power_unit="mW",
        occupancy_unit="percent",
        power_path=["gpu", "power"],
        occupancy_path=["gpu", "active"],
    )


def test_extracted_public_import_direct_framing_and_order_are_preserved():
    assert resources.NulPlistDeviceProbe is device_probe.NulPlistDeviceProbe
    payload = b"".join(
        plistlib.dumps({"producer": i, "gpu": {"power": i, "active": 50}}) + b"\0"
        for i in (1010, 1011)
    )
    chunks = [payload[:10], payload[10:], b""]
    probe = resources.NulPlistDeviceProbe(
        lambda: chunks.pop(0) if chunks else b"",
        schema=direct_schema(),
        clock=lambda: 12,
        wall_clock=lambda: 1012,
        sleep=lambda _: pytest.fail("drain blocked"),
    )
    assert [r["monotonic_seconds"] for r in probe.drain()] == [10, 11]


def test_extracted_direct_second_sample_clock_drift_is_still_rejected():
    now, wall = [10], [1010]
    chunks = [
        plistlib.dumps({"producer": 1010, "gpu": {"power": 1, "active": 50}}) + b"\0",
        b"",
    ]
    probe = resources.NulPlistDeviceProbe(
        lambda: chunks.pop(0) if chunks else b"",
        schema=direct_schema(),
        clock=lambda: now[0],
        wall_clock=lambda: wall[0],
    )
    assert probe.drain()[0]["monotonic_seconds"] == 10
    now[0], wall[0] = 11, 1012
    chunks.extend(
        [
            plistlib.dumps({"producer": 1011, "gpu": {"power": 1, "active": 50}})
            + b"\0",
            b"",
        ]
    )
    with pytest.raises(EvidenceError, match="producer clock drift"):
        probe.drain()


@pytest.mark.parametrize("stamp", ["2026-10-16", 0, True])
def test_wrong_producer_timestamp_type_is_unavailable(stamp):
    with pytest.raises(EvidenceError, match="observed producer datetime required"):
        device_probe.parse_observed_device_frame(encoded(frame(timestamp=stamp)))


@pytest.mark.parametrize("second", [1010, 1009])
def test_extracted_direct_duplicate_or_reversed_sample_refuses(second):
    chunks = [
        b"".join(
            plistlib.dumps({"producer": i, "gpu": {"power": 1, "active": 50}}) + b"\0"
            for i in (1010, second)
        ),
        b"",
    ]
    probe = resources.NulPlistDeviceProbe(
        lambda: chunks.pop(0) if chunks else b"",
        schema=direct_schema(),
        clock=lambda: 12,
        wall_clock=lambda: 1012,
    )
    with pytest.raises(EvidenceError, match="producer sample order"):
        probe.drain()
