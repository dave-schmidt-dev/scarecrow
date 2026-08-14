"""Tests for the AEC warm-up log analyzer (scripts/analyze_aec_warmup.py).

This parser's output is the evidence `_WARMUP_GRACE` will be re-chosen from, so
a pairing bug would not surface as a crash — it would surface as a wrong
threshold shipped on confident-looking numbers. The cases below pin the two
readings that decide the question: what counts as a warm-up *sample*, and what
counts as a *never proved alive* incident.
"""

from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from analyze_aec_warmup import parse_log  # noqa: E402

_START = (
    "{stamp} scarecrow.app DEBUG watchdog tag=aec event=start "
    "reason={reason} t={t:.3f} elapsed=0"
)
_ALIVE = (
    "{stamp} scarecrow.app DEBUG watchdog tag=aec event=alive_flip "
    "from=False to=True t={t:.3f}"
)
_DEAD = (
    "{stamp} scarecrow.app DEBUG watchdog tag=aec event=alive_flip "
    "from=True to=False t={t:.3f}"
)
#: The first-observation edge added to app.py on 2026-08-14.
_ALIVE_FROM_NONE = (
    "{stamp} scarecrow.app DEBUG watchdog tag=aec event=alive_flip "
    "from=None to=True t={t:.3f}"
)
#: The speech-independent fallback anchor (150 ms VAD poll), the only liveness
#: evidence an archived log carries for an instance that was already alive at
#: its first watchdog tick.
_STT_AEC = (
    "{stamp} scarecrow.app DEBUG STT mic source -> aec (aec: alive=True "
    "callback=True | raw: callback=True stale=0.00s)"
)
_STT_RAW = (
    "{stamp} scarecrow.app DEBUG STT mic source -> raw (aec: alive=False "
    "callback=False | raw: callback=True stale=0.00s)"
)


def _log(tmp_path: Path, lines: list[str]) -> Path:
    path = tmp_path / "debug.log"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_pairs_start_with_next_alive_flip(tmp_path: Path) -> None:
    path = _log(
        tmp_path,
        [
            _START.format(
                stamp="2026-08-07 08:22:22,113", reason="cold_start", t=100.0
            ),
            _ALIVE.format(stamp="2026-08-07 08:22:31,119", t=109.006),
        ],
    )

    (obs,) = parse_log(path)
    assert obs.reason == "cold_start"
    assert obs.duration is not None
    assert abs(obs.duration - 9.006) < 1e-6


def test_start_replaced_before_proving_alive_has_no_duration(tmp_path: Path) -> None:
    """The incident class: an instance declared dead and replaced. It must not
    silently vanish — it is the failure the grace exists to prevent."""
    path = _log(
        tmp_path,
        [
            _START.format(
                stamp="2026-08-07 08:00:00,000", reason="cold_start", t=100.0
            ),
            _START.format(
                stamp="2026-08-07 08:00:11,000", reason="tier1_restart", t=111.0
            ),
            _ALIVE.format(stamp="2026-08-07 08:00:20,000", t=120.0),
        ],
    )

    first, second = parse_log(path)
    assert first.reason == "cold_start"
    assert first.duration is None, "a replaced start never proved alive"
    assert second.reason == "tier1_restart"
    assert second.duration is not None
    assert abs(second.duration - 9.0) < 1e-6


def test_trailing_start_with_no_alive_flip(tmp_path: Path) -> None:
    """A session that ended while the AEC was still unproven."""
    path = _log(
        tmp_path,
        [_START.format(stamp="2026-08-07 08:00:00,000", reason="cold_start", t=100.0)],
    )

    (obs,) = parse_log(path)
    assert obs.duration is None


def test_death_flip_is_not_mistaken_for_proof_of_life(tmp_path: Path) -> None:
    """``from=True to=False`` is the capture DYING. Matching it as proof of
    life would turn every death into a spuriously fast warm-up sample and drag
    the measured distribution down."""
    path = _log(
        tmp_path,
        [
            _START.format(
                stamp="2026-08-07 08:00:00,000", reason="cold_start", t=100.0
            ),
            _DEAD.format(stamp="2026-08-07 08:00:02,000", t=102.0),
        ],
    )

    (obs,) = parse_log(path)
    assert obs.duration is None


def test_ignores_unrelated_and_sys_tagged_lines(tmp_path: Path) -> None:
    path = _log(
        tmp_path,
        [
            "2026-08-07 07:59:00,000 scarecrow.app INFO Recording started",
            "2026-08-07 07:59:30,000 scarecrow.app DEBUG watchdog tag=sys "
            "event=alive_flip from=False to=True t=95.000",
            _START.format(
                stamp="2026-08-07 08:00:00,000", reason="cold_start", t=100.0
            ),
            _ALIVE.format(stamp="2026-08-07 08:00:07,000", t=107.0),
        ],
    )

    (obs,) = parse_log(path)
    assert obs.duration is not None
    assert abs(obs.duration - 7.0) < 1e-6


def test_unreadable_log_is_not_fatal(tmp_path: Path) -> None:
    assert parse_log(tmp_path / "missing.log") == []


# ---------------------------------------------------------------------------
# Survivorship regression (2026-08-14)
#
# app.py logged alive_flip only on a False->True edge while
# _aec_last_alive_state starts at None, so an AEC already alive at its FIRST
# watchdog tick logged nothing. Reading such a log, this parser called the
# FASTEST starts "never proved alive" — the same bucket as a real failure —
# and every statistic drawn from it described the slow tail alone. Both halves
# of the fix are pinned here: the new log shape, and the fallback anchor that
# recovers the measurement from logs already on disk.
# ---------------------------------------------------------------------------


def test_alive_flip_from_none_counts_as_proof_of_life(tmp_path: Path) -> None:
    path = _log(
        tmp_path,
        [
            _START.format(
                stamp="2026-08-14 16:51:53,899", reason="cold_start", t=100.0
            ),
            _ALIVE_FROM_NONE.format(stamp="2026-08-14 16:51:54,899", t=101.0),
        ],
    )

    (obs,) = parse_log(path)
    assert obs.duration is not None, "from=None is a first observation, not a failure"
    assert abs(obs.duration - 1.0) < 1e-6
    assert obs.anchor == "watchdog"


def test_instant_start_with_no_flip_at_all_is_measured_not_written_off(
    tmp_path: Path,
) -> None:
    """The exact archived-log shape the bug produced: a cold start whose AEC was
    alive before the first 1 Hz tick, so no alive_flip line exists anywhere."""
    path = _log(
        tmp_path,
        [
            _START.format(
                stamp="2026-08-07 12:25:09,100", reason="cold_start", t=100.0
            ),
            _STT_AEC.format(stamp="2026-08-07 12:25:09,253"),
        ],
    )

    (obs,) = parse_log(path)
    assert obs.duration is not None, (
        "an instantly-alive start must not be counted as never proved alive"
    )
    assert abs(obs.duration - 0.153) < 1e-6
    assert obs.anchor == "stt"


def test_stt_anchor_wins_when_it_precedes_the_watchdog_tick(tmp_path: Path) -> None:
    """Both anchors observe the same predicate; the 150 ms one lands first and
    is the tighter bound. Taking the later one would re-inflate every duration
    by up to a full tick."""
    path = _log(
        tmp_path,
        [
            _START.format(
                stamp="2026-08-07 08:00:00,000", reason="cold_start", t=100.0
            ),
            _STT_AEC.format(stamp="2026-08-07 08:00:04,200"),
            _ALIVE.format(stamp="2026-08-07 08:00:05,000", t=105.0),
        ],
    )

    (obs,) = parse_log(path)
    assert obs.anchor == "stt"
    assert abs(obs.duration - 4.2) < 1e-6  # type: ignore[operator]


def test_routing_to_raw_is_not_proof_of_life(tmp_path: Path) -> None:
    """``-> raw`` is the AEC being unavailable. Only the ``-> aec`` flip with
    alive=True callback=True carries the watchdog's compound predicate."""
    path = _log(
        tmp_path,
        [
            _START.format(
                stamp="2026-08-07 08:00:00,000", reason="cold_start", t=100.0
            ),
            _STT_RAW.format(stamp="2026-08-07 08:00:00,150"),
        ],
    )

    (obs,) = parse_log(path)
    assert obs.duration is None


def test_stt_flip_stamped_before_its_start_is_rejected(tmp_path: Path) -> None:
    """Wall-clock stamps can run backwards across a rotation boundary or a
    clock step, unlike the monotonic ``t=`` the watchdog anchor uses. A
    negative delta must be dropped, not clamped: clamping to 0.0 would
    manufacture a fake instant warm-up, which is precisely the reading this
    whole correction exists to get right. A later valid anchor still pairs."""
    path = _log(
        tmp_path,
        [
            _START.format(
                stamp="2026-08-07 08:00:05,000", reason="tier1_restart", t=105.0
            ),
            _STT_AEC.format(stamp="2026-08-07 08:00:00,000"),  # stamped earlier
            _STT_AEC.format(stamp="2026-08-07 08:00:08,000"),
        ],
    )

    (obs,) = parse_log(path)
    assert obs.anchor == "stt"
    assert abs(obs.duration - 3.0) < 1e-6, (  # type: ignore[operator]
        "must pair with the later valid line, not the backwards-stamped one"
    )
