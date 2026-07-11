# TCC Spike Harness

Throwaway Phase 0 proof for whether a signed companion can confer Microphone
and System Audio Recording consent to capture running under launchd. It does
not alter Scarecrow's production capture stack.

Run a harmless schema check:

```bash
python scripts/tcc_spike/harness.py --dry-run --output /tmp/tcc_spike_result.json
```

## Cert-free vs cert-gated

Most of Phase 0 runs **without an Apple Developer ID** using an ad-hoc signature:
mic grant (C1), system-audio grant (C2), deny+recovery (C3), the silent-denial
trap (C10), the ad-hoc re-prompt control (C11), the C9 entitlement ablation, and
the **cert-free F4 attribution probe** (`C4-attr`, below). Only the *persistence*
cases — C4 (no re-prompt), C5–C8, and the same-Team-ID rebuild C7 — need a stable
Developer ID Team ID, and they alone produce the binding topology verdict. Until
then the verdict stays `pending` by design.

## Guided cert-free run

`run_lifecycle.sh` walks the operator through every cert-free case interactively
(pausing for consent clicks) and cleans up any LaunchAgents it bootstraps:

```bash
bash scripts/tcc_spike/run_lifecycle.sh          # full guided run
SKIP_BUILD=1 bash scripts/tcc_spike/run_lifecycle.sh   # reuse existing build
```

`rebuild.sh` is the one-command ad-hoc rebuild/re-sign loop (an ad-hoc identity is
cdhash-tied, so macOS re-prompts after every rebuild — that is case C11):

```bash
bash scripts/tcc_spike/rebuild.sh            # rebuild + ad-hoc re-sign
bash scripts/tcc_spike/rebuild.sh --relaunch # also restart the companion
SIGN_IDENTITY="Developer ID Application: …" bash scripts/tcc_spike/rebuild.sh
```

## Cert-free F4 attribution probe (`C4-attr`)

The single highest-risk unknown — does a launchd-started process form a TCC
*attribution chain* at all, or hard-fail — is answerable ad-hoc. `C4-attr` is a
**non-gating data cell**: it launches the stub under launchd for a topology and
records `chain_formed` / `hard_denied` / `bootstrap_error` **without** feeding the
cert-gated verdict, so an inevitable ad-hoc failure never poisons the decision.

```bash
# render + install the raw plist, then probe (T-a shown; T-b is symmetric)
.venv/bin/python scripts/tcc_spike/harness.py \
    --render-t-a ~/Library/LaunchAgents/dev.zdelta.scarecrow.capture-stub.raw.plist
.venv/bin/python scripts/tcc_spike/harness.py \
    --case C4-attr --topology T-a --confirm --operator-confirmed
```

`chain_formed` means a device opened under launchd — **not** that access was
granted; grant/non-silent state is a separate axis in the health line. If both
T-a and T-b hard-fail attribution here, that is an early lean toward *must go
native* before any Apple enrollment spend.

The three ranked topologies are `T-a` (raw LaunchAgent + Python), `T-b`
(LaunchAgent associated with the companion + Python), and `T-c` (signed native
helper via SMAppService). Real lifecycle commands require an explicit case and
confirmation, for example `--case C8 --topology T-b --confirm`; C8 resets both
`Microphone` and `AudioCapture` for the companion bundle ID.

Before T-a or T-b, render and inspect a concrete plist; rendering itself does not
load or start anything. T-a is the raw negative control; T-b is the same bare
Python but carries `AssociatedBundleIdentifiers` (its raw-plist form, distinct
from the companion's `SMAppService` Register button):

```bash
.venv/bin/python scripts/tcc_spike/harness.py --render-t-a /tmp/dev.zdelta.scarecrow.capture-stub.raw.plist
.venv/bin/python scripts/tcc_spike/harness.py --render-t-b /tmp/dev.zdelta.scarecrow.companion.python.plist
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
