# Testing Runbook

How to run and reason about Scarecrow's tests. The suite is **hermetic**. It drives
the real audio→transcript pipeline through synthetic PCM and fakes only the neural RPC
seam, so it validates the software (VAD, batching, capture hook, pause/resume, segment
rotation, transcript schema) with **zero hardware, in seconds**. Hardware failure modes
are covered separately by human-run scripts (see below).

## TL;DR

```bash
bash scripts/run_test_suite.sh                       # full gate -> "<N> passed (<N> files)"
.venv/bin/python scripts/run_pytest_file.py tests/test_aec_capture_lifecycle.py   # one file, while iterating
uv run ruff check scarecrow/ tests/                  # lint
```

## The gate

`bash scripts/run_test_suite.sh` is the authoritative suite. It discovers every
`tests/**/test_*.py` except those listed in `tests/suite_excludes.txt`, and runs **each
file in its own subprocess**, so PortAudio/MLX teardown in one file can't corrupt another.
It also restores the macOS Homebrew GLib loader fallback the app uses at startup.

- **Golden rule: never run `pytest` directly.** A bare `pytest` shares one process across
  files and will flake or abort on PortAudio/Metal teardown. Always go through the runner.
- **Expected tail:** `<N> passed (<N> files)`, where N is the discovered file count.
  `SCARECROW_TEST_LIST=1 bash scripts/run_test_suite.sh` prints that list and runs nothing.
- **Scheduling:** a sliding window keeps `SCARECROW_TEST_JOBS` files running. A freed slot
  starts the next file at once instead of waiting for the slowest file of a batch.
- **Knobs:**
  - `SCARECROW_TEST_JOBS=N`: cap concurrent files (default 8). E.g. `SCARECROW_TEST_JOBS=4 bash scripts/run_test_suite.sh`.
  - Per-file timeout is 240 s (`SCARECROW_TEST_FILE_TIMEOUT_SECONDS`). A file exceeding it is killed and reported as `TIMEOUT`.
  - `SCARECROW_TEST_TIMEOUT_SCALE=F`: multiplies every `tests.helpers.wait_until` deadline, for a loaded or slow host.
- **Adding a test file:** name it `tests/test_*.py` and it is in the gate. To keep a file out,
  add its path and a reason to `tests/suite_excludes.txt`. An exclude naming a missing file
  fails the run.
- **Failures are never retried.** A flaky file fails the gate. Fix the wait, don't rerun it.

### Shared helpers

- `tests.helpers.wait_until(predicate, timeout=2.0, interval=0.005, message=...)` polls
  until the predicate is truthy and returns its value, or raises `AssertionError` after the
  scaled deadline. `wait_until_async` is the event-loop form. Use them instead of a new
  `deadline = time.monotonic() + ...` loop.
- The `short_socket_dir` fixture (`tests/conftest.py`) gives a private 0700 directory whose
  socket paths fit macOS's 104-byte AF_UNIX limit. It prefers the run's scratch, then the
  per-user temp directory, then `/tmp`, so tests do not hardcode `/tmp`.

Iterate on a single file with the same runner the gate uses:

```bash
SCARECROW_TEST_FILES=tests/test_app_segment_rotation.py bash scripts/run_test_suite.sh
```

## Lint & dead-code (the pre-commit gates)

```bash
uv run ruff check scarecrow/ tests/
uv run ruff format --check scarecrow/ tests/
uv run vulture scarecrow/ vulture_whitelist.py --min-confidence=80 --ignore-names=inter_op_num_threads,intra_op_num_threads,log_severity_level
```

Fast checks (ruff + vulture) run in the pre-commit hook. The full suite runs pre-push.
Both hooks are headless. Screen-seizing verification (XCUITest, real-HID UI automation,
screen capture) runs only at a major milestone (a release, an owner-qualification install,
or a walkthrough), never per phase, commit, or push (README "Milestone verification", INV-12).

The `sensitive-content` pre-commit and pre-push hooks enforce the repository
content boundary. They reject recording/transcript/session/log fixture paths
and all unlisted audio/video. Synthetic fixture media must have an exact
SHA-256 and generator record in `scripts/fixtures/audio-provenance.json`.
JSON fixtures under `tests/fixtures` are listed there by path pattern
(`json_fixtures`, for example `tests/fixtures/bridge/*.json`) with their
synthetic origin instead of a hash, so regenerating golden frames needs no
manifest edit. An allowlisted file must still be a JSON object or array, must
not use a sensitive file-name word, and must not contain a sensitive-shaped key
(`session`, `recording`, `transcript`, `call`) other than the protocol
identifiers the manifest names in `allowed_sensitive_keys`. Adding a pattern, a
key or a file-name word is a deliberate manifest edit. A JSON file with an exact
`files` hash entry is still checked against that hash.
This is a path/provenance gate, not semantic speech or PII analysis. Use a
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
| `tests/test_functional_transcription.py` | 8 (+1 skipped) | Actual native audio→transcript pipeline via synthetic PCM and neural RPC; no physical capture or model accuracy claim |
| `tests/test_inv9_single_tap.py` | 4 | INV-9: no deleted standalone tap API or stream owner, native preparation before both input opens, and legacy stereo/new mono system archives remain resolvable, playable, compressible, and downmixable |

## The native hermetic harness — `tests/native_pipeline_harness.py`

The harness constructs actual native lifecycle, session, recorder/system writers,
AEC, batching, transcriber and VAD owners. Synthetic InputStreams, aggregate
handles, identity APM and content-keyed neural RPC replace only hardware/model
boundaries. Drive production start/poll/pause/stop and bounded lifecycle outcomes.
Never open real hardware or run a neural model in the standing suite. The former
Textual harness, snapshots and layout tests are retired. Filename-compatible
`test_app_*` and `test_audio_plane.py` suites now exercise native/shared owners.
Their retained safety assertions and runner registrations remain.

The public maintenance CLI version is in `pyproject.toml`; the Mac and iOS marketing versions are in the Xcode project.
`tests/test_tui_retirement.py` proves default CLI/help import no capture/model/session
setup, and exercises the actual maintenance launcher/profile with synthetic
executables. Textual is optional only for the standalone prototype:

```bash
uv run --with textual python scripts/live_caption_prototype.py
```

Installer behavioral tests execute a copied wrapper and fake builder/installer/open
commands in a temporary checkout. They retain an existing
`.build/native-ui-derived-data` sentinel across repeated and failed builds while
checking independent temporary candidate cleanup, signed build-stamp arguments,
installer skip-roots and canonical bundle-ID launch. No installed app or real
build cache is touched by those tests.

## Static source checks — `tests/python_source.py`

Tests that inspect Scarecrow source by path (decomposition budgets, slot and anchor guards,
Python/Swift parity strings) read it through `tests/python_source.py`, the Python counterpart
of `tests/mac_source.py`. A module is named by its path without `.py` and read whole, whether
it is one file or a package split from one. A class check covers the class plus the mixins
it inherits from its own module. A missing module raises instead of passing.

## Hardware / manual scripts (NOT in the gate)

Human-run on real hardware, they touch CoreAudio + mic TCC and never assert/fail, so they
are deliberately excluded from the pytest gate. Run with `.venv/bin/python scripts/<name>`.

| Script | Purpose |
|--------|---------|
| `scripts/hw_aggregate_events.py` | Real device-count-change via aggregate create/destroy — the faithful Bluetooth-switch simulation seam (triggers a PortAudio reinit) |
| `scripts/hw_mic_recovery_reliability.py` | Mic-recovery reliability harness (repeated runs, checks for regressions) |
| `scripts/repro_25_raw_mic_dies_on_aec_tier2_reinit.py` | Repro: raw mic silently killed by an AEC tier-2 rebuild reinit |
| `scripts/repro_dual_aggregate_restart_kills_sibling.py` | Repro: restarting one aggregate's stream kills the sibling aggregate's callbacks |
| `scripts/repro_portaudio_reinit_kills_streams.py` | Repro: a PortAudio reinit kills open streams |

Why these can't be hermetic: real CoreAudio + mic-permission (TCC) are required, and the
aggregate path mints a fresh device UUID that forces a process-wide PortAudio reinit: the
exact behavior the gate must stay clear of.

## Corpus harvest (owner hardware step) — unblocks the efficacy scripts

The AEC echo-cancellation **efficacy** analysis needs a labeled corpus of real post-AEC
audio, which only a hardware session can produce:

```bash
# AEC must be active (the default). Runs your normal --debug session with capture on:
SCARECROW_AEC_CAPTURE_CORPUS=true SCARECROW_DEBUG=1 open -b com.zerodelta.scarecrow.mac --env SCARECROW_AEC_CAPTURE_CORPUS=true --env SCARECROW_DEBUG=1
```

- Each post-AEC frame is written to `.logs/aec-corpus/aec-corpus-<timestamp>.wav`
  (16 kHz mono, 16-bit PCM). A `.wav.tmp` that never renamed to `.wav` marks an
  aborted/crashed session. Ignore it: the analysis globs `*.wav` only.
- Then **label** the clips (echo-present vs clean). That labeled corpus is the ground truth
  the efficacy scripts consume to measure how much AEC actually reduces the raw-mic echo
  propensity and to A/B VAD parameters.

## Troubleshooting

- **A file aborts on import (Metal/MLX):** run via the suite runner, not bare `pytest`.
  The runner isolates each file and avoids in-process Metal init in smoke tests.
- **`GLib`/WeasyPrint load error:** the runner sets `DYLD_FALLBACK_LIBRARY_PATH` to the
  Homebrew lib dir on macOS. Running a file outside the runner drops that fallback.
- **A functional test flakes on timing:** you're almost certainly waiting on a real timer.
  Drive the native production seam and wait on its bounded outcome, per the harness notes above.
