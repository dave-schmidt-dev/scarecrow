"""The incremental live path equals a full recompute and costs the same per event.

AUDIT2-20261018-LIVE-PERF: the publisher used to re-parse and re-project the
whole live prefix per event. These tests drive long synthetic recordings
through the incremental path and compare it with the full canonical
projection (and with the pre-change machine stream) step by step.
"""

import json
import random

import pytest

from scarecrow import live_projection_index as index_module
from scarecrow import recording_machine_projection as machine_module
from scarecrow.batch_jobs.turn_clock import span_map_for_recording
from scarecrow.recording_document import DocumentCapacityError
from scarecrow.recording_document_live import LiveRecording, LiveTurn
from scarecrow.recording_document_projection import projection_delta
from scarecrow.recording_machine_projection import MachineStream, _size
from scarecrow.source_span_buffer import FrozenSpanMap, unknown_span
from scarecrow.transcript_projection import MAX_DELTA_ENTRIES, LiveTranscriptProjector
from tests._machine_stream_reference import ReferenceMachineStream
from tests.test_recording_document_live import RID, clock

MAPS = [
    span_map_for_recording(
        FrozenSpanMap(unknown_span(1024 * (n + 1), 48000, 1).envelopes), RID
    )
    for n in range(3)
]


class ReferenceProjector:
    """The pre-change projector: full projection and full diff per event."""

    def __init__(self, live):
        self.live, self._last = live, None

    def _emit(self, receipt):
        current = self.live.project()
        delta = projection_delta(self._last, current, MAX_DELTA_ENTRIES)
        while len(json.dumps(delta).encode()) > 64 * 1024 and delta["changed"]:
            delta["changed"] = delta["changed"][: len(delta["changed"]) // 2]
            delta["truncated"] = True
        if not delta["truncated"]:
            self._last = current
        delta.update(
            status=receipt.status,
            generation=self.live.generation,
            count=receipt.count,
            prefix_digest=receipt.prefix_digest,
            suppressed=list(receipt.suppressed),
        )
        return delta

    def append(self, turn, **guards):
        return self._emit(self.live.append_turn(turn, **guards))

    def update(self, turn_id, fields, *, generation):
        return self._emit(
            self.live.machine_update(turn_id, fields, generation=generation)
        )

    def resync(self):
        self._last = self.live.project()
        return self._last


def _transcript(rng, i):
    if rng.random() < 0.05:  # identical content repeats: same event digest
        return {"type": "transcript", "text": "yeah"}
    words = [
        [i + w * 0.3, i + w * 0.3 + 0.25, f"w{w}"] for w in range(rng.randrange(6))
    ]
    event = {
        "type": "transcript",
        "text": rng.choice(["one two", "café crème", "turn", "a b c"]) + f" {i}",
        "elapsed": float(i),
        "source": rng.choice(["mic", "sys"]),
        "timestamp": f"10:{i // 60 % 60:02d}:{i % 60:02d}",
    }
    if words:
        event["words"] = words
    if rng.random() < 0.2:
        event["speaker"] = rng.choice(["Ann", "Bo"])
    return event


class Driver:
    """Feeds one random operation sequence to one or more live projectors."""

    def __init__(self, seed, projectors, *, rare=0.0):
        self.rng, self.projectors, self.rare = random.Random(seed), projectors, rare
        self.annotations, self.operations, self.revision = [], 0, 0

    @property
    def live(self):
        return self.projectors[0].live

    def _turn(self, event, raw=None):
        i = self.live.count
        data = (
            raw
            if raw is not None
            else (json.dumps(event, ensure_ascii=False) + "\n").encode()
        )
        return LiveTurn(f"line-{i}", event, raw=data)

    def _all(self, call):
        results = [call(p) for p in self.projectors]
        return results

    def append(self, event, raw=None):
        turn = self._turn(event, raw)
        return self._all(
            lambda p: p.append(
                turn,
                generation=p.live.generation,
                expected_count=p.live.count,
                expected_prefix_digest=p.live.prefix_digest,
            )
        )

    def update(self, turn_id, fields):
        return self._all(
            lambda p: p.update(turn_id, fields, generation=p.live.generation)
        )

    def step(self):
        rng, i = self.rng, self.live.count
        if self.rare and rng.random() < self.rare:
            return self._rare()
        roll = rng.random()
        if roll < 0.55:
            return self.append(_transcript(rng, i))
        if roll < 0.58:
            return self.append({"type": "segment_boundary"})
        if roll < 0.60:
            return self.append({"type": "session_status", "state": "running"})
        turn = f"line-{rng.randrange(max(1, i - 8), i) if i > 1 else 0}"
        if i == 0:
            return self.append(_transcript(rng, i))
        if rng.random() < 0.1:
            turn = f"line-{rng.randrange(i)}"  # an old turn, far from the tail
        fields = rng.choice(
            [
                {"span_map": rng.choice(MAPS)},
                {"text": f"asr {rng.randrange(4)}"},
                {"visible": rng.random() < 0.7},
                {"speaker": rng.choice(["Machine", "Other"])},
                {"status": "final"},
                {"text": "both", "speaker": "Machine"},
            ]
        )
        return self.update(turn, fields)

    def _rare(self):
        rng = self.rng
        kind = rng.choice(["note", "edit", "delete", "human", "resync", "blank"])
        if kind == "note" or (kind in {"edit", "delete"} and not self.annotations):
            aid = f"a{len(self.annotations)}"
            self.annotations.append(aid)
            return self.append(
                {
                    "type": "note",
                    "annotation_id": aid,
                    "tag": "NOTE",
                    "text": f"note {aid}",
                }
            )
        if kind in {"edit", "delete"}:
            self.operations += 1
            event = {
                "type": f"annotation_{'update' if kind == 'edit' else 'delete'}",
                "annotation_id": rng.choice(self.annotations),
                "operation_id": f"op{self.operations}",
            }
            if kind == "edit":
                event["text"] = f"edited {self.operations}"
            return self.append(event)
        if kind == "blank":
            return self.append({}, raw=b"\n")
        if kind == "resync":
            return self._all(lambda p: p.resync())
        return self._human()

    def _human(self, wide=False):
        """Adopt human corrections and voice overrides on random entries."""
        rng = self.rng
        entries = [e for e in self.live.project()["entries"] if e["line_index"] >= 0]
        transcripts = [e for e in entries if e["entry_type"] == "transcript"]
        if not transcripts:
            return None
        corrections, voices = {}, {}
        for entry in rng.sample(
            transcripts, min(len(transcripts), rng.randrange(1, 4))
        ):
            corrections[entry["entry_id"]] = {
                "text": f"human {entry['entry_id']}",
                "is_deleted": rng.random() < 0.3,
                "line_index": entry["line_index"],
                "source_digest": entry["source_digest"],
            }
        # Wide voice decisions touch more entries than one delta carries.
        for entry in rng.sample(
            transcripts, min(len(transcripts), 100 if wide else rng.choice([1, 2, 80]))
        ):
            voices[entry["entry_id"]] = {
                "recording_id": RID,
                "run_id": "r",
                "segment_id": "1",
                "source": "mic",
                "cluster_label": "A",
                "name": rng.choice(["Human", "Guest"]),
                "remember": False,
                "provenance": "human",
                "entry_id": entry["entry_id"],
                "confirm_whole_entry": True,
            }
        corrections["side_1"] = {
            "text": "sidecar note",
            "is_deleted": False,
            "line_index": -1,
            "source_digest": "",
            "is_sidecar_addition": True,
            "entry_type": "note",
            "source": "sidecar",
            "tag": "NOTE",
        }
        self.revision += 1
        for projector in self.projectors:
            projector.live.set_human_state(self.revision, corrections, voices)
        return None


def _wire(delta):
    return json.dumps(delta, sort_keys=True)


def test_dense_mixed_sequence_matches_reference_delta_for_delta():
    fast = LiveTranscriptProjector(LiveRecording(RID))
    reference = ReferenceProjector(LiveRecording(RID))
    driver = Driver(11, [fast, reference], rare=0.08)
    for _ in range(700):
        results = driver.step()
        if results is None:
            continue
        mine, theirs = results
        assert _wire(mine) == _wire(theirs)
    driver._human(wide=True)  # more changed entries than one delta carries
    mine, theirs = driver.update("line-1", {"status": "wide"})
    assert _wire(mine) == _wire(theirs) and mine["truncated"]
    mine, theirs = driver.update("line-2", {"text": "after truncation"})
    assert _wire(mine) == _wire(theirs) and mine["truncated"]
    assert _wire(fast.resync()) == _wire(reference.resync())
    mine, theirs = driver.update("line-2", {"text": "after resync"})
    assert _wire(mine) == _wire(theirs) and not mine["truncated"]
    assert fast.live.project() == reference.live.project()


def _apply(mirror, order, delta):
    """The Swift mirror's delta application (ScarecrowLiveMirror.applyDelta)."""
    for value in delta["changed"]:
        if value["entry_id"] not in mirror:
            order.append(value["entry_id"])
        mirror[value["entry_id"]] = value
    for entry_id in delta["removed"]:
        mirror.pop(entry_id, None)
    order[:] = [k for k in order if k in mirror]


def test_long_transcript_matches_full_recompute():
    projector = LiveTranscriptProjector(LiveRecording(RID))
    driver = Driver(5, [projector], rare=0.004)
    mirror, order, digest, checked = {}, [], None, 0
    while projector.live.count < 2400:
        results = driver.step()
        if results is None:
            continue
        (result,) = results
        if "changed" not in result:  # a resync: the consumer re-reads the document
            full = result
            mirror = {v["entry_id"]: v for v in full["entries"]}
            order = [v["entry_id"] for v in full["entries"]]
            digest = full["projection_digest"]
            continue
        if result["truncated"]:
            full = projector.resync()
            mirror = {v["entry_id"]: v for v in full["entries"]}
            order = [v["entry_id"] for v in full["entries"]]
            digest = full["projection_digest"]
            continue
        assert result["base_projection_digest"] == digest
        _apply(mirror, order, result)
        digest = result["projection_digest"]
        if projector.live.count % 97 == 0 or projector.live.count > 2390:
            full = projector.live.project()
            assert digest == full["projection_digest"]
            # The consumer appends new ids, so a sidecar addition can sit
            # before later lines there; values and source order must match.
            assert mirror == {v["entry_id"]: v for v in full["entries"]}
            source = [k for k in order if mirror[k]["line_index"] >= 0]
            expected = [v for v in full["entries"] if v["line_index"] >= 0]
            assert source == [v["entry_id"] for v in expected]
            checked += 1
    assert checked >= 20


def test_index_survives_replay_restore_and_tail_recovery():
    live = LiveRecording(RID)
    projector = LiveTranscriptProjector(live)
    driver = Driver(3, [projector])
    for _ in range(300):
        driver.step()
    restored = LiveRecording.restore(
        json.loads(json.dumps(live.checkpoint())), live.source_bytes()
    )
    assert (
        restored.projection_index().projection_digest()
        == live.project()["projection_digest"]
    )
    keep = b"".join(live._lines[:150])
    assert live.reconcile_tail(keep, recover=True).startswith("recovered:")
    assert (
        live.projection_index().projection_digest()
        == live.project()["projection_digest"]
    )


def test_index_rebuild_self_check_falls_back_to_full_rebuilds(monkeypatch):
    live = LiveRecording(RID)
    projector = LiveTranscriptProjector(live)
    driver = Driver(9, [projector])
    for _ in range(40):
        driver.step()
    monkeypatch.setattr(index_module, "_sha", lambda text: "0" * 64)
    live.drop_projection_index()
    index = live.projection_index()
    assert index.static
    assert index.projection_digest() == live.project()["projection_digest"]
    driver.step()  # a static index is dropped and rebuilt, never extended
    assert (
        live.projection_index().projection_digest()
        == live.project()["projection_digest"]
    )


def _machine_state(stream):
    return (
        stream.revision,
        stream.compacted_revision,
        json.dumps(stream.deltas),
        json.dumps(list(stream.checkpoint.items())),
        json.dumps(list(stream._effective.items())),
    )


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_machine_stream_matches_frozen_reference(seed):
    rng = random.Random(seed)
    kwargs = dict(recording_id=RID, delta_bytes=1500, max_bytes=6000)
    mine, theirs = MachineStream(**kwargs), ReferenceMachineStream(**kwargs)
    refused = 0
    for i in range(1500):
        turn = f"t{rng.randrange(min(i + 1, 30))}"
        fields = rng.choice(
            [
                {"span_map": rng.choice(MAPS)},
                {"text": f"x{rng.randrange(5)}"},
                {"visible": rng.random() < 0.5},
                {"speaker": rng.choice(["S1", "S2"])},
                {"status": "ok"},
                {"clock": clock(rng.randrange(4))},
                {"span_map": rng.choice(MAPS), "text": f"y{i}"},
                {"text": "z" * rng.choice([10, 7000])},
            ]
        )
        outcome = []
        for stream in (mine, theirs):
            try:
                outcome.append(stream.update(turn, fields))
            except DocumentCapacityError:
                outcome.append("refused")
        assert outcome[0] == outcome[1], i
        refused += outcome[0] == "refused"
        assert _machine_state(mine) == _machine_state(theirs), i
        staged = 2 + mine._checkpoint_total + max(len(mine.checkpoint) - 1, 0)
        assert staged == _size(mine.checkpoint), i
        if i % 250 == 249:
            keep = set(rng.sample(sorted(mine._effective), len(mine._effective) // 2))
            mine.retain(keep)
            theirs.retain(keep)
            replayed = MachineStream.replay(mine.to_state(), **{"recording_id": RID})
            assert replayed.effective() == mine.effective()
    assert refused


def _counting(monkeypatch):
    """Count Python-level work units: lines parsed, entries projected, bytes sized."""
    from scarecrow import (
        recording_document_io,
        recording_document_live,
        recording_document_projection,
    )

    work = {"parsed_lines": 0, "projected_entries": 0, "sized_bytes": 0, "hashed": 0}
    parse = recording_document_io.parse_source_entries
    project = recording_document_projection.project_recording_document
    size, sha = machine_module._size, index_module._sha

    def counted_parse(data):
        work["parsed_lines"] += len(data.splitlines())
        return parse(data)

    def counted_project(doc):
        work["projected_entries"] += len(doc.entries)
        return project(doc)

    def counted_size(value):
        result = size(value)
        work["sized_bytes"] += result
        return result

    def counted_sha(text):
        work["hashed"] += len(text)
        return sha(text)

    for module in (recording_document_io, recording_document_live, index_module):
        monkeypatch.setattr(module, "parse_source_entries", counted_parse)
    for module in (recording_document_projection, index_module):
        monkeypatch.setattr(module, "project_recording_document", counted_project)
    monkeypatch.setattr(machine_module, "_size", counted_size)
    monkeypatch.setattr(index_module, "_sha", counted_sha)
    feed = index_module._Lane._feed

    def counted_feed(state, seen, slots):
        slots = list(slots)
        work["hashed"] += sum(len(s) for s in slots)
        return feed(state, seen, slots)

    monkeypatch.setattr(index_module._Lane, "_feed", staticmethod(counted_feed))
    return work


def test_per_event_work_is_flat_in_transcript_length(monkeypatch):
    from scarecrow.native_runtime.live_publication import LivePublisher

    publisher = LivePublisher(lambda **_: None)
    live = LiveRecording(RID)
    publisher.attach(live, RID)
    work = _counting(monkeypatch)
    samples = {}

    def event(i):
        words = [[i + w * 0.3, i + w * 0.3 + 0.25, f"w{w}"] for w in range(12)]
        return {
            "type": "transcript",
            "text": "w " * 12,
            "elapsed": float(i),
            "words": words,
        }

    for i in range(2400):
        ev = event(i)
        raw = (json.dumps(ev) + "\n").encode()
        before = dict(work)
        publisher.append(
            RID,
            LiveTurn(f"line-{i}", ev, raw=raw),
            generation=live.generation,
            expected_count=live.count,
            expected_prefix_digest=live.prefix_digest,
        )
        publisher.update(RID, f"line-{i}", {"span_map": MAPS[i % 3]}, generation=0)
        if i in (300, 1200, 2399):
            samples[i] = {k: work[k] - before[k] for k in work}
    early, middle, late = samples[300], samples[1200], samples[2399]
    for key in ("parsed_lines", "projected_entries"):
        assert early[key] == middle[key] == late[key], (key, samples)
    # Only id and revision digits grow (logarithmically).
    assert late["sized_bytes"] <= early["sized_bytes"] * 1.01, samples
    # The only length-dependent residue is one C-level hash of the sorted
    # visibility and segment members: bounded bytes per line, never a re-parse.
    assert late["hashed"] / 2400 < 120, samples
