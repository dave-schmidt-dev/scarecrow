"""Pure analysis and grading for ``hw_app_routing_probe.py`` (no host access).

Holds the thresholds, tone-band measurement, settle timing, mic-gap summary and
the exit-criteria evaluation, so the attended probe script stays small and the
grading logic is testable with synthetic audio. Imports numpy and the standard
library only.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from itertools import pairwise

import numpy as np

# Tone-band amplitude thresholds, the same ones the owner-attended qualifier
# (`qualify_app_audio_route.py`) uses for a generated 0.08-amplitude tone.
PRESENT_MIN = 0.015
ABSENT_MAX = 0.002
ANALYSIS_WINDOW_S = 0.1  # settle timing resolution
SETTLE_STABLE_WINDOWS = 3  # trailing windows that must all match to call it settled
GAP_BLOCK_FACTOR = 5  # a gap beyond this many callback periods is a dropout
DEFAULT_MEASURE_S = 3.0
DEFAULT_MAX_GAP_S = 0.1


@dataclass(frozen=True, slots=True)
class CaptureSlice:
    """Tap-side audio over a time range plus the callbacks that delivered it.

    Attributes:
        rate: Sample rate in Hz.
        blocks: ``(t_end, samples, status_text)`` per input callback, in order.
            ``t_end`` is the monotonic callback time, ``samples`` the mono tap
            mix (1-D float), ``status_text`` empty when PortAudio flagged nothing.
        t_lo: Requested range start (monotonic seconds).
        t_hi: Requested range end (monotonic seconds).
    """

    rate: int
    blocks: tuple
    t_lo: float
    t_hi: float


def rms(samples) -> float:
    """Root-mean-square of a 1-D signal (0.0 when empty)."""
    data = np.asarray(samples, dtype=float)
    return float(np.sqrt(np.mean(data**2))) if data.size else 0.0


def tone_amplitudes(samples, rate: int, freqs) -> dict[int, float]:
    """Return the Hann-windowed spectral amplitude at each frequency in *freqs*."""
    data = np.asarray(samples, dtype=float)
    if data.size < 16:
        return {freq: 0.0 for freq in freqs}
    window = np.hanning(data.size)
    spectrum = np.abs(np.fft.rfft(data * window)) * 2 / window.sum()
    bins = np.fft.rfftfreq(data.size, 1 / rate)
    half = max(3.0, 1.5 * rate / data.size)
    return {
        freq: float(spectrum[np.abs(bins - freq) <= half].max(initial=0.0))
        for freq in freqs
    }


def classify(amplitude: float) -> str:
    """Return ``present``, ``absent`` or ``indeterminate`` for a tone amplitude."""
    if amplitude >= PRESENT_MIN:
        return "present"
    if amplitude <= ABSENT_MAX:
        return "absent"
    return "indeterminate"


def expected_audible(bundle_ids, exclusive: bool, bundle_id: str | None) -> bool:
    """Whether a process with *bundle_id* is in the tap under this description.

    Per the SDK header, ``bundleIDs`` lists processes to tap, or to exclude when
    ``exclusive`` is true. Empty list plus exclusive therefore taps everything.
    """
    return (bundle_id in tuple(bundle_ids)) != bool(exclusive)


def helper_relations(bundle_ids) -> list[dict]:
    """List pairs where one observed bundle ID is a dotted prefix of another.

    A helper process typically reports ``<app bundle>.helper...``; a prefix match
    shows an app-level ID could be matched to its helpers by name.
    """
    unique = sorted({value for value in bundle_ids if value})
    return [
        {"app": app, "helper": other}
        for app in unique
        for other in unique
        if other != app and other.startswith(app + ".")
    ]


def mic_summary(cap: CaptureSlice, max_gap_s: float) -> dict:
    """Summarize callback cadence and PortAudio status flags over a slice."""
    times = [block[0] for block in cap.blocks]
    flags = sorted({block[2] for block in cap.blocks if block[2]})
    if not times:
        return {
            "callbacks": 0,
            "max_gap_s": None,
            "expected_block_s": None,
            "status_flags": flags,
            "ok": False,
        }
    edges = [times[0] - cap.t_lo, cap.t_hi - times[-1]]
    gaps = [b - a for a, b in pairwise(times)] + edges
    frames = sorted(len(block[1]) for block in cap.blocks)
    block_s = frames[len(frames) // 2] / cap.rate
    limit = max(max_gap_s, GAP_BLOCK_FACTOR * block_s)
    worst = max(gaps)
    return {
        "callbacks": len(times),
        "frames_delivered": sum(frames),
        "frames_expected": round((cap.t_hi - cap.t_lo) * cap.rate),
        "max_gap_s": round(worst, 4),
        "expected_block_s": round(block_s, 4),
        "gap_limit_s": round(limit, 4),
        "status_flags": flags,
        "ok": not flags and worst <= limit,
    }


def analyze_step(
    cap: CaptureSlice,
    *,
    expected: dict[str, bool],
    freqs: dict[str, int],
    t_apply: float,
    max_gap_s: float,
) -> dict:
    """Grade one routing step: tone bands, broadband RMS, settle time, mic gaps.

    Args:
        cap: Tap audio from the start of the set call through the measure window.
        expected: Per player role, whether its tone should reach the tap.
        freqs: Per player role, the tone frequency in Hz.
        t_apply: Monotonic time just before ``tdsc`` was set.
        max_gap_s: Mic callback gap beyond which the stream counts as dropped.

    Returns:
        A JSON-ready dict with ``rms_window``, ``rms_steady``, per-role ``tones``,
        ``tones_as_expected``, ``settle_s`` (None when never stable) and ``mic``.
    """
    mic = mic_summary(cap, max_gap_s)
    if not cap.blocks:
        return {
            "rms_window": None,
            "rms_steady": None,
            "tones": {},
            "tones_as_expected": False,
            "settle_s": None,
            "mic": mic,
        }
    samples = np.concatenate([block[1] for block in cap.blocks])
    steady_from = t_apply + (cap.t_hi - t_apply) / 2
    steady_blocks = [block[1] for block in cap.blocks if block[0] >= steady_from]
    steady = np.concatenate(steady_blocks) if steady_blocks else samples
    amps = tone_amplitudes(steady, cap.rate, set(freqs.values()))
    tones = {}
    for role, freq in freqs.items():
        state = classify(amps[freq])
        want = expected[role]
        tones[role] = {
            "frequency_hz": freq,
            "amplitude": round(amps[freq], 5),
            "state": state,
            "expected": "present" if want else "absent",
            "ok": state == ("present" if want else "absent"),
        }
    return {
        "rms_window": round(rms(samples), 5),
        "rms_steady": round(rms(steady), 5),
        "tones": tones,
        "tones_as_expected": bool(tones) and all(t["ok"] for t in tones.values()),
        "settle_s": _settle_s(cap, samples, expected, freqs, t_apply),
        "mic": mic,
    }


def _settle_s(cap, samples, expected, freqs, t_apply) -> float | None:
    """Seconds from the set call until every tone stays in its expected state."""
    size = int(cap.rate * ANALYSIS_WINDOW_S)
    count = len(samples) // size
    if count == 0:
        return None
    matches = []
    for index in range(count):
        amps = tone_amplitudes(
            samples[index * size : (index + 1) * size], cap.rate, set(freqs.values())
        )
        matches.append(
            all(
                classify(amps[freq]) == ("present" if expected[role] else "absent")
                for role, freq in freqs.items()
            )
        )
    start = count
    while start > 0 and matches[start - 1]:
        start -= 1
    if count - start < SETTLE_STABLE_WINDOWS:
        return None
    first_block = cap.blocks[0]
    first_start = first_block[0] - len(first_block[1]) / cap.rate
    return round(max(0.0, first_start + start * ANALYSIS_WINDOW_S - t_apply), 3)


def readback_matches(
    readback: dict, written: dict, tap_uuid: str, *, all_mode: bool
) -> bool:
    """True when an independent ``tdsc`` read equals what the probe wrote.

    ``processes`` must be empty only in All mode, the one case production
    rejects (``_verify``: "legacy all-mode exclusions remain"). On include and
    exclude the HAL may legitimately mirror bundle IDs into ``processes``; it
    stays in the receipt as data.
    """
    try:
        return (
            readback["uuid"] == tap_uuid
            and Counter(readback["bundle_ids"]) == Counter(written["bundle_ids"])
            and readback["exclusive"] is bool(written["exclusive"])
            and readback["restore"] is True
            and readback["mute"] == 0
            and (not all_mode or list(readback["processes"]) == [])
        )
    except (KeyError, TypeError):
        return False


def evaluate(receipt: dict) -> list[dict]:
    """Grade a receipt body against the M1 exit criteria.

    Returns one ``{"name", "passed", "detail"}`` per criterion, in print order.
    """
    steps = receipt.get("steps", [])
    ran = [step for step in steps if not step.get("skipped")]
    complete = receipt.get("status") == "complete" and len(ran) == len(steps) > 0
    identity = receipt.get("identities", {}).get("resolved", False)

    def failing(predicate) -> list[str]:
        return [step["name"] for step in ran if not predicate(step)]

    readback_bad = failing(
        lambda s: s.get("apply", {}).get("ok") and s.get("readback", {}).get("matches")
    )
    restore_bad = failing(
        lambda s: (
            s.get("readback", {}).get("restore") is True
            and s.get("readback", {}).get("mute") == 0
        )
    )
    tone_bad = failing(lambda s: s.get("analysis", {}).get("tones_as_expected"))
    mic_parts = [receipt.get("baseline", {}).get("mic", {})] + [
        s.get("analysis", {}).get("mic", {}) for s in ran
    ]
    mic_bad = [i for i, mic in enumerate(mic_parts) if not mic.get("ok")]
    teardown = receipt.get("teardown", {})
    return [
        _criterion(
            "player_identity_resolved",
            identity,
            "player bundle IDs resolved from the HAL process list"
            if identity
            else "player has no HAL bundle identity or never appeared",
        ),
        _criterion(
            "readback_equals_written",
            complete and not readback_bad,
            _detail(complete, readback_bad, "all five steps read back as written"),
        ),
        _criterion(
            "include_exclude_change_tone",
            complete and not tone_bad,
            _detail(complete, tone_bad, "tone present/absent as expected in all steps"),
        ),
        _criterion(
            "mic_stream_no_dropout",
            bool(mic_parts) and not mic_bad,
            "no status flag or callback gap over the limit"
            if not mic_bad
            else f"mic stream glitch in windows {mic_bad} (0 = baseline)",
        ),
        _criterion(
            "restore_and_mute_read_back",
            complete and not restore_bad,
            _detail(complete, restore_bad, "processRestoreEnabled true and mute 0"),
        ),
        _criterion(
            "teardown_clean",
            teardown.get("clean") is True,
            "player, stream, description and aggregate released"
            if teardown.get("clean") is True
            else f"teardown not proven clean: {teardown}",
        ),
    ]


def _criterion(name: str, passed: bool, detail: str) -> dict:
    return {"name": name, "passed": bool(passed), "detail": detail}


def _detail(complete: bool, bad: list, ok_text: str) -> str:
    if not complete:
        return "run did not complete all steps"
    return ok_text if not bad else f"failed in steps: {', '.join(bad)}"
