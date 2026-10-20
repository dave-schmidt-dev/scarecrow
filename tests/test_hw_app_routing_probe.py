"""Control flow, refusals, teardown and grading of the M1 routing probe.

The probe's host access (CoreAudio, sounddevice, subprocesses) is replaced by a
fake host driving a fake clock and synthetic tap audio, so nothing here touches
hardware. The real ``tap_routing_binding`` readback algorithm still runs against
the declared synthetic tap API.
"""

from __future__ import annotations

import io
import json
import math
import os
from types import SimpleNamespace

import numpy as np
import pytest

from scripts import app_routing_probe_eval as grade
from scripts import app_routing_probe_host as host_mod
from scripts import hw_app_routing_probe as probe
from tests.test_tap_routing_owner import SyntheticTapAPI

RATE = 48000
FRAMES = 1024
PLAYER_ID, OTHER_ID = "com.fake.player", "com.fake.other"
SETTLE_DELAY_S = 0.3


class Clock:
    """Fake monotonic clock; ``sleep`` advances it and may raise on demand."""

    def __init__(self):
        self.now = 100.0
        self.sleeps = 0
        self.interrupt_on_sleep = None

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps += 1
        if self.sleeps == self.interrupt_on_sleep:
            raise KeyboardInterrupt
        self.now += seconds


class TapAPI(SyntheticTapAPI):
    """Synthetic tap API that remembers when each policy was set."""

    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.history = [(-1e9, (), True)]
        self.fail_set_on = None
        self.fill_processes = False
        self.sets = 0

    def set_description(self, tap, description):
        self.sets += 1
        if self.sets == self.fail_set_on:
            raise OSError("synthetic setter failure")
        super().set_description(tap, description)
        fields = description.fields
        if self.fill_processes and fields["bundles"]:
            fields["processes"] = (4242,)  # the HAL mirroring bundles into processes
        self.history.append(
            (self.clock.now, tuple(fields["bundles"]), fields["exclusive"])
        )

    def policy_at(self, when):
        current = self.history[0]
        for entry in self.history:
            if entry[0] + SETTLE_DELAY_S <= when:
                current = entry
        return current[1], current[2]


class FakePlayers(host_mod.Players):
    """Real resolve/stop logic over fake processes."""

    FREQS = {"player": 719, "other": 1237}  # noqa: RUF012
    identity = True
    fail_start = False

    def start(self):
        if self.fail_start:
            raise RuntimeError("synthetic player start failure")
        self.stopped = False
        for pid, (name, freq) in enumerate(self.FREQS.items(), start=900):
            expected = {"player": PLAYER_ID, "other": OTHER_ID}[name]
            role = self.roles[name] = host_mod._Role(freq, expected)
            role.process = SimpleNamespace(
                pid=pid,
                poll=lambda: None,
                terminate=lambda: setattr(self, "stopped", True),
                wait=lambda timeout=None: 0,
            )


class FakeCapture:
    """Synthesizes tap blocks from the tap policy history and player state."""

    def __init__(self, host):
        self.host = host
        self.started = self.closed = False

    def start(self):
        if self.host.fail_capture:
            raise RuntimeError("synthetic input stream failure")
        self.started = True
        self.t_start = self.host.clock.now

    def close(self):
        self.closed = True
        return True

    def collect(self, t_lo, t_hi):
        host, block_s = self.host, FRAMES / RATE
        blocks, k = [], math.floor(t_lo / block_s) + 1
        while k * block_s <= t_hi:
            t_end = k * block_s
            k += 1
            if host.drop_window and host.drop_window[0] <= t_end <= host.drop_window[1]:
                continue
            first_at = self.t_start + host.startup_delay
            if t_end < first_at:
                continue  # a fresh stream delivers its first callback late
            primed = host.startup_flag and t_end < first_at + 2 * block_s
            times = t_end - block_s + np.arange(FRAMES) / RATE
            data = np.zeros(FRAMES)
            players = host.players
            if players is not None and t_end >= players.started_at:
                bundles, exclusive = host.api.policy_at(t_end)
                for name, freq in players.FREQS.items():
                    role = players.roles[name]
                    if host.ignore_policy or grade.expected_audible(
                        bundles, exclusive, role.bundle_id
                    ):
                        data += 0.08 * np.sin(2 * np.pi * freq * times)
            status = (
                "input overflow"
                if primed
                or (
                    host.flag_window
                    and host.flag_window[0] <= t_end <= host.flag_window[1]
                )
                else ""
            )
            blocks.append((t_end, data.astype("float32"), status))
        return grade.CaptureSlice(RATE, tuple(blocks), t_lo, t_hi)


class FakeHost(host_mod.LiveHost):
    """Fake hardware boundary that reuses the real scratch-removal safety."""

    def __init__(self, tmp_path, clock, **flags):
        self.tmp_path, self.clock = tmp_path, clock
        self.api = TapAPI(clock)
        self.calls = []
        self.destroyed = []
        self.players = None
        self.capture = None
        self.original = self.api.description
        self.fail_aggregate = self.fail_capture = self.fail_destroy = False
        self.fail_observe = False
        self.ignore_policy = False
        self.drop_window = self.flag_window = None
        self.startup_delay, self.startup_flag = 0.0, False
        self.player_identity = True
        self.fail_player_start = False
        vars(self).update(flags)

    def preflight(self):
        self.calls.append("preflight")

    def environment(self):
        self.calls.append("environment")
        return {"git_head": "a" * 40, "sdk_version": "fake"}

    def make_api(self):
        self.calls.append("make_api")
        return self.api

    def create_aggregate(self, mic_uid):
        self.calls.append("create_aggregate")
        if self.fail_aggregate:
            return None
        return SimpleNamespace(
            tap_id=31,
            tap_uuid="fixture-tap",
            aggregate_id=71,
            aggregate_uid="aggregate-uid",
            mic_uid="mic-uid",
        )

    def destroy_aggregate(self, handle):
        self.calls.append("destroy_aggregate")
        if self.fail_destroy:
            raise RuntimeError("synthetic destroy failure")
        self.destroyed.append(handle)

    def open_capture(self, handle):
        self.capture = FakeCapture(self)
        return self.capture

    def observe(self):
        if self.fail_observe:
            raise RuntimeError("synthetic process list failure")
        if self.players is None or not self.players.roles:
            return [{"pid": 1, "bundle_id": "com.apple.finder", "output_active": False}]
        rows = []
        for role in self.players.roles.values():
            bundle = role.expected_bundle if self.player_identity else None
            rows.append(
                {"pid": role.process.pid, "bundle_id": bundle, "output_active": True}
            )
        return rows

    def make_scratch(self):
        self.calls.append("make_scratch")
        path = self.tmp_path / "scratch" / "hwroute.test"
        path.mkdir(parents=True)
        (path / "tone.bin").write_bytes(b"x")
        return path

    def make_players(self, kind, scratch, log):
        players = FakePlayers(scratch, log)
        players.fail_start = self.fail_player_start
        players.started_at = float("inf")
        original_start = players.start

        def start():
            original_start()
            players.started_at = self.clock.now

        players.start = start
        self.players = players
        return players


def run_main(tmp_path, *argv, host=None, active=lambda: [], clock=None):
    clock = clock or (host.clock if host else Clock())
    host = host or FakeHost(tmp_path, clock)
    out, err = io.StringIO(), io.StringIO()
    code = probe.main(
        list(argv),
        host=host,
        active_check=active,
        logs_root=tmp_path / ".logs",
        clock=clock.monotonic,
        sleep=clock.sleep,
        out=out,
        err=err,
    )
    return code, out.getvalue(), err.getvalue(), host


def receipts(tmp_path):
    return sorted((tmp_path / ".logs" / "real-route").glob("app-routing-probe-*.json"))


def load_receipt(tmp_path):
    (path,) = receipts(tmp_path)
    return json.loads(path.read_text())


def assert_released(tmp_path, host, *, aggregate=True):
    assert len(host.destroyed) == (1 if aggregate else 0)
    assert not (tmp_path / "scratch" / "hwroute.test").exists()
    if host.players is not None:
        assert getattr(host.players, "stopped", True)
    if host.capture is not None:
        assert host.capture.closed
    if aggregate:
        assert host.api.description.fields["bundles"] == ()
        assert host.api.description.fields["exclusive"] is True


# --- refusals ---------------------------------------------------------------


def test_refuses_without_i_understand_and_touches_nothing(tmp_path):
    code, out, err, host = run_main(tmp_path)
    assert code == probe.EXIT_REFUSED
    assert "--i-understand" in err and out == ""
    assert host.calls == []
    assert not (tmp_path / ".logs").exists()
    assert not (tmp_path / "scratch").exists()


def test_refuses_while_a_recording_is_active(tmp_path):
    code, _out, err, host = run_main(
        tmp_path, "--i-understand", active=lambda: ["/rec/2026-10-19 (recording)"]
    )
    assert code == probe.EXIT_RECORDING
    assert "recording is live" in err and "2026-10-19" in err
    assert host.calls == []
    assert not (tmp_path / ".logs").exists()


def test_refuses_when_liveness_cannot_be_proven(tmp_path):
    def unreadable():
        raise PermissionError("cannot list")

    code, _out, err, host = run_main(tmp_path, "--i-understand", active=unreadable)
    assert code == probe.EXIT_RECORDING and "cannot prove" in err
    assert host.calls == []


def test_real_active_marker_blocks_the_default_check(tmp_path, monkeypatch):
    root = tmp_path / "library"
    session = root / "session-1"
    session.mkdir(parents=True)
    (session / ".active").write_text(json.dumps({"pid": os.getpid()}))
    monkeypatch.setenv("SCARECROW_INSTALL_RECORDINGS_ROOTS", str(root))
    clock = Clock()
    host = FakeHost(tmp_path, clock)
    out, err = io.StringIO(), io.StringIO()
    code = probe.main(
        ["--i-understand"],
        host=host,
        logs_root=tmp_path / ".logs",
        clock=clock.monotonic,
        sleep=clock.sleep,
        out=out,
        err=err,
    )
    assert code == probe.EXIT_RECORDING and "session-1" in err.getvalue()
    assert host.calls == []


def test_unsupported_host_is_refused_before_any_action(tmp_path):
    class Linux(FakeHost):
        def preflight(self):
            raise host_mod.ProbeError("macOS is required")

    clock = Clock()
    code, _o, err, host = run_main(
        tmp_path, "--i-understand", host=Linux(tmp_path, clock)
    )
    assert code == probe.EXIT_REFUSED and "macOS is required" in err
    assert host.calls == []


# --- a clean run --------------------------------------------------------------


def test_clean_run_passes_every_criterion_and_releases_everything(tmp_path):
    code, out, err, host = run_main(tmp_path, "--i-understand")
    assert code == 0, out
    receipt = load_receipt(tmp_path)
    assert receipt["overall"] == "PASS" and receipt["status"] == "complete"
    assert [s["name"] for s in receipt["steps"]] == [
        "all",
        "include_player",
        "include_other",
        "exclude_player",
        "restore_all",
    ]
    assert [c["name"] for c in receipt["criteria"]] == [
        "player_identity_resolved",
        "readback_equals_written",
        "include_exclude_change_tone",
        "mic_stream_no_dropout",
        "restore_and_mute_read_back",
        "teardown_clean",
    ]
    assert all(c["passed"] for c in receipt["criteria"])
    assert out.count("PASS  ") == 6 and "RESULT PASS" in out
    include = receipt["steps"][1]
    assert include["bundle_ids"] == [PLAYER_ID] and include["exclusive"] is False
    assert include["expected_audible"] == {"player": True, "other": False}
    assert include["readback"]["matches"] is True
    assert include["readback"]["restore"] is True and include["readback"]["mute"] == 0
    assert include["apply"]["evidence_kind"] == "synthetic-catap-readback"
    # Settle is the fake's 0.3 s delay, to analysis-window resolution.
    assert 0.2 <= include["analysis"]["settle_s"] <= 0.6
    assert include["analysis"]["tones"]["other"]["state"] == "absent"
    assert receipt["steps"][0]["analysis"]["tones"]["other"]["state"] == "present"
    assert receipt["baseline"]["tones"]["player"]["state"] == "absent"
    assert receipt["environment"]["sdk_version"] == "fake"
    assert err.count("[probe +") >= 12  # live progress for every step
    assert_released(tmp_path, host)
    assert host.api.description is host.original and host.api.sets == 6


def test_writes_only_under_logs_and_scratch(tmp_path):
    before = {p.name for p in tmp_path.iterdir()}
    run_main(tmp_path, "--i-understand")
    assert {p.name for p in tmp_path.iterdir()} - before == {".logs", "scratch"}
    assert [p for p in (tmp_path / "scratch").iterdir()] == []
    assert [p.name for p in (tmp_path / ".logs").iterdir()] == ["real-route"]


# --- failures always tear down -------------------------------------------------


@pytest.mark.parametrize(
    "flags,stage,aggregate",
    [
        ({"fail_aggregate": True}, "aggregate", False),
        ({"fail_capture": True}, "capture", True),
        ({"fail_player_start": True}, "players", True),
        ({"fail_observe": True}, "identity", True),
    ],
)
def test_setup_failure_tears_down_and_writes_a_failed_receipt(
    tmp_path, flags, stage, aggregate
):
    clock = Clock()
    host = FakeHost(tmp_path, clock, **flags)
    code, out, _err, host = run_main(tmp_path, "--i-understand", host=host)
    assert code == probe.EXIT_FAIL and "RESULT FAIL" in out
    receipt = load_receipt(tmp_path)
    assert receipt["status"] == "failed" and receipt["overall"] == "FAIL"
    assert receipt["failure"]["stage"] == stage
    assert receipt["teardown"]["clean"] is True
    assert_released(tmp_path, host, aggregate=aggregate)


def test_setter_failure_is_recorded_and_restore_all_still_runs(tmp_path):
    clock = Clock()
    host = FakeHost(tmp_path, clock)
    host.api.fail_set_on = 2  # include_player
    code, _out, _err, host = run_main(tmp_path, "--i-understand", host=host)
    assert code == probe.EXIT_FAIL
    receipt = load_receipt(tmp_path)
    assert [s["name"] for s in receipt["steps"]][-1] == "restore_all"
    assert receipt["steps"][1]["apply"]["ok"] is False
    failed = {c["name"] for c in receipt["criteria"] if not c["passed"]}
    assert "readback_equals_written" in failed
    assert_released(tmp_path, host)


def test_destroy_failure_fails_the_run_but_still_cleans_everything_else(tmp_path):
    clock = Clock()
    host = FakeHost(tmp_path, clock, fail_destroy=True)
    code, _out, _err, host = run_main(tmp_path, "--i-understand", host=host)
    assert code == probe.EXIT_FAIL
    receipt = load_receipt(tmp_path)
    assert receipt["teardown"]["aggregate_destroyed"] is False
    assert receipt["teardown"]["scratch_removed"] is True
    assert receipt["teardown"]["players_stopped"] is True
    assert receipt["overall"] == "FAIL"
    assert not (tmp_path / "scratch" / "hwroute.test").exists()


def test_keyboard_interrupt_mid_measure_still_tears_down(tmp_path):
    clock = Clock()
    clock.interrupt_on_sleep = 6  # inside the third routing step
    host = FakeHost(tmp_path, clock)
    code, _out, _err, host = run_main(tmp_path, "--i-understand", host=host)
    assert code == probe.EXIT_INTERRUPTED
    receipt = load_receipt(tmp_path)
    assert receipt["status"] == "interrupted"
    assert receipt["failure"]["error"] == "KeyboardInterrupt"
    assert receipt["overall"] == "FAIL"
    assert_released(tmp_path, host)


def test_sigterm_handler_raises_system_exit_so_cleanup_runs():
    with pytest.raises(SystemExit) as caught:
        probe._terminate(15, None)
    assert caught.value.code == 143


# --- graded failures -------------------------------------------------------------


def failed_names(tmp_path):
    return {c["name"] for c in load_receipt(tmp_path)["criteria"] if not c["passed"]}


def test_ignored_filter_fails_the_tone_criterion(tmp_path):
    clock = Clock()
    host = FakeHost(tmp_path, clock, ignore_policy=True)
    code, *_ = run_main(tmp_path, "--i-understand", host=host)
    assert code == probe.EXIT_FAIL
    assert failed_names(tmp_path) == {"include_exclude_change_tone"}


def test_mic_gap_fails_the_dropout_criterion(tmp_path):
    clock = Clock()
    host = FakeHost(tmp_path, clock)
    # Steps start after baseline (3 s) + warm-up; drop 0.5 s inside step 3.
    host.drop_window = (112.0, 112.5)
    code, *_ = run_main(tmp_path, "--i-understand", host=host)
    assert code == probe.EXIT_FAIL
    assert failed_names(tmp_path) == {"mic_stream_no_dropout"}


def test_portaudio_status_flag_fails_the_dropout_criterion(tmp_path):
    clock = Clock()
    host = FakeHost(tmp_path, clock, flag_window=(112.0, 112.1))
    code, *_ = run_main(tmp_path, "--i-understand", host=host)
    assert code == probe.EXIT_FAIL
    mic = [
        c
        for c in load_receipt(tmp_path)["criteria"]
        if c["name"] == "mic_stream_no_dropout"
    ]
    assert not mic[0]["passed"]


def test_player_without_hal_bundle_identity_fails_and_skips_filter_steps(tmp_path):
    clock = Clock()
    host = FakeHost(tmp_path, clock, player_identity=False)
    code, *_ = run_main(tmp_path, "--i-understand", host=host)
    assert code == probe.EXIT_FAIL
    receipt = load_receipt(tmp_path)
    assert all(s.get("skipped") for s in receipt["steps"])
    assert "player has no HAL bundle identity" in receipt["steps"][0]["reason"]
    assert "player_identity_resolved" in failed_names(tmp_path)
    assert_released(tmp_path, host)


def test_slow_fresh_stream_start_is_recorded_but_not_graded(tmp_path):
    clock = Clock()
    host = FakeHost(tmp_path, clock, startup_delay=0.3, startup_flag=True)
    code, *_ = run_main(tmp_path, "--i-understand", host=host)
    assert code == 0
    receipt = load_receipt(tmp_path)
    assert receipt["overall"] == "PASS"
    startup = receipt["startup_mic"]
    assert startup["ok"] is False and startup["status_flags"] == ["input overflow"]
    assert startup["max_gap_s"] >= 0.3
    assert receipt["baseline"]["mic"]["ok"] is True


def test_hal_mirroring_bundles_into_processes_is_not_a_readback_failure(tmp_path):
    clock = Clock()
    host = FakeHost(tmp_path, clock)
    host.api.fill_processes = True
    code, *_ = run_main(tmp_path, "--i-understand", host=host)
    assert code == 0
    steps = {s["name"]: s for s in load_receipt(tmp_path)["steps"]}
    assert steps["include_player"]["readback"]["processes"] == [4242]
    assert steps["include_player"]["readback"]["matches"] is True
    assert steps["restore_all"]["readback"]["processes"] == []
