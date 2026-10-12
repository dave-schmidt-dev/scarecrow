"""Independent bounded format reconnect events share the existing snapshot read."""

import json
from types import SimpleNamespace

import pytest

from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.live_summary_sections import _Line
from scarecrow.live_transcript_format import MAX_CACHE_BYTES, parse_format, windows
from scarecrow.native_runtime.live_summary_handler import handle_live_summary_snapshot
from scarecrow.runtime_protocol import EventName


def coordinator(path, events):
    return SimpleNamespace(
        _capture_session_id=lambda: str(path),
        _emit=lambda name, **payload: events.append((name, payload)),
    )


def cache(path):
    window = windows([_Line("a", "mic", "hello world", 0)], {}, {})[0]
    formatted = parse_format(json.dumps({"text": "Hello world."}), window)
    payload = dict(
        session_id=str(path),
        sequence=7,
        snapshot=True,
        windows=[formatted],
        removed=[],
        warnings=[],
    )
    (path / "live_transcript_format.json").write_text(json.dumps(payload))
    return payload


def test_reconnect_cache_is_separate_even_before_summary_exists(tmp_path):
    expected = cache(tmp_path)
    events = []
    assert handle_live_summary_snapshot(coordinator(tmp_path, events), {}) == {
        "ok": True,
        "revision": 0,
    }
    assert events == [(EventName.TRANSCRIPT_FORMAT, expected)]
    assert "sections" not in expected and "activity" not in expected


def test_existing_summary_response_and_revision_remain_compatible(tmp_path):
    cache(tmp_path)
    (tmp_path / "live_summary.json").write_text(
        json.dumps(
            {"schema": 2, "revision": 9, "sections": {"overview": "Summary only"}}
        )
    )
    events = []
    assert handle_live_summary_snapshot(coordinator(tmp_path, events), {}) == {
        "ok": True,
        "revision": 9,
    }
    assert [name for name, _ in events] == [
        EventName.TRANSCRIPT_FORMAT,
        EventName.LIVE_SUMMARY,
    ]
    assert events[-1][1]["sections"] == {"overview": "Summary only"}
    assert "windows" not in events[-1][1]


def test_capacity_or_wrong_session_cache_is_not_read_into_bridge(tmp_path):
    events = []
    (tmp_path / "live_transcript_format.json").write_text(
        "x" * (MAX_CACHE_BYTES + 8193)
    )
    assert (
        handle_live_summary_snapshot(coordinator(tmp_path, events), {})["revision"] == 0
    )
    assert not events
    payload = cache(tmp_path)
    payload["session_id"] = "different"
    (tmp_path / "live_transcript_format.json").write_text(json.dumps(payload))
    assert (
        handle_live_summary_snapshot(coordinator(tmp_path, events), {})["revision"] == 0
    )
    assert not events
    with pytest.raises(RuntimeCommandError):
        handle_live_summary_snapshot(
            coordinator(tmp_path, events), {"session_id": "/arbitrary"}
        )
    assert not events


def test_reconnect_does_not_reanimate_activity_from_stopped_sidecar(tmp_path):
    (tmp_path / "live_summary.json").write_text(
        json.dumps(
            {
                "schema": 2,
                "revision": 9,
                "updated_at": 100,
                "sections": {"overview": "Durable"},
                "activity": {
                    "phase": "inference",
                    "reason": "new_conversation",
                    "elapsed_seconds": 5,
                    "sampled_at": 100,
                },
            }
        )
    )
    events = []
    handle_live_summary_snapshot(coordinator(tmp_path, events), {})
    assert events[-1][1]["sections"] == {"overview": "Durable"}
    assert events[-1][1]["activity"] is None
