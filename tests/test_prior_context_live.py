"""Confirmed earlier recordings in live summary prompts (FEAT-PRIOR-CONTEXT P3)."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from pathlib import Path

import pytest

from scarecrow import live_summary_prior
from scarecrow.live_summary import PASS_A_SYSTEM
from scarecrow.live_summary_context import CONTEXT_REBASE_INPUT_BYTES, context_signature
from scarecrow.live_summary_prior import live_prior_block
from scarecrow.live_summary_sections import CONTEXT_REBASE_SYSTEM, _Line
from scarecrow.prior_context.block import FENCE_OPEN, LIVE_MAX_CHARS, build_block
from scarecrow.prior_context.identity import recording_key
from scarecrow.prior_context.signature import signature_for
from scarecrow.prior_context.store import CONFIRMED, DENIED, REMOVED, Link
from scarecrow.prior_context.store import record_decision as decide
from tests._prior_context_support import make_recording, store_for
from tests.test_live_summary import FakeChild, sections
from tests.test_live_summary_activity import bound
from tests.test_live_summary_annotations import rebase_output


def _library(tmp_path):
    current = make_recording(tmp_path, "2026-10-20_10-00-00_launch-budget")
    earlier = make_recording(
        tmp_path,
        "2026-10-10_09-00-00_launch-budget",
        title="Launch budget review",
        summary="We reviewed the launch budget. The vendor quote is pending.",
        points=("Freeze the vendor list",),
        tasks=(("(Ana) Get the vendor quote", False),),
    )
    # The earlier recording's Stop hook caches its signature.
    assert signature_for(store_for(tmp_path), earlier) is not None
    return current, earlier


def _confirm(current, earlier, state=CONFIRMED):
    decide(current, Link(recording_key(earlier), state, address=earlier.name))


def test_signature_without_links_is_unchanged():
    contexts = {"ctx": (2, {"text": "Interview"})}
    names = {"ls:mic": "AP"}
    legacy = json.dumps(
        {
            "contexts": [["ctx", 2]],
            "speaker_names": [["ls:mic", "AP"]],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    expected = hashlib.sha256(legacy.encode("utf-8")).hexdigest()
    assert context_signature(contexts, names) == expected
    assert context_signature(contexts, names, "") == expected
    assert context_signature(contexts, names, "d" * 64) != expected


def test_live_block_quotes_decisions_and_tasks_but_no_excerpts(tmp_path):
    current, earlier = _library(tmp_path)
    assert live_prior_block(current) == ""
    _confirm(current, earlier, DENIED)
    assert live_prior_block(current) == ""
    _confirm(current, earlier)
    block = live_prior_block(current)
    assert FENCE_OPEN in block and len(block) <= LIVE_MAX_CHARS
    assert "Launch budget review" in block
    assert "- Freeze the vendor list" in block
    assert "- (Ana) Get the vendor quote" in block
    assert "We reviewed the launch budget" not in block


@pytest.mark.parametrize("budget", [0, 300])
def test_live_block_uses_configured_budget_within_rebase_ceiling(
    tmp_path, monkeypatch, budget
):
    from scarecrow.config import config

    current, earlier = _library(tmp_path)
    _confirm(current, earlier)
    monkeypatch.setattr(config, "PRIOR_CONTEXT_LIVE_MAX_CHARS", budget)
    block = live_prior_block(current)
    assert (FENCE_OPEN in block) if budget else block == ""
    assert len(block) <= budget < LIVE_MAX_CHARS


@pytest.mark.parametrize("symbol", ["x", "界", "🦉"])
def test_tuned_live_budget_keeps_whole_links_within_utf8_ceiling(
    tmp_path, monkeypatch, symbol
):
    from scarecrow.config import Config, config

    monkeypatch.setenv("SCARECROW_PRIOR_CONTEXT_LIVE_MAX_CHARS", "12288")
    budget = Config().PRIOR_CONTEXT_LIVE_MAX_CHARS
    monkeypatch.setattr(config, "PRIOR_CONTEXT_LIVE_MAX_CHARS", budget)
    current = make_recording(tmp_path, "2026-10-20_10-00-00_current")
    sources = []
    for index in range(7):
        earlier = make_recording(
            tmp_path,
            f"2026-10-{index + 1:02}_09-00-00_earlier",
            title=symbol * 120,
            points=tuple(symbol * 299 + str(n) for n in range(3)),
            tasks=tuple((symbol * 299 + str(n), False) for n in range(3, 6)),
        )
        signature = signature_for(store_for(tmp_path), earlier)
        assert signature is not None
        sources.append(signature.source())
        _confirm(current, earlier)

    unbounded = build_block(sources, terms=(), max_chars=100_000).text
    assert len(unbounded.encode("utf-8")) > CONTEXT_REBASE_INPUT_BYTES
    expected = ""
    for count in range(1, len(sources) + 1):
        candidate = build_block(sources[:count], terms=(), max_chars=100_000).text
        if (
            len(candidate) > budget
            or len(candidate.encode("utf-8")) > CONTEXT_REBASE_INPUT_BYTES
        ):
            break
        expected = candidate
    actual = live_prior_block(current)
    assert actual == expected
    assert actual and len(actual) <= budget
    assert len(actual.encode("utf-8")) <= CONTEXT_REBASE_INPUT_BYTES


def test_live_block_skips_a_recording_without_a_current_signature(tmp_path):
    current, earlier = _library(tmp_path)
    _confirm(current, earlier)
    (earlier / "summary.md").write_text("# Changed\n\nNew summary.\n")
    # Stale cache: the scheduler never takes a document lock to rebuild it.
    assert live_prior_block(current) == ""


def test_live_block_reports_confirmed_links_deferred_by_shared_deadline(
    tmp_path, monkeypatch
):
    current, first = _library(tmp_path)
    second = make_recording(
        tmp_path,
        "2026-10-11_09-00-00_second-prior",
        title="Second earlier review",
        summary="A second cached prior decision.",
        points=("Keep the approval",),
    )
    assert signature_for(store_for(tmp_path), second) is not None
    _confirm(current, first)
    _confirm(current, second)
    clock_value = [0.0]

    def resolve_one_then_exhaust(root, key, address, *, deadline, clock):
        if key == recording_key(first):
            return first
        clock_value[0] = deadline + 0.01
        return None

    monkeypatch.setattr(live_summary_prior, "resolve", resolve_one_then_exhaust)
    block, complete, deferred = live_summary_prior._live_prior_block_result(
        current, deadline_s=1.0, clock=lambda: clock_value[0]
    )

    assert complete is False
    assert deferred == 1
    assert "Freeze the vendor list" in block


def test_scheduler_retries_incomplete_prior_context_without_sidecar_change(
    tmp_path, monkeypatch, caplog
):
    current, earlier = _library(tmp_path)
    _confirm(current, earlier)
    scheduler, *_ = bound(current)
    clock_value = [0.0]
    calls = []

    def staged_result(_directory):
        calls.append(None)
        if len(calls) == 1:
            return "partial prior block", False, 1
        return "complete prior block", True, 0

    monkeypatch.setattr(live_summary_prior, "monotonic", lambda: clock_value[0])
    monkeypatch.setattr(live_summary_prior, "_live_prior_block_result", staged_result)

    scheduler._poll_prior_context()
    assert scheduler._prior_block == "partial prior block"
    assert scheduler._prior_incomplete is True
    scheduler._poll_prior_context()
    assert len(calls) == 1

    clock_value[0] = live_summary_prior.PRIOR_CONTEXT_RETRY_SECONDS
    scheduler._poll_prior_context()
    assert len(calls) == 2
    assert scheduler._prior_block == "complete prior block"
    assert scheduler._prior_incomplete is False
    assert "deferred 1 confirmed link(s)" in caplog.text


def test_prior_context_banner_actions_remain_nonfocusable():
    source_path = (
        Path(__file__).parents[1]
        / "native/ScarecrowMac/Views/ScarecrowPriorContextBanner.swift"
    )
    source = source_path.read_text(encoding="utf-8")
    suggestion = source.split("private func suggestionRow", 1)[1].split(
        "private func manualCandidateRow", 1
    )[0]
    manual = source.split("private func manualCandidateRow", 1)[1].split(
        "private var selectionBinding", 1
    )[0]

    def buttons(section):
        lines = section.splitlines()
        starts = [
            index
            for index, line in enumerate(lines)
            if line.lstrip().startswith(("Button(", "Button {"))
        ]
        return [
            "\n".join(
                lines[
                    start : starts[offset + 1]
                    if offset + 1 < len(starts)
                    else len(lines)
                ]
            )
            for offset, start in enumerate(starts)
        ]

    suggestion_buttons = buttons(suggestion)
    manual_buttons = buttons(manual)
    assert len(suggestion_buttons) == 4
    assert len(manual_buttons) == 2
    assert all(".focusable(false)" in button for button in suggestion_buttons)
    assert all(".focusable(false)" in button for button in manual_buttons)


def test_scheduler_appends_block_and_rereads_only_on_sidecar_change(
    tmp_path, monkeypatch
):
    current, earlier = _library(tmp_path)
    scheduler, *_ = bound(current)
    calls = []
    real = live_summary_prior._live_prior_block_result
    monkeypatch.setattr(
        live_summary_prior,
        "_live_prior_block_result",
        lambda directory: calls.append(directory) or real(directory),
    )
    baseline = scheduler._meeting_system_prompt(PASS_A_SYSTEM)
    scheduler._poll_prior_context()
    assert calls == []  # no sidecar: nothing to read
    assert scheduler._prior_digest == ""

    _confirm(current, earlier)
    scheduler._poll_prior_context()
    scheduler._poll_prior_context()
    assert len(calls) == 1
    assert scheduler._prior_digest
    system = scheduler._meeting_system_prompt(PASS_A_SYSTEM)
    assert system.startswith(baseline + "\n\n")
    assert FENCE_OPEN in system and "Freeze the vendor list" in system

    _confirm(current, earlier, REMOVED)
    scheduler._poll_prior_context()
    assert len(calls) == 2
    assert scheduler._prior_digest == ""
    assert scheduler._meeting_system_prompt(PASS_A_SYSTEM) == baseline


def _rebase_count(child):
    return sum(
        1 for system, _ in child.prompts if system.startswith(CONTEXT_REBASE_SYSTEM)
    )


def test_rebase_fires_only_when_links_change(tmp_path):
    current, earlier = _library(tmp_path)
    child = FakeChild()
    scheduler, *_ = bound(current, child)
    prior = sections("Budget overview")
    prior["key_points"] = [{"id": "point-1", "text": "Budget point", "t": 4.0}]
    scheduler._stored_state = deepcopy(prior)
    scheduler._all_lines = [_Line("line-1", "mic", "Synthetic budget line.", 1.0)]
    scheduler._entries = [("line-1", "mic")]
    scheduler._included_entries = {"line-1"}

    scheduler._poll_prior_context()
    scheduler._update_display(scheduler._generation)
    scheduler._update_display(scheduler._generation)
    assert _rebase_count(child) == 0  # no links, no CONTEXT: nothing to rebase

    _confirm(current, earlier)
    scheduler._poll_prior_context()
    child.responses.append(rebase_output("Budget overview with history"))
    scheduler._update_display(scheduler._generation)
    assert _rebase_count(child) == 1
    rebase_system = next(
        system
        for system, _ in child.prompts
        if system.startswith(CONTEXT_REBASE_SYSTEM)
    )
    assert FENCE_OPEN in rebase_system

    scheduler._poll_prior_context()  # sidecar unchanged
    scheduler._update_display(scheduler._generation)
    assert _rebase_count(child) == 1

    _confirm(current, earlier, REMOVED)
    scheduler._poll_prior_context()
    child.responses.append(rebase_output("Budget overview"))
    scheduler._update_display(scheduler._generation)
    assert _rebase_count(child) == 2
