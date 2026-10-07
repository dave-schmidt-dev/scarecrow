"""Activation gate for shadow candidates: rejects unless every receipt binds.

Phase 6 grants no activation. ``eligible`` only says the five receipts are
present and bound to this exact candidate and configuration; applying anything
needs a later, separate gate that this module does not implement.
"""

from __future__ import annotations

from dataclasses import dataclass

from scarecrow.live_speaker_reconciliation import canonical_digest

REQUIRED_RECEIPTS = ("candidate", "configuration", "held_out", "live", "authority")


@dataclass(frozen=True)
class ActivationDecision:
    """``status`` is ``rejected`` or ``eligible``; never an applied state."""

    status: str
    missing: tuple[str, ...] = ()
    reason: str = ""


def receipt_digest(receipt: dict) -> str:
    """Digest a receipt would carry as ``receipt_digest``."""
    return canonical_digest({k: v for k, v in receipt.items() if k != "receipt_digest"})


def evaluate_activation(
    candidate_digest: str, config_digest: str, receipts: dict | None
) -> ActivationDecision:
    """Reject unless all five receipts exist, bind to this candidate and verify."""
    receipts = receipts or {}
    missing = []
    for name in REQUIRED_RECEIPTS:
        item = receipts.get(name)
        if (
            not isinstance(item, dict)
            or item.get("kind") != name
            or item.get("candidate_digest") != candidate_digest
            or item.get("config_digest") != config_digest
            or item.get("receipt_digest") != receipt_digest(item)
        ):
            missing.append(name)
    if missing:
        return ActivationDecision(
            "rejected", tuple(missing), "receipts missing or unbound"
        )
    return ActivationDecision("eligible", (), "later separate activation gate required")
