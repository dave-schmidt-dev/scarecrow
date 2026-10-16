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
