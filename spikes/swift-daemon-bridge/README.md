# Swift ↔ speech-stack rendezvous spike

**Question:** the hybrid plan is a Swift Mac app for UI and capture over the
existing Python speech/summarization daemon. That rests on one assumption — a
signed Swift `.app` can dial speech-stack's Unix-domain socket and speak its
frame protocol. Does it?

**Answer: yes, with zero permission friction — but only if the client never
enumerates the socket's directory.** Measured 2026-08-18 on macOS 26.6.2,
Swift 6.3.3, signed `Developer ID Application: Zero Delta LLC`, Hardened
Runtime, launched through LaunchServices.

## Result

| stage | CLI (Terminal's TCC) | signed `.app`, enumerating | signed `.app`, no enumeration |
|---|---|---|---|
| `stat` state dir | 0.03 ms | 0.03 ms | 0.05 ms |
| `stat` socket | 0.005 ms | 0.005 ms | 0.01 ms |
| **enumerate dir** | 1.06 ms | **4352 ms** | *(skipped)* |
| `connect()` | 0.02 ms | 0.26 ms | **0.03 ms** |
| `status` request | 2.06 ms | 3.10 ms | 3.84 ms |
| `stt_pcm` round trip | ok | ok | **ok — 111.80 ms** |
| TCC prompts / grants | — | **1 / 1** | **0 / 0** |

The 4352 ms is not noise. `tccd` logged
`AUTHREQ_PROMPTING … service=kTCCServiceSystemPolicyDocumentsFolder` at
19:52:38.150 and the grant `TCCDEvent: type=Create` at 19:52:42.491 — a 4.34 s
gap that is the human answering the dialog. Re-running the identical bundle
(same signature, so same TCC identity) dropped that stage to 14 ms: a cached
decision.

The isolation run used a **fresh bundle identifier TCC had never seen**, so a
prior grant cannot explain the clean result. Its only three `tccd` lines carry
no `service=` at all — they are `syspolicyd`'s Gatekeeper launch assessment, not
a privacy authorization.

## The negative control, and why the CLI number is worthless

A read that succeeds is consistent with two very different worlds: the path is
ungated, or **this identity can read anything and the probe cannot detect a
denial at all**. So `read_launchd_plist` is paired with a read that must FAIL —
`~/Library/Application Support/com.apple.TCC/TCC.db`, gated behind Full Disk
Access, which is not promptable from a process and so leaves nothing behind.

It caught a false green on its first run:

| identity | plist read | control read | verdict |
|---|---|---|---|
| CLI (Terminal's TCC) | ok, 2883 B | **READ 143360 B** | **uninformative** — the terminal holds FDA |
| signed `.app` | ok, 2883 B | denied, `EPERM` | **evidence** — the instrument can see a refusal |

The CLI reads the plist fine, and that fact proves nothing whatsoever, because
that same identity also reads the TCC database. Anyone measuring this from a
terminal — the obvious way to do it — gets a clean pass and a conclusion they
have not earned. Only the `.app` row is evidence.

The control's verdict is **inverted and reported inverted**: `ok: true` means
the read was correctly refused. Reporting a denial as `ok: false` would drag
`allOK` false on a healthy run. As it stands the CLI run now reports
`allOK: false` — correct, and the point: that run cannot answer the question
it was asked.

## The actionable rule

`stat()` and `AF_UNIX connect()` into a TCC-protected directory are **not**
gated. Directory **enumeration** is. So the Swift client must be handed the
socket path and dial it directly; a client that lists `.state/` to "find" the
socket converts a zero-prompt architecture into one that prompts for the user's
entire Documents folder.

**A file-content read outside the protected tree is also free** — measured on
`~/Library/LaunchAgents/local.speechd.plist`, which is what the runtime
self-heal needs. Stated narrowly on purpose: that file is very likely not
TCC-protected at all, so the result says nothing about a content read *inside*
`~/Documents`. Writing the broader rule would be claiming a measurement that
was not taken. The protected-tree case is a stage away (`PROBE_PROTECTED_READ=1`)
and is opt-in because it prompts if the answer is "gated", and hangs if nobody
is at the keyboard.

Both TCC grants created by this spike were reset afterwards
(`tccutil reset SystemPolicyDocumentsFolder …`), so the machine is as found.

## What this does NOT prove

Getting `{"text": "Yeah."}` back proves the STT call, not the architecture.

- **`stt_pcm` returns text only** — no timestamps, no speaker. Diarization
  (`diarizer.py`), speaker provenance (INV-7), and summarization all read
  **session files on disk**. The Swift app's real contract is therefore the
  session-directory layout plus INV-1 (durable close before downstream read) and
  INV-5 (no moving live session dirs) — a much bigger surface than this socket.
- **Nothing here touches capture.** `companion/Sources/TapCapture.m` already
  creates a tap-only aggregate device and runs a bounded CoreAudio input IOProc;
  read it before writing capture code. Note the companion's own TCC lifecycle
  spike (Office Second Brain Task 26) **has still never been run** — no
  `tcc_spike_result.json` exists — so no microphone or Process Tap consent
  question is answered by this spike either.
- **The timings are not a Python-vs-Swift comparison.** Python's 3218 ms
  `stt_pcm` included a cold model load; Swift's 111.80 ms hit an already-warm
  daemon. Same work, different starting conditions.

## The gap the frozen protocol does not cover

The *wire format* is frozen and wire-stable. The **rendezvous is not**, and
that distinction is the one thing here that needs a design decision:

`socket_path()` = `state_dir() / "speechd.sock"`, and `state_dir()` resolves
through Python's `Path(__file__)`. That indirection is deliberate — it is why
scarecrow pins speech-stack as an *editable* install (S-INV-3: the cross-process
GPU lock must resolve to one shared location). A Swift client cannot call it, so
it must hardcode the path, read it from config, or have the daemon publish it.

If relocating the socket is ever considered, note it shares `state_dir` with
`gpu.lock`, whose location carries S-INV-3. Moving only the socket and leaving
the lock is the option to evaluate — and it is a change to **speech-stack's**
invariants, not scarecrow's.

## Traps found the hard way

- **The RESULT frame is an envelope.** The body is
  `{"request_id": …, "result": {…}}`; `client.py:196` returns
  `decode_json(body).get("result", {})`. Reading the envelope as the result is a
  silent wrong answer that merely looks like a missing key. This spike had that
  bug on its first run.
- **`Busy` is backpressure, not failure.** PM-3: it means "skip this tick." A
  Swift client that counts it as an error regresses INV-6's requirement that it
  stay *visible* without being *fatal*.
- **`PROTOCOL_VERSION` is copied, not imported** — a cross-language skew
  footgun. The daemon rejects a mismatch with a typed error naming both
  versions, so this fails loudly rather than misparsing, but a real client
  should assert it against the Python source at build time.
- **`sun_path` is 104 bytes on Darwin.** The current path is 63 B, so there is
  headroom — but the path is inside a repo checkout, so a deeper relocation
  could genuinely overflow it.

## Running it

```bash
./build.sh                      # builds + runs CLI and signed .app, compares
```

`SIGN_IDENTITY=…` overrides the signing identity. `PROBE_SKIP_ENUM=1` drops the
enumeration stage — the isolation variant above. Reports are written to
`/tmp/scarecrow-swift-probe-<context>.json` because the `.app` context has no
attached terminal.

---

## The rendezvous, settled (2026-08-18)

The spike above proved a Swift `.app` can *reach* the daemon. It deliberately
left open how the app **learns the path**, because `socket_path()` resolves
through Python's `Path(__file__)` and Swift cannot call it.

**Answer: read it from the launchd plist at build time.** Not from `$HOME`, and
not from a new config file.

### Why the plist is the authority

Under launchd the broker never binds anything. It takes a pre-bound fd via
`launch_activate_socket(3)` — `broker.py:847` → `activation.bind_or_activate()`
— so **launchd owns the production bind path**, and that path is
`Sockets.Listener.SockPathName` in `~/Library/LaunchAgents/local.speechd.plist`.
It is already an installer output, already authored, already exact.

This also rules out the option that looked best on paper. `state_dir()` has a
first-class override, `SPEECH_STACK_STATE_DIR` (`isolated.py:70`), currently
used only by tests. Pinning it in the plist looks like the obvious hardening —
and it is wrong. It would move where Python *dials* and where `gpu.lock` lives
while launchd kept binding the plist path, converting a working setup into a
silent desync. Reading `bind_or_activate` before writing code caught that.

### Three mechanisms, three owners

Conflating these is the trap. Written down so the next session doesn't
re-derive it:

| mechanism | owner | what it actually controls |
|---|---|---|
| `SPEECH_STACK_STATE_DIR` (env) | Python | dev-mode bind + `gpu.lock` location. **No effect on the production bind.** |
| `Sockets.Listener.SockPathName` (launchd plist) | launchd | the production bind path. Authoritative. |
| `UserDefaults[SpeechStackSocketPath]` | the Swift app | the dial target. Runtime override, no rebuild. |

No env var is offered on the Swift side on purpose: LaunchServices does not
pass the shell environment to a Finder-launched `.app`, so an env knob would
work from a terminal and silently vanish in the shipping form — the exact
false-green shape this spike exists to avoid.

### Latent trap, previously unrecorded

Dev mode (`open_listening_socket`) and launchd mode bind through **different
code paths**, and nothing enforces that the plist's `SockPathName` agrees with
Python's `socket_path()`. They agree today — both 63 B, byte for byte. A
`SPEECH_STACK_STATE_DIR` set anywhere, including a test harness leaking into a
real run, desyncs client from daemon with no error until `connect()` fails.
`build.sh` now cross-checks the two and warns on divergence.

### Failure modes, all verified loud

Failing at build time rather than launch is the point: a missing key that
stamps an empty string becomes an ENOENT at runtime with no breadcrumb back.

| condition | result |
|---|---|
| launchd plist absent | build exits 1, names the installer |
| `SockPathName` absent/empty | build exits 1 |
| path ≥ 104 B (`sun_path`, CV-9) | build exits 1, reports actual byte count |
| binary built without a stamp | `resolve_endpoint` stage fails with the `defaults write` command to fix it |

### Result

Both identities resolve and transcribe, ~100 ms end to end, **0 TCC prompts and
0 grants**:

| arm | resolves via | outcome |
|---|---|---|
| bare CLI | `UserDefaults` ← `NSArgumentDomain` (`-SpeechStackSocketPath …`) | 6/6 stages ok |
| signed `.app` | `Info.plist`, stamped at build | 6/6 stages ok |

The CLI arm goes through `NSArgumentDomain` rather than an env var so it
exercises the *same* `UserDefaults` branch the shipping override uses.

Directory enumeration is now **opt-in** (`PROBE_ENUM=1`). It is the only call
here TCC gates, and leaving it on meant every build prompted the user and left
a real Documents grant behind. Its finding is recorded above and does not need
re-deriving.

### Settled 2026-08-22: a file-content read IS TCC-free under the signed app

`SpeechStackEndpoint.swift` is the reusable artifact — written to be lifted
into the real app unchanged. The open question was a **runtime** read of the
launchd plist, which would let the app self-heal after a daemon reinstall with
no rebuild. `stat` and `connect` were measured; a content read was not, and
"`~/Library/LaunchAgents` is unprotected" was an assumption.

Measured. Under the signed `.app`, `Data(contentsOf:)` on
`~/Library/LaunchAgents/local.speechd.plist` returns 2883 B and parses to the
correct `Sockets.Listener.SockPathName`, agreeing with the stamped value. Zero
prompts, zero grants, nothing in `TCC.db` for the probe's bundle id.

**The result only means something because of the negative control**, and the
control immediately proved its worth — see below. A runtime read is therefore
viable, and as of 2026-08-22 it is wired in.

**Decided: additive, not a replacement.** Resolution is now UserDefaults →
launchd plist (read at launch) → build-time stamp. The stamp is kept, and the
reason is not caution. Once a runtime read exists the stamp stops being a
fallback and becomes *the baseline that makes divergence observable*: it is the
only record of where the daemon was when this binary was built, so a pure
runtime read could not distinguish "the daemon moved since the build" from "it
has always been here". Dropping it would also trade a loud build failure for a
quiet runtime one — `build.sh` fails the BUILD on a missing `SockPathName`,
which a developer sees immediately instead of a user hitting it at launch.

A divergence is reported, never fatal: the app dials the fresher of two real
answers, which is right, but silently preferring one would hide a daemon
reinstall or a stale operator override — the states that produce a baffling
`ENOENT` later.

One consequence worth stating, because it is the kind that goes unnoticed: the
`read_launchd_plist` stage used to compare the plist against `resolved`, and
`resolved` was the stamp. Now `resolved` *is* the plist value, so that
comparison would have been the plist against itself — permanently true and
unable to fail. It now compares against the stamp, and reports honestly that
drift is undetectable under the bare CLI, which has no bundle to stamp.

`choose` is pure — no `Bundle`, no filesystem, no `UserDefaults` — so the part
that can be wrong is testable without a host app. `./run_checks.sh` exercises
nine cases. It is **not** in the push gate (the gate's native legs are
xcodebuild schemes that cannot see this spike), so it cannot fail a push;
it is the seed for real XCTest cases when the resolver ports into
`native/ScarecrowCore`.
