"""Receiver-side ingestion inspection (`scarecrow/ingest.py`).

Every negative assertion in this file names the mutant it dies to. An
assertion that something did *not* happen passes trivially when nothing ran at
all, so the mutation result is part of the test's evidence — and unlike a
positive assertion, that evidence is invisible in the file unless it is
written down.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest

from scarecrow.ingest import (
    SEVERITY_ERROR,
    SEVERITY_WARNING,
    Finding,
    inspect_session,
)

IOS_START = {
    "type": "session_start",
    "schema_version": 1,
    "session_id": "2026-08-21_15-04-05",
    "timestamp": "2026-08-21T15:04:05-04:00",
    "session_dir": "/var/mobile/…/2026-08-21_15-04-05",
    "pcm": {"encoding": "s16le", "sample_rate": 16000, "channels": 1},
    "owner": "ios.session.writer",
    "producer": {
        "kind": "ios",
        "device_id": "a3f1c0de-0000-4000-8000-000000000001",
        "platform": "iOS 26.5",
        "app_version": "1.0.0 (12)",
    },
    "sources": ["near"],
}

LEGACY_START = {
    "type": "session_start",
    "schema_version": 1,
    "session_id": "2026-05-02_09-00-00",
    "timestamp": "2026-05-02T09:00:00-04:00",
    "session_dir": "/recordings/2026-05-02_09-00-00",
    "pcm": {"encoding": "s16le", "sample_rate": 16000, "channels": 1},
    "owner": "native.session.writer",
}

METRICS = {"type": "session_metrics", "schema_version": 1, "clean_close": True}


def _codes(findings: tuple[Finding, ...]) -> list[str]:
    return [f.code for f in findings]


def _session(
    tmp_path: Path,
    *,
    start: dict | None = None,
    terminal: dict | list[dict] | None = None,
    audio: dict[str, bytes] | None = None,
    incomplete: tuple[str, ...] = (),
    marker: dict | None = None,
    name: str = "2026-08-21_15-04-05",
    extra_lines: tuple[str, ...] = (),
) -> Path:
    """Build a session directory as a producer would have left it."""
    session_dir = tmp_path / name
    session_dir.mkdir()
    lines: list[str] = []
    if start is not None:
        lines.append(json.dumps(start))
    if terminal is not None:
        for event in terminal if isinstance(terminal, list) else [terminal]:
            lines.append(json.dumps(event))
    lines.extend(extra_lines)
    if start is not None or terminal is not None or extra_lines:
        (session_dir / "transcript.jsonl").write_text("\n".join(lines) + "\n")
    for filename, payload in (audio or {}).items():
        (session_dir / filename).write_bytes(payload)
    for filename in incomplete:
        (session_dir / f"{filename}.incomplete").write_text("")
    if marker is not None:
        (session_dir / ".active").write_text(json.dumps(marker))
    return session_dir


def _snapshot(root: Path) -> dict[str, str]:
    """Relative path → sha256, for every file under *root*."""
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


# --------------------------------------------------------------------------
# R7 — ingestion is read-only
# --------------------------------------------------------------------------


def test_inspection_leaves_the_transferred_directory_byte_identical(
    tmp_path: Path,
) -> None:
    """R7: the directory is immutable evidence.

    Asserted on the file *set* as well as on contents, so a future derived
    record cannot satisfy this by being written inside the session directory —
    a sidecar the receiver owns goes outside it. Dies to a mutant that unlinks
    the `.incomplete` marker after measuring it, which is exactly the
    "promote it to complete" repair R7 forbids.
    """
    session_dir = _session(
        tmp_path,
        start=IOS_START,
        terminal={"type": "session_abandoned", "swept_by": "ios.launch.sweep"},
        audio={"audio.wav": b"\x00" * 4096},
        incomplete=("audio.wav",),
        marker={"pid": 999999, "session_id": "x", "phase": "recording"},
    )
    before = _snapshot(session_dir)

    inspect_session(session_dir, recordings_dir=tmp_path)

    after = _snapshot(session_dir)
    assert after == before, "inspection mutated the transferred directory"
    assert set(after) == set(before), "inspection added or removed a file"


# --------------------------------------------------------------------------
# A terminal record is read for its existence, never for its claims
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "observed",
    [
        {"audio.wav": 999_999_999},  # wildly high
        {"audio.wav": 0},  # wildly low
        {"audio_sys.wav": 4096},  # a file the session never declared
        {},  # absent entirely
    ],
)
def test_measured_bytes_ignore_whatever_the_sweep_observed(
    tmp_path: Path, observed: dict[str, int]
) -> None:
    """R5.1: `observed_bytes` is the sweep's observation at discovery time.

    Re-measuring is the only path to a byte count, not a fallback for when the
    record is missing — code that measures only sometimes has two behaviours to
    keep consistent. Dies to a mutant that seeds `measured_bytes` from
    `observed_bytes` when the key is present.
    """
    session_dir = _session(
        tmp_path,
        start=IOS_START,
        terminal={
            "type": "session_abandoned",
            "terminal": True,
            "last_phase": "recording",
            "observed_bytes": observed,
            "incomplete_files": ["audio.wav"],
            "swept_by": "ios.launch.sweep",
        },
        audio={"audio.wav": b"\x00" * 4096},
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert report.measured_bytes == {"audio.wav": 4096}
    assert report.terminal_kind == "session_abandoned"
    assert report.eligible


def test_an_abandoned_session_is_as_ingestible_as_a_closed_one(tmp_path: Path) -> None:
    """R5.1 exists so the ordinary phone shutdown path stays transferable."""
    abandoned = inspect_session(
        _session(
            tmp_path,
            start=IOS_START,
            terminal={"type": "session_abandoned", "swept_by": "ios.launch.sweep"},
            audio={"audio.wav": b"\x00" * 4096},
            name="abandoned",
        ),
        recordings_dir=tmp_path,
    )
    closed = inspect_session(
        _session(
            tmp_path,
            start=IOS_START,
            terminal=METRICS,
            audio={"audio.wav": b"\x00" * 4096},
            name="closed",
        ),
        recordings_dir=tmp_path,
    )
    assert abandoned.eligible and closed.eligible
    assert abandoned.measured_bytes == closed.measured_bytes
    # Equally *ingestible* is not equally *closed*. agent-ios found the
    # converse of this in the iOS UI, where one disposition covered any
    # terminal record and reported a truncated recording as "closed before the
    # app stopped" — INV-6 failing through the reporting path rather than the
    # recording one. The report keeps the raw type so a consumer cannot
    # collapse them by accident; "abandoned" is the honest word for a session
    # nothing closed, and it is never spelled the same as one that was.
    assert abandoned.terminal_kind == "session_abandoned"
    assert closed.terminal_kind == "session_metrics"
    assert abandoned.terminal_kind != closed.terminal_kind


def test_an_unknown_terminal_type_is_refused_rather_than_assumed_terminal(
    tmp_path: Path,
) -> None:
    """R5.1: for a terminal record the unknown-type rule cuts protective.

    A reader that does not recognise the type sees a session with no terminal
    record and is right to refuse it. Dies to a mutant that treats any event
    carrying `"terminal": true` as terminal.
    """
    session_dir = _session(
        tmp_path,
        start=IOS_START,
        terminal={"type": "session_vanished", "terminal": True},
        audio={"audio.wav": b"\x00" * 4096},
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert not report.eligible
    assert "no_terminal_record" in _codes(report.errors)
    assert report.terminal_kind is None


def test_two_terminal_records_are_refused(tmp_path: Path) -> None:
    """R5 clause 2 admits exactly one — the sweep's idempotence guard failing
    open is the way this shape reaches a receiver."""
    session_dir = _session(
        tmp_path,
        start=IOS_START,
        terminal=[METRICS, {"type": "session_abandoned"}],
        audio={"audio.wav": b"\x00" * 4096},
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert not report.eligible
    assert "multiple_terminal_records" in _codes(report.errors)


# --------------------------------------------------------------------------
# A session can be permanently ineligible without being damaged
# --------------------------------------------------------------------------


def test_a_stale_marker_still_blocks_ingestion(tmp_path: Path) -> None:
    """R5 clause 3 turns on the marker's presence, not on its liveness.

    This marker names a dead local PID, so `session_is_live()` answers False —
    the session is not recording, and it is still not transferable, because a
    sweep whose fsync failed leaves the marker standing on purpose. Dies to a
    mutant that gates on `session_is_live(session_dir)` instead of on
    `.active` existing, which is the natural-looking version of this check and
    the one that silently ingests a session the producer never closed.
    """
    session_dir = _session(
        tmp_path,
        start=IOS_START,
        terminal=METRICS,
        audio={"audio.wav": b"\x00" * 4096},
        marker={"pid": 999_999, "session_id": "x", "phase": "recording"},
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert not report.eligible
    assert "active_marker_present" in _codes(report.errors)


def test_a_foreign_marker_is_reported_as_unevaluable_not_as_recording(
    tmp_path: Path,
) -> None:
    """R4: a PID carried across a device boundary is just an integer.

    The marker names *this* process's live PID under another device's id. A
    reader that evaluated it locally would call the session live and wait
    forever on an owner that may have been off for months. Dies to a mutant
    that words the finding from `session_is_live()` — the wording flips to
    "the marker names this device", which is false.
    """
    session_dir = _session(
        tmp_path,
        start=IOS_START,
        terminal=METRICS,
        audio={"audio.wav": b"\x00" * 4096},
        marker={
            "pid": os.getpid(),
            "session_id": "x",
            "phase": "recording",
            "owner_device": {"kind": "ios", "id": "a-phone-not-this-mac"},
        },
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert not report.eligible
    marker_finding = next(f for f in report.errors if f.code == "active_marker_present")
    assert "not evaluable" in marker_finding.detail


def test_a_marker_with_no_transcript_is_never_ingestible(tmp_path: Path) -> None:
    """R5.1: a start that failed before it got that far.

    Distinguished from `no_terminal_record` on purpose — the sweep does not
    fabricate a transcript, so this directory never becomes eligible, and a
    caller that retries the two cases the same way retries this one forever.
    """
    session_dir = _session(tmp_path, marker={"pid": 999_999, "session_id": "x"})
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert not report.eligible
    assert _codes(report.errors) == ["no_transcript"]


# --------------------------------------------------------------------------
# R2 — origin and source set are declared, never inferred
# --------------------------------------------------------------------------


def test_a_near_only_ios_session_with_no_far_file_is_correct_not_missing(
    tmp_path: Path,
) -> None:
    """R2: absence is by design when the session declared it absent."""
    session_dir = _session(
        tmp_path,
        start=IOS_START,
        terminal=METRICS,
        audio={"audio.wav": b"\x00" * 4096},
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert report.eligible
    assert report.sources == ("near",)
    assert report.producer_kind == "ios"
    assert "source_set_mismatch" not in _codes(report.findings)


def test_a_declared_source_with_no_file_is_a_mismatch(tmp_path: Path) -> None:
    """R2: undeclared absence is absence-by-failure and must be surfaced."""
    start = dict(IOS_START, sources=["near", "far"])
    session_dir = _session(
        tmp_path, start=start, terminal=METRICS, audio={"audio.wav": b"\x00" * 4096}
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert not report.eligible
    assert "source_set_mismatch" in _codes(report.errors)
    assert report.measured_bytes == {"audio.wav": 4096}


def test_a_file_with_no_declared_source_is_a_mismatch(tmp_path: Path) -> None:
    """R2 checks both directions and repairs neither."""
    session_dir = _session(
        tmp_path,
        start=IOS_START,
        terminal=METRICS,
        audio={"audio.wav": b"\x00" * 4096, "audio_sys.wav": b"\x00" * 8192},
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert not report.eligible
    assert "source_set_mismatch" in _codes(report.errors)
    # Measured anyway: the report says what is on disk. Dies to a mutant that
    # skips measurement for an undeclared file, which would leave the operator
    # with a mismatch and no size to judge it by.
    assert report.measured_bytes["audio_sys.wav"] == 8192


def test_a_legacy_session_gets_the_default_and_a_warning_that_says_so(
    tmp_path: Path,
) -> None:
    """R2: exactly one default, and applying it silently is not permitted."""
    session_dir = _session(
        tmp_path,
        start=LEGACY_START,
        terminal=METRICS,
        audio={"audio.wav": b"\x00" * 4096, "audio_sys.wav": b"\x00" * 8192},
        name="2026-05-02_09-00-00",
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert report.producer_kind == "mac"
    assert report.sources == ("near", "far")
    assert report.sources_defaulted is True
    assert "legacy_producer_default" in _codes(report.warnings)
    assert report.eligible, "the default is permitted; only silence is not"


def test_origin_is_keyed_off_producer_kind_and_not_off_owner(tmp_path: Path) -> None:
    """R2: `owner` names the component, `producer.kind` names the origin.

    This test constructs the divergence deliberately: an iOS session carrying
    the Mac writer's `owner`, which is exactly what R2 says readers must be
    immune to. It used to lean on the shipped
    `tests/fixtures/remote/ios_session_start.jsonl` carrying that value, but
    the fixture contradicted the prose it illustrates and was corrected to
    `ios.session.writer`; a fixture is a worked example, and one that
    disagrees with its own rule misleads whoever reuses it next. Building the
    contradiction inline is also the more honest shape — the divergence is the
    subject of this test, not an incidental property of a shared file. Dies to
    a mutant that derives the kind from the `owner` prefix.
    """
    start = dict(IOS_START, owner="native.session.writer")
    session_dir = _session(
        tmp_path, start=start, terminal=METRICS, audio={"audio.wav": b"\x00" * 4096}
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert report.producer_kind == "ios"


def test_a_half_declared_session_start_is_malformed_not_legacy(tmp_path: Path) -> None:
    """R2's default is applied as a unit.

    A `session_start` with `producer` but no `sources` never existed as a
    written shape: treating it as legacy would mean inventing the missing half
    and then reporting a source set the producer never declared.
    """
    start = dict(IOS_START)
    del start["sources"]
    session_dir = _session(
        tmp_path, start=start, terminal=METRICS, audio={"audio.wav": b"\x00" * 4096}
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert report.sources_defaulted is True
    assert "legacy_producer_default" in _codes(report.warnings)
    assert report.producer_kind == "mac", "the default is applied whole"


def test_an_unmappable_declared_source_is_refused_rather_than_dropped(
    tmp_path: Path,
) -> None:
    """A source this reader cannot map to a file is surfaced, not skipped.

    Dies to a mutant that filters unknown sources out of the declared set
    without a finding, which would ingest a session while silently ignoring
    a channel the producer said it recorded.
    """
    start = dict(IOS_START, sources=["near", "ambient"])
    session_dir = _session(
        tmp_path, start=start, terminal=METRICS, audio={"audio.wav": b"\x00" * 4096}
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert not report.eligible
    assert "unknown_declared_source" in _codes(report.errors)


# --------------------------------------------------------------------------
# Incompleteness is preserved, never repaired
# --------------------------------------------------------------------------


def test_an_incomplete_transfer_is_ingested_as_incomplete(tmp_path: Path) -> None:
    """R5: losing the fact that a file was truncated is worse than the
    truncation. Reported by the WAV's own name, matching R5.1's convention
    rather than the marker's name on disk."""
    session_dir = _session(
        tmp_path,
        start=IOS_START,
        terminal={"type": "session_abandoned", "swept_by": "ios.launch.sweep"},
        audio={"audio.wav": b"\x00" * 4096},
        incomplete=("audio.wav",),
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert report.incomplete_files == ("audio.wav",)
    assert report.eligible, "incomplete is ingested as incomplete, not refused"
    assert (session_dir / "audio.wav.incomplete").exists()


# --------------------------------------------------------------------------
# Transcript damage
# --------------------------------------------------------------------------


def test_a_torn_trailing_line_is_warned_about_not_refused(tmp_path: Path) -> None:
    """A partial final append is the ordinary shape of a crash mid-write.

    The events that did parse remain true, so the session is still readable.
    Dies to a mutant that raises on the first JSONDecodeError, which discards a
    whole recording to protect a byte.
    """
    session_dir = _session(
        tmp_path,
        start=IOS_START,
        terminal=METRICS,
        audio={"audio.wav": b"\x00" * 4096},
        extra_lines=('{"type":"transcript","text":"half a li',),
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert report.eligible
    assert "malformed_transcript_lines" in _codes(report.warnings)
    assert report.session_id == "2026-08-21_15-04-05"


def test_a_transcript_with_no_session_start_is_refused(tmp_path: Path) -> None:
    """Without `session_start` there is no declaration to check anything
    against, and R2 forbids inferring one."""
    session_dir = _session(
        tmp_path, terminal=METRICS, audio={"audio.wav": b"\x00" * 4096}
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert not report.eligible
    assert "no_session_start" in _codes(report.errors)


def test_findings_carry_no_transcript_text(tmp_path: Path) -> None:
    """R8's rule for producer diagnostics, held to on the receiver side too."""
    secret = "the merger closes on Tuesday"
    session_dir = _session(
        tmp_path,
        start=IOS_START,
        extra_lines=(json.dumps({"type": "transcript", "text": secret}),),
        audio={"audio.wav": b"\x00" * 4096},
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert not report.eligible  # no terminal record
    assert all(secret not in f.detail for f in report.findings)


def test_severity_split_matches_eligibility(tmp_path: Path) -> None:
    """`eligible` is derived from severity, so a finding cannot be surfaced as
    a warning while quietly blocking ingestion."""
    session_dir = _session(
        tmp_path,
        start=LEGACY_START,
        terminal=METRICS,
        audio={"audio.wav": b"\x00" * 4096, "audio_sys.wav": b"\x00" * 8192},
        name="2026-05-02_09-00-00",
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert report.warnings and not report.errors
    assert report.eligible
    assert all(f.severity == SEVERITY_WARNING for f in report.warnings)
    assert all(f.severity == SEVERITY_ERROR for f in report.errors)


# --------------------------------------------------------------------------
# R7, the stronger form: a write that is *attempted* and refused
# --------------------------------------------------------------------------


def test_inspection_of_a_read_only_directory_returns_a_normal_report(
    tmp_path: Path,
) -> None:
    """A stronger R7 proof than hashing, because it fails on an *attempted*
    write rather than only on a successful one.

    Hashing before and after catches a repair that lands. It says nothing
    about a directory the receiver cannot write to — a transferred session on
    a read-only volume, or one whose mode was tightened on arrival — where a
    hidden write surfaces as an exception instead of a mutation, and the
    session becomes uninspectable rather than merely mis-inspected. Dies to
    the same unlink mutant as the hash test, but with `PermissionError` rather
    than a hash mismatch, so the two fail for genuinely different reasons.
    """
    session_dir = _session(
        tmp_path,
        start=IOS_START,
        terminal={"type": "session_abandoned", "swept_by": "ios.launch.sweep"},
        audio={"audio.wav": b"\x00" * 4096},
        incomplete=("audio.wav",),
    )
    for child in session_dir.iterdir():
        child.chmod(0o400)
    session_dir.chmod(0o500)
    try:
        report = inspect_session(session_dir, recordings_dir=tmp_path)

        assert report.eligible
        assert report.measured_bytes == {"audio.wav": 4096}
        assert report.incomplete_files == ("audio.wav",)
    finally:
        # Restored so tmp_path teardown can remove the tree; the assertions
        # above have already run against the read-only state.
        session_dir.chmod(0o700)
        for child in session_dir.iterdir():
            child.chmod(0o600)


# --------------------------------------------------------------------------
# A transfer in progress is the ordinary case, not an exotic one
# --------------------------------------------------------------------------


def test_a_declared_source_that_vanishes_mid_inspection_is_a_finding_not_a_crash(
    tmp_path: Path,
) -> None:
    """The receiver inspects a directory that arrived over a transfer.

    A file disappearing between two syscalls is ordinary there. This is the
    race itself, not an approximation of it: the first `stat` succeeds and
    every later one raises, so code that takes one measurement sees a live
    file and code that checks-then-measures sees it vanish in the gap.

    An earlier version of this test patched `Path.stat` to raise
    unconditionally, and it survived its mutant — `is_file()` calls `stat()`
    too, so the two-step degraded to the same finding by a different route and
    the test never exercised the window it was named for. Dies to a mutant
    restoring `is_file()` followed by a bare `wav.stat().st_size`, which was
    the shipped shape in f403396: it raises `FileNotFoundError` out of a module
    where every other failure is a `Finding`.
    """
    session_dir = _session(
        tmp_path, start=IOS_START, terminal=METRICS, audio={"audio.wav": b"\x00" * 4096}
    )
    real_stat = Path.stat
    seen = 0

    def _vanishing_after_first_look(
        self: Path, *a: object, **kw: object
    ) -> os.stat_result:
        nonlocal seen
        if self.name == "audio.wav":
            seen += 1
            if seen > 1:
                raise FileNotFoundError(2, "No such file or directory")
        return real_stat(self, *a, **kw)  # type: ignore[arg-type]

    with patch.object(Path, "stat", _vanishing_after_first_look):
        report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert seen == 1, "the file was measured more than once, reopening the race"
    assert report.eligible
    assert report.measured_bytes == {"audio.wav": 4096}


def test_an_unreadable_source_is_distinguished_from_an_absent_one(
    tmp_path: Path,
) -> None:
    """Absent and unreadable call for opposite responses.

    An absent declared source is the producer violating its own contract; an
    unreadable one is a problem on this machine, and reporting it as a
    mismatch would send the operator to look at the wrong device. Dies to a
    mutant that folds any `OSError` into `source_set_mismatch`.
    """
    session_dir = _session(
        tmp_path, start=IOS_START, terminal=METRICS, audio={"audio.wav": b"\x00" * 4096}
    )
    real_stat = Path.stat

    def _refusing(self: Path, *a: object, **kw: object) -> os.stat_result:
        if self.name == "audio.wav":
            raise PermissionError(13, "Permission denied")
        return real_stat(self, *a, **kw)  # type: ignore[arg-type]

    with patch.object(Path, "stat", _refusing):
        report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert not report.eligible
    assert "source_unreadable" in _codes(report.errors)
    assert "source_set_mismatch" not in _codes(report.errors)


def test_a_directory_where_a_wav_should_be_is_not_measured_as_audio(
    tmp_path: Path,
) -> None:
    """`st_size` on a directory returns a number that is not a byte count of a
    recording. Dies to a mutant that drops the `S_ISREG` check, which would
    report the session as complete with a plausible-looking size."""
    session_dir = _session(tmp_path, start=IOS_START, terminal=METRICS)
    (session_dir / "audio.wav").mkdir()

    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert not report.eligible
    assert "source_unreadable" in _codes(report.errors)
    assert "audio.wav" not in report.measured_bytes


# --------------------------------------------------------------------------
# "Could not read it" and "it is not there" are different states
# --------------------------------------------------------------------------


def test_a_torn_multibyte_character_costs_one_line_not_the_transcript(
    tmp_path: Path,
) -> None:
    """A crash mid-write can tear an append inside a multi-byte character.

    `read_text()` fails on invalid UTF-8 anywhere in the file, so this shape
    made an entire transcript unreadable — and `UnicodeDecodeError` is a
    `ValueError`, not an `OSError`, so it escaped the module's own error
    handling rather than becoming a finding. Dies to a mutant restoring
    `path.read_text(encoding="utf-8")`, which raises out of `inspect_session`.

    Found by agent-ios reporting the same shape in the iOS sweep, where the
    consequence was worse: unreadable resolved to "no terminal record", and
    that is the branch that appends one.
    """
    session_dir = _session(tmp_path, audio={"audio.wav": b"\x00" * 4096})
    (session_dir / "transcript.jsonl").write_bytes(
        json.dumps(IOS_START).encode()
        + b"\n"
        + json.dumps(METRICS).encode()
        + b"\n"
        + b'{"type":"transcript","text":"caf\xc3'
    )

    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert report.eligible
    assert report.terminal_kind == "session_metrics"
    assert report.measured_bytes == {"audio.wav": 4096}
    assert "malformed_transcript_lines" in _codes(report.warnings)


@pytest.mark.skipif(
    os.geteuid() == 0,
    reason="root reads through mode 0o000, so the unreadable state cannot be staged",
)
def test_an_unreadable_transcript_is_not_reported_as_an_absent_one(
    tmp_path: Path,
) -> None:
    """The two states call for opposite responses from a caller.

    `no_transcript` is a start that failed and never becomes ingestible, so
    retrying it is retrying forever. `transcript_unreadable` may well succeed
    after a remount or a mode change, so abandoning it discards a recording
    that was never damaged. Dies to a mutant that returns `no_transcript` from
    the read-failure branch, which was the shipped shape in f403396.
    """
    session_dir = _session(
        tmp_path, start=IOS_START, terminal=METRICS, audio={"audio.wav": b"\x00" * 4096}
    )
    transcript = session_dir / "transcript.jsonl"
    transcript.chmod(0o000)
    try:
        report = inspect_session(session_dir, recordings_dir=tmp_path)
    finally:
        transcript.chmod(0o600)

    assert not report.eligible
    assert "transcript_unreadable" in _codes(report.errors)
    assert "no_transcript" not in _codes(report.errors), (
        "an unreadable transcript is not an absent one"
    )


def test_an_absent_transcript_keeps_its_own_permanent_code(tmp_path: Path) -> None:
    """The other half of the split: this one really never becomes ingestible."""
    report = inspect_session(
        _session(tmp_path, marker={"pid": 999_999}), recordings_dir=tmp_path
    )

    assert _codes(report.errors) == ["no_transcript"]


# --------------------------------------------------------------------------
# P7 — the receiver stages outside the recordings root
# --------------------------------------------------------------------------


def test_a_staged_directory_resolves_device_identity_from_the_root_not_its_parent(
    tmp_path: Path,
) -> None:
    """P7 stages a transfer outside the recordings root and promotes by rename.

    `active_marker_liveness()` defaults `recordings_dir` to
    `session_dir.parent`, which is a proxy for the device that holds only
    while a session sits in its home directory — and a staged one never does.
    Inheriting that default would resolve this Mac's identity from the staging
    area, find no `.device_id` there, and call its own marker foreign.

    Here the marker names *this* Mac, so the honest reading is "the marker
    names this device". Dies to a mutant that passes `session_dir.parent`
    instead of the root: the wording flips to "not evaluable", which is the
    identity bug in its visible form. `inspect_session` requires
    `recordings_dir` for exactly this reason, so the mutant has to be written
    deliberately rather than reached by omitting an argument.
    """
    recordings_root = tmp_path / "recordings"
    recordings_root.mkdir()
    (recordings_root / ".device_id").write_text("this-mac-0001")
    staging = tmp_path / "staging"
    staging.mkdir()

    session_dir = _session(
        staging,
        start=IOS_START,
        terminal=METRICS,
        audio={"audio.wav": b"\x00" * 4096},
        marker={
            "pid": os.getpid(),
            "session_id": "x",
            "phase": "recording",
            "owner_device": {"kind": "mac", "id": "this-mac-0001"},
        },
    )
    report = inspect_session(session_dir, recordings_dir=recordings_root)

    marker_finding = next(f for f in report.errors if f.code == "active_marker_present")
    assert "names this device" in marker_finding.detail
    assert "not evaluable" not in marker_finding.detail


def test_staging_outside_the_root_does_not_otherwise_change_the_verdict(
    tmp_path: Path,
) -> None:
    """A staged session and a promoted one are the same session.

    Nothing in the report may depend on where the directory currently sits;
    P7's promotion is a rename, and a rename must not be able to change what
    inspection concluded.
    """
    recordings_root = tmp_path / "recordings"
    recordings_root.mkdir()
    staging = tmp_path / "staging"
    staging.mkdir()

    def build(parent: Path) -> Path:
        return _session(
            parent,
            start=IOS_START,
            terminal={"type": "session_abandoned", "swept_by": "ios.launch.sweep"},
            audio={"audio.wav": b"\x00" * 4096},
            incomplete=("audio.wav",),
        )

    staged = inspect_session(build(staging), recordings_dir=recordings_root)
    promoted = inspect_session(build(recordings_root), recordings_dir=recordings_root)

    assert staged.eligible == promoted.eligible
    assert staged.measured_bytes == promoted.measured_bytes
    assert staged.incomplete_files == promoted.incomplete_files
    assert _codes(staged.findings) == _codes(promoted.findings)


# --------------------------------------------------------------------------
# R2 as amended in 9132c03 — a defaulted source set is a presumption
# --------------------------------------------------------------------------


def test_a_legacy_no_sys_audio_session_is_ingested_rather_than_errored(
    tmp_path: Path,
) -> None:
    """The 17-session case, and the reason the amendment exists.

    A `--no-sys-audio` run leaves a legacy `session_start` and no
    `audio_sys.wav`. Under the strict reading, R2's default supplied `far` and
    the mismatch rule then failed the session — the reader inferring that the
    session had far audio and treating its own inference as evidence of a
    fault. Measured on this machine: all 175 local sessions with a transcript
    are legacy and 17 have no far audio, so the strict reading turns ~10% of a
    correct corpus into hard errors. Dies to a mutant that validates a
    defaulted set the way it validates a declared one.
    """
    session_dir = _session(
        tmp_path,
        start=LEGACY_START,
        terminal=METRICS,
        audio={"audio.wav": b"\x00" * 4096},
        name="2026-05-02_09-00-00",
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert report.eligible
    assert "source_set_mismatch" not in _codes(report.findings)
    # Observed, not defaulted: the default decided what to look for, disk
    # decided what the session had.
    assert report.sources == ("near",)
    assert report.sources_defaulted is True
    assert "legacy_producer_default" in _codes(report.warnings)


def test_a_declared_session_is_still_validated_against_disk(tmp_path: Path) -> None:
    """The amendment is not a softening — it scopes the rule to declarations.

    Same directory shape as the test above, differing only in that
    `session_start` says `["near","far"]` out loud. Dies to a mutant that
    skips the mismatch check unconditionally rather than only when defaulted,
    which is the over-correction this pair exists to catch.
    """
    session_dir = _session(
        tmp_path,
        start=dict(IOS_START, sources=["near", "far"]),
        terminal=METRICS,
        audio={"audio.wav": b"\x00" * 4096},
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert not report.eligible
    assert "source_set_mismatch" in _codes(report.errors)


def test_a_legacy_session_with_neither_file_observes_an_empty_source_set(
    tmp_path: Path,
) -> None:
    """Honest rather than tidy: nothing on disk means nothing observed.

    Reporting `("near","far")` here would be the report asserting a source set
    no evidence supports, which is the same inference the amendment removes.
    """
    session_dir = _session(
        tmp_path, start=LEGACY_START, terminal=METRICS, name="2026-05-02_09-00-00"
    )
    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert report.sources == ()
    assert report.measured_bytes == {}
    assert report.eligible


def test_an_unreadable_file_is_reported_even_under_a_defaulted_set(
    tmp_path: Path,
) -> None:
    """Unreadability is a problem on this machine and says nothing about what
    the producer declared, so the presumption exemption does not reach it.
    Dies to a mutant that skips every finding when `defaulted`."""
    session_dir = _session(
        tmp_path,
        start=LEGACY_START,
        terminal=METRICS,
        audio={"audio.wav": b"\x00" * 4096},
        name="2026-05-02_09-00-00",
    )
    (session_dir / "audio_sys.wav").mkdir()

    report = inspect_session(session_dir, recordings_dir=tmp_path)

    assert not report.eligible
    assert "source_unreadable" in _codes(report.errors)
    assert "source_set_mismatch" not in _codes(report.errors)
