"""Tests for Task 2.2: agenda runtime, bridge commands, and event builder."""

from __future__ import annotations

import json
import socket
import threading
from pathlib import Path

from scarecrow import session_layout as layout
from scarecrow.agenda import MAX_ITEMS, MAX_TEXT_CHARS, CoverageStore
from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    NativeBridgeServer,
    encode_frame,
)
from scarecrow.native_runtime import (
    CommandName,
    EventName,
    RuntimeCommand,
    RuntimeCoordinator,
    RuntimeErrorCode,
    RuntimeState,
    ScarecrowHeadlessCaptureOwner,
)
from scarecrow.native_runtime.agenda_runtime import AgendaRuntime, agenda_event
from scarecrow.recording_document import MAX_FRAME_BYTES
from scarecrow.session import Session
from tests._native_bridge_support import recv_frame

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "agenda" / "event_v1.json"


class _FakeResource:
    def __init__(self) -> None:
        self.peak_level = 0.0
        self.is_alive = True
        self.has_received_callback = True
        self.buffer_seconds = 0.0

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def pause(self, **_kwargs) -> None:
        pass

    def resume(self, **_kwargs) -> None:
        pass

    def ingest_frames(self, _frames) -> None:
        pass


class _FakeBatchSnapshot:
    pending_count = 0
    active_count = 0
    dropped = ((), 0)


class _FakeBatch:
    snapshot = _FakeBatchSnapshot()

    def poll_drain(self, _mic, _system, _elapsed) -> None:
        pass

    def pause_drain(self, _mic, _system, _elapsed) -> None:
        pass

    def flush_final(self, _mic, _system, *, include_ui: bool) -> None:
        assert include_ui is False

    def set_ignore_results(self, _value: bool) -> None:
        pass

    def shutdown(self, *, wait: bool) -> None:
        assert wait is True


class _FakeTranscriber:
    is_ready = True

    def bind(self, _bindings) -> None:
        pass

    def shutdown(self) -> None:
        pass


def _make_runtime(tmp_path: Path):
    events: list = []
    owner = ScarecrowHeadlessCaptureOwner(
        transcriber=_FakeTranscriber(),
        session_factory=Session,
        recorder_factory=lambda **_kwargs: _FakeResource(),
        aec_factory=lambda **_kwargs: _FakeResource(),
        batch_factory=lambda **_kwargs: _FakeBatch(),
        sys_audio=False,
    )
    runtime = RuntimeCoordinator(
        capture=owner, event_sink=events.append, recordings_root=tmp_path
    )
    return runtime, owner, events


def _start_recording(
    runtime: RuntimeCoordinator,
    tmp_path: Path,
    *,
    state_layout: str | None = None,
) -> Path:
    payload: dict[str, object] = {
        "surface": "native",
        "recordings_dir": str(tmp_path),
    }
    if state_layout is not None:
        payload["state_layout"] = state_layout
    reply = runtime.dispatch(
        RuntimeCommand(name=CommandName.START, request_id="start-1", payload=payload)
    )
    assert reply.ok, reply.error
    return Path(runtime.capture.session_id)


def _agenda_doc(items: list[dict[str, object]], *, planned_end: float | None = 1800.0):
    return {
        "schema": 1,
        "items": items,
        "planned_end": planned_end,
    }


def test_agenda_set_in_idle_returns_invalid_state(tmp_path: Path) -> None:
    runtime, _owner, events = _make_runtime(tmp_path)
    try:
        reply = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.AGENDA_SET,
                request_id="set-idle",
                payload={"document": _agenda_doc([]), "expected_revision": 0},
            )
        )
        assert reply.ok is False
        assert reply.error_code is RuntimeErrorCode.INVALID_STATE
        assert reply.error_code.value == "invalid_state"
        assert runtime.state is RuntimeState.IDLE
        assert [e for e in events if e.name is EventName.AGENDA] == []
    finally:
        runtime.shutdown()


def test_agenda_set_stale_and_corrupt_preserve_recording_state(tmp_path: Path) -> None:
    runtime, _owner, events = _make_runtime(tmp_path)
    try:
        session_dir = _start_recording(runtime, tmp_path)
        first = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.AGENDA_SET,
                request_id="set-1",
                payload={
                    "document": _agenda_doc([{"id": "a1", "text": "Budget review"}]),
                    "expected_revision": 0,
                },
            )
        )
        assert first.ok, first.error
        assert first.payload["revision"] == 1
        events.clear()

        stale = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.AGENDA_SET,
                request_id="set-stale",
                payload={
                    "document": _agenda_doc([{"id": "a2", "text": "Stale topic"}]),
                    "expected_revision": 0,
                },
            )
        )
        assert stale.ok is False
        assert stale.error_code is RuntimeErrorCode.STALE
        assert stale.error_code.value == "stale"
        assert runtime.state is RuntimeState.RECORDING
        assert [e for e in events if e.name is EventName.AGENDA] == []

        over_capacity = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.AGENDA_SET,
                request_id="set-cap",
                payload={
                    "document": _agenda_doc(
                        [{"id": f"i{i}", "text": f"Topic {i}"} for i in range(41)]
                    ),
                    "expected_revision": 1,
                },
            )
        )
        assert over_capacity.ok is False
        assert over_capacity.error_code is RuntimeErrorCode.DOCUMENT_CAPACITY
        assert runtime.state is RuntimeState.RECORDING

        agenda_path = layout.AGENDA.at(session_dir)
        corrupt_bytes = b'{"schema": 1, "revision": 1, "items": [{"id": "a1"'
        agenda_path.write_bytes(corrupt_bytes)
        corrupt = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.AGENDA_SET,
                request_id="set-corrupt",
                payload={
                    "document": _agenda_doc([{"id": "a1", "text": "Overwrite"}]),
                    "expected_revision": 1,
                },
            )
        )
        assert corrupt.ok is False
        assert corrupt.error_code is RuntimeErrorCode.DOCUMENT_VALIDATION
        assert corrupt.error_code.value == "document_validation"
        assert runtime.state is RuntimeState.RECORDING
        assert agenda_path.read_bytes() == corrupt_bytes
        assert [e for e in events if e.name is EventName.AGENDA] == []

        pause = runtime.dispatch(
            RuntimeCommand(name=CommandName.PAUSE, request_id="p1")
        )
        assert pause.ok
        paused_corrupt = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.AGENDA_SET,
                request_id="set-paused-corrupt",
                payload={
                    "document": _agenda_doc([{"id": "a1", "text": "Paused"}]),
                    "expected_revision": 1,
                },
            )
        )
        assert paused_corrupt.ok is False
        assert paused_corrupt.error_code is RuntimeErrorCode.DOCUMENT_VALIDATION
        assert runtime.state is RuntimeState.PAUSED
    finally:
        runtime.shutdown()


def test_agenda_set_unexpected_error_returns_unavailable_without_error_state(
    tmp_path: Path,
) -> None:
    runtime, _owner, _events = _make_runtime(tmp_path)
    try:
        _start_recording(runtime, tmp_path)
        runtime.capture.agenda_runtime = AgendaRuntime(
            runtime.capture.session_id,
            coordinator=runtime,
            session_id=runtime.capture.session_id,
        )

        def boom(*_args, **_kwargs):
            raise OSError("synthetic disk error")

        runtime.capture.agenda_runtime.agenda_store.replace = boom  # type: ignore[method-assign]
        reply = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.AGENDA_SET,
                request_id="set-boom",
                payload={
                    "document": _agenda_doc([{"id": "a1", "text": "Topic"}]),
                    "expected_revision": 0,
                },
            )
        )
        assert reply.ok is False
        assert reply.error_code is RuntimeErrorCode.UNAVAILABLE
        assert runtime.state is RuntimeState.RECORDING
    finally:
        runtime.shutdown()


def test_agenda_set_40_items_200_chars_fits_under_256_kib(tmp_path: Path) -> None:
    runtime, _owner, events = _make_runtime(tmp_path)
    try:
        session_dir = _start_recording(runtime, tmp_path)
        items = [
            {
                "id": f"item_{i:02d}",
                "text": f"Topic {i:02d} " + ("x" * (MAX_TEXT_CHARS - 9)),
                "priority": i % 2 == 0,
                "manual": None,
            }
            for i in range(MAX_ITEMS)
        ]
        reply = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.AGENDA_SET,
                request_id="set-max",
                payload={"document": _agenda_doc(items), "expected_revision": 0},
            )
        )
        assert reply.ok, reply.error
        agenda_events = [e for e in events if e.name is EventName.AGENDA]
        assert len(agenda_events) == 1
        event = agenda_events[0]
        assert event.payload["session_id"] == str(session_dir)
        # agenda_set registers the runtime, which attaches model coverage.
        assert event.payload["coverage"] == "on"
        assert len(event.payload["items"]) == MAX_ITEMS
        encoded = encode_frame({"protocol": BRIDGE_PROTOCOL, **event.to_message()})
        assert len(encoded) < MAX_FRAME_BYTES
    finally:
        runtime.shutdown()


def test_bridge_hello_advertises_agenda_v1_and_snapshot_runs_off_lease(
    tmp_path: Path,
) -> None:
    runtime, _owner, _events = _make_runtime(tmp_path)
    session_dir = _start_recording(runtime, tmp_path)
    set_reply = runtime.dispatch(
        RuntimeCommand(
            name=CommandName.AGENDA_SET,
            request_id="set-bridge",
            payload={
                "document": _agenda_doc(
                    [{"id": "a1", "text": "Confirm release plan", "priority": True}]
                ),
                "expected_revision": 0,
            },
        )
    )
    assert set_reply.ok
    runtime.drain_events()

    server_sock, client = socket.socketpair()
    server = NativeBridgeServer(
        tmp_path / "agenda-bridge.sock",
        runtime=runtime,
        handshake_timeout=2.0,
        idle_timeout=5.0,
    )
    thread = threading.Thread(
        target=server.serve_connection, args=(server_sock,), daemon=True
    )
    thread.start()
    client.settimeout(3.0)
    release = threading.Event()
    lease_holder = None
    try:
        client.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "versions": [BRIDGE_VERSION],
                    "type": "hello",
                    "request_id": "hello-1",
                }
            )
        )
        ack = recv_frame(client)
        assert ack["type"] == "hello_ack"
        assert "agenda_v1" in ack["capabilities"]

        lease_holder = runtime.lifecycle.dispatch_operation(
            OperationKind.COMMAND, lambda _token: release.wait(5.0)
        )
        assert runtime.lifecycle.active is not None
        client.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "version": BRIDGE_VERSION,
                    "type": "command",
                    "command": "agenda_snapshot",
                    "request_id": "snap-1",
                    "payload": {"session_id": str(session_dir)},
                }
            )
        )
        seen_events: list[dict] = []
        while True:
            frame = recv_frame(client)
            if frame.get("request_id") == "snap-1":
                snap_reply = frame
                break
            seen_events.append(frame)
        assert snap_reply["ok"] is True, snap_reply
        assert snap_reply["command"] == "agenda_snapshot"
        assert snap_reply["payload"] == {"ok": True, "revision": 1}
        assert any(
            frame.get("event") == "agenda"
            and frame["payload"]["session_id"] == str(session_dir)
            and frame["payload"]["revision"] == 1
            for frame in seen_events
        )
    finally:
        release.set()
        if lease_holder is not None:
            lease_holder.wait(timeout=2.0)
        client.close()
        server.close()
        thread.join(timeout=2.0)
        runtime.shutdown()


def test_recording_without_agenda_emits_zero_agenda_events(tmp_path: Path) -> None:
    runtime, _owner, events = _make_runtime(tmp_path)
    try:
        session_dir = _start_recording(runtime, tmp_path)
        snap = runtime.dispatch(
            RuntimeCommand(name=CommandName.AGENDA_SNAPSHOT, request_id="snap-empty")
        )
        assert snap.ok is True
        assert snap.payload == {"ok": True, "revision": 0}
        assert AgendaRuntime(session_dir, coordinator=runtime).emit() is None
        assert runtime.dispatch(
            RuntimeCommand(name=CommandName.PAUSE, request_id="p1")
        ).ok
        assert runtime.dispatch(
            RuntimeCommand(name=CommandName.RESUME, request_id="r1")
        ).ok
        assert runtime.dispatch(
            RuntimeCommand(name=CommandName.STOP, request_id="s1")
        ).ok
        assert [e for e in events if e.name is EventName.AGENDA] == []
    finally:
        runtime.shutdown()


def test_agenda_set_removing_item_releases_citations_and_line_owners(
    tmp_path: Path,
) -> None:
    runtime, owner, events = _make_runtime(tmp_path)
    try:
        session_dir = _start_recording(runtime, tmp_path)
        first = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.AGENDA_SET,
                request_id="set-1",
                payload={
                    "document": _agenda_doc(
                        [
                            {"id": "item_a", "text": "Topic A"},
                            {"id": "item_b", "text": "Topic B"},
                        ]
                    ),
                    "expected_revision": 0,
                },
            )
        )
        assert first.ok
        agenda_rt = owner.agenda_runtime
        assert agenda_rt is not None
        agenda_rt.coverage_store.add_citations(
            {
                "item_a": [{"entry_id": "line_0", "elapsed": 5.0, "seconds": 4.0}],
                "item_b": [{"entry_id": "line_1", "elapsed": 12.0, "seconds": 6.0}],
            }
        )
        events.clear()

        second = runtime.dispatch(
            RuntimeCommand(
                name=CommandName.AGENDA_SET,
                request_id="set-2",
                payload={
                    "document": _agenda_doc([{"id": "item_b", "text": "Topic B"}]),
                    "expected_revision": 1,
                },
            )
        )
        assert second.ok, second.error
        agenda_events = [e for e in events if e.name is EventName.AGENDA]
        assert len(agenda_events) == 1
        payload = agenda_events[0].payload
        assert [item["id"] for item in payload["items"]] == ["item_b"]
        assert payload["items"][0]["cited_count"] == 1
        cov = CoverageStore(session_dir).load()
        assert "item_a" not in cov["citations"]
        assert "line_0" not in cov["line_owner"]
        assert cov["line_owner"]["line_1"] == "item_b"
    finally:
        runtime.shutdown()


def test_stop_and_discard_close_coverage_store_before_directory_moves(
    tmp_path: Path,
) -> None:
    for layout_kind in (None, "hidden"):
        root = tmp_path / (layout_kind or "flat")
        root.mkdir()
        runtime, owner, _events = _make_runtime(root)
        try:
            old_dir = _start_recording(runtime, root, state_layout=layout_kind)
            assert runtime.dispatch(
                RuntimeCommand(
                    name=CommandName.AGENDA_SET,
                    request_id="set-stop",
                    payload={
                        "document": _agenda_doc([{"id": "a1", "text": "Stop check"}]),
                        "expected_revision": 0,
                    },
                )
            ).ok
            cov_store = owner.agenda_runtime.coverage_store
            assert runtime.dispatch(
                RuntimeCommand(
                    name=CommandName.NAME,
                    request_id="name-1",
                    payload={"text": "Renamed Agenda Meeting"},
                )
            ).ok
            stop_reply = runtime.dispatch(
                RuntimeCommand(name=CommandName.STOP, request_id="stop-1")
            )
            assert stop_reply.ok, stop_reply.error
            new_dir = Path(str(stop_reply.payload["result"]))
            assert new_dir != old_dir
            assert cov_store.closed is True
            cov_store.add_citations(
                "a1", [{"entry_id": "line_99", "elapsed": 20.0, "seconds": 5.0}]
            )
            cov_store.mark_processed(["line_99"], horizon_elapsed=20.0, skipped=0)
            assert cov_store.add_reason("wrap_up") is False
            assert not layout.AGENDA_COVERAGE.at(old_dir).exists()
            assert not layout.AGENDA_COVERAGE.at(new_dir).exists()
        finally:
            runtime.shutdown()

    discard_root = tmp_path / "discard"
    discard_root.mkdir()
    runtime, owner, _events = _make_runtime(discard_root)
    try:
        old_dir = _start_recording(runtime, discard_root, state_layout="hidden")
        assert runtime.dispatch(
            RuntimeCommand(
                name=CommandName.AGENDA_SET,
                request_id="set-discard",
                payload={
                    "document": _agenda_doc([{"id": "a1", "text": "Discard check"}]),
                    "expected_revision": 0,
                },
            )
        ).ok
        cov_store = owner.agenda_runtime.coverage_store
        discard_reply = runtime.dispatch(
            RuntimeCommand(name=CommandName.DISCARD, request_id="discard-1")
        )
        assert discard_reply.ok, discard_reply.error
        moved_dir = Path(str(discard_reply.payload["result"]))
        assert moved_dir != old_dir
        assert cov_store.closed is True
        cov_store.add_citations(
            "a1", [{"entry_id": "line_100", "elapsed": 25.0, "seconds": 5.0}]
        )
        assert not layout.AGENDA_COVERAGE.at(old_dir).exists()
        assert not layout.AGENDA_COVERAGE.at(moved_dir).exists()
    finally:
        runtime.shutdown()


def test_agenda_event_builder_matches_event_v1_fixture() -> None:
    expected = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    document = {
        "schema": 1,
        "revision": 3,
        "planned_end": 1800.0,
        "items": [
            {
                "id": "item_1",
                "text": "Misting valve controller pressure",
                "priority": True,
                "manual": None,
            },
            {
                "id": "item_2",
                "text": "Soil moisture LoRa gateway",
                "priority": True,
                "manual": None,
            },
            {
                "id": "item_3",
                "text": "Public kiosk offline map tiles",
                "priority": True,
                "manual": "done",
            },
            {
                "id": "item_4",
                "text": "Seed-bank barcode scanner",
                "priority": False,
                "manual": "open",
            },
        ],
    }
    coverage = {
        "schema": 1,
        "processed_entry_ids": [
            "e001",
            "e002",
            "e003",
            "e004",
            "e005",
            "e006",
            "e_hidden",
            "e007",
        ],
        "horizon_elapsed": 140.0,
        "skipped": 0,
        "citations": {
            "item_1": [
                {"entry_id": "e001", "elapsed": 10.0, "seconds": 4.0},
                {"entry_id": "e002", "elapsed": 20.0, "seconds": 4.5},
                {"entry_id": "e_hidden", "elapsed": 25.0, "seconds": 5.0},
                {"entry_id": "e003", "elapsed": 30.0, "seconds": 4.0},
                {"entry_id": "e004", "elapsed": 40.0, "seconds": 4.0},
                {"entry_id": "e005", "elapsed": 50.0, "seconds": 4.0},
                {"entry_id": "e006", "elapsed": 60.0, "seconds": 4.5},
            ],
            "item_2": [
                {"entry_id": "e007", "elapsed": 132.0, "seconds": 6.5},
            ],
        },
        "line_owner": {
            "e001": "item_1",
            "e002": "item_1",
            "e_hidden": "item_1",
            "e003": "item_1",
            "e004": "item_1",
            "e005": "item_1",
            "e006": "item_1",
            "e007": "item_2",
        },
        "reasons_fired": ["lead_window"],
    }
    actual = agenda_event(
        session_id="/tmp/scarecrow-synthetic/2026-12-07_09-00-00",
        document=document,
        coverage=coverage,
        visible_entry_ids={"e001", "e002", "e003", "e004", "e005", "e006", "e007"},
        now=155.0,
    )
    assert actual == expected
    assert (
        agenda_event(
            session_id="/tmp/scarecrow-synthetic/2026-12-07_09-00-00",
            document=document,
            coverage=coverage,
            visible_entry_ids={"e001", "e002", "e003", "e004", "e005", "e006", "e007"},
            now=300.0,
        )["current_item_id"]
        is None
    )


def test_agenda_emit_filters_excluded_transcript_entries(tmp_path: Path) -> None:
    runtime, owner, _events = _make_runtime(tmp_path)
    try:
        session_dir = _start_recording(runtime, tmp_path)
        assert runtime.dispatch(
            RuntimeCommand(
                name=CommandName.AGENDA_SET,
                request_id="set-vis",
                payload={
                    "document": _agenda_doc([{"id": "a1", "text": "Visibility check"}]),
                    "expected_revision": 0,
                },
            )
        ).ok
        owner._session.append_event(
            {
                "type": "transcript",
                "source": "mic",
                "elapsed": 10.0,
                "text": "First visible line.",
            }
        )
        owner._session.append_event(
            {
                "type": "transcript",
                "source": "mic",
                "elapsed": 20.0,
                "text": "Excluded line.",
            }
        )
        # Session starts with 1 session_start event at line_0; transcripts are 1 & 2.
        owner.agenda_runtime.coverage_store.add_citations(
            "a1",
            [
                {"entry_id": "line_1", "elapsed": 10.0, "seconds": 5.0},
                {"entry_id": "line_2", "elapsed": 20.0, "seconds": 6.0},
            ],
        )
        exclude_op = {
            "op": "exclude",
            "op_id": "op-1",
            "ts": 1.0,
            "entry_id": "line_2",
        }
        layout.SPEAKER_OPS.at(session_dir).write_text(
            json.dumps(exclude_op) + "\n",
            encoding="utf-8",
        )
        frame = owner.agenda_runtime.emit(now=25.0)
        assert frame is not None
        item = frame["items"][0]
        assert item["cited_count"] == 1
        assert item["seconds"] == 5.0
        assert item["evidence"] == [{"entry_id": "line_1", "elapsed": 10.0}]
    finally:
        runtime.shutdown()
