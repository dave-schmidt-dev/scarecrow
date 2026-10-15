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

    def restart_selected(self):
        self.restarted = True

    def observe(self):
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

    args = [
        "--candidate",
        "a" * 40,
        "--owner-attended",
        "--output",
        str(output),
        "--scratch-root",
        str(scratch),
        *extra,
    ]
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
    with pytest.raises(SystemExit):
        module.main(
            [
                "--candidate",
                "a" * 40,
                "--output",
                str(tmp_path / "out"),
                "--scratch-root",
                str(tmp_path),
            ],
            backend_factory=lambda *a: pytest.fail("host access"),
        )
    assert not list(tmp_path.iterdir())


def test_interrupt_cleans_probe_and_cli_output(tmp_path):
    target = tmp_path / "result.json"
    probe = FakeProbe()

    def interrupted():
        raise KeyboardInterrupt

    probe.start = interrupted
    with pytest.raises(KeyboardInterrupt):
        module.main(
            [
                "--candidate",
                "a" * 40,
                "--output",
                str(target),
                "--scratch-root",
                str(tmp_path),
                "--owner-attended",
            ],
            backend_factory=lambda *a: probe,
        )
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
