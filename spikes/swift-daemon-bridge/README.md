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

## The actionable rule

`stat()` and `AF_UNIX connect()` into a TCC-protected directory are **not**
gated. Directory **enumeration** is. So the Swift client must be handed the
socket path and dial it directly; a client that lists `.state/` to "find" the
socket converts a zero-prompt architecture into one that prompts for the user's
entire Documents folder.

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
