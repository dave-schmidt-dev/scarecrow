"""Separate parent/owned-child observations; unsupported devices stay unknown."""

from __future__ import annotations

import os
import signal
import threading
import time
from collections.abc import Callable
from itertools import pairwise

from .manifest import number, require


class ResourceSampler:
    """Sample explicit PIDs only, with bytes and a declared seconds interval.

    Child RSS is never inferred from parent RSS or RUSAGE_CHILDREN (which only
    describes exited children). No process discovery or device runtime loading.
    """

    def __init__(
        self,
        *,
        interval_seconds: float = 1.0,
        rss_probe: Callable[[int], int | None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        cpu_probe: Callable[[int], float | None] | None = None,
    ) -> None:
        require(number(interval_seconds) and interval_seconds > 0, "resource interval")
        self.interval = interval_seconds
        self.probe = rss_probe or self._rss
        self.cpu_probe = cpu_probe or self._cpu
        self.clock = clock
        self.last: float | None = None
        self.observations: list[dict] = []

    @staticmethod
    def _rss(pid: int) -> int | None:
        try:
            import psutil
        except ImportError:
            return None
        try:
            return psutil.Process(pid).memory_info().rss
        except (psutil.Error, OSError):
            return None

    @staticmethod
    def _cpu(pid: int) -> float | None:
        try:
            import psutil
        except ImportError:
            return None
        try:
            times = psutil.Process(pid).cpu_times()
            return times.user + times.system
        except (psutil.Error, OSError):
            return None

    def sample(self, owned_child_pids: tuple[int, ...] = (), *, force=False) -> None:
        """Record current RSS independently for parent and each owned child."""
        now = self.clock()
        if not force and self.last is not None and now - self.last < self.interval:
            return
        self.last = now
        require(
            len(set(owned_child_pids)) == len(owned_child_pids), "duplicate child PID"
        )
        require(
            all(
                type(p) is int and p > 0 and p != os.getpid() for p in owned_child_pids
            ),
            "owned child PID",
        )
        self.observations.append(
            {
                "monotonic_seconds": now,
                "sampling_interval_seconds": self.interval,
                "parent": self._process(os.getpid()),
                "owned_children": [self._process(pid) for pid in owned_child_pids],
                "children_note": "mock owns no child" if not owned_child_pids else None,
            }
        )

    def _process(self, pid: int) -> dict:
        value = self.probe(pid)
        require(value is None or (type(value) is int and value >= 0), "RSS bytes")
        cpu = self.cpu_probe(pid)
        require(cpu is None or (number(cpu) and cpu >= 0), "CPU seconds")
        return {
            "pid": pid,
            "scope": "owned_pid",
            "cpu": {"value": cpu, "unit": "seconds", "available": cpu is not None},
            "rss": {"value": value, "unit": "bytes", "available": value is not None},
            "device_memory": {
                "value": None,
                "unit": "bytes",
                "available": False,
                "reason": "no supported device counter/runtime receipt",
            },
            "device_utilization": {
                "value": None,
                "unit": "percent",
                "available": False,
                "reason": "no supported device counter/runtime receipt",
            },
        }


def parse_device_plist(payload: bytes, elapsed_seconds: float) -> dict:
    """Parse one supplied powermetrics plist; never collect or infer PID GPU cost.

    Apple's GPU power field is mW; active residency is percent. Missing counters
    remain None. Callers supply post-warmup elapsed time, not wall-clock time.
    """
    import plistlib

    require(len(payload) <= 1024 * 1024, "device plist byte limit")
    require(number(elapsed_seconds) and elapsed_seconds >= 0, "device elapsed")
    data = plistlib.loads(payload)
    gpu = data.get("gpu", {})
    require(isinstance(gpu, dict), "GPU plist fields")
    power, occupancy = gpu.get("gpu_power"), gpu.get("gpu_active_residency")
    for value in (power, occupancy):
        require(value is None or (number(value) and value >= 0), "device counter")
    require(occupancy is None or occupancy <= 100, "residency percent")
    return {
        "elapsed_seconds": elapsed_seconds,
        "scope": "system_wide_device",
        "power_mw": power,
        "occupancy_percent": occupancy,
    }


def device_cost(
    samples: list[dict],
    metric: str,
    duration: float,
    work: int,
    semantics="instantaneous",
) -> dict:
    """Integrate full post-warmup device coverage; unavailable never becomes zero."""
    from benchmarks.live_summary_cadence import pct

    require(isinstance(samples, list) and len(samples) <= 10000, "device samples")
    require(
        metric in {"energy_joules_per_work", "occupancy_percent_seconds_per_work"},
        "metric",
    )
    field = "power_mw" if metric == "energy_joules_per_work" else "occupancy_percent"
    previous = -1
    for row in samples:
        require(
            isinstance(row, dict)
            and set(row)
            == {"elapsed_seconds", "scope", "power_mw", "occupancy_percent"},
            "device fields",
        )
        require(row["scope"] == "system_wide_device", "device scope")
        elapsed = row["elapsed_seconds"]
        require(number(elapsed) and previous < elapsed <= duration, "device interval")
        previous = elapsed
        for key in ("power_mw", "occupancy_percent"):
            value = row[key]
            require(
                value is None or (number(value) and value >= 0), "unavailable counter"
            )
        require(
            row["occupancy_percent"] is None or row["occupancy_percent"] <= 100,
            "occupancy",
        )
    values = [row[field] for row in samples]
    available = (
        len(samples) >= 2
        and samples[0]["elapsed_seconds"] == 0
        and samples[-1]["elapsed_seconds"] == duration
        and all(v is not None for v in values)
    )
    require(
        semantics
        in {"instantaneous", "interval_end_average", "interval_start_average"},
        "device timestamp semantics",
    )
    integral = None
    if available:
        integral = sum(
            (
                b[field]
                if semantics == "interval_end_average"
                else a[field]
                if semantics == "interval_start_average"
                else (a[field] + b[field]) / 2
            )
            * (b["elapsed_seconds"] - a["elapsed_seconds"])
            for a, b in pairwise(samples)
        )
        integral /= work * (1000 if field == "power_mw" else 1)
    return {
        "value": integral,
        "unit": metric,
        "available": available,
        "scope": "system_wide_device",
        "median": pct(values, 50) if available else None,
        "p95": pct(values, 95) if available else None,
        "sample_unit": "mW" if field == "power_mw" else "percent",
        "reason": None
        if available
        else "missing post-warmup device coverage/permission",
    }


def _bench_child_main(conn, gguf_path: str) -> None:  # pragma: no cover - spawn
    """Copy of the production child that streams and calibrates (see module doc)."""
    from scarecrow import live_summary_child as lsc

    os.nice(19)
    import warnings

    warnings.filterwarnings("ignore")
    try:
        from llama_cpp import Llama

        model = Llama(
            model_path=gguf_path, n_ctx=lsc.CHILD_CONTEXT, n_gpu_layers=-1,
            n_threads=lsc.CHILD_THREADS, n_batch=lsc.CHILD_BATCH,
            n_ubatch=lsc.CHILD_UBATCH, flash_attn=True, verbose=False,
        )  # fmt: skip
        tokens = model.tokenize(b"calibration text for a meeting " * 40)[:64]
        ubatch, step = [], []
        for _ in range(3):  # min of 3 discards runs that were SIGSTOPped
            model.reset()
            started = time.perf_counter()
            model.eval(tokens)
            ubatch.append(time.perf_counter() - started)
            started = time.perf_counter()
            model.eval(tokens[:1])
            step.append(time.perf_counter() - started)
        model.reset()
    except Exception as exc:
        conn.send(("error", f"{type(exc).__name__}: {exc}"))
        return
    conn.send(("ready", min(ubatch) * 1000, min(step) * 1000))
    while True:
        try:
            message = conn.recv()
        except (EOFError, OSError):
            return
        if not message or message[0] != "generate":
            return
        try:
            stream = model.create_chat_completion(
                messages=[
                    {"role": "system", "content": message[1]},
                    {"role": "user", "content": message[2]},
                ],
                max_tokens=lsc.CHILD_MAX_TOKENS, temperature=0.0, stream=True,
            )  # fmt: skip
            parts, first = [], True
            for chunk in stream:
                if first:
                    conn.send(("phase", "generate"))
                    first = False
                parts.append(chunk["choices"][0]["delta"].get("content") or "")
            conn.send(("ok", "".join(parts)))
        except Exception as exc:
            conn.send(("error", f"{type(exc).__name__}: {exc}"))


class Tracker:
    """Logical child phase (idle/load/prompt/generate) plus calibration."""

    def __init__(self) -> None:
        self.name, self.ubatch_ms, self.step_ms = "idle", 0.0, 0.0

    def drain_ms(self, phase: str) -> float:
        return {"prompt": self.ubatch_ms, "generate": self.step_ms}.get(phase, 0.0)


def create_bench_child(gguf_path, tracker):
    """Create the existing measured child lazily; import creates no runtime."""
    from scarecrow import live_summary_child as lsc

    class RetainedBenchChild(lsc.SpawnedChild):
        """``SpawnedChild`` that tracks phases and consumes the ready message."""

        def __init__(self, gguf_path, tracker: Tracker) -> None:
            super().__init__(gguf_path, target=_bench_child_main)
            self._tracker = tracker
            tracker.name = "load"
            self.ready_at = None

        def wait_ready(self, *, timeout=60.0, clock=time.monotonic):
            if self.ready_at is None:
                if not self._conn.poll(timeout):
                    raise TimeoutError("GGUF readiness unavailable")
                message = self._conn.recv()
                require(message[0] == "ready" and len(message) == 3, "GGUF readiness")
                self._tracker.ubatch_ms, self._tracker.step_ms = message[1:]
                self._tracker.name = "idle"
                self.ready_at = clock()
                self._ready = True
            return self.ready_at

        def alive(self):
            return self._proc.is_alive() and self._proc.exitcode is None

        def generate_request(self, request, *, timeout, active_clock=time.monotonic):
            return self.generate(request.system, request.prompt, timeout=timeout)

        def generate(self, system_prompt, user_content, *, timeout):
            self.wait_ready(timeout=timeout)
            deadline = time.monotonic() + timeout
            self._conn.send(("generate", system_prompt, user_content))
            tracker = self._tracker
            tracker.name = "prompt"
            while True:
                if not self._conn.poll(max(0.0, deadline - time.monotonic())):
                    raise TimeoutError("live summary child did not answer in time")
                message = self._conn.recv()
                if message[0] == "ready":
                    tracker.ubatch_ms, tracker.step_ms = message[1], message[2]
                    tracker.name = "prompt"  # the pending request starts now
                elif message[0] == "phase":
                    tracker.name = message[1]
                elif message[0] == "ok":
                    tracker.name = "idle"
                    return str(message[1])
                else:
                    tracker.name = "idle"
                    raise RuntimeError(f"bench child failed: {message[1]}")

        def close(self) -> None:
            self._tracker.name = "idle"
            super().close()

    return RetainedBenchChild(gguf_path, tracker)


def make_signal_fn(tracker: Tracker, to_t: list, quiet: list):
    """os.kill wrapper timing SIGSTOP -> process state 'stopped'."""
    import psutil

    def watch(pid: int, sent: float, phase: str) -> None:
        deadline = sent + 2.0
        while time.perf_counter() < deadline:
            try:
                if psutil.Process(pid).status() == psutil.STATUS_STOPPED:
                    ms = (time.perf_counter() - sent) * 1000
                    to_t.append(ms)
                    quiet.append(ms + tracker.drain_ms(phase))
                    return
            except psutil.Error:
                return  # child gone (abandoned/killed): not a sample
            time.sleep(0.0002)

    def send(pid: int, sig: int) -> None:
        sent, phase = time.perf_counter(), tracker.name
        os.kill(pid, sig)
        if sig == signal.SIGSTOP:
            threading.Thread(target=watch, args=(pid, sent, phase), daemon=True).start()

    return send


class MeasurementWindow:
    """Observed runtime/PID/device boundaries; no collector or identity inference.

    Identity callbacks must use supported passive metadata. The current speech
    broker status lacks model/backend/worker identity; absent metadata therefore
    stays unavailable. Supplying configured model names is not runtime evidence.
    Device callbacks return actual sample timestamps on this monotonic clock.
    """

    IDENTITY_FIELDS = frozenset(
        {
            "model_hash",
            "config_hash",
            "stt_model_hash",
            "stt_backend_hash",
            "stt_worker_identity",
        }
    )

    def __init__(
        self,
        *,
        model_path,
        expected_identity,
        identity_probe,
        device_probe,
        sampler=None,
        clock=time.monotonic,
        sleep=time.sleep,
        on_boundary=None,
        warmup_seconds=30.0,
    ):
        require(
            isinstance(expected_identity, dict)
            and set(expected_identity) == self.IDENTITY_FIELDS,
            "runtime identity fields",
        )
        require(
            all(
                (v is None and key.startswith("stt_"))
                or (
                    isinstance(v, str)
                    and len(v) == 64
                    and all(c in "0123456789abcdef" for c in v)
                )
                for key, v in expected_identity.items()
            ),
            "runtime identity hashes",
        )
        require(
            number(warmup_seconds) and 30 <= warmup_seconds <= 300, "warmup seconds"
        )
        from pathlib import Path

        self.model_path = Path(model_path).resolve()
        self.expected = dict(expected_identity)
        self._identity_frozen = all(v is not None for v in self.expected.values())
        self.identity_probe, self.device_probe = identity_probe, device_probe
        self.clock, self.sleep = clock, sleep
        self.sampler = sampler or ResourceSampler(clock=clock)
        self.on_boundary = on_boundary or (lambda _event, _data: None)
        self.warmup_seconds = warmup_seconds
        self.ready_at = self.t0 = self.tf = None
        self.child = self.pid = None
        self.samples = []
        self.failures = []

    def preflight(self, *, bootstrap=False, freeze=False):
        """Check capability before load, then bind actual identity at readiness."""
        if not self._identity_frozen and bootstrap:
            require(
                self.identity_probe.capability(),
                "passive provenance capability unavailable",
            )
            return
        actual = self.identity_probe()
        require(
            isinstance(actual, dict)
            and set(actual) == self.IDENTITY_FIELDS
            and all(
                isinstance(v, str)
                and len(v) == 64
                and all(c in "0123456789abcdef" for c in v)
                for v in actual.values()
            ),
            "runtime identity unavailable/drift",
        )
        if not self._identity_frozen:
            require(
                freeze
                and all(
                    actual[k] == self.expected[k] for k in ("model_hash", "config_hash")
                ),
                "static identity drift",
            )
            self.expected = dict(actual)
            self._identity_frozen = True
        require(actual == self.expected, "runtime identity unavailable/drift")

    def ready(self, child):
        self.child, self.pid = child, child.pid
        self.preflight(freeze=True)
        require(child.alive(), "owned child not alive at readiness")
        self.ready_at = self.clock()
        self.on_boundary(
            "ready", {"monotonic_seconds": self.ready_at, "owned_pid": self.pid}
        )

    def _observe(self, *, poll=False):
        require(
            self.child is not None
            and self.child.pid == self.pid
            and self.child.alive(),
            "owned PID unavailable/drift",
        )
        self.preflight()
        before = self.clock()
        previous = self.samples[-1]["monotonic_seconds"] if self.samples else None
        if hasattr(self.device_probe, "drain"):
            rows = (
                self.device_probe.drain(after=previous)
                if poll
                else self.device_probe.boundary(after=previous)
            )
        else:
            rows = [self.device_probe()]
        after = self.clock()
        require(len(self.samples) + len(rows) <= 10000, "device sample limit")
        for row in rows:
            require(
                isinstance(row, dict)
                and set(row)
                == {"monotonic_seconds", "scope", "power_mw", "occupancy_percent"},
                "device sample unavailable",
            )
            stamp = row["monotonic_seconds"]
            require(
                number(stamp)
                and (previous if previous is not None else before) <= stamp <= after,
                "unobserved device timestamp",
            )
            require(row["scope"] == "system_wide_device", "device scope")
            for field in ("power_mw", "occupancy_percent"):
                value = row[field]
                require(value is None or (number(value) and value >= 0), "device value")
            require(
                row["occupancy_percent"] is None or row["occupancy_percent"] <= 100,
                "device occupancy",
            )
            require(
                row["power_mw"] is not None or row["occupancy_percent"] is not None,
                "device counters unavailable",
            )
            require(
                not self.samples or stamp > self.samples[-1]["monotonic_seconds"],
                "device timestamp drift",
            )
            self.samples.append(dict(row))
        if rows:
            self.sampler.sample((self.pid,), force=True)
            return rows[0 if previous is None else -1]["monotonic_seconds"]

    def begin(self):
        require(
            self.ready_at is not None
            and self.clock() - self.ready_at >= self.warmup_seconds,
            "actual warmup incomplete",
        )
        self.sampler.observations.clear()
        self.t0 = self._observe()
        self.on_boundary("t0", {"monotonic_seconds": self.t0, "owned_pid": self.pid})

    def poll(self):
        """Observe intermediate counters without synthesizing interval endpoints."""
        if self.t0 is not None and self.clock() > self.samples[-1]["monotonic_seconds"]:
            self._observe(poll=True)

    def finish(self):
        """Capture tf and owned resources before caller teardown; missing fails closed."""
        require(self.t0 is not None, "missing t0")
        self.tf = self._observe()
        require(self.tf > self.t0, "empty measurement interval")
        self.on_boundary("tf", {"monotonic_seconds": self.tf, "owned_pid": self.pid})
        first, last = self.sampler.observations[0], self.sampler.observations[-1]
        processes = []
        for start, end in zip(
            [first["parent"], *first["owned_children"]],
            [last["parent"], *last["owned_children"]],
            strict=True,
        ):
            require(start["pid"] == end["pid"], "process identity drift")
            a, b = start["cpu"]["value"], end["cpu"]["value"]
            require(a is None or b is None or b >= a, "CPU counter reset")
            processes.append(
                {
                    "pid": end["pid"],
                    "scope": "owned_pid",
                    "rss_bytes": end["rss"]["value"],
                    "cpu_seconds": b - a if a is not None and b is not None else None,
                }
            )
        rows = [
            {
                "elapsed_seconds": row["monotonic_seconds"] - self.t0,
                **{k: v for k, v in row.items() if k != "monotonic_seconds"},
            }
            for row in self.samples
        ]
        return {
            **(
                {
                    "device_timestamp_semantics": self.device_probe.schema[
                        "timestamp_semantics"
                    ]
                }
                if hasattr(self.device_probe, "schema")
                else {}
            ),
            "measurement_status": "COMPLETE",
            "runtime_identity": self.expected,
            "ready_monotonic_seconds": self.ready_at,
            "t0_monotonic_seconds": self.t0,
            "tf_monotonic_seconds": self.tf,
            "owned_child_pid": self.pid,
            "warmup_seconds": self.t0 - self.ready_at,
            "duration_seconds": self.tf - self.t0,
            "device_samples": rows,
            "owned_processes": processes,
            "process_sample_monotonic_seconds": [
                first["monotonic_seconds"],
                last["monotonic_seconds"],
            ],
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
