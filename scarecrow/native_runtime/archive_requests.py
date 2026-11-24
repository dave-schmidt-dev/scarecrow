"""Archive model requests: the exact prompt, its context size and failure codes.

Admission and execution build the prompt through the same function, so the
capacity gate measures the bytes the archive child will actually receive.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

log = logging.getLogger("scarecrow.native_runtime.archive_jobs")

# The llama.cpp context ceiling an archive child may allocate.
MAX_ARCHIVE_CONTEXT = 131072

# The largest canonical snapshot an archive intent may freeze. Word timings make
# a snapshot several times larger than its prompt: a 2.2 MiB two-hour class
# builds a 45k-token title prompt. The built-prompt context gate bounds what the
# model sees; this cap only keeps the frozen intent under the 8 MiB value limit
# that ``intent.json`` is read back with.
MAX_ARCHIVE_INPUT_BYTES = 6 * 1024 * 1024

# Bounded reason codes that may leave the runtime. Exception text never does:
# it can quote transcript content or carry unbounded positions and paths.
FAILURE_CODES = frozenset(
    {
        "archive_address_changed",
        "archive_address_fenced",
        "archive_cancelled",
        "archive_context_bounds",
        "archive_context_capacity",
        "archive_context_overflow",
        "archive_input_capacity",
        "archive_intent_capacity",
        "archive_intent_collision",
        "archive_model_changed",
        "archive_model_failed",
        "archive_model_load_failed",
        "archive_output_capacity",
        "archive_output_invalid_json",
        "archive_output_truncated",
        "archive_permit_changed",
        "archive_publication_guard",
        "archive_requested_source_changed",
        "archive_resident_release_unproven",
        "archive_resource_busy",
        "archive_result_identity",
        "archive_service_closed",
        "archive_source_changed",
        "archive_source_unavailable",
        "archive_system_capacity",
        "archive_template_capacity",
        "archive_template_changed",
        "archive_timeout",
        "archive_timeout_bounds",
        "explicit_report_request_required",
        "invalid_report_cadence",
        "invalid_report_model_schema",
        "invalid_title_output",
        "invalid_title_words",
        "qualified_existing_local_owner_required",
        "phone_import_model_unavailable",
        "phone_import_missing_input",
        "phone_import_busy",
        "phone_import_disconnect",
        "report_claim_capacity",
        "report_output_capacity",
        "report_service_closed",
        "report_source_changed",
        "title_output_capacity",
        "title_source_guard_pair_required",
        "unknown_report_template",
    }
)

_CHILD_FAILURE_PREFIX = "live summary child failed: "

_TITLE_SCHEMA = {
    "type": "object",
    "properties": {"title": {"type": "string"}},
    "required": ["title"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class ArchiveRequest:
    """One grammar-constrained request in the shape ``generate_request`` sends."""

    system: str
    prompt: str
    schema: dict
    max_tokens: int
    kind: str = "archive_json"


def _contract(frozen):
    template = frozen["template"]
    if frozen["kind"] == "report" and template.get("report_contract") == 1:
        return "report"
    if frozen["kind"] == "title" and template.get("title_contract") == 1:
        return "title"
    return None


def model_request(frozen):
    """Return the exact ``(system, prompt)`` pair the archive child receives."""
    if _contract(frozen) == "report":
        from scarecrow.report_templates.jobs import model_request as report_request

        return report_request(frozen)
    from .recording_autoname import archive_public_request

    return archive_public_request(frozen)


def response_schema(frozen):
    """JSON schema for contracted reports and titles; legacy jobs stay free text."""
    contract = _contract(frozen)
    if contract == "title":
        return _TITLE_SCHEMA
    if contract != "report":
        return None
    from scarecrow.report_templates.jobs import validate_frozen

    sections = validate_frozen(frozen["template"])["definition"]["sections"]
    claim = {
        "type": "object",
        "properties": {
            "text": {"type": "string"},
            "source_refs": {"type": "array", "items": {"type": "string"}},
            "owner": {"type": ["string", "null"]},
        },
        "required": ["text", "source_refs", "owner"],
        "additionalProperties": False,
    }
    section = {
        "type": "object",
        "properties": {
            "id": {"enum": [s["id"] for s in sections if s["id"] != "cadence"]},
            "claims": {"type": "array", "items": claim},
        },
        "required": ["id", "claims"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {"sections": {"type": "array", "items": section}},
        "required": ["sections"],
        "additionalProperties": False,
    }


def context_size(system, prompt, generation, ceiling=MAX_ARCHIVE_CONTEXT):
    """Size the context like the summarizer, rejecting prompts over *ceiling*."""
    from scarecrow.summarizer.events import (
        _compute_ctx_size,
        _estimate_tokens,
        bind_token_heuristics,
    )

    with bind_token_heuristics((generation.chars_per_token, generation.output_budget)):
        needed = _compute_ctx_size(_estimate_tokens(system + prompt))
    if needed > ceiling:
        raise ValueError("archive_context_capacity")
    return max(2048, needed)


def failure_code(exc, default):
    """Map an exception to an allowlisted reason code, never its message."""
    if isinstance(exc, TimeoutError):
        return "archive_timeout"
    if isinstance(exc, json.JSONDecodeError):
        return "archive_output_invalid_json"
    if isinstance(exc, InterruptedError):
        return "archive_cancelled"
    reason = exc.args[0] if exc.args and isinstance(exc.args[0], str) else ""
    if isinstance(exc, RuntimeError) and reason.startswith(_CHILD_FAILURE_PREFIX):
        reason = reason[len(_CHILD_FAILURE_PREFIX) :]
    return reason if reason in FAILURE_CODES else default


def record_failure(exc, default, stage, kind, intent_id="-"):
    """Return and log the bounded reason; prompts and exception text stay out."""
    code = failure_code(exc, default)
    log.warning(
        "archive %s %s failed: intent=%s code=%s exception=%s",
        kind,
        stage,
        intent_id,
        code,
        type(exc).__name__,
    )
    return code
