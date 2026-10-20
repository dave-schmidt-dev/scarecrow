"""Connected earlier recordings ("prior context") for local summaries.

A newer recording can be linked to earlier ones. Links are keyed by a stable
recording identity (:mod:`.identity`), stored in a per-recording sidecar
(:mod:`.store`), and never written into ``transcript.jsonl``.

Public API (what callers outside this package use):

- :func:`.identity.recording_key`: ``rk:`` + SHA-256 of the first
  ``session_start`` line, so links survive renames.
- :func:`.store.read_links` / :func:`.store.record_decision`: read or update
  ``prior_context.json`` (``confirmed``, ``denied`` or ``removed`` links).
- :func:`.title.recording_title` / :func:`.title.recording_date`: the only
  supported way to name an earlier recording.
- :func:`.signature.write_after_release`: post-Stop hook that refreshes the
  derived ``prior_signature.json`` cache (best effort, never raises).
  :func:`.signature.read_cached` returns a cache only while it is fresh.
- :func:`.library.suggest` / :func:`.library.resolve` /
  :func:`.library.is_available`: candidate scan and key-to-directory lookup.
- :func:`.admission.admission_block`: the post-stop block plus evidence for
  the frozen admission (empty when no link is usable, so the request is
  byte-identical).
- :func:`.block.build_block` / :data:`.block.LIVE_MAX_CHARS`: the fenced,
  sanitized block used by the live scheduler; the configured default is 2,400
  characters within the 12 KiB ceiling (``scarecrow.live_summary_prior``).

The runtime command that drives these from the Mac app is specified in
``docs/prior-context-command.md``.
"""
