"""Executable qualifier CLI, injected generated PCM only; never a host probe."""

import importlib.util
import io
import json
from pathlib import Path

import numpy as np
import pytest

SPEC = importlib.util.spec_from_file_location(
    "app_audio_qualifier",
    Path(__file__).parents[1] / "scripts/qualify_app_audio_route.py",
)
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


@pytest.fixture(autouse=True)
def native_version(monkeypatch):
    monkeypatch.setattr(
        "scarecrow.tap_routing_binding.native_macos_version", lambda: (26, 0, 1)
    )


class FakeProbe:
    def __init__(self, args=None, scratch=None, progress=None):
        self.mode = "all"
        self.scratch = scratch
        self.closed = False
        self.restarted = False
        self.problem = None
        self.observed = []

    def start(self):
        if self.problem == "permission":
            raise PermissionError("injected")

    def identity(self):
        return (
            31 if self.problem != "identity" or self.mode == "all" else 32,
            "uuid",
            71,
        )

    def apply(self, mode):
        self.mode = mode
        if hasattr(self, "adapter"):
            return module.HostToneProbe.apply(self, mode)

    def restart_selected(self):
        self.restarted = True

    def observe(self):
        self.observed.append(self.mode)
        frequencies = module.FREQUENCIES
        picked = (
            frequencies
            if self.mode == "all" or self.problem == "ignored"
            else frequencies[:1]
            if self.mode == "include"
            else frequencies[1:2]
        )
        if self.problem == "self" and self.mode != "all":
            picked = (*picked, frequencies[2])
        indices = np.arange(2 * module.RATE) / module.RATE
        data = sum(0.08 * np.sin(2 * np.pi * value * indices) for value in picked)
        if self.problem == "contamination":
            data += np.random.default_rng(17).normal(0, 0.05, len(data))
        if self.problem == "silence":
            data *= 0
        if self.problem == "restart" and self.restarted:
            data *= 0
        return data, module.RATE, self.problem == "drop"

    def close(self):
        self.closed = True
        return self.problem != "leak"


def invoke(tmp_path, *, problem=None, extra=()):
    output, scratch = tmp_path / "result.json", tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    probes = []

    def factory(args, owned, progress):
        probe = FakeProbe(args, owned, progress)
        probe.problem = problem
        probes.append(probe)
        return probe

    args = ["--candidate", "a" * 40, "--owner-attended"]
    args += ["--output", str(output), "--scratch-root", str(scratch), *extra]
    code = module.main(
        args, backend_factory=factory, out=io.StringIO(), err=io.StringIO()
    )
    return code, output, scratch, probes


def test_cli_roundtrip_injected_run_cannot_qualify_live_and_cleans_scratch(tmp_path):
    code, output, scratch, probes = invoke(tmp_path)
    result = json.loads(output.read_text())
    assert code == 0 and result["synthetic_verified"]
    assert result["qualified"] is False and result["state"] == "synthetic_only"
    assert set(result["checks"]) == {"all", "include", "exclude", "relaunch"}
    assert result["microphone_acoustic_pickup"] == "not_measured"
    assert result["os_version"] == "26.0.1"
    assert probes[0].closed and probes[0].restarted
    assert not list(scratch.iterdir())
    assert (
        "samples" not in output.read_text() and "transcript" not in output.read_text()
    )


@pytest.mark.parametrize(
    "problem",
    [
        "permission",
        "ignored",
        "self",
        "contamination",
        "silence",
        "restart",
        "drop",
        "identity",
        "leak",
    ],
)
def test_failure_matrix_reports_unavailable_and_cleanup(tmp_path, problem):
    code, output, scratch, probes = invoke(tmp_path, problem=problem)
    result = json.loads(output.read_text())
    assert code == 1 and not result["qualified"] and result["state"] == "unavailable"
    assert probes[0].closed and not list(scratch.iterdir())


def test_missing_dependency_is_clear_unavailable_with_no_half_written_output(tmp_path):
    probe = FakeProbe()

    def missing():
        raise ImportError("injected missing sounddevice")

    probe.start = missing
    result = module.qualify(probe, candidate="a" * 40, progress=lambda _: None)
    assert result["state"] == "unavailable" and probe.closed


@pytest.mark.parametrize("args", [[], ["--bad"], ["--candidate", "bad"]])
def test_missing_or_bad_cli_arguments_exit_before_factory(tmp_path, args):
    with pytest.raises(SystemExit) as exc:
        module.main(args, backend_factory=lambda *a: pytest.fail("factory called"))
    assert exc.value.code == 2
    assert not list(tmp_path.iterdir())


def test_collision_preserves_existing_output_and_opens_no_backend(tmp_path):
    target = tmp_path / "result.json"
    target.write_text("keep")
    code, _, scratch, probes = invoke(tmp_path)
    assert code == 2 and target.read_text() == "keep" and not probes
    assert not list(scratch.iterdir())


def test_noninteractive_cli_never_reads_closed_stdin(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert invoke(tmp_path)[0] == 0


def test_no_attendance_is_rejected_before_output_or_backend(tmp_path):
    args = ["--candidate", "a" * 40]
    args += ["--output", str(tmp_path / "out"), "--scratch-root", str(tmp_path)]
    with pytest.raises(SystemExit):
        module.main(args, backend_factory=lambda *a: pytest.fail("host access"))
    assert not list(tmp_path.iterdir())


def test_interrupt_cleans_probe_and_cli_output(tmp_path):
    target = tmp_path / "result.json"
    probe = FakeProbe()

    def interrupted():
        raise KeyboardInterrupt

    probe.start = interrupted
    args = ["--candidate", "a" * 40, "--owner-attended"]
    args += ["--output", str(target), "--scratch-root", str(tmp_path)]
    with pytest.raises(KeyboardInterrupt):
        module.main(args, backend_factory=lambda *a: probe)
    assert probe.closed and not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "candidate,scratch_exists", [("invalid", True), ("a" * 40, False)]
)
def test_candidate_and_scratch_validation_precedes_host_actions(
    tmp_path, candidate, scratch_exists
):
    scratch = tmp_path if scratch_exists else tmp_path / "absent"
    with pytest.raises(SystemExit):
        module.main(
            [
                "--candidate",
                candidate,
                "--output",
                str(tmp_path / "result"),
                "--scratch-root",
                str(scratch),
                "--owner-attended",
            ],
            backend_factory=lambda *a: pytest.fail("host access"),
        )
    assert not list(tmp_path.iterdir())


def test_host_cleanup_attempts_every_resource_after_stop_restore_or_child_failure(
    monkeypatch,
):
    from types import SimpleNamespace

    attempts = []

    def failed():
        raise RuntimeError("injected cleanup failure")

    probe = module.HostToneProbe(None, None, lambda _: None)
    probe.self_stream = SimpleNamespace(
        stop=failed, close=lambda: attempts.append("self-close")
    )
    probe.stream = SimpleNamespace(
        stop=failed, close=lambda: attempts.append("capture-close")
    )
    probe.children = [
        SimpleNamespace(
            poll=lambda: None,
            terminate=failed,
            kill=lambda: attempts.append("child-kill"),
            wait=lambda **kw: 0,
        )
    ]
    probe.handle, probe.original = SimpleNamespace(tap_id=31), object()
    probe.api = SimpleNamespace(set_description=lambda *a: failed())
    monkeypatch.setattr(
        "scarecrow.audio_tap.destroy_mic_tap_aggregate",
        lambda handle: attempts.append("graph-destroy"),
    )
    assert probe.close() is False
    assert attempts == ["self-close", "capture-close", "child-kill", "graph-destroy"]


@pytest.mark.parametrize(
    "boundary,stage,kind",
    [
        ("aggregate_exception", "aggregate_constructor", "exception"),
        ("aggregate_none", "aggregate_constructor", "returned_none"),
        ("binding", "binding_read_description", "exception"),
        ("description", "binding_read_description", "exception"),
        ("input_construct", "input_stream", "exception"),
        ("input_start", "input_stream", "exception"),
        ("output_construct", "own_output", "exception"),
        ("output_start", "own_output", "exception"),
        ("identity_exception", "owned_identity", "exception"),
        ("identity_timeout", "owned_identity", "timeout"),
        ("identity_own_missing", "owned_identity", "timeout"),
        ("identity_tones_missing", "owned_identity", "timeout"),
        ("identity_both_missing", "owned_identity", "timeout"),
        ("identity_unknown", "owned_identity", "timeout"),
        ("identity_bundle_missing", "owned_identity", "timeout"),
        ("identity_one_tone_missing", "owned_identity", "timeout"),
    ],
)
def test_host_startup_boundaries_emit_only_fixed_envelope_and_cleanup(
    tmp_path, monkeypatch, boundary, stage, kind
):
    import sys
    from types import SimpleNamespace

    events, acquired, streams = [], [], []
    private = "PRIVATE-exception-path-identity-pcm"

    def fail():
        raise RuntimeError(private)

    def aggregate(_mic_uid):
        if boundary == "aggregate_exception":
            fail()
        if boundary == "aggregate_none":
            return None
        acquired.append(True)
        return SimpleNamespace(
            tap_id=31,
            tap_uuid="fixture",
            aggregate_id=71,
            device_index=0,
            sample_rate=48000,
            mic_channels=1,
            tap_channels=2,
        )

    def stream(name, **kwargs):
        if boundary == name + "_construct":
            fail()
        streams.append(name)
        return SimpleNamespace(
            start=lambda: fail() if boundary == name + "_start" else None,
            stop=lambda: events.append(name + "_stop"),
            close=lambda: events.append(name + "_close"),
        )

    api = SimpleNamespace(
        supports_bundle_routing=lambda: True,
        read_description=lambda _id: fail() if boundary == "description" else object(),
        set_description=lambda *args: events.append("restore"),
    )
    monkeypatch.setitem(
        sys.modules,
        "sounddevice",
        SimpleNamespace(
            InputStream=lambda **kw: stream("input", **kw),
            OutputStream=lambda **kw: stream("output", **kw),
        ),
    )
    monkeypatch.setattr("scarecrow.audio_tap.create_mic_tap_aggregate", aggregate)
    monkeypatch.setattr(
        "scarecrow.audio_tap.existing_tap_binding",
        lambda handle: fail() if boundary == "binding" else object(),
    )
    monkeypatch.setattr(
        "scarecrow.audio_tap.destroy_mic_tap_aggregate",
        lambda handle: events.append("destroy"),
    )
    monkeypatch.setattr(
        "scarecrow.tap_routing_binding.LazyCoreAudioTapAPI", lambda: api
    )
    monkeypatch.setattr(
        "scarecrow.tap_routing_binding.CATapRoutingBinding", lambda api: object()
    )
    observations = []
    expected_identity = {
        "identity_timeout": (False, False, 0),
        "identity_own_missing": (False, False, 2),
        "identity_tones_missing": (True, True, 0),
        "identity_both_missing": (False, False, 0),
        "identity_unknown": (None, None, None),
        "identity_bundle_missing": (True, False, 2),
        "identity_one_tone_missing": (True, True, 1),
    }

    def identity_rows():
        observations.append(True)
        if boundary == "identity_exception":
            fail()
        if boundary not in expected_identity or len(observations) == 1:
            return []
        row_present, bundle_present, tones = expected_identity[boundary]
        rows = [SimpleNamespace(pid=-1, bundle_id="PRIVATE-unrelated")]
        if row_present:
            rows.append(
                SimpleNamespace(
                    pid=module.os.getpid(),
                    bundle_id="PRIVATE-owned" if bundle_present else None,
                )
            )
        rows.extend(
            SimpleNamespace(pid=-2, bundle_id=app[2]) for app in probe.apps[:tones]
        )
        return rows

    monkeypatch.setattr(
        "scarecrow.tap_routing_binding.strict_process_observations", identity_rows
    )
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        module.subprocess,
        "Popen",
        lambda *args, **kwargs: SimpleNamespace(
            poll=lambda: None,
            terminate=lambda: events.append("child_stop"),
            wait=lambda **kw: 0,
        ),
    )
    clock = iter((0, 11) if boundary == "identity_unknown" else (0, 0, 0, 11))
    monkeypatch.setattr(module.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(module.time, "sleep", lambda _: None)
    probe = module.HostToneProbe(
        SimpleNamespace(mic_uid="synthetic"), tmp_path, lambda _: None
    )
    result = module.qualify(probe, candidate="a" * 40, progress=lambda _: None)
    expected = {"startup_stage": stage, "error_kind": kind}
    if kind == "timeout":
        row, bundle, tones = expected_identity[boundary]
        expected.update(
            owned_row_present=row,
            owned_bundle_present=bundle,
            matched_owned_tone_count=tones,
        )
        assert len(observations) == (0 if boundary == "identity_unknown" else 2)
    assert result["startup_failure"] == expected
    assert "PRIVATE-owned" not in json.dumps(result)
    assert "PRIVATE-unrelated" not in json.dumps(result)
    assert all(app[2] not in json.dumps(result) for app in probe.apps)
    assert result["state"] == "unavailable"
    assert result["qualified"] is False and result["synthetic_verified"] is False
    assert private not in json.dumps(result)
    assert events.count("child_stop") == 2
    assert events.count("destroy") == len(acquired)
    assert all(name + "_close" in events for name in streams)


def test_startup_failure_envelope_rejects_unlisted_backend_diagnostics():
    probe = FakeProbe()
    probe.startup_stage = {"private": "inventory"}
    probe.startup_error_kind = "arbitrary-class-or-message"
    probe.start = lambda: (_ for _ in ()).throw(RuntimeError("private"))
    result = module.qualify(probe, candidate="a" * 40, progress=lambda _: None)
    assert result["startup_failure"] == {
        "startup_stage": "unknown",
        "error_kind": "exception",
    }
    assert probe.closed and not result["qualified"]


@pytest.mark.parametrize(
    "row,bundle,count",
    [("yes", 1, True), ([], {}, -1), (True, False, 3), (False, None, 1)],
)
def test_owned_identity_timeout_diagnostics_are_bounded_and_never_promote(
    row, bundle, count
):
    probe = FakeProbe()
    probe.startup_stage, probe.startup_error_kind = "owned_identity", "timeout"
    probe.owned_row_present, probe.owned_bundle_present = row, bundle
    probe.matched_owned_tone_count = count
    probe.start = lambda: (_ for _ in ()).throw(RuntimeError("private"))
    result = module.qualify(probe, candidate="a" * 40, progress=lambda _: None)
    assert result["startup_failure"] == {
        "startup_stage": "owned_identity",
        "error_kind": "timeout",
        "owned_row_present": row if type(row) is bool else None,
        "owned_bundle_present": bundle if type(bundle) is bool else None,
        "matched_owned_tone_count": count
        if type(count) is int and 0 <= count <= 2
        else None,
    }
    assert probe.closed and not result["qualified"] and not result["synthetic_verified"]


def test_owned_identity_exception_does_not_emit_timeout_diagnostics():
    probe = FakeProbe()
    probe.startup_stage, probe.startup_error_kind = "owned_identity", "exception"
    probe.owned_row_present = probe.owned_bundle_present = True
    probe.matched_owned_tone_count = 2
    probe.start = lambda: (_ for _ in ()).throw(RuntimeError("private"))
    result = module.qualify(probe, candidate="a" * 40, progress=lambda _: None)
    assert result["startup_failure"] == {
        "startup_stage": "owned_identity",
        "error_kind": "exception",
    }
    assert probe.closed and not result["qualified"]


def test_live_dispatch_reserves_single_receipt_and_cleans_exact_scratch(
    tmp_path, monkeypatch
):
    import sys
    from types import SimpleNamespace

    output, scratch = tmp_path / "result.json", tmp_path / "scratch"
    scratch.mkdir()
    seen = []

    def dispatched(args, root, owned, progress):
        assert output.exists() and output.read_text() == ""
        seen.append(owned)
        return {
            "candidate_id": args.candidate,
            "qualified": False,
            "synthetic_verified": False,
            "state": "unavailable",
            "checks": {},
        }

    monkeypatch.setitem(
        sys.modules,
        "app_audio_recorder_host",
        SimpleNamespace(run_bundle_qualifier=dispatched),
    )
    args = ["--candidate", "a" * 40, "--owner-attended"]
    args += ["--output", str(output), "--scratch-root", str(scratch)]
    code = module.main(args, out=io.StringIO(), err=io.StringIO())
    assert code == 1 and len(seen) == 1 and not seen[0].exists()
    assert not json.loads(output.read_text())["qualified"]
    assert not list(scratch.iterdir())


@pytest.mark.parametrize(
    "stage",
    ["initial_identity", "policy_apply", "observe", "identity_readback", "measure"],
)
def test_poststart_exception_is_bounded_and_cleanup_preserved(monkeypatch, stage):
    probe = FakeProbe()
    probe.policy_error_kind = (
        {"private": "marker"} if stage == "policy_apply" else "readback"
    )
    calls = 0

    def fail(*args):
        raise RuntimeError("private exception /private/path process-id=123")

    def identity():
        nonlocal calls
        calls += 1
        if stage == "initial_identity" or calls == 2:
            fail()
        return (31, "uuid", 71)

    if stage in {"initial_identity", "identity_readback"}:
        probe.identity = identity
    elif stage == "policy_apply":
        probe.apply = fail
    elif stage == "observe":
        probe.observe = fail
    else:
        monkeypatch.setattr(module, "measure", fail)
    progress = []
    result = module.qualify(
        probe, candidate="a" * 40, progress=progress.append, live=True
    )
    assert result["qualification_failure"] == {
        "stage": stage,
        "error_kind": "exception",
    }
    assert "startup_failure" not in result and result["checks"] == {}
    assert not result["qualified"] and not result["synthetic_verified"]
    assert result["state"] == "unavailable" and probe.closed
    assert progress[-1] == f"SC_QUALIFIER_STAGE {stage}"
    assert "private" not in json.dumps(result) + str(progress)


@pytest.mark.parametrize("output_boundary", [False, True, "whole", "inflight"])
def test_native_probe_continuously_drains_startup_identity_and_policy_delays(
    tmp_path, monkeypatch, output_boundary
):
    import sys
    import threading
    from types import SimpleNamespace

    ready, release = threading.Event(), threading.Event()
    worker = None
    probe = module.HostToneProbe(
        SimpleNamespace(mic_uid="fixture", candidate="a" * 40), tmp_path, lambda _: None
    )
    callbacks, events = {}, []
    handle = SimpleNamespace(
        tap_id=31,
        tap_uuid="fixture",
        aggregate_id=71,
        aggregate_uid="aggregate",
        mic_uid="mic",
        device_index=0,
        sample_rate=8,
        mic_channels=1,
        tap_channels=2,
    )

    def drain(label):
        for _ in range(50):
            callbacks["input"](np.zeros((8, 3)), 8, None, False)
        events.append(label)
        assert probe.capture.position == 0 and probe.capture.phase == "idle"

    def stream(kind, **kwargs):
        callbacks[kind] = kwargs["callback"]

        def start():
            if kind == "input":
                drain("input-start")
            else:
                drain("output-start")
                callbacks[kind](np.zeros((8, 2)), 8, None, True)

        return SimpleNamespace(
            start=start,
            stop=lambda: events.append(kind + "-stop"),
            close=lambda: events.append(kind + "-close"),
        )

    def rows():
        drain("identity-delay")
        return [SimpleNamespace(pid=-1, bundle_id=app[2]) for app in probe.apps] + [
            SimpleNamespace(pid=module.os.getpid(), bundle_id="fixture-owned")
        ]

    api = SimpleNamespace(
        supports_bundle_routing=lambda: True,
        read_description=lambda _: SimpleNamespace(UUID=lambda: "fixture"),
        aggregate_tap_uuids=lambda _: ("fixture",),
        aggregate_composition=lambda _: {"uid": "aggregate", "master": "mic"},
        set_description=lambda *args: None,
    )
    monkeypatch.setitem(
        sys.modules,
        "sounddevice",
        SimpleNamespace(
            InputStream=lambda **kw: stream("input", **kw),
            OutputStream=lambda **kw: stream("output", **kw),
        ),
    )
    monkeypatch.setattr(
        "scarecrow.audio_tap.create_mic_tap_aggregate", lambda _: handle
    )
    monkeypatch.setattr("scarecrow.audio_tap.existing_tap_binding", lambda _: object())
    monkeypatch.setattr("scarecrow.audio_tap.destroy_mic_tap_aggregate", lambda _: None)
    monkeypatch.setattr(
        "scarecrow.tap_routing_binding.LazyCoreAudioTapAPI", lambda: api
    )
    monkeypatch.setattr(
        "scarecrow.tap_routing_binding.strict_process_observations", rows
    )
    monkeypatch.setattr(
        "scarecrow.tap_routing_binding.CATapRoutingBinding",
        lambda _: SimpleNamespace(
            verify_production=lambda *args, **kwargs: drain("policy-delay")
        ),
    )
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        module.subprocess,
        "Popen",
        lambda *args, **kwargs: SimpleNamespace(
            poll=lambda: 0, wait=lambda **kwargs: 0
        ),
    )
    try:
        probe.start()
        probe.apply("all")
        original_collect = probe.capture.collect
        pumped = False

        def pump(_delay):
            nonlocal pumped, worker
            if output_boundary and not pumped:
                pumped = True
                callbacks["input"](np.zeros((7, 3)), 7, None, False)
                original_arange = np.arange

                def crossing(*args, **kwargs):
                    callbacks["input"](np.zeros((1, 3)), 1, None, False)
                    if output_boundary in {"whole", "inflight"}:
                        for _ in range(2):
                            callbacks["input"](np.zeros((8, 3)), 8, None, False)
                    if output_boundary == "inflight":
                        ready.set()
                        assert release.wait(2)
                    monkeypatch.setattr(np, "arange", original_arange)
                    return original_arange(*args, **kwargs)

                monkeypatch.setattr(np, "arange", crossing)
                if output_boundary == "inflight":
                    worker = threading.Thread(
                        target=lambda: callbacks["output"](
                            np.zeros((8, 2)), 8, None, True
                        )
                    )
                    worker.start()
                    assert ready.wait(2)
                else:
                    callbacks["output"](np.zeros((8, 2)), 8, None, True)
            elif output_boundary == "inflight":
                assert probe.capture.phase == "complete" and worker.is_alive()
                release.set()
                worker.join(2)
                assert not worker.is_alive()
            else:
                callbacks["input"](np.zeros((8, 3)), 8, None, False)

        monkeypatch.setattr(
            probe.capture,
            "collect",
            lambda: original_collect(clock=lambda: 0, pause=pump),
        )
        data, rate, dropped = probe.observe()
        assert data.shape == (16, 2) and rate == 8 and dropped is bool(output_boundary)
        assert probe.capture_diagnostics()["measured"]["output_status"] is bool(
            output_boundary
        )
        assert probe.capture_diagnostics()["startup_transition"]["output_status"]
        assert events[:4] == [
            "input-start",
            "output-start",
            "identity-delay",
            "policy-delay",
        ]
    finally:
        release.set()
        if worker is not None:
            worker.join(2)
            assert not worker.is_alive()
        assert probe.close()
    assert events[-4:] == ["output-stop", "output-close", "input-stop", "input-close"]


@pytest.mark.parametrize("interrupted", [False, True])
def test_window_timeout_or_cancellation_still_closes_qualification(interrupted):
    probe = FakeProbe()

    def failed_window():
        raise KeyboardInterrupt if interrupted else TimeoutError

    probe.observe = failed_window
    if interrupted:
        with pytest.raises(KeyboardInterrupt):
            module.qualify(
                probe, candidate="a" * 40, progress=lambda _: None, live=True
            )
    else:
        result = module.qualify(
            probe, candidate="a" * 40, progress=lambda _: None, live=True
        )
        assert result["qualification_failure"] == {
            "stage": "observe",
            "error_kind": "exception",
        }
        assert not result["qualified"] and not result["synthetic_verified"]
    assert probe.closed


def test_capture_diagnostics_failure_cannot_bypass_cleanup_or_promote():
    fake = FakeProbe()
    probe = module.HostToneProbe(None, None, lambda _: None)
    for name in ("start", "identity", "apply", "observe", "restart_selected", "close"):
        setattr(probe, name, getattr(fake, name))
    probe.capture = object()

    def failed():
        assert fake.closed
        raise RuntimeError("private diagnostic failure")

    probe.capture_diagnostics = failed
    result = module.qualify(probe, candidate="a" * 40, progress=lambda _: None)
    assert fake.closed and result["reason"] == "capture diagnostics unavailable"
    assert result["state"] == "unavailable" and not result["qualified"]
    assert not result["synthetic_verified"] and "private" not in json.dumps(result)


@pytest.mark.parametrize(
    "reason,kind",
    [
        ("stale or invalid prepared description", "prepared"),
        ("existing tap description readback mismatch", "readback"),
        ("description copy/setters unavailable", "copy_setter"),
        ("independent owner context mismatch", "context"),
        ("owned aggregate topology mismatch", "topology"),
        ("private /path identity=123", "unknown"),
        (["private"], "unknown"),
        (RuntimeError("existing tap description readback mismatch"), "unknown"),
    ],
)
def test_real_apply_policy_error_is_bounded_same_object_and_never_promotes(
    reason, kind
):
    from scarecrow.tap_routing_binding import RoutingBindingUnavailableError

    error = (
        reason
        if isinstance(reason, Exception)
        else RoutingBindingUnavailableError(reason)
    )
    probe, progress = FakeProbe(), []
    vars(probe).update(
        args=module.SimpleNamespace(candidate="a" * 40),
        apps=[(None, None, "selected")],
        own_ids={"recorder"},
        binding=None,
        progress=progress.append,
    )

    def verify(*args, **kwargs):
        assert probe.policy_error_kind == "unknown"
        if probe.mode == "exclude":
            raise error

    probe.adapter = module.SimpleNamespace(verify_production=verify)
    with pytest.raises(type(error)) as caught:
        probe.apply("exclude")
    assert caught.value is error
    probe.policy_error_kind = "readback"
    result = module.qualify(
        probe, candidate="a" * 40, progress=progress.append, live=True
    )
    assert result["qualification_failure"] == dict(
        stage="policy_apply", error_kind=kind
    )
    assert set(result["checks"]) == {"all", "include"} and probe.closed
    assert probe.observed == ["all", "include"]
    assert not result["qualified"] and not result["synthetic_verified"]
    assert result["state"] == "unavailable" and "startup_failure" not in result
    assert "private" not in json.dumps(result) + str(progress)
