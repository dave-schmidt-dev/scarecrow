"""Summary template read/save over the component settings command."""

from __future__ import annotations

from scarecrow.runtime_protocol import CommandName


def template_request_fields(command) -> set[str]:
    """Validate a template request and return its extra allowed payload fields."""
    payload = command.payload
    if command.name is not CommandName.COMPONENT_SETTINGS or (
        "template_action" not in payload
    ):
        return set()
    template = payload.get("template")
    revision = payload.get("expected_template_revision")
    if (
        payload["template_action"] not in ("read", "save")
        or "connection_action" in payload
        or "transcription_action" in payload
        or (template is not None and type(template) is not str)
        or (isinstance(template, str) and len(template) > 32768)
        or (
            payload["template_action"] == "save"
            and (type(revision) is not int or not 0 <= revision < 2**53)
        )
    ):
        raise ValueError("invalid template request")
    return {"template_action", "template", "expected_template_revision"}


def summary_template_work(runtime, command, store) -> dict[str, object]:
    """Read or save the summary template; outcomes are reported, not raised.

    ``status`` is ``saved``, ``unchanged``, ``rejected`` (templates.py
    validation code in ``code``) or ``stale`` (current state returned).
    """
    payload, status, code = command.payload, "unchanged", None
    if payload["template_action"] == "save":
        try:
            before = store.template_snapshot()
            revision = store.save_template(
                payload.get("template"),
                expected_revision=payload["expected_template_revision"],
            )
            status = "saved" if revision != before[0] else "unchanged"
        except ValueError as exc:
            text = str(exc)
            if text == "Stale settings revision":
                status = "stale"
            elif text.startswith("template_"):
                status, code = "rejected", text
            else:
                raise
    revision, template = store.template_snapshot()
    result = runtime._dispatch_components(command)
    result.pop("request_id", None)
    result.pop("generation", None)
    result["summary_template"] = {
        "status": status,
        "code": code,
        "revision": revision,
        "template": template,
    }
    return result
