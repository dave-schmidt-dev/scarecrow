"""TASK-REVIEW-NOT-SHOWN: an explicit "no tasks" correction and a visible failure.

Owner report 2026-10-12: the task decision resolved as ``replace`` with the
note "No tasks needed", the model returned nothing, and the correction was
dropped with only a log line. These fixtures mirror that sequence with
synthetic text and a single generated task.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scarecrow.native_runtime import DecisionKind, DecisionResult
from scarecrow.review_rows import is_no_tasks_correction
from scarecrow.task_review import (
    _refine_tasks_with_feedback,
    load_reviewed_tasks,
    review_tasks_with_decision,
)
from tests.test_summary_review import Answers, native, receipt_texts, run_review

ONE_TASK = "## Summary\n\nDraft.\n\n## Action Items\n- [ ] Send synthetic recap\n"


@pytest.mark.parametrize(
    "text",
    [
        "No tasks needed",
        "no tasks needed.",
        "No tasks",
        "NO ACTION ITEMS!",
        "There are no tasks for this call",
        "Remove all tasks",
        "clear all of the action items",
        "No to-dos",
    ],
)
def test_whole_no_tasks_phrases_match(text: str) -> None:
    assert is_no_tasks_correction(text)


@pytest.mark.parametrize(
    "text",
    [
        None,
        "",
        "  \n ",
        "none",
        "accept",
        "replace",
        "No changes",
        "drop 2",
        "No tasks for Bob, keep Alice's",
        "no tasks needed except the synthetic deck",
        "remove task 1",
    ],
)
def test_near_miss_corrections_never_clear(text: str | None) -> None:
    assert not is_no_tasks_correction(text)


def _forbid_models(monkeypatch) -> None:
    def forbidden(*_args, **_kwargs):
        raise AssertionError("a no-tasks correction must not call a model")

    monkeypatch.setattr("scarecrow.task_review._run_refinement_child", forbidden)
    monkeypatch.setattr("scarecrow.task_review._refine_tasks_with_feedback", forbidden)


def _summary(tmp_path: Path) -> Path:
    summary = tmp_path / "summary.md"
    summary.write_text(ONE_TASK, encoding="utf-8")
    return summary


def _answer(*values: object, note: str | None = None, asked: list | None = None):
    """Answer each task decision with the next value; ``note`` rides the first."""
    queue = list(values)

    def answer(_kind, _prompt, **kwargs):
        if asked is not None:
            asked.append(kwargs)
        first = len(queue) == len(values)
        return DecisionResult(
            kwargs["request_id"],
            DecisionKind.TASK,
            queue.pop(0),
            note=note if first else None,
        )

    return answer


@pytest.mark.parametrize(
    ("value", "note"),
    [("replace", "No tasks needed"), ("No tasks needed", None)],
    ids=["replace-note", "typed-value"],
)
def test_decision_no_tasks_correction_clears_tasks_without_a_model(
    tmp_path: Path, monkeypatch, value: str, note: str | None
) -> None:
    """Both client shapes: the pre-A1 ``replace`` note and the card's typed value."""
    _forbid_models(monkeypatch)
    summary = _summary(tmp_path)
    warnings: list[str] = []

    assert review_tasks_with_decision(
        tmp_path,
        summary,
        request_decision=_answer(value, note=note),
        warn=warnings.append,
    )
    assert load_reviewed_tasks(tmp_path) == []
    assert "Send synthetic recap" not in summary.read_text(encoding="utf-8")
    assert warnings == []


@pytest.mark.parametrize("value", ["accept", "", "  "])
def test_decision_plain_accept_keeps_tasks_silently(
    tmp_path: Path, monkeypatch, value: str
) -> None:
    _forbid_models(monkeypatch)
    summary = _summary(tmp_path)
    warnings: list[str] = []

    review_tasks_with_decision(
        tmp_path, summary, request_decision=_answer(value), warn=warnings.append
    )
    assert load_reviewed_tasks(tmp_path) == ["Send synthetic recap"]
    assert warnings == []


@pytest.mark.parametrize(
    ("reask_answer", "expected"),
    [("accept", ["Send synthetic recap"]), ("No tasks needed", [])],
    ids=["then-accept", "then-no-tasks"],
)
def test_typed_correction_that_cannot_apply_reasks_with_a_visible_notice(
    tmp_path: Path, monkeypatch, reask_answer: str, expected: list[str]
) -> None:
    """The generic card's typed text used to be dropped with no warning at all."""
    _forbid_models(monkeypatch)
    summary = _summary(tmp_path)
    warnings: list[str] = []
    asked: list[dict] = []

    review_tasks_with_decision(
        tmp_path,
        summary,
        request_decision=_answer(
            "give the recap to Alderwood", reask_answer, asked=asked
        ),
        warn=warnings.append,
    )
    assert [a["request_id"] for a in asked] == ["task-review", "task-review-1"]
    assert asked[1]["context"] == {
        "tasks": ["Send synthetic recap"],
        "notice": "correction_failed",
    }
    assert load_reviewed_tasks(tmp_path) == expected
    assert warnings == [
        "Task corrections were not applied; kept the original 1 task(s)."
    ]
    assert "Alderwood" not in json.dumps(asked) + warnings[0]


def _legacy_session(tmp_path: Path) -> SimpleNamespace:
    """A legacy session checkpointed just before its review step."""
    session_dir = tmp_path / "session"
    session_dir.mkdir()
    (session_dir / "transcript.jsonl").write_text(
        json.dumps({"type": "transcript", "text": "synthetic words"}) + "\n",
        encoding="utf-8",
    )
    summary = session_dir / "summary.md"
    summary.write_text(ONE_TASK, encoding="utf-8")
    (session_dir / ".native-pipeline.json").write_text(
        json.dumps(
            {
                "version": 1,
                "provenance": "unknown-legacy",
                "canonical_corrections_applied": False,
                "source_digest": hashlib.sha256(
                    (session_dir / "transcript.jsonl").read_bytes()
                ).hexdigest(),
                "summary_path": "summary.md",
                "summary_sha256": hashlib.sha256(summary.read_bytes()).hexdigest(),
                "completed": ["compress", "diarize", "speaker_review", "summarize"],
                "n_segments": 1,
                "sys_audio_enabled": False,
                "skip_summary": False,
            }
        ),
        encoding="utf-8",
    )
    return SimpleNamespace(
        session_dir=session_dir,
        stamp_active_phase=lambda _phase: None,
        audio_path_for_segment=lambda _segment: session_dir / "audio.wav",
    )


@pytest.mark.parametrize(
    ("task_value", "expected", "warned"),
    [
        ("No tasks needed", [], False),
        ("give the recap to Alderwood", ["Send synthetic recap"], True),
    ],
    ids=["no-tasks", "failed-correction"],
)
def test_legacy_pipeline_applies_no_tasks_and_shows_failure_on_progress(
    tmp_path: Path, monkeypatch, task_value: str, expected: list[str], warned: bool
) -> None:
    """The legacy native pipeline routes a failed correction to its progress line."""
    from scarecrow.legacy_summary.native_pipeline import (
        run_native_post_session_pipeline,
    )

    _forbid_models(monkeypatch)
    monkeypatch.setattr(
        "scarecrow.summarizer.render_html_and_pdf_from_disk",
        lambda _dir, *, summary_path, **_kwargs: summary_path,
    )
    session = _legacy_session(tmp_path)
    progress: list[str] = []

    task_ids: list[str] = []

    def decide(kind, *_args, **kwargs):
        if kind == "task":
            task_ids.append(kwargs["request_id"])
        first_task = kind == "task" and len(task_ids) == 1
        value = task_value if first_task else "accept"
        return SimpleNamespace(accepted=True, value=value, note=None)

    run_native_post_session_pipeline(
        session,
        n_segments=1,
        sys_audio_enabled=False,
        cfg=SimpleNamespace(OBSIDIAN_VAULT_DIR=None),
        request_decision=decide,
        progress_callback=progress.append,
    )
    assert load_reviewed_tasks(session.session_dir) == expected
    notice = "Task corrections were not applied; kept the original 1 task(s)."
    assert (notice in progress) is warned
    assert task_ids == (["task-review", "task-review-1"] if warned else ["task-review"])


def test_unified_no_tasks_correction_clears_rows_without_regenerating(tmp_path):
    """Corrections "No tasks needed" on the review page: zero rows, no model call."""
    case = native(tmp_path)
    calls = len(case.owner.llm.calls)
    answers = Answers(
        {"action": "edit", "feedback": "No tasks needed"}, {"action": "accept"}
    )

    final = run_review(case, answers)
    first, second = answers.contexts
    assert first["tasks"] and second["tasks"] == []
    assert second["notice"] is None
    assert len(case.owner.llm.calls) == calls
    assert receipt_texts(case) == [] and "## Action Items" not in final.read_text()


def test_unified_other_correction_still_regenerates(tmp_path):
    """A near-miss correction is not a clear; it goes to the model as before."""
    case = native(tmp_path, RuntimeError("synthetic backend failure"))
    calls = len(case.owner.llm.calls)
    answers = Answers(
        {"action": "edit", "feedback": "No tasks for Bob"}, {"action": "accept"}
    )

    run_review(case, answers)
    assert answers.contexts[1]["notice"] == "correction_failed"
    assert answers.contexts[1]["tasks"] == answers.contexts[0]["tasks"]
    assert len(case.owner.llm.calls) == calls + 1


def test_terminal_refiner_clears_no_tasks_feedback_without_a_model(monkeypatch):
    _forbid_models(monkeypatch)
    task = {"text": "Send recap", "normalized": "send recap", "sources": ["x"]}

    assert (
        _refine_tasks_with_feedback(
            [task], ["No tasks needed"], print_fn=lambda *a, **k: None
        )
        == []
    )
