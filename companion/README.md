# Scarecrow Companion TCC spike

This is intentionally throwaway Phase 0 scaffolding. It does not start the
Python recorder or persist audio. It exists to measure TCC identity and
launchd attribution on the target Mac.

## Build and run

```bash
SIGN_IDENTITY=- scripts/tcc_spike/build.sh
open "companion/build/Scarecrow Companion.app"
"companion/build/Scarecrow Companion.app/Contents/MacOS/ScarecrowCompanion" --status-json
```

`ENTITLEMENT_VARIANT=no-audio-entitlement` selects the C9 ablation. A Developer
ID identity may be passed with `SIGN_IDENTITY`; no identity or Team ID is stored
in this repository.

## Launch topologies

- **T-a** is `launchagents/T-a.raw.plist.template`, a deliberately raw Python
  LaunchAgent negative control. Materialize it with explicit Python and stub
  paths using the harness, inspect it, then bootstrap the generated plist.
- **T-b** is the embedded `*.python.plist`. It declares
  `AssociatedBundleIdentifiers` and is registered by `SMAppService` from the
  foreground companion. At build time it receives a launcher that explicitly
  invokes this checkout's `.venv/bin/python` and `scripts/tcc_spike/capture_stub.py`.
  The build preflights both paths; rebuild on the target checkout if either
  changes. Its JSON health line and errors are retained at
  `/tmp/scarecrow-tcc-python-capture.log` for launchd diagnosis. For the harness's
  raw-`launchctl bootstrap` path, `launchagents/T-b.raw.plist.template` is the
  equivalent bare-Python-with-`AssociatedBundleIdentifiers` plist, rendered with
  explicit paths via `harness.py --render-t-b`.
- **T-c** is the embedded `*.helper.plist`, registered via `SMAppService`, and
  runs the signed nested `CaptureHelper.app` with stable bundle identifier
  `dev.zdelta.scarecrow.capture-helper`.

The companion reports microphone authorization directly. There is no public
preflight result for Core Audio Process Tap permission: the bridge creates a
private tap-only aggregate device, runs a bounded Core Audio input IOProc, and
calculates RMS from delivered frames before deterministic teardown. `sysaudio:
granted` requires those observed frames to be non-silent; no delivered frames
or silent playback is `unknown`. Creation success alone is never consent.

Both capture stubs emit the same health-line contract, including `tap_api_status`
(the native `CaptureHelper` reports the real Core Audio `OSStatus`; the Python
stub reports `0` on a created tap). The status is diagnostic only — as above, the
consent signal is non-silent frames, never the API status.

## Target-Mac limitation

An ad-hoc build proves compilation and harness mechanics only. TCC persistence
across rebuilds and launchd attribution require the target Mac, user interaction
with the privacy prompts, and a stable Developer ID identity. Do not interpret a
build or a zero-frame helper result as proof that either permission was granted.
