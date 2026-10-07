"""One-pass allowlisted summary templates.

A template is plain text with ``{name}`` placeholders drawn from a fixed
allowlist. Rendering scans the template exactly once; substituted values are
appended to the output and never rescanned, so values (including transcript
derived text) cannot introduce or expand placeholders. ``{{`` and ``}}`` are
literal braces. Unknown names, stray braces and blank templates fail before
admission.
"""

from __future__ import annotations

import re

ALLOWED_VARIABLES = frozenset({"summary_guidance", "key_points_guidance"})
MAX_TEMPLATE_CHARS = 16384
_TOKEN = re.compile(r"\{\{|\}\}|\{([A-Za-z0-9_]*)\}|[{}]")


def _tokens(template: str):
    if type(template) is not str:
        raise ValueError("template_invalid")
    if not template.strip():
        raise ValueError("template_blank")
    if len(template) > MAX_TEMPLATE_CHARS:
        raise ValueError("template_capacity")
    for match in _TOKEN.finditer(template):
        token = match.group(0)
        if token in ("{{", "}}"):
            yield match
            continue
        if match.group(1) is None:
            raise ValueError("template_stray_brace")
        if match.group(1) not in ALLOWED_VARIABLES:
            raise ValueError("template_unknown_variable")
        yield match


def validate_template(template: str) -> str:
    """Return *template* unchanged, or raise a bounded ``template_*`` error."""
    names = {m.group(1) for m in _tokens(template) if m.group(1)}
    if not names:
        raise ValueError("template_no_variables")
    return template


def render_template(template: str, values: dict[str, str]) -> str:
    """Render in a single pass; values are inserted verbatim and never rescanned."""
    validate_template(template)
    out: list[str] = []
    position = 0
    for match in _tokens(template):
        out.append(template[position : match.start()])
        token = match.group(0)
        if token == "{{":
            out.append("{")
        elif token == "}}":
            out.append("}")
        else:
            out.append(values[match.group(1)])
        position = match.end()
    out.append(template[position:])
    return "".join(out)
