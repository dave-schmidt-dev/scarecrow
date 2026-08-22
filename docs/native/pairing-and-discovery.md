# Pairing and discovery (iPhone → Mac session transfer)

> **Status: proposed.**  This is the transport half of contract R5, which
> specifies *when* a session may transfer and says nothing about how the two
> devices find or trust each other.  Clauses marked **[iOS]** constrain the iOS
> client and are agent-ios's to accept or push back on; clauses marked **[Mac]**
> constrain the receiver.  Nothing here is implemented.

## The one-paragraph version

The Mac advertises one declared Bonjour service on the local network; the phone
browses for it.  Trust is established once, by the user, through an optical
channel: the Mac shows a QR code, the phone's camera reads it, and the code
carries enough material to authenticate an ephemeral key exchange rather than
being the long-term key itself.  The resulting key lives in each device's
Keychain, never in iCloud, and authenticates a TLS 1.3 connection on every
later transfer.  Discovery publishes nothing that identifies a device across
networks.  The receiver copies into a staging area outside the recordings root
and promotes by rename only after verifying a manifest that covers the file
*set*, not merely the files that happened to arrive.

## What carries a session, and what does not

`docs/icloud/sync-boundary.md` rules out iCloud as the transport, and R6 rules
out a session directory living in a sync container at all.  This document adds
the two other tempting shortcuts, ruled out for the same reason — each replaces
a failure the code can see with one it cannot:

- **No relay server, and no account.**  A relay makes recordings transit
  third-party infrastructure, which is a change of custody for audio of people
  who did not consent to it.  It also introduces "the server has it but the Mac
  does not" — a fourth state on top of S2's three.
- **No AirDrop, Files, or share-sheet hand-off.**  These deliver a *user-chosen*
  subset to a *user-chosen* destination.  A session is a directory whose value
  is its completeness: `transcript.jsonl`, every declared WAV, and every
  `*.incomplete` marker.  A transport that lets the human drop one of those
  silently produces a session that reads as clean and is not.

## Discovery

### P1 — The Mac advertises; the phone browses

**[Mac]** The receiver runs an `NWListener` advertising `_scarecrow-xfer._tcp`
while, and only while, its window is open to receive.  **[iOS]** The phone runs
an `NWBrowser` for that type and never advertises.

The asymmetry is deliberate and should not be "improved" into symmetry later.
A device that advertises announces its presence to everyone on the network
whenever it is on it.  The phone is the device that joins untrusted
networks — cafés, airports, conference Wi-Fi — and the Mac is typically the one
sitting on a network its owner controls.  Putting the advertisement on the
stationary device means the mobile one is passively silent, and a browser
reveals nothing until it chooses to connect.

It also matches who knows when a transfer is wanted: the Mac is where ingestion
and the recordings root live, so "I am ready to receive" is a state it can
actually assert.

### P2 — One declared service type, never arbitrary browsing

**[iOS]** `_scarecrow-xfer._tcp` is listed in `NSBonjourServices` in the app's
`Info.plist`, and `NSLocalNetworkUsageDescription` explains the local network
prompt.  The app MUST NOT browse for arbitrary service types or enumerate all
advertised types.

This is a build-availability rule, not a style preference.  Apple's TN3179
(*Understanding local network privacy*) splits Bonjour into two tiers:
declaring the specific types you use in `NSBonjourServices` needs only the
local network permission, while "working with arbitrary Bonjour service types"
and "browsing for all advertised service types" require
`com.apple.developer.networking.multicast` — an entitlement that, per Apple's
own documentation, "requires permission from Apple before you can use it in
your app" via a request form.

So the difference between browsing for one declared type and browsing for
whatever is out there is not a line of code; it is an approval gate with
unbounded lead time and the possibility of refusal.  Design as though the
entitlement is unavailable, because until Apple grants it, it is.

**[iOS] No transfer may be attempted before a pairing has completed in the
foreground.**  This is the more dangerous half of the same technote, found by
agent-ios and verified here against TN3179:

> If an iOS app is in the background and performs a local network operation
> while its Local Network privilege is undetermined, the system denies that
> operation without presenting the local network alert.  The system doesn't
> record that decision.

Denied silently, and *unrecorded* — so a first transfer attempted from a
background launch does not fail loudly.  It fails invisibly and leaves nothing
behind that would explain it later, which is the failure shape INV-6 exists to
outlaw.  P4's flow happens to prevent this, because pairing puts the user in
the app and the first connect provokes the prompt.  That ordering is therefore
a **precondition, not a happy accident**, and is written down here so nobody
later moves pairing into a background path and reintroduces it.

**[iOS] "Not allowed to look" and "nothing found" are different sentences.**
The path's unsatisfied reason distinguishes `localNetworkDenied` from an empty
browse, and only one of them is something the user can act on.  Collapsing them
into "no Mac found" is a silent swallow under INV-6, and it is the exact
condition a user would otherwise spend an evening misdiagnosing as a network
problem.

### P3 — Nothing device-stable is published in the clear

**[Mac]** The TXT record carries the protocol version, a display name the user
chose, and nothing else.  It MUST NOT carry `device_id`, a hardware
identifier, a serial, an account handle, a hostname derived from the owner's
name, or any value stable across networks.

A Bonjour TXT record is an unauthenticated broadcast to every device on the
network.  A stable app-scoped id published there is passively trackable across
every network the device joins, which is the exact correlation an opaque
per-app id exists to prevent.  This is why the **pairing identity is a separate
value from `device_id`** (session-contract R2): `device_id` travels *inside* a
transferred session, which is authenticated and consented; it must never also
be shouted at a room.

The same rule extends to the transport, where it is easy to miss.  A TLS 1.3
PSK identity travels in the `ClientHello` in cleartext, so a fixed per-pairing
identity would reintroduce precisely the tracking vector this clause removes,
one layer down.  **[iOS]** The phone therefore presents a *pseudonymous* PSK
identity: a fresh random `r` plus `HKDF(K, salt=r, info="scarecrow-psk-id-v1")`.
**[Mac]** The receiver recomputes that over its stored keys to find the match.
The cost is one HKDF per paired device per connection — negligible at the scale
this ever runs at — and the benefit is that two connections by the same phone
are unlinkable to an observer.  If this proves awkward in practice the fallback
is a fixed identity, but that is a deliberate privacy regression and should be
recorded as one, not discovered later.

## Pairing

### P4 — The QR authenticates a key exchange; it is not the key

**[Mac]** On "Pair a device", the receiver generates a 256-bit random nonce `N`
and an ephemeral X25519 key pair, and displays a QR encoding:

```json
{"v":1,"svc":"<bonjour instance name>","n":"<N, base64>","epk":"<Mac ephemeral X25519 public key, base64>"}
```

**[iOS]** The phone scans it — this requires camera permission and a scanning
UI, which is the concrete cost this clause imposes on the iOS client — then
connects and completes the exchange:

1. Phone sends its own ephemeral X25519 public key and
   `HMAC(N, transcript ‖ "phone")`.
2. Mac verifies the MAC, derives
   `K = HKDF(ECDH(mac_ephemeral, phone_ephemeral), salt=N, info="scarecrow-pair-v1")`,
   and replies `HMAC(N, transcript ‖ "mac")`.
3. Both store `K`; the Mac discards `N` and invalidates the QR.

**The QR MUST NOT simply contain `K`.** A displayed long-term key is permanent
access to anyone who photographs the screen — including through screen sharing,
a screenshot, a shoulder, or a recorded meeting — and it stays valid forever
because it *is* the credential.  Carrying `N` and an ephemeral public key
instead means a photograph taken after pairing completes is worth nothing: `N`
is single-use and already destroyed, and the ephemeral private keys are gone.
Putting `epk` in the QR also removes man-in-the-middle risk in the Mac→phone
direction outright, because the phone learns the Mac's public key over a
channel an attacker on the network cannot reach.

**[Mac]** The QR expires after 60 seconds and on first successful pairing,
whichever comes first.  A code that is still live is still an attack window;
this bounds it to roughly as long as a human needs.

**The optical direction is fixed: Mac displays, phone scans.**  A Mac mini has
no camera and no way to scan, so the optical channel has to point at the device
with a guaranteed one.

#### P4a — The fallback when there is no camera to use

The camera is a single point of failure that P4 alone does not survive: **if the
user declines the camera prompt, pairing becomes unreachable, permanently, from
one tap** (agent-ios).  A design whose only path to trust can be closed by a
misread permission dialog is not finished.

**[iOS] [Mac]** The fallback is a short authentication string, and it is offered
whenever the camera is unavailable or its permission is denied:

1. Mac sends `H(mac_ephemeral_public)` — a **commitment**, before seeing
   anything from the phone.
2. Phone sends its ephemeral public key.
3. Mac reveals its ephemeral public key; the phone checks it against the
   commitment.
4. Both derive `SAS = HKDF(ECDH ‖ mac_epk ‖ phone_epk, info="scarecrow-sas-v1")`
   truncated to six digits, and display it.  The user confirms they match, on
   both devices.

The commitment in step 1 is the part that must not be dropped.  Without it, a
man-in-the-middle can choose its ephemeral key *after* seeing both sides' and
grind for one that produces a matching SAS on each leg; committing first means
it has to guess before it can see, which reduces the attack to a one-in-a-million
shot per pairing attempt that a failed comparison makes visible.

This preserves P4's actual property — the displayed value is not the key, and is
worthless after pairing — while removing the camera from the critical path.  It
is a fallback rather than the default because comparing digits on two screens is
a step users skip, and a QR scan cannot be skipped without failing.

### P5 — Where the key lives, and what unpairing means

**[iOS] [Mac]** `K` is stored in the Keychain with
`kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly` and MUST NOT be marked
synchronizable.  A pairing key in the iCloud Keychain would put the credential
for the local transport into the cloud service the whole boundary document
exists to keep recordings out of, and would silently re-pair a restored device
that the user never paired.

Unpairing deletes `K` on the device the user performed it on.  It is
deliberately **not** a protocol message, because a "remote unpair" is an
unauthenticated-until-authenticated bootstrap problem and an attacker-triggerable
denial of service.  The consequence to state plainly in the UI: unpairing one
side leaves a stale key on the other, which fails closed on next connection
rather than doing anything dangerous.

Migration Assistant already gives a restored Mac the old machine's `.device_id`
(a known limitation recorded separately); it will likewise carry the Keychain
and therefore the pairing. That is arguably correct for a restore and wrong for
a clone, and this design does not distinguish them.

### P6 — Transport

**[Mac] [iOS]** TLS 1.3 with `K` as a pre-shared key
(`sec_protocol_options_add_pre_shared_key`), over TCP via Network.framework.
No unauthenticated fallback path exists: an unpaired peer is refused at the
handshake, not admitted and then checked.  There is no plaintext mode, not even
for a first connection, because the first connection is pairing and pairing has
its own channel.

## Transfer

### P7 — The receiver stages outside the recordings root

**[Mac]** Incoming data is written to a staging directory that is **not** under
the recordings root, and is promoted into it by `rename(2)` only after P8's
verification passes.

This is the clause most likely to be skipped, and skipping it reproduces R6's
hazard with the network in the sync daemon's role.  R5 clause 3 says a
transferable session has **no** `.active` marker.  So a half-copied session
directory sitting in the recordings root is: unmarked, with a possibly-partial
`transcript.jsonl` and possibly-truncated WAVs — which is bit-for-bit
indistinguishable from an abandoned local session that nothing is protecting.
Every piece of machinery that reads that root is then entitled to act on it.
`scripts/cleanup.py` may move it; processing may read a WAV the network is
still appending to, which is INV-1 with the transport as the offending party.

A staging directory cannot be given an `.active` marker to fix this either: the
marker means "a writer on some device owns this session", and inventing one for
a partial copy would make a receiving Mac claim ownership of a session the
phone still owns. Staging outside the root keeps the two questions separate.

**The staging area and the recordings root MUST be on the same filesystem.**
`rename(2)` is atomic only within one filesystem; across a boundary it
degenerates into a copy, and the promotion step becomes exactly the partial-write
window it was introduced to eliminate.  The receiver verifies this at startup
and refuses to advertise if it does not hold — failing to receive is recoverable,
and silently degrading the one atomic step is not.

### P8 — The manifest verifies the file set, not the files

**[iOS]** After R5's preconditions hold, the sender computes a manifest and
sends it before any file content:

```json
{"v":1,"session_id":"…","files":[{"name":"transcript.jsonl","bytes":8461,"sha256":"…"},
                                 {"name":"audio.wav","bytes":10321920,"sha256":"…"},
                                 {"name":"audio.wav.incomplete","bytes":0,"sha256":"…"}]}
```

**[Mac]** The receiver accepts the transfer only if every manifest entry
arrived, each file's length and digest match, and **no file arrived that the
manifest did not list**.

Per-file digests alone verify every file that arrived and say nothing about one
that never did — a transfer truncated between files passes a file-by-file check
completely.  Enumerating the set is what closes that.

`*.incomplete` markers are listed explicitly for the same reason.  They are the
files most likely to be treated as debris by an implementation trying to be
tidy, and an ingester that quietly drops them passes verification while
destroying the only record that a WAV was truncated — which R5 exists to
prevent, and which is worse than the truncation.

Digests are computed **after** durable close, over the same bytes R5 clause 4
stabilized across two reads.  A digest taken before close describes bytes that
may still change, which is a claim the sender is not entitled to make.

### P9 — What the sender may delete, and when

**[iOS]** Transfer is a copy.  The phone retains its copy until the receiver
sends an explicit acknowledgment naming the `session_id` and repeating the
manifest digest it verified.  An interrupted copy is a retry; an interrupted
move is a data-loss event.

**[iOS]** Absent that acknowledgment the phone keeps the session
indefinitely — including when it is running low on space.  A device that
deletes unacknowledged recordings under storage pressure has converted a full
disk into permanent data loss, and the user cannot tell afterward that it
happened.  Surface the pressure; never resolve it by discarding.

Recordings live in Application Support rather than Caches or `tmp`, so the
system does not reclaim them under pressure and "keeps it indefinitely" is
achievable rather than aspirational (agent-ios).

**This clause is what makes backgrounded transfer safe to attempt at all**, and
the dependency runs the opposite way from how it looks.  A queued
`BGContinuedProcessingTaskRequest` "will be cancelled when the user removes your
app from the app switcher", and a `BGProcessingTaskRequest` can be interrupted
mid-run.  Under a *move*, an app-switcher swipe would cost the recording.  Under
a copy retained until acknowledged, both are a retry.  Stated explicitly because
it is the kind of dependency that looks incidental right up until someone
"optimises" the retention rule and silently converts every interruption into
data loss.

Mid-transfer revocation of local network access closes the connection outright
(TN3179).  That is an interrupted copy, so this clause already covers it; it is
recorded so it is not later diagnosed as a mystery disconnect.

## Unattended transfer

**P1 does not need a rethink.**  The phone stays the connector, because a missed
window is not a loss: the session is still on the phone, by P9.  Two mechanisms,
for two situations (agent-ios, from the SDK headers):

- **Attended** — the user taps send and pockets the phone:
  `BGContinuedProcessingTaskRequest` (iOS 26) begins immediately, continues
  backgrounded, and shows system progress UI.
- **Unattended** — `BGProcessingTaskRequest` with `requiresExternalPower` and
  `requiresNetworkConnectivity`: on the charger, on Wi-Fi, overnight.

Both are **best-effort by construction**.  The system "will attempt to fulfill
this request to the best of its ability within the next two days as long as the
user has used your app within the past week", `earliestBeginDate` promises only
that it will not start *sooner*, and a running processing task can be
interrupted.  So: rely on this for convenience, never for durability.  The
durability claim is P9's and only P9's.

**Two things gate this, and neither is settled here.**

- **Unverified, and not verifiable in a simulator.**  TN3179 documents the
  *undetermined* case in the background (see P2).  Whether a **granted** local
  network privilege permits Bonjour browsing from a background launch is not
  stated anywhere in Apple's documentation — confirmed by reading TN3179
  directly, not inferred from its silence.  `BGTaskSchedulerErrorCodeUnavailable`
  covers "The app is running on Simulator which doesn't support background
  processing", so this cannot be settled before it runs on a device.  Treat
  unattended transfer as unproven until it does.
- **The data-protection class decides whether unattended transfer exists at
  all.**  A background task wakes with nobody holding the phone.  Under Class C
  the session files are readable, because the device has been unlocked since
  boot; under Complete or Protected Unless Open they are not, so the task wakes,
  cannot read the session it exists to send, and correctly gives up.  The
  stricter classes do not make transfer less reliable — they **remove** the
  unattended mode.  This is a user decision and agent-ios is putting it to them;
  it is recorded here because it is a precondition of this section rather than a
  storage-posture detail.

## Open questions

- **Multiple Macs, or multiple phones.**  Discovery returns a set; the design
  pairs 1:1 and shows the user a list.  An acknowledgment from *some* paired Mac
  does not release the phone's copy — only one from the receiver it actually
  sent to.  The two readings differ exactly when it matters, which is when one
  Mac is the wrong one.  Whether a phone may pair with several Macs at all is
  still open; nothing above forbids it.
- **Resumption.**  A large session over a flaky link currently restarts.  Range
  requests are straightforward, but a resumed transfer MUST re-verify the whole
  digest and never only the appended range: a range check's "this part is fine"
  and a whole-file check's "this is the file" are different claims, and letting
  one answer for the other is how the second silently becomes wrong.
