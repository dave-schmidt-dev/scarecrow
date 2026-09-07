"""HTML session report renderer.

Derives ``summary.html`` from ``summary.md`` plus the original transcript
events.  Markdown remains the source of truth (Obsidian sync, task review,
weekly reports all consume it); this module renders a richer presentation
layer alongside it without any additional model inference.

Sections produced:
  * Header — subject, participants, session window/duration
  * Data — stats (model, word counts, tokens, generation time, segments)
  * Summary of events — LLM ``## Summary`` prose
  * Key points — LLM ``## Key Points`` bullets
  * Minute-by-minute — transcript bucketed by elapsed minute
  * Tasks / TODOs — ``## Action Items`` merged with any leftover ``[TASK]``
    notes from the transcript that did not make it into the LLM output.
"""

from __future__ import annotations

import html
import json
import logging
import re
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from scarecrow.annotations import project_annotations
from scarecrow.summarizer import FOOTER_MARKER

log = logging.getLogger(__name__)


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


# ---------------------------------------------------------------------------
# Transcript shaping
# ---------------------------------------------------------------------------


def _format_clock(seconds: int) -> str:
    h, rem = divmod(max(0, seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h:d}:{m:02d}:{s:02d}" if h else f"{m:d}:{s:02d}"


def _format_duration_long(seconds: int) -> str:
    if seconds <= 0:
        return "0s"
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if h:
        parts.append(f"{h}h")
    if m:
        parts.append(f"{m}m")
    if s and not h:
        parts.append(f"{s}s")
    return " ".join(parts) or "0s"


def _describe_non_transcript(item: dict) -> str:
    """Short, human-readable label for a non-transcript item.

    Used as a fallback preview when a minute bucket has no transcript
    line — so the collapsed minute summary still says something useful
    instead of looking empty.
    """
    kind = item.get("kind", "")
    if kind == "note":
        tag = (item.get("tag") or "NOTE").upper()
        text = (item.get("text") or "").strip()
        if not text and tag in ("TASK", "CONTEXT"):
            return f"⚑ [{tag}] moment flagged"
        return f"[{tag}] {text}" if text else f"[{tag}]"
    if kind == "pause":
        return "Recording paused"
    if kind == "resume":
        return "Recording resumed"
    if kind == "divider":
        return "Divider"
    if kind in ("mute", "unmute"):
        source = item.get("source", "mic")
        label = "Mic" if source == "mic" else "Sys audio"
        action = "muted" if kind == "mute" else "unmuted"
        return f"{label} {action}"
    return ""


def _bucket_events_by_minute(events: list[dict]) -> list[dict]:
    """Return a list of {minute, items: [...]} for display.

    Items preserve their order within a minute and carry ``event_idx`` so
    downstream renderers can correlate them with sidebar artifacts (e.g.
    matching TASK notes to action items).  Event types surfaced:
      * transcript (with optional speaker label)
      * note (NOTE / TASK / CONTEXT)
      * divider (visual separator)
      * pause / resume
      * mute / unmute (with source)
    """
    buckets: dict[int, list[dict]] = {}
    for idx, ev in enumerate(events):
        kind = ev.get("type", "")
        if kind not in (
            "transcript",
            "note",
            "divider",
            "pause",
            "resume",
            "mute",
            "unmute",
        ):
            continue
        elapsed = int(ev.get("elapsed", 0) or 0)
        minute = elapsed // 60
        item: dict = {"elapsed": elapsed, "kind": kind, "event_idx": idx}

        if kind == "transcript":
            text = (ev.get("text") or "").strip()
            if not text:
                continue
            item["text"] = text
            item["speaker"] = ev.get("speaker") or None
            item["source"] = ev.get("source")
        elif kind == "note":
            tag = (ev.get("tag") or "NOTE").upper()
            if tag == "SPEAKERS":
                continue
            text = (ev.get("text") or "").strip()
            # Zero-content TASK/CONTEXT notes are moment-flags; let them through.
            if not text and tag not in ("TASK", "CONTEXT"):
                continue
            item["tag"] = tag
            item["text"] = text  # may be "" for marker flags
        elif kind in ("mute", "unmute"):
            item["source"] = ev.get("source", "mic")
        # divider / pause / resume need no extra fields

        buckets.setdefault(minute, []).append(item)

    out: list[dict] = []
    for minute in sorted(buckets):
        out.append({"minute": minute, "items": buckets[minute]})
    return out


def _extract_subject(events: list[dict], fallback: str) -> str:
    """Most recent session_renamed wins; otherwise fall back to dir name."""
    name = ""
    for ev in events:
        if ev.get("type") == "session_renamed":
            candidate = (ev.get("name") or "").strip()
            if candidate:
                name = candidate
    return name or fallback


def _extract_session_window(events: list[dict]) -> tuple[str | None, int]:
    """Return (ISO start timestamp, elapsed seconds)."""
    start: str | None = None
    elapsed = 0
    for ev in events:
        kind = ev.get("type")
        if kind == "session_start" and not start:
            start = ev.get("timestamp")
        if kind == "session_metrics":
            elapsed = max(elapsed, int(ev.get("elapsed", 0) or 0))
        if kind == "segment_boundary":
            elapsed = max(elapsed, int(ev.get("elapsed", 0) or 0))
    return start, elapsed


def _extract_participants(events: list[dict]) -> list[str]:
    """Extract participant names from SPEAKERS notes (latest wins)."""
    names: list[str] = []
    seen: set[str] = set()
    for ev in events:
        if ev.get("type") != "note" or (ev.get("tag") or "").upper() != "SPEAKERS":
            continue
        text = ev.get("text") or ""
        for part in text.split():
            if ":" not in part:
                continue
            _, raw = part.split(":", 1)
            for name in raw.split(","):
                name = name.strip()
                if name and name.lower() not in seen:
                    seen.add(name.lower())
                    names.append(name)
    return names


def _leftover_task_notes(events: list[dict], known: Iterable[str]) -> list[str]:
    """Return [TASK] note texts not already represented in Action Items."""
    known_norm = {_normalize(t) for t in known}
    out: list[str] = []
    seen: set[str] = set()
    for ev in events:
        if ev.get("type") != "note" or (ev.get("tag") or "").upper() != "TASK":
            continue
        text = (ev.get("text") or "").strip()
        if not text:
            continue
        norm = _normalize(text)
        if norm in known_norm or norm in seen:
            continue
        seen.add(norm)
        out.append(text)
    return out


def _normalize(text: str) -> str:
    return re.sub(r"\W+", " ", text).strip().lower()


def _build_task_correspondence(
    events: list[dict], action_items_raw: list[tuple[bool, str]]
) -> tuple[list[dict], dict[int, dict]]:
    """Pair action items with originating ``[TASK]`` notes.

    Returns ``(sidebar_items, source_idx_to_sidebar)``:
      * ``sidebar_items`` — ordered, numbered list of dicts the sidebar
        renderer consumes. Each entry has ``sidebar_id``, ``number``,
        ``checked``, ``text``, ``source_event_idx`` (or None), and
        ``from_transcript`` (True if the entry originated from a TASK note
        with no matching action item).
      * ``source_idx_to_sidebar`` — for each event index that is a TASK note
        backed by a sidebar entry, maps idx → that sidebar entry. Used by
        the minute renderer to emit a "→ #N" badge.
    """
    # Collect TASK note events with their indices and normalized text.
    task_notes: list[tuple[int, str, str]] = []
    for idx, ev in enumerate(events):
        if ev.get("type") != "note" or (ev.get("tag") or "").upper() != "TASK":
            continue
        text = (ev.get("text") or "").strip()
        if not text:
            continue
        task_notes.append((idx, text, _normalize(text)))

    # Group by normalized text for greedy first-match assignment.
    notes_by_norm: dict[str, list[tuple[int, str]]] = {}
    for idx, text, norm in task_notes:
        notes_by_norm.setdefault(norm, []).append((idx, text))

    sidebar_items: list[dict] = []
    used_idxs: set[int] = set()
    source_idx_to_sidebar: dict[int, dict] = {}

    for i, (checked, text) in enumerate(action_items_raw, start=1):
        norm = _normalize(text)
        source_idx: int | None = None
        for cand_idx, _cand_text in notes_by_norm.get(norm, []):
            if cand_idx not in used_idxs:
                source_idx = cand_idx
                used_idxs.add(cand_idx)
                break
        entry = {
            "sidebar_id": f"a{i}",
            "number": i,
            "checked": checked,
            "text": text,
            "source_event_idx": source_idx,
            "from_transcript": False,
        }
        sidebar_items.append(entry)
        if source_idx is not None:
            source_idx_to_sidebar[source_idx] = entry

    # Leftover TASK notes (no matching action item) become additional
    # sidebar entries so nothing the user explicitly tagged gets lost.
    next_number = len(sidebar_items) + 1
    for idx, text, _norm in task_notes:
        if idx in used_idxs:
            continue
        entry = {
            "sidebar_id": f"a{next_number}",
            "number": next_number,
            "checked": False,
            "text": text,
            "source_event_idx": idx,
            "from_transcript": True,
        }
        sidebar_items.append(entry)
        source_idx_to_sidebar[idx] = entry
        next_number += 1

    return sidebar_items, source_idx_to_sidebar


# ---------------------------------------------------------------------------
# Template
# ---------------------------------------------------------------------------


_REPORT_JS = """
(() => {
  const minutes = document.querySelector('.minutes');
  if (!minutes) return;
  const chips = document.querySelectorAll('.chip[data-speaker]');
  const clearBtn = document.querySelector('.chip[data-clear]');
  let active = null;

  function apply() {
    document.querySelectorAll('.line[data-speaker]').forEach(line => {
      line.hidden = active && line.dataset.speaker !== active;
    });
    document.querySelectorAll('.minute').forEach(m => {
      let speakers = [];
      try {
        speakers = m.dataset.speakers ? JSON.parse(m.dataset.speakers) : [];
      } catch (e) {
        speakers = [];
      }
      // Show a minute if no filter, or it contains the speaker, or it has
      // non-transcript content (notes/events) that should remain visible.
      const hasSpeaker = !active || speakers.includes(active);
      const hasNonTranscript = m.querySelectorAll('.body .line:not([data-speaker])').length > 0;
      m.hidden = !(hasSpeaker || hasNonTranscript);
    });
    chips.forEach(c => c.classList.toggle('active', c.dataset.speaker === active));
    if (clearBtn) clearBtn.hidden = !active;
  }

  chips.forEach(c => {
    c.addEventListener('click', () => {
      active = active === c.dataset.speaker ? null : c.dataset.speaker;
      apply();
    });
  });
  if (clearBtn) {
    clearBtn.addEventListener('click', () => { active = null; apply(); });
    clearBtn.hidden = true;
  }

  // Expand all / Collapse all toggle for the minute sections.
  const toggleBtn = document.querySelector('[data-toggle-minutes]');
  if (toggleBtn) {
    let allOpen = false;
    toggleBtn.addEventListener('click', () => {
      allOpen = !allOpen;
      document.querySelectorAll('.minute').forEach(d => { d.open = allOpen; });
      toggleBtn.textContent = allOpen ? 'Collapse all' : 'Expand all';
    });
  }

  // Brief highlight when scrolling to a cross-linked task/source via hash.
  function flashTarget() {
    const id = location.hash.slice(1);
    if (!id) return;
    const el = document.getElementById(id);
    if (!el) return;
    el.classList.add('flash');
    setTimeout(() => el.classList.remove('flash'), 1600);
    // If the target lives inside a collapsed <details>, open it first.
    const det = el.closest('details');
    if (det && !det.open) det.open = true;
  }
  window.addEventListener('hashchange', flashTarget);
  // Slight delay so the layout settles before initial flash.
  if (location.hash) setTimeout(flashTarget, 50);
})();
""".strip()


_CSS = """
:root {
  color-scheme: dark;
  --bg: #0f1419; --bg2: #161c24; --bg3: #1a212b;
  --fg: #f0f3f7; --muted: #8b96a5; --rule: #1f2731;
  --card: #161c24; --accent: #ff6b9d; --accent2: #ffd166; --accent3: #38bdf8;
  --task-bg: #2a1822; --note-bg: #1a2b1a; --context-bg: #1f1a2b;
  --flash: #ff6b9d44;
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
html, body { margin: 0; background: var(--bg); color: var(--fg);
  font: 15px/1.6 -apple-system, BlinkMacSystemFont, "Inter", system-ui, sans-serif; }

/* ---------- Layout ----------------------------------------------------- */
.page {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 320px;
  grid-template-areas:
    "header  header"
    "summary tasks"
    "minutes tasks"
    "data    data"
    "footer  footer";
  max-width: 1200px;
  margin: 0 auto;
  padding: 0 24px 64px;
  gap: 28px 32px;
}
.session-header { grid-area: header; }
.summary { grid-area: summary; }
.minutes { grid-area: minutes; }
.tasks-frame { grid-area: tasks; }
.data    { grid-area: data; }
footer   { grid-area: footer; }

@media (max-width: 880px) {
  .page {
    grid-template-columns: 1fr;
    grid-template-areas: "header" "tasks" "summary" "minutes" "data" "footer";
  }
}

/* ---------- Sticky header --------------------------------------------- */
.session-header {
  position: sticky;
  top: 0;
  z-index: 10;
  margin: 0 -24px 0;
  padding: 16px 24px 14px;
  background: rgba(15, 20, 25, 0.85);
  backdrop-filter: saturate(180%) blur(14px);
  -webkit-backdrop-filter: saturate(180%) blur(14px);
  border-bottom: 1px solid var(--rule);
}
h1 { font-size: 22px; margin: 0; font-weight: 700; letter-spacing: -0.015em; line-height: 1.2; }
.session-header .meta { font-size: 13px; margin: 2px 0 0; }
.session-header h3 { margin: 10px 0 6px; }
.filter-hint { color: var(--muted); font-weight: 400; text-transform: none; letter-spacing: 0; font-size: 11px; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; margin: 0; align-items: center; }

/* Participant chips are buttons — clickable filter */
.chip { background: var(--card); color: var(--fg); padding: 4px 12px; border-radius: 999px;
  font-size: 12px; border: 1px solid var(--rule); cursor: pointer; font-family: inherit;
  transition: background 120ms, border-color 120ms, color 120ms; }
.chip:hover { background: var(--bg3); border-color: var(--accent); }
.chip.active { background: var(--accent); color: #fff; border-color: var(--accent); }
.chip-clear { color: var(--muted); border-style: dashed; }
.chip-clear:hover { color: var(--accent); border-color: var(--accent); }

/* ---------- Headings + body ------------------------------------------- */
h2 { font-size: 13px; margin: 0 0 14px; padding: 0; border: none; color: var(--accent);
  text-transform: uppercase; letter-spacing: 0.12em; font-weight: 700; }
h3 { font-size: 11px; margin: 16px 0 8px; color: var(--muted); font-weight: 700;
  text-transform: uppercase; letter-spacing: 0.08em; }
p { margin: 0 0 12px; }
.summary p { font-size: 16px; line-height: 1.65; }
code { background: var(--card); padding: 1px 6px; border-radius: 3px; color: var(--accent2); font-size: 0.9em; }
.meta { color: var(--muted); font-size: 13px; }

.summary, .minutes { padding-top: 8px; }

/* ---------- Key points: numbered badge -------------------------------- */
.summary ul { padding: 0; margin: 6px 0 0; list-style: none; counter-reset: kp; }
.summary ul li { counter-increment: kp; padding: 10px 0 10px 38px;
  position: relative; border-bottom: 1px solid var(--rule); font-size: 14.5px; line-height: 1.5; }
.summary ul li:last-child { border-bottom: none; }
.summary ul li::before { content: counter(kp); position: absolute; left: 0; top: 10px;
  width: 26px; height: 26px; background: var(--accent); color: #fff; border-radius: 50%;
  display: flex; align-items: center; justify-content: center; font-weight: 700; font-size: 12px; }

/* ---------- Minute by minute (timeline rail) -------------------------- */
.section-head { display: flex; align-items: baseline; justify-content: space-between;
  margin-bottom: 14px; gap: 12px; }
.section-head h2 { margin: 0; }
.toggle-all { background: transparent; border: 1px solid var(--rule); color: var(--muted);
  padding: 4px 10px; border-radius: 4px; font-size: 11px; cursor: pointer; font-family: inherit;
  text-transform: uppercase; letter-spacing: 0.06em; font-weight: 700;
  transition: border-color 120ms, color 120ms; }
.toggle-all:hover { color: var(--accent); border-color: var(--accent); }
.minutes h2::before { content: "⏱  "; color: var(--accent); }
.minute { border: none; border-left: 2px solid var(--rule); border-radius: 0; margin: 0;
  background: transparent; padding-left: 0; }
.minute > summary { padding: 10px 12px 10px 24px; cursor: pointer; font-weight: 600; font-size: 14px;
  list-style: none; position: relative; }
.minute > summary::-webkit-details-marker { display: none; }
.minute > summary::before { content: ""; position: absolute; left: -7px; top: 14px;
  width: 12px; height: 12px; border-radius: 50%; background: var(--bg); border: 2px solid var(--muted);
  transition: background 120ms, border-color 120ms; }
.minute[open] > summary::before { background: var(--accent); border-color: var(--accent); }
.minute .timecode { color: var(--accent); font-weight: 600; margin-right: 10px;
  font-variant-numeric: tabular-nums; font-size: 13px; }
.minute .preview { color: var(--muted); font-weight: 400; font-style: italic; }
.minute .body { padding: 4px 12px 14px 24px; }
.line { display: flex; gap: 12px; padding: 5px 0; align-items: baseline; transition: background 200ms; }
.line .ts { color: var(--muted); font-variant-numeric: tabular-nums; font-size: 11px;
  min-width: 48px; font-family: "SF Mono", Menlo, monospace; }
.line .speaker { font-weight: 700; min-width: 100px; color: var(--accent); font-size: 12px;
  text-transform: uppercase; letter-spacing: 0.04em; }
.line .text { flex: 1; }
.line.note .text { background: var(--note-bg); padding: 5px 10px; border-radius: 4px; }
.line.task .text { background: var(--task-bg); padding: 5px 10px; border-radius: 4px;
  border-left: 3px solid var(--accent2); }
.line.task .speaker { color: var(--accent2); }
.line.context .text { background: var(--context-bg); padding: 5px 10px; border-radius: 4px; font-style: italic; }
.line.context .speaker { color: var(--accent3); }
.line.event .text { color: var(--muted); font-style: italic; }
.line.divider .text { color: var(--rule); }

/* "→ #N" badge on a TASK line, linking to sidebar entry */
.task-link { color: var(--accent3); text-decoration: none; margin-left: 8px;
  font-size: 11px; font-weight: 600; padding: 1px 6px; border-radius: 3px;
  background: rgba(56, 189, 248, 0.12); }
.task-link:hover { background: var(--accent3); color: #0a0f15; }

/* Standalone TASK callout — sits BETWEEN minute rows on the timeline rail,
   amber-accented to visually distinguish from gray minute markers.        */
.task-callout {
  display: flex; gap: 12px; align-items: baseline;
  padding: 10px 14px 10px 24px;
  margin: 4px 0;
  border-left: 2px solid var(--accent2);
  background: var(--task-bg);
  border-radius: 0 6px 6px 0;
  position: relative;
}
.task-callout::before {
  content: "";
  position: absolute;
  left: -7px; top: 14px;
  width: 12px; height: 12px;
  border-radius: 50%;
  background: var(--accent2);
  border: 2px solid var(--accent2);
  box-shadow: 0 0 0 3px var(--bg);
}
.task-callout .ts { color: var(--muted); font-variant-numeric: tabular-nums;
  font-size: 11px; min-width: 48px; font-family: "SF Mono", Menlo, monospace; }
.task-callout .marker { color: var(--accent2); font-weight: 700; font-size: 11px;
  text-transform: uppercase; letter-spacing: 0.1em; min-width: 60px; }
.task-callout .text { flex: 1; color: var(--fg); font-weight: 500; }

/* Zero-content TASK flag — muted outline style, distinct from amber callouts. */
.task-flag-callout {
  display: flex; gap: 12px; align-items: baseline;
  padding: 8px 14px 8px 24px;
  margin: 4px 0;
  border-left: 2px dashed var(--muted);
  background: transparent;
  border-radius: 0 6px 6px 0;
  position: relative;
}
.task-flag-callout::before {
  content: "";
  position: absolute;
  left: -7px; top: 12px;
  width: 12px; height: 12px;
  border-radius: 50%;
  background: var(--bg);
  border: 2px dashed var(--muted);
  box-shadow: 0 0 0 3px var(--bg);
}
.task-flag-callout .ts { color: var(--muted); font-variant-numeric: tabular-nums;
  font-size: 11px; min-width: 48px; font-family: "SF Mono", Menlo, monospace; }
.task-flag-callout .marker { color: var(--muted); font-weight: 700; font-size: 11px;
  text-transform: uppercase; letter-spacing: 0.1em; min-width: 60px; }
.task-flag-callout .text { flex: 1; color: var(--muted); font-style: italic; font-size: 13px; }

/* Closing "Outcomes from this call" group — unanchored sidebar items.    */
.outcomes-header { margin: 28px 0 8px; padding-left: 24px; border-left: 2px solid var(--rule); }
.outcomes-header h3 { margin: 0 0 4px; color: var(--accent2); }
.outcomes-header .meta { font-size: 12px; }
.task-callout.outcome { border-left-color: var(--accent2); opacity: 0.95; }
.task-callout.outcome::before { background: var(--bg); border-color: var(--accent2); }
.task-callout.outcome .ts { color: var(--muted); font-style: italic; }
.task-callout.outcome .marker { color: var(--accent2); }

/* ---------- Tasks sidebar (sticky inside frame, releases at minutes-row end) */
.tasks { background: var(--bg2); border-radius: 8px; padding: 16px 18px;
  position: sticky; top: 116px; max-height: calc(100vh - 140px); overflow-y: auto; }
.tasklist { padding: 0; list-style: none; margin: 0; }
.tasklist li { display: grid; grid-template-columns: 28px 18px 1fr auto;
  gap: 8px; align-items: start; padding: 10px 0; border-bottom: 1px solid var(--rule);
  font-size: 13px; line-height: 1.45; }
.tasklist li:last-child { border-bottom: none; }
.tasklist li .num { color: var(--accent); font-weight: 700; font-size: 12px; padding-top: 1px; }
.tasklist input[type=checkbox] { margin: 4px 0 0; accent-color: var(--accent); }
.tasklist input[type=checkbox]:checked ~ .task-text { color: var(--muted); text-decoration: line-through; }
.tasklist .task-text { min-width: 0; word-wrap: break-word; }
.tasklist .from-transcript { background: var(--task-bg); padding: 1px 6px; border-radius: 3px;
  font-size: 10px; color: var(--accent2); white-space: nowrap; align-self: center; }
.tasklist .task-link { font-size: 11px; }

/* ---------- Data band (full-width) ------------------------------------ */
.data { background: var(--bg2); border-radius: 8px; padding: 18px 22px; }
.stats { display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
  gap: 12px 24px; margin: 0; }
.stats dt { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; }
.stats dd { margin: 2px 0 0; font-size: 14px; font-weight: 500; font-variant-numeric: tabular-nums; }

/* ---------- :target flash for cross-link jumps ------------------------ */
.flash { animation: flash 1.6s ease-out; }
@keyframes flash {
  0%   { background: var(--flash); box-shadow: 0 0 0 4px var(--flash); }
  100% { background: transparent; box-shadow: none; }
}

footer { margin-top: 8px; padding-top: 14px; border-top: 1px solid var(--rule);
  color: var(--muted); font-size: 12px; }
""".strip()


# ---------------------------------------------------------------------------
# Print-mode CSS additions (appended after _CSS when print_mode=True)
# ---------------------------------------------------------------------------

_CSS_PRINT = """
/* Force dark background colors to survive printing. */
* { print-color-adjust: exact; -webkit-print-color-adjust: exact; }

@page {
  margin: 18mm 15mm;
  background: var(--bg);
}

html, body { background: var(--bg); }

/* Break avoidance — keep callouts together across pages. */
.task-callout, .task-flag-callout, .task-callout.outcome,
.outcomes-header, .tasklist li { break-inside: avoid; page-break-inside: avoid; }

/* ---- Linearise the two-column grid into a single flow column ---- */
.page {
  display: block;
  max-width: none;
  padding: 0;
  gap: 0;
}

/* De-sticky the header so it prints in place and doesn't repeat. */
.session-header {
  position: static;
  margin: 0 0 20px;
  backdrop-filter: none;
  -webkit-backdrop-filter: none;
}

/* Tasks sidebar: make it full-width and static, positioned after key points. */
.tasks-frame { display: block; width: 100%; margin: 0 0 24px; }
.tasks { position: static; max-height: none; overflow: visible; }

/* Spacing between the major sections. The print PDF has a full-bleed dark
   content block, so prose sections need their own inset instead of relying on
   the screen layout's outer page padding. */
.summary, .minutes {
  padding: 20px 28px;
  margin: 0 0 24px;
  box-sizing: border-box;
}
.data { margin: 24px 0 0; }

/* Flagged moments — digest section replacing the full timeline. */
.flagged h2::before { content: "⚑  "; color: var(--accent2); }

/* WeasyPrint renders dark fills crisply; give text inside filled pills/callouts
   a little more breathing room so letters don't sit tight against color blocks. */
.chip, code, .task-link, .tasklist .from-transcript {
  padding-top: 3px;
  padding-bottom: 3px;
}
.line.note .text, .line.task .text, .line.context .text {
  padding: 6px 12px;
}
.task-callout, .task-flag-callout {
  padding-top: 12px;
  padding-right: 16px;
  padding-bottom: 12px;
}
.task-callout .text, .task-flag-callout .text {
  padding: 2px 0;
}

/* Hide interactive-only chrome that is meaningless on paper. */
.toggle-all { display: none; }
.chip-clear { display: none; }
.filter-hint { display: none; }
""".strip()


def _render_minute(
    minute: dict, source_idx_to_sidebar: dict[int, dict] | None = None
) -> str:
    source_idx_to_sidebar = source_idx_to_sidebar or {}
    items = minute["items"]
    start_clock = _format_clock(minute["minute"] * 60)
    # Preview: first transcript line for the minute, truncated. When the
    # minute has no transcript (e.g. only a pause/divider/state event),
    # fall back to a short label for the first non-transcript item so the
    # collapsed summary still conveys what's in there.
    preview = ""
    for it in items:
        if it["kind"] == "transcript":
            txt = it["text"]
            preview = (txt[:90] + "…") if len(txt) > 90 else txt
            break
    if not preview:
        for it in items:
            label = _describe_non_transcript(it)
            if label:
                preview = (label[:90] + "…") if len(label) > 90 else label
                break

    rows: list[str] = []
    speakers_seen: set[str] = set()
    for it in items:
        ts = _format_clock(it["elapsed"])
        kind = it["kind"]
        if kind == "transcript":
            speaker = it.get("speaker") or (
                "Mic"
                if it.get("source") == "mic"
                else "Sys"
                if it.get("source") == "sys"
                else ""
            )
            if speaker:
                speakers_seen.add(speaker)
            sp_html = (
                f'<span class="speaker">{html.escape(speaker)}</span>'
                if speaker
                else '<span class="speaker"></span>'
            )
            speaker_attr = (
                f' data-speaker="{html.escape(speaker, quote=True)}"' if speaker else ""
            )
            rows.append(
                f'<div class="line"{speaker_attr}><span class="ts">{ts}</span>{sp_html}'
                f'<span class="text">{html.escape(it["text"])}</span></div>'
            )
        elif kind == "note":
            tag = it["tag"]
            # TASK notes are promoted to standalone callouts between minutes
            # by the assembler in render_session_report; skip them here so
            # they don't render twice.
            if tag == "TASK":
                continue
            css = "context" if tag == "CONTEXT" else "note"
            rows.append(
                f'<div class="line {css}">'
                f'<span class="ts">{ts}</span>'
                f'<span class="speaker">[{html.escape(tag)}]</span>'
                f'<span class="text">{html.escape(it["text"])}</span></div>'
            )
        elif kind == "divider":
            rows.append(
                f'<div class="line divider"><span class="ts">{ts}</span>'
                f'<span class="speaker"></span><span class="text">— divider —</span></div>'
            )
        elif kind == "pause":
            rows.append(
                f'<div class="line event"><span class="ts">{ts}</span>'
                f'<span class="speaker"></span><span class="text">Recording paused</span></div>'
            )
        elif kind == "resume":
            rows.append(
                f'<div class="line event"><span class="ts">{ts}</span>'
                f'<span class="speaker"></span><span class="text">Recording resumed</span></div>'
            )
        elif kind in ("mute", "unmute"):
            source = it.get("source", "mic")
            label = "Mic" if source == "mic" else "Sys audio"
            action = "muted" if kind == "mute" else "unmuted"
            rows.append(
                f'<div class="line event"><span class="ts">{ts}</span>'
                f'<span class="speaker"></span>'
                f'<span class="text">{html.escape(f"{label} {action}")}</span></div>'
            )

    body = "\n".join(rows)
    preview_html = (
        f' <span class="preview">— {html.escape(preview)}</span>' if preview else ""
    )
    speakers_attr = (
        f' data-speakers="{html.escape(json.dumps(sorted(speakers_seen)), quote=True)}"'
        if speakers_seen
        else ""
    )
    return (
        f'<details class="minute"{speakers_attr}><summary>'
        f'<span class="timecode">{start_clock}</span>'
        f"Minute {minute['minute'] + 1}{preview_html}"
        f"</summary>\n"
        f'<div class="body">\n{body}\n</div>\n'
        f"</details>"
    )


def _flatten_minute_blocks(minutes: list[dict]) -> list[dict]:
    """Interleave minute buckets with extracted TASK callouts.

    Returns a flat, chronologically ordered list of blocks where each block
    is either ``{"kind": "minute", ...}`` (rendered as a collapsible
    ``<details>``), ``{"kind": "task", ...}`` (explicit amber callout),
    or ``{"kind": "task_flag", ...}`` (zero-content moment-flag callout,
    rendered with a muted outline style and ⚑ glyph).

    A TASK is placed AFTER its own minute (not at its exact elapsed
    position) so the callout sits between minute rows visually. The
    timecode on the callout preserves the precise moment.
    """
    blocks_with_keys: list[tuple[tuple, dict]] = []
    for bucket in minutes:
        minute_n = bucket["minute"]
        non_task_items: list[dict] = []
        task_items: list[dict] = []
        for item in bucket["items"]:
            if item.get("kind") == "note" and (item.get("tag") or "").upper() == "TASK":
                task_items.append(item)
            else:
                non_task_items.append(item)
        # The minute block sorts first within its slot (sub-key 0).
        if non_task_items:
            blocks_with_keys.append(
                (
                    (minute_n, 0, 0),
                    {"kind": "minute", "minute": minute_n, "items": non_task_items},
                )
            )
        # Tasks sort after the minute (sub-key 1), preserving inter-task order
        # by their elapsed time.  Zero-content notes become task_flag blocks.
        for item in task_items:
            text = (item.get("text") or "").strip()
            block_kind = "task" if text else "task_flag"
            blocks_with_keys.append(
                (
                    (minute_n, 1, item["elapsed"]),
                    {
                        "kind": block_kind,
                        "elapsed": item["elapsed"],
                        "event_idx": item.get("event_idx", -1),
                        "text": text,
                    },
                )
            )
    blocks_with_keys.sort(key=lambda kv: kv[0])
    return [b for _, b in blocks_with_keys]


def _render_task_callout(
    block: dict, source_idx_to_sidebar: dict[int, dict] | None = None
) -> str:
    """Render a standalone TASK milestone that sits between minute rows."""
    source_idx_to_sidebar = source_idx_to_sidebar or {}
    sidebar = source_idx_to_sidebar.get(block.get("event_idx", -1))
    ts = _format_clock(block["elapsed"])
    id_attr = ""
    badge_html = ""
    if sidebar:
        id_attr = f' id="task-src-{sidebar["sidebar_id"]}"'
        badge_html = (
            f' <a class="task-link" href="#{sidebar["sidebar_id"]}" '
            f'title="Jump to Task #{sidebar["number"]} in sidebar">'
            f"→ #{sidebar['number']}</a>"
        )
    return (
        f'<div class="task-callout"{id_attr}>'
        f'<span class="ts">{ts}</span>'
        f'<span class="marker">Task</span>'
        f'<span class="text">{html.escape(block["text"])}{badge_html}</span>'
        f"</div>"
    )


def _render_task_flag_callout(block: dict, events: list[dict] | None = None) -> str:
    """Render a zero-content TASK moment-flag between minute rows.

    Uses the preceding transcript line (from the same minute bucket) as a
    preview so the timeline rail still reads.  Visual style: muted dashed
    border, ⚑ glyph — distinct from the amber explicit-task callout.
    """
    ts = _format_clock(block["elapsed"])
    event_idx = block.get("event_idx", -1)

    # Find the preceding transcript line to use as preview context.
    preview = ""
    if events and event_idx > 0:
        for i in range(event_idx - 1, -1, -1):
            ev = events[i]
            if ev.get("type") == "transcript":
                txt = (ev.get("text") or "").strip()
                if txt:
                    preview = (txt[:80] + "…") if len(txt) > 80 else txt
                    break

    preview_html = (
        f' <span style="font-weight:400;opacity:0.7;">— {html.escape(preview)}</span>'
        if preview
        else ""
    )
    return (
        f'<div class="task-flag-callout">'
        f'<span class="ts">{ts}</span>'
        f'<span class="marker">⚑ Task</span>'
        f'<span class="text">moment flagged{preview_html}</span>'
        f"</div>"
    )


def _render_tasks(sidebar_items: list[dict]) -> str:
    """Render the numbered Tasks list with cross-links back to transcript.

    Every entry gets a ``↗`` link to its representation on the timeline:
    inline TASK callout for entries with a transcript anchor, or the
    closing "Outcomes from this call" block for entries without one. The
    target id is the same (``task-src-<sidebar_id>``) in both cases.
    """
    if not sidebar_items:
        return '<p class="meta">No action items.</p>'
    rows: list[str] = []
    for entry in sidebar_items:
        checked = entry["checked"]
        attr = " checked" if checked else ""
        sidebar_id = entry["sidebar_id"]
        title = (
            "Jump to source in transcript"
            if entry.get("source_event_idx") is not None
            else "Jump to outcomes section"
        )
        src_html = (
            f' <a class="task-link" href="#task-src-{sidebar_id}" title="{title}">↗</a>'
        )
        from_tag = (
            '<span class="from-transcript">from [TASK] note</span>'
            if entry.get("from_transcript")
            else ""
        )
        rows.append(
            f'<li id="{sidebar_id}">'
            f'<span class="num">#{entry["number"]}</span>'
            f'<input type="checkbox" disabled{attr}>'
            f'<span class="task-text">{_render_inline(entry["text"])}{src_html}</span>'
            f"{from_tag}"
            f"</li>"
        )
    return '<ul class="tasklist">\n' + "\n".join(rows) + "\n</ul>"


def _assemble_timeline_blocks(
    minutes: list[dict], sidebar_items: list[dict]
) -> list[dict]:
    """Same as _flatten_minute_blocks plus a closing 'outcomes' section
    for sidebar items not anchored to a transcript TASK note.

    The closing section is a header block + one ``outcome`` block per
    unanchored sidebar item, in sidebar order.
    """
    blocks = _flatten_minute_blocks(minutes)
    outcomes = [item for item in sidebar_items if item.get("source_event_idx") is None]
    if outcomes:
        blocks.append({"kind": "outcomes_header"})
        for entry in outcomes:
            blocks.append({"kind": "outcome", "sidebar_entry": entry})
    return blocks


def _render_outcomes_header() -> str:
    return (
        '<div class="outcomes-header">'
        "<h3>Outcomes from this call</h3>"
        '<p class="meta">These action items came from the model\'s overall '
        "analysis and aren't anchored to a specific moment. "
        "Tip: tag moments with <code>[TASK]</code> mid-call to place them on "
        "the timeline at their exact time."
        "</p>"
        "</div>"
    )


def _render_outcome_callout(block: dict) -> str:
    """Outcome callout — same visual family as a task callout, but explicitly
    labeled as not having a timeline anchor (no timestamp, 'Outcome' marker).
    """
    entry = block["sidebar_entry"]
    sidebar_id = entry["sidebar_id"]
    badge_html = (
        f' <a class="task-link" href="#{sidebar_id}" '
        f'title="Jump to Task #{entry["number"]} in sidebar">'
        f"→ #{entry['number']}</a>"
    )
    return (
        f'<div class="task-callout outcome" id="task-src-{sidebar_id}">'
        f'<span class="ts">—</span>'
        f'<span class="marker">Outcome</span>'
        f'<span class="text">{html.escape(entry["text"])}{badge_html}</span>'
        f"</div>"
    )


def render_session_report(
    session_dir: Path,
    *,
    summary_md_text: str,
    events: list[dict],
    stats: dict | None = None,
    output_name: str = "summary.html",
    print_mode: bool = False,
) -> Path:
    """Render summary.html (or a print-mode variant) for a session.

    Args:
        session_dir: Directory containing transcript.jsonl and summary.md.
        summary_md_text: The structured markdown produced by the LLM (with or
            without the metadata footer).
        events: Raw transcript events (as parsed from transcript.jsonl, with
            speaker labels already applied).
        stats: Optional dict with keys: model, backend_info, transcript_words,
            summary_words, total_tokens, summarize_seconds, n_segments.
        output_name: Output filename (default ``summary.html``).
        print_mode: When True, render a print-friendly DIGEST variant — a
            2-4 page shareable meeting brief, not the full transcript:
            - Keeps header, Summary of events, Key Points, Tasks & TODOs
              (linearised after Key Points), "Outcomes from this call",
              and the Data band.
            - The minute-by-minute timeline is REPLACED by a compact
              "Flagged moments" section: only explicit ``[TASK]`` amber
              callouts and zero-content ⚑ flag callouts, chronological,
              with timestamp + preview. Omitted cleanly when none exist.
            - Sticky positioning disabled; chips are plain spans; the
              Expand/Collapse-all toggle and all interactive JS are omitted.
            - ``print-color-adjust: exact`` CSS so the dark theme survives
              printing; ``@page`` margins and ``break-inside: avoid``.
            When False (default), output is byte-identical to the previous
            behaviour and existing tests pass unmodified.
    """
    events = project_annotations(events)
    stats = stats or {}
    sections = _split_sections(summary_md_text)

    summary_block = sections.get("Summary", "")
    key_points_block = sections.get("Key Points", "")
    action_block = sections.get("Action Items", "")

    subject = _extract_subject(events, fallback=session_dir.name)
    participants = _extract_participants(events)
    start_iso, elapsed = _extract_session_window(events)
    minutes = _bucket_events_by_minute(events)
    action_items = _extract_action_items(action_block)
    sidebar_items, source_idx_to_sidebar = _build_task_correspondence(
        events, action_items
    )

    # Header rendering
    start_display = ""
    end_display = ""
    if start_iso:
        try:
            start_dt = datetime.fromisoformat(start_iso)
            start_display = start_dt.strftime("%a %b %-d, %Y · %-I:%M %p")
            if elapsed:
                end_dt = start_dt.fromtimestamp(start_dt.timestamp() + elapsed)
                end_display = end_dt.strftime("%-I:%M %p")
        except ValueError:
            start_display = start_iso

    # In print mode, render chips as plain spans (no click-to-filter).
    if print_mode:
        chips = (
            "".join(
                f'<span class="chip">{html.escape(name)}</span>'
                for name in participants
            )
            or '<span class="meta">No participants tagged</span>'
        )
    else:
        chips = (
            "".join(
                f'<button type="button" class="chip" data-speaker="{html.escape(name, quote=True)}">'
                f"{html.escape(name)}</button>"
                for name in participants
            )
            or '<span class="meta">No participants tagged</span>'
        )

    stats_rows: list[tuple[str, str]] = []
    if stats.get("model"):
        stats_rows.append(("Model", str(stats["model"])))
    if stats.get("backend_info"):
        stats_rows.append(("Backend", str(stats["backend_info"])))
    if stats.get("transcript_words") is not None:
        stats_rows.append(("Transcript", f"{stats['transcript_words']:,} words"))
    if stats.get("summary_words") is not None:
        stats_rows.append(("Summary", f"{stats['summary_words']:,} words"))
    if stats.get("total_tokens"):
        stats_rows.append(("Tokens", f"{stats['total_tokens']:,}"))
    if stats.get("summarize_seconds"):
        stats_rows.append(("Generation", f"{stats['summarize_seconds']:.1f}s"))
    if stats.get("n_segments") and stats["n_segments"] > 1:
        stats_rows.append(("Segments", str(stats["n_segments"])))
    stats_rows.append(("Session", _format_duration_long(elapsed)))
    stats_rows.append(("Started", start_display or "unknown"))
    if end_display:
        stats_rows.append(("Ended", end_display))

    stats_html = "\n".join(
        f"<dt>{html.escape(k)}</dt><dd>{html.escape(v)}</dd>" for k, v in stats_rows
    )

    timeline_blocks = _assemble_timeline_blocks(minutes, sidebar_items)
    if print_mode:
        # Digest variant: NO minute-by-minute transcript. Only the flagged
        # moments (explicit TASK callouts + ⚑ moment-flags, chronological)
        # and the closing "Outcomes from this call" block survive.
        flagged_parts: list[str] = []
        outcome_parts: list[str] = []
        for block in timeline_blocks:
            kind = block["kind"]
            if kind == "task":
                flagged_parts.append(_render_task_callout(block, source_idx_to_sidebar))
            elif kind == "task_flag":
                flagged_parts.append(_render_task_flag_callout(block, events))
            elif kind == "outcomes_header":
                outcome_parts.append(_render_outcomes_header())
            elif kind == "outcome":
                outcome_parts.append(_render_outcome_callout(block))
        flagged_html = "\n".join(flagged_parts)
        outcomes_html = "\n".join(outcome_parts)
        minutes_html = ""  # unused in the print template
    else:
        flagged_html = ""
        outcomes_html = ""
        if timeline_blocks:
            rendered_blocks: list[str] = []
            for block in timeline_blocks:
                kind = block["kind"]
                if kind == "minute":
                    rendered_blocks.append(_render_minute(block, source_idx_to_sidebar))
                elif kind == "task":
                    rendered_blocks.append(
                        _render_task_callout(block, source_idx_to_sidebar)
                    )
                elif kind == "task_flag":
                    rendered_blocks.append(_render_task_flag_callout(block, events))
                elif kind == "outcomes_header":
                    rendered_blocks.append(_render_outcomes_header())
                elif kind == "outcome":
                    rendered_blocks.append(_render_outcome_callout(block))
            minutes_html = "\n".join(rendered_blocks)
        else:
            minutes_html = '<p class="meta">No transcript events.</p>'

    summary_html = (
        _render_paragraphs(summary_block) or '<p class="meta">No summary.</p>'
    )
    key_points_html = (
        _render_bullets(key_points_block) or '<p class="meta">No key points.</p>'
    )
    tasks_html = _render_tasks(sidebar_items)

    generated_at = ""
    if start_iso:
        generated_at = (
            f"Source: <code>{html.escape(session_dir.name)}/summary.md</code>"
        )

    # Build the CSS block and JS payload for this render mode.
    css_block = _CSS + ("\n" + _CSS_PRINT if print_mode else "")
    # In print mode, omit all interactive JS so the document is inert.
    js_block = "" if print_mode else f"<script>{_REPORT_JS}</script>"

    # In print mode, the tasks sidebar is placed after key points (before the
    # minute timeline) so it reads naturally in a single-column flow. The Tasks
    # section already carries its own heading, so it sits logically there.
    # In normal mode the grid layout controls placement, so the order in the
    # HTML source doesn't matter for screen rendering.
    if print_mode:
        tasks_section = f"""
<div class="tasks-frame">
  <section class="tasks">
    <h2>Tasks &amp; TODOs</h2>
    {tasks_html}
  </section>
</div>"""
        grid_tasks_section = ""
    else:
        tasks_section = ""
        grid_tasks_section = f"""
<div class="tasks-frame">
  <section class="tasks">
    <h2>Tasks &amp; TODOs</h2>
    {tasks_html}
  </section>
</div>"""

    # Timeline area. Print mode: compact "Flagged moments" digest section
    # (omitted cleanly when the session has no TASK callouts/flags) plus the
    # "Outcomes from this call" block. Normal mode: full minute-by-minute
    # timeline with the Expand-all toggle.
    if print_mode:
        timeline_parts: list[str] = []
        if flagged_html:
            timeline_parts.append(
                '<section class="minutes flagged">\n'
                "  <h2>Flagged moments</h2>\n"
                f"  {flagged_html}\n"
                "</section>"
            )
        if outcomes_html:
            timeline_parts.append(
                f'<section class="minutes outcomes">\n  {outcomes_html}\n</section>'
            )
        timeline_section = "\n".join(timeline_parts)
    else:
        minutes_header = (
            '<div class="section-head">'
            "<h2>Minute by minute</h2>"
            '<button type="button" class="toggle-all" data-toggle-minutes>Expand all</button>'
            "</div>"
        )
        timeline_section = (
            '<section class="minutes">\n'
            f"  {minutes_header}\n"
            f"  {minutes_html}\n"
            "</section>"
        )

    # Header participants hint: omit "click to filter" in print mode.
    if print_mode:
        participants_heading = "<h3>Participants</h3>"
    else:
        participants_heading = (
            '<h3>Participants <span class="filter-hint">'
            "— click to filter the transcript</span></h3>"
        )

    document = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(subject)} — Scarecrow session report</title>
<style>{css_block}</style>
</head>
<body>
<main class="page">

<header class="session-header">
  <h1>{html.escape(subject)}</h1>
  <p class="meta">{html.escape(start_display)}{f" — {html.escape(end_display)}" if end_display else ""} · {html.escape(_format_duration_long(elapsed))}</p>
  {participants_heading}
  <div class="chips">{chips}{"" if print_mode else '<button type="button" class="chip chip-clear" data-clear>Clear</button>'}</div>
</header>

<section class="summary">
  <h2>Summary of events</h2>
  {summary_html}
  <h3>Key points</h3>
  {key_points_html}
</section>
{tasks_section}
{timeline_section}
{grid_tasks_section}
<section class="data">
  <h2>Data</h2>
  <dl class="stats">
    {stats_html}
  </dl>
</section>

<footer>
  Generated by Scarecrow. {generated_at}
</footer>

</main>
{js_block}
</body>
</html>
"""

    out_path = session_dir / output_name
    out_path.write_text(document, encoding="utf-8")
    log.info("HTML report written to %s", out_path)
    return out_path
