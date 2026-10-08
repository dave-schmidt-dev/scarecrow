"""
Headless BatchCoordinator construction and the poll/inject clip-replay drivers used by
mode (b).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import numpy as np
from corpus_replay import CorpusReplayMic


class _FakeTranscriber:
    """Minimal stand-in for ``scarecrow.transcriber.Transcriber``.

    Structurally mirrors ``tests/test_batching.py``'s ``FakeTranscriber``
    (per the task brief's "COPY that construction approach" instruction),
    but simplified. The bindings ``on_submit`` observer records admitted
    audio while the real coordinator still exercises its executor path, so
    this worker returns an inert result and never emits transcript text.
    """

    consecutive_failures = 0

    def transcribe_batch(self, *_args, **_kwargs):
        """Return an inert result; the binding observer captures audio."""
        return ""


def _build_bindings(cfg, *, on_submit=None):
    """Build the ``BatchCoordinatorBindings`` shared by every coordinator
    constructor in this module.

    Mirrors ``tests/test_batching.py``'s ``_bindings()`` construction
    approach (per the task brief), simplified for this script:
    mute-state providers always report unmuted, ``rotation_guard`` always
    reports clear -- this replay has no notion of mute state or
    in-progress teardown. Factored out of ``_build_gated_coordinator``
    (Task A0.6) so ``_build_full_gated_coordinator`` (below) doesn't
    duplicate it.
    """
    from scarecrow.batching import BatchCoordinatorBindings

    return BatchCoordinatorBindings(
        transcriber=_FakeTranscriber(),
        on_transcript=lambda *_args, **_kwargs: None,
        on_warning=lambda _message: None,
        on_error=lambda _message: None,
        post_to_ui=lambda callback, *args: callback(*args),
        cfg=cfg,
        mic_muted=lambda: False,
        sys_muted=lambda: False,
        rotation_guard=lambda: False,
        on_status=None,
        on_submit=on_submit,
    )


def _build_gated_coordinator(cfg):
    """Construct a fresh headless coordinator with an admission observer.

    The observer is bound through ``BatchCoordinatorBindings`` and sees both
    ordinary drain submissions and ``flush_final`` submissions.

    Returns:
        ``(coordinator, mic_submissions)`` -- ``mic_submissions`` is the
        list every admitted mic submission appends
        ``np.asarray(audio).copy()`` to, in submission order.
    """
    from scarecrow.batching import BatchCoordinator

    submissions: dict[str, list[np.ndarray]] = {}

    def capture(source: str, audio, _elapsed: int) -> None:
        submissions.setdefault(source, []).append(np.asarray(audio).copy())

    coordinator = BatchCoordinator(_build_bindings(cfg, on_submit=capture))
    return coordinator, submissions.setdefault("mic", [])


def _build_full_gated_coordinator(cfg):
    """Construct a fresh headless coordinator with per-source observation.

    This is the event-driver entry point used for mixed mic/sys replays.

    Returns:
        ``(coordinator, submissions)`` -- ``submissions`` is a per-source
        ``{"mic": [...], "sys": [...]}``-shaped dict (keys created lazily),
        shared by all drain paths.
    """
    from scarecrow.batching import BatchCoordinator

    submissions: dict[str, list[np.ndarray]] = {}

    def capture(source: str, audio, _elapsed: int) -> None:
        submissions.setdefault(source, []).append(np.asarray(audio).copy())

    coordinator = BatchCoordinator(_build_bindings(cfg, on_submit=capture))
    return coordinator, submissions


def _replay_clip_through_gate(clip_path: Path, cfg, coordinator) -> None:
    """Drive one corpus clip through *coordinator* at the live poll cadence.

    ``feed_next_interval()`` then ``coordinator.poll_drain(mic, None,
    elapsed)`` per tick -- exactly the loop
    ``scarecrow.capture_executor.HeadlessCaptureExecutor``'s poll worker runs
    against ``BatchCoordinator.poll_drain`` -- until the clip is
    exhausted, plus one extra ``poll_drain`` after the last feed (catches a
    silence boundary that had just barely not qualified yet, mirroring
    ``CorpusReplayMic.iter_drained_buffers``'s own post-loop
    ``drain_to_silence()`` attempt).

    The clip tail uses the shared maintenance ``BatchCoordinator.flush_final``
    path, not native owner shutdown or its typed terminal proof. Its bindings
    observer records accepted work even though the worker remains asynchronous.
    """
    mic = CorpusReplayMic(clip_path, cfg=cfg)

    elapsed = 0
    while mic.feed_next_interval():
        elapsed += cfg.VAD_POLL_INTERVAL_MS
        coordinator.poll_drain(mic, None, elapsed)
    coordinator.poll_drain(mic, None, elapsed)

    coordinator.flush_final(mic, None, include_ui=False)


# Task A0.6: dispatch table for the four NON-poll drain/flush call sites the
# harness previously never exercised, plus "poll" itself (so
# ``_replay_clip_with_injected_drain`` can treat every tick uniformly). Each
# entry is ``(coordinator, mic, sys_cap, elapsed) -> None``, calling only
# PUBLIC ``BatchCoordinator`` methods -- ``boundary_drain(..., check_busy=...)``
# is the shared dispatcher native capture call sites use for both
# ``_boundary_drain_unconditional``/``_boundary_drain_checked``, so this table
# goes through it rather than the private methods directly.
_DRAIN_DISPATCH: dict[str, Callable[..., None]] = {
    "poll": lambda coordinator, mic, sys_cap, elapsed: coordinator.poll_drain(
        mic, sys_cap, elapsed
    ),
    "pause": lambda coordinator, mic, sys_cap, elapsed: coordinator.pause_drain(
        mic, sys_cap, elapsed
    ),
    "boundary_unconditional": (
        lambda coordinator, mic, sys_cap, elapsed: coordinator.boundary_drain(
            mic, sys_cap, elapsed, check_busy=False
        )
    ),
    "boundary_checked": (
        lambda coordinator, mic, sys_cap, elapsed: coordinator.boundary_drain(
            mic, sys_cap, elapsed, check_busy=True
        )
    ),
    "flush_final": (
        lambda coordinator, mic, sys_cap, elapsed: coordinator.flush_final(
            mic, sys_cap, include_ui=False
        )
    ),
}


def _replay_clip_with_injected_drain(
    clip: str | Path | np.ndarray,
    cfg,
    coordinator,
    *,
    inject_kind: str,
    inject_after_ticks: int,
    sys_cap=None,
) -> CorpusReplayMic:
    """Drive one clip through *coordinator* at the live poll cadence, like
    ``_replay_clip_through_gate``, but inject a call to one of the four
    drain/flush call site mid-clip (Task A0.6).

    Every poll tick calls ``coordinator.poll_drain(mic, sys_cap, elapsed)``
    as usual EXCEPT tick number *inject_after_ticks*, which instead calls
    *inject_kind* (one of ``_DRAIN_DISPATCH``'s keys:
    ``"pause"``/``"boundary_unconditional"``/``"boundary_checked"``/
    ``"flush_final"``) -- proving that a real tail surviving to one of
    those call sites (not just ``poll_drain``) is observed by the bindings
    hook installed by ``_build_full_gated_coordinator``.

    If *inject_after_ticks* is at or beyond the clip's total tick count,
    the injected call fires once, after the feed loop ends, in place of
    the loop's own post-loop catch-up ``poll_drain`` (mirroring
    ``_replay_clip_through_gate``'s own "one extra poll_drain after the
    last feed" tail catch).

    The driver's final ``flush_final`` call catches any tail that accumulated
    after an earlier mid-clip injection.

    Source-agnostic (per the task brief -- this driver mechanism must be
    reusable for a future sys harness, not just mic): *mic*/*sys_cap* are
    whatever duck-typed recorder-like objects the caller passes
    (``CorpusReplayMic`` today for mic; a future sys-side replay object
    for *sys_cap*, per B3.1) -- this function only ever calls methods
    ``BatchCoordinator`` itself calls on them, never inspects their type.

    Args:
        clip: Path to a corpus WAV, or an already-decoded float32 array
            (same accepted shapes as ``CorpusReplayMic``).
        cfg: The ``Config`` driving poll cadence / VAD thresholds.
        coordinator: A ``BatchCoordinator`` with capture installed --
            build via ``_build_full_gated_coordinator(cfg)``.
        inject_kind: Which non-poll call site to inject; must be a key of
            ``_DRAIN_DISPATCH`` other than ``"poll"``.
        inject_after_ticks: 1-based poll-tick count after which the
            injected call replaces that tick's ``poll_drain``.
        sys_cap: Optional duck-typed sys-slot object; ``None`` (default)
            keeps this a mic-only replay, matching every non-poll drain
            method's own ``if sys_cap is not None`` guards.

    Returns:
        The ``CorpusReplayMic`` that drove mic audio, for callers that
        want to inspect post-replay state (e.g. remaining
        ``buffer_seconds``).

    Raises:
        ValueError: *inject_kind* isn't a recognized, non-``"poll"``
            ``_DRAIN_DISPATCH`` key.
    """
    if inject_kind not in _DRAIN_DISPATCH or inject_kind == "poll":
        valid = sorted(k for k in _DRAIN_DISPATCH if k != "poll")
        raise ValueError(
            f"inject_kind {inject_kind!r} must be one of {valid} "
            "(not 'poll' -- that's the default, uninjected tick)"
        )

    mic = CorpusReplayMic(clip, cfg=cfg)

    elapsed = 0
    tick = 0
    injected = False
    while mic.feed_next_interval():
        elapsed += cfg.VAD_POLL_INTERVAL_MS
        tick += 1
        if tick == inject_after_ticks:
            _DRAIN_DISPATCH[inject_kind](coordinator, mic, sys_cap, elapsed)
            injected = True
        else:
            _DRAIN_DISPATCH["poll"](coordinator, mic, sys_cap, elapsed)
    if injected:
        _DRAIN_DISPATCH["poll"](coordinator, mic, sys_cap, elapsed)
    else:
        _DRAIN_DISPATCH[inject_kind](coordinator, mic, sys_cap, elapsed)

    coordinator.flush_final(mic, None, include_ui=False)

    return mic
