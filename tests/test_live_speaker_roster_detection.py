"""Roster-mode live speaker detection: clusters, binds, inheritance, picks.

Synthetic members only: A speaks on the mic, B and C on the system source.
Vectors come from ``FakeEmbedder``; jobs run through ``_process`` on the test
thread so every assertion sees a settled journal.
"""

from __future__ import annotations

import json

import numpy as np
import pytest

import scarecrow.live_speaker_roster_detection as roster_detection
from scarecrow.batch_jobs.turn_clock import DETECTION_PCM_SECONDS
from scarecrow.live_speaker_changes import (
    SPLIT_HOP_SECONDS,
    SPLIT_MAX_WINDOWS,
    SPLIT_WINDOW_SECONDS,
)
from scarecrow.live_speaker_detection import SPLIT_MIN_LINE_SECONDS
from scarecrow.live_speaker_labels import (
    append_op,
    fold,
    read_ops,
)
from scarecrow.live_speaker_roster import current_members, roster_op_from_names
from scarecrow.live_speaker_roster_detection import is_removed
from scarecrow.recording_document import RecordingDocumentError
from scarecrow.speaker_library import SpeakerLibrary
from tests._live_speaker_roster_rig import (
    EVIDENCE_NOTICE,
    ROSTER,
    A,
    B,
    C,
    Item,
    Rig,
    _make_rig,  # noqa: F401 - registers the shared pytest fixture
    build_script,
    truth_ok,
    words,
)
from tests.test_live_speaker_detection import (
    RATE,
    FakeEmbedder,
    detector,
    detects,
    library_with,
    run,
    tone,
    unit,
    wait_for,
)


def preroster_label(tmp_path, items):
    """One open-set label of the sys default that the old gate would honor."""
    entries = [(item.entry_id, item.source) for item in items]
    append_op(
        tmp_path,
        {"op": "label", "speaker_id": "ls:sys", "name": "Guest"},
        entries=entries,
    )


@pytest.mark.parametrize("library", ["none", "empty"])
def test_script_resolves_every_entry_to_a_member(tmp_path, make_rig, library):
    items = build_script(330)
    preroster_label(tmp_path, items)
    lib = SpeakerLibrary.load(tmp_path / "empty.json") if library == "empty" else None
    r = make_rig(items, library=lib)
    r.feed()
    ops = r.ops()
    state = r.fold()
    assert len(state.assignments) == len(items)
    assert set(state.assignments.values()) <= {A, B, C}  # 100% members
    assert list(state.speakers) == [A, B, C]
    assert all(
        info["roster"] and not info["provisional"] for info in state.speakers.values()
    )
    text = json.dumps(ops)
    assert "ls:unknown" not in text and "provisional" not in text
    assert "promotion" not in text
    assert state.human_entries == frozenset()
    assert not [o for o in ops if o["op"] in {"split", "unsplit"}]
    embedded = [i for i in items if i.vector is not None]
    probe_windows = sum(
        min(
            SPLIT_MAX_WINDOWS,
            int((len(i.pcm) / RATE - SPLIT_WINDOW_SECONDS) // SPLIT_HOP_SECONDS) + 1,
        )
        for i in embedded
        if i.words is not None
        and len(i.words) >= 2
        and SPLIT_MIN_LINE_SECONDS <= len(i.pcm) / RATE < DETECTION_PCM_SECONDS
    )
    assert len(r.embedder.windows) == len(embedded) + probe_windows
    assert any(len(i.pcm) == 4 * RATE for i in embedded)
    detects = {op["entry_id"]: op for op in r.detects()}
    assert set(detects) == {i.entry_id for i in items if i.kind != "silent"}
    clusters = {}
    for item in items:
        if item.entry_id in detects:
            clusters.setdefault(item.source, set()).add(
                detects[item.entry_id]["cluster"]
            )
    assert len(clusters["mic"]) == 1 and len(clusters["sys"]) == 2
    binds = {op["cluster"]: op["member"] for op in ops if op["op"] == "bind"}
    assert all(op["by"] == "auto" for op in ops if op["op"] == "bind")
    # C spoke first on sys and no library evidence: roster order binds it to B.
    assert binds == {"c:mic:1": A, "c:sys:1": B, "c:sys:2": C}


def test_short_and_low_margin_lines_inherit_the_previous_cluster(tmp_path, make_rig):
    items = build_script(330)
    r = make_rig(items)
    r.feed()
    last: dict[str, str] = {}
    checked = set()
    kind = {item.entry_id: item for item in items}
    for op in r.detects():
        item = kind[op["entry_id"]]
        if item.kind in {"one_word", "brief", "mixed"}:
            assert op["cluster"] == last[item.source], item.entry_id
            checked.add(item.kind)
        last[item.source] = op["cluster"]
    assert checked == {"one_word", "brief", "mixed"}
    # the silent line has no detect; the fold falls back to the previous member
    silent = next(i for i in items if i.kind == "silent")
    previous = items[items.index(silent) - 2]  # previous sys line
    state = r.fold()
    assert state.assignments[silent.entry_id] == state.assignments[previous.entry_id]


def faint_voice(voice: int, n: int, share: float) -> np.ndarray:
    """Line ``n`` of ``voice``: two lines of one voice sit at cosine ~``share``."""
    vec = np.zeros(256)
    vec[voice], vec[20 + n] = np.sqrt(share), np.sqrt(1 - share)
    return vec


def test_five_faint_voices_each_get_a_cluster_under_a_five_member_pool(
    tmp_path, make_rig
):
    """Same-voice lines near cosine 0.5 must not fill the pool with duplicates."""
    order = [0, 1, 0, 1, 0, 1, 2, 3, 4, 2, 3, 4, 2, 3, 4, 0, 1, 2, 3, 4]
    shares = (0.48, 0.5, 0.52, 0.5, 0.49)
    vectors = [faint_voice(v, n, shares[n % 5]) for n, v in enumerate(order)]
    sims = np.array(vectors) @ np.array(vectors).T
    same = np.array(order)[:, None] == np.array(order)[None, :]
    off = ~np.eye(len(order), dtype=bool)
    assert sims[same & off].min() > 0.47 and sims[same & off].max() < 0.53
    assert sims[~same].max() < 0.2
    items = [
        Item(f"line_{n:03d}", "sys", str(v), "normal", tone(2), words(6), vec)
        for n, (v, vec) in enumerate(zip(order, vectors, strict=True))
    ]
    r = make_rig(items, roster=False)
    r.set_roster([(name, "sys") for name in "ABCDE"])
    r.feed()
    by_voice: dict[str, set[str]] = {}
    by_cluster: dict[str, set[str]] = {}
    for op in r.detects():
        voice = items[int(op["entry_id"].split("_")[1])].voice
        by_voice.setdefault(voice, set()).add(op["cluster"])
        by_cluster.setdefault(op["cluster"], set()).add(voice)
    assert {v: len(c) for v, c in by_voice.items()} == {str(v): 1 for v in range(5)}
    assert all(len(voices) == 1 for voices in by_cluster.values())
    assignments = r.fold().assignments
    members = {
        v: {assignments[i.entry_id] for i in items if i.voice == v} for v in by_voice
    }
    assert all(len(m) == 1 for m in members.values())
    assert len({next(iter(m)) for m in members.values()}) == 5  # one member per voice


@pytest.mark.parametrize("sys_members", [2, 3])
def test_a_line_resembling_no_cluster_does_not_inherit_the_previous_one(
    tmp_path, make_rig, sys_members
):
    """A low-similarity line is not ambiguous inheritance evidence."""
    probe = np.zeros(256)
    probe[1], probe[50] = 0.03, np.sqrt(1 - 0.03**2)  # 0.03 to cluster 1, 0 to 2
    if sys_members == 2:
        # At capacity, preserve this test's forced-nearest intent above the new
        # placeholder threshold while remaining below the unchanged join bar.
        probe[1], probe[50] = 0.35, np.sqrt(1 - 0.35**2)
    items = [
        Item(f"line_{n}", "sys", "?", "normal", tone(2), words(6), vector)
        for n, vector in ((1, unit(1)), (2, unit(2)), (3, probe))
    ]
    r = make_rig(items, roster=False)
    r.set_roster([("A", "mic"), *[(name, "sys") for name in "BCD"[:sys_members]]])
    r.feed()
    last = r.detects()[-1]
    assert [o["cluster"] for o in r.detects()[:2]] == ["c:sys:1", "c:sys:2"]
    assert last["cluster"] != "c:sys:2"  # the previous cluster, similarity 0
    assert r.state.roster.vectors["line_3"].reliable  # a vector placed it
    if sys_members == 3:  # capacity left: a new voice opens a cluster
        assert last["cluster"] == "c:sys:3" and last["confidence"] == 1.0
        assert [o["cluster"] for o in r.ops() if o["op"] == "bind"][-1] == "c:sys:3"
    else:  # at capacity: forced into the nearest cluster, at its real similarity
        assert last["cluster"] == "c:sys:1"
        assert last["confidence"] == pytest.approx(0.35, abs=1e-3)


def test_library_evidence_orders_new_clusters_and_none_tier_is_ignored(
    tmp_path, make_rig
):
    items = build_script(60)
    lib = library_with(tmp_path, "C", unit(2))
    r = make_rig(items, library=lib)
    r.feed()
    binds = {o["cluster"]: o["member"] for o in r.ops() if o["op"] == "bind"}
    assert binds["c:sys:1"] == C  # C spoke first and the library knows C
    assert binds["c:sys:2"] == B
    assert truth_ok(r, items) == []
    noise = tmp_path / "noise"
    noise.mkdir()
    other = library_with(noise, "B", unit(99))  # B scores 0 against both voices
    rig2 = Rig(noise, build_script(60), library=other)
    rig2.feed()
    try:
        binds2 = {o["cluster"]: o["member"] for o in rig2.ops() if o["op"] == "bind"}
        assert binds2["c:sys:1"] == B  # none-tier match gives no evidence
    finally:
        rig2.close()


def test_without_a_roster_detection_stays_open_set(tmp_path, make_rig):
    items = build_script(30)
    r = make_rig(items, roster=False, split_enabled=False)
    r.feed()
    assert r.state.roster is None
    ops = r.ops()
    assert not [o for o in ops if o["op"] in {"bind", "roster"}]
    assert all("cluster" not in op for op in r.detects())


def test_an_undone_roster_returns_detection_to_open_set(tmp_path, make_rig):
    items = build_script(30)
    r = make_rig(items)
    r.feed(10)
    roster = next(o for o in r.ops() if o["op"] == "roster")
    append_op(
        tmp_path, {"op": "undo", "target_op_id": roster["op_id"]}, entries=r.entries
    )
    r.feed(20)
    late = [o for o in r.detects() if o["entry_id"] >= items[10].entry_id]
    assert late and all("cluster" not in o for o in late)
    assert not current_members(r.ops())


def test_vector_cache_is_bounded(tmp_path, make_rig, monkeypatch):
    monkeypatch.setattr(roster_detection, "VECTOR_CACHE_SIZE", 8)
    items = build_script(40)
    r = make_rig(items)
    r.feed()
    cache = r.state.roster.vectors
    assert len(cache) == 8
    assert list(cache)[-1] == next(
        i.entry_id for i in reversed(items) if i.kind != "silent"
    )


def test_worker_thread_path_writes_roster_detects(tmp_path):
    items = build_script(12)
    entries = [(i.entry_id, i.source) for i in items]
    vectors = [i.vector for i in items if i.vector is not None]
    append_op(tmp_path, roster_op_from_names(ROSTER, []), entries=entries)
    det = detector(FakeEmbedder(vectors), queue_size=32)
    det.begin(tmp_path)
    for item in items:
        assert det.submit(item.entry_id, item.source, item.pcm, RATE, item.words)
    wait_for(
        lambda: len([o for o in read_ops(tmp_path)[0] if o["op"] == "detect"]) == 12
    )
    det.end()
    state = fold(read_ops(tmp_path)[0], entries)
    assert set(state.assignments.values()) <= {A, B, C}


def test_roster_journal_failure_raises_the_evidence_notice(
    tmp_path, make_rig, monkeypatch
):
    notices: list[str] = []
    r = make_rig(build_script(6), on_notice=notices.append)

    def refuse(*args, **kwargs):
        raise RecordingDocumentError("source unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(roster_detection, "append_ops", refuse)
        r.feed(1)
    assert notices == [EVIDENCE_NOTICE]
    assert not r.detects() and not any(r.state.roster.clusters.values())
    r.feed(3)  # the journal is back: the next lines are detected normally
    assert notices == [EVIDENCE_NOTICE]
    assert [o["entry_id"] for o in r.detects()] == ["line_001", "line_002"]


def test_split_children_of_a_removed_line_are_removed():
    assert is_removed(frozenset({"line_1"}), "line_1")
    assert is_removed(frozenset({"line_1"}), "line_1~2")
    assert not is_removed(frozenset({"line_1"}), "line_2~1")
    assert not is_removed(frozenset({"line_1"}), "line_1~x")


def test_open_set_learning_and_gate_skip_removed_lines(tmp_path):
    entries = [("line_1", "mic")]
    voices = [unit(0), unit(0), unit(1), unit(0), unit(2)]
    det = detector(FakeEmbedder(voices), library=library_with(tmp_path, "A", unit(0)))
    run(det, tmp_path, [("line_1", tone(2))], 1)
    original = detects(tmp_path)[0]["speaker_id"]
    assign = {"op": "assign", "entry_id": "line_1", "scope": "following"}
    human = append_op(tmp_path, assign, entries=entries, create_new=True)["speaker_id"]
    assert human != original
    gone = append_op(tmp_path, {"op": "exclude", "entry_id": "line_1"}, entries=entries)

    def feed(entry_id: str, embedded: int, expected: int) -> str | None:
        assert det.submit(entry_id, "mic", tone(2), RATE)
        wait_for(lambda: det.embeddings == embedded and not det.busy())
        assert len(detects(tmp_path)) == expected
        return detects(tmp_path)[-1].get("speaker_id")

    assert feed("line_2", 2, 2) == original  # the removed assign taught nothing
    feed("line_3", 3, 3)  # a new voice is not held back by the removed assign
    append_op(tmp_path, {"op": "undo", "target_op_id": gone["op_id"]}, entries=entries)
    assert feed("line_4", 4, 4) == human  # undone: the assign teaches again
    feed("line_5", 5, 4)  # and holds back a new voice below the bar
    det.end()
