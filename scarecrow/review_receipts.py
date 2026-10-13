"""Version-bound, content-free receipts for unified review expiry."""

import json
from pathlib import Path

from scarecrow.task_review import load_task_review, task_review_path


def publish_task_review_receipt(
    draft_root: Path,
    session: Path,
    current: Path,
    input_digest: str,
    *,
    substitutions=None,
    review_timed_out: bool = False,
) -> None:
    """Bind the receipt to the selected version; timeout receipts contain no prose."""
    from scarecrow.native_runtime.summary_versions import atomic_json, version_reference
    from scarecrow.summarizer.versions import _read_regular

    metadata = task_review_path(draft_root)
    if not metadata.exists():
        return
    receipt = json.loads(_read_regular(metadata))
    if review_timed_out:
        receipt = {
            "reviewed_at": receipt["reviewed_at"],
            "task_count": len(receipt["tasks"]),
            "review_timed_out": True,
        }
    elif substitutions is not None:
        receipt["substitutions"] = substitutions
    receipt.update(version_reference(session, current.parent.name))
    receipt["input_digest"] = input_digest
    atomic_json(task_review_path(session), receipt)


def selected_review_timed_out(session: Path, summary_path: Path | None) -> bool:
    """Return a timeout only for the receipt bound to this pipeline's final version."""
    if summary_path is None:
        return False
    receipt = load_task_review(session) or {}
    return (
        receipt.get("review_timed_out") is True
        and receipt.get("version_id") == summary_path.parent.name
    )
