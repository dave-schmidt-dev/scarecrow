"""Shared usage text for the speakers CLI."""

from __future__ import annotations

# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

_USAGE = """\
usage: scarecrow speakers <verb> [options]

Verbs:
  precompute   Re-run diarization + capture embeddings for archived sessions.
  label        Interactively label speaker clusters and build voice library.
  calibrate    Compute same/diff-speaker distributions and update thresholds.
  list         Show all speakers in the voice fingerprint library.
  show         Show samples for a named speaker.
  prune        Remove samples for a named speaker (all or by sample ID).
  rebuild      Regenerate the library from on-disk labeled embeddings.

scarecrow speakers precompute [--all | --since YYYY-MM-DD | DIR...] \
[--force] [--recordings-dir PATH]

  selection (one required):
    --all                    All eligible sessions under recordings dir
    --since YYYY-MM-DD       Sessions on or after this date
    DIR...                   One or more explicit session directories

  options:
    --force                  Re-run even if coherent sidecars already exist
    --recordings-dir PATH    Recordings root (default: ~/recordings)

scarecrow speakers label [--all-pending | DIR...] [--no-play] \
[--no-calibrate] [--recordings-dir PATH]

  selection (one required):
    --all-pending            All sessions with coherent sidecars but no
                             speakers_segments.json yet
    DIR...                   One or more explicit session directories

  options:
    --no-play                Disable audio snippet playback
    --no-calibrate           Skip post-label calibration
    --recordings-dir PATH    Recordings root (default: ~/recordings)

scarecrow speakers calibrate [--dry-run] [--recordings-dir PATH]

  options:
    --dry-run                Print report but do not update library thresholds
    --recordings-dir PATH    Recordings root (default: ~/recordings)

scarecrow speakers list [--recordings-dir PATH] [--json]

  options:
    --json                   Print library.stats() as JSON instead of table
    --recordings-dir PATH    Recordings root (default: ~/recordings)

scarecrow speakers show <name> [--recordings-dir PATH] [--json]

  options:
    --json                   Print the speaker's sample list as JSON
    --recordings-dir PATH    Recordings root (default: ~/recordings)

scarecrow speakers prune <name> [--sample SAMPLE_ID] [--recordings-dir PATH] [--yes]

  options:
    --sample SAMPLE_ID       Remove only this specific sample ID
    --yes                    Skip confirmation prompt
    --recordings-dir PATH    Recordings root (default: ~/recordings)

scarecrow speakers rebuild [--recordings-dir PATH] [--dry-run]

  options:
    --dry-run                Compute would-be library but do not save
    --recordings-dir PATH    Recordings root (default: ~/recordings)
"""
