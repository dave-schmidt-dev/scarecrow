"""Synthetic tests for immutable per-session meeting-type policy."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scarecrow.capture_executor.monitoring import MonitoringMixin
from scarecrow.meeting_types import (
    meeting_type_from_events,
    normalize_meeting_type,
    summary_policy,
)
from scarecrow.native_runtime import CommandName, RuntimeCommand
from scarecrow.session import Session


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "general"),
        ("general", "general"),
        (" CLASS ", "class"),
        ("work", "work"),
        ("unknown", "general"),
        (17, "general"),
    ],
)
def test_meeting_type_normalization_defaults_unknown_values_to_general(
    value: object | None, expected: str
) -> None:
    assert normalize_meeting_type(value) == expected


@pytest.mark.parametrize("value", ["unknown", "", 17, False])
def test_strict_meeting_type_normalization_rejects_invalid_values(
    value: object,
) -> None:
    with pytest.raises(ValueError, match="meeting_type"):
        normalize_meeting_type(value, strict=True)


def test_meeting_type_is_read_from_the_first_session_start() -> None:
    events = [
        {"type": "session_start", "meeting_type": "work"},
        {"type": "session_start", "meeting_type": "class"},
    ]
    assert meeting_type_from_events(events) == "work"
    assert meeting_type_from_events([{"type": "session_start"}]) == "general"
    assert meeting_type_from_events([]) == "general"


def test_summary_policy_has_explicit_type_priorities() -> None:
    assert summary_policy("general") == ""
    assert summary_policy(None) == ""

    class_policy = summary_policy("class")
    for term in ("tests", "homework", "terms and definitions", "study material"):
        assert term in class_policy
    assert "do not invent" in class_policy

    work_policy = summary_policy("work")
    for term in ("decisions", "tasks", "owners", "deadlines", "coordination"):
        assert term in work_policy
    assert "do not invent" in work_policy


def test_session_start_persists_only_non_general_types_and_binds_raw_source(
    tmp_path: Path,
) -> None:
    general = Session(base_dir=tmp_path / "general", name="general")
    general_event = json.loads(general.transcript_path.read_text().splitlines()[0])
    assert "meeting_type" not in general_event
    general.finalize()

    typed = Session(
        base_dir=tmp_path / "class",
        name="class",
        meeting_type="class",
    )
    raw_start = typed.transcript_path.read_bytes().splitlines(keepends=True)[0]
    event = json.loads(raw_start)
    assert event["type"] == "session_start"
    assert event["meeting_type"] == "class"

    without_type = {key: value for key, value in event.items() if key != "meeting_type"}
    legacy_start = (json.dumps(without_type) + "\n").encode("utf-8")
    assert hashlib.sha256(raw_start).digest() != hashlib.sha256(legacy_start).digest()
    typed.finalize()


def test_invalid_session_type_fails_before_recording_directory_creation(
    tmp_path: Path,
) -> None:
    recording_root = tmp_path / "must-not-be-created"
    with pytest.raises(ValueError, match="meeting_type"):
        Session(base_dir=recording_root, meeting_type="seminar")
    assert not recording_root.exists()


def test_runtime_start_rejects_invalid_meeting_type() -> None:
    with pytest.raises(ValueError, match="meeting_type"):
        RuntimeCommand.from_message(
            {"command": "start", "payload": {"meeting_type": "seminar"}}
        )
    with pytest.raises(ValueError, match="meeting_type"):
        RuntimeCommand(
            CommandName.START,
            payload={"meeting_type": None},
        )


def test_session_factory_receives_type_only_for_non_general_captures() -> None:
    def legacy_factory(*, base_dir, cfg, name):
        return {"base_dir": base_dir, "cfg": cfg, "name": name}

    owner = SimpleNamespace(
        _session_factory=legacy_factory,
        _default_cfg=lambda: object(),
    )
    MonitoringMixin._make_session(owner, {"name": "legacy"})
    MonitoringMixin._make_session(owner, {"meeting_type": "general"})

    received: dict[str, object] = {}

    def typed_factory(**kwargs):
        received.update(kwargs)
        return object()

    owner._session_factory = typed_factory
    MonitoringMixin._make_session(owner, {"meeting_type": "class"})
    assert received["meeting_type"] == "class"


def test_invalid_runtime_type_fails_before_session_factory_or_config() -> None:
    called = False

    def factory(**_kwargs):
        nonlocal called
        called = True

    owner = SimpleNamespace(
        _session_factory=factory,
        _default_cfg=lambda: pytest.fail("config loaded before type validation"),
    )
    with pytest.raises(ValueError, match="meeting_type"):
        MonitoringMixin._make_session(owner, {"meeting_type": "seminar"})
    assert not called


def test_meeting_type_from_events_latest_valid_event_wins() -> None:
    events: list[object] = [
        {"type": "session_start", "meeting_type": "general"},
        {"type": "note", "text": "a note"},
        {"type": "meeting_type", "meeting_type": "class"},
        {"type": "transcript", "text": "hello"},
        {"type": "meeting_type", "meeting_type": "work"},
    ]
    assert meeting_type_from_events(events) == "work"

    # Invalid meeting_type events are ignored; last valid still wins
    events.append({"type": "meeting_type", "meeting_type": "bogus"})
    events.append({"type": "meeting_type", "meeting_type": None})
    events.append({"type": "meeting_type", "meeting_type": 42})
    assert meeting_type_from_events(events) == "work"

    # Can change back to general
    events.append({"type": "meeting_type", "meeting_type": "general"})
    assert meeting_type_from_events(events) == "general"


def test_runtime_meeting_type_command_validation() -> None:
    cmd = RuntimeCommand.from_message(
        {"command": "meeting_type", "payload": {"meeting_type": "work"}}
    )
    assert cmd.name is CommandName.MEETING_TYPE
    assert cmd.payload["meeting_type"] == "work"

    cmd_class = RuntimeCommand.from_message(
        {"command": "meeting_type", "payload": {"meeting_type": "class"}}
    )
    assert cmd_class.payload["meeting_type"] == "class"

    with pytest.raises(ValueError, match="meeting_type"):
        RuntimeCommand.from_message(
            {"command": "meeting_type", "payload": {"meeting_type": "invalid"}}
        )

    with pytest.raises(ValueError, match="meeting_type"):
        RuntimeCommand.from_message({"command": "meeting_type", "payload": {}})

    with pytest.raises(ValueError, match="meeting_type"):
        RuntimeCommand.from_message(
            {"command": "meeting_type", "payload": {"meeting_type": 123}}
        )
