"""Live delta publication and production AddressBook wiring (no capture)."""

import json

from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.recording_document_live import LiveRecording, LiveTurn
from scarecrow.runtime_protocol import EventName
from scarecrow.session.rename_handoff import AddressBook

RID = "rec-live"


def turn(i):
    return LiveTurn(
        f"t{i}",
        {"type": "transcript", "text": f"turn {i}", "elapsed": float(i)},
    )


def setup(tmp_path):
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    live = LiveRecording(RID)
    runtime.live_publisher.attach(live, RID)
    return runtime, live


def live_events(runtime):
    return [
        e.payload for e in runtime.drain_events() if e.name is EventName.RECORDING_LIVE
    ]


def append(runtime, live, i):
    return runtime.live_publisher.append(
        RID,
        turn(i),
        generation=0,
        expected_count=live.count,
        expected_prefix_digest=live.prefix_digest,
    )


def test_deltas_carry_seq_and_prefix_guards(tmp_path):
    runtime, live = setup(tmp_path)
    first = live.prefix_digest
    append(runtime, live, 0)
    append(runtime, live, 1)
    one, two = live_events(runtime)
    assert (one["seq"], two["seq"]) == (1, 2)
    assert one["base_prefix_digest"] == first and one["base_count"] == 0
    assert two["base_prefix_digest"] == one["prefix_digest"] and two["count"] == 2
    assert two["kind"] == "delta" and json.dumps(two)


def test_duplicate_stale_and_out_of_order_are_explicit_and_silent(tmp_path):
    runtime, live = setup(tmp_path)
    append(runtime, live, 0)
    runtime.drain_events()
    pub = runtime.live_publisher
    dup = pub.append(
        RID, turn(0), generation=0, expected_count=0, expected_prefix_digest="x"
    )
    assert dup["kind"] == "duplicate"
    stale = pub.append(
        RID, turn(1), generation=9, expected_count=1, expected_prefix_digest="x"
    )
    assert stale["reason"] == "stale_generation"
    gap = pub.append(
        RID, turn(5), generation=0, expected_count=4, expected_prefix_digest="x"
    )
    assert gap["reason"] == "out_of_order"
    changed = pub.append(
        RID, turn(6), generation=0, expected_count=1, expected_prefix_digest="bad"
    )
    assert changed["reason"] == "changed_prefix"
    assert live_events(runtime) == [] and live.count == 1


def test_machine_update_resync_and_rebind_advance_seq(tmp_path):
    runtime, live = setup(tmp_path)
    append(runtime, live, 0)
    runtime.live_publisher.update(RID, "t0", {"visible": False}, generation=0)
    runtime.live_publisher.resync(RID, "reconnect")
    runtime.live_publisher.rebind(RID, "renamed")
    events = live_events(runtime)
    assert [e["kind"] for e in events] == ["delta", "delta", "resync", "rebind"]
    assert [e["seq"] for e in events] == [1, 2, 3, 4]
    assert events[2]["reason"] == "reconnect" and events[3]["address"] == "renamed"
    assert events[1]["base_prefix_digest"] == events[1]["prefix_digest"]


def test_truncated_delta_is_flagged_and_bounded(tmp_path, monkeypatch):
    import scarecrow.transcript_projection as tp

    monkeypatch.setattr(tp, "MAX_DELTA_ENTRIES", 1)
    runtime, live = setup(tmp_path)
    for i in range(3):  # accepted behind the publisher's back
        live.append_turn(
            turn(i),
            generation=0,
            expected_count=live.count,
            expected_prefix_digest=live.prefix_digest,
        )
    runtime.live_publisher.update(RID, "t0", {"visible": True}, generation=0)
    event = live_events(runtime)[-1]
    assert len(event["delta"]["changed"]) <= 1
    assert event["delta"]["truncated"] is True


def test_production_binding_injects_address_book(tmp_path):
    owner = HeadlessCaptureExecutor()
    assert owner._address_book is None  # TUI/unbound path stays inline
    runtime = RuntimeCoordinator(capture=owner, recordings_root=tmp_path)
    book = owner._address_book
    assert isinstance(book, AddressBook) and book.root == tmp_path.resolve()
    (tmp_path / "a").mkdir()
    book.register(RID, "a")
    runtime.live_publisher.attach(LiveRecording(RID), "a")
    receipt = book.handoff(RID, "b")
    assert receipt.status == "renamed"
    rebinds = [e for e in live_events(runtime) if e["kind"] == "rebind"]
    assert rebinds and rebinds[0]["address"] == "b"
    assert (tmp_path / "b").is_dir() and not (tmp_path / "a").exists()
