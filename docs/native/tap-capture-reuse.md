# Reusing `companion/Sources/TapCapture.m` for real capture

Read this before writing macOS system-audio capture. The short version: the
**device setup is reusable and is genuinely the hard part**; the **capture is
not written at all**; and the spike already measured a failure mode that
decides how any capture path must report health.

Assessed 2026-08-22 against `companion/Sources/TapCapture.m` (98 lines) and
`.logs/native-mvp/tcc_spike_result.json`.

## What is already solved, and worth lifting

The macOS 14.2+ Process Tap dance, which is fiddly and under-documented:

1. `CATapDescription initStereoGlobalTapButExcludeProcesses:@[]` — a global
   system-audio tap with an empty exclusion list.
2. `AudioHardwareCreateProcessTap` → tap object id.
3. A **private** aggregate device wrapping that tap:
   `kAudioAggregateDeviceIsPrivateKey: @YES`, with the tap in
   `kAudioAggregateDeviceTapListKey` and
   `kAudioSubTapDriftCompensationKey: @YES`. UID and name are uniquified with
   a UUID, so concurrent or crashed-and-restarted instances do not collide on
   a device name.
4. `ReadInputFormat` — `kAudioDevicePropertyStreamFormat` on
   `kAudioDevicePropertyScopeInput` of the **aggregate**, not the tap.
5. Teardown order: `AudioDeviceStop` → `AudioDeviceDestroyIOProcID` →
   `AudioHardwareDestroyAggregateDevice` → `AudioHardwareDestroyProcessTap`,
   with each creation step unwound on the error path.

Drift compensation and the private-aggregate indirection are the two details
most likely to be missed when writing this from scratch.

## What is NOT there

**The IOProc throws the audio away.** `CollectTapFrames` accumulates
`sumSquares` and `samples` to compute an RMS and copies out **zero samples**.
There is no ring buffer, no delivery, no backpressure, no timestamping. So
"the hard part may already be written" is half true: the device is opened
correctly and nothing is captured. Everything scarecrow needs downstream of
the IOProc has to be built.

**It is one-shot and bounded.** `[NSThread sleepForTimeInterval:MAX(0.05,
MIN(seconds, 2.0))]` runs inline, capped at 2 seconds, on the calling thread.
Scarecrow is always-recording; this is a probe shape, not a capture shape.

**Real-time constraints are currently satisfied only by accident.** The IOProc
is a real-time callback: no allocation, no locks, no logging, no Obj-C message
sends. It does none of those today because it only sums floats. The moment
delivery is added it must be a lock-free ring buffer (single-producer,
single-consumer) with the drain on another thread. Nothing in the file
documents or enforces this, and the failure is a dropout under load rather
than an error.

## The finding that governs any capture path

Three distinct conditions currently collapse into one signal — zero frames,
RMS 0.0, `OSStatus` 0:

| condition | `tap_api_status` | frames | rms |
| --- | --- | --- | --- |
| TCC denied the tap | **0** | non-zero | **0.0** |
| stream format is neither float32 nor int16 | 0 | **0** | 0.0 |
| the system is genuinely silent | 0 | non-zero | 0.0 |

**A denied Process Tap returns success.** Spike case C10 (`pass: true`, a
deliberate control) records `tap_api_status: 0` with `tap: "silent"` — the API
reports no error and delivers silence. `TapCapture.h`'s claim that 0 means
"the capture pipeline completed" is true and useless: the pipeline completes
whether or not the user consented.

**An unsupported format is reported as silence.** `CollectTapFrames` handles
float32 and signed-int16 and has no `else`. Any other format leaves `samples`
at 0, so RMS is 0 and the function still returns `noErr`. A format change
would read as "the room is quiet."

So: **never treat `OSStatus == 0` as evidence that capture works.** The spike's
own health check is right to gate on non-silent frames, and any real capture
path must do the same — plus reject an unhandled format loudly instead of
letting it become silence. That is the same client-side obligation the session
contract states for the VAD gate: the layer below reports success and the
caller has to do the checking.

## Consent status — correcting a stale note

`TASKS.md` said the TCC lifecycle spike "has NEVER been run — no
`tcc_spike_result.json` exists — so mic and Process Tap consent remain
unanswered." Both halves are wrong. The artifact exists
(`.logs/native-mvp/tcc_spike_result.json`, 2026-08-21) and consent is
answered:

- **C1 / T-b — pass.** Microphone authorized.
- **C2 / T-b — pass.** Process Tap **granted**, `sysaudio_reason:
  non-silent-frames`, 186368 frames at rms 0.125.
- **C4 / T-c — pass.** Under launchd, mic non-silent *and* tap non-silent with
  no new prompt.
- **C7 / T-c — pass.** Same-Team-ID rebuild retains consent.

Two recorded failures are worth knowing before reusing a topology:

- **C4 / T-b — fail.** Under launchd in that topology the mic goes silent
  (`mic_rms: 0.0`) while the tap stays non-silent. Tap consent and mic consent
  do not travel together.
- **C3 / T-b — fail.** "Denial is truthfully reported and recovery is
  available" did not hold.

`verdict` is still `pending` and `winning_topology` is still `null`, but the
reason is narrow and already recorded correctly on the M2 entry: C5
(logout/login), C6 (restart) and C8 (reset/regrant) need a disruptive attended
session change — `await-human:m2-c5-c6-c8`. That is a much smaller gap than
"consent is unanswered", and T-c is the topology to build on.
