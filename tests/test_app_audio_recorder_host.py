"""One real import-only native-host smoke; other child boundaries are injected."""

import importlib.util
import io
import json
import os
import signal
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "app_audio_recorder_host", ROOT / "scripts/app_audio_recorder_host.py"
)
host = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(host)


def test_actual_compiled_host_has_same_process_bundle_and_cp312_imports_only(tmp_path):
    """No HAL APIs, streams, taps, playback or qualifier entry are invoked."""
    source = tmp_path / "source"
    source.mkdir()
    archive = tmp_path / "candidate.tar"
    subprocess.run(
        [
            "/usr/bin/git",
            "-C",
            str(ROOT),
            "archive",
            "--format=tar",
            "--output",
            str(archive),
            "da7cce135dca400302fd651dba8279d25f013bb0",
        ],
        check=True,
        timeout=30,
    )
    with tarfile.open(archive) as stream:
        stream.extractall(source, filter="data")
    # Test only the allowed new host code against an otherwise exact accepted
    # snapshot. Dirty C3 working-copy source is never an import path.
    (source / "scripts/app_audio_recorder_host.py").write_bytes(
        (ROOT / "scripts/app_audio_recorder_host.py").read_bytes()
    )
    scratch = tmp_path / "host"
    scratch.mkdir()
    progress = []
    result = host.run_embedded(
        source, scratch, progress.append, mode="smoke", candidate="a" * 40
    )
    assert result["kind"] == "embedded-import-smoke"
    assert result["native_pid"] == result["python_pid"] != os.getpid()
    assert result["native_bundle"] == result["python_bundle"] == host.BUNDLE_ID
    assert result["abi"] == [3, 12] and result["isolated"] == 1
    assert result["site_import"] is False and result["candidate_source"] is True
    assert set(result["modules"]) == {"numpy", "objc", "sounddevice", "CoreAudio"}
    assert result["qualified"] is False and progress
    info = __import__("plistlib").loads(
        (scratch / "Recorder.app/Contents/Info.plist").read_bytes()
    )
    assert info["LSBackgroundOnly"] is True
    assert (
        info["NSMicrophoneUsageDescription"] and info["NSAudioCaptureUsageDescription"]
    )


@pytest.mark.parametrize("failure", ["timeout", "cancel", "output"])
def test_owned_child_cleanup_on_timeout_cancellation_or_output_limit(
    monkeypatch, failure
):
    class FakeProcess:
        pid = 424242
        returncode = None

        def __init__(self):
            self.stdout, writer = os.pipe()
            os.write(writer, b"x" * (32 if failure == "output" else 0))
            os.close(writer)
            self.stdout = os.fdopen(self.stdout, "rb")
            reader, writer = os.pipe()
            os.close(writer)
            self.stderr = os.fdopen(reader, "rb")

        def poll(self):
            return self.returncode

        def wait(self, timeout):
            self.returncode = 0
            return 0

    process, signals = FakeProcess(), []
    monkeypatch.setattr(host.subprocess, "Popen", lambda *a, **kw: process)
    monkeypatch.setattr(host.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    values = iter((0, 2))

    def clock():
        if (
            failure == "cancel"
            and process.stdout.closed is False
            and values.__length_hint__() == 1
        ):
            raise KeyboardInterrupt
        return next(values)

    monkeypatch.setattr(host.time, "monotonic", clock)
    if failure == "output":
        monkeypatch.setattr(host, "MAX_REPLY", 8)
    with pytest.raises(
        KeyboardInterrupt if failure == "cancel" else host.HostUnavailableError
    ):
        host.run_owned(["injected"], timeout=1, progress=lambda _: None)
    assert signals == [(process.pid, signal.SIGINT)]
    assert process.stdout.closed and process.stderr.closed


def test_graceful_cleanup_escalates_only_owned_child_group(monkeypatch):
    signals, waits = [], []

    def wait(timeout):
        waits.append(timeout)
        if len(waits) == 1:
            raise subprocess.TimeoutExpired("injected", timeout)

    process = SimpleNamespace(pid=424242, poll=lambda: None, wait=wait)
    monkeypatch.setattr(host.os, "killpg", lambda pid, sig: signals.append((pid, sig)))
    host.stop_owned(process)
    assert signals == [(424242, signal.SIGINT), (424242, signal.SIGKILL)]
    assert waits == [5, 5]


def test_scratch_collision_preserves_existing_contents(tmp_path, monkeypatch):
    directory = tmp_path / "Recorder.app/Contents/MacOS"
    directory.mkdir(parents=True)
    marker = directory / "keep"
    marker.write_text("keep")
    monkeypatch.setattr(host, "runtime_paths", lambda: (tmp_path,) * 4)
    with pytest.raises(host.HostUnavailableError, match="scratch_collision"):
        host.build_host(
            tmp_path, lambda _: None, runner=lambda *a, **kw: pytest.fail("compile")
        )
    assert marker.read_text() == "keep"


def test_archive_root_preserved_and_checkout_snapshots_requested_commit(tmp_path):
    root, scratch = tmp_path / "archive", tmp_path / "scratch"
    root.mkdir()
    scratch.mkdir()
    for name in (
        "scripts/app_audio_recorder_host.py",
        "scripts/qualify_app_audio_route.py",
        "scarecrow/__init__.py",
    ):
        path = root / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("")
    assert (
        host.candidate_source(
            root,
            "a" * 40,
            scratch,
            lambda _: None,
            runner=lambda *a, **kw: pytest.fail("archive has no git"),
        )
        == root
    )
    (root / ".git").write_text("gitdir: injected")
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        with tarfile.open(scratch / "candidate.tar", "w") as stream:
            for name in (
                "scripts/app_audio_recorder_host.py",
                "scripts/qualify_app_audio_route.py",
                "scarecrow/__init__.py",
            ):
                data = b""
                item = tarfile.TarInfo(name)
                item.size = len(data)
                stream.addfile(item, io.BytesIO(data))

    selected = host.candidate_source(
        root, "a" * 40, scratch, lambda _: None, runner=runner
    )
    assert selected == scratch / "candidate" and calls[0][-1] == "a" * 40


def test_host_failure_returns_bounded_unavailable_and_no_promotion(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        host,
        "candidate_source",
        lambda *a: (_ for _ in ()).throw(host.HostUnavailableError("private text")),
    )
    result = host.run_bundle_qualifier(
        SimpleNamespace(candidate="a" * 40), tmp_path, tmp_path, lambda _: None
    )
    assert result["host_failure"] == "host_unavailable"
    assert result["qualified"] is False and result["synthetic_verified"] is False
    assert result["checks"] == {} and "private text" not in json.dumps(result)


def test_runtime_paths_outer_isolated_no_site_uses_existing_venv(tmp_path):
    script = """import importlib.util, json, pathlib, sys
spec = importlib.util.spec_from_file_location('host', sys.argv[1])
host = importlib.util.module_from_spec(spec)
spec.loader.exec_module(host)
site = host.runtime_paths()[-1]
print(json.dumps({'prefix': sys.prefix, 'base': sys.base_prefix, 'site': str(site),
                  'numpy_cp312': any('Tag: cp312-cp312-' in wheel.read_text()
                                for wheel in site.glob('numpy-*.dist-info/WHEEL'))}))
"""
    completed = subprocess.run(
        [
            str(ROOT / ".venv/bin/python"),
            "-I",
            "-S",
            "-c",
            script,
            str(ROOT / "scripts/app_audio_recorder_host.py"),
        ],
        check=True,
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=15,
    )
    result = json.loads(completed.stdout)
    assert result["prefix"] == result["base"]  # Causal CPython3.12 no-site condition.
    assert (
        Path(result["site"]) == (ROOT / ".venv/lib/python3.12/site-packages").resolve()
    )
    assert result["numpy_cp312"] is True


@pytest.mark.parametrize(
    "problem", ["missing", "wrong_home", "wrong_abi", "wrong_implementation"]
)
def test_runtime_paths_rejects_unmatched_existing_venv_config(
    tmp_path, monkeypatch, problem
):
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    monkeypatch.setattr(host.sys, "executable", str(venv / "bin/python"))
    if problem != "missing":
        home = (
            tmp_path if problem == "wrong_home" else Path(host.sys.base_prefix) / "bin"
        )
        version = "3.13.0" if problem == "wrong_abi" else "3.12.13"
        implementation = "PyPy" if problem == "wrong_implementation" else "CPython"
        (venv / "pyvenv.cfg").write_text(
            f"home = {home}\nversion_info = {version}\n"
            f"implementation = {implementation}\n"
        )
    with pytest.raises(host.HostUnavailableError, match="runtime_unavailable"):
        host.runtime_paths()


def test_stage_progress_relays_only_exact_fixed_markers(monkeypatch):
    def pipe(payload):
        reader, writer = os.pipe()
        os.write(writer, payload)
        os.close(writer)
        return os.fdopen(reader, "rb")

    reply = b'{"state":"unavailable","qualified":false}'
    process = SimpleNamespace(
        stdout=pipe(reply),
        stderr=pipe(
            b"private exception /private/path\nSC_QUALIFIER_STAGE observe\n"
            b"SC_QUALIFIER_STAGE arbitrary-private\n"
            b"SC_QUALIFIER_STAGE measure extra\nSC_QUALIFIER_STAGE measure\n"
        ),
        poll=lambda: 0,
        wait=lambda timeout: 0,
    )
    monkeypatch.setattr(host.subprocess, "Popen", lambda *a, **kw: process)
    progress = []
    assert host.run_owned(["injected"], timeout=5, progress=progress.append) == reply
    assert progress == [
        "Starting bounded recorder-host operation",
        "SC_QUALIFIER_STAGE observe",
        "SC_QUALIFIER_STAGE measure",
    ]
    assert process.stdout.closed and process.stderr.closed


def test_poststart_failure_propagates_from_embedded_child(tmp_path, monkeypatch):
    monkeypatch.setattr(host, "build_host", lambda *a, **kw: tmp_path / "native")
    monkeypatch.setattr(host, "runtime_paths", lambda: (tmp_path,) * 4)
    result = {
        "candidate_id": "a" * 40,
        "state": "unavailable",
        "qualified": False,
        "synthetic_verified": False,
        "checks": {},
        "qualification_failure": {"stage": "policy_apply", "error_kind": "exception"},
    }
    actual = host.run_embedded(
        tmp_path,
        tmp_path,
        lambda _: None,
        mode="qualify",
        candidate="a" * 40,
        runner=lambda *a, **kw: json.dumps(result).encode(),
    )
    assert actual == result and not actual["qualified"]


def test_capture_window_drains_delayed_startup_and_policy_without_retaining_pcm():
    import numpy as np

    capture = host.CaptureWindow(8, 3, 1)
    original = capture.data
    for _ in range(1000):
        capture.input(np.ones((8, 3)), 8, None, False)
    capture.input(np.ones((8, 3)), 8, None, True)
    capture.end_output(True, capture.begin_output())
    assert capture.phase == "idle" and capture.position == 0
    assert capture.data is original and capture.data.nbytes == 16 * 2 * 4
    calls = []

    def pump(_delay):
        calls.append(capture.phase)
        # Unique frame values prove the entire transition is discarded and
        # neither completed measured second is shortened or overwritten.
        value = len(calls)
        capture.input(np.full((8, 3), value), 8, None, False)

    data, dropped = capture.collect(clock=lambda: 0, pause=pump)
    assert calls == ["transition", "measured", "measured"]
    assert np.array_equal(data[:, 0], np.repeat([2, 3], 8))
    assert not dropped and capture.phase == "idle"
    assert capture.history == {
        "input_status": True,
        "output_status": True,
        "capacity_loss": False,
    }
    assert not any(capture.measured.values())


@pytest.mark.parametrize(
    "loss,expected",
    [
        ("transition_input", False),
        ("transition_output", False),
        ("measured_input", True),
        ("measured_output", True),
        ("capacity", True),
        ("oversized", True),
        ("boundary_input", True),
    ],
)
def test_capture_window_loss_boundaries_preserve_strict_measured_rejection(
    loss, expected
):
    import numpy as np

    capture = host.CaptureWindow(8, 3, 1)
    calls = 0

    def pump(_delay):
        nonlocal calls
        calls += 1
        if calls == 1:
            capture.end_output(loss == "transition_output", capture.begin_output())
            frames = 9 if loss == "boundary_input" else 8
            capture.input(
                np.zeros((frames, 3)),
                frames,
                None,
                loss in {"transition_input", "boundary_input"},
            )
            return
        if calls == 2:
            capture.end_output(loss == "measured_output", capture.begin_output())
            if loss == "capacity":
                with capture.lock:
                    capture.input(np.zeros((8, 3)), 8, None, False)
            if loss == "oversized":
                capture.input(np.zeros((17, 3)), 17, None, False)
        capture.input(np.zeros((8, 3)), 8, None, loss == "measured_input")

    data, dropped = capture.collect(clock=lambda: 0, pause=pump)
    assert data.shape == (16, 2) and dropped is expected
    assert capture.phase == "idle"
    diagnostics = capture.diagnostics()
    if loss.startswith("transition"):
        assert any(diagnostics["startup_transition"].values())
        assert not any(diagnostics["measured"].values())
    if loss in {"capacity", "oversized"}:
        assert diagnostics["measured"]["capacity_loss"]


@pytest.mark.parametrize("failure", ["timeout", "insufficient", "cancel"])
def test_capture_window_incomplete_or_cancelled_window_never_passes(failure):
    import numpy as np

    capture = host.CaptureWindow(8, 3, 1)
    ticks = iter([0, 0, 9])

    def pause(_delay):
        if failure == "cancel":
            raise KeyboardInterrupt
        if failure == "insufficient":
            capture.input(np.zeros((12, 3)), 12, None, False)

    with pytest.raises(KeyboardInterrupt if failure == "cancel" else TimeoutError):
        capture.collect(clock=lambda: next(ticks), pause=pause)
    assert capture.phase == "idle" and capture.position < len(capture.data)


def test_capture_window_waits_for_delayed_input_loss_before_snapshot(monkeypatch):
    import threading

    import numpy as np

    capture = host.CaptureWindow(8, 3, 1)
    ready, release = threading.Event(), threading.Event()
    worker = None
    waits = 0

    def delayed_loss(name):
        # Fault injection: completed frames exist, but this input callback still
        # owns publication to the measured dictionary it already selected.
        target = capture.measured
        capture.data[:] = 0
        capture.position, capture.phase = len(capture.data), "complete"
        ready.set()
        assert release.wait(2)
        target[name] = True

    monkeypatch.setattr(capture, "_loss", delayed_loss)

    def pump(_delay):
        nonlocal worker, waits
        waits += 1
        if waits == 1:
            capture.input(np.zeros((8, 3)), 8, None, False)
            with capture.lock:
                worker = threading.Thread(
                    target=lambda: capture.input(np.zeros((8, 3)), 8, None, False)
                )
                worker.start()
                assert ready.wait(2)
        else:
            assert capture.phase == "complete" and capture.input_inflight
            release.set()
            worker.join(2)
            assert not worker.is_alive()

    try:
        data, dropped = capture.collect(clock=lambda: 0, pause=pump)
        snapshot = capture.diagnostics()
        assert waits == 2 and data.shape == (16, 2) and dropped
        assert snapshot["measured"]["capacity_loss"]
        assert not capture.input_inflight
    finally:
        release.set()
        if worker is not None:
            worker.join(2)
            assert not worker.is_alive()
    assert capture.diagnostics() == snapshot
