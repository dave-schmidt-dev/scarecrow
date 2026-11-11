"""Immutable summary/task review publication coordinator."""

import json
import logging
from pathlib import Path

from scarecrow.session_layout import SUMMARY_VERSIONS

log = logging.getLogger(__name__)


def review_version(
    store,
    admission,
    owner,
    path,
    *,
    request_decision=None,
    progress=lambda _: None,
    html_renderer=None,
    pdf_adapter=None,
):
    """Review one generated version and publish the reviewed tasks as a child.

    With ``request_decision`` (native) one ``summary`` decision per round
    reviews the summary and its tasks together under request ids
    ``review-v2-<digest>-<round>``, after superseding any pending pre-A1
    review request of the session. Without it the CLI prompts for the summary
    and then the tasks. Returns the reviewed version's ``summary.md``.
    """
    import tempfile

    from scarecrow.native_runtime.summary_versions import (
        persist_admission,
        select_path,
    )
    from scarecrow.pipeline import NativePipelineIncompleteError
    from scarecrow.review_rows import (
        review_name_sources,
        supersede_legacy_review_requests,
        task_line,
    )
    from scarecrow.summarizer.backends import SummaryJob
    from scarecrow.summarizer.generation import generate_summary_version
    from scarecrow.summarizer.requests import canonical, digest
    from scarecrow.summarizer.targeted_edits import (
        admit_targeted_edit,
        freeze_parent,
        publish_nonmodel_revision,
    )
    from scarecrow.summarizer.versions import (
        _read_regular,
        _write_exclusive,
        read_summary_version,
    )
    from scarecrow.summary_review import (
        prompt_for_summary_version_review,
        review_summary_and_tasks,
    )
    from scarecrow.task_review import (
        prompt_for_task_review,
        write_reviewed_tasks,
    )

    value = admission.to_dict()
    recording_id = value["recording_id"]
    session = store.validate_address(recording_id)
    revision = store.load_document(recording_id).revision
    current = path
    review_key = digest(path.parent.name.encode())

    def decision(*args, **kwargs):
        kwargs["request_id"] = f"review-v2-{review_key}-{kwargs['request_id']}"
        return request_decision(*args, **kwargs)

    def regenerate(rounds, attempt=None, parent=None):
        nonlocal current
        suffix = f"-round-{len(rounds)}" if attempt is None else f"-edit-{attempt}"
        child = admit_targeted_edit(
            store,
            recording_id,
            revision,
            SummaryJob.from_payload(value["job"]),
            rounds,
            parent_path=parent or current,
            admission_id=value["admission_id"] + suffix,
            context_budget=value["context_budget"],
            context=value["context"],
            task_guidance=value["task_guidance"],
            live_draft=value.get("live_draft", ""),
        )
        persist_admission(store, child)
        outcome = generate_summary_version(
            store,
            child,
            owner=owner,
            html_renderer=html_renderer,
            pdf_adapter=pdf_adapter,
            progress=progress,
        )
        if outcome.code != "ok" or outcome.version is None:
            return None
        current = (
            SUMMARY_VERSIONS.at(session) / outcome.version.version_id / "summary.md"
        )
        return current

    def warn(message):
        log.warning(message)
        progress(message)

    def transcript(root, source):
        from scarecrow.summarizer.stored_snapshot import admission_events

        events = admission_events(
            json.loads(_read_regular(source.parent / "input.json"))
        )
        _write_exclusive(
            root / "transcript.jsonl",
            b"".join(canonical(e) + b"\n" for e in events),
        )
        return events

    kwargs = dict(
        store=store,
        recording_id=recording_id,
        expected_revision=revision,
        admission_id=value["admission_id"] + "-human",
        html_renderer=html_renderer,
        pdf_adapter=pdf_adapter,
    )
    from scarecrow.review_receipts import publish_task_review_receipt
    from scarecrow.rich_transcript.review_items import unchanged_rows

    rows = substitutions = None
    review_timed_out = False
    if request_decision is None:
        outcome = prompt_for_summary_version_review(
            path, regenerate_fn=regenerate, **kwargs
        )
        if not outcome.reviewed:
            raise NativePipelineIncompleteError("summary review incomplete")
        reviewed = outcome.summary_path
    else:
        supersede_legacy_review_requests(session, f"review-v2-{review_key}-0")
        with tempfile.TemporaryDirectory(prefix="scarecrow-review-") as directory:
            task_root = Path(directory)
            roster, notes = review_name_sources(session, transcript(task_root, path))
            unified = review_summary_and_tasks(
                path,
                request_decision=decision,
                regenerate_fn=regenerate,
                task_root=task_root,
                roster=roster,
                notes=notes,
                warn=warn,
                **kwargs,
            )
        reviewed, rows = unified.summary_path, unified.tasks
        substitutions = unified.substitutions
        review_timed_out = unified.review_timed_out
    current = select_path(store, recording_id, reviewed, revision)
    snapshot = store.snapshot_for_job(
        recording_id, store.load_document(recording_id).revision
    )
    parent_version = read_summary_version(session, current.parent.name)
    if snapshot.input_digest != parent_version.manifest["input_digest"]:
        raise NativePipelineIncompleteError("task review input is stale")
    _, parent = freeze_parent(session, current)
    with tempfile.TemporaryDirectory(prefix="scarecrow-task-review-") as directory:
        draft_root = Path(directory)
        draft = draft_root / "summary.md"
        _write_exclusive(draft, parent_version.summary_bytes)
        transcript(draft_root, current)
        if rows is None:
            changed = prompt_for_task_review(
                draft_root, draft, frozen_context=value.get("context")
            )[1]
        else:
            write_reviewed_tasks(
                draft_root,
                draft,
                [task_line(row) for row in rows],
                [row["source"] for row in rows],
                preserve_generated=review_timed_out or unchanged_rows(rows, current),
                rows=rows,
            )
            changed = True
        if changed and _read_regular(draft) != parent_version.summary_bytes:
            child = publish_nonmodel_revision(
                store,
                recording_id,
                _read_regular(draft).decode(),
                parent=parent,
                expected_revision=snapshot["revision"],
                admission_id=value["admission_id"] + "-tasks",
                origin="human",
                select=True,
                html_renderer=html_renderer,
                pdf_adapter=pdf_adapter,
            )
            if (
                child.version is None
                or child.code != "ok"
                or child.selection != "selected"
            ):
                raise NativePipelineIncompleteError(
                    "task revision publication incomplete"
                )
            current = (
                SUMMARY_VERSIONS.at(session) / child.version.version_id / "summary.md"
            )
        publish_task_review_receipt(
            draft_root,
            session,
            current,
            parent_version.manifest["input_digest"],
            substitutions=substitutions,
            review_timed_out=review_timed_out,
        )
    return current
