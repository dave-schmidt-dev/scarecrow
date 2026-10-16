"""Offline device schema normalization and bounded producer-frame admission.

The observed Tahoe profile has evidenced units but unresolved, whole-second
producer endpoint timing. It is deliberately unavailable for measurement.
"""

from __future__ import annotations

import datetime
import hashlib
import math
import plistlib
import time
from itertools import pairwise
from pathlib import Path

from .manifest import number, require

UNIT_SOURCES = {
    "energy": "https://github.com/hakaru/MacSlowCooker/blob/main/Shared/PowerMetricsParser.swift",
    "energy_fixture": "https://github.com/hakaru/MacSlowCooker/blob/main/MacSlowCookerTests/PowerMetricsParserTests.swift",
    "occupancy": "https://github.com/tlkh/asitop/blob/main/asitop/parsers.py",
}
OBSERVED_PROFILE = "powermetrics_delta_mj_idle_v1"


def parse_observed_device_frame(payload: bytes) -> dict:
    """Normalize one interval delta; never subtract it as a cumulative counter.

    Units follow the linked primary parser and numeric fixture. Timestamp
    endpoint semantics are not established by those sources or integer-second
    captured dates. The returned value makes no measurement-admission claim.
    """
    require(
        isinstance(payload, bytes) and 0 < len(payload) <= 1024 * 1024,
        "observed frame byte limit",
    )
    data = plistlib.loads(payload)
    require(isinstance(data, dict), "observed plist object")
    require(data.get("is_delta") is True, "observed interval delta required")
    stamp = data.get("timestamp")
    require(isinstance(stamp, datetime.datetime), "observed producer datetime required")
    require(
        stamp.tzinfo is None or stamp.utcoffset() == datetime.timedelta(0),
        "observed producer UTC required",
    )
    seconds = stamp.replace(tzinfo=datetime.UTC).timestamp()
    require(math.isfinite(seconds), "observed finite producer timestamp")
    elapsed_ns = data.get("elapsed_ns")
    require(
        number(elapsed_ns) and elapsed_ns > 0, "observed positive elapsed_ns required"
    )
    interval = elapsed_ns / 1_000_000_000
    require(number(interval) and interval > 0, "observed finite interval required")
    gpu = data.get("gpu")
    require(isinstance(gpu, dict), "observed GPU object required")
    energy, idle = gpu.get("gpu_energy"), gpu.get("idle_ratio")
    require(
        energy is None or (number(energy) and energy >= 0), "observed mJ energy range"
    )
    require(
        idle is None or (number(idle) and 0 <= idle <= 1), "observed idle ratio range"
    )
    power = energy / interval if energy is not None else None
    joules = energy / 1000 if energy is not None else None
    require(power is None or number(power), "observed finite converted power")
    return {
        "producer_timestamp": stamp.isoformat(),
        "producer_seconds": seconds,
        "elapsed_ns": elapsed_ns,
        "energy_millijoules": energy,
        "interval_seconds": interval,
        "interval_energy_joules": joules,
        "power_mw": power,
        "occupancy_percent": (1 - idle) * 100 if idle is not None else None,
        "scope": "system_wide_device",
        "timestamp_semantics": "unresolved_delta_interval",
    }


def observed_device_schema(payload: bytes) -> dict:
    """Describe observed bytes/source units honestly; this profile is unqualified."""
    parse_observed_device_frame(payload)
    return {
        "schema_version": 2,
        "verification": "observed_frame_source_units",
        "profile": OBSERVED_PROFILE,
        "sample_sha256": hashlib.sha256(payload).hexdigest(),
        "adapter_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "timestamp_kind": "utc_datetime",
        "timestamp_key": "timestamp",
        "timestamp_semantics": "unresolved_delta_interval",
        "timestamp_resolution_seconds": 1 if payload.startswith(b"<?xml") else None,
        "energy_path": ["gpu", "gpu_energy"],
        "energy_unit": "mJ",
        "elapsed_path": ["elapsed_ns"],
        "elapsed_unit": "ns",
        "delta_path": ["is_delta"],
        "occupancy_path": ["gpu", "idle_ratio"],
        "occupancy_unit": "idle_ratio",
        "converted_power_unit": "mW",
        "converted_occupancy_unit": "percent",
        "unit_sources": dict(UNIT_SOURCES),
    }


def observed_interval_contiguity(samples: list[dict]) -> dict:
    """Check interval alignment without choosing an unproved timestamp endpoint.

    Exact interval-end coverage would need each endpoint difference to equal
    that frame's elapsed interval. Current captured timestamp precision cannot
    establish this, and the start/end meaning is independently unresolved.
    """
    require(
        isinstance(samples, list) and 2 <= len(samples) <= 10000,
        "observed chronology sample count",
    )
    errors = []
    for previous, current in pairwise(samples):
        require(
            number(current.get("interval_seconds")) and current["interval_seconds"] > 0,
            "observed positive chronology interval",
        )
        delta = current["producer_seconds"] - previous["producer_seconds"]
        require(number(delta) and delta > 0, "observed producer order")
        errors.append(abs(delta - current["interval_seconds"]))
    return {
        "qualified": False,
        "reason": "producer timestamp endpoint/resolution unavailable",
        "sample_count": len(samples),
        "max_interval_end_alignment_error_seconds": max(errors),
        "interval_end_alignment_within_microsecond": max(errors) <= 0.000001,
    }


class NulPlistDeviceProbe:
    """Bounded ordered producer samples; regular drain never waits for new data."""

    def __new__(cls, read_chunk, *, schema, **kwargs):
        if isinstance(schema, dict) and schema.get("profile") == TRIGGER_PROFILE:
            return TriggeredDeviceProbe(read_chunk, schema=schema, **kwargs)
        return super().__new__(cls)

    def __init__(
        self,
        read_chunk,
        *,
        schema,
        clock=time.monotonic,
        wall_clock=time.time,
        sleep=time.sleep,
        progress=None,
        timeout=5.0,
    ):
        if isinstance(schema, dict) and schema.get("profile") == OBSERVED_PROFILE:
            require(
                schema.get("verification") == "observed_frame_source_units",
                "observed source-units verification required",
            )
            require(
                schema.get("energy_unit") == "mJ"
                and schema.get("elapsed_unit") == "ns"
                and schema.get("occupancy_unit") == "idle_ratio"
                and schema.get("unit_sources") == UNIT_SOURCES,
                "observed source units unavailable",
            )
            require(
                schema.get("timestamp_semantics") == "unresolved_delta_interval",
                "unverified observed timestamp semantics",
            )
            require(
                False, "observed producer timestamp endpoint/resolution unavailable"
            )
        require(
            isinstance(schema, dict)
            and schema.get("schema_version") == 1
            and schema.get("verification") == "owner_verified_sample",
            "device schema unavailable",
        )
        require(
            set(schema)
            == {
                "schema_version",
                "verification",
                "timestamp_kind",
                "timestamp_key",
                "timestamp_semantics",
                "power_unit",
                "occupancy_unit",
                "power_path",
                "occupancy_path",
                "sample_sha256",
            },
            "device schema fields",
        )
        require(
            schema.get("timestamp_kind") in {"utc_datetime", "unix_seconds"}
            and isinstance(schema.get("timestamp_key"), str),
            "producer timestamp schema",
        )
        require(
            schema.get("timestamp_semantics")
            in {"instantaneous", "interval_end_average", "interval_start_average"},
            "producer timestamp semantics",
        )
        require(
            schema.get("power_unit") == "mW"
            and schema.get("occupancy_unit") == "percent",
            "producer counter units",
        )
        for key in ("power_path", "occupancy_path"):
            path = schema.get(key)
            require(
                isinstance(path, list)
                and 0 < len(path) <= 8
                and all(isinstance(k, str) and 0 < len(k) <= 100 for k in path),
                "producer counter paths",
            )
        receipt = schema.get("sample_sha256")
        require(
            isinstance(receipt, str)
            and len(receipt) == 64
            and all(c in "0123456789abcdef" for c in receipt),
            "verified sample receipt",
        )
        require(number(timeout) and 0 < timeout <= 30, "device read deadline")
        self.read_chunk, self.schema = read_chunk, dict(schema)
        self.clock, self.wall_clock, self.sleep = clock, wall_clock, sleep
        self.progress = progress or (lambda: None)
        self.timeout, self.buffer = timeout, b""
        self.offset = self.last_stamp = None
        self.calibrations = []

    def _decode(self, frame):
        import datetime
        import plistlib

        data = plistlib.loads(frame)
        require(isinstance(data, dict), "device plist object")
        stamp = data.get(self.schema["timestamp_key"])
        if self.schema["timestamp_kind"] == "utc_datetime":
            require(isinstance(stamp, datetime.datetime), "producer UTC timestamp")
            stamp = stamp.replace(tzinfo=datetime.UTC).timestamp()
        require(number(stamp), "producer timestamp missing")
        before = self.clock()
        wall = self.wall_clock()
        after = self.clock()
        require(after - before <= 0.01, "clock calibration uncertainty")
        offset = wall - (before + after) / 2
        require(
            self.offset is None or abs(offset - self.offset) <= 0.01,
            "producer clock drift",
        )
        self.offset = offset
        sample_time = (before + after) / 2 + (stamp - wall)
        require(sample_time <= after, "future producer timestamp")
        require(
            self.last_stamp is None or sample_time > self.last_stamp,
            "producer sample order",
        )
        self.last_stamp = sample_time
        values = []
        for name in ("power_path", "occupancy_path"):
            value = data
            for key in self.schema[name]:
                value = value.get(key) if isinstance(value, dict) else None
            require(value is None or (number(value) and value >= 0), "device counter")
            values.append(value)
        require(values[1] is None or values[1] <= 100, "residency percent")
        require(len(self.calibrations) < 10000, "device calibration limit")
        self.calibrations.append(
            dict(
                monotonic_before=before,
                monotonic_after=after,
                wall_seconds=wall,
                producer_wall_seconds=stamp,
            )
        )
        return dict(
            monotonic_seconds=sample_time,
            scope="system_wide_device",
            power_mw=values[0],
            occupancy_percent=values[1],
        )

    def drain(self, *, after=None):
        """Drain every complete ordered frame available now, with bounded work."""
        rows = []
        for _ in range(16):
            chunk = self.read_chunk()
            require(
                isinstance(chunk, bytes) and len(chunk) <= 65536, "device read size"
            )
            self.buffer += chunk
            require(len(self.buffer) <= 1024 * 1024, "device frame byte limit")
            while b"\0" in self.buffer:
                frame, self.buffer = self.buffer.split(b"\0", 1)
                row = self._decode(frame)
                if after is None or row["monotonic_seconds"] > after:
                    rows.append(row)
                require(len(rows) <= 256, "device poll sample limit")
            if not chunk:
                return rows
        raise ValueError("device poll byte limit")

    def boundary(self, *, after=None):
        """Wait only at t0/tf, retaining intervening in-window samples as well."""
        started = last_progress = self.clock()
        rows = []
        while self.clock() - started < self.timeout:
            drained = self.drain(after=after)
            rows.extend(
                row
                for row in drained
                if after is not None or row["monotonic_seconds"] >= started
            )
            require(len(rows) <= 10000, "device boundary sample limit")
            if rows and rows[-1]["monotonic_seconds"] >= started:
                return rows
            if self.clock() - last_progress >= 1:
                self.progress()
                last_progress = self.clock()
            self.sleep(0.01)
        raise ValueError("fresh producer sample unavailable before deadline")

    def __call__(self):
        return self.boundary()[0]


TRIGGER_PROFILE = "owned_siginfo_delta_bounds_v1"


def trigger_schema():
    """Describe causal bounds; actual host ordering is checked on each record."""
    return {
        "schema_version": 3,
        "profile": TRIGGER_PROFILE,
        "verification": "documented_trigger_runtime_checks",
        "timestamp_semantics": "triggered_interval_bounds",
        "unit_sources": dict(UNIT_SOURCES),
        "energy_unit": "mJ",
        "elapsed_unit": "ns",
        "occupancy_unit": "idle_ratio",
    }


def validate_trigger_record(row, previous=None, *, relative=False):
    """Validate sequence, causal brackets and delta duration without point times."""
    require(
        isinstance(row, dict)
        and set(row)
        == {
            "stream_id",
            "sequence",
            "start_lower",
            "start_upper",
            "end_lower",
            "end_upper",
            "interval_seconds",
            "interval_energy_joules",
            "occupancy_percent",
            "scope",
            "frame_sha256",
        },
        "trigger record fields",
    )
    require(
        isinstance(row["stream_id"], str)
        and len(row["stream_id"]) == 32
        and all(c in "0123456789abcdef" for c in row["stream_id"]),
        "owned stream identity",
    )
    require(type(row["sequence"]) is int and row["sequence"] >= 1, "trigger sequence")
    require(
        isinstance(row["frame_sha256"], str)
        and len(row["frame_sha256"]) == 64
        and all(c in "0123456789abcdef" for c in row["frame_sha256"]),
        "trigger frame receipt",
    )
    for key in (
        "start_lower",
        "start_upper",
        "end_lower",
        "end_upper",
        "interval_seconds",
        "interval_energy_joules",
    ):
        require(
            number(row[key])
            and (
                row[key] >= 0
                or (
                    relative
                    and key in {"start_lower", "start_upper", "end_lower", "end_upper"}
                )
            ),
            "finite trigger bounds/counters",
        )
    a, b, c, d = (
        row[k] for k in ("start_lower", "start_upper", "end_lower", "end_upper")
    )
    require(
        a <= b < c <= d and b - a <= 1 and d - c <= 1, "trigger ordering/uncertainty"
    )
    require(
        row["interval_seconds"] > 0 and c - b <= row["interval_seconds"] <= d - a,
        "delta elapsed outside trigger bounds",
    )
    require(row["scope"] == "system_wide_device", "trigger scope")
    require(
        row["occupancy_percent"] is None
        or (number(row["occupancy_percent"]) and 0 <= row["occupancy_percent"] <= 100),
        "trigger occupancy",
    )
    if previous is not None:
        require(
            row["stream_id"] == previous["stream_id"]
            and row["sequence"] == previous["sequence"] + 1
            and (a, b) == (previous["end_lower"], previous["end_upper"]),
            "trigger gap/reset/reorder",
        )


def bounded_device_cost(samples, metric, duration, work):
    """Bound whole-workload cost with contained versus possibly overlapping deltas.

    No uniform power within a boundary interval is assumed. Its entire positive
    energy contributes to the upper bound, and none to the lower bound.
    """
    require(
        metric in {"energy_joules_per_work", "occupancy_percent_seconds_per_work"},
        "metric",
    )
    require(
        number(duration) and duration > 0 and type(work) is int and work > 0,
        "bounded work/duration",
    )
    require(
        isinstance(samples, list) and 2 <= len(samples) <= 10000,
        "bounded sample coverage",
    )
    lower = upper = 0.0
    previous = None
    for row in samples:
        validate_trigger_record(row, previous, relative=True)
        previous = row
        cost = row["interval_energy_joules"]
        if metric == "occupancy_percent_seconds_per_work":
            require(
                row["occupancy_percent"] is not None, "bounded occupancy unavailable"
            )
            cost = row["occupancy_percent"] * row["interval_seconds"]
        require(number(cost), "finite bounded cost")
        if row["start_lower"] >= 0 and row["end_upper"] <= duration:
            lower = max(
                0.0,
                math.nextafter(
                    lower + max(0.0, math.nextafter(cost, -math.inf)), -math.inf
                ),
            )
        if row["end_upper"] > 0 and row["start_lower"] < duration:
            upper = (
                math.nextafter(upper + math.nextafter(cost, math.inf), math.inf)
                if cost
                else upper
            )
    require(
        samples[0]["start_upper"] <= 0 and samples[-1]["end_lower"] >= duration,
        "incomplete bounded workload coverage",
    )
    require(number(lower) and number(upper), "finite cost bounds")
    require(
        upper == 0 or upper - lower <= upper * 0.1,
        "excessive whole-workload cost uncertainty",
    )
    return {
        "value": None,
        "lower_bound": max(0.0, math.nextafter(lower / work, -math.inf)),
        "upper_bound": math.nextafter(upper / work, math.inf) if upper else 0.0,
        "available": True,
        "unit": metric,
        "scope": "system_wide_device",
        "reason": "conservative whole-interval bounds; no point estimate",
    }


class TriggeredDeviceProbe:
    """Read owned-supervisor envelopes; never signal or launch any process here."""

    bounded_intervals = True

    def __init__(
        self,
        read_chunk,
        *,
        schema,
        clock=time.monotonic,
        sleep=time.sleep,
        progress=None,
        timeout=5.0,
        **_unused,
    ):
        require(schema == trigger_schema(), "trigger schema drift")
        require(number(timeout) and 0 < timeout <= 30, "trigger read timeout")
        self.read_chunk, self.schema, self.clock, self.sleep = (
            read_chunk,
            dict(schema),
            clock,
            sleep,
        )
        self.progress, self.timeout = progress or (lambda: None), timeout
        self.buffer, self.previous, self.calibrations = b"", None, []

    def drain(self, *, after=None):
        """Retain every consecutive interval, including possible boundary overlap."""
        import json

        rows = []
        for _ in range(16):
            chunk = self.read_chunk()
            require(isinstance(chunk, bytes), "trigger stream bytes")
            self.buffer += chunk
            require(len(self.buffer) <= 1024 * 1024, "trigger buffer bound")
            while b"\0" in self.buffer:
                frame, self.buffer = self.buffer.split(b"\0", 1)
                require(len(frame) <= 8192, "trigger envelope bound")
                row = json.loads(frame)
                validate_trigger_record(row, self.previous)
                require(
                    row["end_upper"] <= math.nextafter(self.clock(), math.inf),
                    "future trigger bracket",
                )
                self.previous = row
                rows.append(row)
                require(len(rows) <= 10000, "trigger drain bound")
            if not chunk:
                break
        return rows

    def boundary(self, *, after):
        """Wait until a whole later endpoint bracket proves workload coverage."""
        deadline, rows = self.clock() + self.timeout, []
        while self.clock() < deadline:
            rows.extend(self.drain())
            require(len(rows) <= 10000, "trigger boundary bound")
            if rows and rows[-1]["end_lower"] >= after:
                return rows
            self.progress()
            self.sleep(0.01)
        require(False, "trigger boundary timeout")


def collect_triggered(
    *, period=0.25, count=1000
):  # pragma: no cover - owner-only host action
    """Own one future privileged child and serialize requests into bounded records.

    The documented trigger is causal, not synchronous. Signal-send and complete
    frame receipt remain endpoint bounds. Only this explicit CLI launches it.
    """
    import json
    import os
    import signal
    import subprocess
    import sys
    import uuid

    require(
        os.geteuid() == 0
        and os.environ.get("SCARECROW_GPU_COLLECTION_AUTHORIZED") == "1",
        "owner-arranged privileged collection required",
    )
    require(
        number(period)
        and 0.1 <= period <= 2
        and type(count) is int
        and 2 <= count <= 10000,
        "bounded trigger period/count",
    )
    print(
        "Starting owned GPU collector; periodic sampling disabled",
        file=sys.stderr,
        flush=True,
    )
    child = subprocess.Popen(
        [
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
        ],
        stdout=subprocess.PIPE,
    )
    stream_id, previous, previous_row = uuid.uuid4().hex, None, None
    try:
        os.set_blocking(child.stdout.fileno(), False)
        time.sleep(2)  # initialization is discarded; never admitted as workload
        for sequence in range(count + 1):
            require(child.poll() is None, "owned collector exited")
            require(
                not child.stdout.read(1048577), "queued/unsolicited collector frame"
            )
            before = math.nextafter(time.monotonic(), -math.inf)
            child.send_signal(signal.SIGINFO)
            data, deadline = b"", before + 5
            while b"\0" not in data and time.monotonic() < deadline:
                chunk = child.stdout.read(65536)
                if chunk:
                    data += chunk
                else:
                    require(child.poll() is None, "owned collector died during request")
                    time.sleep(0.001)
                require(len(data) <= 1048576, "owned collector frame bound")
            after = math.nextafter(time.monotonic(), math.inf)
            require(
                data.endswith(b"\0") and data.count(b"\0") == 1,
                "missing/extra/partial trigger frame",
            )
            require(
                not child.stdout.read(1048577), "unsolicited trailing collector frame"
            )
            sample = parse_observed_device_frame(data[:-1])
            require(
                sample["interval_energy_joules"] is not None,
                "trigger energy unavailable",
            )
            if previous is not None:
                row = {
                    "stream_id": stream_id,
                    "sequence": sequence,
                    "start_lower": previous[0],
                    "start_upper": previous[1],
                    "end_lower": before,
                    "end_upper": after,
                    "interval_seconds": sample["interval_seconds"],
                    "interval_energy_joules": sample["interval_energy_joules"],
                    "occupancy_percent": sample["occupancy_percent"],
                    "scope": "system_wide_device",
                    "frame_sha256": hashlib.sha256(data[:-1]).hexdigest(),
                }
                validate_trigger_record(row, previous_row)
                previous_row = row
                sys.stdout.write(json.dumps(row) + "\0")
                sys.stdout.flush()
            previous = (before, after)
            print(
                f"GPU trigger {sequence}/{count}; bracket {after - before:.6f}s",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(period)
    finally:
        active_failure = sys.exc_info()[0] is not None
        try:
            if child.poll() is None:
                child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):
            print("Owned GPU collector cleanup failed", file=sys.stderr, flush=True)
            if not active_failure:
                raise
        finally:
            child.stdout.close()


if __name__ == "__main__":  # pragma: no cover - explicit owner CLI
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--triggered", action="store_true", required=True)
    parser.add_argument("--period", type=float, default=0.25)
    parser.add_argument("--count", type=int, default=1000)
    options = parser.parse_args()
    collect_triggered(period=options.period, count=options.count)
