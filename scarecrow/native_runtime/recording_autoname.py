"""Public-only model input and typed title results on the existing archive lane."""

import re

from scarecrow.recording_autoname import SYSTEM, title_result, title_template
from scarecrow.recording_export.render import ExportOptions, public_projection
from scarecrow.summarizer.requests import canonical


def archive_public_request(frozen):
    """Keep private frozen guard authority outside both generic model prompts."""
    public = public_projection(
        frozen["snapshot"], ExportOptions("json", True, True, True, True, True, True)
    )
    template = frozen["template"]
    system = frozen["system"]
    if frozen["kind"] == "title" and "title_contract" in template:
        template = title_template(template)
        system = SYSTEM
    return system, canonical({"recording": public, "template": template}).decode()


def archive_title_result(frozen, text):
    """Bind the proposal to frozen source authority for the native catalog CAS."""
    return {
        "title": title_result(text, frozen["template"]),
        "source_digest": frozen["snapshot"]["source_digest"],
    }


def title_admission(
    kind, template, user_initiated, requested_guard, *, automatic=False
):
    """Validate typed titles without tightening legacy optional archive guards."""
    expected_source_sha256, expected_projection_digest = requested_guard
    if type(automatic) is not bool or (automatic and kind != "report"):
        raise ValueError("invalid_automatic_archive_request")
    if kind not in {"report", "title"} or (
        kind == "report" and user_initiated is not True and not automatic
    ):
        raise ValueError("explicit_report_request_required")
    if kind == "title" and isinstance(template, dict) and "title_contract" in template:
        title_template(template)
        if any(
            not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None
            for value in (expected_source_sha256, expected_projection_digest)
        ):
            raise ValueError("title_source_guard_pair_required")


def archive_source_guard(value, requested_guard):
    """Compare both submitted identities against the same immutable snapshot."""
    expected_source_sha256, expected_projection_digest = requested_guard
    if (
        expected_source_sha256 is not None
        and value["source_digest"] != expected_source_sha256
    ) or (
        expected_projection_digest is not None
        and value["projection_digest"] != expected_projection_digest
    ):
        raise ValueError("archive_requested_source_changed")
