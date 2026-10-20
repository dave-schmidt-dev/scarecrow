"""Atomic speaker journal admission, allocation and stale-operation regressions."""

import json
import queue
import threading
from contextlib import contextmanager

import numpy as np
import pytest

import scarecrow.live_source_entries as source_cache
import scarecrow.live_speaker_detection as detection
import scarecrow.live_speaker_labels as labels
import scarecrow.live_speaker_open_set as open_set
import scarecrow.native_runtime.live_speakers as runtime_speakers
from scarecrow.capture_executor import RuntimeCommandError
from tests.test_native_runtime_live_speakers import _setup_live_session


def seed(path, entries):
    return [
        labels.append_op(
            path,
            {"op": "detect", "entry_id": entry, "confidence": 1},
            entries=entries,
            create_new=True,
        )["speaker_id"]
        for entry, _ in entries
    ]


def test_invalid_stale_equal_unknown_targets_and_obsolete_split_append_nothing(
    tmp_path,
):
    entries = [("a", "mic"), ("b", "mic"), ("c", "mic")]
    one, two, three = seed(tmp_path, entries)
    labels.append_op(
        tmp_path,
        {"op": "merge", "from_speaker_id": one, "into_speaker_id": two},
        entries=entries,
    )
    baseline = (tmp_path / labels.JOURNAL_FILENAME).read_bytes()
    invalid = [
        {"op": "merge", "from_speaker_id": one, "into_speaker_id": three},
        {"op": "merge", "from_speaker_id": two, "into_speaker_id": one},
        {"op": "merge", "from_speaker_id": two, "into_speaker_id": two},
        {"op": "assign", "entry_id": "a", "speaker_id": "ls:999", "scope": "turn"},
        {"op": "assign", "entry_id": "a~4", "speaker_id": two, "scope": "turn"},
        {"op": "label", "speaker_id": "missing", "name": "Leo"},
        {"op": "undo", "target_op_id": "future"},
    ]
    for op in invalid:
        with pytest.raises(ValueError):
            labels.append_op(tmp_path, op, entries=entries)
        assert (tmp_path / labels.JOURNAL_FILENAME).read_bytes() == baseline


def test_pending_identity_cannot_be_renamed_or_merged_but_turn_assign_remains(
    tmp_path,
):
    entries = [("pending", "mic"), ("known", "mic"), ("corrected", "mic")]
    labels.append_op(
        tmp_path,
        {
            "op": "detect",
            "entry_id": "pending",
            "speaker_id": "ls:1",
            "confidence": 0.6,
            "provisional": True,
        },
        entries=entries,
    )
    known = labels.append_op(
        tmp_path,
        {"op": "detect", "entry_id": "known", "confidence": 1.0},
        entries=entries,
        create_new=True,
    )["speaker_id"]
    before = (tmp_path / labels.JOURNAL_FILENAME).read_bytes()
    with pytest.raises(ValueError, match="provisional"):
        labels.append_op(
            tmp_path,
            {"op": "label", "speaker_id": "ls:1", "name": "AP"},
            entries=entries,
        )
    with pytest.raises(ValueError, match="provisional"):
        labels.append_op(
            tmp_path,
            {"op": "merge", "from_speaker_id": "ls:1", "into_speaker_id": known},
            entries=entries,
        )
    assert (tmp_path / labels.JOURNAL_FILENAME).read_bytes() == before
    labels.append_op(
        tmp_path,
        {"op": "assign", "entry_id": "corrected", "speaker_id": known, "scope": "turn"},
        entries=entries,
    )
    state = labels.fold(labels.read_ops(tmp_path)[0], entries)
    assert state.assignments["corrected"] == known


def test_parent_assignment_remains_valid_but_removed_fragment_rejects(tmp_path):
    entries = [("a", "mic"), ("b", "sys")]
    target = seed(tmp_path, [entries[1]])[0]
    labels.append_op(
        tmp_path, {"op": "split", "entry_id": "a", "at_words": [1, 2]}, entries=entries
    )
    labels.append_op(
        tmp_path,
        {"op": "assign", "entry_id": "a", "speaker_id": target, "scope": "turn"},
        entries=entries,
    )
    state = labels.fold(labels.read_ops(tmp_path)[0], entries)
    assert all(state.assignments[f"a~{n}"] == target for n in range(1, 4))
    labels.append_op(tmp_path, {"op": "unsplit", "entry_id": "a"}, entries=entries)
    before = (tmp_path / labels.JOURNAL_FILENAME).read_bytes()
    with pytest.raises(ValueError):
        labels.append_op(
            tmp_path,
            {"op": "assign", "entry_id": "a~3", "speaker_id": target, "scope": "turn"},
            entries=entries,
        )
    assert (tmp_path / labels.JOURNAL_FILENAME).read_bytes() == before


@pytest.mark.parametrize("first", ["human", "detector"])
def test_detector_and_human_create_allocate_under_same_transaction(
    tmp_path, monkeypatch, first
):
    path, coordinator = _setup_live_session(tmp_path, entry_count=3)
    state = detection._Session(path, queue.Queue())
    state.entry_sources = {"line_0": "mic", "line_1": "sys", "line_2": "mic"}
    detector = detection.LiveSpeakerDetector(library_loader=lambda: None)
    detector._session = state
    original = labels.journal_transaction
    entered, second_attempt, release = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )

    @contextmanager
    def controlled(session):
        name = threading.current_thread().name
        if name != first:
            second_attempt.set()
        with original(session) as handle:
            if name == first:
                entered.set()
                assert release.wait(5)
            yield handle

    monkeypatch.setattr(labels, "journal_transaction", controlled)
    monkeypatch.setattr(open_set, "journal_transaction", controlled)
    monkeypatch.setattr(runtime_speakers, "journal_transaction", controlled)
    errors, reply = [], []

    def human():
        try:
            reply.append(
                coordinator.handle_live_speaker_op(
                    {
                        "op": "assign",
                        "entry_id": "line_0",
                        "scope": "turn",
                        "create_new": True,
                    }
                )
            )
        except Exception as exc:
            errors.append(exc)

    def detect():
        try:
            detector._emit_detect(state, "line_1", "sys", np.array([1.0, 0.0]))
        except Exception as exc:
            errors.append(exc)

    threads = {
        "human": threading.Thread(target=human, name="human"),
        "detector": threading.Thread(target=detect, name="detector"),
    }
    try:
        threads[first].start()
        assert entered.wait(5)
        other = "detector" if first == "human" else "human"
        threads[other].start()
        assert second_attempt.wait(5)
        release.set()
        for thread in threads.values():
            thread.join(5)
            assert not thread.is_alive()
        assert not errors
        ops = labels.read_ops(path)[0]
        assert [o["op"] for o in ops] == (
            ["assign", "detect"] if first == "human" else ["detect", "assign"]
        )
        assert [o["speaker_id"] for o in ops if o["op"] == "assign"] == ["ls:1"]
        detected = next(o for o in ops if o["op"] == "detect")
        assert detected["speaker_id"].startswith("ls:unknown:")
        assert reply[0]["op_id"]
        assert all("create_new" not in o for o in ops)
    finally:
        release.set()
        for thread in threads.values():
            if thread.ident:
                thread.join(5)
        coordinator.shutdown()


def test_runtime_unknown_assignment_and_stale_merge_leave_journal_unchanged(tmp_path):
    path, coordinator = _setup_live_session(tmp_path, entry_count=3)
    try:
        coordinator.handle_live_speaker_op(
            {"op": "assign", "entry_id": "line_0", "scope": "turn", "create_new": True}
        )
        before = (path / labels.JOURNAL_FILENAME).read_bytes()
        with pytest.raises(RuntimeCommandError):
            coordinator.handle_live_speaker_op(
                {
                    "op": "assign",
                    "entry_id": "line_0",
                    "speaker_id": "ls:99",
                    "scope": "turn",
                }
            )
        assert (path / labels.JOURNAL_FILENAME).read_bytes() == before
        records = [json.loads(line) for line in before.splitlines()]
        assert records[0]["op"] == "assign"
        assert "create_new" not in records[0]
    finally:
        coordinator.shutdown()


def test_racing_stale_merges_only_one_appends_and_neither_target_moves(tmp_path):
    entries = [("a", "mic"), ("b", "mic"), ("c", "mic")]
    one, two, three = seed(tmp_path, entries)
    barrier = threading.Barrier(2)
    rejected = []

    def merge(target):
        barrier.wait(timeout=5)
        try:
            labels.append_op(
                tmp_path,
                {"op": "merge", "from_speaker_id": one, "into_speaker_id": target},
                entries=entries,
            )
        except ValueError:
            rejected.append(target)

    threads = [
        threading.Thread(target=merge, args=(target,)) for target in [two, three]
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive()
    ops = labels.read_ops(tmp_path)[0]
    assert len(ops) == 4 and len(rejected) == 1
    state = labels.fold(ops, entries)
    assert state.assignments["b"] == two
    assert state.assignments["c"] == three
    assert state.assignments["a"] == ops[-1]["into_speaker_id"]


def test_known_but_empty_source_merge_is_a_noop_and_rejected(tmp_path):
    entries = [("a", "mic")]
    one = seed(tmp_path, entries)[0]
    two = labels.append_op(
        tmp_path,
        {"op": "assign", "entry_id": "a", "scope": "turn"},
        entries=entries,
        create_new=True,
    )["speaker_id"]
    before = (tmp_path / labels.JOURNAL_FILENAME).read_bytes()
    with pytest.raises(ValueError):
        labels.append_op(
            tmp_path,
            {"op": "merge", "from_speaker_id": one, "into_speaker_id": two},
            entries=entries,
        )
    assert (tmp_path / labels.JOURNAL_FILENAME).read_bytes() == before


def test_source_identity_cache_reuses_only_unchanged_regular_files(
    tmp_path, monkeypatch
):
    import os

    import scarecrow.recording_document_io as document_io
    from scarecrow.recording_document import RecordingDocumentError

    path, coordinator = _setup_live_session(tmp_path, entry_count=1)
    source = path / "transcript.jsonl"
    calls = []
    original = document_io.load_source_entries
    monkeypatch.setattr(
        document_io,
        "load_source_entries",
        lambda directory: (calls.append(directory), original(directory))[1],
    )
    try:
        first = labels.current_source_entries(path)
        assert labels.current_source_entries(path) is first
        assert len(calls) == 1
        source.write_text(
            source.read_text()
            + json.dumps({"type": "transcript", "text": "another", "source": "mic"})
            + "\n"
        )
        grown = labels.current_source_entries(path)
        # An append parses only the new line, exactly as a full parse would.
        assert len(calls) == 1
        assert list(grown) == original(path)[1]
        replacement = path / "replacement"
        replacement.write_bytes(source.read_bytes())
        os.replace(replacement, source)
        labels.current_source_entries(path)
        assert len(calls) == 2
        before = source.stat()
        source.write_bytes(source.read_bytes().replace(b"another", b"changed"))
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert labels.current_source_entries(path)[1].text == "changed"
        assert len(calls) == 3  # ctime invalidates even same size/restored mtime.
        source.unlink()
        source.symlink_to(path / "replacement")
        with pytest.raises(RecordingDocumentError):
            labels.current_source_entries(path)
        assert str(source.absolute()) not in source_cache._SOURCE_CACHE
    finally:
        coordinator.shutdown()


@pytest.mark.parametrize("error", ["transient", "corrupt", "capacity", "invalid"])
def test_only_changed_during_read_retries_and_never_appends_partial_op(
    tmp_path, monkeypatch, error
):
    import scarecrow.recording_document_io as document_io
    from scarecrow.recording_document import (
        DocumentCapacityError,
        DocumentCorruptError,
        DocumentValidationError,
    )

    path, coordinator = _setup_live_session(tmp_path, entry_count=1)
    original = document_io.load_source_entries
    attempts = []

    def read(directory):
        attempts.append(1)
        if error == "transient" and len(attempts) == 3:
            return original(directory)
        if error == "capacity":
            raise DocumentCapacityError("synthetic capacity")
        if error == "corrupt":
            raise DocumentCorruptError("synthetic corrupt")
        raise DocumentValidationError(
            "artifact changed during read" if error == "transient" else "invalid source"
        )

    monkeypatch.setattr(document_io, "load_source_entries", read)
    try:
        if error == "transient":
            reply = coordinator.handle_live_speaker_op(
                {
                    "op": "assign",
                    "entry_id": "line_0",
                    "scope": "turn",
                    "create_new": True,
                }
            )
            assert reply["op_id"] is not None
            assert len(labels.read_ops(path)[0]) == 1
            assert len(attempts) == 3
        else:
            with pytest.raises(RuntimeCommandError) as exc:
                coordinator.handle_live_speaker_op(
                    {
                        "op": "assign",
                        "entry_id": "line_0",
                        "scope": "turn",
                        "create_new": True,
                    }
                )
            assert exc.value.code.value == "unavailable"
            assert labels.read_ops(path)[0] == []
            assert len(attempts) == 1
        source_cache._SOURCE_CACHE.clear()
        attempts.clear()

        def changed(_):
            attempts.append(1)
            raise DocumentValidationError("artifact changed during read")

        monkeypatch.setattr(document_io, "load_source_entries", changed)
        with pytest.raises(RuntimeCommandError):
            coordinator.handle_live_speaker_op({"op": "snapshot"})
        assert len(attempts) == 3
        assert len(labels.read_ops(path)[0]) == (1 if error == "transient" else 0)
    finally:
        coordinator.shutdown()


@pytest.mark.parametrize("parent", [None, "line_0"])
def test_document_failure_keeps_detector_alive_and_rolls_back_unpublished_voice(
    tmp_path, monkeypatch, parent
):
    from scarecrow.recording_document import DocumentCapacityError

    path, coordinator = _setup_live_session(tmp_path, entry_count=1)
    state = detection._Session(path, queue.Queue())
    notices = []
    detector = detection.LiveSpeakerDetector(
        library_loader=lambda: None, on_notice=notices.append
    )
    detector._session = state
    original = open_set.append_op
    monkeypatch.setattr(
        open_set,
        "append_op",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            DocumentCapacityError("synthetic")
        ),
    )
    detector._emit_detect(state, "line_0", "mic", np.array([1.0, 0.0]), parent=parent)
    assert not state.failed
    assert state.clusters == {}
    assert state.provisional.sources == {}
    assert labels.read_ops(path)[0] == []
    assert notices and "recording continues" in notices[-1]
    monkeypatch.setattr(open_set, "append_op", original)
    detector._emit_detect(state, "line_0", "mic", np.array([1.0, 0.0]), parent=parent)
    ops = labels.read_ops(path)[0]
    assert len(ops) == 1 and ops[0]["speaker_id"].startswith("ls:unknown:")
    assert not state.failed
    coordinator.shutdown()


def test_document_rejection_does_not_end_detector_worker_queue(tmp_path, monkeypatch):
    from scarecrow.recording_document import DocumentCorruptError

    path, coordinator = _setup_live_session(tmp_path, entry_count=1)
    state = detection._Session(path, queue.Queue())
    detector = detection.LiveSpeakerDetector(library_loader=lambda: None)
    detector._session = state
    calls = []
    original = open_set.append_op

    def append(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise DocumentCorruptError("synthetic")
        return original(*args, **kwargs)

    monkeypatch.setattr(open_set, "append_op", append)
    monkeypatch.setattr(
        detector,
        "_process",
        lambda active, _: detector._emit_detect(
            active, "line_0", "mic", np.array([1.0, 0.0])
        ),
    )
    state.jobs.put("first")
    state.jobs.put("second")
    state.jobs.put(None)
    detector._run(state)
    assert len(calls) == 2
    assert not state.failed and detector._in_flight == 0
    assert labels.read_ops(path)[0][0]["speaker_id"].startswith("ls:unknown:")
    coordinator.shutdown()


def test_source_parse_cache_retains_at_most_two_session_identities(tmp_path):
    paths = []
    for index in range(4):
        directory = tmp_path / str(index)
        directory.mkdir()
        (directory / "transcript.jsonl").write_text(
            json.dumps({"type": "transcript", "text": "synthetic", "source": "mic"})
            + "\n"
        )
        labels.current_source_entries(directory)
        paths.append(str((directory / "transcript.jsonl").absolute()))
        assert len(source_cache._SOURCE_CACHE) <= 2
    assert list(source_cache._SOURCE_CACHE) == paths[-2:]


def test_pending_backfill_document_rejection_keeps_main_and_continues_later_items(
    tmp_path, monkeypatch, caplog
):
    from scarecrow.recording_document import DocumentValidationError

    path, coordinator = _setup_live_session(tmp_path, entry_count=2)
    transcript = path / "transcript.jsonl"
    events = [json.loads(line) for line in transcript.read_text().splitlines()]
    for event in events:
        event.update(source="mic", text="one two", words=[[0, 1, "one"], [1, 2, "two"]])
    transcript.write_text("".join(json.dumps(event) + "\n" for event in events))
    state = detection._Session(path, queue.Queue())
    state.entry_sources = {f"line_{index}": "mic" for index in range(2)}
    notices = []
    detector = detection.LiveSpeakerDetector(
        library_loader=lambda: None, on_notice=notices.append
    )
    detector._session = state
    vector = np.array([1.0, 0.0])
    try:
        for parent in ["line_0", "line_1"]:
            labels.append_op(path, {"op": "split", "entry_id": parent, "at_words": [1]})
        for entry in ["line_0~1", "line_0~2"]:
            detector._emit_detect(state, entry, "mic", vector, parent="line_0")
        reads, admitted = [], []
        read_source = labels.current_source_entries
        prepare = labels._prepare_append_op

        def source_read(directory):
            reads.append(directory)
            if len(reads) == 2:  # the first backfill item, line_0~1
                raise DocumentValidationError("artifact changed during read")
            return read_source(directory)

        def admit(raw, *args, **kwargs):
            admitted.append(raw["entry_id"])
            return prepare(raw, *args, **kwargs)

        monkeypatch.setattr(labels, "current_source_entries", source_read)
        monkeypatch.setattr(labels, "_prepare_append_op", admit)
        detector._emit_detect(state, "line_1~1", "mic", vector, parent="line_1")
        # Each backfill item rereads the source, so the rejection skips only it.
        assert len(reads) == 3
        assert admitted == ["line_1~1", "line_0~2"]
        ops = labels.read_ops(path)[0]
        assert [op["entry_id"] for op in ops[-2:]] == ["line_1~1", "line_0~2"]
        published_id = ops[-2]["speaker_id"]
        assert all(
            op["speaker_id"] == published_id and op.get("provisional") is True
            for op in ops[-2:]
        )
        assert not any(op.get("promotion") for op in ops)
        assert not state.clusters["mic"]
        assert state.provisional.sources["mic"][0].speaker_id == published_id
        assert not state.failed
        assert notices == [
            "Speaker detected; some earlier turns could not be updated "
            "because transcript evidence was unavailable."
        ]
        assert "Live speaker backfill source validation rejected" in caplog.text
        assert "Live speaker evidence deferred" not in caplog.text
    finally:
        coordinator.shutdown()
