# `prior_context` command (FEAT-PRIOR-CONTEXT P4, frozen schema)

Status: schema frozen; runtime wiring waits on owner approval of the wire
change (one new `CommandName`, one `ARCHIVE_COMMANDS` entry, capability
`prior_context_v1`, regenerated `wire_surface.json`). No new event.

The Mac shows the feature only when the hello acknowledgement lists
`prior_context_v1`. Without it, nothing is rendered and nothing is sent.

## Transport

- One request/response command, `prior_context`, on the archive lane (off the
  socket reader thread, allowed during capture).
- Every request carries `action`: `suggest`, `decide`, `list` or `remove`.
- `address` (optional) names a completed recording. When absent, the command
  targets the recording being captured (`RECORDING` or `PAUSED`); with no
  capture and no address it fails with `invalid_state`.
- Suggestion scans have a 3 s deadline (`library.SCAN_DEADLINE`). A scan that
  hits it returns what it has with `complete: false`.
- The Mac polls `suggest` after Name, Context or Participants saves (2 s
  debounce) and at most every 60 s while the transcript grows. Polling stops
  once a suggestion is shown, until it is decided or closed.

## Shared shapes

```json
Candidate {
  "target_key": "rk:<64 hex>",
  "title": "Launch budget review",
  "date": "2026-10-10",
  "address": "2026-10-10_09-00-00_launch-budget",
  "score": 0.62,
  "families": ["participants", "title", "transcript"]
}

LinkRow {
  "target_key": "rk:<64 hex>",
  "state": "confirmed" | "denied" | "removed",
  "title": "Launch budget review",
  "date": "2026-10-10",
  "address": "2026-10-10_09-00-00_launch-budget",
  "available": true,
  "decided_at": "2026-10-20T14:03:11Z"
}
```

`address`, `title` and `date` are hints captured at decision time and
refreshed on read; the link itself is keyed on `target_key`, so renames do
not break it. `available` is false for a trashed, moving, missing or
unfinished recording; such a link is kept but contributes nothing to prompts.

## Actions

| action | request fields | response |
|---|---|---|
| `suggest` | `address?`, `limit?` (1-3, default 3) | `{recording_key, suggestions: [Candidate], complete}` |
| `decide` | `address?`, `target_key`, `state` (`confirmed` or `denied`), `score?`, `families?` | `{recording_key, link: LinkRow}` |
| `list` | `address?` | `{recording_key, links: [LinkRow]}` |
| `remove` | `address?`, `target_key` | `{recording_key, link: LinkRow}` (state `removed`) |

Rules:

1. `suggest` never returns the recording itself, an earlier recording already
   decided for this pair (confirmed, denied or removed), or a recording that
   is not available. Candidates are earlier recordings only (90 days or 200
   recordings).
2. `decide` with `denied` and `remove` are both denials: the pair is never
   suggested again. A later decision for the same pair replaces the earlier
   one, so a removed link can be re-confirmed from the links view.
3. Closing the suggestion overlay sends nothing. After Stop, the Recording
   detail view calls `suggest` with the address and shows undecided
   candidates as pending rows (owner decision 6).
4. `list` returns confirmed links first, then denied and removed, each in
   decision order.

## Errors

Failures use the existing response frame (`ok: false`, `error_code` from
`RuntimeErrorCode`, `error` text). No new error code is added; the `error`
text starts with the store reason shown in brackets.

| `error_code` | when |
|---|---|
| `invalid_command` | unknown `action`, bad `state` or `limit`, malformed key, `[self_link]`, `remove` of a key with no link |
| `invalid_state` | no `address` and no capture in progress; `[no_recording_identity]` (no `session_start` line yet) |
| `unavailable` | `address` is missing, trashed or moving |
| `document_validation` | `[unknown_schema]`: `prior_context.json` has a newer schema, so writes are refused |
| `document_capacity` | `[capacity]`: 200 links or 64 KiB reached |
| `busy` | the recording lock was not acquired within the deadline |

Reads never fail on a corrupt or oversized sidecar: they report no links.

## Effects on prompts

- Post-stop: confirmed, available links enter the frozen admission `context`
  at admission time (2,400 chars or 10% of the window, whole links dropped
  from the end). A link change after admission affects only the next
  admission; recovery reuses the frozen text.
- Live: the scheduler rereads `prior_context.json` when it changes and
  appends a 1,200-char block (decisions and open tasks, no excerpts) to every
  live system prompt; a change triggers one context rebase.
