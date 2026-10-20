"""One grammar for an Action Items line: checkbox, optional owner, task text.

Summaries write tasks as ``- [ ] (Owner) text`` (see ``summarizer/prompts.py``),
with the owner prefix left off when nobody owns the task. Export, the weekly
report and the Recording detail task rows all read lines through this module,
and the Mac's ``ScarecrowTaskRows`` follows the same rules (``tests/test_task_lines.py``
and ``ScarecrowTaskRowsTests`` check the same cases).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# An owner is a short parenthesised name at the very start of the task text.
# Parentheses later in the text are ordinary text.
OWNER_LIMIT = 80
_OWNER = re.compile(rf"^\(([^()\n]{{1,{OWNER_LIMIT}}})\)(?:\s+(.*))?$", re.S)
# As the snapshot's own ``^- \[[ xX]\]`` test: the space after the box is optional.
_CHECKBOX = re.compile(r"^- \[([ xX])\]\s*(.*)$", re.S)


@dataclass(frozen=True, slots=True)
class TaskLine:
    """One parsed task: ``owner`` is ``""`` when the task has no owner."""

    text: str
    owner: str = ""
    done: bool = False

    @property
    def task(self) -> str:
        """The task as stored in a summary and a tasks payload, owner included."""
        return join_owner(self.owner, self.text)


def split_owner(task: str) -> tuple[str, str]:
    """Split ``(Owner) text`` into ``(owner, text)``; no prefix gives ``("", task)``.

    ``(A)`` alone is an owner with no text yet.
    """
    task = task.strip()
    match = _OWNER.match(task)
    if not match or not match[1].strip():
        return "", task
    return match[1].strip(), (match[2] or "").strip()


def join_owner(owner: str, text: str) -> str:
    """Inverse of :func:`split_owner`: ``(Owner) text``, or ``text`` alone.

    An owner cannot hold parentheses or exceed ``OWNER_LIMIT`` characters, or the
    line would no longer read back as an owner; those are dropped here.
    """
    owner = _one_line(owner.replace("(", " ").replace(")", " "))[:OWNER_LIMIT].strip()
    text = _one_line(text)
    if not owner:
        return text
    return f"({owner}) {text}".rstrip()


def parse_checkbox(line: str) -> TaskLine | None:
    """Parse one ``- [ ]``/``- [x]`` line, or return ``None`` for any other line."""
    match = _CHECKBOX.match(line.strip())
    if not match:
        return None
    owner, text = split_owner(match[2] or "")
    return TaskLine(text=text, owner=owner, done=match[1] in "xX")


def format_checkbox(task: TaskLine) -> str:
    """Render a task as its summary line."""
    return f"- [{'x' if task.done else ' '}] {task.task}".rstrip()


def _one_line(value: str) -> str:
    return " ".join(value.split())
