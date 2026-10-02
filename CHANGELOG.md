# Changelog

All notable changes to this project are documented here.
This file follows Keep a Changelog 1.1.0 and Semantic Versioning 2.0.0.

## [Unreleased]

### Added
- Searchable recording library with lifecycle filters, transcript and
  summary detail, revisioned wording/notes edits, history/undo and corrected text
  export. Uncertain saves retain drafts until durable receipt reconciliation.
  Retry save reuses the original frozen mutation; unresolved outcomes block
  export, and discarding a pending draft requires reload before further writes.
- Synthetic native state and offscreen normal/narrow render fixtures.
- Documented archive mutation guards (`expected_revision`,
  `expected_source_sha256`, and existing-entry `expected_digest`), receipt-first
  retries and timeout reconciliation. Capability-confirmed fallback and distinct
  validation/capacity/busy errors preserve truthful read-only and failure states.

### Changed
- Summary and report artifacts remain labeled original-source snapshots after
  corrections. Active and processing recordings remain read-only.
- Cleanup protects archived Tasks at proposal and immediately before move, and
  conservatively preserves unreadable correction evidence.

Source candidate passed automated gates; installed/live acceptance remains pending.
