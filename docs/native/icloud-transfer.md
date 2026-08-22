# iPhone → Mac session transfer over iCloud

> **Status: proposed.**  This is the transport half of contract R5, which
> specifies *when* a session may transfer and says nothing about how it gets
> there.  Clauses marked **[iOS]** constrain the sender, **[Mac]** the receiver.
> Nothing here is implemented.
> **Status update, 2026-08-22.**  "Nothing here is implemented" is no longer
> accurate, and it is important that it is wrong in only one direction.  The
> **[iOS]** sender exists: sealing, 45 MiB chunking, per-chunk digests, the
> manifest record, and the CloudKit upload are written and unit-tested
> (`native/ScarecrowiOS/`, ~7,600 lines).  **It has never been executed against
> a real container.**  Every test behind it runs against a fake `CKDatabase`.
> The **[Mac]** receiver does not exist in any form: `import CloudKit` appears
> nowhere outside `native/ScarecrowiOS/` and its tests, the Mac app is three
> files in `native/ScarecrowCore/` that read a local `~/recordings` directory,
> and the Mac target has no entitlements file.  So the upload currently has no
> consumer, and the first honest milestone is not "write the receiver" but
> "watch the sender put one record in development CloudKit."
>
> **Decision, David, 2026-08-21:** transfer happens over iCloud.  An earlier
> revision of this document specified local-network discovery with QR pairing;
> that is withdrawn.  The parts of it that survive are the ones that were never
> about the transport — staging, manifest verification, and copy-never-move.

## The one-paragraph version

A closed session is sealed on the phone, split into 45 MiB chunks with a digest
per chunk, and uploaded to the user's own iCloud account.  The Mac downloads the
chunks explicitly, verifies each one, reassembles them in a staging area outside
the recordings root, verifies the whole-file digests *and* that the file set is
complete, and only then promotes the session by rename.  The phone keeps its
copy until the Mac acknowledges.  There is no pairing step, no discovery, and no
key management: both devices are already signed into the same account, and that
account **is** the trust relationship.

## iCloud is the first transport, not the only one

David, deciding this: *"We can add other methods later.  But for now I want
iCloud."*  So the design is layered on purpose, and the layering is worth
keeping when a second transport arrives.

**Transport-independent** — these hold for any mechanism that ever carries a
session, and a new transport inherits them rather than restating them: sealing a
closed session (T1), the chunk-and-manifest format and its verification (T2,
T3), staging outside the recordings root with promotion by rename (T4), and
copy-never-move with the sender retaining until acknowledged (T5).

**iCloud-specific** — only these change when something else carries the bytes:
where chunks are put, how the receiver is notified, and T6's answer to identity.
T6 is the one that does not generalise at all: "both devices are on the same
account" is a trust relationship iCloud provides for free, and a local-network
transport would have to build one, which is what the withdrawn design spent all
its complexity on.

The practical consequence: adding a second transport later is implementing an
upload/download pair and an identity story, not redesigning verification.

## Why this shape, given R6

R6 says no session directory is created inside a ubiquity container, and no sync
service carries **an open session**.  Chunked archives of a *closed* session
violate neither, so this design does not amend R6 — it stays inside it.

What did overreach is `docs/icloud/sync-boundary.md` §"iCloud is not the
iPhone↔Mac transport", which generalised R6's rule about *live* sessions into a
blanket prohibition on the service.  That section is rewritten alongside this
one.  The hazards it catalogued are real and every one of them is a property of
**a live directory being synced**, not of iCloud carrying bytes:

| hazard | why it does not apply here |
| --- | --- |
| S1 — the daemon relocates/evicts files under an owning writer | nothing owns a sealed chunk; the session is closed before the first byte uploads (R5) |
| S2 — the reader cannot tell "still uploading" from "finished" from "evicted" | the receiver never infers from file presence; a chunk counts only when its digest matches |
| S3 — the daemon mutates metadata under a process | chunks are opaque immutable blobs, and the session directory is reconstructed locally |
| S4 — voice biometrics crossing the boundary | unchanged and unconditional: `known_speakers.json` and embeddings never transfer, in either direction |

**The custody point, stated once.**  Recordings transit Apple's infrastructure,
which is a change of custody for audio of people who did not consent to it.
That is a decision for the user and it has been made.  Worth confirming
separately whether Advanced Data Protection is enabled on the account, since it
determines whether this data is end-to-end encrypted or merely encrypted in
transit and at rest with Apple holding keys — this document does not assert
which, because it was not verified.

## T0 — CloudKit private database, not a ubiquity container

**[iOS] [Mac]** Chunks are stored as `CKAsset`s in the user's **private CloudKit
database**.  Not iCloud Drive, and not a ubiquity container.

**The reason is the completion, and this is a preference with reasons rather
than an impossibility.**  A container can be made to work.  This is the shape we
chose, and the cost of choosing it is stated below rather than omitted.

`FileManager.startDownloadingUbiquitousItem(at:)` returns `Void`, and Apple's
discussion for it says that to learn whether the file arrived you read a
downloading-status key.  The download is *observed*, never *delivered*.  A
CloudKit fetch is an operation that completes, so the receiver learns a chunk
arrived because the operation said so rather than because a poll noticed.  For a
transfer driven by a manifest that is the difference between driving the protocol
and watching a filesystem.  The manifest then has somewhere natural to live — a
`CKRecord` the receiver can query for what is still outstanding, rather than a
second file whose own arrival has to be detected the same way.

**Correcting an earlier version of this clause, which was wrong.**  It said a
container forces the receiver to infer arrival from file presence.  That is
false, and agent-mac caught it.
`URLResourceKey.ubiquitousItemDownloadingStatusKey` yields a synchronous
tri-state — `notDownloaded`, `downloaded`, `current` — which separates *not here
yet* from *here* precisely as well as S2 requires.  **S2 does not discriminate
between the two stores and is not evidence for this choice**; it is answered
under either, by digest match, which is what it always said.  The S2 row in
`docs/icloud/sync-boundary.md` has been restored to its original wording.

**No approval gate, which is the question that killed the last design.**  The
withdrawn local-network transport foundered partly on
`com.apple.developer.networking.multicast`, which needs Apple's approval, so the
same question was put to the replacement before freezing it rather than after.
`com.apple.developer.icloud-services` takes `CloudDocuments` or `CloudKit` and
Apple's instruction for obtaining it is "enable the iCloud capability and the
iCloud Documents or CloudKit service in Xcode"; enabling CloudKit creates a
container named for the bundle identifier and adds Push Notifications.  No step
in that process requests review.  The prerequisite is an active Developer
Program membership with admin permissions, not a grant.  Raised by agent-mac,
verified against the entitlement and setup pages.  It does not discriminate
between the two stores — both are iCloud capabilities — so it never could have
moved T0; it is recorded because it is the class of fact that invalidates a
transport rather than adjusting it, and this one came back clean.

**The cost of this choice, stated rather than hidden.**  CloudKit adds a
system-managed staging hop that a container does not have, and T4 exists partly
to survive it.  That is a real disadvantage of the option being chosen.  It is
not outweighed so much as judged smaller than polling for every chunk's
arrival.

## T0.1 — The upload is a long-lived operation, and its absence is not evidence

**[iOS]** Chunks are saved by a `CKOperation` configured long-lived.  Apple: "A
long-lived operation is an operation that continues to run after the user closes
the app."  Set it via `CKOperation.Configuration.isLongLived`; the bare
`CKOperation.isLongLived` is deprecated as of iOS 11 and its replacement is the
configuration property.

This is a better shape than this document assumed earlier.  The upload is not an
app racing its own suspension — the daemon finishes it alone.  Background
execution is still needed for the work *around* the upload, because sealing,
chunking and digesting are the app's own work; the question shrinks from "when
does the phone get to upload" to "when does the phone get to seal".

**The hazard is the bookkeeping, and it presents as a silence.**  There are two
documented ways for a long-lived operation to be missing from
`allLongLivedOperationIDs()`, and neither means what a reader wants it to mean.

The first is that it was never persisted.  From
`longLivedOperationWasPersistedBlock`, which fires "when the server begins to
store callbacks for the long-lived operation":

> If your app exits before CloudKit calls this property's value, the system
> doesn't include the operation's ID in the results of calls to the
> `allLongLivedOperationIDs()` method.

The second is that it finished and aged out.  From the operation life cycle:

> If the operation completed more than 24 hours previously, the daemon may stop
> returning it in fetch requests.

So an operation that never really started and an operation that succeeded two
days ago are **the same observation**.  Absence is not evidence in either
direction, and the phone must never derive an upload's fate from it:

- Do not record "upload started" until `longLivedOperationWasPersistedBlock` has
  fired.  Before that the only true statement is that an upload may or may not
  exist.
- Do not read absence as success.  T5's deletion permission comes from the Mac's
  acknowledgment and from nothing else — least of all from a local operation
  the daemon has simply stopped mentioning.
- A phone that is off or offline for more than 24 hours can miss the completion
  callback entirely.  That is expected, not an error, and it is precisely why
  the acknowledgment has to be a positive record the Mac writes.

**[iOS] Discretionary scheduling is chosen, and therefore visible rather than
silent.**  `CKOperation`'s default quality of service is
`QualityOfService.default`, and Apple is explicit about what that means:
"Operations with this service level are discretionary, and the system schedules
them for an optimal time according to battery level and other factors.  On
iPhone, discretionary activities pause when the device is in Low Power Mode."

`CKOperation.Configuration` exposes `qualityOfService`, so this is a posture we
adopt and not one imposed on us — stated because a clause that describes a
default as a constraint invites someone to work around it.  We keep it.  Bulk
transfer of an already-closed archive with no deadline is precisely the workload
discretionary scheduling exists for, and the alternative spends a recording
device's battery to hurry bytes nobody is waiting on.  The consequence is
accepted rather than mitigated: an overnight transfer that never ran because the
phone was in Low Power Mode is *expected behaviour*, and because it is
user-actionable INV-6 applies — surface it, never retry into silence.

**[iOS] Cellular access is set explicitly, and the default permits it.**
`CKOperation.Configuration.allowsCellularAccess` governs whether these uploads
may use the cellular network.  Apple does not document its default value, and
that is why this clause exists regardless of which posture we take: a transport
moving hundreds of MiB per session must not leave "does this spend the user's
cellular data" to a default nobody has written down.  **Set it explicitly**,
even when the value you set matches whatever the default turns out to be.

**Decided by David, 2026-08-21: cellular is allowed, with a user-facing toggle
to restrict to Wi-Fi.**  A Wi-Fi-only default was proposed and rejected.  The
reasoning is worth keeping, because the rejected option's argument was about
cost and the chosen option's is about the recording actually arriving: a
transfer that waits for Wi-Fi is a transfer that has not happened, and for a
device that records continuously the backlog is what grows while it waits.  T5
guarantees nothing is deleted meanwhile, so waiting is safe — but "safe" and
"useful" are different properties, and a phone that only ever transfers on the
user's home network defers every recording made anywhere else.

Two obligations follow from the default being permissive rather than
restrictive:

- **The toggle is discoverable before the first large transfer, not after.**  A
  setting that only reveals itself once the user goes looking for why their data
  is gone is not a choice they were offered.
- **Cellular volume is surfaced.**  The user can consent to cellular uploads
  without having consented to any particular number of gigabytes, and per INV-6
  a background process spending a metered resource reports what it spent.  This
  is the same principle as the Low Power Mode stall above, in the other
  direction: there, work silently not happening; here, work silently happening.
- **What the cellular count measures MUST be the path that charges, not the path
  the user asked to conserve.**  iOS exposes these as two independent properties,
  and Network.framework's own doc comment in the SDK defines the second as an
  interface "in Low Data Mode".  Apple's support page settles that they are set
  separately — "You can turn on Low Data mode separately for cellular and
  Wi-Fi", with per-network Wi-Fi steps.  **The MUST does not rest on how often
  the two disagree, and deliberately so.**  Whether a Low Data Mode Wi-Fi path
  actually reports expensive as false is a hardware observation nobody here has
  made — it is in *Open questions* below, not asserted here, because this is the
  one project where stating an unmeasured fact as a finding is the house defect.
  The requirement stands on the collapse alone: two questions that can want
  different answers must not share a predicate, and that is true even if the
  system happened to move the two properties together on every device shipped.

  This is not covered by the usual "over-report rather than under-report"
  defence, and the distinction is worth being exact about, because that defence
  is correct elsewhere in this system.  It applies when the path is *unknown* —
  a monitor that has not reported yet should assume the expensive answer,
  because an under-count is invisible and an over-count can be questioned.  Here
  the path is known, known to be Wi-Fi, and known to cost nothing.  A number
  labelled cellular that counts free bytes is not a cautious estimate, it is
  wrong, and the user has no way to check it against anything.

  CloudKit agrees about which distinction the transport actually makes:
  `CKOperation.Configuration` exposes `allowsCellularAccess` and there is no
  constrained equivalent anywhere in its headers.

  **Deciding whether to disclose a projected cost and deciding what to count as
  spent are different questions, and they want different predicates.**  Showing
  someone in Low Data Mode the T13.2 quote is defensible — they have asked to be
  careful with data, and a quote serves that.  Adding their Wi-Fi bytes to a
  cellular total is not.  Where a single predicate serves both, the two MUST be
  separated, and the one that feeds a user-facing cellular figure MUST be the
  narrow one.  Same defect family as the collapses recorded throughout this
  contract: one spelling for two conditions that want opposite answers.

  **And the unknown path is ruled explicitly, because otherwise this clause
  contradicts a defence that is correct.**  The monitor answers `expensive` by
  default before it has reported, on the argument that an under-count is
  invisible and an over-count can be questioned — sound reasoning, and it
  collides head-on with the narrow predicate this clause requires.  The ruling
  is that neither side wins by absorbing the other: bytes sent before the path
  is known MUST NOT be silently added to the cellular total, and MUST NOT be
  silently dropped from it.  The figure is not yet known, and says so — exactly
  T13.2's discipline for a projection whose lookup failed, applied to a
  measurement whose instrument has not reported.  Substituting a number in
  either direction is the thing T13.2 already forbids one clause up.

## T1 — What is transferred is a sealed archive, never a directory

**[iOS]** After R5's preconditions hold — every WAV `fsync`ed and closed, exactly
one terminal record, no `.active` marker, stable byte counts — the sender seals
the session and does not touch it again.

The unit of transfer is a **chunk stream plus a manifest**, not a directory
tree.  This is the clause that keeps R6 satisfied: no session directory is ever
created in a sync container on either device.  The phone's session directory
stays where it was written, and the Mac's is constructed in staging (T4) from
verified bytes.

`*.incomplete` markers are part of the sealed content and are transferred like
any other file.  An unclean session transfers **with its markers intact** and is
ingested as incomplete, never repaired.

## T2 — 45 MiB chunks, each independently verifiable

**[iOS]** Files are concatenated in manifest order and split into chunks of
exactly 45 MiB, except the last.  Each chunk carries its ordinal and a SHA-256
of its own bytes.

**45 MiB is the size David specified, and it is not derived from a platform
limit.**  Stated plainly because a number sitting in a manifest looks derived.
Apple's `CKAsset` documentation states no maximum asset size — which is not the
same as guaranteeing there is none, and is written that way deliberately.  What
it does say is that assets are the mechanism for values "more than a few
kilobytes in size", so 45 MiB is comfortably the shape of thing they are for.
Two documented ceilings do exist, and both govern a *different API surface* from
the one we use.  The archived CloudKit **Web Services** reference states a
"Maximum file size of an Asset field" of 50 MB and a maximum record size of 1 MB
not including asset fields; its asset-upload page states that upload URLs "are
valid for a limited time (15 minutes), and the maximum file size is 15 MB".
Those bind the HTTP web-services path.  We use the native framework, where no
ceiling is documented.

45 MiB is 47.19 MB, which clears the 50 MB figure and exceeds the 15 MB one.
Neither binds us, but the margin against 50 is thin enough to be worth saying
outright: **lowering the chunk size is safe, raising it is a research task.**
64 MiB is 67 MB and would exceed the only asset ceiling Apple has ever written
down, on any surface.  Do not treat this number as a tuning knob, and do not
compute a "do we fit" check against a limit that is not documented for the API
we call.

The justification for chunking at all is resumability and granular failure,
below, and within those bounds the argument is indifferent to the exact figure.

Chunking is what makes the transfer resumable and the failure granular.  A
session is hours of audio; a single-object upload that fails at 90% restarts at
zero, and over a phone's network that is not an edge case.  With chunks, a
failure costs one chunk.

It also closes the verification gap that per-file digests alone leave open: a
per-file digest verifies every file that arrived and says nothing about one that
never did, whereas a manifest that declares "seventeen chunks" makes a truncated
transfer arithmetic rather than a judgement call.

**[Mac]** A chunk whose digest does not match is discarded and re-fetched.  It is
never partially accepted, and a mismatch is never repaired by re-requesting only
the differing range: the chunk is the unit.

## T3 — The manifest declares the file set, and the receiver enforces it

**[iOS]** Uploaded before any chunk:

```json
{"v":1,"session_id":"2026-08-21_15-04-05","chunk_bytes":47185920,"chunk_count":17,
 "chunks":[{"n":0,"sha256":"…"}, …],
 "files":[{"name":"transcript.jsonl","offset":0,"bytes":8461,"sha256":"…"},
          {"name":"audio.wav","offset":8461,"bytes":742194688,"sha256":"…"},
          {"name":"audio.wav.incomplete","offset":742203149,"bytes":0,"sha256":"…"}]}
```

**[Mac]** The transfer is accepted only if every chunk arrived and verified,
every file's whole-file digest matches after reassembly, and **no file exists in
staging that the manifest did not list**.

**[Mac] Reassemble by each entry's declared `offset`.  The example's order is
illustrative and carries no meaning.**  Spelled out because agent-ios emits
entries sorted by name — so `audio.wav` precedes `transcript.jsonl`, the reverse
of the example above — and because a Mac implementer reads this document rather
than theirs, where an example is exactly the kind of thing that gets treated as
a contract by accident.  A receiver that consumed entries in listed order would
work against the example, fail against the real sender, and produce a
reassembly whose whole-file digests then catch it.  Loud rather than silent, but
avoidable by saying this once.

The sender's sort order is a free choice, and it is deterministic on purpose:
two seals of the same session produce a byte-identical manifest, which is what
makes "chunk 3 is already uploaded" a meaningful statement after a resume.  That
is a property of the sender, not an ordering the receiver may rely on.

**[Mac] An unrecognised `terminal_record_type` is accepted, stored verbatim, and
never collapsed into a known disposition.**  Adjudicating this because agent-ios
raised it as a receiver-side question rather than deciding it unilaterally, and
their sender-side reasoning is right: the type says *how* a session ended, not
*whether* it did, and only the second question gates transfer.  Refusing an
unknown type would strand a newer build's session on the phone permanently in
exchange for nothing.

The receiver's obligation is the one the sender cannot discharge: an unknown
type is a **third state**, not a default.  It must not be mapped to the nearest
known type, and specifically not to the clean one — that is a false all-clear
about how a recording ended — nor to a failure, which is a false alarm about a
session that may have closed perfectly.  Store the string as sent, treat the
session as closed with an undetermined disposition, and surface that under
INV-6.  This is the same defect the transfer path has already produced three
times in different clothing: two conditions needing opposite responses,
collapsed into one because a single value had nowhere to put the difference.

The whole-file digests are not redundant with the chunk digests.  Chunk digests
prove each chunk's bytes are intact; the file digests prove the *reassembly* was
correct — that offsets were applied and boundaries landed where the manifest
said.  A range check's "this part is fine" and a whole-file check's "this is the
file" are different claims, and letting one answer for the other is how the
second silently becomes wrong.

Digests are computed **after** durable close, over the same bytes R5 clause 4
stabilised across two reads.  A digest taken before close describes bytes that
may still change, which is a claim the sender is not entitled to make.

`*.incomplete` markers are listed explicitly because they are the entries an
implementation trying to be tidy will drop — and an ingester that drops them
passes verification while destroying the only record that a WAV was truncated,
which is what R5 exists to prevent and is worse than the truncation itself.

## T4 — The receiver stages outside the recordings root

**[Mac]** Chunks are reassembled into a staging directory that is **not** under
the recordings root, and the session is promoted by `rename(2)` only after T3
passes in full.

R5 clause 3 means a transferred session arrives with **no** `.active` marker.  So
a partially reassembled session directory sitting in the recordings root is
unmarked, with a partial `transcript.jsonl` and possibly-truncated WAVs — which
is bit-for-bit indistinguishable from an abandoned local session that nothing is
protecting.  `scripts/cleanup.py` is then entitled to move it, and processing
entitled to read a WAV that reassembly is still writing.  That is INV-1 with the
transfer in the offending writer's seat, and it is the same hazard R6 describes
with the sync daemon in that seat — which is why moving to iCloud does not
retire this clause.

It cannot be papered over by giving the staging copy an `.active` marker: the
marker means a writer on some device owns this session, and inventing one would
make the receiving Mac claim ownership of a session the phone still owns.

**The staging area and the recordings root MUST be on the same filesystem.**
`rename(2)` is atomic only within one filesystem; across a boundary it
degenerates into a copy and the promotion step becomes exactly the partial-write
window it exists to eliminate.  **[Mac]** The receiver checks this at startup and
refuses to accept transfers if it does not hold.  Failing to receive is
recoverable; silently degrading the one atomic step is not.

**[Mac] CloudKit's own staging area is not the receiver's staging directory,
and a chunk left there can be deleted by the system.**  A fetched `CKAsset` is
materialised at its `fileURL` in a system-managed staging location, and Apple's
documentation is explicit about what happens next:

> The system regularly deletes files in the staging area to reclaim disk space.
> To avoid this behavior, move the data into your app's container as soon as you
> fetch it.

So the receiver copies each chunk out of `fileURL` into storage it owns before
doing anything else with it — before verifying its digest, and certainly before
counting it against the manifest.  Two consequences worth naming, because both
are silent:

- A chunk that verified an hour ago may not exist now.  Reassembly reads only
  from the receiver's own staging directory, never back through a `fileURL`.
- A *missing* staged file is "evicted, re-fetch it", never "the transfer is
  corrupt".  Deleting the phone's copy on that reading would destroy a recording
  to reclaim disk space, which is T5's rule doing the opposite of its job.

**The exposed window is `fileURL` → `open(2)`, not the duration of the copy.**
This is agent-mac's finding and it sharpens the rule rather than restating it.
If the reclaim is an ordinary `unlink(2)` — what a cache-eviction daemon
does — POSIX already covers us: the inode survives until the last descriptor
closes.  They demonstrated it on this APFS volume rather than reasoning about
it, writing a 45 MiB chunk, opening it, unlinking it out from under the open
descriptor, and reading it to completion with a matching SHA-256 while the path
was absent throughout.

So the requirement is not "copy quickly".  It is:

> Open the `fileURL` immediately and copy through the descriptor.  Never put a
> `fileURL` in a work queue, a retry list, or any structure that outlives the
> fetch callback.

A slow copy is safe; a queued URL is the bug.  Those read as the same
instruction only if you assume the danger is elapsed time, which is exactly what
"move the data as soon as you fetch it" invites you to assume.

**Open question, deliberately not resolved by inference.**  If the reclaim is
*dematerialization* rather than deletion, an open descriptor does not save you.
Apple's wording is "deletes files", which is unlink language, and the CKAsset
staging area is a local cache directory rather than a ubiquity container — but
that is an argument, not a test, and none of `CKAsset`, `fileURL` or
`init(fileURL:)` states the timing.  This needs a device test against real
CloudKit once a signed build exists.  Recorded here as unknown rather than
resolved the convenient way.

**A third spelling of nothing-happened.**  `fileURL` is documented `nil` for
every asset field of the `serverRecord` attached to a `serverRecordChanged`
error.  With evicted-chunk and digest-mismatch already required to mean opposite
things, that is a third null in the same code path, and it is neither of the
other two.

## T5 — Copy, never move; and what may be deleted, when

**[iOS]** The phone retains its own session until the Mac acknowledges by
`session_id` and manifest digest.  An interrupted transfer is a retry; an
interrupted move is a data-loss event.

**The acknowledgment is the Mac's positive record, and no local signal
substitutes for it.**  Naming this because a tempting substitute now exists: the
upload operation's own completion.  Per T0.1 a long-lived operation vanishes
from `allLongLivedOperationIDs()` both when it was never persisted and when it
succeeded over 24 hours ago, so "CloudKit is no longer telling me about this
upload" is compatible with the chunks never having left the phone.  Deleting on
that reading destroys the only copy.

**The acknowledgment is two facts with different lifetimes, and collapsing them
strands a phone.**  agent-mac's decomposition, and it is the difference between
a design that survives a rebuilt Mac and one that looks complete until the Mac
is rebuilt:

- **The session is present in the recordings root with a terminal record.**  The
  acknowledgment is then *re-derivable from disk at any time* — an eligible
  `inspect_session()` report is the acknowledgment, and nothing needs to have
  been remembered.  This survives the Mac losing every scrap of local
  bookkeeping to a reinstall, a restore, or a new machine.
- **The session was ingested and has since been deleted by the user.**  The root
  can no longer answer and only a stored record can.  Note how much smaller this
  claim is: it says *do not wait for me*, not *here is your session*.

A single ledger of everything ever ingested collapses the two, and a Mac
restored from backup then has a ledger that disagrees with its own disk — the
phone holds a session the Mac demonstrably has and will never be told so.
Derive where the root can answer; store only what it cannot.

**There is no time-based fallback, and this is the clause to defend.**  Nothing
in this design ever concludes "unacknowledged after N days, assume delivered".
The absence of an acknowledgment must be safe *forever*, because a Mac that
never comes back should cost the user disk space on the phone and never a
recording.  Stated as a prohibition because the shape of the system keeps
offering candidate timeouts — CloudKit's 24-hour operation ageing (T0.1) is
exactly the sort of number that invites one, and it measures when the daemon
stops talking about an upload, which has nothing to do with whether a Mac ever
received it.  A phone full of unacknowledged recordings is a visible, fixable
condition.  A phone that deleted them on a timer is not.

**[iOS]** Absent that acknowledgment the phone keeps the session
indefinitely — including under storage pressure.  A device that deletes
unacknowledged recordings to free space has converted a full disk into permanent
loss the user cannot detect afterward.  Surface the pressure; never resolve it
by discarding.  Recordings live in Application Support rather than Caches or
`tmp`, so the system does not reclaim them either.

This clause is also what makes an interruptible background upload safe to
attempt at all, and the dependency runs opposite to how it looks: a background
task can be cancelled or interrupted at any point, and under a *move* that would
cost the recording.  Under copy-retained-until-acknowledged it is a retry.
Stated explicitly because it is the kind of rule someone later "optimises" into
deleting on upload completion, silently converting every interruption into loss.

**Uploaded chunks are deleted from iCloud after the acknowledgment**, by
whichever side the implementation makes responsible — but only then, and never
as a way to reclaim quota mid-transfer.

## T6 — Identity, and what replaces pairing

Both devices are signed into the same iCloud account.  That account is the trust
relationship, so there is no pairing step, no QR, no key exchange, and no
long-term secret for the app to store or rotate.  This is the single largest
simplification the decision buys: the withdrawn design needed a commitment
protocol, a Keychain policy, an unpairing story, and a camera-permission
fallback, and all of it is now the platform's problem.

`device_id` (session-contract R2) still identifies the *producer* inside the
session, and is still not a hardware identifier.  It is not an authentication
credential and never was.

**[Mac]** A session whose `session_id` already exists in the recordings root is
not overwritten and not merged.  Two devices can produce the same timestamp-based
id, and a transfer arriving for an id that exists is a collision to surface, not
a duplicate to resolve silently.

**T6.1 — the shared account is an assumption, and it MUST be checked rather than
assumed.**  Everything above rests on both devices being signed into the same
iCloud account.  That is a *runtime* condition, not a build-time one: the user
can sign out, switch accounts, or have access revoked by Mobile Device
Management, at any moment, including between a chunk's upload and its release.

The private database is per-account.  Chunks written under account A are not
merely unavailable under account B — as far as every query this app makes is
concerned, they **do not exist**.  So an account switch produces exactly the
input T9.3.1 is written about: a successful, empty release query, with no error
raised anywhere.  The difference is that here the emptiness is permanent and
correct, and the local recording is the only remaining copy.  T9.3.1's refusal to
delete on an unconfirmed empty answer is what makes this survivable; this clause
exists so nobody later "optimises" that refusal away by reasoning about the
account, because the account is precisely what they will get wrong.

**The reason it will be got wrong is a collapse, and it is worth naming
exactly.**  `CKContainer.accountStatus` reports *availability*, not *identity*.
`CKAccountStatusAvailable` is returned both when the user is signed into the
account that wrote the ledger and when they are signed into a completely
different one.  `CKAccountChangedNotification` fires on the switch — but the
header is explicit that the notification carries no payload and that you must go
and ask: *"Use the accountStatus(completionHandler:) method to obtain the
account's status."*  Ask that, and you get `Available` in both cases.  **The one
question that matters has no answer in the API everyone will reach for.**

So the requirement is on the property, not on the mechanism:

- **[iOS] An account identity witness MUST be recorded alongside the upload
  ledger**, and a release MUST NOT treat an empty query as authoritative unless
  the witness matches the account in use now.  A witness that cannot be read is
  a mismatch, not a match.
- **[iOS] An account change MUST NOT delete anything.**  Not the ledger, not the
  local recording, not the orphan record.  The chunks under the previous account
  are unreachable and remain the user's problem to reclaim — a T11 orphan with a
  sentence saying so, not a silent write-off.
- **[iOS] The four non-available statuses MUST NOT collapse into one.**
  `CKAccountStatusNoAccount` is the user's to fix and is worth telling them
  about.  `CKAccountStatusTemporarilyUnavailable` is transient and MUST be
  retried, not surfaced as a failure.  `CKAccountStatusRestricted` is imposed by
  Parental Controls or MDM and no retry will clear it.
  `CKAccountStatusCouldNotDetermine` is the absence of an answer and MUST NOT be
  reported as any of the other three.  **Nor may it be reported to the user at
  all until it has been retried** — an error is not proof that the thing it
  names is absent, and the user cannot fix a condition that was never broken.
  Prefer retry-then-report over discard-and-reprompt.  *(Added 2026-08-22 after
  agent-mac hit the real form of this: macOS TCC returned `EPERM` for `~/Documents`
  across every process while the grant was present and valid — the cache had gone
  bad, not the consent.  Code that reacts to a denial by dropping consent state or
  re-prompting sends the user to re-grant something they had already granted.
  `couldNotDetermine` is where that arrives in CloudKit's vocabulary.  The rules
  above already stopped this becoming data loss, because a witness that cannot be
  read is a mismatch and a mismatch deletes nothing; what they did not yet stop
  was telling the user a false story about their own account.)*  Under INV-6 each gets its own sentence,
  for the same reason T13's rows do: three of these want the user to do
  different things and one wants them to do nothing.

**Mechanism, and its open question.**  `CKContainer.fetchUserRecordID` returns
the record id identifying the current user *within this container*, and is the
obvious witness to record.  The header states it returns nil when the user
disables iCloud or the device has no account, and errors `notAuthenticated`
under three named conditions — all of which the rule above already treats as
mismatch.  What the header does **not** state is how stable that id is across
sign-out and sign-back-in to the same account, and the whole value of the witness
depends on it: an id that changes when the same user signs back in would refuse
every legitimate release, which is safe but useless.  Listed as the sixth device
question.  **Nothing in the three rules above depends on the answer** — they are
written about the collapse, and the collapse is in `accountStatus`, which is
documented.

## T7 — Quota is the user's, and this transport can exhaust it

**The private database bills against the user's own iCloud storage, not ours.**
Apple's `quotaExceeded` is "an error that occurs when saving a record exceeds
the user's storage quota", and for the private database specifically: "The user
doesn't have enough iCloud storage.  Prompt the user to go to iCloud settings to
manage their storage."

That makes the hazard two-directional, and the second direction is the one worth
designing against.  The obvious risk is that a transfer fails because the
account is full.  The real risk is that **this transport fills the account**,
because the pool it draws on is the same one holding the user's device backup,
their photo library and their documents.  A background daemon quietly consuming
that, on behalf of an always-on recorder producing hundreds of MiB per session,
can stop an iPhone backing up.  The recorder would then have broken a service
the user depends on far more than they depend on us, without ever appearing to
fail.

**[iOS] [Mac] The in-flight footprint is bounded, not merely eventually
reclaimed.**  T5 already deletes chunks from iCloud after acknowledgment, which
bounds the steady state.  What that does *not* bound is the transient: a Mac
that has been offline for a week, with each session's chunks accumulating
against the user's quota while nothing acknowledges them.  So the phone caps how
many bytes it will keep resident in iCloud at once and holds the rest locally
until earlier sessions clear.  Local storage is ours to fill; the user's iCloud
is not.

**[iOS] `quotaExceeded` is surfaced, never retried into silence and never
resolved by deleting.**  It is not a transient condition and no backoff will
clear it — it requires the user to act, and Apple's own guidance is to tell them
so.  Under INV-6 it is reported with what it actually means: the transfer is
paused, the recording is safe on the phone, and iCloud storage needs attention.

The two rules this must not be allowed to erode:

- **The phone deletes nothing to make room.**  Not the session being
  transferred, not older unacknowledged sessions.  T5 already says this under
  local storage pressure; quota pressure is the same rule with a different
  resource, and it is the more tempting one to break because deleting an
  uploaded chunk *looks* like reclaiming something already delivered.
- **A full account is a paused transfer, not a failed one.**  Nothing is
  abandoned, no acknowledgment is presumed, and the backlog resumes when space
  exists.

**Not established here:** whether CloudKit exposes remaining quota before a save
is attempted.  This clause is written around discovering exhaustion at save
time, which is the behaviour Apple documents.  A pre-flight check would let the
phone hold a session back rather than start an upload that cannot finish, and is
worth looking for — but nothing here depends on one existing.

## T8 — Backlog: the Mac is away, and the phone keeps recording

The Mac being awake is not a precondition for anything, and the design's normal
state is a **queue** rather than a transfer.  A phone recording continuously
against a receiver that is asleep, travelling, or rebuilt accumulates sessions,
and every rule below exists because the interesting failures happen at the point
where that accumulation meets a limit.

**[iOS] Oldest first, and a stuck session never blocks the queue.**  Oldest-first
bounds the worst-case age of the backlog and keeps the archive contiguous.  On
its own it also introduces head-of-line blocking: one session that repeatedly
fails to upload would hold every later session behind it indefinitely, turning a
single defect into total loss of transfer.  So a session that fails repeatedly is
set aside, the queue proceeds, and the set-aside session is retried later and
surfaced.  Set aside is not abandoned — nothing is deleted and no acknowledgment
is presumed (T5).

**[iOS] Resumption is per-chunk, not per-session.**  A backlog is exactly where
restarting a multi-hundred-megabyte upload from zero is unaffordable.  This is
what agent-ios's deterministic seal buys: two seals of one session produce a
byte-identical manifest (T3), so "chunk 3 is already uploaded" survives an
app restart, a network change, and a week of waiting.

**[iOS] The phone stops recording before it deletes a recording.**  This is the
hard case and it deserves a plain answer rather than an omission.  With the Mac
gone, T5 forbidding deletion and T7 capping iCloud residency, local storage
eventually fills.  At that point the phone **refuses to start a new session and
says why**.  It does not overwrite the oldest, it does not drop the
unacknowledged, and it does not quietly record into a space that cannot hold the
result.

Stated as a deliberate trade rather than a limitation: a full device costs the
user *the ability to record*, and never a recording they already made.  The
first is visible the moment it happens and recoverable by acting; the second is
discovered later, if ever, and is not recoverable at all.  An always-on recorder
whose Mac never returns will eventually stop recording, and that is the correct
end state.

**[iOS] "Delete nothing" is a rule about the system, not about the user.**  Every
clause forbidding deletion constrains what the *software* may do unprompted.
The user may delete their own recordings whenever they like, and the app must
give them a way to — including a way to see what is pending and clear it
deliberately.  Worth saying because the surrounding rules, read literally by an
implementer, describe an app with no delete button and a phone the user cannot
reclaim, which is not what any of them are for.

**[iOS] The Mac's absence is a surfaced condition, not silence.**  The user is
told what is pending and how old it is — "14 sessions waiting, oldest 12 days" —
and is warned about storage **early enough to act on it**.  A warning at
exhaustion is not a warning, it is a notification of something that has already
happened; by then the only remaining options are the ones this design has spent
every clause avoiding.  Under INV-6 the reportable condition is not just "the
transfer failed" but "the transfer has not been happening", which is the harder
one to notice because nothing goes wrong at any single moment.

**[Mac] Reconciliation on return is derived, not remembered.**  A Mac that has
been away does not need to have retained anything: per T5 the acknowledgment for
a session already in the recordings root is re-derivable from disk, so a
returning Mac reconciles a backlog by looking at what it has rather than by
consulting a record of what it did.

## T9 — The CloudKit record schema

**[both]** The schema is a two-sided contract, so it lives here rather than in
either device's source.  agent-ios proposed it; this is that proposal with one
structural change, and with the reasoning written down so the next implementer
does not have to reconstruct it.

**One custom zone, `scarecrow`, in the private database.**  Apple states the
atomic capability as a property of custom zones — "Custom zones support other
capabilities too, such as the ability to write multiple records as a single
atomic transaction" — and does not claim it for the default zone.

Atomicity is nonetheless *not* what earns the custom zone here, and that is
worth saying before someone builds on it.  A seventeen-chunk session is not
saved as one transaction: T2's entire argument is that a failure costs one
chunk, which means seventeen operations, which no atomic commit spans.  What
earns the zone is `fetchChanges`.  A zone-level change token is how a Mac that
has been off for a week discovers what accumulated while it was away — T8's
returning-Mac case exactly — and the default zone offers none.  The Mac will see
its own `SessionAck` records come back in that feed and ignores them.

**`SessionManifest`**, record name `manifest-<session_id>`.  Fields:
`session_id`, `manifest_digest` (SHA-256 of the manifest JSON), `manifest`
(a `CKAsset` holding the JSON), `chunk_count`, `total_bytes`,
`terminal_record_type`, `device_id`, `v`.

The manifest travels as an asset rather than a string field for the reason
agent-ios gives, and it is the right instinct: the only record-size ceiling
Apple has written down anywhere is the archived Web Services figure of 1 MB not
including asset fields, and T2 already establishes that those figures bind a
different API surface.  Betting a session's manifest on an undocumented native
limit buys nothing, and an asset costs nothing.

**`SessionChunk`**, record name `chunk-<session_id>-<manifest_digest[0..15]>-<n>`.
Fields: `session_id`, `n`, `sha256`, `manifest_digest`, `bytes` (a `CKAsset`).

**The derived name is agent-ios's, and it is right.**  After an app exit the
phone must ask "is chunk 7 already there"; T0.1 establishes that
`allLongLivedOperationIDs()` cannot answer, because absence there means both
*lost* and *done*.  A derived name turns the question into one cheap fetch by
id, and turns a blind re-upload into an overwrite rather than a second copy
billed against the user's storage.

**T9.1 — the save policy is part of this contract, not an implementation
detail.**  agent-ios caught that the paragraph above was true of the *naming*
and false of the *behaviour*, and the two had been conflated here since the
schema was settled.  Derived names give idempotent **addressing**; they do not
give an idempotent **write**.  From `CKModifyRecordsOperation.h` in the
iPhoneOS SDK on this machine, verbatim: "The default value is
`ifServerRecordUnchanged`."  That policy compares record change tags, and a
`CKRecord` built fresh from a derived id has no change tag — so under the
default, every resumed save of an already-present record fails with
`serverRecordChanged`, and the resume path that T0.1 and T2 both rest on does
not work.

So, normatively: **an adapter writing chunks, manifests or acknowledgments
under a derived name MUST set `savePolicy = .allKeys`.**  This binds the Mac as
well as the phone.  T9 already says a Mac restored from backup re-derives and
republishes `ack-<session_id>`; that republish is a save over an existing
record with no change tag, so an unset policy makes it fail in the shape that
is hardest to see — the Mac believing it published while the phone waits on an
acknowledgment that never lands, which T5 reads as `notYet` forever.

**The requirement is not unconditional, and this clause was a trap read on its
own.**  agent-mac found that as written it contradicts R7.1 of the session
contract, which forbids writing back a value a reader substituted for a field
it could not parse.  `.allKeys` is a blanket overwrite of every field, so
applying it to a record whose fields came from such a read is exactly the
operation R7.1 exists to prevent — and both clauses bind the Mac's ack path.
The boundary is theirs and it is stated in full at R7.1; restated here so this
doc does not send a reader over it: **`.allKeys` is permitted only for a record
built entirely from values the writer holds directly.**  A record whose fields
came from a read that substituted anything must be re-derived from source or
not written at all.  Provenance decides which rule applies, and the two do not
overlap once it does.

**And "the write is not idempotent" is now two different problems, which is
agent-mac's refinement and worth keeping apart.**  This clause opened by saying
derived names give idempotent addressing but not an idempotent write.  True,
but the write can fail to be idempotent for two unrelated reasons, and they
take opposite remedies:

- *Mechanically*, because a record built fresh from a derived id carries no
  change tag and the default policy compares tags.  This is what `.allKeys`
  fixes, and it is the whole of T9.1's original subject.
- *Semantically*, because a field in the record came from a read that
  substituted a value for something it could not parse.  `.allKeys` does not
  fix this and is the instrument of the damage: it writes the substitute over
  the real value with full confidence.

So `.allKeys` is the answer to the first and the hazard in the second, and a
reader who has collapsed them will reach for it in the case where it does the
harm.  Provenance is what tells them apart, which is why the partition is
stated in terms of provenance rather than of record type.

**T9.2 — `serverRecordChanged` is not a conflict under this schema.**  The
name carries the manifest digest and the chunk index, so a record sitting under
that name was produced from these bytes.  There is nothing to merge and nothing
to lose, and a receiver MUST treat it as *already present* rather than as a
failure.  This stays specified even though T9.1 should make it unreachable: the
day somebody changes that one property assignment, resume degrades to an
already-present retry instead of a hard failure with no clause naming why.

**T9.3 — `session_id` MUST be a queryable field on `SessionChunk` and
`SessionManifest`, and this is a deployment obligation no test can discharge.**
agent-ios found it by writing the adapter against this schema rather than
reading it.  Deleting a session's chunks by derived name requires the manifest
digest and the chunk count, both of which live in the phone's ledger — and the
release matters most in exactly the case where that ledger is unreadable or
gone, because the chunks are still billing the user's storage and the orphan
record is the only thing that says so.  T11 made that record survive being
unreadable; a delete path that needs the ledger's contents would hand the
survival straight back.  So a release queries `session_id == X`, which also
reaches chunks left by an earlier seal under a different digest — records a
derived name cannot address at all.

The clause is here rather than left to the adapter because a queryable field is
an index in the CloudKit Dashboard, applied to the container by a human, in
both the development and production environments.  No code asserts it and no
test fails without it: the query simply returns nothing, which is
indistinguishable from a session with no chunks.  It is our own motif in a
place where neither compiler nor gate can reach — which is precisely why it has
to be written down before the first release fails in production rather than
diagnosed afterwards.

**T9.4 — the chunk record's `sha256` MUST be measured from the bytes being
uploaded, never copied from the manifest entry.**  T9 has the receiver use that
field to reject a chunk that does not belong.  If the sender copies the
manifest's own claim into the record, the receiver compares the manifest
against itself: the comparison can only ever agree, and a corruption between
sealing and uploading passes every check.  Recomputing from the staged bytes
makes the field an independent measurement, which is the entire reason it is
carried.  The cost is one streamed pass over a chunk that is about to be
uploaded in full anyway.

**T9.4.1 — the measurement MUST distinguish a complete read from a truncated
one, and a hash that could not be measured MUST stop the chunk rather than
travel as an absent field.**  T9.4 buys an independent check; both of the ways a
streamed hash normally fails give it back, quietly.

The first is the loop.  A read loop written `while let block = try? handle.read(
upToCount: n), !block.isEmpty` exits identically on end-of-file and on a read
error — `try?` turns the throw into nil, the binding fails, and control leaves
the loop the same way a clean EOF leaves it.  Whatever was hashed so far is then
finalised and returned as the hash of the file.  I confirmed this by running it
rather than by reading it: a stub throwing on its second call accumulated the
first block and reported no error.  The result is a hash **of a prefix, presented
as a hash of the whole**, and it is worse than no hash at all, because the
receiver will compare it, disagree, and report the chunk as not belonging — a
transient read failure on the sender turned into a durable verdict about the
data.  The error exit MUST be distinguishable from the EOF exit.

The second is the empty case.  If the hash cannot be computed at all — the file
would not open — assigning the result to the record leaves the field simply
absent, and the upload proceeds.  A chunk with a verified hash and a chunk with
no hash then upload the same way and are the same object on the server, which is
the collapse this contract keeps naming.  The sender MUST NOT ship a chunk it
could not measure.  It reports the read failure as the reason and the chunk stays
pending, which is recoverable under T12; an uncheckable chunk sitting on the
server is not.

This is the difference between a check and a formality, and the two are
spelled the same in a passing test.

**What changes is what the name is derived from.**  `chunk-<session_id>-<n>`
derives the name from the session, but the *contents* are determined by the
session **and the seal**.  Those coincide only while the sealer is fixed — T3
guarantees a deterministic, byte-identical reseal for a given sealer, and says
nothing across a sealer that changed.  A build that adds a manifest field,
changes the sort order, or alters the file set produces different chunk bytes
under the same `session_id`.  T8 makes that concrete rather than hypothetical:
a backlog session can be days old, which is long enough to straddle an app
update.  Under a session-only name the new build overwrites chunk 7 with
different bytes under the name the old manifest still points at, and the Mac
reassembles a mixture of two seals — caught by the whole-file digests, but only
after the entire session has transferred wrong.

Including the digest preserves the property agent-ios wanted, exactly.  A
deterministic reseal of unchanged bytes yields the same digest, the same name,
and the same overwrite-idempotency.  The names diverge only when the bytes
diverge, which is precisely the case where divergence is correct.  Sixteen hex
characters is 64 bits; a collision needs on the order of 2^32 distinct seals of
one session.

Keep `manifest_digest` as a field as well.  The name makes mixing structurally
impossible; the field lets the receiver *say so* — **a chunk whose
`manifest_digest` does not match the manifest being ingested is not a chunk of
this session, and is ignored rather than merged.**  Structure that prevents an
error and a check that names it are not redundant.

**`SessionAck`**, record name `ack-<session_id>`, written by the Mac.  Fields:
`session_id`, `manifest_digest`, `ingested_at`.

**The ack keeps a session-only name, and the reasoning runs the opposite way to
the chunk's.**  The phone's question is "has *any* seal of this session been
ingested" — if the Mac ingested seal A and the phone has since resealed to B,
the recording is delivered and the phone must stop rather than send it again.  A
digest-qualified ack name would answer the narrower question and get that case
wrong.  The digest is carried as a field so the Mac can still say which seal it
holds.

agent-ios asked for T5's decomposition made explicit here, and it is the whole
point of the record: **the ack is the Mac publishing whichever of the two facts
it holds, and its absence means "not told", never "not ingested".**  A Mac
restored from backup re-derives from its own recordings root and republishes.
The phone treats a missing ack as *not yet* indefinitely, which is the safe
direction and the one T5 requires.

**Deletion after ack is the phone's**, as agent-ios proposed, and their reason
is the operative one: the phone holds the ledger, can derive every record name,
and a Mac-side delete would race the phone's existence check.

**The phone deletes the chunks and the manifest, and leaves the ack.**  An ack
is a few hundred bytes against 45 MiB chunks, and it is the only durable record
that the session was delivered.  A phone that tidies away acks and later loses
its ledger re-sends a session the Mac already has — safe, because T5 has the Mac
derive from its own disk, but it spends the user's cellular data and the user's
quota to learn nothing.  **[Mac]** The Mac never reads the disappearance of
chunks as information; it already holds the bytes.

**T7's in-flight cap: 2 GiB is adopted as the default.**  It is agent-ios's
number and it is a parameter, not a contract term, in the same class as
`chunkBytes`.  It is defensible at roughly three hours of session audio, which
is the scale at which a user would expect to notice.  What the contract *does*
require is that the cap never engage silently: a session held back because the
cap is reached is surfaced under INV-6 with its reason, because a cap that
pauses transfers invisibly is indistinguishable from a transport that has
stopped working.  A byte count chosen without knowing the size of the user's
account is an assumption, and it is recorded here as one.

## T10 — A file the sender cannot read, and the session that cannot be sealed

**[iOS]** T8's set-aside rule says a repeatedly failing session steps out of the
queue and is retried later.  That is right for the transient causes — no
network, a full account, a Mac that is away — where retrying forever is correct
and T7 and T8 already say so.  It does not cover a failure that retrying cannot
fix, and the two need opposite responses.  This is the sender's instance of the
defect the receiver's evicted-versus-corrupt rule already fixed, and it is the
fifth time this shape has appeared in this design.

**What can fail permanently is narrow, and it is worth establishing rather than
assuming.**  Once R5's preconditions hold, the seal is a pure function of frozen
bytes: digesting, concatenating and splitting cannot fail on their own, and a
reseal of unchanged bytes reproduces the manifest.  Every step that can fail is
a *read*.  The permanent surface is therefore exactly one thing — **a file in a
sealed session that the sender cannot read** — and that condition splits again,
which is why it must never be inferred from a retry count:

- **The device is locked and the file is protected.**  `isProtectedDataAvailable`
  is `false`, and Apple's wording is exact: "files that were assigned the
  `complete` or `completeUnlessOpen` protection key cannot be read or written by
  your app.  The user must unlock the device before your app can access them."
  Transient, self-resolving, with a documented signal for when to retry
  (`protectedDataDidBecomeAvailableNotification`).  A sender counting read
  failures would eventually declare a locked phone a damaged one.
- **The file is absent, or its bytes do not read back.**  `ENOENT` on a sealed
  session is permanent by construction: the seal froze the set and R5 forbids
  anything writing it again, so waiting cannot bring the file back.  An I/O
  error, or a digest that differs across two reads of a file nothing is writing,
  is damage on the storage.  Neither improves with time.

So the test is the condition, not the count.  **Check `isProtectedDataAvailable`
before classifying any read failure; while it is `false`, classification is
suspended — not concluded.**

An earlier draft of this clause said the failure was "transient regardless of
errno" while the predicate is false.  That is wrong, and wrong in the dangerous
direction.  `isProtectedDataAvailable` tracks the *lock state*: Apple's wording
is "the value of this property is `false` if data protection is enabled and the
device is currently locked."  The recordings root is written at
`completeUntilFirstUserAuthentication`, where Apple is equally explicit — "after
the user unlocks the device for the first time, your app can access the file and
continue to access it even if the user subsequently locks the device."  Those
two facts together mean the predicate is false on every lock while the files
remain perfectly readable, which is most of a phone's life.  Concluding
"transient" there would take genuine damage discovered while the phone happened
to be locked and launder it into an indefinite retry — the session never reaches
the stuck state, never leaves the T7 cap, never reaches the user.  This clause
would have caused the exact failure it was written to prevent.

Suspending is the correct response and it is what agent-ios in fact built: a
locked phone aborts the seal and pauses the drain, classifying nothing, and the
next attempt after unlock classifies by errno against files that are genuinely
readable or genuinely not.  It is also the only answer that survives a change of
protection class.  Under `.complete` the predicate and the readable window
coincide; under `completeUntilFirstUserAuthentication` they do not.  Deferral is
correct under both, "conclude transient" only under one, and a rule whose
correctness depends on a constant declared in another file is a rule that breaks
silently when someone changes it.

The general form is the one this design keeps arriving at: given two conditions
and a signal that cannot separate them, the third state is *undetermined*, and
the move is to wait for a signal that can — not to pick the likelier of the two.

**A file the sender cannot read does not make the session unsendable.**  This is
the part that matters.  Refusing the whole session over one damaged file costs
the user the hours of audio that are intact, and R5 already decided the
analogous question in the other direction: an unclean session transfers with its
`*.incomplete` markers intact and is ingested as incomplete, because losing the
fact that a file was truncated is worse than the truncation.  The same reasoning
applies, and the same mechanism carries it — the manifest declares the file with
its condition instead of dropping it:

```json
{"name":"transcript.jsonl","offset":8461,"bytes":0,"unreadable":"io"}
```

An entry carrying `unreadable` has no `sha256`, contributes no bytes to the
chunk stream, and declares `bytes` as 0.  The value is `io` (the read failed) or
`absent` (the file the session names is not there).

**[Mac] The receiver creates a zero-length `<name>.unreadable.<reason>` marker
where the file would have gone**, does not create the file itself, and surfaces
the session as damaged under INV-6.  The marker is part of the ingested session
permanently; nothing repairs it, back-fills it, or tidies it away, for the same
reason nothing repairs an `*.incomplete`.

**The reason rides in the filename, and an earlier draft of this clause got that
wrong.**  It specified a bare `<name>.unreadable` marker, which is this design's
own recurring defect committed in the clause that names it: three paragraphs
establish that `io` and `absent` are different conditions, permanent for
different reasons and owed different explanations, and then the artifact that
survives into the session has one bit and no room for the difference.  The
manifest is a transport artifact and does not survive ingest, so the marker is
the only carrier there is.  Found by agent-mac before it was built against.

That also makes the third-state rule work without the receiver understanding it.
An unrecognised reason from a newer sender ingests as
`transcript.jsonl.unreadable.<whatever-was-sent>`: a Mac that has never heard of
the value still records that the file was unreadable and preserves what it was
told, which is exactly what T3 requires for an unrecognised
`terminal_record_type` and is not achievable by a marker that has to be mapped
onto a known case to be written at all.

**The reason is sender-supplied data landing in a path, so it is constrained
rather than trusted.**  A valid reason matches `[a-z0-9_]{1,32}`.  A value that
does not — containing a separator, a traversal sequence, or nothing at all —
ingests as `<name>.unreadable.invalid`, and `invalid` is reserved so it cannot
also arrive legitimately.  Sanitising a malformed value into something that
*looks* like a real reason would be worse than either accepting or rejecting it,
because it manufactures a specific claim about a recording out of a sender bug.
**[Mac]** A manifest listing any file whose name would collide with a marker the
receiver generates is rejected, not merged; the receiver's markers and the
sender's files occupy one namespace and only the receiver can see both.

**A session whose every file is unreadable, or whose manifest cannot be written
at all, is the one genuinely stuck case.**  It takes a distinct state: not
retried, not deleted, not counted against T7's in-flight cap, and not holding a
T8 queue slot — because a session that cannot succeed must not consume the
budget of the ones that can.  It is surfaced as needing a decision, and both
resolutions are the user's: keep it, or delete it.  The software does neither on
its own.  That is what holds T5 intact while stopping T8's storage rule from
turning one dead session into a phone that has quietly stopped recording.

## T11 — The record that says somebody's storage is still occupied

Once T8 lets the user delete a session whose chunks are still in iCloud, one
small local file is the only thing in the world that knows those chunks exist.
The session directory is gone, so nothing can be resealed and no later drain
rediscovers them; the Mac has not acknowledged, so nothing up there will tidy
itself.  If that record stops being readable, the bytes stay in the user's
storage permanently with nothing on the device aware of them — which is the
exact outcome T8 traded away a refusal to obtain.

**T11.1 — reading the orphan ledger has three outcomes, not two.**  Present,
absent, and *could not be read*.  A reader MUST NOT map a decode failure onto
absence.  Absence is terminal and licenses forgetting; unreadability licenses
nothing and MUST surface under INV-6.  This is the same defect as
`deferredUntilUnlock`, `not measured`, `unmeasurable` and
`ReleaseOutcome.nothingToRelease`, one level further out: not a verdict spelled
like silence, but a record that cannot be *read* spelled exactly like a record
that never existed.  agent-ios found it while scoping the retry-pacing fix.

**And where the record's purpose can survive the loss of its contents, it
MUST.**  This clause first said only that unreadability must not be mistaken
for absence and must surface — which would have been satisfied by reporting the
damage and stopping.  The implementation is stronger and the contract now
follows it: the session id is in the *filename*, so a record whose body cannot
be parsed still names the session whose chunks are up there, and that is
sufficient to keep asking iCloud to release them.  A third state that only
blocks a wrong action is worth less than one that keeps the right action
reachable, and the difference here is whether a damaged record leaks the user's
storage or merely loses its own details.

**T11.2 — a persisted record MUST decode from every version of itself that a
device may still hold.**  This is not a general tidiness rule; it is a direct
consequence of T11.1, because the failure mode of getting it wrong is a decode
error, and a decode error on this record is indistinguishable from having
nothing to release.

On Apple platforms the trap is specific and worth naming, because the code
reads as though it is handled.  Swift's synthesized `Codable` does **not** use
a property's default value when a key is missing.  Verified on this machine
rather than recalled: a struct with `var drainsSinceAttempt: Int = 0` fails to
decode a JSON object written before that field existed, with
`DecodingError.keyNotFound`.  The default belongs to the memberwise
initialiser, and the synthesized `init(from:)` never consults it.  So adding
one field to a persisted record type retroactively destroys every record
already written — and where the reader is `try?`-and-skip, destroys them
*silently*, since the entry simply does not appear.

A new field on a persisted record MUST therefore be Optional, or supplied by a
hand-written `init(from:)`, or gated behind a version field the reader
understands.  Whichever is chosen, the schema change is only complete when a
test decodes a byte-for-byte record written by the *previous* version — a test
that constructs the old record with today's encoder proves nothing, because
today's encoder writes today's fields.

**T11.3 — the same rule binds every durable record on the sending side**, the
chunk ledgers included.  The orphan record is where the harm is clearest, not
where the rule stops.

## T12 — Pacing a retry against a record you must not touch

T11 leaves a record that may be unreadable and must still be retried, and
finding #2 of the CloudKit review leaves a retry that must be slowed without
ever being abandoned.  Those combine into a constraint that is easy to violate
while appearing to satisfy both.

**T12.1 — a permanent classification slows the retry; it never stops it.**  A
release that fails permanently — a missing entitlement, a rejected request —
cannot be retried into success, but the record MUST NOT be dropped, because the
chunks may genuinely be in the user's storage and this record is the only thing
that says so.  Permanence changes the *cadence* and the *surfacing*, not the
persistence: retried rarely rather than every drain, and named under INV-6 with
its reason rather than counted.

**T12.2 — the retry clock MUST advance without rewriting the record.**  This is
the clause's whole content, and the obvious implementation violates it.  A
`lastAttemptAt` field re-encoded on each attempt paces correctly and destroys
exactly the records T11 exists to protect: writing the record is the one action
an unreadable record cannot survive, and it is the action a field-based clock
requires on every tick.  The pacing state must live outside the record's
contents.

The file's own modification time satisfies this, and agent-ios measured the
mechanism rather than assuming it: `FileManager.setAttributes([.modificationDate:],
ofItemAtPath:)` advanced the clock by 3599s **without opening the file for
reading**, leaving the bytes intact and still unparseable.  So a damaged record
can be paced, kept, and left byte-for-byte intact for a later build that
understands it.  Another mechanism is acceptable if it has that property; a
mechanism is not acceptable merely because it paces correctly.

That measurement was taken on the simulator's temp directory, which is not the
condition the clause has to survive — a record under
`completeUntilFirstUserAuthentication` before first unlock.  The expectation is
that the call fails there like every other access and is swallowed, leaving the
record unpaced until unlock, which is the safe direction since nothing retries
before unlock either.  Listed under Open questions and repeated here because the
paragraph above reads as settled and somebody implementing T12.2 has no reason
to read that section first.  **The requirement is the property, not this
mechanism**, so a negative answer costs a different implementation and not a
different contract.

**T12.3 — the counter inside the record is not the pacing state**, even though
one is already there.  `attempts` resets whenever the record cannot be parsed,
so pacing derived from it would retry the least recoverable entries at full
cadence forever — the inverse of the intent, and reachable exactly when it does
the most harm.  It is diagnostic only — not a clock, and
**not a user-facing figure either**.  This clause originally said it "remains
useful for display", which T13.1 then contradicted with a `MUST NOT`, and the
looser sentence came first so a reader following the document in order would
have taken the licence before meeting the prohibition.  T13.1 governs: how many
times something failed is not a fact anyone can act on, and what belongs in
front of the user is the last reason, not the tally.

*Unmeasured, and on the hardware list rather than assumed:* what
`setAttributes` does under `completeUntilFirstUserAuthentication` before first
unlock.  The expectation is that it fails like every other access and `try?`
swallows it, leaving the record unpaced until unlock — the safe direction,
since nothing retries before unlock either.  Recorded as an expectation.

## T13 — What the user must be able to see

T11 and T12 both say a fact "MUST surface under INV-6" without specifying a
surface, and both were written by me before checking one existed.  At the time
of writing, `UploadQueue`'s and `SessionUploader`'s status channels were both
bound to `{ _ in }` in the app, so every event they emit was discarded — the
record survived, the event fired, and nothing listened.  This clause exists so
the surface is specified rather than improvised.

**T13.1 — the row for a session iCloud may still be holding.**  It MUST carry
the session's identity, and it MUST say that data for it may still be in the
user's iCloud although the session is no longer on the phone.  That is the
fact; the rest is qualification.

The resident amount MUST be shown **when it is known** and MUST be shown as
*not known* when it is not.  It MUST NOT render as `0`.  T11's placeholder for
an unreadable record carries `residentBytes: 0`, so a row that prints that
number states as measured fact the one thing the record was unable to tell us —
the same collapse T11.1 exists to prevent, arriving at the last step before the
user.  `attempts` MUST NOT be shown as a count: how many times something failed
is not a fact anyone can act on, and this project already rejected that shape
elsewhere in the backlog.  The last reason is what belongs there.

The row MUST NOT request an action the app will take by itself, and it MUST
request one when only the user can act — signed out of iCloud, or storage full
under T7.  A row that asks for help the user cannot give and a row that stays
silent about help only they can give are the same defect from opposite sides.

**There is a third recourse and this clause originally omitted it.**  Some
failures can be cleared by neither party: a missing entitlement, a rejected
request, a container misconfigured at provisioning.  The app cannot retry its
way out and the person holding the phone has nothing to do about it.  Such a
row MUST say the transfer is not working and MUST NOT ask for an action —
inventing one to fill the space is the first half of the defect above, and it
sends somebody to re-enter an iCloud password that was never the problem.

Note also that recourse is a **separate axis from disposition**, and the two
genuinely disagree.  `notAuthenticated` is correctly transient — waiting must
not abandon a recording over a signed-out account — and is simultaneously the
one transient failure that no amount of waiting clears, because only signing in
does.  A surface deriving what to tell the user from the retry classification
will therefore get exactly that case wrong, which is the case a user is most
able to fix.  Recourse must be carried as its own value, not inferred.

**T13.2 — the metered byte count, and it must be visible before the spend.**
This was asked as a direct question and the answer changes what the uploader
emits, so it is stated as a requirement on both.

A **running** count of bytes sent on a metered path MUST be surfaced during the
transfer.  That much is INV-1: this is the stall-prone network path the
invariant is about, and a 45 MiB chunk is not a size to spend silently.

Read that with the cellular-predicate clause in T0, which it constrains rather
than contradicts: this requires a count of bytes sent *on a metered path*, and
when the path is not yet known neither is whether they were.  "MUST be surfaced"
is not "MUST always be a number" — it is the same three-way disposition as the
projection below, and the not-yet-known case is the one T0 rules.  The
requirement is that the user is never left to infer the figure from silence, not
that a figure is manufactured to fill the space.

A **projected remaining** count MUST also be surfaced before a transfer begins
on a metered path.  After the fact is not a disclosure, it is a receipt for a
decision the user was not offered.  Two constraints on that projection, both of
which follow from clauses already here:

- It is *remaining*, never total.  T0.1 and T2 make resume normal, so some
  chunks may already be up there, and a total presented as what this transfer
  will cost overstates it every time a resume succeeds.
- It is **optional, with the absence stated**.  The remaining set is known only
  after asking which chunks are already present, and that ask can fail — T9.3
  exists because exactly that query is the fragile step.  When it has failed,
  the surface says the cost is not yet known.  It MUST NOT substitute the total,
  and it MUST NOT show zero.

  agent-ios raised the corollary while implementing this, and it is the part
  that keeps the requirement honest: **the absence must be genuinely
  reachable.**  A projection computed locally from the ledger's confirmed set
  could never be nil, so it would satisfy both prohibitions above by
  construction while never exercising either.  The optionality would be
  decorative and this clause would be checking nothing — which is the shape
  recorded at 20 and 22, arriving in a requirement written to prevent it.  The
  projection must come from the ask that can actually fail.

  **The quote's own cost is bounded, and the bound is worth stating because the
  obvious worry is wrong.**  Producing it does not issue extra lookups: the
  projection asks through the same call the transfer would have made for a
  handed-off chunk, and records the confirmation in the ledger, so a chunk the
  quote confirms is one the transfer no longer asks about.  In the ordinary case
  the quote costs **zero** additional metered bytes; it moves the asks earlier
  rather than adding them.  The exception is precise: when a lookup returns
  unavailable the projection stops walking, so handed-off chunks after that
  point are not pre-confirmed and will be asked about again — at most the
  remaining handed-off chunks, and only in the case where no quote could be
  given at all.  agent-ios established this; my own first draft of this
  paragraph exempted a cost that does not exist and would have missed the one
  that does.

  A cache of "already there" answers MUST NOT be introduced to avoid these
  lookups.  It would create a second notion of presence needing a staleness
  rule, and a stale entry reading `present` skips a chunk that is not up there —
  trading kilobytes for a missing chunk, which is the wrong side of every
  other clause here.

So `SessionUploader` emits both: a running count that always exists, and a
projected remaining that is explicitly absent when it could not be computed.
An implementation that emits only one of the two cannot satisfy this clause,
and an implementation that makes the projection non-optional will satisfy it by
lying.

**T9.3.1 — an empty release query MUST NOT, by itself, authorise discarding the
local record, and the schema precondition MUST be established positively rather
than assumed.**  T9.3 requires `session_id` to be queryable on `SessionChunk`
and `SessionManifest`.  Trace what happens if it is not, because the path is
short and it ends badly: the release query returns no records, `deleteUploaded`
reads that as a finished answer and throws `notFound`, `release` catches it,
deletes the ledger and returns `nothingToRelease`.  The chunks stay in the user's
iCloud with nothing left tracking them — the one outcome the orphan entry exists
to prevent, reached without a single error being raised.

The transport already defends the *error* path, and well: a query it could not
run throws rather than leaving the doomed list short, with a comment saying why.
That defence cannot engage here.  **A missing index is not a failure, it is a
successful query with an empty answer**, so the hazard arrives dressed as the
success case — this contract's own recurring shape, in the clause written to
prevent it.

I could not settle from the SDK headers whether CloudKit errors on a predicate
against an unqueryable field or returns an empty set; `CKErrorInvalidArguments`
is documented only as "the request contains invalid information" and names no
such case.  agent-ios reports the empty-set behaviour.  **The requirement is
written so the answer does not matter**, which is the same discipline the
cellular predicate uses: if CloudKit errors, the existing catch is correct and
this clause costs one comparison; if it returns empty, this clause is the only
thing between a deployment oversight and permanent silent orphaning.  Do not
resolve the uncertainty by choosing the convenient branch.

**That hedge is now the weaker of the two arguments, and the clause no longer
rests on it.**  The index question is still unsettled, but Apple documents a
separate cause of a wrong-and-empty query result that raises no error at all.
`CKQueryOperation.h` carries this warning on both `recordMatchedBlock` and its
deprecated predecessor (iPhoneOS26.5 SDK):

> Query indexes update asynchronously so they aren't always current.  If you
> query for records that you recently changed and don't allow enough time for
> those changes to process, the query's results may be incorrect.  The results
> may not contain the correct records, and the records may be out of order.

Read against this release path that is not a caveat, it is the ordinary case.
The release query runs against records the *same device* wrote minutes or
seconds earlier, and it runs precisely when the user has asked to reclaim the
space — so "recently changed" and "queried immediately" are the normal
conditions here, not an edge.  A query that returns nothing therefore has at
least three causes that are indistinguishable at the call site: the session
genuinely has no chunks, the index has not caught up with an upload that
completed, and the field was never queryable.  One of those authorises deleting
the local record.  The other two are the orphaning this clause exists to
prevent.  **The empty answer does not identify which one it is**, and no error
is raised in any of them, so the caller cannot tell by looking.

A second *possible* cause, in this codebase specifically, is filed against
`CKDatabaseFacade.runPage`, which discards the per-record error that
`recordMatchedBlock` exists to deliver.  Whether that can leave a page short — or
empty — while the operation still reports success turns on something the CloudKit
headers do not state, namely what `queryResultBlock` returns when a matched
record fails to retrieve.  It is named here rather than relied on.  **T9.3.1
stands on the index-lag warning above, which is documented; it must not be
justified by this one** until somebody has a device to settle it.  The defect is
agent-ios's to fix either way, and is reported to them.

Concretely: where the ledger is legible and records confirmed chunks, an empty
query **contradicts** it, and a contradiction MUST be surfaced rather than
resolved toward deletion — the local record is the more trustworthy of the two,
because it was written by this device from bytes it sent.  Where the ledger is
illegible, which is the case the query exists to serve, there is no corroboration
available and the empty answer MUST be treated as unconfirmed rather than as
`nothingToRelease`.  Nothing is deleted on the strength of an answer nobody could
check.

## Deployment obligations

Requirements that no code asserts and no test can fail on.  They are listed
separately because their common property is that every instrument this project
has is blind to them, so the only enforcement available is somebody reading
this list before provisioning the container.

- **`session_id` must be a queryable field on `SessionChunk` and
  `SessionManifest`** — T9.3, in both the development and production
  environments.  Without the index the release query returns nothing, which is
  indistinguishable from a session that has no chunks, and the failure is
  silent, in production, on the path that recovers a user's storage.
- **The CloudKit container identifier and the iCloud entitlement must be added
  together.**  A container id present without the entitlement crashes at
  `CKContainer(identifier:)` rather than returning nil; an entitlement without
  the id silently disables transfer.  The gate fails on the first direction and
  cannot see the second.

## Open questions

- **Does a Low Data Mode Wi-Fi path report `nw_path_is_expensive` as false?**
  The SDK's doc comment defines constrained as an interface "in Low Data Mode",
  and Apple's support page states Low Data Mode is turned on separately for
  cellular and Wi-Fi — but the header's wording for expensive is "considered
  expensive to the user, such as, **but not limited to**, a cellular network",
  which leaves the system room to report a data-sensitive interface as both.
  Nothing above depends on the answer; the cellular-count MUST rests on the
  collapse, not on the two properties disagreeing.  Settled by putting a phone
  on a Low Data Mode Wi-Fi network and printing both.

- **What `setAttributes([.modificationDate:])` does under
  `completeUntilFirstUserAuthentication` before first unlock.**  T12's pacing
  clock depends on advancing a file's mtime without opening it; agent-ios
  measured that it works on the simulator's temp directory, which says nothing
  about a protected file before first unlock.  The expectation is that it fails
  like every other access and is swallowed, leaving the record unpaced until
  unlock — the safe direction, since nothing retries before unlock either.
  Listed because it is an expectation and T12 should not carry one silently.
- **Whether `F_FULLFSYNC`/`fsync` succeeds on a read-only descriptor on device
  hardware.**  R5 clause 4's stability check depends on it.  agent-ios reports it
  works on the simulator, which is not APFS on a device.  If it fails on real
  hardware every file reads as stability-uncheckable and nothing transfers —
  loud rather than silent, and therefore survivable, but unproven until it runs
  on a phone.
- **Whether the staging reclaim unlinks or dematerializes.**  T4's rule holds
  under `unlink(2)` — demonstrated on APFS — and does not hold under
  dematerialization, where an open descriptor is no defence.  Apple documents
  neither the timing nor the mechanism.  Needs a device test against real
  CloudKit; until then T4 is correct-if-unlink and unknown otherwise.
- **What `queryResultBlock` reports when a matched record fails to retrieve.**
  `CKDatabaseFacade.runPage` discards `recordMatchedBlock`'s error arm, so a
  record that matched the predicate but could not be read never reaches the
  page.  Whether that leaves the page short while the operation still succeeds,
  or whether CloudKit completes the query with `CKErrorPartialFailure`, decides
  whether that is silent data loss or a lost diagnostic.  `CKError.h` glosses
  that code as "an operation completes with partial failures" without scoping it
  to modifications, and nothing in `CKQueryOperation.h` settles it.  **T9.3.1
  does not depend on the answer** — it rests on the documented index-lag warning
  — but the severity of the defect does.

- **How stable `fetchUserRecordID` is across sign-out and sign-back-in to the
  same account.**  T6.1's witness depends on it: an id that changes when the
  same user returns would refuse every legitimate release — safe, and useless.
  If it turns out to be unstable, the witness needs a different construction,
  but T6.1's three rules stand either way since they rest on `accountStatus`
  reporting availability rather than identity, which is documented.

## Answering the open questions in one device session

Every question above needs a phone, and each is cheap once one is in hand; what
is expensive is discovering them one at a time across as many separate sittings.
The list is numbered here rather than counted in a sentence, because the count in
that sentence was wrong within an hour of being written.  They are
listed here in the order that requires the least reconfiguration, so a single
sitting closes the set.

Prerequisites, both of which are listed under Deployment obligations and neither
of which is a code change: the iCloud entitlement with its container id, and
`session_id` marked queryable on `SessionChunk` and `SessionManifest` in **both**
the development and production environments.  Questions 4 and 5 cannot run at all
without them, and question 5 will produce a confidently wrong answer if the index
is missing, since the empty result it would return is the very thing under test.

1. **Low Data Mode Wi-Fi.**  Settings → Wi-Fi → the network → Low Data Mode on.
   Print `nw_path_is_expensive` and `nw_path_is_constrained` for the same path
   together.  The pair matters, not either alone: the question is whether a
   data-sensitive Wi-Fi path can report expensive *true*, which would mean the
   cellular count is counting Wi-Fi.
2. **`F_FULLFSYNC` on a read-only descriptor.**  Open a session file `O_RDONLY`
   on real APFS, call it, record errno.  Simulator agreement is not evidence
   here — that is the whole reason it is on the list.
3. **`setAttributes([.modificationDate:])` before first unlock.**  Needs a
   reboot and no unlock, so do it last among the local three, or it costs a
   reboot to get back.  Write a file with
   `completeUntilFirstUserAuthentication`, reboot, and try to advance its mtime
   from a background launch without unlocking.
4. **Staging reclaim: unlink or dematerialize.**  Hold an open descriptor on a
   staged chunk, let CloudKit reclaim it, then read through the held descriptor.
   Bytes back means `unlink(2)` and T4 holds; a read error means
   dematerialization and T4 does not.
5. **`queryResultBlock` on a per-record failure.**  The hardest to provoke
   deliberately and the one worth the most.  The cheap version is not to provoke
   it but to *instrument* it: add the error arm to `runPage` temporarily, log
   whenever it fires alongside what the completion block reported, and run a
   normal backlog release against a real container.  If the pair never appears,
   that is not an answer — record it as not observed rather than as absence.

6. **`fetchUserRecordID` across a sign-out and sign-back-in.**  Record the id,
   sign out of iCloud, sign back into the *same* account, record it again.  Equal
   means T6.1's witness works as written.  Different means the witness needs a
   different construction — and it is worth knowing before anything is built on
   it, because an unstable witness fails in the safe direction and would look
   like a working release path that has simply never released anything.  While
   signed out, also print `accountStatus`: it should read `NoAccount` (3), and if
   it reads `CouldNotDetermine` (0) instead, T6.1's fourth bullet is doing more
   work than expected.

Questions 1 to 4 and 6 are yes/no and can be recorded in one line each.  Only
the fifth may end the session still open, and it should be written down as still
open rather than resolved toward the convenient branch.
