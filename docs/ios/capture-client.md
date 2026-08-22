# iOS capture client — device-side contract

Companion to `docs/native/session-contract.md`, which owns the session format and
the remote-producer rules (R1–R7).  This document owns only what happens **on the
phone**: capture, framing, durability, and the lifecycle events iOS can throw at
a recorder.  Where the two disagree, the session contract wins.

## What the iPhone is

A **producer**, not a source.  It records a complete, conforming session
directory locally and becomes eligible to transfer only after a durable close.
It carries no transcription stack, no Process Tap, and no system-audio capture.

It does not join the live bridge.  That is settled in R1 and the decisive reason
is structural rather than preferential: a bridge `audio_frame` requires paired
`near`/`far` payloads of equal length, and iOS has no far channel to send.  An
iOS frame is not unsupported in v1, it is unrepresentable.  Live streaming is
specified as protocol v2 and is not built.

## Layout produced

```
<Application Support>/Recordings/
  2026-08-21_15-33-20/
    audio.wav              # s16le, mono, 16 kHz, canonical 44-byte RIFF header
    audio.wav.incomplete   # present until the close is proven; then removed
    transcript.jsonl       # session_start … [warning|error] … session_metrics
    .active                # liveness/phase marker; removed when the session ends
```

There is no `audio_sys.wav`, and its absence is **declared** in `session_start`
as `"sources": ["near"]` rather than left to be inferred.  The terminal
`session_metrics` reports one `<source>_samples` key per declared source, so a
near-only session omits `far_samples` instead of asserting a far source that
recorded nothing.

### Why Application Support and not Documents

R6 forbids a session directory inside a synchronisation container.  On iOS the
Documents directory is precisely what iCloud Backup and the Files app reach into,
and a sync daemon relocating or dematerialising a file under an open writer is
INV-5 with the operating system as the offending tool.  The recordings root is
created under Application Support and marked `isExcludedFromBackup`.

## Framing

`FrameProducer` is a pure function over `(samples, host timestamp)`.  It imports
Foundation only — no AVFoundation, no hardware, nothing touched at import — which
is what makes every rule below reachable in a simulator test.

- Ragged hardware buffers become frames of at most 20 ms (320 samples at 16 kHz).
- Each frame's timestamp derives from a **carried anchor**, not from accumulation,
  so 2,000 consecutive frames land on exact 20 ms boundaries with no drift.
- A host-timestamp deviation beyond the contract's 125,000 ns tolerance is a
  **discontinuity**: the partial frame is flushed into the epoch it belongs to,
  the epoch increments, and sequence restarts at zero.
- Gaps are never padded.  "A frame sequence gap is a discontinuity, not an
  invitation to guess or pad samples" — fabricated silence is worse than a
  declared hole because it is indistinguishable from real audio afterwards.
- Epochs never repeat within a session.

## Durability

`WAVWriter` owns exactly one file handle and is the only thing that closes it
(INV-2, one device inward).  The `.incomplete` marker is written **before** the
WAV's first byte and removed **only** after `F_FULLFSYNC` and `close()` both
succeed, so a crash at any point leaves a file that reads as incomplete rather
than as complete-and-truncated.

`F_FULLFSYNC` rather than `fsync`: `fsync` promises the bytes reached the device,
`F_FULLFSYNC` makes the device flush its own write cache.  On a phone that can
lose power mid-meeting the difference is the point.

`IOSSessionWriter.start()` is transactional (INV-4): directory, marker, WAV,
transcript, flushed `session_start`, and on any failure it releases only what
that attempt opened.  The directory and its markers are left standing, because a
failed start is evidence.

`stop()` follows the contract's ordering — stop accepting, drain, durably close
each WAV, stamp `closing`, append terminal metrics, `fsync`, stamp `complete`,
remove `.active` — and it **blocks its caller**, so it is called from a worker
and never from the main queue.

## Loss is counted, never silent

- The writer's queue is bounded.  A full queue drops the **newest** frame, never
  an already-captured one, and every drop lands in `dropped_frames`.
- Frames still queued when the writer closes are counted *and* force
  `clean_close: false`, because the file then does not contain what the session
  claims.  A drop during capture is lossy-but-clean; an undelivered frame at
  close is not.
- Every discontinuity is a `warning` event with code `audio_discontinuity`,
  carrying `epoch`, `previous_epoch`, `reason`, and `estimated_lost_samples`
  (`null` when the loss is not measurable, such as an explicit pause).  A
  `warning` is used rather than a new event type because v1's event list is
  closed and readers are told to retain-but-not-interpret unknown types — an
  invented type would be silently ignored, which is the wrong outcome for a gap.

## Lifecycle

`CaptureCoordinator` is the policy, expressed as a pure reducer from events to
commands.  The single rule everything else follows from:

> **An interruption never ends the session.**

A call, Siri, another app taking the input, or the audio daemon restarting all
break the *audio*.  Each is recorded as a declared gap; the session directory
stays open and owned.  The alternative is a meeting arriving as six unrelated
recordings.

| event | response |
| --- | --- |
| permission denied | degraded, **no session directory created** — nothing was captured, so nothing is recorded |
| interruption began | stop engine, declare gap, session stays open |
| interruption ended, `shouldResume` | declare gap, restart engine |
| interruption ended, no `shouldResume` | say so and wait; do not retry into a silent failure |
| route change, input changed | declare gap, restart engine |
| route change, output only | **nothing** — unplugging headphones puts no hole in a microphone recording |
| media services reset | declare gap, rebuild engine from nothing, session survives |
| engine failure | close the session durably; audio already captured is real |

The command ordering `stopEngine` **before** `markDiscontinuity` is deliberate: a
tap callback already in flight when an interruption arrives carries audio from
*before* the gap, and gating on the notification instead of on the declaration
would discard it.

## Session recovery at launch

iOS runs exactly one instance of an app.  Any `.active` marker found in our own
container **before this run has written one** was therefore written by a process
that no longer exists — a fact about the platform, not a liveness heuristic, so
no PID check is involved and the recycled-PID collision behind the contract's
"not evaluable" rule cannot arise here.

**The sweep records; it never repairs.**  It removes the marker, and appends one
honest account of what it found.  It clears no `.incomplete`, re-headers no WAV,
and rewrites no audio.  An interrupted session transfers as incomplete and is
never repaired.

The terminal record exists because a session may only transfer once it ends
terminally, and a process killed mid-recording never appends anything — without
it, exactly the sessions the sweep exists to rescue would be stranded on the
phone permanently.  It is a distinct `session_abandoned` event rather than a
softened `session_metrics`, because `clean_close: false` would still assert that
a close *happened*, and nothing here closed.  It carries only what can be
observed by looking — `last_phase`, `observed_bytes` per file, `incomplete_files`
— and makes no durability claim: no `audio_closed`, no `clean_close`, no sample
counts, which would be arithmetic over a RIFF header that was never patched.  Its
`timestamp` is *discovery* time, not the end of the recording; the phone may have
been off for a week in between.

Three orderings make it safe to interrupt:

- **Append, fsync, then remove the marker.**  Reversed, a crash in between leaves
  a session that is neither protected nor closed, which is the one state a
  receiver cannot tell apart from a truncated transfer.
- **Append only if there is no terminal record already.**  That is both the
  idempotence guard for a sweep that crashed after writing, and the
  died-after-metrics case, in one check.
- **If the record cannot be written, the marker stays.**  An unrecorded session
  keeps its protection, and the failure is surfaced rather than logged.

A crash mid-write can leave a transcript line with no terminator.  The record is
separated from it rather than appended onto it: the fragment stays a visible
fragment instead of silently merging with, and destroying, both records.

The guard reads *the transcript*, not its last line, and that distinction has
teeth.  "Is a terminal record present?" and "is the last line terminal?" agree
in every case that is not a defect, and diverge exactly when a torn append
follows a clean close — where the second question answers "no" and the sweep
appends a *second* terminal record, reporting a completed session as abandoned.
Nothing appends after `session_metrics` today, so this is not currently
reachable; the contract's "exactly one terminal record" rests on this predicate,
and it should not also rest on that staying true.

For the same reason the transcript is read as bytes and parsed one line at a
time.  Decoding the file as a single UTF-8 string fails on *any* invalid byte in
it, so one torn append inside a multi-byte character would make the entire
transcript read as empty — and empty reads as "no terminal record", which is the
one wrong answer with a write attached to it.  The damage a torn line can do has
to stop at that line.  No writer here emits non-ASCII into the transcript today;
every one of them will the moment transcript text lands, and the failure would
have arrived with it.

**A transcript that exists but cannot be read is its own outcome, not a missing
one.**  "Could not read it" is not "has none", and a transcript can be
unreadable while still being writable — a wrong protection class, a permissions
change, a bad block.  Collapsing the two appends a terminal record to a session
nothing ever looked at.  Such a session is held: no append, marker left
standing, surfaced for a decision.  It joins the failed-write case as a session
that is permanently ineligible to transfer **without being damaged** — which is
a state any transfer design has to handle, because reading "has a marker" as
"still recording" waits forever on it.

An unrecognised terminal type counts as a terminal record present.  The sweep is
not entitled to adjudicate a type it does not know, and the only thing it could
do about one — add a second terminal record — is strictly worse than leaving it
alone.  Note this makes the sweep's guard deliberately *more permissive* than
the transferability test, which requires a known terminal type: "do not make
this worse" and "I am sure this is complete" are different questions, and one
predicate answering both is how one of them silently becomes wrong.

But "a terminal record is present" is the answer to the sweep's question, not to
the user's.  The disposition therefore carries *which* type was found, because
`session_metrics` and `session_abandoned` are both terminal and only one of them
is a close.  The second is what a previous sweep writes before it dies on the
marker removal — a reachable state, since that crash window is the reason the
idempotence guard exists at all — and the session behind it is truncated.  One
message for both told the user a truncated recording was complete, which is the
failure INV-6 exists to prevent, arriving through the reporting path rather than
the recording one.  An unrecognised type gets a sentence that names it and
claims nothing, on the same grounds that the sweep will not adjudicate it.

The sentence lives on `InterruptedSession` rather than inside the view: a claim
about a possibly truncated recording is one a test has to be able to reach, and
a `private func` on a SwiftUI struct is not reachable from the test bundle.

The same split applies to the phase the marker was carrying.  This app always
stamps a `phase`, so a marker that yields none has not recorded an absence — it
could not be read or did not parse, and those are the states that would tell
someone their storage is failing.  `last_phase: null` said the first thing and
meant the second, in a record that then travels to another machine and stays
there.  The reason now arrives in its own key, `last_phase_unavailable`, present
only when there is one, so a reader that predates the distinction still sees
null and is still conservative.

No writer here can produce that marker; it takes corruption, a partially
restored container, or a version skew.  Worth separating anyway, because unlike
most unreachable branches this one does not fail — it writes something untrue.

A session with no `transcript.jsonl` at all is a failed start, not a session.  It
gets no invented transcript — one whose only event is terminal is a shape no
reader should have to accept — but it does lose its marker, because its owner is
just as dead.

This matters more on a phone than the word "recovery" suggests.  The system can
kill a background recorder with no notice and no chance to run a stop sequence,
so for a meaningful share of real sessions the launch sweep **is** the close
path, not a corner case.  Its results are surfaced in the UI rather than logged.

## Data protection — an open decision, not a default

**No protection class is declared anywhere in this target.**  Every file the
capture client creates — the WAV, `transcript.jsonl`, the `.active` marker —
inherits the container default, which for third-party app data is Class C,
*Protected Until First User Authentication*.  That is correct for a background
recorder by luck rather than by choice, and the luck runs out the moment anyone
sets `com.apple.developer.default-data-protection`, which is the obvious
hardening move for an app whose entire output is private conversation.  Writing
this down so the next person makes it a decision.

What each class does to a session in progress:

| class | while recording, screen locks | at launch, before the first unlock after boot |
| --- | --- | --- |
| A — Complete | writes fail ~10s after lock | unreadable |
| B — Protected Unless Open | open files keep writing; a closed file cannot be reopened | unreadable |
| C — Until First User Authentication (today's default) | unaffected | unreadable |
| D — None | unaffected | readable |

Class B looks like the tailored answer for a recorder — the WAV is opened while
unlocked and stays open for the session's life — and **it is the marker, not the
audio, that breaks first.**  `.active` is written with `.atomic`, so it is
created and closed on every phase change and reopened by the launch sweep.
Under B, a phase stamp taken while locked lands in a file the sweep cannot read
afterwards.  Anyone evaluating B needs to change how the marker is written
before they evaluate anything else.

The failure is survivable rather than destructive, and only since the sweep
started distinguishing "could not read it" from "has no terminal record": an
unreadable transcript now holds the session and surfaces it, where before it
would have appended a terminal record to a session nothing had looked at.  A
protection class is still not something to switch on and find out.

Choosing one is a security-posture decision with an entitlement attached and a
real cost to the user — for a recorder, more protection means more ways for a
recording in progress to stop — so it is left to the project owner rather than
settled here.

(Class C's behaviour before the first unlock after boot is stated here from the
class's definition — it behaves as Complete Protection except that the key
survives later locks — rather than from a primary source that addresses the
pre-first-unlock case directly.)

**Transfer changes what this decision is.**  It stops being "how much
protection" and becomes a gate on a feature.  An unattended background transfer
(see below) runs in a process the system launched while nobody was holding the
phone.  Under Class C the session's files are readable, because the device has
been unlocked at least once since boot.  Under Complete or Protected Unless
Open they are not: the task wakes, cannot read the recording it exists to send,
and the only correct thing it can do is give up and try again when someone
unlocks the phone.  So the stricter classes do not make transfer less
reliable — they remove unattended transfer as a capability.

That is also the launch path the parenthetical above says this app does not
have.  It does not have one *today*; `BGTaskScheduler` is one, and a background
launch can land before the first unlock after a reboot.  Whichever class is
chosen, `BGHealthResearchTaskRequest` is the only request type that lets a task
declare the protection class its data needs — and its default is
`NSFileProtectionCompleteUntilFirstUserAuthentication`, which is the ordinary
processing request's only workable assumption, unstated.

## Transfer, from the phone's side

The protocol is `docs/native/pairing-and-discovery.md`.  What follows is only
what the platform imposes on the clauses marked **[iOS]** there, established
from the SDK headers and Apple's TN3179 rather than from how it ought to work.

**The local network privilege has to be established in the foreground, and
pairing is what does it.**  TN3179: "If an iOS app is in the background and
performs a local network operation while its Local Network privilege is
undetermined, the system denies that operation without presenting the local
network alert. The system doesn't record that decision."  Silently, and without
recording the denial — so a first transfer attempted from a background launch
does not fail loudly, it fails invisibly and leaves no trace that would explain
it later.  P4's pairing flow happens to fix this: the user is in the app, the
first connect provokes the prompt, and the privilege is determined from then
on.  That ordering is now a requirement rather than an accident, and nothing
may attempt a transfer before a pairing has completed in the foreground.

What TN3179 does **not** say is whether a *granted* privilege permits Bonjour
browsing from a background launch.  It documents the undetermined case only.
That gap cannot be closed in the simulator either, because
`BGTaskSchedulerErrorCodeUnavailable` is documented as covering "The app is
running on Simulator which doesn't support background processing."  Treat
unattended transfer as unverified until it runs on a device.

**Denial is distinguishable from absence, so INV-6 requires distinguishing
them.**  A local-network-denied connection "enters the `waiting` state and the
current path lists an unsatisfied reason of `localNetworkDenied`."  "No Mac
found" and "this phone is not allowed to look" are different sentences and the
user can only act on the second.  Revocation mid-transfer is also real — "If
your program successfully made a TCP connection to a local network address and
then the user changed the Local Network privilege to deny it local network
access, the connection closes" — which is an interrupted copy, and P9 already
makes an interrupted copy a retry rather than a loss.

**Two background paths, for two different situations.**

`BGContinuedProcessingTaskRequest` (iOS 26) is the attended one: "A request to
begin a workload immediately, or shortly after submission, which is allowed to
continue running even if the app is backgrounded."  The user taps send and puts
the phone away.  It shows a system progress UI, and queued requests "will be
cancelled when the user removes your app from the app switcher" — which is safe
only because P9 makes transfer a copy that the phone retains until the receiver
acknowledges it.  Cancellation costs a retry.  Under a move it would cost the
recording.

`BGProcessingTaskRequest` with `requiresExternalPower` and
`requiresNetworkConnectivity` is the unattended one, and it is best-effort by
construction: the system "will attempt to fulfill this request to the best of
its ability within the next two days as long as the user has used your app
within the past week", `earliestBeginDate` guarantees only that it will not
start sooner, and "although processing tasks can run for minutes, the system can
interrupt the process."  A missed window is not a loss for the same reason —
the session is still on the phone — so this may be relied on for convenience
and never for durability.  It also has user-facing off switches: background
refresh disabled in Settings, or an explicit denial of background launches for
this app, both of which surface as scheduling errors and both of which have to
be surfaced rather than retried into silence.

**Not during capture.**  Neither path may run while a recording is in progress.
A transfer competes for CPU, disk, and network with a real-time audio thread,
and the recording is the thing this app exists to not drop.

**Camera denial has no fallback, and P4 has no answer for it.**  Scanning a QR
needs camera permission; a user who declines it cannot pair at all, which is a
permanent dead end reached by a single tap on a prompt.  The alternative that
removes the camera from the critical path is short-authentication-string
comparison — both devices display a few digits derived from the handshake
transcript and the user confirms they match — which authenticates the same
exchange without an optical channel.  Raised here as the gap; it is a change to
a protocol this document does not own.

**Where the session lives already satisfies P9's harder half.**  Recordings are
in Application Support, not Caches or `tmp`, so the system does not reclaim them
under storage pressure; "keeps the session indefinitely" is achievable rather
than aspirational.  What is left on this side is detecting the pressure and
surfacing it, which is INV-6 again, and never resolving it by deleting an
unacknowledged session.

## Device identity

`producer.device_id` and the marker's `owner_device.id` are the same per-install
opaque UUID, held in `UserDefaults`.  It is not IDFV, not a hardware serial, not
an account id — its only job is to answer "did *this* device write that marker?",
and an identifier that also identifies the human would be a liability for no
extra capability.  A reinstall minting a new one is harmless, because the launch
sweep decides staleness by ordering rather than by id.

**An id that did not persist is omitted, never invented.**  `UserDefaults.set`
reports nothing and reading the key straight back is answered from the in-memory
cache, so the naive implementation cannot tell a persisted id from a volatile
one.  A volatile id is the worst outcome available: it matches nothing on a later
read, so under INV-5's protect-when-unsure bias the session becomes *not
evaluable* forever — protected in perpetuity, never offered for recovery, and
invisible to reporting and cleanup at once.  Not uncleanable: invisible.  So the
mint is checked with `synchronize()` — the only signal the API offers, and
weaker than it sounds, since `cfprefsd` flushes asynchronously and the call
may report on the request rather than on bytes landing — the unconfirmed value
is taken back out, and both fields are left out entirely.  Omission degrades to the legacy shape and
is evaluated locally, which is the truthful reading for a session that is local.

Known gap: `UserDefaults` is protected until first unlock, so an app launched
before the device has been unlocked once since boot may not read an existing id.
Minting is confirmed rather than assumed, so this produces an omitted field
rather than a wrong one, but it does not produce the right one either.

## Audio session configuration

`.record` with mode `.measurement`.

- `.record` rather than `.playAndRecord`: the app never plays audio, and asking
  for playback would duck or interrupt whatever the user is listening to.
- `.measurement` disables system AGC and EQ.  For a transcription source that is
  the right trade — the speech stack does its own conditioning, and AGC pumping
  on a quiet room is a distortion the model then has to see through.  It costs
  perceived loudness, which is why it is a stated choice rather than a default.
- Background capture requires `UIBackgroundModes: [audio]`, set via
  `INFOPLIST_KEY_UIBackgroundModes` since the target generates its Info.plist.

## Format conversion

One `AVAudioConverter` is kept for the whole session.  A sample-rate conversion
is a filter with memory; rebuilding it per buffer restarts the filter every
~10 ms and leaves a seam at every buffer boundary.

Measured on this toolchain (Xcode 26.6, iOS SDK 26.5): the resampler retains part
of each input buffer and emits it on a later call.  A single 4,800-frame buffer
at 48 kHz comes back as ~1,360 samples rather than 1,600; across a sequence the
cumulative count tracks the ratio to within a handful of samples.  So it is
**latency, not loss** — except at the end of capture, where there is no later
call.  `drain()` flushes the tail explicitly; without it, the last fraction of a
second of every session disappears.

## What is proven, and what is not

Proven, headless, on the iPhone 17 simulator — 69 tests:

- framing, timestamps, epochs, discontinuity classification, losslessness
- WAV bytes, RIFF header, `.incomplete` lifecycle, transactional start, stop
  ordering, terminal metrics, drop accounting
- format conversion, downmix, resampling ratio, converter tail
- the full capture policy, including every interruption and failure path
- an end-to-end session through policy → framing → writer, asserted against the
  files that land on disk
- launch recovery
- concurrent `enqueue` from eight threads against a deliberately tiny queue,
  asserting the conservation law (written + dropped == submitted) rather than
  a scheduling-dependent drop count — clean under Thread Sanitizer

**Not proven, and not claimable without a physical device:**

- that the microphone opens and returns non-silent audio
- real `AVAudioSession` interruption behaviour from an actual phone call
- background capture surviving app suspension, and jetsam behaviour under
  memory pressure
- real route changes (Bluetooth, wired, speaker)
- an actual `mediaServicesWereReset`
- whether per-buffer work in the tap callback holds up on a real-time thread
- power draw and thermals over a long meeting

Per the repo's commit discipline, changes touching hardware behaviour are not
complete until validated in a live session on a device.  Green simulator tests
are evidence about the software, not about the hardware.
