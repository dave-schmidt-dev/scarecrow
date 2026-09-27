# Testing Runbook

How to run and reason about Scarecrow's tests. The suite is **hermetic** — it drives
the real audio→transcript pipeline through synthetic PCM and fakes only the neural RPC
seam, so it validates the software (VAD, batching, capture hook, pause/resume, segment
rotation, transcript schema) with **zero hardware, in seconds**. Hardware failure modes
are covered separately by human-run scripts (see below).

## TL;DR

```bash
bash scripts/run_test_suite.sh                       # full gate -> "80 passed (80 files)"
.venv/bin/python scripts/run_pytest_file.py tests/test_aec_capture_lifecycle.py   # one file, while iterating
uv run ruff check scarecrow/ tests/                  # lint
```

## The gate

`bash scripts/run_test_suite.sh` is the authoritative suite. It runs every file in the
`TEST_FILES` array, **each in its own subprocess**, so PortAudio/MLX teardown in one file
can't corrupt another, and it restores the macOS Homebrew GLib loader fallback the app
uses at startup.

- **Golden rule: never run `pytest` directly.** A bare `pytest` shares one process across
  files and will flake or abort on PortAudio/Metal teardown. Always go through the runner.
- **Expected tail:** `80 passed (80 files)`.
- **Knobs:**
  - `SCARECROW_TEST_JOBS=N` — cap concurrent files (default 8). E.g. `SCARECROW_TEST_JOBS=4 bash scripts/run_test_suite.sh`.
  - Per-file timeout is 120 s; a file exceeding it is killed and reported as `TIMEOUT`.
- **Adding a test file:** it is not in the gate until its path is added to the `TEST_FILES=(...)`
  array in `scripts/run_test_suite.sh` — wire it in the same change (verify by the file-count delta).

Iterate on a single file with the same runner the gate uses:

```bash
.venv/bin/python scripts/run_pytest_file.py tests/test_app_segment_rotation.py
```

## Lint & dead-code (the pre-commit gates)

```bash
uv run ruff check scarecrow/ tests/
uv run ruff format --check scarecrow/ tests/
uv run vulture scarecrow/ vulture_whitelist.py --min-confidence=80 --ignore-names=inter_op_num_threads,intra_op_num_threads,log_severity_level
```

Fast checks (ruff + vulture) run in the pre-commit hook; the full suite runs pre-push.

The `sensitive-content` pre-commit and pre-push hooks enforce the repository
content boundary. They reject recording/transcript/session/log fixture paths
and all unlisted audio/video. Synthetic fixture media must have an exact
SHA-256 and generator record in `scripts/fixtures/audio-provenance.json`.
This is a path/provenance gate, not semantic speech or PII analysis; use a
dedicated secret scanner and human review for text content.

## Hermetic test inventory (in the gate)

Representative files added or reshaped by the testing-harness plan. Counts are from a
clean run.

| File | Passes | What it proves |
|------|:------:|----------------|
| `tests/test_config.py` | 41 | Runtime environment overrides and validation for `Config` fields |
| `tests/test_aec_capture_*.py` | 40 | Post-AEC capture hook: writer on its own `aec-corpus-writer` thread, true no-op when the flag is off, durable `.wav.tmp`→`.wav` rename-on-clean-close (a crash leaves an orphaned `.tmp` the corpus glob never matches), queue-overflow drops the **oldest** frame with a rate-limited WARNING, a write failure disables **only** the hook and AEC keeps running (INV-6) |
| `tests/test_app_pause_resume.py` | 1 | Pause **mid-utterance** force-flushes both panes; resume still transcribes both — exactly 2 events per source, no loss/duplication |
| `tests/test_app_segment_rotation.py` | 1 | Segment rotation resolves deterministically, transcript spans the boundary with no loss/duplication, and **zero real `sd.InputStream`** is constructed (including the rotation-rebuilt recorder) |
| `tests/test_speech_stack_smoke.py` | 3 | `speech_stack.stt` API drift — import + signature param names, no model load |
| `tests/test_functional_transcription.py` | 8 (+1 skipped) | Real audio→transcript pipeline via synthetic PCM. The 1 skip is the word-error-rate check, which needs the live STT daemon and skips cleanly when it isn't reachable (keeps the gate hermetic) |
| `tests/test_inv9_single_tap.py` | 4 | INV-9: no deleted standalone tap API or stream owner, one startup aggregate creation site, and legacy stereo/new mono system archives remain resolvable, playable, compressible, and downmixable |

## The hermetic harness — `tests/functional_harness.py`

Not a test file (no `test_` prefix, so pytest doesn't collect it) — it's the shared
substrate the functional tests import: `_functional_app`, mic/sys burst injectors, the
STT fake, real-recorder/sys-capture factories, and bounded poll helpers (no wall-clock
sleeps). It has **zero import-time CoreAudio**.

Two details matter when writing new functional tests:

- The recorder factory stubs `.start`, `.stop`, **and** `.restart_stream`. The last one is
  load-critical: under segment-rotation thread contention a stray `_tick()` calls
  `restart_stream()`, which — left unstubbed — opens a real, never-torn-down `sd.InputStream`
  and eventually SIGSEGVs.
- `AudioRecorder` is patched at **both** import sites — `scarecrow.app` (the initial recorder)
  and `scarecrow.capture` (the one segment rotation rebuilds via `build_recorders_for_segment`).
  Patching only the app site would leave a rotated-in recorder real.

Drive time-based flows (rotation, VAD polls) explicitly — call the production entry point
(`_check_segment_boundary()`, `_on_vad_poll()`) and resolve async chains through a bounded
`await pilot.pause(delay=...)` loop. Never `asyncio.sleep` or `future.result()` in a test.

## Static source checks — `tests/python_source.py`

Tests that inspect Scarecrow source by path (decomposition budgets, slot and anchor guards,
Python/Swift parity strings) read it through `tests/python_source.py`, the Python counterpart
of `tests/mac_source.py`. A module is named by its path without `.py` and read whole, whether
it is one file or a package split from one; a class check covers the class plus the mixins
it inherits from its own module. A missing module raises instead of passing.

## Hardware / manual scripts (NOT in the gate)

Human-run, on real hardware; they touch CoreAudio + mic TCC and never assert/fail, so they
are deliberately excluded from the pytest gate. Run with `.venv/bin/python scripts/<name>`.

| Script | Purpose |
|--------|---------|
| `scripts/hw_aggregate_events.py` | Real device-count-change via aggregate create/destroy — the faithful Bluetooth-switch simulation seam (triggers a PortAudio reinit) |
| `scripts/hw_mic_recovery_reliability.py` | Mic-recovery reliability harness (repeated runs, checks for regressions) |
| `scripts/repro_25_raw_mic_dies_on_aec_tier2_reinit.py` | Repro: raw mic silently killed by an AEC tier-2 rebuild reinit |
| `scripts/repro_dual_aggregate_restart_kills_sibling.py` | Repro: restarting one aggregate's stream kills the sibling aggregate's callbacks |
| `scripts/repro_portaudio_reinit_kills_streams.py` | Repro: a PortAudio reinit kills open streams |

Why these can't be hermetic: real CoreAudio + mic-permission (TCC) are required, and the
aggregate path mints a fresh device UUID that forces a process-wide PortAudio reinit — the
exact behavior the gate must stay clear of.

## Corpus harvest (owner hardware step) — unblocks the efficacy scripts

The AEC echo-cancellation **efficacy** analysis needs a labeled corpus of real post-AEC
audio, which only a hardware session can produce:

```bash
# AEC must be active (the default). Runs your normal --debug session with capture on:
SCARECROW_AEC_CAPTURE_CORPUS=true .venv/bin/python -m scarecrow --debug
```

- Each post-AEC frame is written to `.logs/aec-corpus/aec-corpus-<timestamp>.wav`
  (16 kHz mono, 16-bit PCM). A `.wav.tmp` that never renamed to `.wav` marks an
  aborted/crashed session — ignore it; the analysis globs `*.wav` only.
- Then **label** the clips (echo-present vs clean). That labeled corpus is the ground truth
  the efficacy scripts consume to measure how much AEC actually reduces the raw-mic echo
  propensity and to A/B VAD parameters.

## Troubleshooting

- **A file aborts on import (Metal/MLX):** run via the suite runner, not bare `pytest` —
  the runner isolates each file and avoids in-process Metal init in smoke tests.
- **`GLib`/WeasyPrint load error:** the runner sets `DYLD_FALLBACK_LIBRARY_PATH` to the
  Homebrew lib dir on macOS; running a file outside the runner drops that fallback.
- **A functional test flakes on timing:** you're almost certainly waiting on a real timer —
  drive the seam directly and poll with `pilot.pause`, per the harness notes above.
