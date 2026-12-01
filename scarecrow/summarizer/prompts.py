"""
Prompt construction: system/synthesis templates, permanent context, prompt scaling,
targeted-edit prompts.
"""

from __future__ import annotations

from pathlib import Path

from scarecrow.annotations import project_annotations
from scarecrow.meeting_types import summary_policy
from scarecrow.task_review import load_task_review

from .events import _IGNORED_EVENT_TYPES
from .templates import render_template

_SYSTEM_PROMPT_TEMPLATE = (
    "Summarize the transcript below. Use ONLY information explicitly stated "
    "in the transcript. Fix obvious speech-to-text typos for names and terms.\n\n"
    "Output ONLY the structured summary below — no preamble, no reasoning, "
    "no thinking. Start directly with ## Summary.\n\n"
    "Use this exact output structure:\n\n"
    "## Summary\n"
    "{summary_guidance}\n\n"
    "## Key Points\n"
    "- Bulleted list of important points, decisions, and highlights.\n"
    "- Synthesize related ideas into single bullets.\n"
    "- {key_points_guidance}\n\n"
    "## Action Items\n"
    "- [ ] Each action item as a Markdown checkbox.\n"
    "Prefix an item with its owner in parentheses, `- [ ] (Name) task`, when the "
    "transcript attributes it to a named speaker or someone explicitly takes it "
    "on; leave the prefix off when no owner is stated.\n"
    "Include every [TASK] entry (copy its text verbatim, but never output the "
    "literal [TASK] tag), plus any commitments or follow-ups "
    'from the conversation (e.g. "I\'ll send that over", "we need to update '
    'the docs"). Always capture a scheduled follow-up meeting or call as an '
    "action item, including the stated day, time and time zone. "
    "Omit this section if there are none.\n\n"
    "Tag handling:\n"
    "- [NOTE]: User observations. Weave into Summary or Key Points naturally.\n"
    "- [TASK]: Copy its text verbatim into Action Items without the [TASK] tag.\n"
    "- [TASK] (moment flagged): Strong signal — promote the surrounding transcript "
    "content into a structured task in Action Items even without an explicit verb.\n"
    "- [CONTEXT]: Spelling hints and background. Use to fix names and terms "
    "only. Never surface as standalone content.\n"
    "- [CONTEXT] (moment flagged): The surrounding transcript content is background "
    "context; use it to inform the Summary but not as a standalone point.\n\n"
    "Output ONLY the three sections above. Do not add any other sections."
)


def _append_meeting_policy(system_prompt: str, meeting_type: str) -> str:
    """Add recording-bound priorities, preserving the General prompt bytewise."""
    policy = summary_policy(meeting_type)
    return (
        system_prompt + "\n\nMeeting type summary priorities:\n" + policy
        if policy
        else system_prompt
    )


_PERMANENT_CONTEXT_FILENAME = "permanent-context.md"


def _permanent_context_path() -> Path:
    """Return the on-disk path for the user's permanent summarizer context.

    Located at ``prompts/permanent-context.md`` relative to the repo root.
    The file is gitignored so personal name/role hints stay out of the tree.
    """
    return Path(__file__).resolve().parents[2] / "prompts" / _PERMANENT_CONTEXT_FILENAME


def _load_permanent_context(path: Path | None = None) -> str:
    """Read the permanent context file, returning "" if missing or empty.

    Silent no-op on any read error — the feature is strictly opt-in by
    creating the file. The optional *path* override exists for tests.
    """
    target = path if path is not None else _permanent_context_path()
    try:
        return target.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _permanent_context_block(path: Path | None = None) -> str:
    """Return a system-prompt fragment carrying permanent context, or ""."""
    text = _load_permanent_context(path)
    if not text:
        return ""
    return (
        "\n\nPermanent context (carries across every session — "
        "use to fix names, roles, and spellings; never surface as standalone "
        "content):\n"
        f"{text}"
    )


_SYNTHESIS_PROMPT = (
    "You are given per-segment summaries of a single session. "
    "Synthesize them into ONE cohesive summary that reads as a unified document.\n\n"
    "Output ONLY the structured summary below — no preamble, no reasoning, "
    "no thinking. Start directly with ## Summary.\n\n"
    "Use this exact output structure:\n\n"
    "## Summary\n"
    "Write a flowing narrative covering ALL topics from every segment. "
    "Organize by topic, not by segment. Merge related threads that span "
    "segments into unified paragraphs. Do not reference segment numbers.\n"
    "IMPORTANT: Do not omit any topic, case, project, or discussion point "
    "that appears in the segment summaries. Every detail matters — if a "
    "segment mentions it, the synthesis must include it.\n\n"
    "## Key Points\n"
    "- Bulleted list of important points, decisions, and highlights.\n"
    "- Deduplicate points that appear in multiple segments.\n"
    "- Use **bold labels** for each point.\n"
    "- Include ALL key points from every segment. Do not drop items for brevity.\n\n"
    "## Action Items\n"
    "- [ ] Each action item as a Markdown checkbox.\n"
    "Include all action items from every segment, keeping each owner prefix "
    "`(Name)` and every scheduled follow-up meeting or call with its day, time "
    "and time zone. Deduplicate exact matches but keep distinct items even if "
    "similar.\n"
    "Omit this section if there are none.\n\n"
    "Preserve speaker attribution from per-segment summaries. If the same "
    "person appears with different labels across segments, unify them where "
    "possible.\n\n"
    "Output ONLY the three sections above. Do not add any other sections."
)


def _scale_prompt(transcript_words: int, template: str | None = None) -> str:
    """Return the system prompt with detail guidance scaled to transcript length.

    *template* is an admitted one-pass allowlisted template; ``None`` selects the
    built-in default.
    """
    if transcript_words < 500:
        summary_guidance = (
            "1-2 short paragraphs: what was discussed, decided, or accomplished."
        )
        key_points_guidance = "3-5 bullets."
    elif transcript_words < 3000:
        summary_guidance = (
            "2-3 paragraphs: what was discussed, decided, or accomplished."
        )
        key_points_guidance = "5-8 bullets."
    elif transcript_words < 8000:
        summary_guidance = (
            "3-5 paragraphs covering all major topics discussed. "
            "Give each distinct topic its own paragraph."
        )
        key_points_guidance = "8-12 bullets. Use **bold labels** for each point."
    else:
        summary_guidance = (
            "5-7 paragraphs covering all major topics discussed. "
            "Give each distinct topic or segment its own paragraph. "
            "Do not omit topics for brevity."
        )
        key_points_guidance = (
            "12-18 bullets. Use **bold labels** for each point. "
            "Cover every significant topic."
        )
    return render_template(
        _SYSTEM_PROMPT_TEMPLATE if template is None else template,
        {
            "summary_guidance": summary_guidance,
            "key_points_guidance": key_points_guidance,
        },
    )


def _fmt_duration(seconds: int) -> str:
    """Format a session duration in seconds to a human-readable string."""
    if seconds < 60:
        return f"{seconds}s" if seconds > 0 else "0s"
    h, m = divmod(seconds // 60, 60)
    return f"{h}h {m}m" if h else f"{m} min"


def _build_prompt(
    events: list[dict],
    *,
    frozen_context: str | None = None,
    task_guidance: str = "",
    live_draft: str = "",
    template: str | None = None,
    meeting_type: str = "general",
) -> tuple[str, str, int]:
    """Build a summary prompt from active transcript semantics only."""
    events = project_annotations(events)
    context_items: list[str] = []
    content_parts: list[str] = []
    elapsed_seconds = 0
    has_speaker_labels = False
    has_auto_speakers = False
    speakers: set[str] = set()
    has_unlabeled_speech = False

    for event in events:
        event_type = event.get("type", "")

        if event_type == "session_metrics":
            elapsed_seconds = int(event.get("elapsed", 0))
            continue

        if event_type in _IGNORED_EVENT_TYPES:
            continue

        if event_type == "session_renamed":
            name = event.get("name", "").strip()
            if name:
                context_items.append(f"Session name: {name}")
            continue

        if event_type == "transcript":
            text = event.get("text", "").strip()
            if not text:
                continue
            speaker = event.get("speaker")
            if speaker:
                content_parts.append(f"[{speaker}]: {text}")
                has_speaker_labels = True
                speakers.add(str(speaker))
                has_auto_speakers = has_auto_speakers or bool(event.get("speaker_auto"))
            else:
                content_parts.append(text)
                has_unlabeled_speech = True

        elif event_type == "note":
            tag = event.get("tag", "NOTE").upper()
            if tag == "SPEAKERS":
                continue  # consumed by diarization pipeline
            text = event.get("text", "").strip()
            if tag == "CONTEXT":
                if text:
                    context_items.append(text)
                else:
                    # Zero-content CONTEXT marker: surrounding transcript is background.
                    content_parts.append(
                        "[CONTEXT] (moment flagged"
                        " — surrounding content is background context)"
                    )
            elif tag == "TASK":
                if text:
                    content_parts.append(f"[TASK: {text}]")
                else:
                    # Zero-content TASK marker: derive the task from nearby transcript.
                    content_parts.append(
                        "[TASK] (moment flagged"
                        " — derive the task from the surrounding transcript)"
                    )
            else:
                # NOTE or anything else — skip zero-content ones
                if text:
                    content_parts.append(f"[NOTE: {text}]")

        elif event_type == "divider":
            content_parts.append("")

        elif event_type == "pause":
            content_parts.append("[Recording paused]")

        elif event_type == "resume":
            content_parts.append("[Recording resumed]")

        elif event_type in ("mute", "unmute"):
            source = event.get("source", "mic")
            label = "Mic" if source == "mic" else "Sys audio"
            action = "muted" if event_type == "mute" else "unmuted"
            content_parts.append(f"[{label} {action}]")

    user_content = "\n".join(content_parts)
    # Exclude [Speaker]: prefixes from word count for scaling
    transcript_words = len(_strip_speaker_prefixes(user_content).split())

    system_prompt = _scale_prompt(transcript_words, template)

    if has_speaker_labels and len(speakers) == 1 and not has_unlabeled_speech:
        # Naming the only speaker on every point adds noise, not information.
        system_prompt += (
            "\n\nSpeaker attribution: Every labeled line is the same single "
            "speaker. Name them at most once; do not attribute or prefix each "
            "point with their name."
        )
    elif has_speaker_labels:
        system_prompt += (
            "\n\nSpeaker attribution: The transcript uses speaker labels from "
            "automatic diarization. Attribute statements and commitments to "
            'specific speakers. Write naturally: "Mira proposed X" not '
            '"[Speaker A] proposed X".'
        )
        if has_auto_speakers:
            system_prompt += (
                "\n\nSome speaker names were matched by voice from the speaker "
                "library and are unconfirmed. Use them for attribution unless the "
                "transcript contradicts them."
            )

    system_prompt += (
        _permanent_context_block()
        if frozen_context is None
        else "\n\nPermanent context:\n" + frozen_context
        if frozen_context
        else ""
    )
    system_prompt += _guidance_blocks(task_guidance, live_draft)

    if context_items:
        context_block = "\n\nBackground context provided by the user:\n" + "\n".join(
            f"- {item}" for item in context_items
        )
        system_prompt += context_block

    system_prompt = _append_meeting_policy(system_prompt, meeting_type)

    return system_prompt, user_content, elapsed_seconds


# Reviewed tasks are final. Without this, the base Action Items rules ("include
# every [TASK] plus commitments") and the live-draft instruction ("add action
# items the draft missed") contradict "use EXACTLY the items below".
_TASK_PRECEDENCE = (
    "\n\nAction item precedence: the validated action items in the task "
    "guidance above are final. They override the Action Items instructions "
    "earlier in this prompt and the live notes draft. Do not add, infer or copy "
    "any other action item from the draft or the transcript."
)


def _guidance_blocks(task_guidance: str, live_draft: str) -> str:
    """Return the task-guidance and live-draft prompt blocks, in fixed order.

    Shared by the per-segment and synthesis prompts. With neither input the
    result is empty, so those prompts stay byte-identical (INV-11 draft note).
    """
    text = "\n\nTask guidance:\n" + task_guidance if task_guidance else ""
    text += "\n\n" + live_draft if live_draft else ""
    return text + (_TASK_PRECEDENCE if task_guidance else "")


def _strip_speaker_prefixes(text: str) -> str:
    """Remove [Speaker]: prefixes from text for word counting."""
    import re

    return re.sub(r"\[[^\]]+\]: ", "", text)


def _validated_task_guidance(session_dir: Path) -> str:
    """Return prompt guidance when reviewed tasks exist for this session."""
    review = load_task_review(session_dir)
    if review is None:
        return ""

    tasks = [
        task.get("text", "").strip()
        for task in review.get("tasks", [])
        if task.get("text", "").strip()
    ]
    if not tasks:
        return (
            "\n\nValidated action items:\n"
            "The user completed task review for this session and confirmed that "
            "there are no valid action items. Omit the `## Action Items` section."
        )

    task_lines = "\n".join(f"- [ ] {task}" for task in tasks)
    return (
        "\n\nValidated action items:\n"
        "The user reviewed the task list for this session. Use EXACTLY the "
        "items below in `## Action Items`, preserve wording, and do not add "
        "or infer any other action items.\n\n"
        f"{task_lines}"
    )


def _targeted_edit_prompt(
    current_body: str,
    rounds: list[str],
    *,
    meeting_type: str = "general",
    frozen_context: str | None = None,
) -> tuple[str, str]:
    """Return (system_prompt, user_content) for targeted-edit mode.

    Args:
        current_body: The existing summary text to be edited.
        rounds: User feedback rounds; blank/whitespace-only rounds are skipped.
        meeting_type: Recording meeting type for the summary priorities.
        frozen_context: Admitted permanent context. ``None`` (legacy callers
            only) reads the live file; an admission passes its frozen copy so
            the prompt never mixes a live read with the admitted context.

    Returns:
        A (system_prompt, user_content) tuple suitable for a single-turn edit call.
    """
    # --- System prompt ---
    system = (
        _permanent_context_block()
        if frozen_context is None
        else "\n\nPermanent context:\n" + frozen_context
        if frozen_context
        else ""
    )

    system += (
        "\n\nSummary edit feedback from the user:\n"
        "The user participated in this conversation and is the authoritative\n"
        "source on what was said and what it meant. Apply ALL feedback rounds\n"
        "below. When the user's feedback contradicts the current summary,\n"
        "the user is correct (likely a summarization or recognition error).\n"
        "Later rounds refine earlier rounds but do not replace them — preserve\n"
        "corrections from every round.\n"
    )

    system += (
        "\n\nYou are editing the user's existing summary, not writing a new one. "
        "Preserve the structure, headings, character names, framing, wording, and "
        "length of the current summary in every place the user does NOT explicitly "
        "request a change. Do NOT introduce characters, locations, framings, plot "
        "details, or facts that are not already present in the current summary or "
        "in the user's feedback. Apply only the changes the user describes; leave "
        "everything else exactly as it is. Output ONLY the corrected summary text, "
        "no commentary, no preface, no diff."
    )

    # --- User content ---
    clean = [r.strip() for r in rounds]
    clean = [r for r in clean if r]

    user = f"Current summary:\n{current_body}"
    if clean:
        numbered = "\n\n".join(f"Round {i}:\n{r}" for i, r in enumerate(clean, 1))
        user += f"\n\nUser feedback rounds:\n{numbered}"

    return _append_meeting_policy(system, meeting_type), user
