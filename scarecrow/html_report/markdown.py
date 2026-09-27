"""
Markdown-to-HTML rendering primitives: heading/footer/checkbox/bullet/bold/inline-code
regexes, transcript section splitting, and inline/paragraph/bullet HTML rendering.
"""

from __future__ import annotations

import html
import re

from scarecrow.summarizer import FOOTER_MARKER

# ---------------------------------------------------------------------------
# Data shaping
# ---------------------------------------------------------------------------


_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)
_FOOTER_RE = re.compile(rf"\n+---\s*\n\*{re.escape(FOOTER_MARKER)}.*?\*\s*$", re.DOTALL)
_CHECKBOX_RE = re.compile(r"^\s*-\s*\[(?P<mark>[ xX])\]\s*(?P<text>.+?)\s*$")
_BULLET_RE = re.compile(r"^\s*-\s+(?P<text>.+?)\s*$")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")


def _split_sections(markdown: str) -> dict[str, str]:
    """Split a summary.md body into ``## Heading`` -> raw section text."""
    body = _FOOTER_RE.sub("", markdown).strip()
    sections: dict[str, str] = {}
    matches = list(_HEADING_RE.finditer(body))
    for i, m in enumerate(matches):
        heading = m.group(1).strip()
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        sections[heading] = body[start:end].strip()
    return sections


def _render_inline(text: str) -> str:
    """Render a single line of markdown inline formatting to HTML."""
    escaped = html.escape(text)
    escaped = _BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    escaped = _INLINE_CODE_RE.sub(r"<code>\1</code>", escaped)
    return escaped


def _render_paragraphs(block: str) -> str:
    """Render prose (blank-line separated paragraphs) to HTML."""
    if not block.strip():
        return ""
    paras = [p.strip() for p in re.split(r"\n\s*\n", block) if p.strip()]
    return "\n".join(f"<p>{_render_inline(p)}</p>" for p in paras)


def _render_bullets(block: str) -> str:
    """Render a ``-`` bullet list to ``<ul>``."""
    items: list[str] = []
    for line in block.splitlines():
        m = _BULLET_RE.match(line)
        if not m:
            continue
        items.append(f"<li>{_render_inline(m.group('text'))}</li>")
    if not items:
        return ""
    return "<ul>\n" + "\n".join(items) + "\n</ul>"


def _extract_action_items(block: str) -> list[tuple[bool, str]]:
    """Extract (checked, text) tuples from an Action Items block."""
    items: list[tuple[bool, str]] = []
    for line in block.splitlines():
        m = _CHECKBOX_RE.match(line)
        if m:
            items.append((m.group("mark").lower() == "x", m.group("text")))
            continue
        # Plain bullet fallback (some models drop the checkbox)
        m2 = _BULLET_RE.match(line)
        if m2:
            items.append((False, m2.group("text")))
    return items
