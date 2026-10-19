"""
Apply a user's targeted edits to an existing summary: rebuild the edit prompt, run the
backend, and rewrite the summary, footer, HTML report and Obsidian copy.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from pathlib import Path

from scarecrow import summarizer as _summarizer_facade
from scarecrow.annotations import project_annotations
from scarecrow.atomic_io import atomic_write_text
from scarecrow.summarizer.backends import _REASONING_ONLY_PLACEHOLDER, _strip_reasoning
from scarecrow.summarizer.events import (
    _compute_ctx_size,
    _estimate_tokens,
)
from scarecrow.summarizer.footer import (
    _FOOTER_STATS_RE,
    FOOTER_MARKER,
    _parse_footer_stats,
    _split_summary_footer,
    log,
)
from scarecrow.summarizer.prompts import _targeted_edit_prompt

from . import postprocess
from .pipeline import _apply_speaker_labels as _apply_speaker_labels
from .pipeline import _read_events as _read_events
from .pipeline import validate_legacy_output as validate_legacy_output


def apply_targeted_edits(
    session_dir: Path,
    rounds: list[str],
    *,
    obsidian_dir: Path | None = None,
    output_name: str = "summary.md",
    backend: str | None = None,
    progress_callback: Callable[[str], None] | None = None,
    parent_path: Path | None = None,
) -> Path | None:
    """Apply user feedback rounds to the existing *output_name* via the LLM.

    Reads *output_name* (default ``summary.md``), sends the body + numbered
    rounds to the local LLM with a preserve-everything-else prompt, writes
    the corrected body back with a refreshed footer (preserving
    transcript_words + session duration + participants), then re-syncs
    Obsidian and re-renders summary.html.

    Callers must pass the same ``output_name`` that was used to write the
    session's summary (e.g. ``summary_gemma4.md``) — otherwise this reads
    from and writes back to the wrong file.

    Returns the path to *output_name* on success, None on failure (leaves
    the existing file untouched on any error).
    """

    def _progress(msg: str) -> None:
        log.info(msg)
        if progress_callback:
            progress_callback(msg)

    try:
        summary_path = validate_legacy_output(session_dir, output_name)

        # --- Step 1: read summary ---
        if not summary_path.exists():
            log.warning("apply_targeted_edits: no %s in %s", output_name, session_dir)
            return None

        old_summary_text = (parent_path or session_dir / output_name).read_text(
            encoding="utf-8"
        )

        # --- Step 2: split body and footer ---
        body, _old_footer = _split_summary_footer(old_summary_text)

        # --- Step 3: build the prompt ---
        system_prompt, user_content = _targeted_edit_prompt(body, rounds)

        # --- Step 4: estimate tokens + ctx size ---
        input_tokens = _estimate_tokens(system_prompt + user_content)
        ctx_size = _compute_ctx_size(input_tokens)

        # --- Step 5: create backend ---
        try:
            be = _summarizer_facade._create_backend(backend, ctx_size=ctx_size)
        except (ValueError, FileNotFoundError):
            log.warning("apply_targeted_edits: could not create backend", exc_info=True)
            return None

        model_name = be.name

        # --- Step 6: load → generate → close ---
        _progress(f"Loading targeted-edit model ({model_name})…")
        be.load()
        try:
            _progress("Applying targeted edits…")
            t0 = time.monotonic()
            raw_text, total_tokens = be.generate(system_prompt, user_content)
            summarize_seconds = time.monotonic() - t0
        finally:
            be.close()

        # --- Step 7: strip reasoning; bail on empty or placeholder output ---
        revised_body = _strip_reasoning(raw_text)
        if (
            not revised_body
            or revised_body.strip() == _REASONING_ONLY_PLACEHOLDER.strip()
        ):
            log.warning(
                "apply_targeted_edits: LLM returned empty/reasoning-only output"
            )
            return None

        # --- Step 8: recover preserved fields from old footer ---
        old_stats = _parse_footer_stats(old_summary_text)
        transcript_words = old_stats.get("transcript_words", 0)

        # Participants: capture everything between "participants: " and
        # " · session:" or " · " or end-of-footer-body.
        participants_str: str | None = None
        footer_body_m = _FOOTER_STATS_RE.search(old_summary_text)
        if footer_body_m:
            footer_body = footer_body_m.group("body")
            part_m = re.search(
                r"participants:\s*([^·*]+?)(?:\s*·\s*session:|\s*·\s*$|\s*$)",
                footer_body,
            )
            if part_m:
                participants_str = part_m.group(1).strip()

        # Session duration: the human-readable string after "session: ".
        session_duration: str | None = None
        if footer_body_m:
            footer_body = footer_body_m.group("body")
            sess_m = re.search(
                r"session:\s*([^·*\n]+?)(?:\s*·|\s*\*?\s*$)",
                footer_body,
            )
            if sess_m:
                session_duration = sess_m.group(1).strip()

        # --- Step 9: build new footer ---
        summary_words = len(revised_body.split())
        participants_segment = (
            f"participants: {participants_str} · " if participants_str else ""
        )
        session_segment = f"session: {session_duration}" if session_duration else ""
        # Join participants + session cleanly; neither, one, or both may be present.
        trailing: str
        if participants_segment and session_segment:
            trailing = f" · {participants_segment}{session_segment}"
        elif session_segment:
            trailing = f" · {session_segment}"
        elif participants_segment:
            # Drop the trailing " · " separator when session is absent.
            trailing = f" · {participants_segment.removesuffix(' · ')}"
        else:
            trailing = ""

        footer = (
            f"\n\n---\n"
            f"*{FOOTER_MARKER} · "
            f"provenance: unknown legacy · source: original transcript · "
            f"model: {model_name} · "
            f"{transcript_words} words transcribed, "
            f"summarized in {summary_words} words · "
            f"{total_tokens} tokens used · "
            f"{be.footer_info} · "
            f"{summarize_seconds:.1f}s"
            f"{trailing}*\n"
        )

        # --- Step 10: write summary.md ---
        new_summary_text = revised_body + footer
        atomic_write_text(summary_path, new_summary_text)

        # --- Step 11: re-sync Obsidian + re-render HTML ---
        transcript_path = session_dir / "transcript.jsonl"
        events: list[dict] = []
        if transcript_path.exists():
            events = project_annotations(_read_events(transcript_path))
            events = _apply_speaker_labels(events, session_dir, segment=1)

        postprocess._sync_to_obsidian(summary_path, session_dir.name, obsidian_dir)
        postprocess._render_html_report(
            session_dir,
            new_summary_text,
            events,
            stats={
                "model": model_name,
                "backend_info": be.footer_info,
                "transcript_words": transcript_words,
                "summary_words": summary_words,
                "total_tokens": total_tokens,
                "summarize_seconds": summarize_seconds,
                "n_segments": 1,
            },
        )

        # --- Step 12: completion progress ---
        _progress(
            f"Targeted edit complete — {summary_words} words, "
            f"{summarize_seconds:.1f}s ({model_name})"
        )

        # --- Step 14: return path ---
        return summary_path

    except Exception:
        log.exception("apply_targeted_edits failed")
        return None


# Explicit original-source closure; canonical projections are never inferred.
