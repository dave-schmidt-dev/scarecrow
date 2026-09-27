"""
Shared app state enum, status styling, elapsed-time formatting, and the module logger.
"""

from __future__ import annotations

import logging
from enum import Enum, auto

from scarecrow import (
    config,
)

log = logging.getLogger("scarecrow.app")


BATCH_INTERVAL_SECONDS = config.BATCH_INTERVAL
RICHLOG_MAX_LINES = 500


class AppState(Enum):
    IDLE = auto()
    RECORDING = auto()
    PAUSED = auto()


_STATE_STYLE: dict[AppState, tuple[str, str, str]] = {
    AppState.IDLE: ("IDLE", "dim", ""),
    AppState.RECORDING: ("REC", "bold white on dark_red", "\U0001f3a4"),
    AppState.PAUSED: ("PAUSED", "bold black on yellow", ""),
}


def _format_elapsed(elapsed: int) -> str:
    """Format elapsed seconds as zero-padded ``HH:MM:SS``."""
    h = elapsed // 3600
    m = (elapsed % 3600) // 60
    s = elapsed % 60
    return f"{h:02d}:{m:02d}:{s:02d}"
