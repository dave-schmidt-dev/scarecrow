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

## Open questions

- **Multiple Macs, or multiple phones.**  Discovery returns a set.  The current
  design pairs 1:1 and shows the user a list; whether a phone may pair with two
  Macs and transfer to whichever it sees first is unspecified, and it interacts
  with P9 (does an ack from one Mac release the phone's copy?).  Provisional
  answer: no — the ack releases nothing, since P9 already says the phone keeps
  its copy until acknowledged, and "acknowledged by someone" is a weaker claim
  than the rule intends.
- **Resumption.**  A large session over a flaky link currently restarts.  Range
  requests are straightforward but interact with P8: a resumed transfer must
  re-verify the whole digest, never just the appended range.
- **Whether the Mac should ever initiate.**  P1 makes the phone the connector.
  If the Mac wants to pull a session it must wait for the phone to browse, which
  means an unattended overnight transfer needs the phone awake and the app
  running.  Not solved here.
