"""Roster-mode live speaker detection: clusters, binds, inheritance, picks.

Synthetic members only: A speaks on the mic, B and C on the system source.
Vectors come from ``FakeEmbedder``; jobs run through ``_process`` on the test
thread so every assertion sees a settled journal.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from types import SimpleNamespace

import numpy as np
import pytest

import scarecrow.live_speaker_roster_detection as roster_detection
from scarecrow.live_speaker_labels import (
    append_op,
    fold,
    journal_transaction,
    read_ops,
)
from scarecrow.live_speaker_roster import current_members, roster_op_from_names
from scarecrow.live_speaker_roster_detection import (
    ROSTER_JOIN,
    is_removed,
    roster_pick,
)
from scarecrow.native_runtime.live_speakers import handle_live_speaker_op
from scarecrow.recording_document import RecordingDocumentError
from scarecrow.speaker_library import SpeakerLibrary
from tests.test_live_speaker_detection import (
    RATE,
    FakeEmbedder,
    detector,
    detects,
    library_with,
    run,
    tone,
    unit,
    varied_voice,
    wait_for,
)
from tests.test_native_runtime_live_speakers import _setup_live_session

A, B, C = "ls:1", "ls:2", "ls:3"
MEMBER = {"A": A, "B": B, "C": C}
BASE = {"A": 0, "B": 1, "C": 2}
ROSTER = [("A", "mic"), ("B", "sys"), ("C", "sys")]
MIXED = (unit(1) + unit(2)) / np.sqrt(2.0)  # equally close to B and C
EVIDENCE_NOTICE = (
    "Speaker evidence unavailable: transcript source could not be validated; "
    "recording continues."
)


@dataclass
class Item:
    entry_id: str
    source: str
    voice: str
    kind: str
    pcm: np.ndarray
    words: list | None
    vector: np.ndarray | None


def words(count: int) -> list[tuple[float, float, str]]:
    return [(0.3 * i, 0.3 * i + 0.2, f"w{i}") for i in range(count)]


def build_script(count: int, seed: int = 7) -> list[Item]:
    """A on mic; B and C alternate on sys with C first; mixed line kinds."""
    rng = random.Random(seed)
    items, sys_voice = [], "C"
    for i in range(count):
        mic = i % 3 == 0
        if not mic and i > 1 and rng.random() < 0.35:
            sys_voice = "B" if sys_voice == "C" else "C"
        voice = "A" if mic else sys_voice
        kind = "normal"
        if i >= 12:
            if i % 17 == 5:
                kind = "one_word"
            elif i % 23 == 7:
                kind = "brief"
            elif i % 29 == 11 and not mic:
                kind = "mixed"
            elif i == 43 and not mic:
                kind = "silent"
        base = BASE[voice]
        vector = unit(base)
        if kind == "normal" and i >= 12 and rng.random() < 0.5:
            vector = varied_voice(base, 10 + rng.randrange(40))
        pcm, line_words = tone(2), words(6)
        if kind == "normal" and i % 31 == 13:
            pcm = tone(4)  # long enough that open-set detection would probe splits
        if kind == "one_word":
            line_words = words(1)
        elif kind == "brief":
            pcm, line_words = tone(1.2), (words(4) if i % 2 else None)
        elif kind == "mixed":
            vector = MIXED
        elif kind == "silent":
            pcm = np.concatenate([tone(0.8), np.zeros(2 * RATE, np.float32)])
            vector = None  # under 1 s of speech: never embedded
        items.append(
            Item(f"line_{i:03d}", "mic" if mic else "sys", voice, kind, pcm,
                 line_words, vector)
        )  # fmt: skip
    return items


class Rig:
    """A detector on a roster journal, fed synchronously."""

    def __init__(self, tmp_path, items, *, library=None, roster=True, **kw):
        self.path, self.items = tmp_path, items
        self.entries = [(item.entry_id, item.source) for item in items]
        vectors = [item.vector for item in items if item.vector is not None]
        self.embedder = FakeEmbedder(vectors)
        self.det = detector(self.embedder, library=library, **kw)
        if roster:
            self.set_roster(ROSTER)
        self.det.begin(tmp_path)
        self.state = self.det._session
        self.fed = 0

    def set_roster(self, names):
        ops = read_ops(self.path)[0]
        op = roster_op_from_names(names, ops)
        append_op(self.path, op, entries=self.entries)
        return op

    def feed(self, upto=None):
        stop = len(self.items) if upto is None else upto
        for item in self.items[self.fed : stop]:
            self.state.entry_sources[item.entry_id] = item.source
            job = (item.entry_id, item.source, item.pcm, RATE, item.words)
            self.det._process(self.state, job)
        self.fed = stop

    def ops(self):
        return read_ops(self.path)[0]

    def fold(self):
        return fold(self.ops(), self.entries[: self.fed])

    def detects(self):
        return [op for op in self.ops() if op["op"] == "detect"]

    def pick(self, entry_id, member):
        """Mirror the runtime's assign handling: voice-wide bind, else line-only."""
        coordinator = SimpleNamespace(
            capture=SimpleNamespace(live_turn_sink=SimpleNamespace(detector=self.det))
        )
        op = {"op": "assign", "entry_id": entry_id, "speaker_id": member}
        op["scope"] = "turn"
        with journal_transaction(self.path) as tx:
            kwargs = {"entries": self.entries, "transaction": tx}
            written = roster_pick(coordinator, self.path, op, self.entries, tx)
            return written or append_op(self.path, op, **kwargs)

    def close(self):
        self.det.end()


def truth_ok(rig, items):
    state = rig.fold()
    return [
        item.entry_id
        for item in items
        if item.kind == "normal"
        and state.assignments[item.entry_id] != MEMBER[item.voice]
    ]


@pytest.fixture
def rig(tmp_path):
    made = []

    def build(items, **kw):
        made.append(Rig(tmp_path, items, **kw))
        return made[-1]

    yield build
    for each in made:
        each.close()


def preroster_label(tmp_path, items):
    """One open-set label of the sys default that the old gate would honor."""
    entries = [(item.entry_id, item.source) for item in items]
    append_op(
        tmp_path,
        {"op": "label", "speaker_id": "ls:sys", "name": "Guest"},
        entries=entries,
    )


@pytest.mark.parametrize("library", ["none", "empty"])
def test_script_resolves_every_entry_to_a_member(tmp_path, rig, library):
    items = build_script(330)
    preroster_label(tmp_path, items)
    lib = SpeakerLibrary.load(tmp_path / "empty.json") if library == "empty" else None
    r = rig(items, library=lib)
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
    assert len(r.embedder.windows) == len(embedded)  # one embed per line, no probe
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


def test_short_and_low_margin_lines_inherit_the_previous_cluster(tmp_path, rig):
    items = build_script(330)
    r = rig(items)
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


def test_five_faint_voices_each_get_a_cluster_under_a_five_member_pool(tmp_path, rig):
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
    r = rig(items, roster=False)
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
    tmp_path, rig, sys_members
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
    r = rig(items, roster=False)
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


def test_one_pick_flips_a_swapped_voice_earlier_and_later(tmp_path, rig):
    items = build_script(370)
    r = rig(items)
    r.feed(330)
    before = truth_ok(r, items[:330])
    assert len({i.voice for i in items[:330] if i.source == "sys"}) == 2
    assert before  # swapped: B and C lines are mislabeled
    first_c = next(i for i in items if i.voice == "C")
    written = r.pick(first_c.entry_id, C)
    assert written["op"] == "bind" and written["by"] == "human"
    assert written["entry_id"] == first_c.entry_id and written["member"] == C
    assert truth_ok(r, items[:330]) == []  # every earlier line of both voices
    state = r.fold()
    assert state.human_entries == {first_c.entry_id}
    autos = [o for o in r.ops() if o["op"] == "bind" and o["by"] == "auto"]
    assert (
        len(autos) == 3
    )  # the displaced voice is rebound by the fold, not a rebind op
    assert r.fold().assignments[next(i for i in items if i.voice == "B").entry_id] == B
    r.feed()
    assert truth_ok(r, items) == []  # and every later line
    fresh = [o for o in r.detects() if o["entry_id"] > items[329].entry_id]
    by_id = {i.entry_id: i for i in items}
    assert all(
        o["speaker_id"] == MEMBER[by_id[o["entry_id"]].voice]
        for o in fresh
        if by_id[o["entry_id"]].kind == "normal"
    )
    assert r.fold().human_entries == {first_c.entry_id}


def stray_lines() -> list[Item]:
    """Three sys lines 0.1 under the join bar to B's cluster."""
    near = ROSTER_JOIN - 0.1
    stray = np.zeros(256)
    stray[1], stray[60] = near, np.sqrt(1 - near**2)
    return [
        Item(f"line_{n}", "sys", "B", "normal", tone(2), words(6), stray)
        for n in (500, 501, 502)
    ]


def test_line_only_pick_seeds_a_pinned_cluster_from_its_vector(tmp_path, rig):
    items = build_script(40)
    r = rig(items + stray_lines())
    r.feed(40)
    r.feed(41)  # line_500: at capacity, forced into the nearest sys cluster
    forced = r.detects()[-1]
    assert forced["entry_id"] == "line_500"
    assert forced["cluster"] in {"c:sys:1", "c:sys:2"}
    assert len([c for c in r.state.roster.clusters["sys"] if c.pin is None]) == 2
    written = r.pick("line_500", B)  # cos to its cluster is 0: line only
    assert written["op"] == "assign" and written["scope"] == "turn"
    assert not [o for o in r.ops() if o["op"] == "bind" and o["by"] == "human"]
    r.feed(42)  # line_501 joins the pinned cluster seeded from line_500
    pinned = r.detects()[-1]
    assert pinned["cluster"] == "sys:pin:line_500" and pinned["speaker_id"] == B
    state = r.fold()
    assert state.assignments["line_500"] == B and state.assignments["line_501"] == B
    assert state.human_entries == {"line_500"}  # only the picked line is human
    undo = {"op": "undo", "target_op_id": written["op_id"]}
    append_op(tmp_path, undo, entries=r.entries)
    r.feed(43)  # the pin goes with the assign: line_502 is a forced join again
    assert r.detects()[-1]["cluster"] in {"c:sys:1", "c:sys:2"}
    assert not [c for c in r.state.roster.clusters["sys"] if c.pin]


def test_picks_on_inherited_lines_stay_line_only(tmp_path, rig):
    items = build_script(40)
    one_word = Item("line_600", "sys", "C", "one_word", tone(2), words(1), unit(2))
    mixed = Item("line_601", "sys", "C", "mixed", tone(2), words(6), MIXED)
    r = rig([*items, one_word, mixed])
    r.feed(40)
    r.feed(42)
    cache = r.state.roster.vectors
    assert not cache["line_600"].reliable and not cache["line_601"].reliable
    for entry_id in ("line_600", "line_601"):
        written = r.pick(entry_id, B)
        assert written["op"] == "assign"  # no voice-wide bind from a guessed cluster
    r.feed(42)
    assert not [o for o in r.ops() if o["op"] == "bind" and o["by"] == "human"]
    assert not [c for c in r.state.roster.clusters["sys"] if c.pin]


def test_learning_ignores_auto_binds_and_detects(tmp_path, rig):
    items = build_script(80)
    r = rig(items)
    r.feed(40)
    sys_lines = [i for i in items[:40] if i.source == "sys" and i.kind == "normal"]
    target, control = sys_lines[-1], sys_lines[-2]
    cached = r.state.roster.vectors[target.entry_id]
    # Journal evidence that is not human: an auto bind carrying the entry, and a
    # detect naming another member. Neither may seed or move a cluster.
    for op in (
        {"op": "bind", "source": "sys", "cluster": cached.cluster, "member": A,
         "by": "auto", "entry_id": target.entry_id},
        {"op": "detect", "entry_id": target.entry_id, "speaker_id": A,
         "confidence": 0.99, "cluster": cached.cluster},
    ):  # fmt: skip
        append_op(tmp_path, op, entries=r.entries)
    assert r.fold().human_entries == frozenset()
    centroids = {c.key: c.centroid.copy() for c in r.state.roster.clusters["sys"]}
    r.feed(50)
    assert [c.key for c in r.state.roster.clusters["sys"]] == list(centroids)
    # Centroids adapt to the vectors themselves; a twin fed the same lines without
    # the injected ops must end on identical centroids.
    twin_dir = tmp_path / "twin"
    twin_dir.mkdir()
    twin = Rig(twin_dir, items)
    try:
        twin.feed(50)
        moved = []
        for c in r.state.roster.clusters["sys"]:
            other = next(t for t in twin.state.roster.clusters["sys"] if t.key == c.key)
            assert np.allclose(c.centroid, other.centroid) and c.count == other.count
            moved.append(not np.allclose(c.centroid, centroids[c.key]))
        assert any(moved)  # the comparison is not vacuous: lines 40-50 did adapt
    finally:
        twin.close()
    # control: a human line-only assign on another cached line does seed a pin
    append_op(
        tmp_path,
        {
            "op": "assign",
            "entry_id": control.entry_id,
            "speaker_id": B,
            "scope": "turn",
        },
        entries=r.entries,
    )
    r.feed(60)
    pins = [c.key for c in r.state.roster.clusters["sys"] if c.pin]
    assert pins == [f"sys:pin:{control.entry_id}"]


def test_library_evidence_orders_new_clusters_and_none_tier_is_ignored(tmp_path, rig):
    items = build_script(60)
    lib = library_with(tmp_path, "C", unit(2))
    r = rig(items, library=lib)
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


def test_roster_edit_rebinds_the_voices_of_a_removed_member(tmp_path, rig):
    items = build_script(80)
    r = rig(items)
    r.feed(60)
    old = r.fold().assignments
    r.set_roster([("A", "mic"), ("B", "sys"), ("D", "sys")])  # C leaves, D joins
    ids = {m["name"]: m["id"] for m in current_members(r.ops())}
    assert ids["A"] not in {A, B, C}
    r.feed()
    state = r.fold()
    assert set(state.assignments.values()) <= set(ids.values())
    assert list(state.speakers) == list(ids.values())
    rebinds = [o for o in r.ops() if o["op"] == "bind" and o["member"] == ids["D"]]
    assert rebinds, "the voice bound to C was rebound to the new member"
    later = [o for o in r.detects() if o["entry_id"] >= items[60].entry_id]
    assert later and {o["speaker_id"] for o in later} <= set(ids.values())
    renamed = {e: s for e, s in old.items() if s in {A, B}}
    assert all(
        state.assignments[e] == ids["A" if s == A else "B"] for e, s in renamed.items()
    )


def test_without_a_roster_detection_stays_open_set(tmp_path, rig):
    items = build_script(30)
    r = rig(items, roster=False, split_enabled=False)
    r.feed()
    assert r.state.roster is None
    ops = r.ops()
    assert not [o for o in ops if o["op"] in {"bind", "roster"}]
    assert all("cluster" not in op for op in r.detects())


def test_an_undone_roster_returns_detection_to_open_set(tmp_path, rig):
    items = build_script(30)
    r = rig(items)
    r.feed(10)
    roster = next(o for o in r.ops() if o["op"] == "roster")
    append_op(
        tmp_path, {"op": "undo", "target_op_id": roster["op_id"]}, entries=r.entries
    )
    r.feed(20)
    late = [o for o in r.detects() if o["entry_id"] >= items[10].entry_id]
    assert late and all("cluster" not in o for o in late)
    assert not current_members(r.ops())


def test_vector_cache_is_bounded(tmp_path, rig, monkeypatch):
    monkeypatch.setattr(roster_detection, "VECTOR_CACHE_SIZE", 8)
    items = build_script(40)
    r = rig(items)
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


def test_runtime_pick_swaps_two_voices_and_undo_restores_both(tmp_path):
    session_dir, coordinator = _setup_live_session(tmp_path, entry_count=12)
    items = [
        Item(
            f"line_{i}",
            "mic" if i % 2 == 0 else "sys",
            "A" if i % 2 == 0 else "C",
            "normal",
            tone(2),
            words(6),
            unit(0 if i % 2 == 0 else (2, 1)[i % 4 // 2]),
        )
        for i in range(12)
    ]  # two sys voices: lines 1, 5, 9 and lines 3, 7, 11
    det = detector(FakeEmbedder([i.vector for i in items]), queue_size=16)
    coordinator.capture.live_turn_sink = SimpleNamespace(detector=det)
    try:
        members = [
            {"id": A, "name": "A", "home": "mic"},
            {"id": B, "name": "B", "home": "sys"},
            {"id": C, "name": "C", "home": "sys"},
        ]
        handle_live_speaker_op(coordinator, {"op": "roster", "members": members})
        det.begin(session_dir)
        for item in items:
            det.submit(item.entry_id, item.source, item.pcm, RATE, item.words)
        wait_for(
            lambda: (
                len([o for o in read_ops(session_dir)[0] if o["op"] == "detect"]) == 12
            )
        )
        wait_for(lambda: not det.busy())
        before = handle_live_speaker_op(coordinator, {"op": "snapshot"})
        first, second = (1, 5, 9), (3, 7, 11)
        assert [before["assignments"][f"line_{i}"] for i in first] == [B, B, B]
        assert [before["assignments"][f"line_{i}"] for i in second] == [C, C, C]
        picked = handle_live_speaker_op(
            coordinator,
            {"op": "assign", "entry_id": "line_1", "speaker_id": C, "scope": "turn"},
        )
        ops = read_ops(session_dir)[0]
        assert [o["op"] for o in ops if o["op"] in {"assign", "bind"}].count(
            "assign"
        ) == 0
        human = [o for o in ops if o["op"] == "bind" and o["by"] == "human"]
        assert [o["op_id"] for o in human] == [picked["op_id"]]
        assert [picked["assignments"][f"line_{i}"] for i in first] == [C, C, C]
        assert [picked["assignments"][f"line_{i}"] for i in second] == [B, B, B]
        undone = handle_live_speaker_op(
            coordinator, {"op": "undo", "target_op_id": picked["op_id"]}
        )
        assert undone["assignments"] == before["assignments"]  # both voices restored
        # without a detector the same pick is the plain line-only assign
        coordinator.capture.live_turn_sink = None
        handle_live_speaker_op(
            coordinator,
            {"op": "assign", "entry_id": "line_0", "speaker_id": B, "scope": "turn"},
        )
        assert read_ops(session_dir)[0][-1]["op"] == "assign"
    finally:
        det.end()
        coordinator.shutdown()


def sys_voices(items):
    """Entry ids of the first sys voice (C) and of the second (B), clean lines only."""
    pick = lambda name: [  # noqa: E731
        i.entry_id for i in items if i.voice == name and i.kind == "normal"
    ]
    return pick("C"), pick("B")


def test_undoing_a_swap_pick_restores_both_displaced_voices(tmp_path, rig):
    items = build_script(90)
    r = rig(items)
    r.feed()
    voice_x, voice_y = sys_voices(items)
    assert len(voice_x) >= 3 and len(voice_y) >= 3
    before = r.fold().assignments
    # C spoke first with no library evidence: its voice took B, the other took C
    assert {before[e] for e in voice_x} == {B} and {before[e] for e in voice_y} == {C}
    count = len(r.ops())
    written = r.pick(voice_x[0], C)
    assert written["op"] == "bind" and len(r.ops()) == count + 1  # one human op
    swapped = r.fold().assignments
    assert {swapped[e] for e in voice_x} == {C} and {swapped[e] for e in voice_y} == {B}
    undo = append_op(
        tmp_path, {"op": "undo", "target_op_id": written["op_id"]}, entries=r.entries
    )
    restored = r.fold()
    assert restored.assignments == before  # every entry of both voices, X and Y
    assert restored.human_entries == frozenset()
    redo = append_op(  # undo of the undo brings the pick and its swap back
        tmp_path, {"op": "undo", "target_op_id": undo["op_id"]}, entries=r.entries
    )
    assert redo["op"] == "undo" and r.fold().assignments == swapped


def test_undo_then_pick_again_and_repicking_a_line_leave_nothing_stale(tmp_path, rig):
    items = build_script(90)
    r = rig(items)
    r.feed()
    voice_x, voice_y = sys_voices(items)
    before = r.fold().assignments
    first = r.pick(voice_x[0], C)
    swapped = r.fold().assignments
    append_op(
        tmp_path, {"op": "undo", "target_op_id": first["op_id"]}, entries=r.entries
    )
    assert r.fold().assignments == before
    again = r.pick(voice_x[1], C)  # redo the pick from another line of the voice
    assert again["op_id"] != first["op_id"] and r.fold().assignments == swapped
    # picking the first line's voice back to B swaps the pair back, no stale rebind
    back = r.pick(voice_x[0], B)
    assert r.fold().assignments == before
    append_op(
        tmp_path, {"op": "undo", "target_op_id": back["op_id"]}, entries=r.entries
    )
    assert r.fold().assignments == swapped
    append_op(
        tmp_path, {"op": "undo", "target_op_id": again["op_id"]}, entries=r.entries
    )
    assert r.fold().assignments == before
    assert {before[e] for e in voice_x} == {B} and {before[e] for e in voice_y} == {C}


def test_roster_journal_failure_raises_the_evidence_notice(tmp_path, rig, monkeypatch):
    notices: list[str] = []
    r = rig(build_script(6), on_notice=notices.append)

    def refuse(*args, **kwargs):
        raise RecordingDocumentError("source unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(roster_detection, "append_op", refuse)
        r.feed(1)
    assert notices == [EVIDENCE_NOTICE]
    assert not r.detects() and not any(r.state.roster.clusters.values())
    r.feed(3)  # the journal is back: the next lines are detected normally
    assert notices == [EVIDENCE_NOTICE]
    assert [o["entry_id"] for o in r.detects()] == ["line_001", "line_002"]


def test_removed_lines_seed_no_pin_and_return_when_the_exclude_is_undone(tmp_path, rig):
    r = rig(build_script(40) + stray_lines())
    r.feed(41)
    r.pick("line_500", B)  # line-only: the stray vector does not match its cluster
    gone = append_op(
        tmp_path, {"op": "exclude", "entry_id": "line_500"}, entries=r.entries
    )
    regular = {c.key: c.centroid.copy() for c in r.state.roster.clusters["sys"]}
    r.feed(42)  # line_501 would join a pin seeded from line_500
    assert not [c for c in r.state.roster.clusters["sys"] if c.pin]
    assert r.detects()[-1]["cluster"] in regular
    for cluster in r.state.roster.clusters["sys"]:
        assert np.array_equal(cluster.centroid, regular[cluster.key])
    append_op(
        tmp_path, {"op": "undo", "target_op_id": gone["op_id"]}, entries=r.entries
    )
    r.feed(43)  # the exclude is undone: line_500 teaches again, line_502 joins its pin
    assert r.detects()[-1]["cluster"] == "sys:pin:line_500"
    assert r.fold().assignments["line_502"] == B


def test_a_line_that_arrives_removed_opens_no_cluster_and_moves_no_centroid(
    tmp_path, rig
):
    voice = lambda n: Item(  # noqa: E731
        f"line_{n}", "sys", "C", "normal", tone(2), words(6), unit(2)
    )
    r = rig([*build_script(40), voice(700), voice(701)])
    r.feed(40)
    append_op(tmp_path, {"op": "exclude", "entry_id": "line_700"}, entries=r.entries)
    clusters = r.state.roster.clusters["sys"]
    counts = {c.key: c.count for c in clusters}
    centroids = {c.key: c.centroid.copy() for c in clusters}
    r.feed(41)  # line_700 arrives removed: no detect, no cache entry, no learning
    assert "line_700" not in {o["entry_id"] for o in r.detects()}
    assert "line_700" not in r.state.roster.vectors
    assert {c.key: c.count for c in clusters} == counts
    assert all(np.array_equal(c.centroid, centroids[c.key]) for c in clusters)
    r.feed(42)  # control: the same voice, not removed, adapts its cluster
    assert sum(c.count for c in clusters) == sum(counts.values()) + 1
    assert r.fold().assignments["line_700"] in {A, B, C}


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
