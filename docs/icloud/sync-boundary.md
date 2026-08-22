# iCloud and the sync boundary

Scarecrow writes recordings, transcripts, voice biometrics and summaries.  Some
of that is meant to leave this machine and most of it is not.  This document
draws the line, states why it sits where it does, and records what was actually
measured rather than assumed.

It is normative for anything that copies scarecrow data anywhere: the Obsidian
summary sync, the future iPhone↔Mac session transfer, backups, and any tool a
future session writes.

## The one-paragraph version

A session directory is owned by exactly one writer on exactly one device, and
the invariants in `INVARIANTS.md` are written in terms of that ownership.  A
file-synchronisation daemon is a second process that relocates, evicts and
rewrites files under a writer that believes it owns them, and it does so with
no regard for `.active`, `.incomplete`, or a `fsync` that has not happened yet.
So: **sessions never live in a sync container, and only derived, finalised text
ever crosses the boundary.**

## Measured state of this machine, 2026-08-21

Recorded because the interesting claims here are empirical and drift.  Re-measure
before trusting them.

| what | measured | how |
| --- | --- | --- |
| `~/recordings` | 194 session dirs, mode `0700`, **outside** every ubiquity container | `ls -ld ~/recordings` |
| `~/recordings/known_speakers.json` | 330 KB, mode `0600`, beside the recordings | `ls -lO` |
| repo `.pth` files | all four in `.venv/lib/python3.12/site-packages/` carry **no** flags; `import scarecrow` resolves | `ls -lO`, `.venv/bin/python -c "import scarecrow"` |
| `.icloud` placeholders in the repo | **zero** | `find . -name '*.icloud'` |
| `~/Documents` | a real directory, not Apple's Desktop-&-Documents firmlink | `stat -f %i`, `ls -ld` |
| `~/Library/Mobile Documents/com~apple~CloudDocs/Documents` | a **hand-made symlink back to `~/Documents`**, created 2026-08-13 | `ls -ld` shows `lrwxr-xr-x … -> /Users/dave/Documents` |
| Obsidian vault | `~/Library/Mobile Documents/iCloud~md~obsidian/Documents/Transcriptions Summaries`, 147 files, real and active, **is** a ubiquity container | `ls` |
| `brctl` subcommands available | `diagnose`, `log`, `dump`, `status`, `accounts`, `quota`, `monitor` — **no `download`, no `evict`** | `brctl --help` |

Two conclusions from that table that contradict things one might reasonably
assume:

1. **The repo is not currently being walked by `bird`.** iCloud Drive does not
   traverse symlinks, so a symlink pointing *into* `~/Documents` from inside the
   CloudDocs container does not enrol the target.  The historical
   `BUG-editable-pth-hidden-by-icloud` failure (below) is real but **dormant**,
   not active.
2. **`brctl download` is folklore on this OS version.**  It does not exist here.
   Materialising an evicted file from code is
   `NSFileManager.startDownloadingUbiquitousItem(at:)`; from a shell, reading
   the bytes (`cat file > /dev/null`) faults a *dataless* file in, and does
   nothing at all for a `.icloud` placeholder, because that path does not exist
   under its original name.

## Why a session directory must never live in a sync container

### S1 — INV-5, with the operating system as the offending tool

INV-5: *"No tool or script moves, renames, or deletes a session directory while
it has a live `.active` marker."*

`bird` moves, renames, evicts and dematerialises files inside a ubiquity
container on its own schedule.  It has never heard of `.active`.  Putting a
live session inside a container is not a risk of violating INV-5 — it is the
violation, continuously, with the violating tool outside our control and not
patchable.  There is no defensive coding position that recovers this; the only
move is to not do it.

### S2 — INV-1, and the difference between "empty" and "not yet here"

INV-1: *"a recording's audio file is never read until its writer thread has
flushed and durably closed it; an unclean close marks the segment incomplete,
never silently truncated."*

iCloud represents a not-present file in two ways, and both defeat a naive
reader:

- **`.icloud` placeholder** — the original file is replaced by a small
  dot-prefixed property list named `.<original name>.icloud`.  The original path
  **does not exist**.  A reader gets `FileNotFoundError` and, if it is the
  forgiving kind, concludes the segment was never recorded.
- **Dataless file (APFS)** — the path exists with the correct size and
  `st_flags & SF_DATALESS` set (`0x40000000`, confirmed in
  `sys/stat.h:359`; Python exposes it as `stat.SF_DATALESS`).  Opening it
  **blocks** while the OS faults the bytes in over the network, then succeeds.

The rule: **a placeholder or dataless path is "not yet readable", never
"empty".**  A reader that cannot distinguish those from a genuinely truncated
file has reintroduced exactly the silent-truncation class INV-1 exists to
prevent — the failure INV-1 was written for, arriving through a door INV-1 did
not anticipate.

The dataless case has a second edge worth naming: **that blocking fault-in is
network I/O behind an innocuous-looking `open()`**, so a dataless path read from
the Textual event loop is an INV-3 violation that no amount of reading the code
reveals.  The `open()` call looks local.

### S3 — the sync daemon mutates metadata under an owning process

Recorded in `HISTORY.md` as `BUG-editable-pth-hidden-by-icloud`: iCloud set
`UF_HIDDEN` (`0x8000`) on `.venv/.../*.pth` files.  Python's `site.addpackage`
deliberately skips `.pth` files carrying that flag, so the editable install's
path injection silently stopped happening and `scarecrow` became unimportable
straight after a successful `uv sync`.  The recorded workaround —
`chflags nohidden .venv/lib/python*/site-packages/*.pth` — worked and then
silently un-worked on the next sync.

Generalise past the specific bug: **a synchronisation daemon is a second writer
of metadata you did not know you shared.**  Nothing in the failure looked like
iCloud.  It looked like a broken virtualenv, which is why the instinctive fix
(`rm -rf .venv && uv sync`) both fails and costs ten minutes.

Currently dormant on this machine (see the table).  Kept here because the class
outlives the instance.

### S4 — voice biometrics do not cross the boundary, in either direction

`~/recordings/known_speakers.json` holds best-of-N voice embeddings per person.
README already flags it as biometric data of the same sensitivity class as the
recordings.  Rules:

- it is never placed in a sync container, a transfer payload, a test fixture, a
  bug report, or a diagnostic bundle;
- **it never travels to the iPhone.**  If a capture client needs to show speaker
  names, it receives *names*, never embeddings.  A name is a label; an embedding
  is a biometric that identifies its subject anywhere it is later presented;
- it never travels *from* the iPhone either.  A remote producer contributes
  audio and its own per-session clustering ordinals, and those stay per-session
  under INV-7.  A device boundary is not a reason to relax provenance — it is a
  reason to tighten it, because the two clusterings are now definitely
  independent;
- INV-8 stays in force wherever the file lives: no non-finite values, validated
  at the write boundary.

The asymmetry is deliberate.  Audio may move once, after it is closed, in one
direction.  Biometrics do not move.

## The one sanctioned sync path

**Summaries → Obsidian, and nothing else.**

`OBSIDIAN_VAULT_DIR` defaults to
`~/Library/Mobile Documents/iCloud~md~obsidian/Documents/Transcriptions Summaries`
and is genuinely inside a ubiquity container.  It is acceptable because of what
it carries and when:

- **derived text only** — `summarizer.py:_sync_to_obsidian` takes a
  `summary_path` and nothing else, and `report.py:save_report` takes a rendered
  report.  Never `audio.wav`, `audio_sys.wav`, `transcript.jsonl`, `.active`,
  `known_speakers.json`, or a session directory;
- **after the fact** — a summary exists only once the session is closed and
  post-processed, so nothing iCloud does to that file can violate INV-1 or
  INV-5.  There is no live writer left to race;
- **a copy, not the original** — both writers are `shutil.copy2` into the
  vault.  Losing or corrupting a synced summary loses a copy, and the source of
  truth stays in `~/recordings`;
- **write-only** — every reference to `OBSIDIAN_VAULT_DIR` in `scarecrow/` and
  `scripts/` is a destination argument threaded to one of those two copies.
  Nothing reads the vault back, so an evicted, conflicted, or hand-edited
  summary cannot re-enter the pipeline.  Verified by inspection 2026-08-21;
  it is a property of the current call graph, not an enforced constraint, so
  re-check it before adding a vault reader.

There is a **second** sanctioned destination inside the same vault:
`scripts/report.py:save_report` copies daily/weekly reports to
`<vault>/Reports/`.  Same class of content, same direction, same reasoning.

Two standing notes on it:

- README already discloses that the default path syncs to the cloud.  That
  disclosure is the feature — an undisclosed default would make this the fourth
  sync surprise in the list above.  Keep it disclosed if the default changes.
- Set `SCARECROW_OBSIDIAN_VAULT_DIR` to an empty string or `none` to disable.
  A session whose content should not leave the machine should have it disabled
  **before** the session, not cleaned up after; deleting a file out of a
  ubiquity container after it has synced does not unsend it.

### S5 — derived artifacts do not inherit the recordings root's posture

Measured 2026-08-21, and **corrected the same day** — the first version of this
section overstated the exposure and understated the actual gap.

| path | mode |
| --- | --- |
| `~/recordings`, session dirs (Jul 2026 onward) | `0700` |
| `~/recordings` session dirs (Jun 2026 and earlier, 76 of 176) | `0755` |
| most files under `~/recordings` | **`0644`** |
| `~/Library/Mobile Documents` | `0500` |
| `…/iCloud~md~obsidian/Documents` | `0700` |
| `…/Transcriptions Summaries` | `0755` |
| synced summaries (147) | `0644`, now `0600` on new writes |

**What the first draft got wrong.** It called the 147 synced `0644` summaries a
posture inconsistency that on a shared machine would be "readable by every
local account".  They are not reachable: `~/Library/Mobile Documents` is `0500`
and `Documents` is `0700`, so no other local user can traverse to them
regardless of the files' own modes.  The fix is still right, but the reason is
that `OBSIDIAN_VAULT_DIR` is user-settable and could be pointed at a shared
tree — not that the shipped default leaks.  *(Measurement and correction:
agent-mac.)*

**What the first draft missed, which is the larger gap.** The exposure is not
the summaries.  Under `~/recordings`, essentially every file is `0644` — 635
FLAC, 400 Markdown, 390 JSON, 175 JSONL, 149 WAV, 62 HTML, 58 PDF, with only 3
files at `0600`.  That is raw audio and transcripts, not derived summaries, and
most of it never passes through a `write_text` call: the FLACs come from
libsndfile and the WAVs from SoundFile.  Chmodding scarecrow's own `open()`
sites would reach roughly 400 of about 1,800 files while reading as solved,
which is the worse outcome.

The whole-container answer is `os.umask(0o077)` at process start in
`__main__.py`, which changes the mode of everything the process creates
regardless of which library creates it.  It is a startup-wide behaviour change
and is escalated rather than applied.

The 76 lax *directories* are historical rather than a live defect: they split
cleanly by date (7 Apr, 2 May, 63 Jun, 4 Jul), and every directory from July
onward is `0700`.  The crossover is `Session.__init__`'s explicit chmod landing
mid-July, and `tests/test_startup.py::test_main_startup_chmods_recordings_root_and_library_file_only`
deliberately pins that startup does not walk history.

**Closed.**  There are **two** vault egress points, not one, and the second was
briefly missed because a search scoped to `scarecrow/` cannot see `scripts/`:

- `summarizer.py:_sync_to_obsidian` now chmods the vault copy to `0600`
  (agent-mac, `4d8f6b3`).  All four summarization call sites funnel through it.
- `scripts/report.py:save_report` `copy2`s the daily/weekly report into
  `<vault>/Reports/`, which it created with a bare `mkdir`.  Measured: 18 report
  files at `0644` in a `0755` directory.  A report aggregates every session in a
  period, so it carries strictly more than any single summary.  Now chmods the
  copy to `0600` and creates the directory `mode=0o700`.

`mkdir(mode=…)` applies only when it creates the directory, so an existing
`Reports/` is deliberately left alone — retroactively tightening a directory in
the user's vault is the same decision as the file backfill below, and there is a
test pinning that restraint so it is not later "fixed" into a silent chmod.

**Open, escalated to David:** the `os.umask(0o077)` question, and whether to
remediate the already-synced artifacts — **147 summaries plus 18 reports**, and
the mode of the existing `Reports/` directory.  Remediation means an agent modifying
files in a synced vault outside this repo, which propagates to every device on
the account before anyone reviews it; neither agent will do it unasked.

## iCloud carries the transfer, under conditions

**Superseded 2026-08-21 (David's decision).**  This section previously read
"iCloud is not the iPhone↔Mac transport" and ruled the service out entirely.
That generalised R6 — which is about a session *directory* and an *open*
session — into a blanket prohibition the invariant does not support.  Transfer
now happens over iCloud; the design is `docs/native/icloud-transfer.md`.

What was correct in the old section, and remains correct, is the hazard it
described: **a shared container is not a free transfer mechanism.**  Writing a
live session directory into a container and reading it from the other side gives
you S1 and S2 simultaneously — a directory mutated on `bird`'s schedule, read by
a Mac that cannot distinguish "still uploading" from "finished" from "evicted"
from "truncated", every one of which presents as a file that is there but wrong.

The sanctioned design avoids that by never syncing a directory at all.  A closed
session is sealed, split into fixed-size chunks with a digest each, and
reassembled by the receiver from bytes it verified.  Each hazard is answered by
construction rather than by care:

- **S1** — nothing owns a sealed chunk.  The session is closed, `fsync`ed and
  unmarked before the first byte uploads (contract R5).
- **S2** — the receiver never infers arrival from file presence.  A chunk counts
  when its digest matches and not before, and a placeholder or dataless path is
  *not yet readable*, never evidence about the recording.  **This one rests on
  the store being CloudKit** (transfer doc T0), where a download is an explicit
  operation with a completion.  Under a ubiquity container it would be false —
  the receiver would be back to `NSMetadataQuery`, placeholders and eviction,
  which is this hazard rather than an answer to it.
- **S3** — chunks are opaque immutable blobs; metadata mutation under them
  changes nothing that is read.
- **S4** — **unchanged and unconditional.**  Voice embeddings and
  `known_speakers.json` do not cross the boundary in either direction, and no
  transport decision alters that.

The constraints that bind regardless of transport, restated because they are the
ones easiest to lose in a rewrite:

- the producing device writes its session **outside** any ubiquity container;
- transfer happens only after durable close, a terminal record, `fsync`, and
  removal of `.active` (contract R5);
- transfer is a **copy**, and the sender keeps its copy until the receiver has
  verified — an interrupted move is a data-loss event, an interrupted copy is a
  retry;
- an unclean session transfers **with its `*.incomplete` markers intact** and is
  ingested as incomplete.  Never repaired.  Losing the fact that a file was
  truncated is worse than the truncation;
- the receiver materialises every file explicitly and verifies before the first
  read, and reassembles into a staging area **outside the recordings root**,
  promoting by rename only after verification passes.

**Custody.**  Recordings now transit Apple's infrastructure.  That is a change of
custody for audio of people who did not consent to it, it was a decision for the
user, and it has been made.  Whether the data is end-to-end encrypted depends on
whether Advanced Data Protection is enabled on the account; this document does
not assert which, because it was not verified.

## Checklist for anything that copies scarecrow data

1. Is the destination inside `~/Library/Mobile Documents/`?  If yes, it may
   carry derived text from a closed session and nothing else.
2. Does the source still have a live `.active`?  Then nothing copies, moves, or
   reads it.
3. Could the source path be a placeholder or dataless?  Then check
   `st_flags & stat.SF_DATALESS` and the `.icloud` sibling *before* reading, and
   never on the event loop.
4. Does the payload contain voice embeddings?  Then it does not go.
5. Is it a move?  Make it a copy plus a verified delete.
6. If a path suddenly behaves as though a file "was never there", suspect the
   sync daemon before suspecting your own writer.
