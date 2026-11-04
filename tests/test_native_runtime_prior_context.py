"""Runtime command contract for prior-context links and suggestions."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import psutil

from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.native_runtime import prior_context as prior_context_runtime
from scarecrow.prior_context import commands as prior_context_commands
from scarecrow.prior_context.identity import recording_key
from scarecrow.prior_context.store import (
    CONFIRMED,
    DENIED,
    REMOVED,
    Link,
    read_links,
    record_decision,
)
from scarecrow.runtime_protocol import (
    CommandName,
    RuntimeCommand,
    RuntimeErrorCode,
    RuntimeState,
)
from tests._prior_context_support import make_recording


class _Capture:
    def __init__(self, session: Path):
        self.session_id = str(session)

    def annotation_snapshot(self):
        events = [
            json.loads(line)
            for line in (Path(self.session_id) / "transcript.jsonl")
            .read_text()
            .splitlines()
        ]
        notes = [
            {
                "tag": event["tag"],
                "text": event["text"],
                "command": {
                    "NAME": "name",
                    "CONTEXT": "context",
                    "SPEAKERS": "speaker",
                }.get(event["tag"], "note"),
            }
            for event in events
            if event.get("type") == "note"
        ]
        return {"session_id": self.session_id, "annotations": notes, "revision": 1}


def _live_recording(
    root: Path, name: str = "2026-10-20_10-00-00_launch-budget"
) -> Path:
    session = make_recording(
        root,
        name,
        title="Launch budget review",
        context="Vendor quote for the launch budget",
        lines=[("Ana Ruiz", "The launch budget needs a vendor quote before Friday.")],
        finished=False,
    )
    (session / ".active").write_text(
        json.dumps({"pid": os.getpid(), "create_time": psutil.Process().create_time()})
    )
    return session


def _command(action: str, **payload) -> RuntimeCommand:
    return RuntimeCommand(
        CommandName.PRIOR_CONTEXT,
        request_id="prior-context-test",
        payload={"action": action, **payload},
    )


def test_prior_context_is_archive_command_without_new_event():
    from scarecrow.runtime_protocol import ARCHIVE_COMMANDS, EventName

    assert CommandName.PRIOR_CONTEXT.value == "prior_context"
    assert CommandName.PRIOR_CONTEXT in ARCHIVE_COMMANDS
    assert not hasattr(EventName, "PRIOR_CONTEXT")


def test_live_suggest_uses_annotation_snapshot_and_returns_candidates(tmp_path):
    current = _live_recording(tmp_path)
    earlier = make_recording(
        tmp_path,
        "2026-10-10_09-00-00_launch-budget",
        title="Launch budget review",
        context="Vendor quote for the launch budget",
        lines=[("Ana Ruiz", "The launch budget needs a vendor quote before Friday.")],
    )
    runtime = RuntimeCoordinator(capture=_Capture(current), recordings_root=tmp_path)
    runtime._state = RuntimeState.RECORDING
    try:
        response = runtime.dispatch(_command("suggest", limit=1))
        assert response.ok
        assert response.payload["recording_key"] == recording_key(current)
        assert response.payload["complete"] is True
        assert response.payload["suggestions"] == [
            {
                "target_key": recording_key(earlier),
                "title": "Launch budget review",
                "date": "2026-10-10",
                "address": earlier.name,
                "score": 1.0,
                "families": ["participants", "title", "context", "transcript"],
            }
        ]
    finally:
        runtime.shutdown()


def test_live_decision_does_not_read_recording_document(tmp_path, monkeypatch):
    current = _live_recording(tmp_path)
    earlier = make_recording(
        tmp_path,
        "2026-10-10_09-00-00_launch-budget",
        title="Launch budget review",
        context="Vendor quote for the launch budget",
        lines=[("Ana Ruiz", "The launch budget needs a vendor quote before Friday.")],
    )
    runtime = RuntimeCoordinator(capture=_Capture(current), recordings_root=tmp_path)
    runtime._state = RuntimeState.PAUSED
    monkeypatch.setattr(
        runtime.document_store,
        "load_document",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("document read")
        ),
    )
    try:
        response = runtime.dispatch(
            _command(
                "decide",
                expected_recording_key=recording_key(current),
                target_key=recording_key(earlier),
                state=CONFIRMED,
                score=0.9,
                families=["participants", "title"],
            )
        )
        assert response.ok
        assert response.payload["link"]["state"] == CONFIRMED
        assert response.payload["link"]["available"] is True
        assert (
            json.loads((current / "prior_context.json").read_text())["links"][0][
                "state"
            ]
            == CONFIRMED
        )
    finally:
        runtime.shutdown()


def test_explicit_completed_recording_supports_list_and_remove(tmp_path):
    current = make_recording(
        tmp_path,
        "2026-10-20_10-00-00_launch-budget",
        title="Current launch budget",
        context="Vendor quote",
    )
    earlier = make_recording(
        tmp_path,
        "2026-10-10_09-00-00_launch-budget",
        title="Launch budget review",
        context="Vendor quote for the launch budget",
        lines=[("Ana Ruiz", "The launch budget needs a vendor quote before Friday.")],
    )
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        saved = runtime.dispatch(
            _command(
                "decide",
                address=current.name,
                target_key=recording_key(earlier),
                state=DENIED,
            )
        )
        assert saved.ok and saved.payload["link"]["state"] == DENIED
        listed = runtime.dispatch(_command("list", address=current.name))
        assert listed.ok
        assert listed.payload["links"][0]["state"] == DENIED
        assert listed.payload["links"][0]["title"] == "Launch budget review"
        removed = runtime.dispatch(
            _command(
                "remove",
                address=current.name,
                expected_recording_key=recording_key(current),
                target_key=recording_key(earlier),
            )
        )
        assert removed.ok and removed.payload["link"]["state"] == REMOVED
    finally:
        runtime.shutdown()


def test_manual_browse_and_connect_allow_older_unscored_recordings(tmp_path):
    current = _live_recording(tmp_path)
    earlier = make_recording(
        tmp_path,
        "2025-01-10_09-00-00_unrelated-title",
        title="A different archived subject",
        summary="This is eligible for an explicit owner choice.",
    )
    runtime = RuntimeCoordinator(capture=_Capture(current), recordings_root=tmp_path)
    runtime._state = RuntimeState.RECORDING
    try:
        browsed = runtime.dispatch(_command("series_browse", limit=20))
        assert browsed.ok
        assert browsed.payload["complete"] is True
        assert browsed.payload["diagnostics"]["reason"] == "eligible_candidates"
        assert browsed.payload["candidates"] == [
            {
                "target_key": recording_key(earlier),
                "title": "A different archived subject",
                "date": "2025-01-10",
                "address": earlier.name,
                "score": 0.0,
                "families": [],
            }
        ]

        connected = runtime.dispatch(
            _command(
                "decide",
                expected_recording_key=recording_key(current),
                target_key=recording_key(earlier),
                state=CONFIRMED,
            )
        )
        assert connected.ok
        assert connected.payload["link"]["state"] == CONFIRMED
        saved = read_links(current).get(recording_key(earlier))
        assert saved.state == CONFIRMED
        assert saved.score == 0.0
    finally:
        runtime.shutdown()


def test_series_materialization_requires_the_frozen_start_token(tmp_path):
    current = _live_recording(tmp_path)
    earlier = make_recording(
        tmp_path,
        "2025-01-10_09-00-00_remembered-review",
        title="Remembered review",
        summary="The earlier decision remains available.",
        points=("Keep the delivery date",),
    )
    events = [
        json.loads(line)
        for line in (current / "transcript.jsonl").read_text().splitlines()
    ]
    token = "f" * 32
    events[0]["prior_context_series"] = {
        "series_id": "a" * 32,
        "registry_revision": 1,
        "start_token": token,
        "members": [
            {
                "recording_key": recording_key(earlier),
                "address_hint": earlier.name,
                "date_hint": "2025-01-10T09:00:00",
                "title": "Remembered review",
                "verified": True,
            }
        ],
    }
    (current / "transcript.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    runtime = RuntimeCoordinator(capture=_Capture(current), recordings_root=tmp_path)
    runtime._state = RuntimeState.RECORDING
    try:
        stale = runtime.dispatch(_command("series_materialize", start_token="0" * 32))
        assert not stale.ok
        assert stale.error_code is RuntimeErrorCode.STALE
        assert read_links(current).get(recording_key(earlier)) is None

        materialized = runtime.dispatch(
            _command("series_materialize", start_token=token)
        )
        assert materialized.ok
        assert materialized.payload["complete"] is True
        assert materialized.payload["linked"] == 1
        assert read_links(current).get(recording_key(earlier)).state == CONFIRMED
    finally:
        runtime.shutdown()


def test_series_materialization_reads_only_the_bounded_start_line(
    tmp_path, monkeypatch
):
    current = _live_recording(tmp_path)
    token = "f" * 32
    frozen = {
        "series_id": "a" * 32,
        "registry_revision": 1,
        "start_token": token,
        "members": [],
    }
    transcript = current / "transcript.jsonl"
    start = json.loads(transcript.read_bytes().splitlines()[0])
    start["prior_context_series"] = frozen
    transcript.write_bytes(
        json.dumps(start, separators=(",", ":")).encode()
        + b"\n"
        + b"x" * (2 * 1024 * 1024)
    )

    class SnapshotOnlyCapture:
        def annotation_snapshot(self):
            return {"session_id": str(current), "annotations": [], "revision": 1}

        def stop(self):
            return None

    read_limits = []
    real_open = Path.open

    class BoundedTranscriptReader:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def readline(self, limit=-1):
            read_limits.append(limit)
            return self.handle.readline(limit)

        def read(self, *_args, **_kwargs):
            raise AssertionError("series materialization read beyond the start line")

    def guarded_open(path, *args, **kwargs):
        handle = real_open(path, *args, **kwargs)
        return BoundedTranscriptReader(handle) if Path(path) == transcript else handle

    def forbidden_event_scan(_session_dir):
        raise AssertionError("series materialization scanned the full event log")

    monkeypatch.setattr(Path, "open", guarded_open)
    monkeypatch.setattr(prior_context_runtime, "read_events", forbidden_event_scan)
    runtime = RuntimeCoordinator(
        capture=SnapshotOnlyCapture(), recordings_root=tmp_path
    )
    runtime._state = RuntimeState.RECORDING
    try:
        result = runtime.dispatch(_command("series_materialize", start_token=token))
        assert result.ok
        assert result.payload["complete"] is True
        assert read_limits
        assert all(
            limit == prior_context_commands.MAX_SESSION_START_EVENT_BYTES + 1
            for limit in read_limits
        )
    finally:
        runtime.shutdown()


def test_invalid_action_state_key_and_missing_remove_fail_closed(tmp_path):
    current = _live_recording(tmp_path)
    runtime = RuntimeCoordinator(capture=_Capture(current), recordings_root=tmp_path)
    runtime._state = RuntimeState.RECORDING
    try:
        for payload in (
            {"action": "unknown"},
            {"action": "suggest", "limit": True},
            {"action": "decide", "target_key": "bad", "state": CONFIRMED},
            {"action": "decide", "target_key": "rk:" + "0" * 64, "state": "removed"},
            {"action": "remove", "target_key": "rk:" + "0" * 64},
            {
                "action": "decide",
                "target_key": "rk:" + "0" * 64,
                "state": CONFIRMED,
                "expected_recording_key": "bad",
            },
            {
                "action": "decide",
                "target_key": "rk:" + "0" * 64,
                "state": CONFIRMED,
            },
            {
                "action": "decide",
                "target_key": 42,
                "state": CONFIRMED,
                "expected_recording_key": "rk:" + "a" * 64,
            },
            {
                "action": "decide",
                "target_key": "rk:" + "0" * 64,
                "state": 42,
                "expected_recording_key": "rk:" + "a" * 64,
            },
            {
                "action": "decide",
                "address": current.name,
                "target_key": "rk:" + "0" * 64,
                "state": CONFIRMED,
                "expected_recording_key": None,
            },
            {"action": "list", "target_key": "rk:" + "0" * 64},
        ):
            response = runtime.dispatch(
                RuntimeCommand(CommandName.PRIOR_CONTEXT, payload=payload)
            )
            assert not response.ok
            assert response.error_code is RuntimeErrorCode.INVALID_COMMAND
        assert not (current / "prior_context.json").exists()
    finally:
        runtime.shutdown()


def test_live_decide_and_remove_refuse_a_stale_recording_key(tmp_path):
    earlier = make_recording(
        tmp_path,
        "2026-10-01_08-00-00_launch-budget",
        title="Launch budget review",
        context="Vendor quote for the launch budget",
    )
    first = _live_recording(tmp_path, "2026-10-20_09-00-00_first-capture")
    current = _live_recording(tmp_path, "2026-10-20_10-00-00_second-capture")
    target_key = recording_key(earlier)
    record_decision(first, Link(target_key, CONFIRMED, address=earlier.name))
    record_decision(current, Link(target_key, CONFIRMED, address=earlier.name))
    before = {
        first: (first / "prior_context.json").read_bytes(),
        current: (current / "prior_context.json").read_bytes(),
    }
    runtime = RuntimeCoordinator(capture=_Capture(current), recordings_root=tmp_path)
    runtime._state = RuntimeState.RECORDING
    try:
        for action, fields in (
            ("decide", {"state": DENIED}),
            ("remove", {}),
        ):
            response = runtime.dispatch(
                _command(
                    action,
                    expected_recording_key=recording_key(first),
                    target_key=target_key,
                    **fields,
                )
            )
            assert not response.ok
            assert response.error_code is RuntimeErrorCode.INVALID_STATE
            assert response.error.startswith("[recording_changed]")
            assert (first / "prior_context.json").read_bytes() == before[first]
            assert (current / "prior_context.json").read_bytes() == before[current]
    finally:
        runtime.shutdown()


def test_explicit_address_checks_expected_key_when_supplied(tmp_path):
    current = make_recording(
        tmp_path,
        "2026-10-20_10-00-00_launch-budget",
        title="Current launch budget",
        context="Vendor quote",
    )
    earlier = make_recording(
        tmp_path,
        "2026-10-10_09-00-00_launch-budget",
        title="Launch budget review",
        context="Vendor quote for the launch budget",
    )
    key = recording_key(earlier)
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        saved = runtime.dispatch(
            _command("decide", address=current.name, target_key=key, state=CONFIRMED)
        )
        assert saved.ok
        before = (current / "prior_context.json").read_bytes()
        stale = runtime.dispatch(
            _command(
                "remove",
                address=current.name,
                expected_recording_key=recording_key(earlier),
                target_key=key,
            )
        )
        assert not stale.ok
        assert stale.error_code is RuntimeErrorCode.INVALID_STATE
        assert stale.error.startswith("[recording_changed]")
        assert (current / "prior_context.json").read_bytes() == before
        removed = runtime.dispatch(
            _command(
                "remove",
                address=current.name,
                expected_recording_key=recording_key(current),
                target_key=key,
            )
        )
        assert removed.ok
        assert removed.payload["link"]["state"] == REMOVED
    finally:
        runtime.shutdown()


def test_live_command_without_capture_and_completed_address_errors(tmp_path):
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        no_target = runtime.dispatch(_command("list"))
        assert not no_target.ok
        assert no_target.error_code is RuntimeErrorCode.INVALID_STATE
        missing = runtime.dispatch(_command("list", address="missing"))
        assert not missing.ok
        assert missing.error_code is RuntimeErrorCode.UNAVAILABLE
    finally:
        runtime.shutdown()


def test_slow_prior_scan_does_not_block_heartbeat(tmp_path, monkeypatch):
    current = make_recording(
        tmp_path,
        "2026-10-20_10-00-00_launch-budget",
        title="Current launch budget",
        context="Vendor quote",
    )
    entered = threading.Event()
    release = threading.Event()

    def slow_suggest(*_args, **_kwargs):
        entered.set()
        assert release.wait(timeout=3)
        return type("Scan", (), {"suggestions": (), "complete": False})()

    from scarecrow.native_runtime import prior_context

    monkeypatch.setattr(prior_context.library, "suggest", slow_suggest)
    runtime = RuntimeCoordinator(recordings_root=tmp_path, archive_workers=1)
    operation = runtime.dispatch_operation(_command("suggest", address=current.name))
    try:
        assert entered.wait(timeout=1)
        started = time.monotonic()
        heartbeat = runtime.dispatch(RuntimeCommand(CommandName.HEARTBEAT, payload={}))
        assert heartbeat.ok
        assert time.monotonic() - started < 0.5
    finally:
        release.set()
        operation.future.result(timeout=2)
        runtime.shutdown()


def test_three_week_and_multihop_chains_resolve_with_no_duplicate_suggestions(tmp_path):
    week1 = make_recording(
        tmp_path,
        "2026-10-01_10-00-00_week1",
        title="Week 1 Introduction",
        context="Overview of the course",
        lines=[("Prof", "Welcome to Week 1.")],
    )
    week2 = make_recording(
        tmp_path,
        "2026-10-08_10-00-00_week2",
        title="Week 2 Foundations",
        context="Foundational concepts",
        lines=[("Prof", "Week 2 builds on week 1.")],
    )
    week3 = make_recording(
        tmp_path,
        "2026-10-15_10-00-00_week3",
        title="Week 3 Deep Dive",
        context="Diving deeper into topics",
        lines=[("Prof", "Week 3 continues from week 2.")],
    )
    week4 = _live_recording(tmp_path, "2026-10-22_10-00-00_week4")

    # Connect Week 2 -> Week 1
    record_decision(
        week2,
        Link(
            recording_key(week1),
            CONFIRMED,
            address=week1.name,
            title="Week 1 Introduction",
        ),
    )
    # Connect Week 3 -> Week 2
    record_decision(
        week3,
        Link(
            recording_key(week2),
            CONFIRMED,
            address=week2.name,
            title="Week 2 Foundations",
        ),
    )

    runtime = RuntimeCoordinator(capture=_Capture(week4), recordings_root=tmp_path)
    runtime._state = RuntimeState.RECORDING
    try:
        # Week 3 list with include_inherited_metadata=True
        w3_list = runtime.dispatch(
            _command("list", address=week3.name, include_inherited_metadata=True)
        )
        assert w3_list.ok
        assert w3_list.payload["complete"] is True
        links = w3_list.payload["links"]
        assert len(links) == 2
        # Direct link to Week 2
        assert links[0]["target_key"] == recording_key(week2)
        assert "inherited" not in links[0]
        # Inherited link to Week 1
        assert links[1]["target_key"] == recording_key(week1)
        assert links[1]["inherited"] is True
        assert links[1]["via_title"] == "Week 2 Foundations"

        # Legacy list request retains direct-only rows and no "complete"
        legacy_list = runtime.dispatch(_command("list", address=week3.name))
        assert legacy_list.ok
        assert "complete" not in legacy_list.payload
        assert len(legacy_list.payload["links"]) == 1
        assert legacy_list.payload["links"][0]["target_key"] == recording_key(week2)
        assert "inherited" not in legacy_list.payload["links"][0]

        # Connect live Week 4 -> Week 3
        connect_w4 = runtime.dispatch(
            _command(
                "decide",
                expected_recording_key=recording_key(week4),
                target_key=recording_key(week3),
                state=CONFIRMED,
            )
        )
        assert connect_w4.ok

        # Week 4 directly connects Week 3 and inherits Weeks 2 and 1.
        w4_list = runtime.dispatch(_command("list", include_inherited_metadata=True))
        assert w4_list.ok
        assert w4_list.payload["complete"] is True
        w4_links = w4_list.payload["links"]
        assert len(w4_links) == 3
        assert w4_links[0]["target_key"] == recording_key(week3)
        assert "inherited" not in w4_links[0]
        assert w4_links[1]["target_key"] == recording_key(week2)
        assert w4_links[1]["inherited"] is True
        assert w4_links[2]["target_key"] == recording_key(week1)
        assert w4_links[2]["inherited"] is True

        # Redundant suggestions check: Week 4 suggest should NOT suggest Week 1, 2, or 3
        suggest_w4 = runtime.dispatch(_command("suggest", limit=3))
        assert suggest_w4.ok
        suggested_keys = [s["target_key"] for s in suggest_w4.payload["suggestions"]]
        assert recording_key(week1) not in suggested_keys
        assert recording_key(week2) not in suggested_keys
        assert recording_key(week3) not in suggested_keys

        # Manual browse should also exclude all resolved and decided keys
        browse_w4 = runtime.dispatch(_command("series_browse", limit=20))
        assert browse_w4.ok
        browse_keys = [c["target_key"] for c in browse_w4.payload["candidates"]]
        assert recording_key(week1) not in browse_keys
        assert recording_key(week2) not in browse_keys
        assert recording_key(week3) not in browse_keys
    finally:
        runtime.shutdown()


def test_inherited_removal_and_stale_guarded_undo_without_confirmation(tmp_path):
    week1 = make_recording(tmp_path, "2026-10-01_10-00-00_week1", title="Week 1")
    week2 = make_recording(tmp_path, "2026-10-08_10-00-00_week2", title="Week 2")
    week3 = make_recording(tmp_path, "2026-10-15_10-00-00_week3", title="Week 3")

    record_decision(
        week2, Link(recording_key(week1), CONFIRMED, address=week1.name, title="Week 1")
    )
    record_decision(
        week3, Link(recording_key(week2), CONFIRMED, address=week2.name, title="Week 2")
    )

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        # Initial: Week 3 inherits Week 1
        listed = runtime.dispatch(
            _command("list", address=week3.name, include_inherited_metadata=True)
        )
        assert len(listed.payload["links"]) == 2

        # Remove inherited Week 1 on Week 3
        removed = runtime.dispatch(
            _command(
                "remove",
                address=week3.name,
                expected_recording_key=recording_key(week3),
                target_key=recording_key(week1),
            )
        )
        assert removed.ok
        receipt_decided_at = removed.payload["link"]["decided_at"]
        assert "." in receipt_decided_at  # fractional second timestamp

        # After removal, Week 1 is direct removed
        after_remove = runtime.dispatch(
            _command("list", address=week3.name, include_inherited_metadata=True)
        )
        assert len(after_remove.payload["links"]) == 2
        states = {
            row["target_key"]: row["state"] for row in after_remove.payload["links"]
        }
        assert states[recording_key(week2)] == CONFIRMED
        assert states[recording_key(week1)] == REMOVED

        # Undo with stale receipt fails
        stale_undo = runtime.dispatch(
            _command(
                "undo_inherited_remove",
                address=week3.name,
                expected_recording_key=recording_key(week3),
                target_key=recording_key(week1),
                expected_decided_at="2026-10-15T00:00:00Z",
            )
        )
        assert not stale_undo.ok
        assert stale_undo.error_code is RuntimeErrorCode.STALE

        # Undo with matching receipt succeeds
        undo = runtime.dispatch(
            _command(
                "undo_inherited_remove",
                address=week3.name,
                expected_recording_key=recording_key(week3),
                target_key=recording_key(week1),
                expected_decided_at=receipt_decided_at,
            )
        )
        assert undo.ok
        assert undo.payload["restored"] is True

        # The sidecar must not persist a direct confirmation for Week 1.
        sidecar_links = read_links(week3)
        assert sidecar_links.get(recording_key(week1)) is None
        assert [row.target_key for row in sidecar_links.confirmed()] == [
            recording_key(week2)
        ]

        # But effective list reloads and Week 1 is restored as inherited!
        restored_list = runtime.dispatch(
            _command("list", address=week3.name, include_inherited_metadata=True)
        )
        assert len(restored_list.payload["links"]) == 2
        w1_row = next(
            row
            for row in restored_list.payload["links"]
            if row["target_key"] == recording_key(week1)
        )
        assert w1_row["state"] == CONFIRMED
        assert w1_row["inherited"] is True
    finally:
        runtime.shutdown()
