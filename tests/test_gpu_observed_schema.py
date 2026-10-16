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


def trigger_rows(count=25, energy=1.0):
    """Consecutive uncertain intervals spanning a full twenty-second workload."""
    return [
        dict(
            stream_id="a" * 32,
            sequence=i + 1,
            start_lower=(i - 1) - 0.01,
            start_upper=i - 1.0,
            end_lower=i - 0.01,
            end_upper=float(i),
            interval_seconds=1.0,
            interval_energy_joules=energy,
            occupancy_percent=20.0,
            scope="system_wide_device",
            frame_sha256="b" * 64,
        )
        for i in range(count)
    ]


def test_full_workload_cost_uses_whole_boundary_energy_without_proration():
    rows = trigger_rows()
    result = device_probe.bounded_device_cost(rows, "energy_joules_per_work", 20, 1)
    # First and last possible-overlap deltas contribute only to upper cost.
    assert result["lower_bound"] <= 19
    assert result["lower_bound"] == pytest.approx(19)
    assert result["upper_bound"] >= 21
    assert result["upper_bound"] == pytest.approx(21)
    assert result["value"] is None and result["available"]


@pytest.mark.parametrize(
    "damage",
    [
        "gap",
        "reset",
        "stream",
        "elapsed",
        "wide",
        "missing_start",
        "missing_end",
        "nan",
        "negative",
    ],
)
def test_bounded_cost_rejects_unproven_coverage_or_interval_identity(damage):
    rows = trigger_rows()
    if damage == "gap":
        rows.pop(5)
    elif damage == "reset":
        rows[5]["sequence"] = 1
    elif damage == "stream":
        rows[5]["stream_id"] = "c" * 32
    elif damage == "elapsed":
        rows[5]["interval_seconds"] = 0.5
    elif damage == "wide":
        rows[0]["start_lower"] -= 2
    elif damage == "missing_start":
        rows = rows[2:]
    elif damage == "missing_end":
        rows = rows[:20]
    elif damage == "nan":
        rows[5]["interval_energy_joules"] = float("nan")
    else:
        rows[5]["interval_energy_joules"] = -1
    with pytest.raises(EvidenceError):
        device_probe.bounded_device_cost(rows, "energy_joules_per_work", 20, 1)


def test_broad_cost_uncertainty_is_unavailable_even_with_narrow_clock_brackets():
    rows = trigger_rows()
    rows[1]["interval_energy_joules"] = 1000
    with pytest.raises(EvidenceError, match="cost uncertainty"):
        device_probe.bounded_device_cost(rows, "energy_joules_per_work", 20, 1)


def test_triggered_probe_preserves_bounds_and_rejects_missing_or_extra_sequences():
    import json

    rows = trigger_rows()
    # The collector writes absolute host monotonic bounds; cost uses relative copies.
    for row in rows:
        for key in ("start_lower", "start_upper", "end_lower", "end_upper"):
            row[key] += 100
    chunks = iter([b"".join(json.dumps(r).encode() + b"\0" for r in rows), b""])
    probe = resources.NulPlistDeviceProbe(
        lambda: next(chunks, b""), schema=device_probe.trigger_schema()
    )
    assert isinstance(probe, device_probe.TriggeredDeviceProbe)
    assert probe.boundary(after=120) == rows
    bad = dict(rows[-1], sequence=30)
    probe.read_chunk = lambda: json.dumps(bad).encode() + b"\0"
    with pytest.raises(EvidenceError, match="gap/reset/reorder"):
        probe.drain()


def test_conservative_pair_comparison_keeps_gain_and_latency_guards():
    from benchmarks.gpu_efficiency import compare
    from tests._live_summary_scheduler_rig import paired_policy_receipt

    receipt = paired_policy_receipt(100)
    for trial in receipt["trials"]:
        trial["duration_seconds"] = 20
        trial["device_timestamp_semantics"] = "triggered_interval_bounds"
        trial["device_samples"] = trigger_rows(
            energy=1 if trial["role"] == "baseline" else 0.8
        )
    assert compare(receipt)["decision"] == "candidate"
    candidate = next(t for t in receipt["trials"] if t["role"] == "candidate")
    # Point estimates would pass a 6% reduction, but worst-case bounds do not.
    candidate["device_samples"] = trigger_rows(energy=0.94)
    assert compare(receipt)["decision"] == "retain_baseline"
    candidate["device_samples"] = trigger_rows(energy=0.8)
    candidate["stt_lag_p95_seconds"] *= 1.051
    assert compare(receipt)["decision"] == "retain_baseline"


@pytest.mark.parametrize("mode", ["valid", "extra", "queued", "missing", "elapsed"])
def test_owned_supervisor_serializes_fake_child_and_cleans_up(
    monkeypatch, capsys, mode
):
    import json
    import os
    import subprocess
    from types import SimpleNamespace

    class Clock:
        now = 100.0

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            self.now += seconds

    clock = Clock()

    class Child:
        def __init__(self):
            self.stdout = self
            self.pending = b"unexpected" if mode == "queued" else b""
            self.sent = 0
            self.sent_at = []
            self.stopped = False
            self.closed = False

        def fileno(self):
            return 123456

        def poll(self):
            return 0 if self.stopped else None

        def read(self, _limit):
            result, self.pending = self.pending, b""
            return result

        def send_signal(self, sig):
            assert sig == __import__("signal").SIGINFO
            self.sent += 1
            self.sent_at.append(clock.now)
            self.pending = (
                b""
                if mode == "missing"
                else encoded(
                    frame(elapsed_ns=500_000_000 if mode == "elapsed" else 100_000_000)
                )
                + b"\0"
            )
            if mode == "missing":
                self.pending = b""
            if mode == "extra":
                self.pending *= 2

        def terminate(self):
            self.stopped = True

        def wait(self, timeout):
            assert timeout == 5 and self.stopped

        def kill(self):
            self.stopped = True

        def close(self):
            self.closed = True

    child = Child()

    def spawn(argv, **kwargs):
        assert argv == [
            "/usr/bin/powermetrics",
            "-i",
            "0",
            "-a",
            "0",
            "-s",
            "gpu_power",
            "-f",
            "plist",
            "-b",
            "0",
        ]
        assert kwargs == {"stdout": subprocess.PIPE}
        return child

    monkeypatch.setattr(subprocess, "Popen", spawn)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "set_blocking", lambda fd, flag: None)
    monkeypatch.setenv("SCARECROW_GPU_COLLECTION_AUTHORIZED", "1")
    monkeypatch.setattr(
        device_probe,
        "time",
        SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep),
    )
    if mode != "valid":
        with pytest.raises(EvidenceError):
            device_probe.collect_triggered(period=0.1, count=2)
        if mode == "queued":
            assert child.sent == 0
    else:
        device_probe.collect_triggered(period=0.1, count=2)
        records = [json.loads(s) for s in capsys.readouterr().out.split("\0") if s]
        assert len(records) == 2 and [r["sequence"] for r in records] == [1, 2]
        assert records[1]["start_lower"] == records[0]["end_lower"]
        assert records[0]["end_lower"] <= records[0]["end_upper"]
        import math

        assert records[-1]["end_upper"] == math.nextafter(child.sent_at[-1], math.inf)
    assert child.stopped and child.closed


def test_measurement_window_keeps_real_workload_clock_separate_from_bounds(tmp_path):
    from types import SimpleNamespace

    clock = SimpleNamespace(now=100.0)
    identity = {k: "a" * 64 for k in resources.MeasurementWindow.IDENTITY_FIELDS}
    rows = trigger_rows()
    for row in rows:
        for k in ("start_lower", "start_upper", "end_lower", "end_upper"):
            row[k] += 130

    class Probe:
        bounded_intervals = True
        schema = device_probe.trigger_schema()
        offset = 0

        def boundary(self, *, after):
            end = 2 if after == 130.5 else 22
            result = rows[self.offset : end]
            self.offset = end
            clock.now = max(clock.now, result[-1]["end_upper"])
            return result

        def drain(self):
            result = rows[self.offset : 11]
            self.offset = 11
            return result

    sampler = resources.ResourceSampler(
        clock=lambda: clock.now,
        rss_probe=lambda pid: 10,
        cpu_probe=lambda pid: clock.now,
    )
    window = resources.MeasurementWindow(
        model_path=tmp_path / "fake",
        expected_identity=identity,
        identity_probe=lambda: dict(identity),
        device_probe=Probe(),
        sampler=sampler,
        clock=lambda: clock.now,
    )
    window.ready(SimpleNamespace(pid=424242, alive=lambda: True))
    clock.now = 130.5
    window.begin()
    clock.now = 140
    window.poll()
    clock.now = 150.5
    result = window.finish()
    assert result["t0_monotonic_seconds"] == 130.5
    assert result["tf_monotonic_seconds"] == 150.5
    assert result["duration_seconds"] == 20
    assert result["device_timestamp_semantics"] == "triggered_interval_bounds"
    assert result["device_samples"][0]["start_lower"] < 0
    from fractions import Fraction

    for original, relative in zip(
        rows[: len(result["device_samples"])], result["device_samples"], strict=True
    ):
        for key in ("start_lower", "start_upper", "end_lower", "end_upper"):
            exact = Fraction(original[key]) - Fraction(result["t0_monotonic_seconds"])
            if key.endswith("lower"):
                assert Fraction(relative[key]) < exact
            else:
                assert Fraction(relative[key]) > exact
    for previous, current in zip(
        result["device_samples"], result["device_samples"][1:], strict=False
    ):
        assert previous["end_lower"] == current["start_lower"]
        assert previous["end_upper"] == current["start_upper"]
    cost = resources.device_cost(
        result["device_samples"],
        "energy_joules_per_work",
        20,
        1,
        result["device_timestamp_semantics"],
    )
    assert (cost["lower_bound"], cost["upper_bound"]) == pytest.approx((19, 21))


def test_zero_energy_bounds_are_available_without_a_gain_claim():
    result = device_probe.bounded_device_cost(
        trigger_rows(energy=0), "energy_joules_per_work", 20, 1
    )
    assert result["available"] and result["value"] is None
    assert result["lower_bound"] == result["upper_bound"] == 0


@pytest.mark.parametrize("privileged,authorized", [(False, True), (True, False)])
def test_trigger_collection_refuses_missing_authority_before_child(
    monkeypatch, privileged, authorized
):
    import os
    import subprocess

    monkeypatch.setattr(os, "geteuid", lambda: 0 if privileged else 501)
    monkeypatch.setenv(
        "SCARECROW_GPU_COLLECTION_AUTHORIZED", "1" if authorized else "0"
    )

    def forbidden(*args, **kwargs):
        pytest.fail("unauthorized collector child launched")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    with pytest.raises(EvidenceError, match="privileged collection"):
        device_probe.collect_triggered(period=0.1, count=2)


@pytest.mark.parametrize("future_ulps", [1, 2])
def test_trigger_clock_admits_only_the_outward_encoding_of_now(future_ulps):
    import json
    import math

    row = trigger_rows(count=1)[0]
    for key in ("start_lower", "start_upper", "end_lower", "end_upper"):
        row[key] += 100
    for _ in range(future_ulps):
        row["end_upper"] = math.nextafter(row["end_upper"], math.inf)
    chunks = iter([json.dumps(row).encode() + b"\0", b""])
    probe = resources.NulPlistDeviceProbe(
        lambda: next(chunks, b""),
        schema=device_probe.trigger_schema(),
        clock=lambda: 100.0,
    )
    if future_ulps == 1:
        assert probe.drain() == [row]
    else:
        with pytest.raises(EvidenceError, match="future trigger bracket"):
            probe.drain()
