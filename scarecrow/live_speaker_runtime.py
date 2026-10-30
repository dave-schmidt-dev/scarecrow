"""Runtime wiring for live speaker detection."""

from __future__ import annotations

import contextlib

from scarecrow.live_speaker_detection import LiveSpeakerDetector


def detector_for_runtime(runtime, cfg) -> LiveSpeakerDetector | None:
    """Build the runtime's detector, or ``None`` (nothing loaded) when disabled.

    Snapshots go through ``handle_live_speaker_op``; notices go straight to
    ``emit_status`` so no warning line reaches ``transcript.jsonl``.
    """
    if not getattr(cfg, "LIVE_SPEAKER_DETECTION", False):
        # A new capture cannot keep an earlier session's detector visible.
        with contextlib.suppress(AttributeError, TypeError):
            runtime.live_speaker_detector = None
        return None

    def snapshot() -> None:
        handler = getattr(runtime, "handle_live_speaker_op", None)
        if callable(handler):
            handler({"op": "snapshot"})

    detector = LiveSpeakerDetector(
        cluster_threshold=float(cfg.LIVE_SPEAKER_CLUSTER_THRESHOLD),
        change_threshold=float(cfg.LIVE_SPEAKER_CHANGE_THRESHOLD),
        split_enabled=bool(cfg.LIVE_SPLIT_ENABLED),
        on_snapshot=snapshot,
        on_notice=lambda message: runtime.emit_status(message, warning=True),
    )
    # Read-only saved-name queries reach this session's live clusters through
    # the runtime's existing live speaker command; the detector owns the state.
    with contextlib.suppress(AttributeError, TypeError):
        runtime.live_speaker_detector = detector
    return detector
