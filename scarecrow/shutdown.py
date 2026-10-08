"""Shared elapsed-time formatting retained after TUI shutdown retirement."""

from __future__ import annotations


def _format_elapsed(elapsed: int) -> str:
    """Format elapsed seconds for the terminal shutdown summary."""
    h, remainder = divmod(int(elapsed), 3600)
    m, s = divmod(remainder, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"
