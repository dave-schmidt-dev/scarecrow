"""REAL-HARDWARE-ONLY aggregate device-count-change helper for Scarecrow scripts.

Requires live CoreAudio + mic TCC permission and can trigger a process-wide
PortAudio reinit. MUST NEVER be imported by any hermetic test or by anything
``scripts/run_test_suite.sh`` runs.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator

from scarecrow.audio_tap import create_mic_tap_aggregate, destroy_mic_tap_aggregate


@contextlib.contextmanager
def aggregate_device_count_change() -> Iterator[None]:
    """Context manager creating a temporary mic+tap aggregate device on enter
    and destroying it on exit.

    Simulates a live CoreAudio device-count change (and PortAudio reinit).

    Raises:
        RuntimeError: If create_mic_tap_aggregate returns None (e.g. TCC or
            CoreAudio aggregate unavailable).
    """
    handle = create_mic_tap_aggregate()
    if handle is None:
        raise RuntimeError(
            "create_mic_tap_aggregate failed: TCC or CoreAudio aggregate unavailable"
        )
    try:
        yield
    finally:
        with contextlib.suppress(Exception):
            destroy_mic_tap_aggregate(handle)
