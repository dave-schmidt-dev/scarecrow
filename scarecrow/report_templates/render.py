"""Grounded schema prose surrounded by deterministic report metadata."""

from __future__ import annotations

import json
import re
from datetime import datetime

from scarecrow.recording_document_projection import scope_key
from scarecrow.recording_export.render import ExportOptions, _escape, public_projection

from .schema import validate_report_template


def source_rows(snapshot):
    """Public effective source only: no Context notes, drafts, hidden or old text."""
    public = public_projection(
        snapshot, ExportOptions("json", True, True, False, True, False, True)
    )
    allowed_notes = {(row["text"], row["tag"]) for row in public.get("notes", [])}
    rows = []
    for row in [*snapshot["effective_transcript"], *snapshot["annotations"]]:
        if row.get("is_deleted") or row.get("is_hidden") or row.get("split_hidden"):
            continue
        if row["entry_type"] == "transcript":
            allowed = bool(row["text"].strip())
        else:
            allowed = (
                not row.get("context_only")
                and (row["text"], row.get("tag") or "NOTE") in allowed_notes
            )
        if allowed:
            rows.append(
                {
                    "id": row["entry_id"],
                    "text": row["text"],
                    "speaker": row.get("speaker"),
                    "kind": row["entry_type"],
                }
            )
    return rows, public.get("participants", [])


def report_date(snapshot):
    """Use the first valid recorded source timestamp, never filesystem time."""
    for row in snapshot["effective_transcript"]:
        stamp = row.get("timestamp")
        if isinstance(stamp, str):
            try:
                return (
                    datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                    .date()
                    .isoformat()
                )
            except ValueError:
                pass
    return None


_FENCE = re.compile(r"\A\s*```(?:json)?[ \t]*\n(.*?)\n[ \t]*```\s*\Z", re.DOTALL)


def _unfenced(text):
    """Return *text* without one surrounding Markdown code fence (audit C14)."""
    match = _FENCE.match(text)
    return match.group(1) if match else text


def _normal(text):
    return " ".join(text.split()).casefold()


def _supported(text, source):
    """A complete row or sentence preserves negation and numeric qualifiers."""
    return _normal(text) in {
        _normal(source),
        *(_normal(sentence) for sentence in re.split(r"(?<=[.!?])\s+", source.strip())),
    }


def _human_owner(snapshot, ref, owner):
    entry = next(
        (row for row in snapshot["effective_transcript"] if row["entry_id"] == ref),
        None,
    )
    if not entry or entry.get("speaker") != owner:
        return False
    parent_id = entry.get("parent_entry_id", ref)
    parent = next(
        (row for row in snapshot["entries"] if row["entry_id"] == parent_id), None
    )
    if parent is None or (
        parent_id != ref
        and (
            not parent.get("source_digest")
            or entry.get("source_digest") != parent["source_digest"]
        )
    ):
        return False
    if parent.get("speaker") != owner:
        return False
    explicit = snapshot.get("entry_voice_overrides", {}).get(parent_id, {})
    if explicit.get("provenance") == "human":
        return explicit.get("name") == owner
    decision = snapshot.get("effective_mapping", {}).get(
        scope_key(
            parent.get("run_id"),
            parent.get("segment_id"),
            parent.get("source"),
            parent.get("cluster_label") or "",
        ),
        {},
    )
    return bool(
        parent.get("membership_proven")
        and decision.get("provenance") == "human"
        and decision.get("name") == owner
    )


def grounded_sections(snapshot, template, model_text):
    """Keep only source-extractive claims; unknown names/numbers cannot pass.

    A local model chooses and arranges excerpts. Exact normalized containment
    is intentionally conservative: paraphrases without mechanically provable
    support are omitted with a visible warning rather than treated as facts.
    """
    if not isinstance(model_text, str) or len(model_text.encode()) > 262144:
        raise ValueError("report_output_capacity")
    value = json.loads(_unfenced(model_text))
    if (
        not isinstance(value, dict)
        or set(value) != {"sections"}
        or not isinstance(value["sections"], list)
        or len(value["sections"]) > 8
    ):
        raise ValueError("invalid_report_model_schema")
    rows, _ = source_rows(snapshot)
    sources = {row["id"]: row for row in rows}
    allowed = {section["id"] for section in template["sections"]} - {"cadence"}
    result, warnings, references = {key: [] for key in allowed}, set(), set()
    seen = set()
    for section in value["sections"]:
        if (
            not isinstance(section, dict)
            or set(section) != {"id", "claims"}
            or section["id"] not in allowed
            or section["id"] in seen
        ):
            warnings.add("unsupported_section_omitted")
            continue
        seen.add(section["id"])
        claims = section["claims"]
        if not isinstance(claims, list) or len(claims) > 32:
            raise ValueError("report_claim_capacity")
        for claim in claims:
            if not isinstance(claim, dict) or set(claim) != {
                "text",
                "source_refs",
                "owner",
            }:
                warnings.add("unsupported_claim_omitted")
                continue
            text, refs, owner = claim["text"], claim["source_refs"], claim["owner"]
            if (
                not isinstance(text, str)
                or not text.strip()
                or len(text.encode()) > 4096
                or not isinstance(refs, list)
                or not 1 <= len(refs) <= 8
                or any(not isinstance(ref, str) or ref not in sources for ref in refs)
            ):
                warnings.add("unsupported_claim_omitted")
                continue
            supporting = [ref for ref in refs if _supported(text, sources[ref]["text"])]
            if not supporting:
                warnings.add("unsupported_claim_omitted")
                continue
            accepted_owner = None
            if owner is not None:
                if isinstance(owner, str) and any(
                    _human_owner(snapshot, ref, owner) for ref in supporting
                ):
                    accepted_owner = owner
                else:
                    warnings.add("unsupported_owner_omitted")
            result[section["id"]].append(
                {"text": text, "owner": accepted_owner, "source_refs": supporting}
            )
            references.update(supporting)
    return result, sorted(warnings), [ref for ref in sources if ref in references]


def render_report(snapshot, template, model_text, *, goal="", cadence=None):
    """Render one grounded Markdown report and its explicit source references."""
    template = validate_report_template(template)
    sections, warnings, refs = grounded_sections(snapshot, template, model_text)
    _, participants = source_rows(snapshot)
    lines = [
        "# " + _escape(template["label"]),
        "",
        "Date: " + (report_date(snapshot) or "Not recorded"),
        "",
    ]
    if participants:
        lines += [
            "Participants: "
            + "; ".join(
                _escape(
                    " · ".join(
                        v
                        for v in (
                            row["name"],
                            row["organization"],
                            row["organizationRole"]
                            if row["organizationRole"] != "absent"
                            else "",
                        )
                        if v
                    )
                )
                for row in participants
            ),
            "",
        ]
    lines += ["Goal: " + (_escape(goal) if goal else "Not supplied"), ""]
    for section in template["sections"]:
        lines += ["## " + _escape(section["title"]), ""]
        if section["id"] == "cadence":
            lines += [_escape(cadence) if cadence else "Not supplied", ""]
        else:
            items = sections.get(section["id"], [])
            lines += [
                "- "
                + _escape(item["text"])
                + (" (Owner: " + _escape(item["owner"]) + ")" if item["owner"] else "")
                for item in items
            ] or ["No supported items."]
            lines.append("")
    if warnings:
        lines += [
            "Some proposed content was omitted because its source or owner "
            "could not be verified.",
            "",
        ]
    return ("\n".join(lines).rstrip() + "\n").encode(), warnings, refs
