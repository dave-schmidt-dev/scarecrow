"""Synthetic punctuation, fairness, cache and independent fence regressions."""

import json
import re
import threading

import pytest

from scarecrow.live_summary_requests import MAX_TRANSPORT_ATTEMPTS
from scarecrow.live_summary_sections import _Line
from scarecrow.live_transcript_format import (
    MAX_ATTEMPTS,
    MAX_CACHE_BYTES,
    MAX_CACHE_WINDOWS,
    exact_grammar,
    parse_format,
    validate_text,
    windows,
)
from tests.test_live_summary import FakeChild, batch
from tests.test_live_summary_activity import bound


@pytest.mark.parametrize(
    "raw,formatted",
    [
        ("were", "we're"),
        ("well", "we'll"),
        ("35", "3.5"),
        ("resign", "re-sign"),
        (".5", "5"),
        (".5", "..5"),
        ("..5", ".5"),
        (".5", '"\u0301.5'),
        ("3", "3.\u0301"),
        ("-3", "3"),
        ("35%", "35"),
        ("1,000", "1000"),
        ("students'", "students"),
        ("one two", "one new two"),
        ("one two", "one"),
        ("ß", "SS"),
        ("ς", "Σ"),
        ("İ", "i"),
        ("é", "e\u0301"),
    ],
)
def test_lexical_and_numeric_changes_rejected(raw, formatted):
    assert not validate_text(raw, formatted)


@pytest.mark.parametrize(
    "raw,formatted",
    [
        ("um i i don't know .5 -3 35% 1,000", "Um, I I don't know .5 -3 35% 1,000."),
        ("well-known were well resign 3.5", "Well-known were well resign 3.5!"),
        ("hello world", '"Hello world."'),
        ("ß ς İ é", "ß, ς İ é."),
    ],
)
def test_case_edge_punctuation_and_disfluencies_preserved(raw, formatted):
    assert validate_text(raw, formatted)


def test_quote_grammar_emits_json_escaped_bytes_and_maps_to_entries():
    grammar = exact_grammar('hello "world"')
    prefix = grammar.split("prefix ::= ")[1].splitlines()[0]
    emitted = [
        json.loads(literal) for literal in re.findall(r'"(?:\\.|[^"\\])*"', prefix)
    ]
    assert '\\"' in emitted
    assert '"' not in emitted  # A raw quote would terminate the JSON value.
    window = windows(
        [_Line("a", "mic", "hello", 0), _Line("b", "mic", "world", 1)], {}, {}
    )[0]
    result = parse_format(json.dumps({"text": '"Hello world."'}), window)
    assert result["texts"] == ['"Hello', 'world."']
    assert [m["entry_id"] for m in result["members"]] == ["a", "b"]
    assert parse_format('{"text":"hello","text":"world"}', window) is None
    assert parse_format("```json\n{}\n```", window) is None
    assert (
        parse_format(
            json.dumps({"text": "Hello world."}), window, {"finish_reason": "length"}
        )
        is None
    )


def test_windows_bind_splits_speakers_source_and_corrected_text():
    lines = [_Line("a~1", "mic", "hello", 0), _Line("a~2", "mic", "world", 1)]
    speakers = {"a~1": "ls:1", "a~2": "ls:1"}
    first = windows(lines, speakers, {"a~1": "a", "a~2": "a"})
    assert len(first) == 1
    assert [m["parent_id"] for m in first[0]["members"]] == ["a", "a"]
    changed = windows([lines[0], _Line("a~2", "mic", "edited", 1)], speakers, {})
    assert changed[0]["window_id"] != first[0]["window_id"]
    assert len(windows(lines, {**speakers, "a~2": "ls:2"}, {})) == 2
    assert first[0]["window_id"] != windows(lines, speakers, {})[0]["window_id"]


class FormattingChild(FakeChild):
    def __init__(self, gate=None):
        super().__init__()
        self.kinds = []
        self.format_gate = gate
        self.entered = threading.Event()
        self.invalid = False

    def generate_request(self, request, **kwargs):
        self.kinds.append(request.kind)
        if request.kind == "format":
            assert request.grammar
            self.entered.set()
            if self.format_gate:
                assert self.format_gate.wait(3)
            return (
                "{}"
                if self.invalid
                else json.dumps(
                    {
                        "text": request.prompt[:1].upper()
                        + request.prompt[1:].rstrip()
                        + "."
                    }
                )
            )
        return json.dumps(batch(""))


def formatting_bound(tmp_path, child=None):
    child = child or FormattingChild()
    scheduler, clock, transcriber, signals, summary = bound(tmp_path, child)
    emitted = []
    scheduler._format_emit = emitted.append
    scheduler._last_refresh = clock()
    return scheduler, clock, transcriber, signals, summary, emitted, child


def finish(scheduler):
    worker = scheduler._worker
    assert worker is not None
    worker.join(3)
    assert not worker.is_alive()


def test_continuously_due_summaries_have_finite_format_slots_one_child(tmp_path):
    scheduler, clock, _, _, _, emitted, child = formatting_bound(tmp_path)
    for n in range(4):
        line = _Line(f"line_{n}", "mic", "word " * 75, n)
        scheduler._all_lines.append(line)
        scheduler._invalidate_format_windows()
        scheduler._entries.append((line.entry_id, "mic"))
        scheduler._pending_lines = [line]
        scheduler._pending_words = 75
        clock.advance(5)
        scheduler._maybe_start_refresh()
        finish(scheduler)
        scheduler._maybe_start_refresh()
        finish(scheduler)
    assert child.kinds == ["summary", "format"] * 4
    assert scheduler._child is child
    assert any(event["windows"] for event in emitted)
    assert not scheduler._transport_failures and scheduler._content_failures == 0


def test_human_edit_during_inference_and_stop_fence_late_output(tmp_path):
    gate = threading.Event()
    child = FormattingChild(gate)
    scheduler, _, _, _, _, emitted, _ = formatting_bound(tmp_path, child)
    scheduler._all_lines = [_Line("a", "mic", "original", 0)]
    scheduler._entries = [("a", "mic")]
    scheduler._maybe_start_refresh()
    assert child.entered.wait(2)
    scheduler._all_lines = [_Line("a", "mic", "human edited", 0)]
    scheduler._invalidate_format_windows()
    gate.set()
    finish(scheduler)
    assert not emitted
    gate.clear()
    child.entered.clear()
    scheduler._format_next = 0
    scheduler._maybe_start_refresh()
    assert child.entered.wait(2)
    scheduler._session_epoch += 1
    scheduler._session_dir = None
    gate.set()
    finish(scheduler)
    assert not emitted


def test_load_deferral_abandonment_does_not_spend_content_attempts(tmp_path):
    gate = threading.Event()
    child = FormattingChild(gate)
    scheduler, clock, transcriber, _, _, emitted, _ = formatting_bound(tmp_path, child)
    scheduler._all_lines = [_Line("a", "mic", "hello world", 0)]
    scheduler._entries = [("a", "mic")]
    transcriber.pending = 1
    scheduler._maybe_start_refresh()
    assert scheduler._worker is None
    transcriber.pending = 0
    scheduler._maybe_start_refresh()
    assert child.entered.wait(2)
    transcriber.pending = 1
    scheduler._poll_admission()
    clock.advance(61)
    scheduler._poll_admission()
    gate.set()
    finish(scheduler)
    assert scheduler._format_attempts == {}
    assert not emitted
    assert scheduler._format_slot is False


def test_content_retries_and_transport_budgets_are_independent(tmp_path):
    child = FormattingChild()
    child.invalid = True
    scheduler, clock, _, _, _, emitted, _ = formatting_bound(tmp_path, child)
    scheduler._all_lines = [_Line("a", "mic", "hello", 0)]
    scheduler._entries = [("a", "mic")]
    for _ in range(MAX_ATTEMPTS):
        clock.advance(5)
        scheduler._maybe_start_refresh()
        finish(scheduler)
    assert scheduler._format_candidate() is None
    assert len(child.kinds) == MAX_ATTEMPTS
    assert emitted[-1]["warnings"] == ["transcript_format_unavailable"]
    assert scheduler._content_failures == 0 and not scheduler._transport_failures
    assert MAX_TRANSPORT_ATTEMPTS == 3


def test_long_session_cache_and_snapshot_stay_bounded_without_raw_mutation(tmp_path):
    scheduler, _, _, _, _, emitted, _ = formatting_bound(tmp_path)
    lines = [
        _Line(f"a{n}", "mic" if n % 2 else "sys", "word " * 20, n) for n in range(300)
    ]
    scheduler._all_lines = lines
    scheduler._entries = [(line.entry_id, line.source) for line in lines]
    for window in scheduler._format_windows():
        parsed = parse_format(
            json.dumps({"text": window["members"][0]["raw"].strip() + "."}), window
        )
        scheduler._accept_format(parsed)
    scheduler._emit_format([])
    snapshot = scheduler.format_snapshot()
    assert (
        len(json.dumps(snapshot["windows"], ensure_ascii=False).encode())
        <= MAX_CACHE_BYTES
    )
    assert len(snapshot["windows"]) <= MAX_CACHE_WINDOWS
    assert len(json.dumps(snapshot, ensure_ascii=False).encode()) < 144 * 1024
    assert scheduler._all_lines == lines
    assert emitted[-1]["windows"] == []
    scheduler._format_attempts = {
        w["window_id"]: 3 for w in scheduler._format_windows()
    }
    scheduler._format_reconcile()
    assert len(scheduler._format_attempts) <= MAX_CACHE_WINDOWS * 2


def test_recording_sequence_continues_on_runtime_restart_with_empty_raw_fallback(
    tmp_path,
):
    scheduler, _, _, _, _, emitted, _ = formatting_bound(tmp_path)
    (tmp_path / "live_transcript_format.json").write_text(
        json.dumps(
            {
                "session_id": str(tmp_path),
                "sequence": 19,
                "snapshot": True,
                "windows": [],
            }
        )
    )
    scheduler._begin_format_cache()
    assert emitted[-1]["snapshot"] is True
    assert emitted[-1]["sequence"] == 20
    assert emitted[-1]["windows"] == []
    assert (
        json.loads((tmp_path / "live_transcript_format.json").read_text())["sequence"]
        == 20
    )


def test_cache_write_failure_remains_visible_without_losing_valid_increment(
    tmp_path, monkeypatch
):
    scheduler, _, _, _, _, emitted, _ = formatting_bound(tmp_path)

    def unavailable():
        raise OSError("synthetic write failure")

    monkeypatch.setattr(scheduler, "_save_format_cache", unavailable)
    window = windows([_Line("a", "mic", "hello", 0)], {}, {})[0]
    accepted = parse_format(json.dumps({"text": "Hello."}), window)
    scheduler._accept_format(accepted)
    assert emitted[-1]["windows"] == [accepted]
    assert emitted[-1]["warnings"] == ["transcript_format_unavailable"]


def test_grammar_every_case_variant_passes_independent_validator():
    for token in ["hello", "ß", "ς", "İ", "é", "école", "iİ"]:
        grammar = exact_grammar(token)
        token_rule = grammar.split("t0 ::= ")[1].splitlines()[0]
        literals = re.findall(r'"(?:\\.|[^"\\])*"', token_rule)
        variants = [json.loads('"' + json.loads(value) + '"') for value in literals]
        assert variants
        assert all(validate_text(token, variant) for variant in variants)
        if token == "école":
            assert "éCOLE" in variants
        if token == "iİ":
            assert "Iİ" in variants


def test_window_memo_idle_and_real_append_edit_regroup_invalidation(
    tmp_path, monkeypatch
):
    import scarecrow.live_transcript_format as module

    scheduler, _, _, _, _, _, _ = formatting_bound(tmp_path)
    scheduler._all_lines = [_Line(str(n), "mic", "words", n) for n in range(2000)]
    scheduler._entries = [(line.entry_id, line.source) for line in scheduler._all_lines]
    calls = []
    original = module.windows
    monkeypatch.setattr(
        module, "windows", lambda *args: (calls.append(1), original(*args))[1]
    )
    for _ in range(20):
        scheduler._format_reconcile()
        scheduler._format_candidate()
        scheduler._format_windows()
    assert len(calls) == 1
    (tmp_path / "transcript.jsonl").write_text(
        json.dumps({"type": "transcript", "text": "new words"}) + "\n"
    )
    scheduler._read_transcript()
    scheduler._format_windows()
    assert len(calls) == 2
    scheduler._all_lines[0] = _Line("0", "mic", "human edited", 0)
    scheduler._invalidate_format_windows()
    changed = scheduler._format_windows()[0]["window_id"]
    assert len(calls) == 3
    assert changed != original([_Line("0", "mic", "words", 0)], {}, {})[0]["window_id"]
    # A journal rename/reassignment changes its input revision even at idle.
    (tmp_path / "speaker_ops.jsonl").write_text(
        json.dumps(
            {"op": "detect", "entry_id": "0", "speaker_id": "ls:7", "confidence": 1}
        )
        + "\n"
    )
    scheduler._poll_speaker_ops()
    scheduler._format_windows()
    assert len(calls) == 4


def test_initial_format_callback_failure_does_not_prevent_summary_start(
    tmp_path, caplog
):
    from scarecrow.live_summary import LiveSummaryScheduler

    called = threading.Event()
    scheduler = LiveSummaryScheduler(
        gguf_path="synthetic.gguf",
        format_emit=lambda _: (_ for _ in ()).throw(RuntimeError("synthetic callback")),
    )
    scheduler._run = called.set
    scheduler.begin(tmp_path)
    try:
        assert called.wait(2)
        assert scheduler._thread is not None
        assert "Initial transcript format emit failed" in caplog.text
        assert scheduler.format_snapshot()["snapshot"] is True
    finally:
        scheduler.end()
