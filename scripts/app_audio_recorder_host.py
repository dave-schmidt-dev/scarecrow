"""Scratch-owned native recorder host using the existing CPython 3.12 runtime.

The outer accepted-archive loader supplies archive provenance. Checkout dispatch
instead snapshots the requested commit. Neither path processes editable .pth
files, user environment Python paths or the current working directory.
"""

from __future__ import annotations

import importlib.util
import json
import os
import plistlib
import selectors
import signal
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

BUNDLE_ID = "com.zerodelta.scarecrow.qualifier.recorder"
MAX_REPLY = 131072
_STAGE_MARKERS = frozenset(
    f"SC_QUALIFIER_STAGE {stage}".encode("ascii")
    for stage in (
        "initial_identity",
        "policy_apply",
        "synthetic_relaunch",
        "observe",
        "identity_readback",
        "measure",
        "tone_check",
    )
)
HOST_SOURCE = r"""#import <Foundation/Foundation.h>
#include <Python.h>
#include <unistd.h>
#include <limits.h>

static int set_string(PyConfig *c, wchar_t **field, const char *value) {
    return !PyStatus_Exception(PyConfig_SetBytesString(c, field, value));
}
int main(int argc, char **argv) {
    @autoreleasepool {
        if (argc != 8) return 64;
        PyConfig config;
        PyConfig_InitIsolatedConfig(&config);
        config.site_import = 0;
        config.write_bytecode = 0;
        config.parse_argv = 0;
        config.install_signal_handlers = 1;
        config.buffered_stdio = 0;
        config.module_search_paths_set = 1;
        char script[PATH_MAX];
        if (snprintf(script, sizeof(script),
            "%s/app_audio_recorder_host.py", argv[6]) >= sizeof(script)) return 64;
        int valid = set_string(&config, &config.home, argv[1])
            && set_string(&config, &config.executable, argv[0])
            && set_string(&config, &config.run_filename, script);
        const int order[] = {2, 3, 5, 6, 4};
        for (int i = 0; valid && i < 5; i++) {
            wchar_t *path = Py_DecodeLocale(argv[order[i]], NULL);
            if (!path) { valid = 0; break; }
            valid = !PyStatus_Exception(PyWideStringList_Append(
                &config.module_search_paths, path));
            PyMem_RawFree(path);
        }
        char *python_argv[] = {script, argv[7]};
        if (valid) valid = !PyStatus_Exception(
            PyConfig_SetBytesArgv(&config, 2, python_argv));
        if (!valid) { PyConfig_Clear(&config); return 78; }
        PyStatus status = Py_InitializeFromConfig(&config);
        PyConfig_Clear(&config);
        if (PyStatus_Exception(status)) return 78;
        PyObject *pid = PyLong_FromLong(getpid());
        PySys_SetObject("_scarecrow_native_pid", pid);
        Py_DECREF(pid);
        const char *bundle = [[[NSBundle mainBundle] bundleIdentifier] UTF8String];
        PyObject *identity = PyUnicode_FromString(bundle ? bundle : "");
        PySys_SetObject("_scarecrow_native_bundle", identity);
        Py_DECREF(identity);
        return Py_RunMain();
    }
}
"""


class CaptureWindow:
    """Continuously drain callbacks; retain exactly one bounded measured window.

    One second of transition precedes two measured seconds. Callback status that
    crosses the boundary conservatively belongs to measurement as well. Historical
    startup/transition loss remains separate from strict measured-window loss.
    Each PortAudio stream has one serial callback owner; success waits for both
    owners to finish publishing loss. Timeout/cancellation never return a window.
    """

    def __init__(self, rate, channels, mic_channels):
        import numpy as np

        self.rate, self.mic_channels = int(rate), mic_channels
        self.data = np.empty((2 * self.rate, channels - mic_channels), dtype="float32")
        self.lock = threading.Lock()
        self.phase = "idle"
        self.history = dict.fromkeys(
            ("input_status", "output_status", "capacity_loss"), False
        )
        self.measured = self.history.copy()
        self.remaining = self.position = 0
        self.input_inflight = self.output_inflight = False
        self.measurements_started = 0

    def _loss(self, name):
        target = self.measured if self.phase == "measured" else self.history
        target[name] = True

    def input(self, data, frames, _time, status):
        """Never wait for the consumer or queue unbounded PCM in a callback."""
        self.input_inflight = True
        if not self.lock.acquire(blocking=False):
            try:
                self._loss("capacity_loss")
            finally:
                self.input_inflight = False
            return
        try:
            if self.phase not in ("transition", "measured"):
                if status:
                    self.history["input_status"] = True
                return
            offset = 0
            if self.phase == "transition":
                if status:
                    self.history["input_status"] = True
                offset = min(frames, self.remaining)
                self.remaining -= offset
                if self.remaining == 0:
                    self.measurements_started += 1
                    self.phase = "measured"
            if self.phase == "measured" and offset < frames:
                if status:
                    self.measured["input_status"] = True
                count = min(frames - offset, len(self.data) - self.position)
                if frames > len(self.data) or len(data) != frames:
                    self.measured["capacity_loss"] = True
                    return
                self.data[self.position : self.position + count] = data[
                    offset : offset + count, self.mic_channels :
                ]
                self.position += count
                if self.position == len(self.data):
                    self.phase = "complete"
        except Exception:
            self._loss("capacity_loss")
        finally:
            self.lock.release()
            self.input_inflight = False

    def begin_output(self):
        """Own this callback until status is attributed, including full overlap."""
        self.output_inflight = True
        return self.measurements_started, self.phase == "measured"

    def end_output(self, status, entered):
        """Publish loss before releasing snapshot ownership; never wait."""
        try:
            if status:
                overlaps = (
                    entered[1]
                    or self.measurements_started != entered[0]
                    or self.phase == "measured"
                )
                target = self.measured if overlaps else self.history
                target["output_status"] = True
        finally:
            self.output_inflight = False

    def collect(self, *, timeout=8, clock=time.monotonic, pause=time.sleep):
        """Wait outside callbacks; incomplete/cancelled windows never pass."""
        with self.lock:
            if self.phase not in ("idle", "complete"):
                raise RuntimeError("capture window already active")
            self.measured = dict.fromkeys(self.history, False)
            self.position, self.remaining = 0, self.rate
            self.phase = "transition"
        deadline = clock() + timeout
        try:
            while (
                self.phase != "complete" or self.input_inflight or self.output_inflight
            ):
                if clock() >= deadline:
                    raise TimeoutError("capture window incomplete")
                pause(0.01)
            with self.lock:
                return self.data.copy(), any(self.measured.values())
        finally:
            with self.lock:
                self.phase = "idle"

    def diagnostics(self):
        """Return only fixed loss flags; PCM never enters a result envelope."""
        return {
            "startup_transition": self.history.copy(),
            "measured": self.measured.copy(),
        }


class HostUnavailableError(RuntimeError):
    """Fixed diagnostic category; subprocess text is never a receipt payload."""

    def __init__(self, kind):
        self.kind = (
            kind
            if kind
            in {
                "output_limit",
                "timeout",
                "child_failed",
                "candidate_source_unavailable",
                "runtime_unavailable",
                "build_unavailable",
                "invalid_result",
                "scratch_collision",
            }
            else "host_unavailable"
        )
        super().__init__(self.kind)


def stop_owned(process):
    """Gracefully interrupt this owned session, then force its group if needed."""
    if process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGINT)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        from contextlib import suppress

        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=5)


def run_owned(command, *, timeout, progress, env=None):
    """Bound child IO/time; relay only fixed stages, never raw child stderr."""
    progress("Starting bounded recorder-host operation")
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        env=env,
    )
    buffers = {"out": bytearray(), "err": bytearray()}
    pending_stderr = bytearray()
    started = last_progress = time.monotonic()
    try:
        with selectors.DefaultSelector() as selector:
            for stream, name in ((process.stdout, "out"), (process.stderr, "err")):
                selector.register(stream, selectors.EVENT_READ, name)
            while selector.get_map() or process.poll() is None:
                for key, _events in selector.select(0.1):
                    chunk = os.read(key.fileobj.fileno(), 16384)
                    if not chunk:
                        selector.unregister(key.fileobj)
                    else:
                        buffers[key.data].extend(chunk)
                        if sum(map(len, buffers.values())) > MAX_REPLY:
                            raise HostUnavailableError("output_limit")
                        if key.data == "err":
                            pending_stderr.extend(chunk)
                            while b"\n" in pending_stderr:
                                line, _, remainder = pending_stderr.partition(b"\n")
                                pending_stderr[:] = remainder
                                if bytes(line) in _STAGE_MARKERS:
                                    progress(line.decode("ascii"))
                now = time.monotonic()
                if now - started >= timeout:
                    raise HostUnavailableError("timeout")
                if now - last_progress >= 5:
                    progress("Recorder-host operation is still running")
                    last_progress = now
            if process.wait(timeout=5) != 0:
                raise HostUnavailableError("child_failed")
        return bytes(buffers["out"])
    finally:
        stop_owned(process)
        process.stdout.close()
        process.stderr.close()


def candidate_source(root, candidate, scratch, progress, *, runner=run_owned):
    """Use outer-loader archive provenance, or an exact Git commit snapshot."""
    root = Path(root).resolve()
    if (root / ".git").exists():
        archive, source = scratch / "candidate.tar", scratch / "candidate"
        source.mkdir()
        runner(
            [
                "/usr/bin/git",
                "-C",
                str(root),
                "archive",
                "--format=tar",
                "--output",
                str(archive),
                candidate,
            ],
            timeout=30,
            progress=progress,
        )
        with tarfile.open(archive) as stream:
            stream.extractall(source, filter="data")
        root = source
    if not all(
        (root / name).is_file()
        for name in (
            "scripts/app_audio_recorder_host.py",
            "scripts/qualify_app_audio_route.py",
            "scarecrow/__init__.py",
        )
    ):
        raise HostUnavailableError("candidate_source_unavailable")
    return root


def runtime_paths():
    """Select only the installed matching ABI, stdlib and existing venv packages."""
    if sys.version_info[:2] != (3, 12):
        raise HostUnavailableError("runtime_unavailable")
    base = Path(sys.base_prefix).resolve()
    stdlib = base / "lib/python3.12"
    # On CPython 3.12, -S skips venv prefix adjustment. Preserve the invoked
    # executable's lexical venv path instead of resolving its base symlink.
    venv = Path(sys.executable).absolute().parent.parent
    try:
        config = dict(
            line.split("=", 1)
            for line in (venv / "pyvenv.cfg").read_text().splitlines()
            if "=" in line
        )
        config = {key.strip(): value.strip() for key, value in config.items()}
        version = config.get("version_info", config.get("version", "")).split(".")
        compatible = (
            config.get("implementation", "CPython") == "CPython"
            and version[:2] == ["3", "12"]
            and bool(config.get("home"))
            and Path(config["home"]).resolve() == (base / "bin").resolve()
        )
    except (OSError, UnicodeError, ValueError):
        compatible = False
    if not compatible:
        raise HostUnavailableError("runtime_unavailable")
    site = venv.resolve() / "lib/python3.12/site-packages"
    paths = (base, stdlib, stdlib / "lib-dynload", site)
    if not all(path.is_dir() for path in paths) or not all(
        path.is_file()
        for path in (
            base / "include/python3.12/Python.h",
            base / "lib/libpython3.12.dylib",
        )
    ):
        raise HostUnavailableError("runtime_unavailable")
    return paths


def build_host(scratch, progress, *, runner=run_owned):
    """Build a genuine LSBackgroundOnly Mach-O app, with no install or signing."""
    base, _stdlib, _dynload, _site = runtime_paths()
    contents = scratch / "Recorder.app/Contents"
    binary = contents / "MacOS/Recorder"
    try:
        binary.parent.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise HostUnavailableError("scratch_collision") from exc
    (contents / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": BUNDLE_ID,
                "CFBundleExecutable": "Recorder",
                "CFBundlePackageType": "APPL",
                "LSBackgroundOnly": True,
                "NSMicrophoneUsageDescription": "Qualify generated recorder tones.",
                "NSAudioCaptureUsageDescription": (
                    "Qualify generated system-audio routing."
                ),
            }
        )
    )
    source = scratch / "Recorder.m"
    source.write_text(HOST_SOURCE)
    progress("Compiling the scratch-owned recorder app")
    runner(
        [
            "/usr/bin/xcrun",
            "clang",
            "-fobjc-arc",
            "-I",
            str(base / "include/python3.12"),
            str(source),
            "-L",
            str(base / "lib"),
            "-lpython3.12",
            "-framework",
            "Foundation",
            "-Wl,-rpath," + str(base / "lib"),
            "-o",
            str(binary),
        ],
        timeout=60,
        progress=progress,
    )
    if not binary.is_file():
        raise HostUnavailableError("build_unavailable")
    return binary


def run_embedded(
    source, scratch, progress, *, mode, candidate, mic_uid=None, runner=run_owned
):
    """Run in the native app process; the child returns JSON, never a receipt file."""
    source, scratch = Path(source).resolve(), Path(scratch).resolve()
    binary = build_host(scratch, progress, runner=runner)
    tones = scratch / "tones"
    tones.mkdir()
    request = scratch / "request.json"
    request.write_text(
        json.dumps(
            {
                "mode": mode,
                "source": str(source),
                "scratch": str(tones),
                "candidate": candidate,
                "mic_uid": mic_uid,
            }
        )
    )
    base, stdlib, dynload, site = runtime_paths()
    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(Path.home()),
        "TMPDIR": str(scratch),
        "LANG": "en_US.UTF-8",
    }
    reply = runner(
        [
            str(binary),
            str(base),
            str(stdlib),
            str(dynload),
            str(site),
            str(source),
            str(source / "scripts"),
            str(request),
        ],
        timeout=300 if mode == "qualify" else 30,
        progress=progress,
        env=env,
    )
    try:
        result = json.loads(reply)
        if not isinstance(result, dict) or result.get("candidate_id") != candidate:
            raise ValueError
        if mode == "qualify" and result.get("state") not in (
            "unavailable",
            "synthetic_only",
            "qualified",
        ):
            raise ValueError
    except (ValueError, UnicodeError) as exc:
        raise HostUnavailableError("invalid_result") from exc
    return result


def run_bundle_qualifier(args, root, scratch, progress):
    """Dispatch live qualification; outer main alone reserves/writes the receipt."""
    try:
        source = candidate_source(root, args.candidate, scratch, progress)
        return run_embedded(
            source,
            scratch,
            progress,
            mode="qualify",
            candidate=args.candidate,
            mic_uid=args.mic_uid,
        )
    except (HostUnavailableError, OSError, tarfile.TarError) as exc:
        kind = exc.kind if isinstance(exc, HostUnavailableError) else "host_unavailable"
        return {
            "candidate_id": args.candidate,
            "state": "unavailable",
            "qualified": False,
            "synthetic_verified": False,
            "checks": {},
            "host_failure": kind,
        }


def embedded_entry(request_path):
    """Native-host entry: import-only smoke or unchanged strict qualifier logic."""
    import signal

    def interrupted(_signal, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    request = json.loads(Path(request_path).read_text())
    source = Path(request["source"]).resolve()
    if request["mode"] == "smoke":
        import CoreAudio
        import numpy
        import objc
        import sounddevice
        from Foundation import NSBundle

        import scarecrow

        result = {
            "candidate_id": request["candidate"],
            "kind": "embedded-import-smoke",
            "native_pid": sys._scarecrow_native_pid,
            "python_pid": os.getpid(),
            "native_bundle": sys._scarecrow_native_bundle,
            "python_bundle": str(NSBundle.mainBundle().bundleIdentifier()),
            "abi": list(sys.version_info[:2]),
            "isolated": sys.flags.isolated,
            "site_import": sys.flags.no_site == 0,
            "candidate_source": Path(scarecrow.__file__)
            .resolve()
            .is_relative_to(source),
            "modules": [
                numpy.__name__,
                objc.__name__,
                sounddevice.__name__,
                CoreAudio.__name__,
            ],
            "qualified": False,
        }
    else:
        from types import SimpleNamespace

        filename = source / "scripts/qualify_app_audio_route.py"
        spec = importlib.util.spec_from_file_location("owned_qualifier", filename)
        qualifier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(qualifier)
        args = SimpleNamespace(
            candidate=request["candidate"], mic_uid=request["mic_uid"]
        )
        result = qualifier.qualify(
            qualifier.HostToneProbe(
                args,
                Path(request["scratch"]),
                lambda text: print(text, file=sys.stderr, flush=True),
            ),
            candidate=request["candidate"],
            progress=lambda text: print(text, file=sys.stderr, flush=True),
            live=True,
        )
    print(json.dumps(result), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(embedded_entry(sys.argv[1]))
