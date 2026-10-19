"""Post-stop output contract: no truncated completion, required sections present.

The live path already rejects ``finish_reason == "length"`` replies
(``live_summary_requests.diagnose_output``). Post-stop generation used to
publish whatever text came back, so a reply cut off at the output budget, or
one missing its Summary or Key Points section, became the selected summary.
"""

from __future__ import annotations

import re

from .footer import log

# A reply without its Summary section is unusable. Key Points is expected but
# only warned about, so a reply missing bullets still beats no summary at all;
# Action Items is optional (the prompt says to omit it when there are none).
REQUIRED_SECTIONS = ("Summary",)
EXPECTED_SECTIONS = ("Summary", "Key Points")
OUTPUT_FAILURE_CODES = frozenset(
    {"truncated_output", "missing_sections", "empty_generation"}
)
_HEADING = re.compile(r"^##[ \t]+(.+?)[ \t]*:?[ \t]*$", re.MULTILINE)


def section_headings(text: str) -> set[str]:
    """Return the case-folded ``## `` headings in *text*."""
    return {match.group(1).casefold() for match in _HEADING.finditer(text)}


def missing_sections(
    text: str, names: tuple[str, ...] = REQUIRED_SECTIONS
) -> list[str]:
    """Return the section *names* absent from *text* (case-insensitive)."""
    present = section_headings(text)
    return [name for name in names if name.casefold() not in present]


def last_call_truncated(records: list[dict]) -> bool:
    """Whether the newest completed call since the last owner request hit its cap.

    Only GGUF calls journal ``call_completed``. Service backends raise
    ``ServiceError("truncated_output")`` themselves (Ollama ``done_reason``,
    LM Studio's output budget); other owners are never treated as truncated.
    """
    tail = records
    for index in range(len(records) - 1, -1, -1):
        if records[index].get("kind") == "owner_request":
            tail = records[index + 1 :]
            break
    completed = [r for r in tail if r.get("kind") == "call_completed"]
    return bool(completed) and completed[-1].get("finish_reason") == "length"


def check_phase_output(records: list[dict]) -> None:
    """Raise ``ValueError("truncated_output")`` when the phase's reply was cut off."""
    if last_call_truncated(records):
        raise ValueError("truncated_output")


def check_summary_sections(text: str) -> None:
    """Raise ``ValueError("missing_sections")`` when a required section is absent.

    Missing expected sections are logged by name only (never content).
    """
    if missing_sections(text):
        raise ValueError("missing_sections")
    absent = missing_sections(text, EXPECTED_SECTIONS)
    if absent:
        log.warning("Summary output lacks expected sections: %s", ", ".join(absent))
