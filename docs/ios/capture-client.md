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
- **If the transcript cannot be *read*, the marker also stays** — and how that
  is reported depends on whether the phone could have served it.  See below.

A crash mid-write can leave a transcript line with no terminator.  The record is
separated from it rather than appended onto it: the fragment stays a visible
fragment instead of silently merging with, and destroying, both records.

### A root nothing could list is not a phone with nothing to recover

`sweep` returned `[]` for both, and every caller downstream read it as the
first. That is the same collapse as the transcript read one level up, where it
applies to every session at once: a phone whose entire backlog is invisible
reported "nothing pending", silently, which is the direction that is never
discovered.

It now returns a `SweepResult` carrying a `RootStatus` beside the sessions.
Three answers, and the order they are asked in is the whole of it:

1. **The protected-data predicate first**, once the listing has already failed.
   A phone that could not have served the listing could not corroborate the
   existence check below it either — the same reason `noTranscript` defers
   rather than stripping a marker.
2. **Then whether the root exists at all.** An app that has never recorded has
   no root, and `contentsOfDirectory` against a path that is not there fails
   exactly as an unreadable one does. Reporting that as a condition would put a
   notice on every first launch, which is how a real notice stops being read.
3. **Otherwise the root is there and could not be read**, which is a condition.

On screen the root status is *composed* with whatever the sessions themselves
say rather than substituted for it. A failed listing still leaves the findings
an earlier sweep carried in, and those are real; replacing them with the listing
failure would trade one silence for another. A neutral root condition never
downgrades a warning about sessions that genuinely need attention.

Adding that status broke a rule one layer up, in code that did not change.
`merge` drops the deferrals an earlier sweep carried in, on the assumption that
the sweep it is merging re-found everything still deferred. That was true while
`[]` could only mean *listed and empty*. The moment a sweep could fail to look
at all it was false, and the unlock notification arriving against an unreadable
root took every deferred session off the screen and left a one-line root
condition where they had been — the silent drop this type exists to prevent,
reintroduced by the field added to prevent it. Carried deferrals are now dropped
only when the root actually listed. The two halves are both tested: a failed
listing keeps them, a successful one still drops the ones it did not re-find, or
the list never converges.

The same shape, once more, at the call site. `sweepPreviousSessions` obtained the
root with `try? RecordingsLocation.root()` and answered a failure with a bare
`return` — no sessions, no condition, nothing on screen. The equivalent failure
three lines away in `start()` marks the session degraded. This one was silent
about a strictly larger set, since a container the app cannot open holds every
session the phone ever recorded. The root is now resolved *inside* the sweep, by
an overload that returns `.unreadable("root_unavailable")`, and the call site has
no early return left in it.

Worth being exact about what the missing-root arm is for, because it is not what
it looks like: `RecordingsLocation.root()` creates the directory, and every
production caller obtains the root through it immediately before sweeping. So on
a device the root exists by construction and that arm is unreachable. It earns
its place against an injected root in tests and against the narrow race where the
directory goes away between the two calls. The corollary is the part that
matters: a phone whose recordings root was *deleted* — cleared app data, a
partial restore — has it recreated before anything looks, and reports an ordinary
empty phone. Distinguishing that from a genuinely new install would need a
durable "this phone has recorded before" record outside the root, which does not
exist and is not being added on speculation. It is written down here instead.

The general shape, since it will happen again: **widening what a type can mean
silently invalidates every consumer that encoded the old meaning as an
assumption, and none of them appear in the diff.** `[]` meant listed-and-empty,
then it meant that *or* nothing looked, and the caller that had encoded the first
reading kept compiling. The compiler catches a new *case* nobody handled; it says
nothing about an existing case that now means less than it did. The next state
added to `RootStatus`, or to `TerminalRecord`, has the same exposure.

### A phone that has not been unlocked is not a damaged session

One failed `read()`, two readings.  `transcript_read_failed` says *this session*
is damaged, holds it, and raises the alarm the UI reserves for something the user
must act on.  Deferring says *this phone* cannot serve it yet, holds it just the
same, and resolves on the next unlock with nobody doing anything.  Collapsing the
two spends the signal that makes the true alarms worth reading.

The predicate is consulted **only after a read has already failed, never as a
precondition**, and that ordering is the whole of it.  Under
`completeUntilFirstUserAuthentication` — the class pinned above —
`isProtectedDataAvailable` is false on *every* ordinary lock while the files stay
perfectly readable.  Asked first, the sweep would defer through most of a phone's
life and launder genuine damage into an indefinite retry, which is the failure the
distinction exists to prevent.  Asked second, it separates the two readings of
one failure and nothing else changes.

Three edges make the difference between a fix and a fix that is green and still
broken:

- **`eligibility` is where it mattered most, and it was silent.**  The refusal
  there is not a report — it feeds `notEligible`, which the drain counts as
  *skipped*, meaning looked at and passed over.  Before the first unlock after a
  reboot — exactly when an always-on recorder relaunches in the background —
  every session refused, the drain walked the whole backlog, and the report said
  nothing was pending while nothing had been read.  The uploader intercepts the
  locked case ahead of the generic refusal for that reason.
- **A deferred session keeps its `.active` marker.**  Removing it makes the
  session eligible, and `eligibility` would then accept a transcript nothing
  could read.
- **`noTranscript` takes the marker off**, which makes it the only branch in the
  sweep whose wrong answer destroys something rather than merely failing to add
  to it.  `eligibility` makes the *opposite* call on the same check, on purpose:
  guarding the existence checks there would refuse every failed-start directory
  on an ordinary locked phone and one of them would stop the drain indefinitely.
  The exposure accepted is that an unreliable `fileExists` before first unlock
  would skip a real session — recoverable on the next drain after unlock, where
  a stripped marker is not.  File existence is metadata and ought to survive a lock, but "ought to"
  is not a thing to stake a session's protection on, so an existence check that
  cannot be corroborated defers as well.  The cost is one launch for a directory
  that was never a session; the alternative cost is the session.

A deferral needs something that comes back for it, or it is resolved by the next
cold launch — recovery by process lifetime rather than by a stated trigger.
`protectedDataDidBecomeAvailableNotification` re-runs the sweep, and the result
is **merged, not replaced**: a second sweep finds only what was deferred, because
everything else lost its marker the first time and is no longer discoverable.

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

## Data protection — Until First Unlock, pinned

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

The sweep's behaviour under a stricter class is recorded below because it is
what makes the choice above safe to revisit rather than one-way.

The failure is survivable rather than destructive, and only since the sweep
started distinguishing "could not read it" from "has no terminal record": an
unreadable transcript now holds the session and surfaces it, where before it
would have appended a terminal record to a session nothing had looked at.  A
protection class is still not something to switch on and find out.

**Decided: Until First Unlock**, pinned in `RecordingsLocation.fileProtection`
and applied to the recordings root and to every session directory, so the
transcript, the WAVs, and the `.active` marker inherit it.  This is already what
iOS gives an app that declares nothing, so pinning it changes no behaviour — it
is written down because the default belongs to the platform and this one is a
decision.

Pinned in code rather than through `com.apple.developer.default-data-protection`
because this target is unsigned and simulator-only; an entitlements file would
break the build without changing the outcome.  If the target is ever signed for
a device, the entitlement is the better home and the code should follow it
rather than compete with it.

What was accepted in exchange, stated plainly so it is not rediscovered as a
surprise: a phone that is powered on and has been unlocked at least once since
booting has readable recordings to anyone who can run code on it.  Complete
Protection would close that and would also stop recording at every screen lock
and remove unattended upload, which is not a trade a recorder survives.  If that
balance ever changes, the honest alternative is Complete Protection *and*
dropping unattended transfer, not Complete Protection with a transfer that
silently never fires.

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

## A full phone refuses to start, and says how full

T8's hard case. With the Mac away, T5 forbidding deletion and T7 capping iCloud
residency, local storage eventually fills. At that point the phone **refuses to
start a new session**. It does not overwrite the oldest, does not drop the
unacknowledged, and does not quietly record into a space that cannot hold the
result.

The trade, stated rather than discovered: a full device costs the user *the
ability to record*, never a recording they already made. The first is visible
the moment it happens and recoverable by acting; the second is discovered later,
if ever, and is not recoverable at all. `SessionWriter.start()` is where this
lives because it is the only refusal in the client that costs nothing already
captured — every layer above it is refusing to *finish* something.

**The reserve is expressed in seconds of recording, not bytes.** "412 MB free"
is a number a user cannot act on and that means different things at different
sample rates; "about twenty minutes left" is the same fact in the unit the
decision is actually made in. The floors are declared in that unit too, so
changing the sample rate moves the byte threshold automatically rather than
silently invalidating a constant somebody tuned once. Refuse below five minutes,
warn below an hour.

**One chunk of headroom is subtracted before the answer.** Sealing does not
duplicate the session — `materialiseChunk` writes one chunk and the uploader
calls `discardChunk` before asking for the next, which bounds the extra
footprint at exactly one — but it is not zero either. A reserve computed from
the WAV bitrate alone would let the phone record a session it could then never
seal, which is the T5 failure (a recording that exists and cannot be delivered)
arrived at through the T8 door.

**A failed measurement is not a full disk.** The verdict has a fourth case for
the same reason `terminalRecord` does: *"I could not tell"* must not be spelled
the same as any answer, or which answer absorbs it is decided by whatever the
reader happened to be expecting. A missing capacity, a zero bitrate, a negative
capacity, and a warn line that would make the warning band unreachable all
produce `unmeasurable` — and `unmeasurable` records anyway. Refusing on a broken
ruler would stop an always-on recorder over an instrument fault; the write path
still fails loudly if the space really is gone, which is a recoverable order of
discovery where "never started because the ruler broke" is not.

**The refusal returns the policy to `idle`, not `degraded`.** `degraded`
accepts no `startRequested` — it falls to the coordinator's default arm — so a
refusal parked there would mean the user frees space, taps record, and nothing
happens again for the life of the process. A full phone is a condition the user
clears, not a recorder that has broken. And unlike the `engineFailed` arm beside
it, the refusal issues no `stopSession`: that one closes a session opened a
moment ago, and the whole point of refusing at start is that this one never was.

**The warning is raised after "Recording", not where it is discovered.** It is
found in the middle of `start()`, and the coordinator surfaces "Recording" a few
milliseconds later. Raised in place, the storage warning is the notice the user
never sees. T8 asks for a warning early enough to act on, and one overwritten
before it renders is not early, it is absent. It is dropped entirely if the
engine then fails, because "could not start recording" is the condition at that
point and a note about free space would describe a recording that is not
happening.

### And a reserve that falls while the recording is running

A session on this client is open-ended — nothing rotates it — so the start-time
check alone means a phone that begins with fifty-nine minutes of room crosses
every threshold below that with no second look. T8 asks for a warning "early
enough to act on it", and the only moment the start-time check is guaranteed to
be *late* for is the one where the user was already recording. `StorageWatch`
plus a timer on the session is the other half.

**It cannot stop anything, and that is a decision rather than an omission.** A
background timer able to end a recording is a way for an always-on recorder to
switch itself off quietly, and the damage is found long after the audio is gone.
Refusing stays at the start, where it costs nothing already captured. When the
space genuinely runs out the writer fails on a write, loudly, at the moment it
happens — which is better than a timer pre-empting it on an estimate.

The hard part is not measuring, it is not repeating. Two rules:

- **Rungs, not bands.** `StorageReserve`'s `.low` spans five minutes to an hour;
  one notice at fifty-nine minutes and silence until five is barely better than
  the start-time check. Announcements are pinned to a descending ladder —
  60/30/15/5 minutes by default, the last rung sitting exactly on the refusal
  line so the crossing into territory a *start* would have refused gets a notice
  of its own instead of falling off the bottom.
- **Re-arming needs a return to full health, not merely a rise above the rung
  just crossed.** A reserve near a threshold does not sit still: recording pushes
  it down while the uploader deleting a transferred chunk pushes it back up. Re-
  arming on the near side would announce, un-announce and announce again for as
  long as the two stayed in balance, which is precisely how a warning teaches
  people to read past it. The hysteresis is a whole band wide rather than a tuned
  epsilon, because a tuned epsilon is a number nobody can defend later.

A reserve past the refusal line mid-session is `storageCritical`, not
`storageLow`: different sentence, different severity, and neither is derivable
from the number without putting a copy of the floor in the coordinator. It
carries no `.stopSession`, and a test asserts that directly rather than trusting
the arm to stay that way.

The start-time reading goes through the same watch as every tick, so the first
tick sixty seconds later does not repeat what the start just said. And the watch
is deliberately *not* reset per session: `.finished` is terminal, so a controller
records one session and the ladder cannot outlive it. Rather than leave an
unreachable reset that reads like a safety net, a test pins the assumption — make
the coordinator restartable and it fails, which is the only warning that would
otherwise exist.

The measurement uses the rate the *writer* is actually configured with, read off
the writer, not a constant beside it. A sample rate changed in one place and not
the other is the failure the seconds-not-bytes design already refuses; a copy
here would have quietly reintroduced it.

### What this does not yet do

T8 also requires the app to give the user a way to see what is pending and clear
it deliberately — "delete nothing" constrains the software, not the user. That
surface does not exist yet either, which is why the refusal text says "free up
space on this phone" rather than pointing at a button that is not there.

## Transfer, from the phone's side

The protocol is `docs/native/icloud-transfer.md`: a closed session is sealed
into a chunked archive and uploaded as `CKAsset`s to the user's own CloudKit
private database.  What follows is only what the platform imposes on the
phone's half, taken from the CloudKit and BackgroundTasks headers rather than
from how it ought to work.

(An earlier revision of this section priced a local-network transport —
Bonjour discovery, QR pairing, TLS-PSK.  That design was withdrawn in favour of
iCloud and none of it is being built.  What survives below survives because it
was never about the transport.)

**The upload does not need the app to be running, and that is the good news.**
A `CKOperation` whose `Configuration.isLongLived` is set is "an operation that
continues to run after the user closes the app" (the property directly on
`CKOperation` is the deprecated spelling of the same thing).  So the unattended case is not `BGProcessingTask`
scheduling an app that then races its own suspension; it is a save the CloudKit
daemon finishes on its own.  `BGProcessingTaskRequest` remains useful for the
work *around* the upload — sealing, chunking, digesting — and its terms are
unchanged: best-effort "within the next two days as long as the user has used
your app within the past week", `earliestBeginDate` promising only not-sooner,
and "although processing tasks can run for minutes, the system can interrupt
the process".  None of that is a durability risk, because the session stays on
the phone until the receiver acknowledges it.

**Starting a long-lived operation is not the same as having one, and the gap is
spelled as a silence.**  `longLivedOperationWasPersistedBlock` fires "when the
server begins to store callbacks for the long-lived operation", and: "If your
app exits before CloudKit calls this property's value, the system doesn't
include the operation's ID in the results of calls to
`allLongLivedOperationIDs()`."  So an operation executed and then lost to an app
exit is *absent from the list*, which is exactly how a completed one looks.  The
phone must not record "upload started" until that block has fired; before it,
the only true statement is "an upload may or may not exist".  This is the day's
recurring defect in Apple's API rather than in ours — an absence standing in for
two outcomes — and the fix is the same one: do not let the ambiguous state be
written down as one of them.

**Discretionary means it can quietly not happen.**  `CKOperation`'s default
quality of service is discretionary: "the system schedules them for an optimal
time according to battery level and other factors. On iPhone, discretionary
activities pause when the device is in Low Power Mode."  An overnight upload
that never runs because the phone was in Low Power Mode is a condition the user
can act on and INV-6 says to surface, not a failure to retry into silence.

**Cellular is allowed, and `allowsCellularAccess` is still assigned
explicitly.**  David's call: the toggle restricts an upload to Wi-Fi rather than
opting into cellular, so the default is permissive.  The property is set at the
construction site anyway — Apple documents no default for it, and an
undocumented default deciding whether a background daemon spends metered data is
a defect whichever way it currently points.  Two clauses follow from the
permissive default rather than decorating it: the Wi-Fi-only toggle has to be
reachable *before* the first large transfer, since a setting found while
investigating where the data went was never offered as a choice; and the volume
sent over cellular is surfaced, because consenting to cellular upload is not
consenting to an unbounded number of gigabytes.  That is the mirror of the Low
Power Mode stall above — there, work silently not happening; here, work silently
happening — and INV-6 covers both.

**The data-protection class binds the daemon, not just the app.**  A `CKAsset`
holds a `fileURL`, and CloudKit reads that file when the save executes — which,
for a long-lived operation, is at a time chosen by a process that is not this
app while nobody is holding the phone.  Under Complete or Protected Unless Open
that read fails outside any code path here, and the app is not running to
explain it.  This is a stronger version of the gate described above: the class
decides not only whether a background *task* can read the session, but whether
the upload daemon can read an archive the app already handed it.  Staging the
archive while unlocked does not rescue it, because the daemon reads the file,
not a copy taken at hand-off.

**Not during capture.**  Sealing and chunking a session competes for CPU and
disk with a real-time audio thread, and the recording is the thing this app
exists to not drop.  The upload itself is the daemon's problem and may overlap;
the work that produces the archive may not.

**Chunk size is a parameter, not a boundary.**  45 MiB is a choice, not a limit
being cleared — CloudKit documents no maximum asset size, and the reason to
chunk is resumable, granularly attributable failure.  Nothing here may treat
the number as a constraint, and nothing may compute a "we fit" check against it.

### Sealing: two passes, and the contract picks the split

`SessionArchive` implements the sender's half of T1–T3.  It is two passes, and
that is not a performance choice — T3 requires the manifest to be uploaded
before any chunk, and the manifest declares a SHA-256 for **every** chunk.  All
of them must therefore exist before chunk 0 is sent, which rules out a fused
hash-and-upload walk outright.

- **Pass 1, `seal`.** Streams the virtual concatenation once, computing the
  per-file digests and the per-chunk digests together, and materialises nothing.
  Peak extra storage: zero.
- **Pass 2, `materialiseChunk`.** Writes one chunk; the caller uploads it, then
  discards it before asking for the next.  Peak extra storage: one chunk.

The storage arithmetic is why the second pass is one-at-a-time rather than a
batch.  Materialising a whole session's chunks up front doubles its footprint on
a device where T5 forbids deleting a recording to reclaim space — the phone
would run out of room with no permitted way to make any.

A chunk is written to a `.partial` name and renamed only once whole, so a file
under the staging name is always a complete chunk: a crash mid-write leaves
something nothing will upload rather than a short chunk everything will.  Its
digest is then re-read and checked against the manifest before the rename, which
catches a storage fault on the device instead of after 45 MiB has crossed the
network.

Staging is **not** under the recordings root — the sweep and the cleanup path
walk that directory and neither knows what a chunk is — and not under `Caches`,
where the system may evict a file at any moment and the disappearance would be
reported as a transfer failure rather than as the eviction it was.

Files are ordered by name.  The order is the sender's free choice *because* T3
gives every file an explicit `offset` and the receiver reassembles from those
rather than re-deriving a sequence; sorting rather than taking directory order
is what makes two seals of one session produce a byte-identical manifest, which
is what makes "chunk 3 is already uploaded" mean anything after a resume.

Hidden files are listed, not skipped.  T3 makes the manifest exhaustive on the
receiving side, so anything quietly omitted here is a file that never transfers
and that nothing reports.

**Eligibility is its own predicate, and deliberately not the sweep's.**  The two
share a reader — one piece of code knows how to find a `terminal: true` record
in a transcript — and share no verdict, because the sweep's guard errs toward
not *writing* and this one errs toward not *sending*.  An unrecognised terminal
type is accepted: the type says how a session ended, not whether it did, and
only the second question is this predicate's.  Refusing would strand a session
written by a newer build on the phone permanently, in exchange for nothing,
since the receiver reads the transcript itself and is the one that adjudicates
what the session is.

The two sweep outcomes that leave a session held — a failed abandonment record
and an unreadable transcript — are excluded from transfer without being named
anywhere in the predicate, and that coupling is worth stating because it is
invisible: they are excluded *only* because the sweep deliberately leaves the
`.active` marker standing for them.  If the sweep ever removed the marker in
those cases, sealing would begin accepting sessions whose transcripts nothing
could read.

R5 clause 4's stability check reports "could not be performed" as its own
outcome, separate from "failed".  The clause is two byte counts separated by a
completed `fsync`, and without the sync in the middle two equal counts are two
reads of one cached value.  A check that did not run must not be spelled the
same way as a check that passed.

The staging root carries the recordings' own protection class and backup
exclusion, applied to an already-existing directory too, for the same reason
`RecordingsLocation` does it: a staged chunk is verbatim recording bytes in a
second location, and a second location with a weaker class undoes the class
decision without changing it anywhere it is written down.  Chunk files are
`0o600` rather than the directory's `0o700` — an execute bit on a data file is a
permission nobody needs and therefore nobody notices.  A session's staging
directory is removed once it holds no chunks: an empty directory leaks nothing,
but a phone carrying a hundred of them reads — to a sweep, to a support log, to
the next author — as a hundred transfers still in flight.

**Where the session lives already satisfies the harder half of retention.**
Recordings are in Application Support, not Caches or `tmp`, so the system does
not reclaim them under storage pressure; keeping a session until the receiver
acknowledges it is achievable rather than aspirational.  What is left here is
detecting the pressure and surfacing it, and never resolving it by deleting an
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

### A warning that arrives after the thing it warns about

`DispatchSourceTimer.cancel()` stops future ticks. It says nothing about a tick
already inside its handler, and the periodic reserve check spends most of its
handler in a filesystem call it deliberately makes off the lock. So the ordinary
close — `writer = nil`, then the engine stops, then the timer is cancelled — can
land in the middle of one, and the check would come back from measuring a disk to
announce how much room is left for a recording that had already ended.

Nothing in the coordinator would have stopped it. The storage arms are
state-agnostic on purpose: a reserve is a fact about the phone, not about the
session, and making the arm care about state would mean a low reserve during
`.starting` says nothing. That generality is right for the event and wrong for
this caller, so the caller checks — `checkStorage` re-reads `writer != nil` after
the measurement and drops the event if the session closed underneath it. Same
defect as the pending start-time event that is dropped when the engine fails to
start, arriving from the other end.

The first test written for this passed against the bug. It asserted that no
storage notice surfaced, and it had closed the session during `start()` rather
than during the tick — because `availableBytes` is also what the writer consults
for its own start-time reserve check — so the tick returned at the first guard
and surfaced nothing for a reason that had nothing to do with the fix. "Nothing
happened" spelled the same as the verdict, in the test written to catch exactly
that. Only mutating the guard back out told the two apart.

The same run found the neighbouring change was worth less than it looked. Moving
`disarmStorageChecks()` above `.stopSession`'s `guard let session` seemed strictly
safer, but no mutant of that move can be killed: the timer is armed only by a
`.startSession` that produced a writer, so a `.stopSession` that finds none never
had one running. It went back where it was, with the assumption pinned by a test
instead — a defence against an unreachable case is indistinguishable from one
that is doing something.

## Seeing the backlog, and clearing it

T8 has two halves and only one of them was built. The phone warns "early enough
to act on it"; acting on it needs somewhere to act, and a way to remove a
session deliberately. "Delete nothing" constrains the software, not the person
holding the phone.

The classification was already there and was throwing away the two parts a user
most needs. `UploadQueue.queued()` reads the failure counts, the stuck set and
the staging ledgers to decide what to transfer next, then filters out the
delivered sessions (uninteresting to a drain) and the stuck ones (so they cannot
hold a slot). Those are exactly the safe delete and the T10 decision. So
`SessionCatalog` reads nothing: it is handed what the queue already read and
partitions it, because `acknowledgedSessionIDs()` is documented as "one record of
a fact, not two that can disagree" and a catalog with its own ledger reader would
have been the second one.

Five standings, and the deletion consequence is a `switch` over them with no
`default` — so a sixth does not compile until somebody has decided whether losing
it is recoverable. A boolean `isSafeToDelete` would have had to pick a side for
every state added later, and the side it would have picked is the destructive
one.

- `recording` — decided first, ahead of everything including `stuck`, so no later
  branch has to remember to re-check. Refused outright.
- `waiting` — the phone holds the only copy. Confirmed, with that sentence.
- `uploaded` — every chunk is up and the Mac has not spoken. T5 says no elapsed
  time turns that into success, so it is not `delivered`, and deleting it is
  still destroying the only copy anyone has confirmed. A ledger that exists but
  has sent nothing is `waiting`, not `uploaded`: reporting it as uploaded would
  put a session the Mac has never seen a byte of behind the gentler confirmation.
- `delivered` — the Mac acknowledged it. The only standing that costs nothing.
- `needsDecision` — T10. Both resolutions are the user's.

Deleting an uploaded-but-unacknowledged session releases its iCloud copies first
and does not proceed if that fails. Once the local session is gone nothing can be
sealed, so no later drain reaches the acknowledgment that would have tidied those
chunks, and they would sit in the user's storage with nothing on the phone
recording that they are there. The refusal is the recoverable direction: the
session is still on the phone and the button still works later. For a delivered
session the release is best effort and the delete proceeds either way — the Mac
already has the recording, so failing to tidy iCloud costs storage rather than
data, and blocking the one delete that loses nothing on a network condition would
leave a full phone with no way out.

Three defects fell out of building it, none of them in the new code:

**A stuck count that outlived its rows.** `report()` read `stuck` from the state
file without intersecting the directories on disk, so a stuck session removed by
any means was counted forever — "1 needs your decision", with nowhere to make it.

**A state file that resets itself on upgrade.** `loadState` swallows a decode
failure into a fresh empty `QueueState`, and the synthesised decoder throws on a
key it has not seen. So adding any field to that struct would silently discard
every failure count and every stuck session on the first launch after the
upgrade. The decoder is hand-written now and tolerates both directions. This is
the widening hazard again with the on-disk file as the consumer that does not
appear in the diff.

**Actor isolation not covering what it looks like it covers.** `drain()` suspends
at `await uploader.upload(...)`, so a `delete` message runs *inside* a drain. It
could remove the directory a transfer was reading, and a delete of a session the
drain had already recorded something about would be undone by the drain's final
`save`, which writes back a snapshot of state taken before the delete happened.
An in-flight session id refuses the first; stripping deleted ids on every write
handles the second.

And two more tests that passed for reasons unrelated to what they claimed —
found by mutation, not by running them:

- The drain-interleaving test deleted the session the drain had *not reached
  yet*, which the loop's own `continue` skips before writing anything about it.
  The strip was never involved. It has to be a session the drain has already
  recorded.
- The migration test asserted a legacy stuck id was absent from `queued()` — an
  id with no directory behind it, which `queued()` could never have returned. It
  held whether the migration ran or not.

That is now four tests in this component that passed against the code they were
written to check. The pattern is the same every time: the assertion's failure
mode and its success mode are the same observation, and only mutating the code
under it tells them apart.

### The instrument that agreed for a reason nobody wrote down

The declared-vs-ran check compared bare method names on both sides. It agreed —
because no two test classes happened to declare the same method name. The day
they do, a class that never ran reads as complete, since every one of its names
is present from the class that did. It compares `Class.method` now, and refuses
outright if it finds a swift-testing `@Test`, which neither side of the
comparison can see. Verified by pointing it at a single-class run and confirming
it reports the 256 that did not run rather than matching.

### Deleting what iCloud will not let go of

The first version of the delete refused when a session's iCloud copies could not
be released. The reasoning was that once the local session is gone nothing can be
sealed, so no later drain reaches the acknowledgment that would have tidied those
chunks, and they sit in the user's storage with nothing on the phone recording
they exist. That part was right. The conclusion was wrong, and agent-icloud —
who wrote the clause — pushed back on it.

What is lost when the session goes is *the record of what to release*, not the
ability to release it. So the record is kept and the session is not. On a failed
release the phone writes an orphan entry into `UploadStaging` — session id,
manifest digest, resident bytes, attempts, and the last thing iCloud said — and
the delete proceeds. Every drain begins by retrying those, so the storage comes
back on the same connection the transfers ride, without the user doing anything.

The refusal also produced the dead end T8 exists to prevent, and it is reachable
from an ordinary flight. A full phone with no signal cannot start a session,
because T8 forbids deleting to make room. The sessions occupying the most space
are precisely the unacknowledged ones. Every delete would refuse. The user could
neither record nor recover, and the one action that fixes it is the one being
blocked. "Delete nothing" constrains software acting unprompted; it never
constrained the user, and the clause says so.

That argument is the one already written down for the *delivered* case one
paragraph earlier — blocking the only delete that loses nothing on a network
condition leaves a full phone with no way out — applied to the case it was not
applied to. The hazard was never about the session being delivered. It was about
the delete being the user's.

`release` returns three cases rather than a `Bool` for the same reason the
consequence is a type: "nothing there" and "could not reach" need opposite
follow-up. Nothing-there is terminal and drops the entry; could-not-reach keeps
it and counts up. Under a `Bool` a permanently unreleasable session would retry
forever with no terminal state — and under the old refusal it would have been
undeletable forever, which is worse than the thing the refusal was protecting.
The uploader deliberately does not guess which one a thrown error is: telling
them apart needs the CloudKit error domain, and the adapter that supplies it is
not written.

### The screen

`BacklogView` renders and decides nothing. Every sentence comes from the catalog
or from the delete outcome — the screen asks to delete, is told the consequence,
and shows that string. The moment the view knows which standings are destructive
there are two copies of that rule, and the one the user reads is the one that
would be wrong.

One decision in `BacklogViewModel` is worth naming because it is the sweep's bug
again, one screen up: a catalog that could not be read does **not** replace the
list. Writing its empty entries over what is on screen would take every session
off it and leave a one-line condition in their place. What is shown is stale
rather than absent, and the condition says which. The empty-state text is also
gated on there being no condition — with one showing, "Nothing is waiting" would
be a claim rather than a report.

The whole screen is built against `NoTransportConfigured`, and that is not a
placeholder. A phone with no CloudKit entitlement is one where every session is
waiting forever, which is exactly the phone that fills up and exactly the phone
that needs this. It reports `.nothingToRelease` rather than a failure, because
nothing was ever uploaded — a `.failed` there would record orphan entries for
chunks that do not exist and leave the phone retrying against an account it has
never contacted.

### A phone that cannot be looked at is not a phone with nothing on it

The screen above was wired up with two `??` fallbacks:

    recordingsRoot: (try? RecordingsLocation.root()) ?? URL(fileURLWithPath: NSTemporaryDirectory()),
    staging: (try? SessionArchive.stagingRoot()) ?? URL(fileURLWithPath: NSTemporaryDirectory()),

Every guard on this screen is built to distinguish a failed look from an empty
phone. `RootStatus` exists for it, the merge was fixed for it, the empty-state
text is gated on `condition == nil` for it. And the wiring defeated all of it in
two lines, by substituting a path that *works*: nothing throws, the listing
succeeds, `.listed` comes back with no entries, and the screen says "Nothing is
waiting to transfer." about a container it never opened.

The trigger is the worst possible one. `RecordingsLocation.root()` fails when
`createDirectory` fails, and a full disk is how that happens — so the phone that
is full reports an empty backlog, and the screen built to let the user free
space tells them there is nothing to free. That is the dead end T8 exists to
prevent, reached from the opposite side of the one the delete refusal reached it
from. `CaptureViewModel.start()` handles the same failure honestly, with
`markDegraded("Could not open the recordings folder on this device.")`, so the
two would have contradicted each other on one screen.

The staging fallback is the quieter half. `queue.json`, the stuck reasons and
the orphan entries all live there, and `NSTemporaryDirectory()` is purgeable by
iOS while the app is not running. Staging sits outside the recordings root
precisely so a record outlives the session it describes; a purgeable substitute
gives that up without saying so, and the orphan ledger's whole premise is that
it survives.

So the source is optional and there is no substitute:

    private static func catalogSource() -> (any SessionCatalogSource)? {
        guard let root = try? RecordingsLocation.root(),
              let staging = try? SessionArchive.stagingRoot()
        else { return nil }
        ...
    }

`nil` reaches `refresh()`, which sets a condition and leaves the entries alone —
the same shape as the deferred-until-unlock case, for the same reason. Both
delete paths report that nothing was deleted rather than returning quietly.

One of those two delete guards started as an accident. `confirmDelete` unwraps
the source again, which read like a defence against something unreachable:
`confirming` is only set by `apply`, after a delete returned, and the source is
immutable. A mutant that replaced it with a silent `return` survived, which
looked at first like the case for deleting the guard. It was the opposite.
`confirming` is a public `@Published var` because the dialog binds to it, so
SwiftUI writes to it from outside this file — the branch is reachable by the one
caller that is not the code you are reading. The mutant did not find a redundant
guard; it found that the guard's only real caller had no test.

The list on the capture screen went at the same time. Interrupted sessions had
their own panel there, and the backlog now badges them on a row that also says
where the session is in the queue — two lists showing one session twice, saying
different things about it. The capture screen keeps a count and a way in.

The substitution itself is not covered by a test, and cannot be honestly: the
simulator's container always opens. What is covered is every consequence of the
source being absent, and the substitution is now impossible to write by
accident, because there is nothing of the right type to substitute.

Proven, headless, on the iPhone 17 simulator — 286 tests, two skipped:

- framing, timestamps, epochs, discontinuity classification, losslessness
- WAV bytes, RIFF header, `.incomplete` lifecycle, transactional start, stop
  ordering, terminal metrics, drop accounting
- format conversion, downmix, resampling ratio, converter tail
- the full capture policy, including every interruption and failure path
- an end-to-end session through policy → framing → writer, asserted against the
  files that land on disk
- launch recovery, including the deferral: that a locked phone is not reported
  as a damaged transcript, that the same failure on an unlocked phone still is,
  that a deferred session keeps its marker and gains no appended record, that a
  directory with no transcript is not stripped while locked, that a second sweep
  after unlock finishes what the first deferred, and that the deferral is not
  surfaced as a warning and claims no phase
- that a root nothing could list is not a phone with nothing to recover: an
  unreadable root is reported as a condition, the same failure on a locked phone
  defers, a root that was never created (every first launch) is an ordinary
  empty phone and says nothing, and a missing root on a locked phone defers
  rather than claiming the app is new
- that a listing failure composes with the findings an earlier sweep carried in
  rather than replacing them, and that a neutral root condition does not
  downgrade a warning about sessions that genuinely need attention
- that a sweep which could not look does not drop the deferrals an earlier one
  carried in, while a sweep that did look still drops the ones it no longer
  finds, so the list neither loses sessions nor grows forever
- that a container the app cannot open at all is a reported condition rather
  than an empty result, and that it reaches the status line
- the periodic reserve check: that it is armed for the life of a session and
  cancelled with it, that a tick arriving after the session closed says nothing,
  that each rung is announced once on the way down and a steep drop announces
  where it landed rather than every rung it passed, that a rung crossed at
  exactly its value is not yet past, that rising back over a rung does not
  re-arm it and only a return above the whole ladder does, that a failed
  measurement is announced once per reason and does not forget which rung was
  already announced, that an empty ladder falls back to the default rather than
  going silent, that the first tick does not repeat what the start-time reading
  said, and that a controller records one session so the ladder cannot outlive it
- that a reserve past the refusal line mid-session is a failure-severity notice
  that closes nothing, in any state including interrupted
- what a sweep's findings become on screen: that a second sweep merges rather
  than replacing, that a still-deferred session is listed once, and that an
  empty sweep says nothing rather than overwriting the status line with ""
- that the backlog screen with no container at all says it could not look
  rather than that there is nothing there, that both delete paths report that
  nothing was deleted rather than returning quietly, and that the confirmation
  path holds when the dialog raised it rather than `requestDelete`
- sealing: eligibility, manifest offsets and digests, chunk boundaries
  interior to a file and file boundaries interior to a chunk, the exact
  multiple that must not gain an empty tail chunk, reassembly back to the
  declared per-file digests, and the refusals for a held session, a
  subdirectory, a file edited after sealing and a file truncated after it
- the staging root's posture, its separation from the recordings root, chunk
  file modes, and the pruning of a session's staging directory once empty
- the upload coordinator and the backlog queue, including that a locked phone
  stops the drain rather than skipping every session and reporting an empty
  backlog
- the seal's restart after a file that fails *mid-read*, reached through the
  progress callback because every other unreadable-file test makes its file
  unreadable before the seal begins and so never enters that path
- that the sealer still refuses something: a guard against the day the seal
  tests, which otherwise assert properties of manifests, stop discriminating
- T8's refusal to start: that a phone with no room throws rather than opening a
  session, that the refusal leaves nothing behind, that the chunk the transfer
  needs is not counted as recordable space, that the refusal returns the policy
  to `idle` (so freeing space and tapping record works) rather than to
  `degraded` (which accepts no further start), that the microphone is never
  opened, and that the refusal names both the remaining time and the action that
  clears it
- both floors at their exact boundary and one second either side.  The warning
  line needs this more than the refusal line does: nothing downstream *acts* on
  a low reserve, so an off-by-one there changes only which sentence a user reads
  and would surface as a failure nowhere else.  A mutation run found exactly
  that gap before this test existed
- that every band of the shipped floor is reachable, which is what stops a
  future edit from making the recorder refuse always or never while every other
  assertion here still passes
- that a reserve which could not be *measured* records anyway and says so: a
  broken ruler is not a full disk, and each way the measurement can fail — no
  bitrate, no capacity, a negative capacity, a floor that would delete the
  warning band — produces the answer that says so rather than a verdict
- that the reserve is measured against a directory that already exists, which is
  the difference between a working check and one that reports every first launch
  as unmeasurable
- that the low-storage warning is surfaced *after* the recording notice rather
  than before it, and is dropped entirely when the engine then fails
- the real `volumeAvailableCapacityForImportantUsage` query, asserted to return
  something: a mistyped resource key returns `nil` rather than failing to
  compile, and would route every device to `unmeasurable` while the injected-
  closure tests above stayed green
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
- any CloudKit operation at all, and whether a long-lived one survives the
  app exits it is chosen for
- background task scheduling: the simulator returns `unavailable` for it,
  so nothing about unattended upload is testable here
- R5 clause 4's `F_FULLFSYNC`/`fsync` on a read-only descriptor: it succeeds
  here, and a simulator's file system is not APFS on a device.  If it fails
  there, every file is `stabilityUncheckable` and nothing transfers — a loud
  failure rather than a silent one, but still unproven
- the protection class of the staging root itself: the simulator reports no
  class, so that one assertion skips.  Its siblings — backup exclusion, and the
  root not sitting under the recordings root — run
- what `volumeAvailableCapacityForImportantUsage` actually reports on a device
  under memory and storage pressure.  It is an estimate of what iOS is *willing*
  to give up, including purgeable space, so the figure can move without any file
  being written or deleted.  The tests pin the key and the arithmetic; whether
  the number is stable enough that "about 20 minutes left" stays true for twenty
  minutes is not measured
- whether a phone genuinely at zero can still create the recordings root.  The
  refusal runs after `ensureRecordingsRoot`, so on a device with no room at all
  the start fails as a directory-creation error rather than as the refusal — a
  loud failure either way, but the wrong sentence on screen
- the deferral against a *real* pre-first-unlock phone.  The tests drive the
  predicate directly and make files unreadable with `chmod 000`, which produces
  the same `EPERM` the platform does but does not prove the platform produces it
  where we expect.  In particular, whether directory listing and `fileExists`
  survive that window is assumed, not measured — the sweep defers rather than
  strips on an uncorroborated existence check precisely because that assumption
  is untested

Per the repo's commit discipline, changes touching hardware behaviour are not
complete until validated in a live session on a device.  Green simulator tests
are evidence about the software, not about the hardware.
