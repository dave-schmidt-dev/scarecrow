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

import html  # noqa: F401
import json  # noqa: F401
import logging  # noqa: F401
import re  # noqa: F401
from collections.abc import Iterable  # noqa: F401
from datetime import datetime  # noqa: F401
from pathlib import Path  # noqa: F401

from scarecrow.annotations import project_annotations  # noqa: F401
from scarecrow.summarizer import FOOTER_MARKER  # noqa: F401

from .assets import _CSS as _CSS
from .assets import _CSS_PRINT as _CSS_PRINT
from .assets import _REPORT_JS as _REPORT_JS
from .callouts import _render_outcome_callout as _render_outcome_callout
from .callouts import _render_outcomes_header as _render_outcomes_header
from .callouts import _render_task_callout as _render_task_callout
from .callouts import _render_task_flag_callout as _render_task_flag_callout
from .callouts import _render_tasks as _render_tasks
from .extraction import _bucket_events_by_minute as _bucket_events_by_minute
from .extraction import _build_task_correspondence as _build_task_correspondence
from .extraction import _describe_non_transcript as _describe_non_transcript
from .extraction import _extract_participants as _extract_participants
from .extraction import _extract_session_window as _extract_session_window
from .extraction import _extract_subject as _extract_subject
from .extraction import _format_clock as _format_clock
from .extraction import _format_duration_long as _format_duration_long
from .extraction import _leftover_task_notes as _leftover_task_notes
from .extraction import _normalize as _normalize
from .markdown import _BOLD_RE as _BOLD_RE
from .markdown import _BULLET_RE as _BULLET_RE
from .markdown import _CHECKBOX_RE as _CHECKBOX_RE
from .markdown import _FOOTER_RE as _FOOTER_RE
from .markdown import _HEADING_RE as _HEADING_RE
from .markdown import _INLINE_CODE_RE as _INLINE_CODE_RE
from .markdown import _extract_action_items as _extract_action_items
from .markdown import _render_bullets as _render_bullets
from .markdown import _render_inline as _render_inline
from .markdown import _render_paragraphs as _render_paragraphs
from .markdown import _split_sections as _split_sections
from .report import log as log
from .report import render_session_report as render_session_report
from .timeline import _assemble_timeline_blocks as _assemble_timeline_blocks
from .timeline import _flatten_minute_blocks as _flatten_minute_blocks
from .timeline import _render_minute as _render_minute

__all__ = [
    "_BOLD_RE",
    "_BULLET_RE",
    "_CHECKBOX_RE",
    "_CSS",
    "_CSS_PRINT",
    "_FOOTER_RE",
    "_HEADING_RE",
    "_INLINE_CODE_RE",
    "_REPORT_JS",
    "_assemble_timeline_blocks",
    "_bucket_events_by_minute",
    "_build_task_correspondence",
    "_describe_non_transcript",
    "_extract_action_items",
    "_extract_participants",
    "_extract_session_window",
    "_extract_subject",
    "_flatten_minute_blocks",
    "_format_clock",
    "_format_duration_long",
    "_leftover_task_notes",
    "_normalize",
    "_render_bullets",
    "_render_inline",
    "_render_minute",
    "_render_outcome_callout",
    "_render_outcomes_header",
    "_render_paragraphs",
    "_render_task_callout",
    "_render_task_flag_callout",
    "_render_tasks",
    "_split_sections",
    "log",
    "render_session_report",
]
