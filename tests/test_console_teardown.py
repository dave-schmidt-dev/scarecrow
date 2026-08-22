"""Tests for `run_console_teardown` -- the post-TUI shutdown printout.

This block used to live inline in `main()`'s `finally`, where nothing could
execute it: reaching it needs a real TUI to exit first. The ordering it
implements is not cosmetic -- phase 2 compresses the WAV away, so metrics
collected before it name files that are gone by the time anything prints.
These tests drive the extracted function directly and assert on what the user
sees, so a reorder shows up as different text rather than as a review miss.

The last test is structural: after extraction, `main()`'s only remaining tie
to any of this is a single call in its `finally`. Moving that call to `else`
would silently drop the whole teardown on the Ctrl+C path, which is the exact
path it exists for, and no behavioural test here would notice.
"""

from __future__ import annotations

import ast
import logging
from pathlib import Path

import scarecrow.__main__ as main_module
from scarecrow.__main__ import run_console_teardown


class _FakeApp:
    """Records the teardown calls it receives, in order.

    `_collect_shutdown_metrics` deliberately reports a *different* audio file
    depending on how far teardown has got, mirroring the real compression:
    that is what lets a test tell "collected after both phases" from
    "collected early and printed later".
    """

    def __init__(
        self,
        *,
        discard_mode: bool = False,
        skip_summary: bool = False,
        summary_path: Path | None = None,
        fail_phase_1: bool = False,
        fail_phase_2: bool = False,
    ) -> None:
        self.calls: list[str] = []
        self._discard_mode = discard_mode
        self._skip_summary = skip_summary
        self._summary_path = summary_path
        self._fail_phase_1 = fail_phase_1
        self._fail_phase_2 = fail_phase_2
        # A stale value from the pre-teardown collect. If this is what gets
        # printed, the re-collect was skipped.
        self._shutdown_summary = "  Audio: STALE-audio.wav"
        self._audio_name = "audio.raw"

    def cleanup_after_exit(self) -> None:
        self.calls.append("phase1")
        self._audio_name = "audio.wav"
        if self._fail_phase_1:
            raise RuntimeError("phase 1 exploded")

    def post_exit_cleanup(self) -> None:
        self.calls.append("phase2")
        self._audio_name = "audio.flac"
        if self._fail_phase_2:
            raise RuntimeError("phase 2 exploded")

    def _collect_shutdown_metrics(self) -> str:
        self.calls.append("collect")
        return f"  Audio: {self._audio_name}"


def test_the_printed_summary_is_collected_after_both_phases(capsys):
    app = _FakeApp()

    run_console_teardown(app)

    out = capsys.readouterr().out
    assert app.calls == ["phase1", "phase2", "collect"]
    # Collected before phase 2 would name the WAV that compression removed;
    # not re-collected at all would print the stale pre-teardown string.
    assert "audio.flac" in out
    assert "audio.wav" not in out
    assert "Done." in out


def test_a_phase_1_failure_does_not_skip_phase_2(capsys, caplog):
    # Phase 2 is what releases the .active marker (INV-5), so a phase 1
    # crash that took phase 2 with it would leave the session marked live.
    app = _FakeApp(fail_phase_1=True)

    with caplog.at_level(logging.ERROR, logger="scarecrow.__main__"):
        run_console_teardown(app)

    out = capsys.readouterr().out
    assert app.calls == ["phase1", "phase2", "collect"]
    assert "Phase 1 cleanup failed" in caplog.text
    assert "Done." in out


def test_a_phase_2_failure_reassures_the_user_and_still_prints_the_summary(
    capsys, caplog
):
    app = _FakeApp(fail_phase_2=True)

    with caplog.at_level(logging.ERROR, logger="scarecrow.__main__"):
        run_console_teardown(app)

    out = capsys.readouterr().out
    assert "Phase 2 cleanup failed" in caplog.text
    assert "Post-processing failed" in out
    assert "your recording and transcript are safe" in out
    # The failure must not cost the user the summary of what was captured.
    assert "audio.flac" in out
    assert "Done." in out


def test_a_discarded_session_runs_neither_phase(capsys):
    app = _FakeApp(discard_mode=True)

    run_console_teardown(app)

    out = capsys.readouterr().out
    assert app.calls == []
    assert "Session discarded." in out
    # The pre-teardown collect is all a discarded session has; there is no
    # finalized audio to re-describe.
    assert "STALE-audio.wav" in out
    assert "Done." not in out


def test_a_discarded_session_with_no_summary_prints_only_the_notice(capsys):
    app = _FakeApp(discard_mode=True)
    app._shutdown_summary = ""

    run_console_teardown(app)

    out = capsys.readouterr().out
    assert "Session discarded." in out
    assert "Audio:" not in out


def test_a_quick_quit_says_so(capsys):
    app = _FakeApp(skip_summary=True)

    run_console_teardown(app)

    out = capsys.readouterr().out
    assert "quick quit" in out
    # Quick quit skips the *in-TUI* summary work, not the cleanup phases.
    assert app.calls == ["phase1", "phase2", "collect"]


def test_the_summary_file_is_named_only_when_one_was_written(capsys, tmp_path):
    written = tmp_path / "summary.md"

    run_console_teardown(_FakeApp(summary_path=written))
    with_path = capsys.readouterr().out

    run_console_teardown(_FakeApp(summary_path=None))
    without_path = capsys.readouterr().out

    assert f"Summary: {written}" in with_path
    assert "Summary:" not in without_path


def _main_run_try() -> ast.Try:
    """The `try:` in `main()` that wraps `app.run()`."""
    # Off the module object, not off cwd: the gate runs from the repo root
    # but a bare `pytest tests/...` from anywhere else would otherwise make
    # this test fail for a reason that has nothing to do with main().
    tree = ast.parse(Path(main_module.__file__).read_text())
    main = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    return next(
        node
        for node in ast.walk(main)
        if isinstance(node, ast.Try)
        and any(
            isinstance(sub, ast.Attribute) and sub.attr == "run"
            for stmt in node.body
            for sub in ast.walk(stmt)
        )
    )


def _calls_teardown(body: list[ast.stmt]) -> bool:
    return any(
        isinstance(node, ast.Name) and node.id == "run_console_teardown"
        for stmt in body
        for node in ast.walk(stmt)
    )


def test_main_tears_down_on_the_interrupt_path_too():
    # Ctrl+C, SIGTERM and SIGHUP all reach the teardown by unwinding out of
    # app.run() -- which only works from `finally`. Under `else` the normal
    # quit would still look fine while every interrupt silently skipped
    # cleanup, and nothing in this file exercises main() to catch it.
    run_try = _main_run_try()

    assert _calls_teardown(run_try.finalbody)
    assert not _calls_teardown(run_try.orelse)
    assert not _calls_teardown(run_try.body)


def test_main_still_swallows_the_interrupt_it_shuts_down_on():
    # If this except vanished, the teardown would still run (it is in
    # `finally`) but the traceback would print over the summary it just
    # produced.
    run_try = _main_run_try()

    assert [
        h.type.id
        for h in run_try.handlers
        if h.type is not None and isinstance(h.type, ast.Name)
    ] == ["KeyboardInterrupt"]
