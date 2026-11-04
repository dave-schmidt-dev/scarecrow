"""Confirmed earlier recordings in live summary prompts (FEAT-PRIOR-CONTEXT P3)."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from scarecrow import live_summary_prior
from scarecrow.live_summary import PASS_A_SYSTEM
from scarecrow.live_summary_context import CONTEXT_REBASE_INPUT_BYTES, context_signature
from scarecrow.live_summary_prior import live_prior_block
from scarecrow.live_summary_sections import CONTEXT_REBASE_SYSTEM, _Line
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.prior_context.block import FENCE_OPEN, LIVE_MAX_CHARS, build_block
from scarecrow.prior_context.identity import recording_key
from scarecrow.prior_context.signature import signature_for
from scarecrow.prior_context.store import CONFIRMED, DENIED, FILENAME, REMOVED, Link
from scarecrow.prior_context.store import record_decision as decide
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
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

    # Effective direct sources are rendered newest first.
    sources.reverse()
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
    tmp_path,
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

    # The resolver's paths are reused; the source-render loop shares the same
    # absolute deadline and defers the second row once it is exhausted.
    from scarecrow.prior_context.connections import resolve_effective_connections

    effective = resolve_effective_connections(store_for(tmp_path), current)
    values = iter((0.0, 0.0, 1.01))
    block, complete, deferred = live_summary_prior._live_prior_block_result(
        current,
        deadline=1.0,
        clock=lambda: next(values, 1.01),
        effective=effective,
    )

    assert complete is False
    assert deferred == 1
    assert "Keep the approval" in block


def test_scheduler_retries_incomplete_prior_context_without_sidecar_change(
    tmp_path, monkeypatch, caplog
):
    current, earlier = _library(tmp_path)
    _confirm(current, earlier)
    scheduler, *_ = bound(current)
    clock_value = [0.0]
    calls = []

    def staged_result(_directory, **_kwargs):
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


def test_scheduler_resolves_graph_once_and_reuses_paths_for_rendering(
    tmp_path, monkeypatch
):
    current, earlier = _library(tmp_path)
    _confirm(current, earlier)
    scheduler, *_ = bound(current)
    from scarecrow.prior_context import connections

    original = connections.resolve_effective_connections
    calls = []

    def counted(*args, **kwargs):
        calls.append(None)
        return original(*args, **kwargs)

    monkeypatch.setattr(connections, "resolve_effective_connections", counted)
    scheduler._poll_prior_context()
    assert len(calls) == 1
    assert "Freeze the vendor list" in scheduler._prior_block

    scheduler._poll_prior_context()
    assert len(calls) == 1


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
        '/// "Title, date"', 1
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


def test_optional_series_setup_is_in_context_and_unselected_start_bypasses_catalog():
    root = Path(__file__).parents[1] / "native/ScarecrowMac"
    banner = (root / "Views/ScarecrowPriorContextBanner.swift").read_text(
        encoding="utf-8"
    )
    annotations = (root / "Views/ScarecrowMacContentView+Annotations.swift").read_text(
        encoding="utf-8"
    )
    layout = (root / "Views/ScarecrowMacContentView+Layout.swift").read_text(
        encoding="utf-8"
    )
    links_view = (root / "Views/ScarecrowRecordingLinksView.swift").read_text(
        encoding="utf-8"
    )
    series = (root / "ViewModels/ScarecrowPriorContextSeriesModel.swift").read_text(
        encoding="utf-8"
    )
    controls_path = root / "ViewModels/ScarecrowLocalRecorderViewModel+Controls.swift"
    controls = controls_path.read_text(encoding="utf-8")

    assert "preStartSeriesPicker" not in banner
    assert (
        "ScarecrowPriorContextSeriesControls(model: model.priorContextModel)"
        in annotations
    )
    assert "scarecrow.context.selectedSeries" in layout
    assert 'Text("Inherited")' in links_view
    assert 'Label("Connection results are partial."' in links_view
    assert "guard selectedSeriesID != nil else { return false }" in series
    start = controls.split("public func start()", 1)[1].split(
        "private func requestMicrophonePermission", 1
    )[0]
    assert "seriesModel.requiresPreparation" in start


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
        lambda directory, **kwargs: (
            calls.append(directory) or real(directory, **kwargs)
        ),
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


def test_live_prior_block_resolves_inherited_connections(tmp_path):
    w1 = make_recording(
        tmp_path,
        "2026-10-01_10-00-00_w1",
        title="Class 1",
        summary="Class 1 summary",
        points=("First lecture concept",),
        tasks=(("Read chapter 1", False),),
    )
    assert signature_for(store_for(tmp_path), w1) is not None

    w2 = make_recording(
        tmp_path,
        "2026-10-08_10-00-00_w2",
        title="Class 2",
        summary="Class 2 summary",
        points=("Second lecture concept",),
        tasks=(("Read chapter 2", False),),
    )
    assert signature_for(store_for(tmp_path), w2) is not None

    w3 = make_recording(tmp_path, "2026-10-15_10-00-00_w3")

    # w2 confirms w1; w3 confirms w2
    decide(w2, Link(recording_key(w1), CONFIRMED, address=w1.name, title="Class 1"))
    decide(w3, Link(recording_key(w2), CONFIRMED, address=w2.name, title="Class 2"))

    block = live_prior_block(w3)
    assert "Class 2" in block
    assert "Second lecture concept" in block
    assert "Class 1" in block
    assert "First lecture concept" in block

    # If w3 removes inherited w1, w1 is dropped from w3's live block
    decide(w3, Link(recording_key(w1), REMOVED, address=w1.name))
    block_removed = live_prior_block(w3)
    assert "Second lecture concept" in block_removed
    assert "First lecture concept" not in block_removed


def test_incomplete_suggest_and_browse_keep_decodable_diagnostics(tmp_path):
    current = make_recording(tmp_path, "2026-10-20_10-00-00_current")
    ancestor = make_recording(tmp_path, "2026-10-10_09-00-00_ancestor")
    candidate = make_recording(tmp_path, "2026-10-05_09-00-00_independent")
    decide(current, Link(recording_key(ancestor), CONFIRMED, address=ancestor.name))
    (ancestor / FILENAME).write_text("{malformed")
    runtime = RuntimeCoordinator(recordings_root=tmp_path)

    def request(action):
        return RuntimeCommand(
            CommandName.PRIOR_CONTEXT,
            request_id="diagnostics-test",
            payload={"action": action, "address": current.name},
        )

    try:
        suggested = runtime.dispatch(request("suggest"))
        assert suggested.ok
        assert suggested.payload["complete"] is False
        assert suggested.payload["suggestions"] == []
        assert suggested.payload["diagnostics"]["reason"] == "incomplete_traversal"
        assert type(suggested.payload["diagnostics"]["eligible"]) is int
        assert suggested.payload["diagnostics"]["eligible"] == 0

        browsed = runtime.dispatch(request("series_browse"))
        assert browsed.ok
        assert browsed.payload["complete"] is False
        assert recording_key(candidate) in {
            row["target_key"] for row in browsed.payload["candidates"]
        }
        assert recording_key(ancestor) not in {
            row["target_key"] for row in browsed.payload["candidates"]
        }
        assert browsed.payload["diagnostics"]["eligible"] >= 1
    finally:
        runtime.shutdown()


@pytest.mark.parametrize("title", ["🦉" * 100, "/" * 200])
def test_inherited_list_keeps_multibyte_chain_within_wire_budget(tmp_path, title):
    from scarecrow.native_runtime import prior_context as runtime_prior_context

    root = make_recording(tmp_path, "2026-10-31_10-00-00_current")
    chain = []
    newer = root
    for index in range(110):
        day = datetime(2026, 10, 30) - timedelta(days=index)
        older = make_recording(
            tmp_path,
            f"{day:%Y-%m-%d}_09-00-00_segment-{index:03d}",
            title=title,
        )
        decide(
            newer,
            Link(
                recording_key(older),
                CONFIRMED,
                address=older.name,
                title=title,
                decided_at="2026-10-31T10:01:00Z" if index == 0 else "",
            ),
        )
        chain.append(older)
        newer = older

    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    command = RuntimeCommand(
        CommandName.PRIOR_CONTEXT,
        request_id="wire-budget-test",
        payload={
            "action": "list",
            "address": root.name,
            "include_inherited_metadata": True,
        },
    )
    try:
        response = runtime.dispatch(command)
        assert response.ok
        assert (
            len(
                json.dumps(response.payload, ensure_ascii=False)
                .replace("/", "\\/")
                .encode("utf-8")
            )
            <= runtime_prior_context.PRIOR_CONTEXT_LIST_SAFE_BYTES
        )
        rows = response.payload["links"]
        assert len(rows) < len(chain)
        assert response.payload["complete"] is False
        assert rows[0]["target_key"] == recording_key(chain[0])
        assert "inherited" not in rows[0]
        assert rows[1]["target_key"] == recording_key(chain[1])
        assert rows[1]["inherited"] is True
    finally:
        runtime.shutdown()


def test_ancestor_dependency_fingerprint_updates_live_block(tmp_path, monkeypatch):
    w1 = make_recording(
        tmp_path,
        "2026-10-01_10-00-00_w1",
        title="Class 1",
        points=("Point from w1",),
    )
    assert signature_for(store_for(tmp_path), w1) is not None

    w2 = make_recording(
        tmp_path,
        "2026-10-08_10-00-00_w2",
        title="Class 2",
        points=("Point from w2",),
    )
    assert signature_for(store_for(tmp_path), w2) is not None

    w3 = make_recording(tmp_path, "2026-10-15_10-00-00_w3")
    decide(w3, Link(recording_key(w2), CONFIRMED, address=w2.name, title="Class 2"))

    clock_val = [100.0]
    monkeypatch.setattr(live_summary_prior, "monotonic", lambda: clock_val[0])

    scheduler, *_ = bound(w3)
    scheduler._poll_prior_context()
    assert "Point from w2" in scheduler._prior_block
    assert "Point from w1" not in scheduler._prior_block

    # Now w2 confirms w1, but w3 sidecar is NOT touched
    decide(w2, Link(recording_key(w1), CONFIRMED, address=w1.name, title="Class 1"))

    # Immediately polling w3 (before 15 seconds) does not check ancestors
    scheduler._poll_prior_context()
    assert "Point from w1" not in scheduler._prior_block

    # After 15 seconds, polling checks the ancestor fingerprint and rebuilds.
    clock_val[0] += 16.0
    scheduler._poll_prior_context()
    assert "Point from w1" in scheduler._prior_block
