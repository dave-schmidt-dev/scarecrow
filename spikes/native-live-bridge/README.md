# Native live-bridge transport proof (disposable)

This is a synthetic M3 proof harness, separate from production Scarecrow code.
It reads `tests/fixtures/native/live_bridge_frames.jsonl` read-only and uses a
virtual clock. It does not open CoreAudio, a microphone, a network service, or
any daemon.

Run the proof:

```sh
python3 spikes/native-live-bridge/proof.py
```

Run focused tests:

```sh
python3 spikes/native-live-bridge/test_proof.py
```

The command emits `STATUS` lines for handshake, queue overflow/drop counts,
bridge loss/restart, slow-consumer pressure, and replay progress, followed by
one JSON `REPORT` line. The proof asserts that wire frames carry paired near
and far PCM, malformed/version/sequence/timestamp inputs are rejected, the
producer queue never exceeds its fixed capacity, restart creates a new epoch,
and virtual replay runs at exactly 2x source time.

## Alignment/discontinuity report

Measured synthetic evidence from the deterministic run:

| measurement | result |
| --- | ---: |
| fixture near/far pairs transported | 2 |
| producer capacity / induced drops | 64 / 6 |
| slow consumer maximum queue depth | 8 |
| induced bridge restarts / discontinuities | 1 / 1 |
| virtual replay speed | 2.000x |

The restart and queue-overflow statuses are the alignment boundaries: frames
are not paired across epochs, and dropped ranges are surfaced instead of being
silently padded. Real capture hardware evidence and a 60-second runtime
measurement are **not proven** by this environment.

This directory is intentionally disposable; no production module imports it.
