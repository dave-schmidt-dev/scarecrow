#!/usr/bin/env python3
"""Owner-attended generated-tone feasibility probe; never opens the runtime gate.

PCM stays in memory. Disposable apps and compiler output live only in the owned
scratch directory. No real recordings, transcripts or meeting content are used.
A successful readback alone is insufficient; each tone is measured independently.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import plistlib
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FREQUENCIES = (719, 1237, 1879)
RATE = 48000
TONE_SWIFT = """import AppKit
import AVFoundation
import Foundation
let app = NSApplication.shared
let engine = AVAudioEngine()
let frequency = Double(CommandLine.arguments[1])!
var phase = 0.0
let format = AVAudioFormat(standardFormatWithSampleRate: 48000, channels: 2)!
let node = AVAudioSourceNode { _, _, count, buffers -> OSStatus in
    let list = UnsafeMutableAudioBufferListPointer(buffers)
    for frame in 0..<Int(count) {
        let value = Float(0.08 * sin(phase))
        phase += 2 * Double.pi * frequency / 48000
        for buffer in list {
            buffer.mData!.assumingMemoryBound(to: Float.self)[frame] = value
        }
    }
    return noErr
}
engine.attach(node)
engine.connect(node, to: engine.mainMixerNode, format: format)
try engine.start()
RunLoop.main.run()
"""


def measure(samples, rate):
    """Return content-free tone amplitudes and off-tone contamination."""
    import numpy as np

    data = np.asarray(samples, dtype=float)
    if data.ndim == 2:
        data = data.mean(axis=1)
    if data.ndim != 1 or len(data) < rate or not np.isfinite(data).all():
        raise ValueError("invalid or insufficient synthetic frames")
    window = np.hanning(len(data))
    spectrum = np.abs(np.fft.rfft(data * window)) * 2 / window.sum()
    bins = np.fft.rfftfreq(len(data), 1 / rate)
    tones = []
    remaining = spectrum.copy()
    for frequency in FREQUENCIES:
        region = abs(bins - frequency) < 3
        tones.append(float(spectrum[region].max(initial=0)))
        remaining[abs(bins - frequency) < 8] = 0
    return tones, float(math.sqrt(float((remaining**2).sum())))


_STARTUP_STAGES = frozenset(
    {
        "unknown",
        "dependencies",
        "support",
        "synthetic_apps",
        "aggregate_constructor",
        "binding_read_description",
        "input_stream",
        "own_output",
        "owned_identity",
    }
)
_STARTUP_ERROR_KINDS = frozenset({"exception", "returned_none", "timeout"})
_POLICY_ERROR_REASONS = {
    "stale or invalid prepared description": "prepared",
    "existing tap description readback mismatch": "readback",
    "legacy all-mode exclusions remain": "readback",
    "description copy/setters unavailable": "copy_setter",
    "existing tap description setter unavailable": "copy_setter",
    "independent owner context mismatch": "context",
    "stale before topology read": "context",
    "stale before description read": "context",
    "stale after description read": "context",
    "stale before readback": "context",
    "stale before publication": "context",
    "stale production publication": "context",
    "owned aggregate topology mismatch": "topology",
    "tap topology properties unavailable": "topology",
}
_POLICY_ERROR_KINDS = frozenset(
    {"prepared", "readback", "copy_setter", "context", "topology", "unknown"}
)
_POSTSTART_STAGES = frozenset(
    {
        "initial_identity",
        "policy_apply",
        "synthetic_relaunch",
        "observe",
        "identity_readback",
        "measure",
        "tone_check",
    }
)


def _readback_labels(value):
    """Project only finite property labels, never exception or native values."""
    from scarecrow.tap_routing_binding import READBACK_MISMATCH_LABELS

    if type(value) not in (tuple, list) or not 0 < len(value) <= len(
        READBACK_MISMATCH_LABELS
    ):
        return ["unknown"]
    if any(
        type(item) is not str or item not in READBACK_MISMATCH_LABELS for item in value
    ):
        return ["unknown"]
    return list(dict.fromkeys(value))


def qualify(backend, *, candidate, progress, live=False):
    """Exercise same identities throughout; fakes cannot issue live qualification."""
    from scarecrow.tap_routing_binding import native_macos_version

    version = native_macos_version()
    result = {
        "schema_version": 1,
        "candidate_id": candidate,
        "os_version": ".".join(map(str, version)) if version else "unavailable",
        "route_method": "same-tap",
        "qualified": False,
        "synthetic_verified": False,
        "state": "unavailable",
        "checks": {},
        "microphone_acoustic_pickup": "not_measured",
        "limitation": (
            "Filtering direct system audio reduces cancellation of unselected "
            "playback; microphone acoustic pickup is separate."
        ),
    }
    identity = None
    starting = True
    stage, error_kind = "initial_identity", "exception"

    def advance(value):
        nonlocal stage
        stage = value
        progress(f"SC_QUALIFIER_STAGE {value}")

    try:
        backend.start()
        starting = False
        advance("initial_identity")
        identity = backend.identity()
        if len(identity) != 3 or not all(identity):
            raise ValueError("owned tap identity unavailable")
        for mode in ("all", "include", "exclude", "relaunch"):
            progress(f"Measuring generated tones: {mode}")
            advance("policy_apply")
            if mode == "relaunch":
                backend.apply("include")
                advance("synthetic_relaunch")
                backend.restart_selected()
            else:
                backend.apply(mode)
            advance("observe")
            block, rate, dropped = backend.observe()
            if dropped:
                error_kind = "capture_drop"
                raise ValueError("drop/glitch")
            advance("identity_readback")
            if backend.identity() != identity:
                error_kind = "identity_changed"
                raise ValueError("tap identity changed")
            advance("measure")
            tones, contamination = measure(block, rate)
            advance("tone_check")
            present = [value > 0.015 for value in tones]
            absent = [value < 0.002 for value in tones]
            expected = {
                "all": all(present),
                "include": present[0] and absent[1] and absent[2],
                "exclude": absent[0] and present[1] and absent[2],
                "relaunch": present[0] and absent[1] and absent[2],
            }[mode]
            result["checks"][mode] = {
                "selected_tone_present": present[0],
                "other_tone_present": present[1],
                "self_tone_present": present[2],
                "unwanted_tones_absent": expected,
                "contamination_absent": contamination < 0.005,
            }
            if not expected or contamination >= 0.005:
                error_kind = "tone_mismatch" if not expected else "contamination"
                raise ValueError("ignored setter, permission failure or contamination")
        result["synthetic_verified"] = True
        result["qualified"] = live and type(backend) is HostToneProbe
        result["state"] = "qualified" if result["qualified"] else "synthetic_only"
    except Exception:
        result["reason"] = "tone qualification unavailable; production remains gated"
        if starting:
            stage = getattr(backend, "startup_stage", "unknown")
            kind = getattr(backend, "startup_error_kind", "exception")
            result["startup_failure"] = {
                "startup_stage": stage
                if isinstance(stage, str) and stage in _STARTUP_STAGES
                else "unknown",
                "error_kind": kind
                if isinstance(kind, str) and kind in _STARTUP_ERROR_KINDS
                else "exception",
            }
            if stage == "owned_identity" and kind == "timeout":
                for name in ("owned_row_present", "owned_bundle_present"):
                    value = getattr(backend, name, None)
                    result["startup_failure"][name] = (
                        value if type(value) is bool else None
                    )
                count = getattr(backend, "matched_owned_tone_count", None)
                result["startup_failure"]["matched_owned_tone_count"] = (
                    count if type(count) is int and 0 <= count <= 2 else None
                )
        else:
            if stage == "policy_apply":
                kind = getattr(backend, "policy_error_kind", None)
                error_kind = (
                    kind
                    if type(kind) is str and kind in _POLICY_ERROR_KINDS
                    else "exception"
                )
            result["qualification_failure"] = {
                "stage": stage if stage in _POSTSTART_STAGES else "unknown",
                "error_kind": error_kind,
            }
            if stage == "policy_apply" and error_kind == "readback":
                metadata = getattr(backend, "policy_readback_mismatches", None)
                if metadata is not None:
                    result["qualification_failure"]["readback_mismatches"] = (
                        _readback_labels(metadata)
                    )
    finally:
        try:
            clean = backend.close()
        except Exception:
            clean = False
        if type(backend) is HostToneProbe and hasattr(backend, "capture"):
            try:
                result["capture_windows"] = backend.capture_diagnostics()
            except Exception:
                result.update(
                    qualified=False,
                    synthetic_verified=False,
                    state="unavailable",
                    reason="capture diagnostics unavailable",
                )
        if clean is not True:
            result.update(
                qualified=False,
                synthetic_verified=False,
                state="unavailable",
                reason="resource cleanup unproven",
            )
    return result


class HostToneProbe:
    """One disposable mic-clocked aggregate; no topology refresh fallback.

    The invoking recorder must have a real HAL-attributed bundle identity. A bare
    interpreter without that identity returns unavailable, never guesses one.
    The live feasibility run requires an otherwise idle audio environment.
    """

    def __init__(self, args, scratch, progress):
        self.args, self.scratch, self.progress = args, scratch, progress
        self.handle = self.stream = None
        self.children = []
        self.apps = []
        self.api = None
        self.original = None
        self.self_stream = None
        self.startup_stage = "dependencies"
        self.startup_error_kind = "exception"
        self.owned_row_present = None
        self.owned_bundle_present = None
        self.matched_owned_tone_count = None

    def start(self):
        import numpy as np
        import sounddevice as sd

        from scarecrow.audio_tap import create_mic_tap_aggregate
        from scarecrow.tap_routing_binding import (
            CATapRoutingBinding,
            LazyCoreAudioTapAPI,
            strict_process_observations,
        )

        self.startup_stage = "support"
        self.api = LazyCoreAudioTapAPI()
        if not self.api.supports_bundle_routing():
            raise RuntimeError("macOS 26 required")
        self.startup_stage = "synthetic_apps"
        self.progress("Building two disposable generated-tone apps")
        source = self.scratch / "Tone.swift"
        source.write_text(TONE_SWIFT)
        suffix = self.scratch.name.replace("-", "")
        for index, frequency in enumerate(FREQUENCIES[:2]):
            bundle_id = f"com.zerodelta.scarecrow.qualify.{suffix}.tone{index}"
            app = self.scratch / f"Tone{index}.app" / "Contents"
            binary = app / "MacOS" / "Tone"
            binary.parent.mkdir(parents=True)
            (app / "Info.plist").write_bytes(
                plistlib.dumps(
                    {
                        "CFBundleIdentifier": bundle_id,
                        "CFBundleExecutable": "Tone",
                        "CFBundlePackageType": "APPL",
                        "LSBackgroundOnly": True,
                    }
                )
            )
            subprocess.run(
                ["xcrun", "swiftc", str(source), "-o", str(binary)],
                check=True,
                timeout=90,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self.apps.append((binary, frequency, bundle_id))
            self.children.append(
                subprocess.Popen(
                    [str(binary), str(frequency)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            )
        # Open the sole capture graph before playback. This is the attended TCC
        # boundary. The same tap/aggregate remain alive across every policy edit.
        self.progress(
            "Opening generated-tone capture; system audio permission may be requested"
        )
        self.startup_stage = "aggregate_constructor"
        self.handle = create_mic_tap_aggregate(self.args.mic_uid)
        if self.handle is None:
            self.startup_error_kind = "returned_none"
            raise RuntimeError("aggregate unavailable")
        from scarecrow.audio_tap import existing_tap_binding

        self.startup_stage = "binding_read_description"
        self.binding = existing_tap_binding(self.handle)
        self.adapter = CATapRoutingBinding(self.api)
        self.original = self.api.read_description(self.handle.tap_id)
        from scripts.app_audio_recorder_host import CaptureWindow

        self.capture = CaptureWindow(
            self.handle.sample_rate,
            self.handle.mic_channels + self.handle.tap_channels,
            self.handle.mic_channels,
        )
        self.startup_stage = "input_stream"
        self.stream = sd.InputStream(
            device=self.handle.device_index,
            samplerate=self.handle.sample_rate,
            channels=self.handle.mic_channels + self.handle.tap_channels,
            dtype="float32",
            callback=self.capture.input,
        )
        self.stream.start()
        phase = [0]

        def own_tone(out, frames, _time, status):
            entered = self.capture.begin_output()
            try:
                indices = np.arange(frames) + phase[0]
                out[:] = (0.08 * np.sin(2 * np.pi * FREQUENCIES[2] * indices / RATE))[
                    :, None
                ]
                phase[0] += frames
            finally:
                self.capture.end_output(status, entered)

        self.startup_stage = "own_output"
        self.self_stream = sd.OutputStream(
            samplerate=RATE, channels=2, callback=own_tone, dtype="float32"
        )
        self.self_stream.start()
        self.startup_stage = "owned_identity"
        deadline = time.monotonic() + 10
        required = {app[2] for app in self.apps}
        while time.monotonic() < deadline:
            rows = strict_process_observations()
            observed = {row.bundle_id for row in rows}
            own_pid = os.getpid()
            own = {
                row.bundle_id for row in rows if row.pid == own_pid and row.bundle_id
            }
            # Bounded diagnostics from this same observation; no extra query and
            # no raw identity survives in the failure envelope.
            self.owned_row_present = any(row.pid == own_pid for row in rows)
            self.owned_bundle_present = bool(own)
            self.matched_owned_tone_count = len(required & observed)
            if required <= observed and len(own) == 1:
                self.own_ids = own
                return
            time.sleep(0.2)
        self.startup_error_kind = "timeout"
        raise RuntimeError("exact synthetic identities unavailable")

    def identity(self):
        uuid = str(self.api.read_description(self.handle.tap_id).UUID())
        members = self.api.aggregate_tap_uuids(self.handle.aggregate_id)
        composition = self.api.aggregate_composition(self.handle.aggregate_id)
        if (
            members != (self.handle.tap_uuid,)
            or uuid != self.handle.tap_uuid
            or composition.get("uid") != self.handle.aggregate_uid
            or composition.get("master") != self.handle.mic_uid
        ):
            raise RuntimeError("owned tap/aggregate identity changed")
        return self.handle.tap_id, uuid, self.handle.aggregate_id

    def apply(self, mode):
        self.policy_error_kind = "unknown"
        self.policy_readback_mismatches = None
        from scarecrow.routing_activation import BindingReceipt
        from scarecrow.tap_routing_binding import RoutingBindingUnavailableError

        try:
            self.progress(f"Applying {mode} on the existing owned tap")
            bundles = (
                ()
                if mode == "all"
                else (self.apps[0][2],)
                if mode == "include"
                else tuple(sorted(self.own_ids | {self.apps[0][2]}))
            )
            desired = SimpleNamespace(
                bundle_ids=bundles,
                exclusive=mode != "include",
                preferences_revision=1,
                inventory_revision=1,
                inventory_generation=1,
                operation_generation=1,
            )
            expected = BindingReceipt(
                self.args.candidate,
                *self.identity(),
                1,
                1,
                1,
                1,
                True,
                operation_id=f"qualification-{mode}",
                operation_generation=1,
            )
            self.adapter.verify_production(
                self.binding, desired, lambda: True, expected=expected
            )
        except RoutingBindingUnavailableError as exc:
            if len(exc.args) == 1 and type(exc.args[0]) is str:
                self.policy_error_kind = _POLICY_ERROR_REASONS.get(
                    exc.args[0], "unknown"
                )
            if self.policy_error_kind == "readback":
                metadata = getattr(exc, "readback_mismatches", None)
                if metadata is not None:
                    self.policy_readback_mismatches = _readback_labels(metadata)
            raise

    def restart_selected(self):
        child = self.children[0]
        child.terminate()
        child.wait(timeout=5)
        binary, frequency, _identity = self.apps[0]
        self.children[0] = subprocess.Popen(
            [str(binary), str(frequency)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def observe(self):
        data, dropped = self.capture.collect()
        return data, int(self.handle.sample_rate), dropped

    def capture_diagnostics(self):
        """Fixed startup/transition versus measured loss flags, without PCM."""
        return self.capture.diagnostics()

    def close(self):
        clean = True
        for stream in (self.self_stream, self.stream):
            if stream is not None:
                for action in (stream.stop, stream.close):
                    try:
                        action()
                    except Exception:
                        clean = False
        for child in self.children:
            try:
                if child.poll() is None:
                    child.terminate()
                child.wait(timeout=5)
            except Exception:
                clean = False
                try:
                    child.kill()
                    child.wait(timeout=5)
                except Exception:
                    clean = False
        if self.handle is not None:
            if self.original is not None:
                try:
                    self.api.set_description(self.handle.tap_id, self.original)
                except Exception:
                    clean = False
            try:
                from scarecrow.audio_tap import destroy_mic_tap_aggregate

                destroy_mic_tap_aggregate(self.handle)
            except Exception:
                clean = False
        return clean


def main(argv=None, *, backend_factory=None, out=None, err=None):
    """Run only with explicit attendance; injected CLI tests never qualify live."""
    out, err = out or sys.stdout, err or sys.stderr
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", required=True, help="Exact candidate commit SHA")
    parser.add_argument("--owner-attended", action="store_true")
    parser.add_argument("--mic-uid", default="BuiltInMicrophoneDevice")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scratch-root", type=Path, required=True)
    args = parser.parse_args(argv)
    if (
        len(args.candidate) != 40
        or any(c not in "0123456789abcdef" for c in args.candidate)
        or not args.scratch_root.is_dir()
    ):
        parser.error("candidate must be a commit SHA and scratch-root must exist")
    if not args.owner_attended:
        parser.error("--owner-attended is required; no host actions were taken")
    # Exclusive creation prevents overwrite or a collision after a long probe.
    try:
        target = args.output.open("x", encoding="utf-8")
    except OSError:
        print("Output unavailable or already exists; no host actions taken", file=err)
        return 2

    def progress(text):
        print(text, file=err, flush=True)

    success = False
    try:
        with (
            target,
            tempfile.TemporaryDirectory(
                prefix="app-audio-", dir=args.scratch_root
            ) as scratch,
        ):
            if backend_factory is None:
                from app_audio_recorder_host import run_bundle_qualifier

                result = run_bundle_qualifier(args, ROOT, Path(scratch), progress)
            else:
                result = qualify(
                    backend_factory(args, Path(scratch), progress),
                    candidate=args.candidate,
                    progress=progress,
                )
            json.dump(result, target, sort_keys=True)
            target.write("\n")
            target.flush()
            os.fsync(target.fileno())
            success = True
        print(result["state"], file=out, flush=True)
        return 0 if result["qualified"] or result["synthetic_verified"] else 1
    finally:
        if not success:
            args.output.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main())
