# Synthetic AEC fixture corpus

This checked-in corpus is synthetic and contains no recordings of people,
calls, meetings, or other private activity. It is suitable for hermetic
loader and gate-plumbing tests only. It is not a real-world AEC efficacy
baseline and must not be used to claim production accuracy.

## Contents

| File | Label | Construction |
|---|---|---|
| `synthetic-silence-steady.wav` | `EXPECTED_SILENCE` | deterministic 180/360 Hz low-level tones, 60 seconds |
| `synthetic-silence-pulsed.wav` | `EXPECTED_SILENCE` | deterministic 440 Hz tone pulses with digital silence, 60 seconds |
| `synthetic-speech-neutral.wav` | `EXPECTED_SPEECH` | neutral sentence synthesized offline with the local `speech-tts` tool |

All files are mono, 16-bit PCM at 16 kHz. The exact generation and provenance
are recorded in `../audio-provenance.json`. The two silence files are made by
`generate_synthetic_corpus.py`; the speech file is intentionally generated
outside the project environment because the TTS model is a local operator
dependency.

## Validity rule

A hermetic fixture check is valid when all three files exist, resolve through
the same `load_labeled_clips` and `check_corpus_schema` functions used by the
diagnostic, and have both labels represented. Running the optional daemon
diagnostic against these files can exercise plumbing, but its output is not a
certification or efficacy result.

The prior real-capture baseline and its numeric measurements have been
retired. Any future production-quality AEC measurement requires a separately
approved, privacy-reviewed corpus and must not be inferred from this fixture.

## Regenerating

```text
/Users/dave/.venvs/speech/bin/python \
  scripts/fixtures/aec-corpus/generate_synthetic_corpus.py
```

The speech fixture was generated with a neutral, explicit `speech-tts`
sentence. Do not substitute user audio or transcript text when refreshing it.
