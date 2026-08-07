# Signal-Level AEC Spike — Results

**Date:** 2026-07-19  **Plan:** `signal-level-aec-2026-07-19.md`  **Status:** Phase 1 spike complete; decision made (Stage C); Stage C step 1 (offline ceiling) complete.

Goal: kill speaker→mic echo bleed **at the signal level** so the mic STT stream never contains speaker output, replacing the transcript-level `EchoFilter` whose three leak paths are structurally unfixable. Two candidate approaches were spiked with binary kill criteria. This file records metrics only — no transcript text or session content (CR-1).

Fixtures are referenced anonymously (A/B/C); all are the owner's own recordings, processed locally, never committed. All evidence WAVs are gitignored.

---

## Approach 1 — Apple VPIO (voice-processing I/O): REJECTED

`AVAudioEngine.inputNode.setVoiceProcessingEnabled` — the OS voice stack (AEC + AGC + noise suppression), repurposed as a capture preprocessor. Kill criteria K-1 (ducking), K-2 (raw coexistence), K-3 (bleed).

### K-2 — Archive quality: PASS (with a caveat that became moot)
VPIO processes the shared mic **globally** — a concurrent raw sounddevice stream on the same device was attenuated ~31 dB, so a pristine *separate* raw archive cannot coexist (original A-2 assumption fails). However, the owner does not require separately-stored raw mic audio, so the real question became: does VPIO's processing degrade the archive's usefulness? Measured by having the owner read a fixed passage twice (VPIO off vs on):

| Metric | VPIO off | VPIO on | Result |
|---|---|---|---|
| Transcription WER | 5.10% | 2.04% | Improved (noise suppression) |
| Speaker-embedding cosine (off↔on) | — | 0.9433 | Same-speaker; preserved |
| Voiceprint-library match cosine | 0.8463 | 0.8432 | Unchanged |

VPIO's processing does **not** degrade transcription or speaker diarization. **K-2: PASS.**

### K-1 — Ducking: FAIL
VPIO ducks all other output while active. At the least-aggressive setting (`duckingLevel = .min`, `enableAdvancedDucking = false`), the ducking was still audible in owner listen-back: enabling VPIO forced a manual volume increase; disabling it forced a decrease — two corrections per session. The ducking is device-global and cannot be disabled (`.min` is the API floor). For a record-while-you-listen application this is a recurring, unavoidable UX cost. **K-1: FAIL.**

### K-3 — Bleed cancellation: PARTIAL
Two independent measurements of far-end speech leaking into the VPIO-processed mic (nobody speaking near-end; count of transcribable chunks):

| Test | Raw (no VPIO) | VPIO on | Reduction |
|---|---|---|---|
| Controlled synthesized far-end (no matched control) | — | 16 / 49 chunks (33% leaked) | — |
| Live far-end, matched windows | 24 / 24 | 6 / 24 chunks | ~75% |

Convergent: VPIO removes ~70-75% of bleed but leaves **~25-33% residual** transcribable speech — failing the strict "zero mic-column transcripts" bar. The residual would still require a transcript-level filter. **K-3: PARTIAL.**

### Decision (owner, kill-criteria gate)
VPIO's benefits are on the archive side; its costs (ducking, incomplete cancellation) are on the live-listening side, both inherent to it being a device-global voice mode. **VPIO rejected** in favor of Stage C (software AEC), which cancels echo on captured audio without ducking the user's output.

---

## Approach 2 — Stage C: software AEC3 (livekit) — VIABLE (engine validated)

Offline **ceiling test** (`aec3_ceiling.py`): align a real session's mic + system tracks, run AEC3 (`livekit` `AudioProcessingModule`, far-end = system track), count residual bleed lines vs raw. Establishes AEC3's quality ceiling before building live capture plumbing.

- **Engine works standalone.** `livekit` (arm64 wheel) exposes AEC3 with no server/room needed. Synthetic pure-tone echo → **67.6 dB** cancellation. (Footgun: frames must be exactly 10 ms or the FFI aborts the process — guarded.)

### Ceiling results — and the drift discovery
| Fixture | Raw bleed | AEC3 (naive align) | AEC3 (drift-corrected) |
|---|---|---|---|
| A (quiet mic) | 24 | 0 (100%) | — (already 0) |
| B (benchmark) | 50 | 36 (28% — **FAIL**) | **2 (96%)** @ −1480 ppm |
| C (conversation) | 50 | 40 (20% — **FAIL**) | **0 (100%)** @ −1420 ppm |

Fixture A's 100% was a quiet-mic artifact (near-threshold bleed). On realistic audio, naive AEC3 removed only 20-28% — an apparent FAIL. Diagnosis (`--diagnose`: time-resolved ERLE + drift-ppm sweep) showed the cause: a **systematic ~−1020 ppm clock-rate mismatch** between the mic path (PortAudio) and the system-tap path (CoreAudio) — near-identical on two unrelated fixtures, so architectural, not noise. Clock drift resets AEC3's adaptive filter. Correcting the drift recovers **96-100%** bleed elimination.

Three independent signals converge on the same conclusion: the lag estimator (~−1020 ppm), a blind ERLE sweep (best −1420/−1480 ppm), and bleed-count collapse (96-100%). **Verdict: DRIFT-LIMITED, not fundamental.**

### Step 1 conclusion
The AEC3 engine cancels the real echo given **clock-unified** input. The remaining risk was delivering that unification live via a **mic + process-tap CoreAudio aggregate** (`kAudioSubTapDriftCompensationKey`) — a topology with no published precedent. Bluetooth output remains out of scope (its latency is invisible below the HAL); the transcript filter stays as the floor there.

## Approach 2 — Stage C, Step 2: mic+tap aggregate — VALIDATED (clock unified live)

The clock-unification bet: put the built-in mic (near-end) and the system-audio Process Tap (far-end) into **one** private CoreAudio aggregate, mic as clock master (`kAudioAggregateDeviceMainSubDeviceKey`) + tap drift-compensated (`kAudioSubTapDriftCompensationKey`), so a single `sounddevice` stream delivers both **frame-locked** — removing the two-clock-domain drift structurally rather than by post-hoc correction. No published example of a mic-plus-process-tap-in-one-aggregate exists (`mic_tap_aggregate.py`).

### Phase A — topology (headless probe, no playback)
The novel aggregate **instantiates and delivers audio** (reproducible ×2): mic (`BuiltInMicrophoneDevice`, id 82) resolves as clock master; aggregate presents as **3 input channels @ 48 kHz** (ch0 = mic, ch1–2 = tap stereo); all per-channel RMS finite; clean teardown, zero leaked aggregate devices. The 3× rate-mismatch hazard that killed an *output*-sub-device aggregate did **not** recur with an *input* mic sub-device (true delivered rate 48 kHz).

### Phase B — live validation (far-end over built-in speakers @ 50% vol, 30 s captures)
| Metric | Result | Baseline |
|---|---|---|
| Residual clock drift | **87 ppm** | ~1020 ppm (independently-clocked paths, Step 1) — **~12× reduction** |
| Echo-bleed lines (raw → AEC3-cleaned) | **6 → 0 (100%)** | matches Step 1 offline ceiling (96–100%) |
| ERLE | **31.97 dB** | — |

The aggregate unifies the mic/tap clock live (87 ppm ≪ AEC3's ~1020 ppm failure threshold), and AEC3 on the clock-unified stream **eliminates the echo bleed entirely** — the offline ceiling reproduces in real capture. (Post-cancellation, ~5 cleaned-mic chunks still transcribe to non-matching text: Whisper hallucination on near-silence, a known downstream artifact addressed by VAD/energy-gating, not by AEC — the *echo* itself is gone.)

### Conclusion
**Stage C (software AEC3 via the mic+tap aggregate) is PROVEN end-to-end**: engine (Step 1) + topology (Step 2 Phase A) + live clock-unification & cancellation (Step 2 Phase B) all pass. The former Stage C Step 3 integration milestone is now closed by the unified-capture implementation; the live app uses the aggregate-backed AEC whenever the aggregate is available.

---

## Tooling (throwaway spike; `benchmarks/aec_spike/`)
- `vpio_capture_spike.py` — VPIO dual-stream capture harness.
- `measure.py` — ducking (K-1) and bleed (K-3) measurement runners.
- `archive_quality.py` — VPIO archive-quality A/B (`session` guided capture + WER/embedding compare).
- `aec3_ceiling.py` — offline AEC3 ceiling test + `--diagnose` (drift sweep).
- `mic_tap_aggregate.py` — mic+tap aggregate spike: `probe` (Phase A topology), `drift`/`aec` (Phase B live clock-drift + AEC3 bleed).

Dependencies (`pyobjc-framework-AVFoundation`, `livekit`) are spike-only via `uv run --with`, not added to `pyproject.toml`.
