"""Full history partitioning and reconnect use the existing bridge command."""

import json
from types import SimpleNamespace

import pytest

from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.live_summary_transport import (
    MAX_SNAPSHOT_PARTS,
    SummaryTransportCapacityError,
    event_size,
    snapshot_parts,
)
from scarecrow.native_bridge.framing import (
    BRIDGE_PROTOCOL,
    MAX_FRAME_BYTES,
    encode_frame,
)
from scarecrow.native_runtime.live_summary_handler import handle_live_summary_snapshot
from scarecrow.runtime_protocol import EventName, RuntimeEvent, RuntimeState
from tests.test_live_summary import sections
from tests.test_live_summary_activity import bound


def payload(count=0):
    content = sections("Topic")
    content["key_points"] = [
        {"id": str(n), "text": "é🙂" * 60, "t": n} for n in range(count)
    ]
    content["action_items"] = [{"id": "commitment", "text": "Do this", "t": 4}]
    return {
        "session_id": "synthetic",
        "schema": 2,
        "revision": 42,
        "updated_at": 100,
        "status": "ok",
        "sections": content,
        "activity": None,
        "warnings": ["attribution_may_lag"],
    }


def join(parts):
    content = {"overview": parts[0]["sections"]["overview"]}
    for key in ("key_points", "decisions", "action_items", "open_questions"):
        content[key] = [item for part in parts for item in part["sections"][key]]
    return content


def test_normal_message_is_unchanged():
    original = payload(3)
    assert snapshot_parts(original) == [original]
    assert "summary_chunk" not in snapshot_parts(original)[0]


def test_whole_utf8_items_fit_actual_wire_envelope_and_keep_all_history():
    original = payload(5000)
    parts = snapshot_parts(original)
    assert 1 < len(parts) <= MAX_SNAPSHOT_PARTS
    assert join(parts) == original["sections"]
    assert parts[0]["warnings"] == original["warnings"]
    assert all("warnings" not in part for part in parts[1:])
    assert len({part["summary_chunk"]["snapshot_id"] for part in parts}) == 1
    for index, part in enumerate(parts):
        assert part["summary_chunk"]["index"] == index
        assert part["summary_chunk"]["count"] == len(parts)
        assert part["revision"] == original["revision"]
        assert part["activity"] is None
        assert event_size(part) <= MAX_FRAME_BYTES
        event = RuntimeEvent(
            sequence=10,
            name=EventName.LIVE_SUMMARY,
            state=RuntimeState.RECORDING,
            timestamp=100,
            payload=part,
        )
        assert (
            len(encode_frame({"protocol": BRIDGE_PROTOCOL, **event.to_message()}))
            <= MAX_FRAME_BYTES
        )
    # A second snapshot cannot accidentally combine with the previous transfer.
    assert (
        snapshot_parts(original)[0]["summary_chunk"]["snapshot_id"]
        != parts[0]["summary_chunk"]["snapshot_id"]
    )


def test_reconnect_snapshot_handler_emits_complete_history(tmp_path):
    original = payload(1200)
    original["session_id"] = str(tmp_path)
    (tmp_path / "live_summary.json").write_text(json.dumps(original))
    received = []
    coordinator = SimpleNamespace(
        _capture_session_id=lambda: str(tmp_path),
        _emit=lambda name, **part: received.append(part),
    )
    assert handle_live_summary_snapshot(coordinator, {}) == {"ok": True, "revision": 42}
    assert len(received) > 1
    assert join(received) == original["sections"]
    assert all(part["session_id"] == str(tmp_path) for part in received)


def test_oversized_single_item_is_visible_failure_and_never_trimmed(tmp_path):
    original = payload()
    original["sections"]["key_points"] = [{"text": "x" * MAX_FRAME_BYTES, "t": 0}]
    with pytest.raises(SummaryTransportCapacityError, match="item"):
        snapshot_parts(original)
    original["session_id"] = str(tmp_path)
    (tmp_path / "live_summary.json").write_text(json.dumps(original))
    received = []
    coordinator = SimpleNamespace(
        _capture_session_id=lambda: str(tmp_path),
        _emit=lambda name, **part: received.append(part),
    )
    with pytest.raises(RuntimeCommandError):
        handle_live_summary_snapshot(coordinator, {})
    assert received[0]["summary_transport_error"] == {
        "code": "capacity",
        "recovery": "live_summary_snapshot",
    }
    assert "sections" not in received[0]  # receiver must retain visible good content
    assert (
        json.loads((tmp_path / "live_summary.json").read_text())["sections"]
        == original["sections"]
    )


def test_publisher_retains_full_disk_history_and_writes_bounded_post_stop_seed(
    tmp_path,
):
    scheduler, _, _, _, events = bound(tmp_path)
    original = payload(2000)
    scheduler._stored_state = original["sections"]
    scheduler._publish(original["sections"], original["sections"], "ok")
    assert len(events) > 1
    assert join(events) == original["sections"]
    persisted = json.loads((tmp_path / "live_summary.json").read_text())
    assert persisted["stored_state"] == original["sections"]
    assert len((tmp_path / "live_summary_seed.json").read_bytes()) < 16000
    assert not list(tmp_path.glob(".live_seed-*.tmp"))
