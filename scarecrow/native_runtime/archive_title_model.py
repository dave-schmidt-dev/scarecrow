"""Model selection recovery from immutable summary admission for titles and reports."""

from __future__ import annotations

import json
import logging

from scarecrow.components.settings_store import Selection
from scarecrow.native_runtime import summary_admission
from scarecrow.recording_document import RecordingDocumentError
from scarecrow.session_layout import NATIVE_PIPELINE
from scarecrow.summarizer.backends import SummaryJob
from scarecrow.summarizer.versions import _read_regular

log = logging.getLogger(__name__)


def admitted_summary_selection(
    store, recording_id: str, owner_id: str | None
) -> Selection | None:
    """Recover an admitted summary selection for a finished recording.

    Args:
        store: Document store containing the recording.
        recording_id: Recording identifier to inspect.
        owner_id: Processing owner identifier required on the receipt.

    Returns:
        The verified Selection bound during summary admission, or None if the
        recording lacks a completed summary or the selection is unqualified.
        A recording with no checkpoint is an ordinary miss; an unreadable
        checkpoint or admission is logged, because the caller reports every
        miss with the same refusal code.
    """
    try:
        session = store.validate_address(recording_id)
        try:
            raw = _read_regular(NATIVE_PIPELINE.at(session))
        except FileNotFoundError:
            return None
        value = json.loads(raw)
        if not isinstance(value, dict):
            return None
        if value.get("version") != 2:
            return None
        if "admission" not in value or not value["admission"]:
            return None
        completed = value.get("completed")
        if not isinstance(completed, list) or "summarize" not in completed:
            return None
        admission = summary_admission.load_admission(
            store, recording_id, value["admission"]
        )
        job = SummaryJob.from_payload(admission.to_dict()["job"])
        selection = job.selection
        if selection.invalidated:
            return None
        if selection.asset is None:
            return None
        receipt = selection.receipt
        if receipt is None:
            return None
        from .production_components import _runtime_for_asset

        if receipt.runtime != _runtime_for_asset(selection.asset):
            return None
        if (
            not isinstance(owner_id, str)
            or not owner_id
            or receipt.owner_id != owner_id
        ):
            return None
        if receipt.synthetic is not False:
            return None
        if receipt.asset_sha256 != selection.asset.sha256:
            return None
        return selection
    except (
        OSError,
        KeyError,
        TypeError,
        ValueError,
        RecordingDocumentError,
    ) as exc:
        log.warning(
            "Summary model fallback unavailable for %s: %s",
            recording_id,
            type(exc).__name__,
        )
        return None
