"""Interactive post-call task review helpers."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from scarecrow import config
from scarecrow.annotations import project_annotations
from scarecrow.atomic_io import atomic_write_text
from scarecrow.pipeline import NativePipelineIncompleteError

log = logging.getLogger(__name__)

TASK_REVIEW_FILENAME = "task_review.json"
TASK_REVIEW_TIMEOUT = 120.0
_TASK_TAG_RE = re.compile(r"\s*\[TASK\]\s*$", re.IGNORECASE)


def _strip_task_tag(text: str) -> str:
    """Drop a trailing literal ``[TASK]`` tag the capture layer may leave behind."""
    return _TASK_TAG_RE.sub("", text).strip()


def task_review_path(session_dir: Path) -> Path:
    """Return the persisted task review path for a session."""
    return session_dir / TASK_REVIEW_FILENAME


def load_task_review(session_dir: Path) -> dict[str, Any] | None:
    """Load a persisted task review if present."""
    path = task_review_path(session_dir)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def load_reviewed_tasks(session_dir: Path) -> list[str] | None:
    """Return reviewed task texts, or None if no review exists."""
    if (session_dir / "transcript.jsonl").exists():
        from scarecrow.recording_document_store import RecordingDocumentStore
        from scarecrow.recording_effective_snapshot import action_items
        from scarecrow.summarizer.versions import read_summary_version

        store = RecordingDocumentStore(session_dir.parent)
        doc = store.load_document(session_dir.name)
        selected = doc.summary_selection.get("version_id")
        if (
            selected
            and read_summary_version(session_dir, selected).manifest.get("origin")
            == "human"
        ):
            return action_items(
                store.snapshot_for_job(session_dir.name, doc.revision)["summary_text"]
            )
    review = load_task_review(session_dir)
    if review is None or review.get("review_timed_out") is True:
        return None
    tasks = review.get("tasks", [])
    return [
        task.get("text", "").strip() for task in tasks if task.get("text", "").strip()
    ]


def save_task_review(session_dir: Path, tasks: list[dict[str, Any]]) -> Path:
    """Persist reviewed tasks for reuse by later reprocess runs."""
    payload = {
        "reviewed_at": datetime.now().isoformat(timespec="seconds"),
        "tasks": tasks,
    }
    path = task_review_path(session_dir)
    atomic_write_text(path, json.dumps(payload, indent=2) + "\n")
    return path


def collect_task_candidates(
    session_dir: Path, summary_path: Path, *, explicit: bool = True
) -> list[dict[str, Any]]:
    """Return merged task candidates from explicit notes and summary output.

    ``explicit=False`` returns the summary's generated action items only.
    """
    merged: dict[str, dict[str, Any]] = {}

    for item in _extract_explicit_task_notes(session_dir) if explicit else ():
        normalized = item["normalized"]
        if not normalized:
            continue
        merged[normalized] = {
            "text": item["text"],
            "normalized": normalized,
            "sources": ["explicit"],
        }

    for item in _extract_action_item_details(summary_path):
        normalized = item["normalized"]
        if not normalized:
            continue
        entry = merged.setdefault(
            normalized,
            {
                "text": item["text"],
                "normalized": normalized,
                "sources": [],
            },
        )
        if "generated" not in entry["sources"]:
            entry["sources"].append("generated")
        if not entry["text"].strip():
            entry["text"] = item["text"]

    return list(merged.values())


def rewrite_summary_action_items(summary_path: Path, tasks: list[str]) -> None:
    """Replace the Action Items section in summary.md with reviewed tasks."""
    try:
        text = summary_path.read_text(encoding="utf-8")
    except OSError:
        return
    atomic_write_text(summary_path, reviewed_tasks_text(text, tasks))


def reviewed_tasks_text(
    text: str, tasks: list[str], done: list[int] | None = None
) -> str:
    """Build reviewed action items without touching a generated original.

    Tasks that still match a done (``- [x]``) line keep that state unless
    ``done`` names the checked indices explicitly.
    """
    from scarecrow.summary_compose import (
        compose_human_summary,
        split_footer,
        summary_body,
    )

    composed = compose_human_summary(text, summary_body(text), tasks, done=done)
    return composed if split_footer(text)[1] else composed + "\n"


def publish_reviewed_tasks(store, recording_id, summary_path, tasks, **guards):
    """Publish explicit task edits through the shared human-child journal."""
    from scarecrow.summarizer.targeted_edits import (
        freeze_parent,
        publish_human_revision,
    )
    from scarecrow.summary_compose import summary_body

    text, _ = freeze_parent(store.validate_address(recording_id), summary_path)
    return publish_human_revision(
        store, recording_id, summary_path, summary_body(text), tasks=tasks, **guards
    )


def review_tasks_with_decision(
    session_dir: Path,
    summary_path: Path,
    *,
    request_decision,
    warn: Callable[[str], None] | None = None,
) -> bool:
    """Review tasks through the typed bridge decision surface (legacy branch).

    The native post-session review asks one unified decision instead
    (:func:`scarecrow.summary_review.review_summary_and_tasks`). An explicit
    ``tasks`` list replaces the candidates. A correction is the note of a
    ``replace`` answer or any other free-text value (the generic decision
    card sends its typed text as the value). A correction that only says no
    tasks are wanted (:func:`~scarecrow.review_rows.is_no_tasks_correction`)
    clears the tasks. Any other correction needs a model, and none is called
    here, so it reports through *warn* (default: the module logger; the native
    pipeline also routes it to the recorder status) and asks again under
    ``task-review-<n>`` with ``notice: "correction_failed"``, the candidates
    unchanged. A plain accept keeps them.
    """
    from scarecrow.review_rows import is_no_tasks_correction
    from scarecrow.summary_review import CORRECTION_FAILED

    candidates = collect_task_candidates(session_dir, summary_path)
    tasks = [str(item["text"]) for item in candidates]
    round_no = 0
    while True:
        context: dict[str, Any] = {"tasks": list(tasks)}
        if round_no:
            context["notice"] = CORRECTION_FAILED
        result = request_decision(
            "task",
            "Review action items",
            request_id=f"task-review-{round_no}" if round_no else "task-review",
            options=("accept", "replace"),
            context=context,
        )
        if result is None:
            raise NativePipelineIncompleteError("task decision timed out")
        if not result.accepted:
            raise NativePipelineIncompleteError("task review was not accepted")
        value = result.value
        raw_tasks = (
            value.get("tasks")
            if isinstance(value, dict)
            else value
            if isinstance(value, list)
            else None
        )
        if isinstance(raw_tasks, list):
            tasks = [str(item).strip() for item in raw_tasks if str(item).strip()]
            break
        action = value.strip() if isinstance(value, str) else ""
        replace = action.casefold() == "replace"
        correction = (result.note or "") if replace else action
        if is_no_tasks_correction(correction):
            tasks = []
            break
        if not replace and action.casefold() in {"", "accept"}:
            break
        (warn or log.warning)(
            f"Task corrections were not applied; kept the original "
            f"{len(tasks)} task(s)."
        )
        round_no += 1
    write_reviewed_tasks(session_dir, summary_path, tasks)
    return True


def write_reviewed_tasks(
    session_dir: Path,
    summary_path: Path,
    tasks: list[str],
    sources=None,
    *,
    preserve_generated: bool = False,
) -> None:
    """Write reviewed tasks, or receipt the unchanged generated items on expiry."""
    if preserve_generated:
        tasks = [item["text"] for item in _extract_action_item_details(summary_path)]
        sources = ["generated"] * len(tasks)
    else:
        sources = sources or ["reviewed"] * len(tasks)
        rewrite_summary_action_items(summary_path, tasks)
    save_task_review(
        session_dir,
        [
            {"text": text, "normalized": _normalize_action_item(text), "sources": [src]}
            for text, src in zip(tasks, sources, strict=True)
        ],
    )


def _collect_feedback_lines(
    *,
    input_fn: Callable[[str], str],
    print_fn: Callable[..., None],
    prompt: str,
) -> list[str] | None:
    """Collect freeform feedback lines ending with a blank line."""
    print_fn(prompt)
    print_fn("  Press Enter on a blank line when finished.")
    lines: list[str] = []
    while True:
        try:
            line = input_fn("    > ")
        except KeyboardInterrupt:
            print_fn()
            print_fn("  Task review canceled.")
            return None
        if not line.strip():
            break
        lines.append(line)
    return [line.strip() for line in lines if line.strip()]


def _refinement_child(conn, _path, backend_name, ctx_size) -> None:
    """Child target: load the local model and answer one refinement request.

    Sends only the exception class name on failure, never message or prompt text.
    """
    backend = None
    try:
        os.nice(19)
        from scarecrow.summarizer import _create_backend

        backend = _create_backend(backend_name, ctx_size=ctx_size)
        backend.load()
        conn.send(("ready",))
        message = conn.recv()
        if message[0] == "generate":
            text, _tokens = backend.generate(message[1], message[2])
            conn.send(("ok", text))
    except (EOFError, BrokenPipeError):
        pass
    except Exception as exc:
        with contextlib.suppress(EOFError, BrokenPipeError, OSError):
            conn.send(("error", type(exc).__name__))
    finally:
        if backend is not None:
            backend.close()
        conn.close()


def _run_refinement_child(
    system_prompt: str, user_content: str, *, ctx_size: int, timeout: float
) -> str:
    """Run one refinement generation in a killable child bounded by *timeout*."""
    from scarecrow.live_summary_child import SpawnedChild

    child = SpawnedChild(
        "",
        target=_refinement_child,
        target_args=(config.SUMMARIZER_BACKEND, ctx_size),
    )
    try:
        return child.generate(system_prompt, user_content, timeout=timeout)
    finally:
        child.close()


def _refine_tasks_with_feedback(
    tasks: list[dict[str, Any]],
    feedback_lines: list[str],
    *,
    print_fn: Callable[..., None],
    frozen_context: str | None = None,
) -> list[dict[str, Any]]:
    """Use the local LLM to revise the task list from freeform feedback.

    Feedback that only says no tasks are wanted clears the list without a model.
    ``frozen_context`` is the admitted context (permanent context plus any
    earlier-recordings block); ``None`` keeps the legacy live read.
    """
    from scarecrow.review_rows import is_no_tasks_correction

    if is_no_tasks_correction(" ".join(feedback_lines)):
        return []
    from scarecrow.summarizer import (
        _compute_ctx_size,
        _estimate_tokens,
        _permanent_context_block,
    )

    task_lines = [
        f"{idx}. {item['text']} [{'+'.join(sorted(item['sources'])) or 'generated'}]"
        for idx, item in enumerate(tasks, start=1)
    ]
    feedback_text = "\n".join(f"- {line}" for line in feedback_lines)
    system_prompt = (
        "Revise the task list based on the user's feedback.\n\n"
        "Rules:\n"
        "- Output ONLY Markdown checkbox lines in the form `- [ ] task text`.\n"
        "- Keep valid tasks, remove tasks the user says are wrong, and rewrite task "
        "wording when the user clarifies the intent.\n"
        "- Add tasks only when the user explicitly asks to add them.\n"
        "- Do not invent new tasks.\n"
        "- Preserve concrete nouns, names, and acronyms when the user corrects them.\n"
        "- If no tasks remain, output exactly `NONE`.\n"
    )
    system_prompt += (
        _permanent_context_block()
        if frozen_context is None
        else "\n\nPermanent context:\n" + frozen_context
        if frozen_context
        else ""
    )
    user_content = (
        "Current tasks:\n"
        f"{chr(10).join(task_lines) if task_lines else 'NONE'}\n\n"
        "User feedback:\n"
        f"{feedback_text}\n"
    )

    input_tokens = _estimate_tokens(system_prompt + user_content)
    ctx_size = _compute_ctx_size(input_tokens)
    print_fn("  Applying task feedback with the local model…")
    raw_text = _run_refinement_child(
        system_prompt, user_content, ctx_size=ctx_size, timeout=TASK_REVIEW_TIMEOUT
    )

    text = raw_text.strip()
    if text.upper() == "NONE":
        return []

    revised: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if not stripped.startswith("- ["):
            continue
        task_text = re.sub(r"^- \[[ xX]\]\s*", "", stripped).strip()
        if not task_text:
            continue
        revised.append(
            {
                "text": task_text,
                "normalized": _normalize_action_item(task_text),
                "sources": ["reviewed"],
            }
        )

    if not revised:
        raise ValueError("refinement output contained no task lines")

    deduped: dict[str, dict[str, Any]] = {}
    for item in revised:
        normalized = item["normalized"]
        if not normalized:
            continue
        deduped[normalized] = item
    result = list(deduped.values())
    result.sort(key=lambda item: item["text"].casefold())
    return result


def _read_single_key(prompt: str) -> str:
    """Read a single keypress without requiring Enter.

    Falls back to ``input()`` if terminal setup fails.
    """
    import contextlib
    import termios
    import tty

    sys.stdout.write(prompt)
    sys.stdout.flush()
    fd = sys.stdin.fileno()
    old_settings = None
    try:
        old_settings = termios.tcgetattr(fd)
        tty.setcbreak(fd)
        ch = sys.stdin.read(1)
    except (termios.error, OSError, ValueError):
        return input("")
    finally:
        if old_settings is not None:
            with contextlib.suppress(termios.error, OSError, ValueError):
                termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
    sys.stdout.write(ch + "\n")
    sys.stdout.flush()
    return ch


def prompt_for_task_review(
    session_dir: Path,
    summary_path: Path,
    *,
    input_fn: Callable[[str], str] | None = None,
    print_fn: Callable[..., None] = print,
    frozen_context: str | None = None,
) -> tuple[list[str] | None, bool]:
    """Prompt the user to review tasks and rewrite summary.md if confirmed.

    ``frozen_context`` is forwarded to task refinement (see
    :func:`_refine_tasks_with_feedback`).

    Returns:
        A tuple ``(tasks, rewritten)`` where *tasks* is the accepted task list
        (or ``None`` if the review was skipped / canceled), and *rewritten* is
        ``True`` if ``rewrite_summary_action_items`` was called (i.e. the
        Action Items section of summary.md was updated).
    """
    if not sys.stdin.isatty():
        return None, False

    # When input_fn is provided (tests), use it for everything.
    # Otherwise use single-keypress for choices, regular input for feedback.
    choice_fn: Callable[[str], str] = input_fn or _read_single_key
    line_fn: Callable[[str], str] = input_fn or input

    candidates = collect_task_candidates(session_dir, summary_path)
    print_fn()
    print_fn("  Task review")
    print_fn("  -----------")
    if not candidates:
        print_fn("  No tasks were detected automatically.")
    working = list(candidates)

    while True:
        if working:
            for idx, item in enumerate(working, start=1):
                sources = "+".join(sorted(item["sources"])) or "generated"
                print_fn(f"  {idx}. {item['text']} [{sources}]")
        print_fn()
        print_fn("  Options: [a]ccept, [e]dit via feedback")
        try:
            choice = choice_fn("  Choice: ").strip().lower() or "a"
        except KeyboardInterrupt:
            print_fn()
            print_fn("  Task review canceled.")
            return None, False
        if choice in {"a", "accept"}:
            save_task_review(session_dir, working)
            rewrite_summary_action_items(
                summary_path, [item["text"] for item in working]
            )
            print_fn(f"  Saved {len(working)} reviewed task(s).")
            print_fn()
            return [item["text"] for item in working], True
        if choice in {"e", "edit"}:
            feedback_lines = _collect_feedback_lines(
                input_fn=line_fn,
                print_fn=print_fn,
                prompt=(
                    "  Describe task corrections, removals, or additions "
                    "in plain text.\n"
                    "  Examples: `drop 3`, `2 is verify combo check contact info`, "
                    "`add email Marymount after checking benefits`"
                ),
            )
            if feedback_lines is None:
                return None, False
            if not feedback_lines:
                print_fn("  Empty feedback ignored.")
                continue
            try:
                working = _refine_tasks_with_feedback(
                    working,
                    feedback_lines,
                    print_fn=print_fn,
                    frozen_context=frozen_context,
                )
            except TimeoutError:
                print_fn(
                    f"  Task refinement timed out after {int(TASK_REVIEW_TIMEOUT)} s; "
                    "keeping the current task list."
                )
                log.warning(
                    "Task refinement timed out after %.0f s", TASK_REVIEW_TIMEOUT
                )
                continue
            except Exception:
                log.warning("Task refinement failed", exc_info=True)
                print_fn("  Task refinement failed; keeping the current task list.")
                continue
            print_fn()
            print_fn("  Updated tasks")
            print_fn("  -------------")
            if not working:
                print_fn("  No remaining tasks.")
            continue
        print_fn("  Invalid choice. Use a or e.")


def _normalize_action_item(text: str) -> str:
    normalized = text.casefold().strip()
    normalized = re.sub(r"^[\-\*\d\.\)\s]+", "", normalized)
    normalized = re.sub(r"[^\w\s]", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip()


def _extract_action_item_details(summary_md: Path) -> list[dict[str, str]]:
    if not summary_md.exists():
        return []
    try:
        text = summary_md.read_text(encoding="utf-8")
    except OSError:
        return []

    items: list[dict[str, str]] = []
    for match in re.finditer(
        r"^## Action Items\n(.*?)(?=^##|\Z)", text, re.M | re.DOTALL
    ):
        for line in match.group(1).splitlines():
            stripped = line.strip()
            if not stripped.startswith("- ["):
                continue
            item_text = _strip_task_tag(re.sub(r"^- \[[ xX]\]\s*", "", stripped))
            items.append(
                {
                    "text": item_text,
                    "normalized": _normalize_action_item(item_text),
                }
            )
    return items


def _extract_explicit_task_notes(session_dir: Path) -> list[dict[str, str]]:
    transcript = session_dir / "transcript.jsonl"
    if not transcript.exists():
        return []

    events: list[dict] = []
    try:
        with transcript.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                events.append(event)
    except OSError:
        return []

    items: list[dict[str, str]] = []
    for event in project_annotations(events):
        if event.get("type") != "note":
            continue
        if event.get("tag", "").upper() != "TASK":
            continue
        text = _strip_task_tag(event.get("text", ""))
        if not text:
            continue
        items.append({"text": text, "normalized": _normalize_action_item(text)})
    return items
