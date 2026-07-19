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

### Conclusion
The AEC3 engine cancels the real echo given **clock-unified** input. The remaining risk is delivering that unification live via a **mic + process-tap CoreAudio aggregate** (`kAudioSubTapDriftCompensationKey`) — a topology with no published precedent (Stage C step 2). Bluetooth output remains out of scope (its latency is invisible below the HAL); the transcript filter stays as the floor there.

**Next:** Stage C step 2 — build and validate the mic+tap aggregate, then confirm the offline 96-100% reproduces live.

---

## Tooling (throwaway spike; `benchmarks/aec_spike/`)
- `vpio_capture_spike.py` — VPIO dual-stream capture harness.
- `measure.py` — ducking (K-1) and bleed (K-3) measurement runners.
- `archive_quality.py` — VPIO archive-quality A/B (`session` guided capture + WER/embedding compare).
- `aec3_ceiling.py` — offline AEC3 ceiling test + `--diagnose` (drift sweep).

Dependencies (`pyobjc-framework-AVFoundation`, `livekit`) are spike-only via `uv run --with`, not added to `pyproject.toml`.
