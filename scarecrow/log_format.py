"""One log line format shared by the Mac app, the bridge worker and its supervisor.

Every line starts with a UTC ISO-8601 stamp with milliseconds and a ``Z``,
then a five-character level token, then a bracketed origin:

    2026-10-18T17:31:02.123Z WARN  [worker:4242] scarecrow.native_bridge message
    2026-10-18T17:31:02.456Z INFO  [bridge] message            (Mac app)

The stamp and level tokens match ``ScarecrowLogRecord.line`` in
``native/ScarecrowShared/ScarecrowLog.swift`` byte for byte, so one parser
merges all three files. :func:`parse_line` also reads the older bridge format
(``2026-10-12 08:59:50,000 name LEVEL message``, local time with no zone) so
archived logs stay readable; those stamps are converted to UTC.

Stdlib only: the analysis scripts import this without the runtime stack.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime

#: Python level name -> the Swift token. Swift has no CRITICAL; FATAL keeps
#: the five-character column.
_LEVEL_TOKENS = {
    "DEBUG": "DEBUG",
    "INFO": "INFO",
    "NOTICE": "NOTE",
    "WARNING": "WARN",
    "WARN": "WARN",
    "ERROR": "ERROR",
    "CRITICAL": "FATAL",
    "FATAL": "FATAL",
    "NOTE": "NOTE",
}

#: Severity order of the normalized tokens, for ``--level`` style filters.
LEVEL_ORDER = ("DEBUG", "INFO", "NOTE", "WARN", "ERROR", "FATAL")

_CURRENT = re.compile(
    r"^(?P<stamp>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z) "
    r"(?P<level>DEBUG|INFO|NOTE|WARN|ERROR|FATAL) +"
    r"\[(?P<origin>[^\]]+)\] (?P<rest>.*)$"
)
_LEGACY = re.compile(
    r"^(?P<stamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) "
    r"(?P<logger>\S+) (?P<level>[A-Z]+) (?P<rest>.*)$"
)
#: A Python process origin carries its pid; a Swift category never does.
_PROCESS_ORIGIN = re.compile(r"^[a-z-]+:\d+$")
_SAMPLED = re.compile(r" \[sampled suppressed=(\d+)\]$")


def level_token(levelname: str) -> str:
    """The normalized level token for a Python or Swift level name."""
    return _LEVEL_TOKENS.get(levelname.strip().upper(), levelname.strip().upper())


def format_stamp(created: float) -> str:
    """``created`` (epoch seconds) as ``YYYY-MM-DDTHH:MM:SS.mmmZ`` in UTC."""
    moment = datetime.fromtimestamp(created, UTC)
    return moment.strftime("%Y-%m-%dT%H:%M:%S") + f".{moment.microsecond // 1000:03d}Z"


def parse_stamp(raw: str) -> datetime | None:
    """A current or legacy stamp as an aware UTC datetime, or None."""
    try:
        if raw.endswith("Z"):
            return datetime.strptime(raw, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        # Legacy stamps are local wall time with no zone.
        return datetime.strptime(raw, "%Y-%m-%d %H:%M:%S,%f").astimezone(UTC)
    except ValueError:
        return None


class UtcIsoFormatter(logging.Formatter):
    """The shared line format, tagged with the writing process's role and pid."""

    def __init__(self, role: str) -> None:
        super().__init__()
        self._role = role

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            message = f"{message}\n{record.exc_text}"
        if record.stack_info:
            message = f"{message}\n{self.formatStack(record.stack_info)}"
        return (
            f"{format_stamp(record.created)} {level_token(record.levelname):<5} "
            f"[{self._role}:{record.process}] {record.name} {message}"
        )


@dataclass(frozen=True)
class LogLine:
    """One parsed line. ``logger`` is None for Mac app lines."""

    stamp: datetime
    level: str
    origin: str
    logger: str | None
    message: str


def parse_line(line: str) -> LogLine | None:
    """Parse one line in the current or legacy format; None for continuations."""
    text = line.rstrip("\n")
    match = _CURRENT.match(text)
    if match is not None:
        stamp = parse_stamp(match["stamp"])
        if stamp is None:
            return None
        origin, rest = match["origin"], match["rest"]
        logger: str | None = None
        if _PROCESS_ORIGIN.match(origin):
            logger, _, rest = rest.partition(" ")
        return LogLine(stamp, match["level"], origin, logger, rest)
    match = _LEGACY.match(text)
    if match is not None:
        stamp = parse_stamp(match["stamp"])
        if stamp is None:
            return None
        return LogLine(
            stamp, level_token(match["level"]), "legacy", match["logger"], match["rest"]
        )
    return None


class SlowWarningLimiter(logging.Filter):
    """Let one WARNING per ``Slow …`` message template through per window.

    About two thirds of WARNING lines in a long session were ``Slow …`` timing
    notes, and they rotated real evidence out of a 1 MiB file. This filter
    sits on the non-debug bridge file handler only, so records themselves
    (and caplog assertions on them) are unchanged. Every line it lets through
    ends ``[sampled suppressed=N]``, N being how many were held back before
    it, so an analyzer can tell a sampled count from a complete one.
    """

    def __init__(self, window_seconds: float = 60.0, clock=time.monotonic) -> None:
        super().__init__()
        self._window = window_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._last: dict[str, float] = {}
        self._suppressed: dict[str, int] = {}

    def filter(self, record: logging.LogRecord) -> bool:
        template = record.msg if isinstance(record.msg, str) else ""
        if record.levelno != logging.WARNING or not template.startswith("Slow "):
            return True
        now = self._clock()
        with self._lock:
            last = self._last.get(template)
            if last is not None and now - last < self._window:
                self._suppressed[template] = self._suppressed.get(template, 0) + 1
                return False
            self._last[template] = now
            held = self._suppressed.pop(template, 0)
        try:
            message = record.getMessage()
        except (TypeError, ValueError):
            return True  # Leave a malformed record to logging's own error path.
        # A copy, so other handlers see the record as it was emitted. Formatted
        # here, so a literal "%" or mapping args cannot break the mark.
        record = logging.makeLogRecord(record.__dict__)
        record.msg = f"{message} [sampled suppressed={held}]"
        record.args = None
        return record  # type: ignore[return-value]


def split_sampled(message: str) -> tuple[str, int | None]:
    """A message without its limiter mark, and the suppressed count it carried.

    The count is None for a line the limiter never touched: debug logs, other
    levels, and lines written before the mark existed.
    """
    match = _SAMPLED.search(message)
    if match is None:
        return message, None
    return message[: match.start()], int(match.group(1))
