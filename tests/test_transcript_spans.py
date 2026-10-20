"""Span-anchor contract: original-text ranges map onto the current text."""

import json
import random
import time

import pytest

from scarecrow import transcript_spans
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.transcript_spans import Span, SpanMapping, map_to_effective

ORIGINAL = "the quick brown fox jumps"
START = ORIGINAL.index("brown")
END = START + len("brown")


def _map(effective, start=START, end=END, original=ORIGINAL):
    return map_to_effective(original, effective, start, end)


def test_unchanged_text_is_exact():
    result = _map(ORIGINAL)
    assert (result.status, result.start, result.end) == ("exact", START, END)


def test_edit_after_the_span_stays_exact():
    result = _map("the quick brown cat jumps")
    assert (result.status, result.start, result.end) == ("exact", START, END)


def test_insert_before_shifts():
    result = _map("well, the quick brown fox jumps")
    assert result.status == "shifted"
    assert (result.start, result.end) == (START + 6, END + 6)


def test_delete_before_shifts_left():
    result = _map("quick brown fox jumps")
    assert result.status == "shifted"
    assert (result.start, result.end) == (START - 4, END - 4)


def test_insert_adjacent_to_the_span_is_not_inside_it():
    before = _map("the quick very brown fox jumps")
    assert before.status == "shifted"
    edge = _map("the quick brown, fox jumps")
    assert edge.status == "exact"


def test_insert_inside_is_degraded_and_covers_the_insertion():
    effective = "the quick bro-ad-wn fox jumps"
    result = _map(effective)
    assert result.status == "degraded"
    assert effective[result.start : result.end] == "bro-ad-wn"


def test_replace_overlapping_is_degraded():
    effective = "the quick brave fox jumps"
    result = _map(effective)
    assert result.status == "degraded"
    assert result.start <= START
    assert effective[result.start : result.end].startswith("bra")


def test_range_inside_replaced_region_is_degraded_not_shifted():
    original = "alpha BETA gamma"
    effective = "alpha delta gamma"
    start = original.index("ET")
    result = map_to_effective(original, effective, start, start + 2)
    assert result.status == "degraded"
    assert effective[result.start : result.end] == "delta"


def test_partial_delete_is_degraded_over_the_survivors():
    effective = "the quick bro fox jumps"
    result = _map(effective)
    assert result.status == "degraded"
    assert effective[result.start : result.end] == "bro"


def test_range_wholly_deleted_is_detached():
    assert _map("the quick fox jumps") == SpanMapping("detached", None, None)


def test_delete_all_is_detached():
    assert _map("").status == "detached"
    assert _map("", 0, len(ORIGINAL)).status == "detached"


def test_replace_all_is_degraded_over_the_new_text():
    result = _map("completely different", 0, len(ORIGINAL))
    assert (result.status, result.start, result.end) == ("degraded", 0, 20)


def test_combining_marks_use_codepoint_offsets():
    original = "café au lait"  # "cafe" plus a combining acute: 5 codepoints
    start = original.index("au")
    shifted = map_to_effective(original, "le " + original, start, start + 2)
    assert (shifted.status, shifted.start) == ("shifted", start + 3)
    stripped = original.replace("́", "")
    base = map_to_effective(original, stripped, 0, 5)
    assert base.status == "degraded"
    assert (base.start, base.end) == (0, 4)


def test_emoji_count_as_single_codepoints_and_zwj_pieces_degrade():
    original = "hi \U0001f600 there \U0001f469‍\U0001f4bb ok"
    start = original.index("there")
    result = map_to_effective(original, "\U0001f389" + original, start, start + 5)
    assert (result.status, result.start, result.end) == (
        "shifted",
        start + 1,
        start + 6,
    )
    zwj = original.index("\U0001f469")
    cut = original.replace("‍\U0001f4bb", "")
    degraded = map_to_effective(original, cut, zwj, zwj + 3)
    assert degraded.status == "degraded"


def test_many_sequential_edits_do_not_drift():
    rng = random.Random(20261020)
    original = "".join(rng.choice("abcdefghij ") for _ in range(80))
    start, end = 30, 45
    anchored = original[start:end]
    text = original
    left_growth = 0  # characters added left of the span
    interior_edits = 0
    result = map_to_effective(original, text, start, end)
    for step in range(300):
        piece = "".join(rng.choice("0123456789") for _ in range(rng.randint(1, 4)))
        roll = rng.random()
        if roll < 0.35:
            text = piece + text
            left_growth += len(piece)
        elif roll < 0.7:
            text = text + piece
        else:
            # Both sides at once, so the diff middle spans the anchored text.
            text = piece + text + piece
            left_growth += len(piece)
            interior_edits += 1
        result = map_to_effective(original, text, start, end)
        assert result.status in {"exact", "shifted"}, step
        assert result.start == start + left_growth
        assert text[result.start : result.end] == anchored
    assert interior_edits > 50
    # Original to current only: asking again cannot differ, history is irrelevant.
    assert map_to_effective(original, text, start, end) == result


def test_edits_around_and_within_a_real_diff_keep_untouched_text_mapped():
    original = "abcdefghij klmnopqrst uvwxyz"
    start = original.index("klmnopqrst")
    end = start + len("klmnopqrst")
    # Digits are outside the alphabet, so alignment is unambiguous.
    effective = (
        "01" + original[:5] + "2" + original[5:start] + "k" + original[start + 1 :]
    )
    effective = effective.replace("uvwxyz", "uvw34xyz9")
    result = map_to_effective(original, effective, start, end)
    assert result.status == "shifted"
    assert effective[result.start : result.end] == "klmnopqrst"
    assert result.start == effective.index("klmnopqrst")


def test_edit_then_restore_returns_to_exact():
    assert _map("the quick brave fox jumps").status == "degraded"
    assert _map(ORIGINAL).status == "exact"


def test_invalid_ranges_are_rejected():
    for start, end in [(-1, 3), (3, 3), (4, 3), (0, len(ORIGINAL) + 1)]:
        with pytest.raises(ValueError):
            map_to_effective(ORIGINAL, ORIGINAL, start, end)
    with pytest.raises(ValueError):
        map_to_effective(ORIGINAL, ORIGINAL, 0.0, 3)  # type: ignore[arg-type]
    for args in [("", 0, 1), ("e1", -1, 2), ("e1", 2, 2), ("e1", True, 3)]:
        with pytest.raises(ValueError):
            Span(*args)  # type: ignore[arg-type]


def test_span_map_delegates():
    span = Span("line_0", START, END)
    assert span.map(ORIGINAL, "x " + ORIGINAL).status == "shifted"


def test_diff_work_is_bounded_for_long_rewrites():
    long_a = "ab" * 20000 + "MID" + "cd" * 20000
    long_b = "ab" * 20000 + "mid" + "cd" * 20000
    started = time.monotonic()
    outside = map_to_effective(long_a, long_b, 0, 10)
    inside = map_to_effective(long_a, long_b, 40000, 40003)
    assert outside.status == "exact"
    assert inside.status == "degraded"

    huge_a = "".join(chr(0x4E00 + i % 3000) for i in range(6000))
    huge_b = huge_a[::-1]
    assert len(huge_a) * len(huge_b) > transcript_spans.MAX_DIFF_CELLS
    over = map_to_effective(huge_a, huge_b, 100, 120)
    assert over.status == "degraded"
    assert time.monotonic() - started < 5.0


def test_bound_falls_back_to_one_replaced_region(monkeypatch):
    original, effective = "aXcYb", "aZcWb"
    assert map_to_effective(original, effective, 2, 3).status == "exact"
    monkeypatch.setattr(transcript_spans, "MAX_DIFF_CELLS", 0)
    assert map_to_effective(original, effective, 2, 3).status == "degraded"
    assert map_to_effective(original, effective, 0, 1).status == "exact"
    assert map_to_effective(original, effective, 4, 5).status == "exact"


def test_over_bound_inputs_never_run_the_diff(monkeypatch):
    def fail(*_args, **_kwargs):
        raise AssertionError("diff must not run past the bound")

    monkeypatch.setattr(transcript_spans.difflib, "SequenceMatcher", fail)
    original = "start " + "x" * 2000 + " end"
    effective = "start " + "y" * 2000 + " end"
    assert transcript_spans.MAX_DIFF_CELLS < 2000 * 2000
    assert map_to_effective(original, effective, 0, 5).status == "exact"
    assert map_to_effective(original, effective, 100, 110).status == "degraded"
    assert map_to_effective(original, effective, 2007, 2010).status == "exact"


def _store(root):
    session = root / "synthetic"
    session.mkdir()
    lines = [
        {"type": "transcript", "text": "first line", "source": "mic"},
        {"type": "transcript", "text": "second line", "source": "sys"},
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines)
    )
    (session / "summary.md").write_text("summary")
    return RecordingDocumentStore(root)


def _identity(entry):
    return (
        entry.entry_id,
        entry.source_digest,
        entry.line_index,
        entry.original_text,
    )


def test_text_edit_and_remove_keep_the_anchor_identity(tmp_path):
    """The contract Span relies on: id, digest, line index, original survive."""
    store = _store(tmp_path)
    before = store.load_document("synthetic").entries
    target = before[1]
    edit = {
        "entry_id": target.entry_id,
        "expected_digest": target.source_digest,
        "text": "second line, corrected",
    }

    doc = store.load_document("synthetic")
    store.apply_edits(
        "synthetic",
        edits=[edit],
        mutation_id="edit",
        expected_revision=len(doc.receipts),
        expected_source_sha256=doc.source_sha256,
    )
    edited = store.load_document("synthetic").entries
    assert [_identity(e) for e in edited] == [_identity(e) for e in before]
    assert edited[1].text == "second line, corrected"
    assert edited[1].original_text == "second line"

    doc = store.load_document("synthetic")
    store.apply_edits(
        "synthetic",
        edits=[{**edit, "is_deleted": True}],
        mutation_id="remove",
        expected_revision=len(doc.receipts),
        expected_source_sha256=doc.source_sha256,
    )
    removed = store.load_document("synthetic").entries
    assert [_identity(e) for e in removed] == [_identity(e) for e in before]
    assert removed[1].is_deleted is True
    assert removed[1].original_text == "second line"

    span = Span(target.entry_id, 0, 6)
    assert span.map(removed[1].original_text, edited[1].text).status == "exact"
