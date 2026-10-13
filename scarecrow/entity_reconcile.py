"""Deterministic name-spelling reconciliation for review tasks.

The reviewed summary body, the roster and the owner's notes can spell the same
person, place or project differently from the generated tasks (for example a
speech-recognition variant such as "Aldermoor" against "Alderwood"). This
module rewrites only the task texts, and only to a spelling that is present in
a source. It never calls a model, never edits the summary body and never
invents a spelling.

Glossary sources, in priority order:

1. ``roster``: every word of every participant name (authoritative).
2. ``notes``: name-like words of the Context and Speakers note texts
   (authoritative).
3. ``body``: name-like summary-body words seen at least twice and at least
   twice as often as every near variant in the body. A body word that is a near
   variant of an authoritative spelling is dropped, so the roster and notes win.

A word is name-like when it starts with an uppercase letter, is not all caps,
is not on a Markdown heading line, appears at least once in a source where it
does not start a sentence, and never appears in lowercase in any source or
task. Two spellings are near variants when they share a first letter, both have
at least five letters, are not inflections of one word ("Schedule" and
"Scheduled"), and either differ by one edit (two from eight letters) or share a
stem of at least five letters with the same length.

A task word is rewritten only when it is name-like, does not start a sentence,
is not itself a glossary spelling, and has exactly one closest glossary
spelling. Ties and unknown words stay untouched.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import TypedDict

__all__ = ["Reconciliation", "Substitution", "reconcile_task_names"]

Substitution = TypedDict("Substitution", {"from": str, "to": str, "source": str})
"""One applied spelling change: task spelling, source spelling, source label."""

SOURCE_ROSTER = "roster"
SOURCE_NOTES = "notes"
SOURCE_BODY = "body"

_MIN_LETTERS = 5
_LONG_LETTERS = 8
_MIN_STEM = 5
_MAX_STEM_TAIL = 4
_INFLECTIONS = ("s", "es", "d", "ed", "ing", "er", "ers")
_TITLE_ABBREVIATIONS = frozenset({"dr", "mr", "mrs", "ms", "prof", "st"})

# Letters with internal apostrophes ("O'Neil", "Alderwood's"). Hyphens split
# words so "Alderwood-based" still yields "Alderwood". Digits or underscores
# touching the word reject it ("Q3", "item_2").
_WORD = re.compile(r"(?<!\w)[^\W\d_]+(?:['\u2019][^\W\d_]+)*(?!\w)")
_POSSESSIVE = ("'s", "\u2019s")
_OPENERS = " \t*_`\"'\u201c\u2018([{"
_LINE_LEAD = re.compile(r"\s*(?:[-*+>#]+|\d+[.)])?")
_TRAILING_WORD = re.compile(r"([^\W\d_]+)\.$")


@dataclass(frozen=True, slots=True)
class Reconciliation:
    """Result of :func:`reconcile_task_names`.

    Attributes:
        tasks: Task texts in input order, with reconciled spellings applied.
        substitutions: Distinct ``{from, to, source}`` changes in first-seen
            order. ``source`` is one of ``"roster"``, ``"notes"`` or ``"body"``.
    """

    tasks: list[str] = field(default_factory=list)
    substitutions: list[Substitution] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _Word:
    core: str
    suffix: str
    start: int

    @property
    def form(self) -> str:
        return self.core.casefold()

    @property
    def capitalized(self) -> bool:
        return self.core[0].isupper() and not self.core.isupper()


@dataclass(frozen=True, slots=True)
class _Term:
    spelling: str
    source: str


@dataclass(slots=True)
class _Evidence:
    """Capitalized spellings and position evidence gathered from free text."""

    spellings: dict[str, Counter[str]] = field(default_factory=dict)
    mid_sentence: set[str] = field(default_factory=set)

    def add(self, text: str) -> None:
        for word in _words(text):
            if not word.capitalized or _on_heading(text, word.start):
                continue
            self.spellings.setdefault(word.form, Counter())[word.core] += 1
            if not _starts_sentence(text, word.start):
                self.mid_sentence.add(word.form)

    def count(self, form: str) -> int:
        return sum(self.spellings.get(form, Counter()).values())

    def spelling(self, form: str) -> str:
        return self.spellings[form].most_common(1)[0][0]


def reconcile_task_names(
    tasks: Sequence[str],
    *,
    roster: Iterable[str] = (),
    notes: Iterable[str] = (),
    body: str = "",
) -> Reconciliation:
    """Rewrite name spellings in task texts to spellings found in the sources.

    Args:
        tasks: Task and action-item texts to reconcile. The sequence is not
            modified.
        roster: Participant display names, for example ``["Priya Raman"]``.
            Entries that are not strings are skipped.
        notes: Raw texts of the active Context and Speakers notes. A name that
            only opens a sentence or line here is not used, so parse Speakers
            notes (``scarecrow.diarizer.speakers_note``) and pass those names
            in ``roster`` as well.
        body: Summary body text. Pass it without its ``## Action Items``
            section so task wording does not inflate the variant counts. The
            body is read only and is never rewritten.

    Returns:
        A :class:`Reconciliation` with the rewritten tasks and every distinct
        substitution applied. With no usable source, the tasks come back
        unchanged and the substitution list is empty.
    """
    task_list = [str(task) for task in tasks]
    note_list = [str(note) for note in notes]
    lowercase = _lowercase_forms([*note_list, body, *task_list])
    glossary = _glossary(list(roster), note_list, body, lowercase)
    if not glossary:
        return Reconciliation(tasks=task_list)

    targets: dict[str, _Term | None] = {}
    applied: dict[tuple[str, str], Substitution] = {}

    def rewrite(text: str) -> str:
        def replace(match: re.Match[str]) -> str:
            word = _split(match)
            if (
                not word.capitalized
                or word.form in glossary
                or word.form in lowercase
                or _starts_sentence(text, word.start)
            ):
                return match.group(0)
            if word.form not in targets:
                targets[word.form] = _closest(word.form, glossary)
            term = targets[word.form]
            if term is None:
                return match.group(0)
            applied.setdefault(
                (word.core, term.spelling),
                {"from": word.core, "to": term.spelling, "source": term.source},
            )
            return term.spelling + word.suffix

        return _WORD.sub(replace, text)

    rewritten = [rewrite(task) for task in task_list]
    return Reconciliation(tasks=rewritten, substitutions=list(applied.values()))


def _glossary(
    roster: list[str], notes: list[str], body: str, lowercase: set[str]
) -> dict[str, _Term]:
    """Build the form-to-spelling glossary in roster, notes, body priority."""
    glossary: dict[str, _Term] = {}
    for name in roster:
        if not isinstance(name, str):
            continue
        for word in _words(name):
            glossary.setdefault(word.form, _Term(word.core, SOURCE_ROSTER))

    note_evidence = _Evidence()
    body_evidence = _Evidence()
    for note in notes:
        note_evidence.add(note)
    body_evidence.add(body)
    mid_sentence = note_evidence.mid_sentence | body_evidence.mid_sentence

    def qualifies(form: str) -> bool:
        return form in mid_sentence and form not in lowercase

    for form in note_evidence.spellings:
        if qualifies(form):
            glossary.setdefault(form, _Term(note_evidence.spelling(form), SOURCE_NOTES))

    authoritative = list(glossary)
    counts = {form: body_evidence.count(form) for form in body_evidence.spellings}
    for form, count in counts.items():
        if form in glossary or count < 2 or not qualifies(form):
            continue
        if any(
            count < 2 * other_count
            for other, other_count in counts.items()
            if _near(form, other)
        ):
            continue
        if any(_near(form, known) for known in authoritative):
            continue
        glossary[form] = _Term(body_evidence.spelling(form), SOURCE_BODY)
    return glossary


def _closest(form: str, glossary: dict[str, _Term]) -> _Term | None:
    """Return the single nearest glossary term, or None on no match or a tie."""
    best: list[str] = []
    best_distance = 0
    for known in glossary:
        if not _near(form, known):
            continue
        distance = _edit_distance(form, known)
        if not best or distance < best_distance:
            best, best_distance = [known], distance
        elif distance == best_distance:
            best.append(known)
    return glossary[best[0]] if len(best) == 1 else None


def _near(a: str, b: str) -> bool:
    """Return whether two casefolded forms are near spelling variants."""
    shorter = min(len(a), len(b))
    if a == b or a[0] != b[0] or shorter < _MIN_LETTERS:
        return False
    if _bases(a) & _bases(b):
        return False
    if _shared_stem(a, b):
        return True
    limit = 2 if shorter >= _LONG_LETTERS else 1
    return abs(len(a) - len(b)) <= limit and _edit_distance(a, b) <= limit


def _bases(form: str) -> set[str]:
    """Return the form plus each base left by removing one inflection."""
    bases = {form}
    for ending in _INFLECTIONS:
        if form.endswith(ending) and len(form) - len(ending) >= 3:
            bases.add(form[: -len(ending)])
    return bases


def _shared_stem(a: str, b: str) -> bool:
    """Return whether same-length forms share a long stem and a short tail."""
    if len(a) != len(b):
        return False
    prefix = 0
    for left, right in zip(a, b, strict=True):
        if left != right:
            break
        prefix += 1
    return prefix >= _MIN_STEM and len(a) - prefix <= _MAX_STEM_TAIL


def _edit_distance(a: str, b: str) -> int:
    """Return the optimal-string-alignment distance (adjacent swaps cost 1)."""
    previous2: list[int] = []
    previous = list(range(len(b) + 1))
    for i, left in enumerate(a, start=1):
        current = [i] + [0] * len(b)
        for j, right in enumerate(b, start=1):
            cost = 0 if left == right else 1
            current[j] = min(
                previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost
            )
            if i > 1 and j > 1 and left == b[j - 2] and a[i - 2] == right:
                current[j] = min(current[j], previous2[j - 2] + 1)
        previous2, previous = previous, current
    return previous[-1]


def _lowercase_forms(texts: Iterable[str]) -> set[str]:
    """Return forms seen in all-lowercase spelling anywhere in the texts."""
    return {word.form for text in texts for word in _words(text) if word.core.islower()}


def _words(text: str) -> list[_Word]:
    return [_split(match) for match in _WORD.finditer(text)]


def _split(match: re.Match[str]) -> _Word:
    """Separate a trailing possessive so "Alderwood's" matches "Alderwood"."""
    token = match.group(0)
    if len(token) > 2 and token.casefold().endswith(_POSSESSIVE):
        return _Word(token[:-2], token[-2:], match.start())
    return _Word(token, "", match.start())


def _line_start(text: str, start: int) -> int:
    return text.rfind("\n", 0, start) + 1


def _on_heading(text: str, start: int) -> bool:
    return text[_line_start(text, start) : start].lstrip().startswith("#")


def _starts_sentence(text: str, start: int) -> bool:
    """Return whether the word at ``start`` opens a sentence, line or item."""
    before = text[_line_start(text, start) : start].rstrip(_OPENERS)
    if _LINE_LEAD.fullmatch(before):
        return True
    if before[-1:] not in {".", "!", "?"}:
        return False
    abbreviation = _TRAILING_WORD.search(before)
    return not (
        abbreviation and abbreviation.group(1).casefold() in _TITLE_ABBREVIATIONS
    )
