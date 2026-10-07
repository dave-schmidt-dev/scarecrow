"""Live delta adapter: bounded, canonical-API-only publication."""

import pytest

from scarecrow.recording_document_live import (
    LiveRecording,
    LiveTurn,
    OutOfOrderError,
    StaleGenerationError,
)
from scarecrow.transcript_projection import MAX_DELTA_ENTRIES, LiveTranscriptProjector


def turn(i):
    return LiveTurn(f"t{i}", {"type": "transcript", "text": f"turn {i}"}, None)


def guards(live):
    return dict(
        generation=live.generation,
        expected_count=live.count,
        expected_prefix_digest=live.prefix_digest,
    )


def test_delta_chain_is_canonical_and_bounded():
    live = LiveRecording("synthetic")
    projector = LiveTranscriptProjector(live)
    first = projector.append(turn(0), **guards(live))
    assert first["status"] == "accepted" and len(first["changed"]) == 1
    assert first["base_projection_digest"] is None
    second = projector.append(turn(1), **guards(live))
    assert second["base_projection_digest"] == first["projection_digest"]
    assert [v["entry_id"] for v in second["changed"]] == ["line_1"]
    update = projector.update("t0", {"text": "revised"}, generation=0)
    assert [v["text"] for v in update["changed"]] == ["revised"]
    assert update["projection_digest"] == live.project()["projection_digest"]
    dup = projector.append(turn(1), **guards(live))
    assert dup["status"] == "duplicate" and dup["changed"] == []


def test_oversized_delta_truncates_and_requires_resync():
    live = LiveRecording("synthetic")
    for i in range(MAX_DELTA_ENTRIES + 10):
        live.append_turn(turn(i), **guards(live))
    projector = LiveTranscriptProjector(live)
    delta = projector.update("t0", {"status": "x"}, generation=0)
    assert delta["truncated"] and len(delta["changed"]) <= MAX_DELTA_ENTRIES
    full = projector.resync()
    assert len(full["entries"]) == MAX_DELTA_ENTRIES + 10
    nxt = projector.update("t1", {"text": "y"}, generation=0)
    assert not nxt["truncated"] and len(nxt["changed"]) == 1


def test_rejections_publish_no_delta():
    live = LiveRecording("synthetic")
    projector = LiveTranscriptProjector(live)
    with pytest.raises(StaleGenerationError):
        projector.append(turn(0), **{**guards(live), "generation": 3})
    with pytest.raises(OutOfOrderError):
        projector.update("t0", {"text": "x"}, generation=0)
    assert live.count == 0
