"""Bounded local title proposals; catalog identity is never a model output."""

from __future__ import annotations

import datetime
import json
import unicodedata

SYSTEM = (
    'Return JSON with exactly one key "title": a descriptive three to five word '
    "recording title. Use only the provided public recording content. No dates, "
    "commentary, identifiers or file paths in the title."
)


def title_template(value):
    """Validate the frozen date separately from untrusted model text."""
    if not isinstance(value, dict) or set(value) != {"title_contract", "date"}:
        raise ValueError("invalid_title_template")
    if type(value["title_contract"]) is not int or value["title_contract"] != 1:
        raise ValueError("unsupported_title_contract")
    date = value["date"]
    if (
        not isinstance(date, str)
        or datetime.date.fromisoformat(date).isoformat() != date
    ):
        raise ValueError("invalid_title_date")
    return dict(value)


def title_result(raw, template):
    """Accept exactly one bounded title and append the immutable recording date."""
    template = title_template(template)
    if not isinstance(raw, str) or len(raw.encode()) > 2048:
        raise ValueError("title_output_capacity")
    value = json.loads(raw)
    if not isinstance(value, dict) or set(value) != {"title"}:
        raise ValueError("invalid_title_output")
    title = value["title"]
    if (
        not isinstance(title, str)
        or not 1 <= len(title) <= 120
        or any(
            unicodedata.category(c) in {"Cc", "Cf"} or c in "\u2028\u2029/\\"
            for c in title
        )
        or not 3 <= len(title.split()) <= 5
        or any(not any(c.isalnum() for c in word) for word in title.split())
    ):
        raise ValueError("invalid_title_words")
    title = " ".join(title.split())
    return {
        "schema_version": 1,
        "title": title,
        "date": template["date"],
        "display_title": title + " · " + template["date"],
    }
