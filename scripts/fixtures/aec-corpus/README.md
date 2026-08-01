# AEC hallucination-efficacy fixture (Task A0.3)

Checked-in, byte-identical copy of 3 clips from the gitignored/ephemeral
`.logs/aec-corpus/` harvest (2026-07-31), so
`scripts/efficacy_hallucination_corpus.py` has a stable baseline anyone can
reproduce from a fresh clone, without depending on a local-only harvest
(plan doc B3/CR-3/CV-7). See that script's module docstring
(`FIXTURE_CORPUS_DIR`) for how this fixture is referenced in code.

Identity verified at commit time via `shasum -a 256` against the source
harvest — the fixture is provably the same audio, not a re-recording or
re-encode. The 44-byte empty near-only run
(`aec-corpus-20260731T164151.wav`, source session where the AEC never
started) is intentionally omitted, matching
`load_labeled_clips`'s zero-frame skip.

| File | Label | Duration |
|---|---|---|
| `aec-corpus-20260731T164023.wav` | `EXPECTED_SILENCE` | 62.18s ("podcast" clip — intermittent echo-residual bleed) |
| `aec-corpus-20260731T164309.wav` | `EXPECTED_SPEECH` | 54.01s |
| `aec-corpus-20260731T164411.wav` | `EXPECTED_SILENCE` | 61.35s ("continuous floor bleed" clip) |

## Validity rule

A run against this fixture is **valid** iff every `ClipResult`'s
`skipped_buffer_count` is 0 across all clips — i.e. `BufferResult.skipped`
never fires (the daemon never exhausted its Busy-retry budget on any
buffer; see that field's docstring in
`scripts/efficacy_hallucination_corpus.py`). A skip changes the decode
denominator, so a run with any skips is **not** a valid baseline
measurement — rerun rather than accepting a skip-affected count.

Two runs **reproduce** iff both are valid AND every per-clip
`(drained_buffer_count, hallucinated_buffer_count)` tuple matches between
runs. No tolerance band was needed in practice — see "Actual results"
below, both mode (a) and mode (b) reproduced byte-identical
`--verbose` output across two consecutive runs, zero skips both times. If a
future run ever shows valid-but-drifting counts (same zero skips, different
numbers), that drift must be investigated and reported, not silently
absorbed into a tolerance band.

## Recorded baseline (against THIS fixture)

Measured 2026-08-01 against a resident `local.speechd` daemon, model
`mlx-community/parakeet-tdt-1.1b`, `parakeet-mlx` 0.5.2 (both the harness's
`.venv` and the daemon's `~/.venvs/speech` report the same version). The
baseline is only reproducible relative to this model/version pair — a
different Parakeet model or version is expected to produce different
(though hopefully similarly-shaped) counts.

### Mode (a) — raw, ungated (`--corpus-dir scripts/fixtures/aec-corpus --verbose`)

Ran twice consecutively; outputs were **byte-identical**, 0 skipped buffers
both runs.

- Total near-silence (`EXPECTED_SILENCE`) drained buffers: **89** (46 + 43)
- Hallucination fragments: **66**
- Per-clip: `...164023.wav` 35/46 non-empty; `...164411.wav` 31/43 non-empty
  → **35/31** per-clip hallucination split
- `EXPECTED_SPEECH` clip: 3 drained buffers, 100% audio retained (speech
  preservation intact)

This matches the plan doc's evidence base (Section 2) **exactly**: raw
66/89, per-clip split 35/31.

### Mode (b) — VAD-gated, `VAD_LOW_FLOOR_STREAK` sweep (`--mode b --sweep`)

Ran twice consecutively; outputs were **byte-identical**, 0 skipped buffers
both runs.

| `VAD_LOW_FLOOR_STREAK` | Total hallucinated submissions | `...164023.wav` (intermittent) | `...164411.wav` (continuous bleed) |
|---|---|---|---|
| 1 | 66 | 35 | 31 |
| 2 | 44 | 14 | 30 |
| 3 | 34 | 4 | 30 |

Matches the plan doc's evidence base exactly: streak sweep 66→44→34,
intermittent-bleed clip 35→14→4 (streak works), continuous-bleed clip
31→30→30 (streak immune — the unsolved target Phase 1 addresses).

### Note on provenance — a discrepancy this run resolves

`overnight-log.md`'s ~09:45 entry (a prior, independent daemon rerun
against the *original* `.logs/aec-corpus/` harvest, not this fixture)
recorded the same 66/89 total but a **different** per-clip split (46+43
buffers, 32+34 non-empty). That run and this one used the same source
audio and the same total, but a different per-clip breakdown — greedy
decode is deterministic given identical input audio and model, so the
divergence is most likely due to a difference in how that run's replay
chunked/fed the corpus, not model nondeterminism. This fixture's own
numbers (recorded above) are the authoritative "against this fixture"
baseline going forward, since they come from two consecutive, byte-identical
runs of the actual harness against the actual committed fixture — treat the
overnight-log 32/34 figure as historical color, not a contradiction to
chase further under this task.

## Reproducing this baseline

```
.venv/bin/python scripts/efficacy_hallucination_corpus.py \
    --corpus-dir scripts/fixtures/aec-corpus --verbose        # mode (a)
.venv/bin/python scripts/efficacy_hallucination_corpus.py \
    --corpus-dir scripts/fixtures/aec-corpus --mode b --sweep # mode (b)
```

Requires the resident speech daemon (`local.speechd`) — opt-in, not part of
the hermetic test gate (see the script's module docstring). The hermetic
gate (`tests/test_efficacy_baseline_fixture.py`, wired into
`scripts/run_test_suite.sh`) only checks the fixture's presence/shape
(files exist, labels resolve, schema check passes) — it does not call the
daemon.
