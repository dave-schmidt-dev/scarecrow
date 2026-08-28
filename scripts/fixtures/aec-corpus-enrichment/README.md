# Synthetic AEC enrichment corpus

This is a deterministic, synthetic enrichment set. It is derived only from
the three synthetic base files in `../aec-corpus`; it contains no hardware
recordings or personal content. It tests loader, framing, and gate plumbing.
It does not establish real-world efficacy, threshold quality, or certification
readiness.

| File | Label | Source and transform |
|---|---|---|
| `synthetic-enrichment-silence-steady-gain.wav` | `EXPECTED_SILENCE` | steady synthetic tone, gain x1.2 |
| `synthetic-enrichment-silence-pulsed-segment.wav` | `EXPECTED_SILENCE` | pulsed synthetic tone, seconds [10,40), gain x0.6 |
| `synthetic-enrichment-speech-quiet.wav` | `EXPECTED_SPEECH` | synthetic TTS sentence, gain x0.15 |
| `synthetic-enrichment-speech-segment.wav` | `EXPECTED_SPEECH` | synthetic TTS sentence, seconds [2,7) |
| `synthetic-enrichment-speech-quieter.wav` | `EXPECTED_SPEECH` | synthetic TTS sentence, gain x0.10 |

The generator is idempotent and reads only the new synthetic base paths:

```text
/Users/dave/.venvs/speech/bin/python \
  scripts/fixtures/aec-corpus-enrichment/generate_clips.py
```

See `../audio-provenance.json` for machine-readable source and transform
records. Previous hardware-derived measurements and claims are retired; no
replacement efficacy numbers are asserted here.
