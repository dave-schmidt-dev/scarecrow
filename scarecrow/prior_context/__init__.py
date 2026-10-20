"""Connected earlier recordings ("prior context") for local summaries.

A newer recording can be linked to earlier ones. Links are keyed by a stable
recording identity (:mod:`.identity`), stored in a per-recording sidecar
(:mod:`.store`), and never written into ``transcript.jsonl``.
"""
