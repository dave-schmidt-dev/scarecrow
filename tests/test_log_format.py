"""The shared log line format, the Slow-warning limiter and bridge INFO capture."""

from __future__ import annotations

import logging
import logging.handlers
import os
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scarecrow import log_format
from scarecrow.native_bridge import logging_setup

#: Byte-for-byte the shape of ScarecrowLogRecord.line in ScarecrowLog.swift.
SWIFT_LINE = "2026-10-18T17:31:02.123Z WARN  [bridge] phase=heartbeat error=x"


def _record(msg: str, *args, level: int = logging.WARNING, name: str = "scarecrow.x"):
    record = logging.LogRecord(name, level, __file__, 1, msg, args, None)
    record.created = datetime(2026, 10, 18, 17, 31, 2, 123456, tzinfo=UTC).timestamp()
    return record


@pytest.fixture
def restore_logging():
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    levels = {
        name: logging.getLogger(name).level for name in logging_setup.INFO_LOGGERS
    }
    yield
    for handler in root.handlers:
        if handler not in handlers:
            handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)
    for name, value in levels.items():
        logging.getLogger(name).setLevel(value)


def test_formatter_writes_utc_millisecond_stamp_role_pid_and_swift_level_token():
    line = log_format.UtcIsoFormatter("worker").format(_record("hello %s", "there"))
    assert line == (
        f"2026-10-18T17:31:02.123Z WARN  [worker:{os.getpid()}] scarecrow.x hello there"
    )


def test_formatter_keeps_the_traceback_on_following_lines():
    try:
        raise ValueError("boom")
    except ValueError:
        record = logging.LogRecord(
            "scarecrow.x",
            logging.ERROR,
            __file__,
            1,
            "failed",
            (),
            __import__("sys").exc_info(),
        )
    lines = log_format.UtcIsoFormatter("supervisor").format(record).splitlines()
    assert re.match(r"^\S+Z ERROR \[supervisor:\d+\] scarecrow\.x failed$", lines[0])
    assert lines[-1] == "ValueError: boom"


def test_parse_reads_python_swift_and_legacy_lines_into_utc():
    python = log_format.parse_line(
        "2026-10-18T17:31:02.123Z INFO  [worker:42] scarecrow.native_bridge ready now\n"
    )
    assert python == log_format.LogLine(
        datetime(2026, 10, 18, 17, 31, 2, 123000, tzinfo=UTC),
        "INFO",
        "worker:42",
        "scarecrow.native_bridge",
        "ready now",
    )
    swift = log_format.parse_line(SWIFT_LINE)
    assert swift is not None
    assert (swift.origin, swift.logger, swift.message) == (
        "bridge",
        None,
        "phase=heartbeat error=x",
    )
    legacy = log_format.parse_line(
        "2026-10-12 08:59:50,000 scarecrow.batch_jobs.core WARNING Slow thing"
    )
    assert legacy is not None
    assert legacy.stamp == datetime(2026, 10, 12, 8, 59, 50).astimezone(UTC)
    assert (legacy.level, legacy.logger, legacy.message) == (
        "WARN",
        "scarecrow.batch_jobs.core",
        "Slow thing",
    )
    assert log_format.parse_line("Traceback (most recent call last):") is None


def test_python_and_swift_stamps_round_trip_through_one_parser():
    line = log_format.UtcIsoFormatter("worker").format(_record("x"))
    parsed = log_format.parse_line(line)
    assert parsed is not None
    assert parsed.stamp == log_format.parse_line(SWIFT_LINE).stamp


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_limiter_passes_one_slow_warning_per_template_per_window_and_counts_the_rest():
    clock = _Clock()
    limiter = log_format.SlowWarningLimiter(window_seconds=60.0, clock=clock)
    template = "Slow capture buffering before STT submit: source=%s"
    first = limiter.filter(_record(template, "mic"))
    assert isinstance(first, logging.LogRecord)
    assert first.getMessage() == (
        "Slow capture buffering before STT submit: source=mic [sampled suppressed=0]"
    )
    assert limiter.filter(_record(template, "sys")) is False
    assert limiter.filter(_record(template, "mic")) is False
    # A different Slow template has its own window.
    other = limiter.filter(_record("Slow STT inference: duration=%.3fs", 2.0))
    assert isinstance(other, logging.LogRecord)
    # Other warnings and non-warning Slow lines are never held.
    assert limiter.filter(_record("AEC failed")) is True
    assert limiter.filter(_record(template, "mic", level=logging.ERROR)) is True

    clock.now = 61.0
    original = _record(template, "mic")
    released = limiter.filter(original)
    assert isinstance(released, logging.LogRecord)
    assert released.getMessage() == (
        "Slow capture buffering before STT submit: source=mic [sampled suppressed=2]"
    )
    assert (
        original.getMessage() == "Slow capture buffering before STT submit: source=mic"
    )


def test_limiter_mark_survives_percent_signs_and_mapping_args():
    limiter = log_format.SlowWarningLimiter(window_seconds=60.0, clock=_Clock())
    literal = limiter.filter(_record("Slow disk at 100%"))
    assert literal.getMessage() == "Slow disk at 100% [sampled suppressed=0]"
    mapped = _record("Slow %(what)s", {"what": "drain"})
    released = limiter.filter(mapped)
    assert released.getMessage() == "Slow drain [sampled suppressed=0]"


def test_bridge_log_records_bridge_info_in_the_shared_format(
    tmp_path, monkeypatch, restore_logging
):
    path = tmp_path / "scarecrow-bridge.log"
    monkeypatch.setattr(logging_setup, "_bridge_log_path", lambda *, worker: path)
    assert logging_setup._configure_bridge_logging(worker=True, debug=False) == path

    logging.getLogger("scarecrow.native_bridge.server").info("bridge info marker")
    logging.getLogger("scarecrow.native_runtime").info("runtime info marker")
    logging.getLogger("scarecrow.transcriber").info("other info marker")
    for _ in range(3):
        logging.getLogger("scarecrow.batch_jobs.core").warning("Slow capture: x=%s", 1)
    for handler in logging.getLogger().handlers:
        handler.flush()

    lines = path.read_text().splitlines()
    assert "other info marker" not in "\n".join(lines), "INFO stays scoped"
    assert logging.getLogger().level == logging.WARNING
    parsed = [log_format.parse_line(line) for line in lines]
    assert all(entry is not None for entry in parsed)
    messages = [entry.message for entry in parsed]
    assert messages == [
        "bridge info marker",
        "runtime info marker",
        "Slow capture: x=1 [sampled suppressed=0]",
    ]
    assert {entry.origin for entry in parsed} == {f"worker:{os.getpid()}"}


def test_debug_bridge_log_resets_the_info_floor(tmp_path, monkeypatch, restore_logging):
    path = tmp_path / "scarecrow-bridge-supervisor.log"
    monkeypatch.setattr(logging_setup, "_bridge_log_path", lambda *, worker: path)
    logging_setup._configure_bridge_logging(worker=False, debug=False)
    logging_setup._configure_bridge_logging(worker=False, debug=True)

    logging.getLogger("scarecrow.native_bridge").debug("debug marker")
    for handler in logging.getLogger().handlers:
        handler.flush()
    parsed = log_format.parse_line(path.read_text().splitlines()[-1])
    assert parsed is not None
    assert (parsed.level, parsed.message) == ("DEBUG", "debug marker")
    assert parsed.origin.startswith("supervisor:")


def test_debug_bridge_log_keeps_every_slow_warning_unmarked(
    tmp_path, monkeypatch, restore_logging
):
    path = tmp_path / "scarecrow-bridge.log"
    monkeypatch.setattr(logging_setup, "_bridge_log_path", lambda *, worker: path)
    logging_setup._configure_bridge_logging(worker=True, debug=True)
    core = logging.getLogger("scarecrow.batch_jobs.core")
    for index in range(3):
        core.warning("Slow capture: x=%s", index)
    for handler in logging.getLogger().handlers:
        handler.flush()
    lines = path.read_text().splitlines()
    messages = [log_format.parse_line(line).message for line in lines]
    assert messages == ["Slow capture: x=0", "Slow capture: x=1", "Slow capture: x=2"]


def test_capture_quality_analyzer_reports_sampled_slow_warnings():
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    from analyze_capture_quality import Session, log_counts

    stamp = datetime(2026, 10, 18, 9, 0)
    prefix = "Slow capture buffering before STT submit: source=mic capture_to_submit="
    records = [
        (stamp, prefix + "1.0 [sampled suppressed=0]"),
        (stamp, prefix + "2.0 [sampled suppressed=4]"),
    ]
    counts = log_counts(records, Session(entries=[], start=None, end=None))
    assert counts["slow_capture_sampling"] == {"sampled_lines": 2, "suppressed": 4}
    assert counts["slow_capture_timings"]["capture_to_submit"] == (2, 1.5, 2.0)
    assert log_format.split_sampled("Slow x") == ("Slow x", None)


def test_capture_quality_analyzer_reads_the_current_format_in_local_time(tmp_path):
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    from analyze_capture_quality import read_log_lines

    path = tmp_path / "scarecrow-bridge.log"
    path.write_text(
        "2026-10-18T17:31:02.123Z WARN  [worker:7] scarecrow.batch_jobs.core "
        "Slow capture buffering before STT submit: source=mic\n"
    )
    [(stamp, message)] = read_log_lines([path])
    assert message == "Slow capture buffering before STT submit: source=mic"
    expected = datetime(2026, 10, 18, 17, 31, 2, 123000, tzinfo=UTC).astimezone()
    assert stamp == expected.replace(tzinfo=None)
