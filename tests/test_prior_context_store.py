"""Prior-context identity and link sidecar contracts (FEAT-PRIOR-CONTEXT P0)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest

from scarecrow.prior_context import connections, identity, store
from scarecrow.prior_context.store import (
    CONFIRMED,
    DENIED,
    REMOVED,
    Link,
    PriorContextStoreError,
    read_links,
    record_decision,
)
from scarecrow.session import Session
from tests._prior_context_support import make_recording

OTHER = "rk:" + "a" * 64
THIRD = "rk:" + "b" * 64


def _recording(root: Path, name: str = "2026-10-01_10-00-00") -> Path:
    path = root / name
    path.mkdir(parents=True)
    start = {
        "type": "session_start",
        "schema_version": 1,
        "timestamp": "2026-10-01T10:00:00",
        "session_dir": str(path),
    }
    (path / "transcript.jsonl").write_text(json.dumps(start) + "\n")
    return path


def test_key_is_hash_of_raw_session_start_line(tmp_path):
    path = _recording(tmp_path)
    raw = (path / "transcript.jsonl").read_bytes().rstrip(b"\n")
    assert identity.recording_key(path) == ("rk:" + hashlib.sha256(raw).hexdigest())
    assert identity.is_recording_key(identity.recording_key(path))


def test_key_ignores_later_lines(tmp_path):
    path = _recording(tmp_path)
    before = identity.recording_key(path)
    with (path / "transcript.jsonl").open("a") as handle:
        handle.write(json.dumps({"type": "transcript", "text": "hi"}) + "\n")
    assert identity.recording_key(path) == before


def test_key_survives_live_rename_and_sidecar_moves(tmp_path):
    session = Session(base_dir=tmp_path)
    before = identity.recording_key(session.session_dir)
    record_decision(session.session_dir, Link(OTHER, CONFIRMED, title="Kickoff"))
    session.rename("Weekly sync")
    session.finalize()
    assert session.session_dir.name.endswith("_weekly-sync")
    assert identity.recording_key(session.session_dir) == before
    assert [x.target_key for x in read_links(session.session_dir).confirmed()] == [
        OTHER
    ]


def test_key_survives_deferred_rename(tmp_path):
    session = Session(base_dir=tmp_path)
    before = identity.recording_key(session.session_dir)
    record_decision(session.session_dir, Link(OTHER, DENIED))
    session.set_pending_name("Design review")
    session.finalize()
    session.finalize_rename()
    assert session.session_dir.name.endswith("_design-review")
    assert identity.recording_key(session.session_dir) == before
    assert read_links(session.session_dir).get(OTHER).state == DENIED


def test_import_without_session_start_hashes_whole_transcript(tmp_path):
    path = tmp_path / "imported"
    path.mkdir()
    data = b'{"type": "transcript", "text": "hello"}\n'
    (path / "transcript.jsonl").write_bytes(data)
    assert identity.recording_key(path) == "rk:" + hashlib.sha256(data).hexdigest()


def test_live_transcript_without_session_start_has_no_key(tmp_path):
    path = tmp_path / "live"
    path.mkdir()
    (path / "transcript.jsonl").write_text('{"type": "transcript"}\n')
    (path / ".active").write_text("{}")
    assert identity.recording_key(path) is None


@pytest.mark.parametrize("case", ["absent", "empty", "symlink"])
def test_unusable_transcript_has_no_key(tmp_path, case):
    path = tmp_path / "rec"
    path.mkdir()
    if case == "empty":
        (path / "transcript.jsonl").write_bytes(b"")
    elif case == "symlink":
        real = _recording(tmp_path, "real")
        os.symlink(real / "transcript.jsonl", path / "transcript.jsonl")
    assert identity.recording_key(path) is None


def test_absent_sidecar_reads_as_no_links(tmp_path):
    path = _recording(tmp_path)
    result = read_links(path)
    assert result.links == ()
    assert result.recording_key == identity.recording_key(path)


def test_write_is_atomic_private_and_round_trips(tmp_path):
    path = _recording(tmp_path)
    record_decision(
        path,
        Link(
            OTHER,
            CONFIRMED,
            address="2026-09-01_09-00-00_kickoff",
            title="Kickoff",
            date="2026-09-01",
            decided_at="2026-10-01T10:05:00",
            signals=("participants", "title"),
            score=0.62,
        ),
    )
    sidecar = path / store.FILENAME
    assert oct(sidecar.stat().st_mode & 0o777) == "0o600"
    assert not [p for p in path.iterdir() if p.name.endswith(".tmp")]
    value = json.loads(sidecar.read_text())
    assert value["schema"] == 1
    assert value["recording_key"] == identity.recording_key(path)
    link = read_links(path).get(OTHER)
    assert link.title == "Kickoff"
    assert link.signals == ("participants", "title")
    assert link.score == pytest.approx(0.62)


def test_later_decision_replaces_earlier_for_same_pair(tmp_path):
    path = _recording(tmp_path)
    record_decision(path, Link(OTHER, CONFIRMED))
    record_decision(path, Link(THIRD, CONFIRMED))
    record_decision(path, Link(OTHER, REMOVED))
    result = read_links(path)
    assert [x.target_key for x in result.confirmed()] == [THIRD]
    assert result.decided_keys() == {OTHER, THIRD}


@pytest.mark.parametrize(
    "content",
    [b"{not json", b"[]", b"\xff\xfe", b'{"schema": 1, "links": "x"}'],
)
def test_corrupt_sidecar_reads_as_no_links(tmp_path, content):
    path = _recording(tmp_path)
    (path / store.FILENAME).write_bytes(content)
    assert read_links(path).links == ()


def test_oversized_sidecar_reads_as_no_links(tmp_path):
    path = _recording(tmp_path)
    record_decision(path, Link(OTHER, CONFIRMED))
    sidecar = path / store.FILENAME
    sidecar.write_bytes(sidecar.read_bytes() + b" " * store.MAX_BYTES)
    assert read_links(path).links == ()


def test_unknown_schema_fails_closed_for_read_and_write(tmp_path):
    path = _recording(tmp_path)
    future = {"schema": 2, "recording_key": identity.recording_key(path)}
    (path / store.FILENAME).write_text(json.dumps(future))
    assert read_links(path).links == ()
    with pytest.raises(PriorContextStoreError, match="unknown_schema"):
        record_decision(path, Link(OTHER, CONFIRMED))
    assert json.loads((path / store.FILENAME).read_text()) == future


def test_sidecar_of_another_recording_is_ignored(tmp_path):
    first = _recording(tmp_path, "2026-10-01_10-00-00")
    second = _recording(tmp_path, "2026-10-02_10-00-00")
    record_decision(first, Link(OTHER, CONFIRMED))
    (second / store.FILENAME).write_bytes((first / store.FILENAME).read_bytes())
    assert read_links(second).links == ()


def test_invalid_records_are_dropped_not_fatal(tmp_path):
    path = _recording(tmp_path)
    own = identity.recording_key(path)
    value = {
        "schema": 1,
        "recording_key": own,
        "links": [
            {"target_key": "bad", "state": CONFIRMED},
            {"target_key": OTHER, "state": "maybe"},
            {"target_key": OTHER, "state": []},
            {"target_key": own, "state": CONFIRMED},
            {"target_key": THIRD, "state": CONFIRMED, "unknown_key": 1},
        ],
    }
    (path / store.FILENAME).write_text(json.dumps(value))
    status, _ = store.read_links_with_status(path)
    assert status == "partial"
    assert [x.target_key for x in read_links(path).links] == [THIRD]


def test_self_link_and_invalid_values_are_refused(tmp_path):
    path = _recording(tmp_path)
    with pytest.raises(PriorContextStoreError, match="self_link"):
        record_decision(path, Link(identity.recording_key(path), CONFIRMED))
    with pytest.raises(PriorContextStoreError, match="invalid_link"):
        record_decision(path, Link("rk:nothex", CONFIRMED))
    with pytest.raises(PriorContextStoreError, match="invalid_link"):
        record_decision(path, Link(OTHER, "pending"))
    assert not (path / store.FILENAME).exists()


def test_recording_without_identity_refuses_writes(tmp_path):
    path = tmp_path / "rec"
    path.mkdir()
    with pytest.raises(PriorContextStoreError, match="no_recording_identity"):
        record_decision(path, Link(OTHER, CONFIRMED))


def test_hints_are_bounded_and_control_characters_removed(tmp_path):
    path = _recording(tmp_path)
    record_decision(
        path,
        Link(OTHER, CONFIRMED, title="A\x1b[31m" + "x" * 500, signals=("a\nb",)),
    )
    link = read_links(path).get(OTHER)
    assert "\x1b" not in link.title
    assert len(link.title) == store.MAX_TITLE_CHARS
    assert link.signals == ("ab",)


def test_link_count_is_bounded(tmp_path, monkeypatch):
    path = _recording(tmp_path)
    monkeypatch.setattr(store, "MAX_LINKS", 2)
    record_decision(path, Link(OTHER, DENIED))
    record_decision(path, Link(THIRD, DENIED))
    with pytest.raises(PriorContextStoreError, match="capacity"):
        record_decision(path, Link("rk:" + "c" * 64, DENIED))
    assert len(read_links(path).links) == 2


def test_byte_size_is_bounded(tmp_path, monkeypatch):
    path = _recording(tmp_path)
    monkeypatch.setattr(store, "MAX_BYTES", 600)
    record_decision(path, Link(OTHER, DENIED, title="t" * 150))
    with pytest.raises(PriorContextStoreError, match="capacity"):
        record_decision(path, Link(THIRD, DENIED, title="t" * 150))
    assert len(read_links(path).links) == 1


def test_read_links_with_status_cases(tmp_path):
    path = _recording(tmp_path)
    own = identity.recording_key(path)

    # absent
    status, link_set = store.read_links_with_status(path)
    assert status == "absent"
    assert link_set.recording_key == own
    assert link_set.links == ()

    # ok
    record_decision(path, Link(OTHER, CONFIRMED))
    status, link_set = store.read_links_with_status(path)
    assert status == "ok"
    assert len(link_set.links) == 1

    # Valid rows remain available, while malformed entries are disclosed.
    value = json.loads((path / store.FILENAME).read_text())
    value["links"].append({"target_key": "bad", "state": CONFIRMED})
    (path / store.FILENAME).write_text(json.dumps(value))
    status, link_set = store.read_links_with_status(path)
    assert status == "partial"
    assert [link.target_key for link in link_set.links] == [OTHER]
    assert [link.target_key for link in read_links(path).links] == [OTHER]

    # corrupt
    (path / store.FILENAME).write_bytes(b"{not json")
    status, link_set = store.read_links_with_status(path)
    assert status == "corrupt"
    assert link_set.recording_key == own

    # unknown schema
    (path / store.FILENAME).write_text(json.dumps({"schema": 99, "recording_key": own}))
    status, link_set = store.read_links_with_status(path)
    assert status == "unknown"

    # foreign
    other_rec = _recording(tmp_path, "2026-10-02_10-00-00")
    record_decision(other_rec, Link(OTHER, CONFIRMED))
    (path / store.FILENAME).write_bytes((other_rec / store.FILENAME).read_bytes())
    status, link_set = store.read_links_with_status(path)
    assert status == "foreign"

    # no_identity
    no_id_dir = tmp_path / "no_id"
    no_id_dir.mkdir()
    status, link_set = store.read_links_with_status(no_id_dir)
    assert status == "no_identity"
    assert link_set.recording_key is None


def test_undo_inherited_remove_clears_tombstone(tmp_path):
    path = _recording(tmp_path)
    own = identity.recording_key(path)
    timestamp = "2026-10-20T10:00:00.123456Z"
    record_decision(path, Link(OTHER, CONFIRMED))
    record_decision(path, Link(THIRD, REMOVED, decided_at=timestamp))

    # stale timestamp rejected
    with pytest.raises(PriorContextStoreError, match="stale"):
        store.undo_inherited_remove(
            path,
            expected_recording_key=own,
            target_key=THIRD,
            expected_decided_at="2026-10-20T09:00:00Z",
        )

    # stale/non-removed target rejected
    with pytest.raises(PriorContextStoreError, match="stale"):
        store.undo_inherited_remove(
            path,
            expected_recording_key=own,
            target_key=OTHER,
            expected_decided_at=timestamp,
        )

    # identity mismatch rejected
    with pytest.raises(PriorContextStoreError, match="recording_changed"):
        store.undo_inherited_remove(
            path,
            expected_recording_key="rk:" + "0" * 64,
            target_key=THIRD,
            expected_decided_at=timestamp,
        )

    # matching undo removes the tombstone without confirming direct link
    updated, restored = store.undo_inherited_remove(
        path,
        expected_recording_key=own,
        target_key=THIRD,
        expected_decided_at=timestamp,
    )
    assert restored is True
    assert updated.get(THIRD) is None
    assert [x.target_key for x in updated.links] == [OTHER]
    # Check on-disk sidecar
    reloaded = read_links(path)
    assert reloaded.get(THIRD) is None
    assert [x.target_key for x in reloaded.links] == [OTHER]


def test_effective_graph_deduplicates_diamond_and_rejects_invalid_edges(tmp_path):
    root = make_recording(tmp_path, "2026-10-29_10-00-00_root")
    branch = make_recording(tmp_path, "2026-10-22_10-00-00_branch")
    left = make_recording(tmp_path, "2026-10-15_10-00-00_left")
    right = make_recording(tmp_path, "2026-10-08_10-00-00_right")
    oldest = make_recording(tmp_path, "2026-10-01_10-00-00_oldest")
    later_than_branch = make_recording(tmp_path, "2026-10-25_10-00-00_later")

    record_decision(root, Link(identity.recording_key(branch), CONFIRMED, branch.name))
    record_decision(
        branch,
        Link(identity.recording_key(left), CONFIRMED, left.name),
    )
    record_decision(
        branch,
        Link(identity.recording_key(right), CONFIRMED, right.name),
    )
    record_decision(
        branch,
        Link(
            identity.recording_key(later_than_branch),
            CONFIRMED,
            later_than_branch.name,
        ),
    )
    record_decision(left, Link(identity.recording_key(oldest), CONFIRMED, oldest.name))
    record_decision(right, Link(identity.recording_key(oldest), CONFIRMED, oldest.name))
    # A back edge forms a cycle; it is not an eligible earlier edge.
    record_decision(oldest, Link(identity.recording_key(root), CONFIRMED, root.name))

    effective = connections.resolve_effective_connections(tmp_path, root)
    keys = [link.target_key for link in effective.confirmed]
    assert keys.count(identity.recording_key(oldest)) == 1
    assert identity.recording_key(later_than_branch) not in keys
    assert identity.recording_key(root) not in keys
    assert effective.complete is False


def test_invalid_path_does_not_hide_a_valid_alternate_path(tmp_path):
    root = make_recording(tmp_path, "2026-10-29_10-00-00_root")
    older = make_recording(tmp_path, "2026-10-08_10-00-00_older")
    newer = make_recording(tmp_path, "2026-10-22_10-00-00_newer")
    middle = make_recording(tmp_path, "2026-10-15_10-00-00_middle")
    for path in (older, newer):
        record_decision(root, Link(identity.recording_key(path), CONFIRMED, path.name))
        record_decision(
            path, Link(identity.recording_key(middle), CONFIRMED, middle.name)
        )
    effective = connections.resolve_effective_connections(tmp_path, root)
    assert identity.recording_key(middle) in effective.decided_keys()
    assert identity.recording_key(middle) not in effective.unavailable_keys
    assert effective.complete is False  # The invalid forward edge stays disclosed.


def test_expired_lookup_does_not_resolve_direct_exclusions(tmp_path, monkeypatch):
    root = make_recording(tmp_path, "2026-10-22_10-00-00_root")
    earlier = make_recording(tmp_path, "2026-10-15_10-00-00_earlier")
    record_decision(root, Link(identity.recording_key(earlier), REMOVED, earlier.name))
    monkeypatch.setattr(
        connections.library,
        "resolve",
        lambda *args, **kwargs: pytest.fail("lookup after deadline"),
    )
    connections.clear_path_hint_cache()
    effective = connections.resolve_effective_connections(
        tmp_path, root, deadline=1.0, clock=lambda: 2.0
    )
    assert len(effective.direct_other) == 1
    assert not effective.complete


def test_ancestor_fingerprint_notices_new_processing_marker(tmp_path):
    root = make_recording(tmp_path, "2026-10-22_10-00-00_root")
    earlier = make_recording(tmp_path, "2026-10-15_10-00-00_earlier")
    record_decision(
        root, Link(identity.recording_key(earlier), CONFIRMED, earlier.name)
    )
    effective = connections.resolve_effective_connections(tmp_path, root)
    assert not connections.check_ancestor_fingerprints_changed(
        tmp_path, effective.ancestor_dependency_fingerprints
    )
    (earlier / ".active").write_text("{}")
    assert connections.check_ancestor_fingerprints_changed(
        tmp_path, effective.ancestor_dependency_fingerprints
    )


def test_excluded_intermediate_is_traversed_once_across_alternate_paths(tmp_path):
    root = make_recording(tmp_path, "2026-10-29_10-00-00_root")
    left = make_recording(tmp_path, "2026-10-22_10-00-00_left")
    right = make_recording(tmp_path, "2026-10-15_10-00-00_right")
    excluded = make_recording(tmp_path, "2026-10-08_10-00-00_excluded")
    oldest = make_recording(tmp_path, "2026-10-01_10-00-00_oldest")

    record_decision(root, Link(identity.recording_key(left), CONFIRMED, left.name))
    record_decision(root, Link(identity.recording_key(right), CONFIRMED, right.name))
    record_decision(
        root, Link(identity.recording_key(excluded), REMOVED, excluded.name)
    )
    record_decision(
        left, Link(identity.recording_key(excluded), CONFIRMED, excluded.name)
    )
    record_decision(
        right, Link(identity.recording_key(excluded), CONFIRMED, excluded.name)
    )
    record_decision(
        excluded, Link(identity.recording_key(oldest), CONFIRMED, oldest.name)
    )

    effective = connections.resolve_effective_connections(tmp_path, root)
    keys = [link.target_key for link in effective.confirmed]
    assert identity.recording_key(excluded) not in keys
    assert keys.count(identity.recording_key(oldest)) == 1
    assert effective.complete is True


def test_root_denial_filters_predecessor_but_preserves_older_ancestors(tmp_path):
    oldest = make_recording(tmp_path, "2026-10-01_10-00-00_a", title="Class A")
    excluded = make_recording(tmp_path, "2026-10-08_10-00-00_c", title="Class C")
    branch = make_recording(tmp_path, "2026-10-15_10-00-00_b", title="Class B")
    root = make_recording(tmp_path, "2026-10-22_10-00-00_root", title="Class D")

    record_decision(excluded, Link(identity.recording_key(oldest), CONFIRMED))
    record_decision(branch, Link(identity.recording_key(excluded), CONFIRMED))
    record_decision(root, Link(identity.recording_key(branch), CONFIRMED))
    record_decision(root, Link(identity.recording_key(excluded), DENIED))

    effective = connections.resolve_effective_connections(tmp_path, root)
    by_key = {link.target_key: link for link in effective.all_links}
    assert by_key[identity.recording_key(branch)].state == CONFIRMED
    assert by_key[identity.recording_key(excluded)].state == DENIED
    assert by_key[identity.recording_key(oldest)].inherited is True
    assert effective.complete is True


def test_partial_ancestor_sidecar_keeps_known_edges_but_marks_incomplete(tmp_path):
    root = make_recording(tmp_path, "2026-10-22_10-00-00_root")
    ancestor = make_recording(tmp_path, "2026-10-15_10-00-00_ancestor")
    oldest = make_recording(tmp_path, "2026-10-08_10-00-00_oldest")
    record_decision(
        root, Link(identity.recording_key(ancestor), CONFIRMED, ancestor.name)
    )
    record_decision(
        ancestor, Link(identity.recording_key(oldest), CONFIRMED, oldest.name)
    )
    sidecar = ancestor / store.FILENAME
    value = json.loads(sidecar.read_text())
    value["links"].append({"target_key": "bad", "state": CONFIRMED})
    sidecar.write_text(json.dumps(value))

    status, _ = store.read_links_with_status(ancestor)
    effective = connections.resolve_effective_connections(tmp_path, root)
    assert status == "partial"
    assert identity.recording_key(oldest) in [
        link.target_key for link in effective.confirmed
    ]
    assert effective.complete is False
    assert identity.recording_key(ancestor) not in effective.unavailable_keys


def test_effective_row_bound_includes_direct_exclusions(tmp_path, monkeypatch):
    monkeypatch.setattr(connections, "MAX_EFFECTIVE_ROWS", 2)
    root = make_recording(tmp_path, "2026-10-22_10-00-00_root")
    ancestor = make_recording(tmp_path, "2026-10-15_10-00-00_ancestor")
    oldest = make_recording(tmp_path, "2026-10-08_10-00-00_oldest")
    excluded = make_recording(tmp_path, "2026-10-01_10-00-00_excluded")
    record_decision(
        root, Link(identity.recording_key(ancestor), CONFIRMED, ancestor.name)
    )
    record_decision(
        root, Link(identity.recording_key(excluded), REMOVED, excluded.name)
    )
    record_decision(
        ancestor, Link(identity.recording_key(oldest), CONFIRMED, oldest.name)
    )

    effective = connections.resolve_effective_connections(tmp_path, root)
    assert len(effective.all_links) == 2
    assert effective.complete is False


def test_absolute_deadline_preserves_direct_row_as_unavailable(tmp_path):
    root = make_recording(tmp_path, "2026-10-22_10-00-00_root")
    ancestor = make_recording(tmp_path, "2026-10-15_10-00-00_ancestor")
    key = identity.recording_key(ancestor)
    record_decision(root, Link(key, CONFIRMED, ancestor.name))

    effective = connections.resolve_effective_connections(
        tmp_path, root, deadline=1.0, clock=lambda: 2.0
    )
    assert effective.complete is False
    assert len(effective.direct_confirmed) == 1
    assert effective.direct_confirmed[0].available is False
    assert effective.direct_confirmed[0].target_key == key


def test_unavailable_root_confirmation_is_not_repeated_as_inherited(tmp_path):
    root = make_recording(tmp_path, "2026-10-22_10-00-00_root")
    branch = make_recording(tmp_path, "2026-10-15_10-00-00_branch")
    record_decision(root, Link(identity.recording_key(branch), CONFIRMED, branch.name))
    record_decision(root, Link(OTHER, CONFIRMED, "gone"))
    record_decision(branch, Link(OTHER, CONFIRMED, "gone"))

    effective = connections.resolve_effective_connections(tmp_path, root)
    assert [link.target_key for link in effective.direct_confirmed].count(OTHER) == 1
    assert all(link.target_key != OTHER for link in effective.inherited_confirmed)
    assert effective.unavailable_keys.count(OTHER) == 1


def test_path_hint_cache_is_root_scoped_and_fingerprint_detects_rename(tmp_path):
    root_one = tmp_path / "library-one"
    root_two = tmp_path / "library-two"
    root_one.mkdir()
    root_two.mkdir()
    earlier = make_recording(root_one, "2026-10-15_10-00-00_earlier")
    copy = root_two / earlier.name
    shutil.copytree(earlier, copy)
    key = identity.recording_key(earlier)
    connections.clear_path_hint_cache()

    path_one, *_ = connections.resolve_path_hint(
        root_one, key, earlier.name, deadline=10.0, clock=lambda: 0.0
    )
    path_two, *_ = connections.resolve_path_hint(
        root_two, key, earlier.name, deadline=10.0, clock=lambda: 0.0
    )
    assert path_one == earlier
    assert path_two == copy

    current = make_recording(root_one, "2026-10-22_10-00-00_current")
    record_decision(current, Link(key, CONFIRMED, earlier.name))
    effective = connections.resolve_effective_connections(root_one, current)
    assert not connections.check_ancestor_fingerprints_changed(
        root_one, effective.ancestor_dependency_fingerprints
    )

    renamed = earlier.with_name("2026-10-15_10-00-00_renamed")
    earlier.rename(renamed)
    assert connections.check_ancestor_fingerprints_changed(
        root_one, effective.ancestor_dependency_fingerprints
    )
    refreshed = connections.resolve_effective_connections(root_one, current)
    assert refreshed.complete is True
    assert refreshed.direct_confirmed[0].resolved_path == renamed


def test_path_hint_cache_has_a_fixed_memory_bound(tmp_path, monkeypatch):
    monkeypatch.setattr(connections, "_PATH_HINT_CACHE_LIMIT", 2)
    connections.clear_path_hint_cache()
    for day in range(1, 4):
        path = make_recording(tmp_path, f"2026-10-0{day}_10-00-00_recording")
        connections.resolve_path_hint(
            tmp_path,
            identity.recording_key(path),
            path.name,
            deadline=10.0,
            clock=lambda: 0.0,
        )
    assert len(connections._PATH_HINT_CACHE) == 2


def test_path_hint_cannot_follow_a_recording_symlink_outside_library(tmp_path):
    root = tmp_path / "library"
    external = tmp_path / "outside"
    root.mkdir()
    external.mkdir()
    earlier = make_recording(external, "2026-10-15_10-00-00_earlier")
    (root / earlier.name).symlink_to(earlier, target_is_directory=True)
    path, *_ = connections.resolve_path_hint(
        root,
        identity.recording_key(earlier),
        earlier.name,
        deadline=10.0,
        clock=lambda: 0.0,
    )
    assert path is None
