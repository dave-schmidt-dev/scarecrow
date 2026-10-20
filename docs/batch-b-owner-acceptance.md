# Batch B delivery and owner acceptance

This is a source-evidence preparation record, not a shipment or owner acceptance
receipt. Owner UX checks follow authorized shipment. Final B6 integration and
acceptance remain captain-owned.

## Candidate and evidence

| Boundary | Recorded state |
| --- | --- |
| Accepted B1 checkpoint | `7f4292f1fa1543b05bd8884f58be48a75b2579db` |
| Accepted B2 checkpoint | `78fe4fd5c09afa5f7676642383d11f27de75efcf` |
| Accepted B3 checkpoint | `95a4c5345bd3869512431f470a1bee55e4126115` |
| Accepted B4 checkpoint | `9f8f1cbfcb517628528609932c64d0b7bd80f802` |
| B5 checkpoint | `e4fab1523c92fcad03d66259cc2ac2f14b761738`; 124/124 synthetic cases, validated review with no findings |
| B5 task acceptance | B5.1 tooling accepted; B5.3 guarded mechanism checkpointed, actual tuning/completion pending B5.2 |
| Final B6 integrated candidate | Pending; this documentation does not accept it |
| Merge and publication | Pending; no shipment inferred from local checkpoints |
| Installation and launch | Pending for the eventual shipped candidate |
| Owner UX | Pending after authorized shipment |
| GPU baseline/candidate measurement | B5.2 UNRUN and unqualified; no optimization applied |
| C1 raw archive-span prerequisite | Accepted source in B4; supports qualified raw reconciliation/subtitles |
| C live routing / filtered epochs / cleaned AEC | Unqualified; no device or route acceptance inferred |
| Real speaker accuracy | Unqualified; synthetic source evidence is not accuracy acceptance |

Local authoritative provenance is under
`~/Documents/Projects/scarecrow/.logs/imp-bce/reviews/`:
`B-phase-1-acceptance.json`, `B-phase-2-acceptance.json`,
`B-phase-3-acceptance.json`, `B-phase-4-acceptance.json` and
`B-phase-5-acceptance.json`.
The worktree's `.logs/imp-b/phase-3-ready.json` and
`phase-4-source-ready.json` are earlier contributor receipts; later root acceptance
supersedes their pending gate/review fields. `.logs/imp-b/phase5-source-evidence.json`
is the contributor's source evidence. The later B5 root acceptance receipt records
the validated review/checkpoint and accepts only B5.1 as a completed task; it does
not accept actual B5.3 tuning or establish device qualification.

B3 records 351/351 Python file gates and effective 859 native passes plus 8 skips
across 867 unique cases, using its full run and focused title-class closure.
B4 records 356 Python file gates closed by retained initial results and affected
causal repairs, and effective 872 passes plus 8 headless skips across 880 unique
native cases. Neither combined native count is a fresh full all-pass run.
B4's validated phase review has no findings; affected Ruff/format, Swift parse,
shell syntax, whitespace and canonical Vulture evidence passed. No new broad,
native, UI or hardware gate was run to prepare this document.

## Accepted source workflows

- **Library:** search titles/corrected transcript, filter/count matching rows,
  retain selection/reading state, and play/share every ordered selected-channel
  segment. Seeking uses measured durations, not wall-clock assumptions.
- **Editing:** click transcript, summary, archived notes or canonical Action Items;
  Add note/archived task retain tags. Debounce persists one guarded human draft;
  blur seals one formal transaction. Escape cancels unsent text; committed edits
  use Undo. Capacity keeps the exact explanation and draft with explicit
  acknowledgement/retry/cancel, and uncertain replies keep the original intent.
- **Authority:** one effective immutable snapshot carries accepted text, voice,
  participant/organization state, selected summary and latest durable draft.
  Original files stay intact. Digests, initial guards, sequence and matching
  receipts bind persistence; late/stale results do not replace newer state.
  Version-3 feature state preserves prior sidecar evidence; compact history stays
  bounded and unsupported readers remain read-only.
- **Exports:** Prepare Export creates Markdown/TXT/JSON with selected inclusion
  options and stale-summary warnings. Save a Copy preserves the chosen path/name;
  Reveal/Share use the verified receipt. Context-only notes stay private to the
  recording. Original HTML/PDF links remain labeled snapshots.
- **Reports and titles:** Create Report freezes the snapshot/template/model/settings,
  uses grounded local prose, omits unsupported claims with warnings, and records
  output under `reports/`. Cadence is supplied or absent. Reports regenerate only
  explicitly. Title proposals never overwrite manual or conservatively manual
  legacy names. Archive jobs use the existing qualified processing owner and
  yield to recording; missing qualification is unavailable.
- **Trash:** confirmed whole-recording movement drains/fences readers and jobs.
  Identity-bound journals and one-use tickets retain uncertain outcomes across
  restart. Locate/Restore/Keep Recording/Finish Recovery/Confirm Removed depend on
  the recorded state; restoration and removal require their own confirmations.
- **Voice:** canonical scoped assignments and human names keep precedence.
  Post-stop reconciliation uses proved raw input and exact run/segment/source/
  cluster membership, retaining automatic provenance for derived names. Existing
  Voices settings remain gated by their playback/inference/calibration receipts.

## Explicit unavailable and deferred scopes

SRT/VTT require finite original word timing and exact C raw span/asset proof for
one Mic or System asset clock. The accepted C1 raw archive-span prerequisite is
transported in B4 and supports these qualified cases. They contain transcript cues only. Mixed sources,
multiple assets without a joined clock, gapped/partial/unknown timing, filtered
epochs, cleaned AEC and text edits without word alignment remain unavailable;
splits require exact retained word boundaries. Backend qualification remains
authoritative even when native prechecks pass.

Mixed library playback is no longer deferred outright: it is offered only when
`mixed_alignment.json` qualifies one Mic and one System asset on the shared host
clock (one segment each, no gap, Mic and System within 20 ms of each other; see the README
Recordings section). Every other recording, including all recorded before
host-clock stamping, says why Mixed is unavailable. Mixed subtitles remain
unavailable as above, and live-device timing accuracy awaits owner qualification.

Reconciliation refuses legacy unbound diarization sidecars, missing/failed/pending
journals, foreign or changed source/input/context, unresolved identities and
unproved cluster membership. Generated PCM/fake inference qualifies the mechanism,
not real speaker accuracy. It does not qualify C live routing or filtered/AEC inputs.
The custom report GUI editor and broader unqualified clock/mix cases remain deferred.

B5.1 receipt/parser tooling is accepted after 124/124 synthetic cases and one
validated phase review with no findings. The guarded B5.3 mechanism is checkpointed,
but actual tuning/completion remains unaccepted until B5.2 qualification. B5.2 is
UNRUN: no qualified measured baseline or repeated comparable device pairs are
available. Unavailable metrics are not zero cost or evidence of no gain. Baseline
duty factor 2.0, refresh interval 30 seconds and word trigger 75 are unchanged;
no policy was selected or applied and no measured improvement is claimed.
Refresh the source/configuration pin before the separately authorized quiet-host
measurement window.

## Owner checks after authorized shipment

The captain first records the final candidate, completed integrated gates/review,
authorized publication and the installed bundle/launch receipt. David then owns
these UX and live-result checks; none has been performed by this preparation:

1. Reopen Recordings, filter/search, return to a prior row and reading anchor,
   then play/seek a multisegment selected channel and confirm the expected count.
2. Edit transcript, summary, notes and tasks; reopen durable text, test Escape
   before persistence and Undo after commitment, and inspect retained drafts on
   conflict/capacity without granting an unintended acknowledgement.
3. Prepare exports with chosen options; save to the selected name/destination,
   inspect warnings and unsupported subtitles, and compare only qualified cues
   with their exact raw audio asset.
4. Generate a selected report and inspect grounding, participant organization,
   explicit cadence and manual-title precedence. Cancel/retry only the intended
   recording's local job.
5. Use one expendable synthetic recording for the confirmed Trash/restore check;
   no real-data deletion. Restore only that exact recording, and resolve unknown
   movement through its visible recovery action rather than assuming success.
6. In the coordinated owner-attended Capture session, check AEC death/recovery,
   input switching with the active-input label and matching source-clock receipt,
   and responsive meters. These hardware checks remain pending and unexecuted.
7. On the installed candidate, check close/reopen, quit/Cancel, launch/recovery
   safety, keyboard focus and divider behavior. Record an observed pass or a defect
   with evidence for each carryover; unexecuted items keep Task 6.1 pending.
8. Record speaker accuracy, C live routing and GPU findings as separate qualifications;
   successful source/headless or owner UX checks do not complete those gates.

The captain updates this record only from actual final receipts and David's
explicit acceptance. No merge, push, installation or owner sign-off is implied.
