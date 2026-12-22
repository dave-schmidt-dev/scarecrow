"""Tests for the read-only ``recording_agenda`` archive command."""

from __future__ import annotations

import json
import socket
import threading
from pathlib import Path

import pytest

from scarecrow import session_layout as layout
from scarecrow.agenda import AgendaStore, CoverageStore
from scarecrow.live_summary_sections import _Line
from scarecrow.live_transcript_projection import Projection
from scarecrow.native_bridge import (
    BRIDGE_PROTOCOL,
    BRIDGE_VERSION,
    NativeBridgeServer,
    encode_frame,
)
from scarecrow.native_runtime import (
    CommandName,
    RuntimeCommand,
    RuntimeCoordinator,
    RuntimeErrorCode,
    RuntimeState,
)
from scarecrow.native_runtime import recording_agenda as recording_agenda_mod
from scarecrow.native_runtime.recording_agenda import project_recording_agenda
from scarecrow.recording_document import RecordingEntryEdit
from tests._native_bridge_support import _BridgeCapture, recv_frame, recv_until


def _make_recording(
    root: Path,
    name: str,
    *,
    hidden: bool = True,
    lines: list[dict[str, object]] | None = None,
) -> Path:
    session = root / name
    session.mkdir(parents=True)
    if hidden:
        layout.create_state_dir(session)
    events: list[dict[str, object]] = [
        {"type": "session_start", "session_id": name, "started_at": "2026-12-20T10:00Z"}
    ]
    if lines is not None:
        events.extend(lines)
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(ev) + "\n" for ev in events), encoding="utf-8"
    )
    return session


def _snapshot_tree(directory: Path) -> dict[str, bytes]:
    """Return relative-path -> exact file bytes for every entry under directory."""
    snapshot: dict[str, bytes] = {}
    for path in sorted(directory.rglob("*")):
        rel = path.relative_to(directory).as_posix()
        snapshot[rel + "/" if path.is_dir() else rel] = (
            b"" if path.is_dir() else path.read_bytes()
        )
    return snapshot


def _dispatch_agenda(runtime: RuntimeCoordinator, payload: dict[str, object]):
    return runtime.dispatch(
        RuntimeCommand(
            name=CommandName.RECORDING_AGENDA,
            request_id="rec-agenda-1",
            payload=payload,
        )
    )


def _line(elapsed: float, text: str, **extra: object) -> dict[str, object]:
    return {
        "type": "transcript",
        "source": "mic",
        "elapsed": elapsed,
        "text": text,
        **extra,
    }


def _ev(
    entry_id: str, elapsed: float, available: bool, text: str | None
) -> dict[str, object]:
    return {
        "entry_id": entry_id,
        "elapsed": elapsed,
        "available": available,
        "text": text,
    }


def test_pure_projection_handles_missing_and_boundary_elapsed() -> None:
    assert project_recording_agenda(None, None, None) == {
        "present": False,
        "coverage_available": False,
        "items": [],
    }
    doc = {"schema": 1, "revision": 1, "items": [{"id": "a1", "text": "Topic"}]}
    cov = {
        "citations": {
            "a1": [
                {"entry_id": "line_1", "elapsed": 10.5, "seconds": 10.0},
                {"entry_id": "line_2", "elapsed": 20.51, "seconds": 10.0},
            ]
        }
    }
    proj = Projection(
        lines=(
            _Line("line_1", "mic", "Exact boundary", 10.0),
            _Line("line_2", "mic", "Outside boundary", 20.0),
        ),
        speakers={"line_1": "s1", "line_2": "s1"},
        parents={"line_1": "line_1", "line_2": "line_2"},
    )
    out = project_recording_agenda(doc, cov, proj)
    assert out["present"] is True and out["coverage_available"] is True
    assert out["items"][0]["evidence"] == [
        _ev("line_1", 10.5, True, "Exact boundary"),
        _ev("line_2", 20.51, False, None),
    ]
    assert out["items"][0]["cited_count"] == 1
    assert out["items"][0]["seconds"] == 10.0
    assert out["items"][0]["state"] == "mentioned"


def test_no_agenda_and_empty_agenda_return_not_present(tmp_path: Path) -> None:
    rec_missing = _make_recording(tmp_path, "2026-12-20_10-00-00_missing", lines=[])
    rec_empty = _make_recording(tmp_path, "2026-12-20_10-05-00_empty", lines=[])
    AgendaStore(rec_empty).replace({"items": []}, expected_revision=0)
    before_missing = _snapshot_tree(rec_missing)
    before_empty = _snapshot_tree(rec_empty)

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        for address in (rec_missing.name, rec_empty.name):
            reply = _dispatch_agenda(runtime, {"address": address})
            assert reply.ok, reply.error
            assert reply.command == "recording_agenda"
            assert reply.payload == {
                "present": False,
                "coverage_available": False,
                "items": [],
            }
    finally:
        runtime.shutdown()

    assert _snapshot_tree(rec_missing) == before_missing
    assert _snapshot_tree(rec_empty) == before_empty


def test_states_manual_marks_ordering_and_exact_keys(tmp_path: Path) -> None:
    session = _make_recording(
        tmp_path,
        "2026-12-20_10-10-00_states",
        lines=[
            _line(10.0, "Budget line one."),
            _line(20.0, "Budget line two."),
            _line(30.0, "Budget line three."),
            _line(45.0, "Brief hiring mention."),
        ],
    )
    AgendaStore(session).replace(
        {
            "items": [
                {"id": "i_disc", "text": "Budget", "priority": True, "manual": None},
                {"id": "i_ment", "text": "Hiring", "priority": False, "manual": None},
                {"id": "i_done", "text": "Signoff", "priority": True, "manual": "done"},
                {"id": "i_open", "text": "Risks", "priority": False, "manual": "open"},
            ]
        },
        expected_revision=0,
    )
    CoverageStore(session).add_citations(
        {
            "i_disc": [
                {"entry_id": "line_3", "elapsed": 30.0, "seconds": 8.0},
                {"entry_id": "line_1", "elapsed": 10.0, "seconds": 7.0},
                {"entry_id": "line_2", "elapsed": 20.0, "seconds": 6.0},
            ],
            "i_ment": [{"entry_id": "line_4", "elapsed": 45.2, "seconds": 5.0}],
        }
    )

    before = _snapshot_tree(session)
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        reply = _dispatch_agenda(runtime, {"address": session.name})
        assert reply.ok, reply.error
        assert set(reply.payload.keys()) == {"present", "coverage_available", "items"}
        assert reply.payload["present"] is True
        assert reply.payload["coverage_available"] is True

        items = {item["id"]: item for item in reply.payload["items"]}
        for item in items.values():
            assert set(item.keys()) == {
                "id",
                "text",
                "priority",
                "manual",
                "state",
                "seconds",
                "cited_count",
                "evidence",
            }
            for ev in item["evidence"]:
                assert set(ev.keys()) == {"entry_id", "elapsed", "available", "text"}

        assert items["i_disc"]["state"] == "discussed"
        assert items["i_disc"]["seconds"] == 21.0
        assert items["i_disc"]["cited_count"] == 3
        assert items["i_disc"]["evidence"] == [
            _ev("line_1", 10.0, True, "Budget line one."),
            _ev("line_2", 20.0, True, "Budget line two."),
            _ev("line_3", 30.0, True, "Budget line three."),
        ]

        assert items["i_ment"]["state"] == "mentioned"
        assert items["i_ment"]["seconds"] == 5.0
        assert items["i_ment"]["cited_count"] == 1
        assert items["i_ment"]["evidence"] == [
            _ev("line_4", 45.2, True, "Brief hiring mention.")
        ]

        assert items["i_done"]["manual"] == "done"
        assert items["i_done"]["state"] == "not_started"
        assert items["i_done"]["seconds"] == 0.0 and items["i_done"]["cited_count"] == 0

        assert items["i_open"]["manual"] == "open"
        assert items["i_open"]["state"] == "not_started"
        assert items["i_open"]["seconds"] == 0.0 and items["i_open"]["cited_count"] == 0
    finally:
        runtime.shutdown()

    assert _snapshot_tree(session) == before


def test_deleted_line_and_elapsed_mismatch_lower_state(tmp_path: Path) -> None:
    session = _make_recording(
        tmp_path,
        "2026-12-20_10-15-00_degrade",
        lines=[
            _line(10.0, "Kept discussion line."),
            _line(20.0, "Deleted by correction."),
            _line(30.0, "Shifted elapsed line."),
            _line(40.0, "Excluded via speaker op."),
        ],
    )
    AgendaStore(session).replace(
        {"items": [{"id": "a1", "text": "Roadmap", "priority": True}]},
        expected_revision=0,
    )
    CoverageStore(session).add_citations(
        "a1",
        [
            {"entry_id": "line_1", "elapsed": 10.5, "seconds": 8.0},
            {"entry_id": "line_2", "elapsed": 20.0, "seconds": 8.0},
            {"entry_id": "line_3", "elapsed": 30.6, "seconds": 8.0},
            {"entry_id": "line_4", "elapsed": 40.0, "seconds": 8.0},
        ],
    )
    exclude_op = {"op": "exclude", "op_id": "ex-1", "ts": 1.0, "entry_id": "line_4"}
    layout.SPEAKER_OPS.at(session).write_text(json.dumps(exclude_op) + "\n", "utf-8")

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        doc = runtime.document_store.load_document(session.name)
        line_2 = next(e for e in doc.entries if e.entry_id == "line_2")
        runtime.document_store.apply_edits(
            session.name,
            mutation_id="del-line-2",
            expected_revision=0,
            expected_source_sha256=doc.source_sha256,
            edits=[RecordingEntryEdit("line_2", line_2.source_digest, is_deleted=True)],
        )
        before = _snapshot_tree(session)

        reply = _dispatch_agenda(runtime, {"address": session.name})
        assert reply.ok, reply.error
        item = reply.payload["items"][0]
        assert reply.payload["coverage_available"] is True
        assert item["state"] == "mentioned"
        assert item["cited_count"] == 1
        assert item["seconds"] == 8.0
        assert item["evidence"] == [
            _ev("line_1", 10.5, True, "Kept discussion line."),
            _ev("line_2", 20.0, False, None),
            _ev("line_3", 30.6, False, None),
            _ev("line_4", 40.0, False, None),
        ]
    finally:
        runtime.shutdown()

    assert _snapshot_tree(session) == before


def test_split_parent_id_and_corrected_text_and_caps(tmp_path: Path) -> None:
    long_corrected = "Corrected " + ("z" * 600)
    words = [
        [0.0, 1.0, "Alpha"],
        [1.0, 2.0, "beta"],
        [2.0, 3.0, "gamma"],
        [3.0, 4.0, "delta"],
    ]
    session = _make_recording(
        tmp_path,
        "2026-12-20_10-20-00_split_corr",
        lines=[
            _line(10.0, "Alpha beta gamma delta", words=words),
            _line(25.0, "Original text before correction."),
        ],
    )
    split_op = {
        "op": "split",
        "op_id": "sp-1",
        "ts": 1.0,
        "entry_id": "line_1",
        "at_words": [2],
    }
    layout.SPEAKER_OPS.at(session).write_text(json.dumps(split_op) + "\n", "utf-8")
    AgendaStore(session).replace(
        {
            "items": [
                {"id": "a_split", "text": "Split parent item"},
                {"id": "a_corr", "text": "Corrected item"},
                {"id": "a_many", "text": "Many citations"},
            ]
        },
        expected_revision=0,
    )
    CoverageStore(session).add_citations(
        {
            "a_split": [{"entry_id": "line_1", "elapsed": 10.0, "seconds": 4.0}],
            "a_corr": [{"entry_id": "line_2", "elapsed": 25.0, "seconds": 5.0}],
            "a_many": [
                {"entry_id": f"m_{i:03d}", "elapsed": float(100 - i), "seconds": 1.0}
                for i in range(60)
            ],
        }
    )

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        doc = runtime.document_store.load_document(session.name)
        line_2 = next(e for e in doc.entries if e.entry_id == "line_2")
        runtime.document_store.apply_edits(
            session.name,
            mutation_id="edit-line-2",
            expected_revision=0,
            expected_source_sha256=doc.source_sha256,
            edits=[
                RecordingEntryEdit("line_2", line_2.source_digest, text=long_corrected)
            ],
        )
        before = _snapshot_tree(session)

        reply = _dispatch_agenda(runtime, {"address": session.name})
        assert reply.ok, reply.error
        items = {item["id"]: item for item in reply.payload["items"]}

        assert items["a_split"]["evidence"] == [
            _ev("line_1", 10.0, True, "Alpha beta gamma delta")
        ]
        assert items["a_split"]["state"] == "mentioned"
        assert items["a_split"]["cited_count"] == 1

        corr_ev = items["a_corr"]["evidence"]
        assert corr_ev == [_ev("line_2", 25.0, True, long_corrected[:500])]
        assert len(corr_ev[0]["text"]) == 500

        many_ev = items["a_many"]["evidence"]
        assert len(many_ev) == 50
        elapseds = [ev["elapsed"] for ev in many_ev]
        assert elapseds == sorted(elapseds) and elapseds[0] == 41.0
    finally:
        runtime.shutdown()

    assert _snapshot_tree(session) == before


def test_corrupt_agenda_returns_document_validation(tmp_path: Path) -> None:
    session = _make_recording(tmp_path, "2026-12-20_10-25-00_corrupt_agenda", lines=[])
    layout.AGENDA.at(session).write_bytes(b'{"schema": 1, "revision": 1, "items": [')
    before = _snapshot_tree(session)

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        reply = _dispatch_agenda(runtime, {"address": session.name})
        assert reply.ok is False
        assert reply.error_code is RuntimeErrorCode.DOCUMENT_VALIDATION
        assert runtime.state is RuntimeState.IDLE
    finally:
        runtime.shutdown()

    assert _snapshot_tree(session) == before


def test_corrupt_and_missing_coverage_return_items_unavailable(tmp_path: Path) -> None:
    rec_missing = _make_recording(
        tmp_path, "2026-12-20_10-30-00_no_cov", lines=[_line(5.0, "Hello")]
    )
    rec_corrupt = _make_recording(
        tmp_path, "2026-12-20_10-31-00_bad_cov", lines=[_line(5.0, "Hello")]
    )
    item_def = {"id": "a1", "text": "Topic", "priority": True, "manual": "done"}
    for rec in (rec_missing, rec_corrupt):
        AgendaStore(rec).replace({"items": [item_def]}, expected_revision=0)
    layout.AGENDA_COVERAGE.at(rec_corrupt).write_bytes(b"{broken json")
    before = (_snapshot_tree(rec_missing), _snapshot_tree(rec_corrupt))

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        for rec in (rec_missing, rec_corrupt):
            reply = _dispatch_agenda(runtime, {"address": rec.name})
            assert reply.ok, reply.error
            assert reply.payload == {
                "present": True,
                "coverage_available": False,
                "items": [
                    {
                        **item_def,
                        "state": "not_started",
                        "seconds": 0.0,
                        "cited_count": 0,
                        "evidence": [],
                    }
                ],
            }
    finally:
        runtime.shutdown()

    assert (_snapshot_tree(rec_missing), _snapshot_tree(rec_corrupt)) == before


def test_unreadable_transcript_preserves_unavailable_coverage_evidence(
    tmp_path: Path,
) -> None:
    session = _make_recording(
        tmp_path, "2026-12-20_10-35-00_bad_transcript", lines=[_line(12.0, "Hello")]
    )
    AgendaStore(session).replace(
        {"items": [{"id": "a1", "text": "Topic", "manual": "open"}]},
        expected_revision=0,
    )
    CoverageStore(session).add_citations(
        "a1",
        [
            {"entry_id": "line_2", "elapsed": 25.0, "seconds": 9.0},
            {"entry_id": "line_1", "elapsed": 12.0, "seconds": 12.0},
        ],
    )
    (session / "transcript.jsonl").write_bytes(b"{corrupt jsonl\n")
    before = _snapshot_tree(session)

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        reply = _dispatch_agenda(runtime, {"address": session.name})
        assert reply.ok, reply.error
        assert reply.payload == {
            "present": True,
            "coverage_available": False,
            "items": [
                {
                    "id": "a1",
                    "text": "Topic",
                    "priority": False,
                    "manual": "open",
                    "state": "not_started",
                    "seconds": 0.0,
                    "cited_count": 0,
                    "evidence": [
                        _ev("line_1", 12.0, False, None),
                        _ev("line_2", 25.0, False, None),
                    ],
                }
            ],
        }
    finally:
        runtime.shutdown()

    assert _snapshot_tree(session) == before


@pytest.mark.parametrize("hidden", [True, False], ids=["hidden", "flat"])
def test_hidden_and_flat_layouts_are_read_only(tmp_path: Path, hidden: bool) -> None:
    suffix = "hidden" if hidden else "flat"
    session = _make_recording(
        tmp_path,
        f"2026-12-20_10-40-00_{suffix}",
        hidden=hidden,
        lines=[_line(7.0, "Layout check line.")],
    )
    AgendaStore(session).replace(
        {"items": [{"id": "a1", "text": "Layout topic"}]}, expected_revision=0
    )
    CoverageStore(session).add_citations(
        "a1", [{"entry_id": "line_1", "elapsed": 7.0, "seconds": 4.0}]
    )
    before = _snapshot_tree(session)

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        reply = _dispatch_agenda(runtime, {"address": session.name})
        assert reply.ok, reply.error
        assert reply.payload["present"] is True
        assert reply.payload["coverage_available"] is True
        assert reply.payload["items"][0]["evidence"] == [
            _ev("line_1", 7.0, True, "Layout check line.")
        ]
    finally:
        runtime.shutdown()

    assert _snapshot_tree(session) == before


@pytest.mark.parametrize(
    "bad_payload",
    [
        {},
        {"address": ""},
        {"address": "   "},
        {"address": 42},
        {"address": None},
        {"session_id": "2026-12-20_10-45-00_rec"},
        {"address": "2026-12-20_10-45-00_rec", "extra": True},
    ],
)
def test_bad_payload_returns_invalid_command(
    tmp_path: Path, bad_payload: dict[str, object]
) -> None:
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        reply = _dispatch_agenda(runtime, bad_payload)
        assert reply.ok is False
        assert reply.error_code is RuntimeErrorCode.INVALID_COMMAND
        assert runtime.state is RuntimeState.IDLE
    finally:
        runtime.shutdown()


def test_large_agenda_shortens_evidence_to_fit_the_frame() -> None:
    def result(rows: int, chars: int) -> dict:
        evidence = [_ev(f"line_{i}", float(i), True, "é" * chars) for i in range(rows)]
        item = {"id": "a", "text": "Topic", "cited_count": rows, "evidence": evidence}
        return {
            "present": True,
            "coverage_available": True,
            "items": [{**item, "id": f"a{i}"} for i in range(40)],
        }

    small = result(2, 20)
    assert recording_agenda_mod._fit_to_frame(small) == small

    fitted = recording_agenda_mod._fit_to_frame(result(50, 500))
    size = len(
        json.dumps(fitted, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    assert size <= recording_agenda_mod.MAX_FRAME_BYTES - 4096
    assert [item["cited_count"] for item in fitted["items"]] == [50] * 40
    assert all(item["evidence"] for item in fitted["items"])


def test_missing_address_frame_budget_and_unexpected_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _make_recording(
        tmp_path, "2026-12-20_10-50-00_budget", lines=[_line(1.0, "Short line.")]
    )
    AgendaStore(session).replace(
        {"items": [{"id": "a1", "text": "Topic"}]}, expected_revision=0
    )

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    try:
        missing = _dispatch_agenda(runtime, {"address": "2026-12-20_00-00-00_missing"})
        assert missing.ok is False
        assert missing.error_code is RuntimeErrorCode.UNAVAILABLE

        traversal = _dispatch_agenda(runtime, {"address": "../escape"})
        assert traversal.ok is False
        assert traversal.error_code is RuntimeErrorCode.DOCUMENT_VALIDATION

        monkeypatch.setattr(recording_agenda_mod, "MAX_FRAME_BYTES", 32)
        over_cap = _dispatch_agenda(runtime, {"address": session.name})
        assert over_cap.ok is False
        assert over_cap.error_code is RuntimeErrorCode.DOCUMENT_CAPACITY

        def boom(*_args, **_kwargs):
            raise RuntimeError("unexpected failure")

        monkeypatch.setattr(recording_agenda_mod, "project_recording_agenda", boom)
        unexpected = _dispatch_agenda(runtime, {"address": session.name})
        assert unexpected.ok is False
        assert unexpected.error_code is RuntimeErrorCode.UNAVAILABLE
        assert runtime.state is RuntimeState.IDLE
    finally:
        runtime.shutdown()


def test_bridge_advertises_recording_agenda_v1_and_serves_command(
    tmp_path: Path,
) -> None:
    session = _make_recording(
        tmp_path, "2026-12-20_11-00-00_bridge", lines=[_line(15.0, "Bridge line.")]
    )
    AgendaStore(session).replace(
        {"items": [{"id": "a1", "text": "Bridge topic", "priority": True}]},
        expected_revision=0,
    )
    CoverageStore(session).add_citations(
        "a1", [{"entry_id": "line_1", "elapsed": 15.0, "seconds": 6.0}]
    )
    before = _snapshot_tree(session)

    runtime = RuntimeCoordinator(capture=_BridgeCapture(), recordings_root=tmp_path)
    server_sock, client = socket.socketpair()
    server = NativeBridgeServer(
        tmp_path / "rec-agenda.sock",
        runtime=runtime,
        handshake_timeout=2.0,
        idle_timeout=5.0,
    )
    thread = threading.Thread(
        target=server.serve_connection, args=(server_sock,), daemon=True
    )
    thread.start()
    client.settimeout(3.0)
    try:
        client.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "versions": [BRIDGE_VERSION],
                    "recording_document_versions": [1, 2, 3, 4],
                    "type": "hello",
                }
            )
        )
        ack = recv_frame(client)
        assert ack["type"] == "hello_ack"
        assert "recording_agenda_v1" in ack["capabilities"]

        client.sendall(
            encode_frame(
                {
                    "protocol": BRIDGE_PROTOCOL,
                    "version": BRIDGE_VERSION,
                    "type": "command",
                    "command": "recording_agenda",
                    "request_id": "ra-1",
                    "recording_document_epoch": ack["recording_document_epoch"],
                    "payload": {"address": session.name},
                }
            )
        )
        reply = recv_until(
            client,
            lambda f: f.get("type") == "response" and f.get("request_id") == "ra-1",
        )
        assert reply["ok"] is True, reply
        assert reply["command"] == "recording_agenda"
        assert reply["payload"]["present"] is True
        assert reply["payload"]["coverage_available"] is True
        assert reply["payload"]["items"][0]["state"] == "mentioned"
    finally:
        client.close()
        server.close()
        thread.join(timeout=2.0)
        runtime.shutdown()

    assert _snapshot_tree(session) == before
