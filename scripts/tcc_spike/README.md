# TCC Spike Harness

Throwaway Phase 0 proof for whether a signed companion can confer Microphone
and System Audio Recording consent to capture running under launchd. It does
not alter Scarecrow's production capture stack.

Run a harmless schema check:

```bash
python scripts/tcc_spike/harness.py --dry-run --output /tmp/tcc_spike_result.json
```

The three ranked topologies are `T-a` (raw LaunchAgent + Python), `T-b`
(LaunchAgent associated with the companion + Python), and `T-c` (signed native
helper via SMAppService). Real lifecycle commands require an explicit case and
confirmation, for example `--case C8 --topology T-b --confirm`; C8 resets both
`Microphone` and `AudioCapture` for the companion bundle ID.

Before T-a, render and inspect a concrete plist; rendering itself does not load
or start anything:

```bash
.venv/bin/python scripts/tcc_spike/harness.py --render-t-a /tmp/dev.zdelta.scarecrow.capture-stub.raw.plist
```

For C8, run `--phase reset`, grant the prompts, then run `--phase regrant` to
record the post-transition evidence. For C11, only pass `--reprompt-observed 2`
after personally observing a prompt for each of two separate ad-hoc rebuilds.

`capture_stub.py` takes two-second bounded samples from the default microphone
and the existing Process Tap path, then prints a single JSON health line. A
created tap is not consent evidence: only non-silent tap frames count.

Physical prompts, denial recovery, logout/login, and signed rebuild checks
(C1--C11) must be performed by an operator on the target Mac. Phase 0 cannot
pass until a Developer ID signed companion and its certificate/Team-ID gate are
available; dry runs deliberately leave the verdict `pending`.
