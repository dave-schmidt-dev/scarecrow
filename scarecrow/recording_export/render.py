"""Deterministic public Markdown, text and JSON from an immutable snapshot."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass

from scarecrow.recording_document import DocumentCapacityError, DocumentValidationError
from scarecrow.recording_document_snapshot import RecordingJobSnapshot

SCHEMA_VERSION = 1
MAX_EXPORT_BYTES = 4 * 1024 * 1024
STALE_WARNING = "selected_summary_stale"


def canonical(value: object) -> bytes:
    """Canonical finite UTF-8 bytes for content and option identities."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def sha256(value: bytes) -> str:
    """Return a complete content digest."""
    return hashlib.sha256(value).hexdigest()


@dataclass(frozen=True, slots=True)
class ExportOptions:
    """Closed export choices; callers send every switch explicitly."""

    format: str
    speakers: bool
    timestamps: bool
    summary: bool
    notes: bool
    tasks: bool
    participants: bool
    references: bool = False

    def __post_init__(self):
        if self.format not in {"md", "txt", "json", "srt", "vtt"} or any(
            type(value) is not bool
            for key, value in asdict(self).items()
            if key != "format"
        ):
            raise DocumentValidationError("invalid export options")

    @classmethod
    def from_dict(cls, value: object) -> ExportOptions:
        """Reject unknown, missing and coercible option fields."""
        if not isinstance(value, dict) or set(value) not in (
            set(cls.__dataclass_fields__),
            set(cls.__dataclass_fields__) - {"references"},
        ):
            raise DocumentValidationError(
                "export options require seven or eight fields"
            )
        try:
            return cls(**value)
        except (TypeError, ValueError) as exc:
            raise DocumentValidationError("invalid export options") from exc

    @property
    def digest(self) -> str:
        """Bind the format and all six inclusion switches."""
        value = asdict(self)
        if not self.uses_references:
            value.pop("references")
        return sha256(canonical(value))

    @property
    def uses_references(self) -> bool:
        """References are explicit and apply only to local document formats."""
        return self.references and self.format in {"md", "txt", "json"}


@dataclass(frozen=True, slots=True)
class RenderedExport:
    """Immutable public artifact and content-bound identity, without disk access."""

    content: bytes
    format: str
    export_id: str
    options_digest: str
    warnings: tuple[str, ...]
    gap_fill_state: str | None = None
    gap_fill_sha256: str | None = None
    references_identity_json: bytes | None = None


def _text(value: object) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise DocumentValidationError("invalid public export text")
    return value


def _time(value: object) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise DocumentValidationError("invalid export elapsed time")
    return float(value)


def _summary(text: str) -> str:
    # Actions have their own independent switch. Generated footer and internal
    # model/export provenance are not public summary content.
    from scarecrow.summarizer.footer import _split_summary_footer

    body, _ = _split_summary_footer(text)
    return re.sub(r"(?ms)^## Action Items\n.*?(?=^## |\Z)", "", body).strip()


def _with_gap_fills(entries: list[dict], gap_fills: list[dict]) -> list[dict]:
    """Merge recovered windows into the transcript at their window start.

    Each fill goes before the first entry that starts later; entries keep their
    order. Fills carry no speaker and are marked ``gap_fill`` for the renderer.
    """
    merged, pending = [], list(gap_fills)  # already sorted by start_s
    for entry in entries:
        started = entry.get("elapsed", 0.0)
        while (
            pending
            and type(started) in (int, float)
            and started > pending[0]["start_s"]
        ):
            merged.append(_fill_entry(pending.pop(0)))
        merged.append(entry)
    return merged + [_fill_entry(fill) for fill in pending]


def _fill_entry(fill: dict) -> dict:
    return {"text": fill["text"], "elapsed": fill["start_s"], "gap_fill": True}


def public_projection(
    snapshot: dict, options: ExportOptions, gap_fills: list[dict] | None = None
) -> dict:
    """Select public fields, never copy internal entries, drafts or old text.

    ``gap_fills`` are text recovered after Stop for windows live transcription
    dropped (``gap_fills.read_gap_fills``); without them the output is unchanged.
    """
    if snapshot.get("archive_export_unavailable"):
        raise DocumentValidationError("canonical export projection unavailable")
    transcript = []
    entries = snapshot["effective_transcript"]
    if gap_fills:
        entries = _with_gap_fills(entries, gap_fills)
    for entry in entries:
        if (
            entry.get("is_deleted")
            or entry.get("is_hidden")
            or entry.get("split_hidden")
        ):
            continue
        text = _text(entry["text"])
        if not text.strip():
            continue
        row = {"text": text}
        if entry.get("gap_fill"):
            row["recovered"] = True
        if options.speakers and entry.get("speaker"):
            row["speaker"] = _text(entry["speaker"])
        if options.timestamps:
            row["elapsed"] = _time(entry.get("elapsed", 0.0))
            if entry.get("timestamp"):
                row["timestamp"] = _text(entry["timestamp"])
        transcript.append(row)
    result = {"schema_version": SCHEMA_VERSION, "transcript": transcript}
    if options.summary:
        result["summary"] = _summary(_text(snapshot["summary_text"]))
    if options.tasks:
        result["tasks"] = [_text(task) for task in snapshot["tasks"]]
        from scarecrow.recording_effective_snapshot import action_items_done

        # Optional so an export with no checked task keeps its schema-1 bytes
        # and identity; when present it binds done state into ``export_id``.
        done = action_items_done(_text(snapshot["summary_text"]))
        if done and len(result["tasks"]) > max(done):
            result["tasks_done"] = done
    if options.notes:
        notes = []
        for entry in snapshot["annotations"]:
            if (
                entry.get("is_deleted")
                or entry.get("is_hidden")
                or entry.get("context_only")
                or str(entry.get("tag", "")).upper() == "CONTEXT"
            ):
                continue
            row = {
                "text": _text(entry["text"]),
                "tag": _text(entry.get("tag") or "NOTE"),
            }
            if options.timestamps:
                row["elapsed"] = _time(entry.get("elapsed", 0.0))
                if entry.get("timestamp"):
                    row["timestamp"] = _text(entry["timestamp"])
            notes.append(row)
        result["notes"] = notes
    if options.participants:
        result["participants"] = [
            {
                "name": _text(row["name"]),
                "organization": _text(row.get("organization", "")),
                "organizationRole": _text(row.get("organizationRole", "absent")),
            }
            for row in snapshot.get("participant_metadata", {}).get("participants", [])
        ]
    warnings = (
        (STALE_WARNING,)
        if snapshot.get("selected_summary_stale") and (options.summary or options.tasks)
        else ()
    )
    result["warnings"] = list(warnings)
    return result


def _elapsed(seconds: float) -> str:
    milliseconds = round(seconds * 1000)
    hours, remainder = divmod(milliseconds, 3600000)
    minutes, remainder = divmod(remainder, 60000)
    seconds, fraction = divmod(remainder, 1000)
    return f"{hours:02}:{minutes:02}:{seconds:02}.{fraction:03}"


def _escape(text: str) -> str:
    # Public Markdown is data: escaping prevents names/notes from becoming
    # links, embedded images or HTML. The selected summary is authored Markdown.
    return re.sub(r"([\\`*_{}\[\]()<>#+!|~-])", r"\\\1", text)


def _lines(public: dict, *, markdown: bool) -> str:
    output = []
    escape = _escape if markdown else str

    def section(title, values):
        if values:
            output.extend([("## " if markdown else "") + title, "", *values, ""])

    if public["warnings"]:
        output.extend(["Warning: selected summary is out of date.", ""])
    participants = []
    for row in public.get("participants", []):
        details = " · ".join(
            value
            for value in (
                row["organization"],
                row["organizationRole"] if row["organizationRole"] != "absent" else "",
            )
            if value
        )
        participants.append(
            ("- " if markdown else "")
            + escape(row["name"] + (f" ({details})" if details else ""))
        )
    section("Participants", participants)
    section("Summary", [public["summary"]] if public.get("summary") else [])
    done = set(public.get("tasks_done", []))
    section(
        "Tasks",
        [
            (("- [x] " if index in done else "- [ ] ") if markdown else "- ")
            + escape(task)
            for index, task in enumerate(public.get("tasks", []))
        ],
    )
    section(
        "Notes",
        [
            ("- " if markdown else "")
            + (f"[{_elapsed(row['elapsed'])}] " if "elapsed" in row else "")
            + escape(row["tag"] + ": " + row["text"])
            for row in public.get("notes", [])
        ],
    )
    transcript = []
    for row in public["transcript"]:
        prefix = f"[{_elapsed(row['elapsed'])}] " if "elapsed" in row else ""
        prefix += "[recovered] " if row.get("recovered") else ""
        prefix += (escape(row["speaker"]) + ": ") if row.get("speaker") else ""
        transcript.append(prefix + escape(row["text"]))
    section("Transcript", transcript)
    if public.get("references"):
        # A literal JSON block preserves complete owner metadata and prevents
        # catalog text/URLs from becoming Markdown instructions or embedded HTML.
        text = json.dumps(
            public["references"], ensure_ascii=False, sort_keys=True, indent=2
        )
        if markdown:
            fence = "`" * (
                max((len(run) for run in re.findall(r"`+", text)), default=0) + 3
            )
            section("References", [fence + "json", text, fence])
        else:
            section("References", [text])
    return "\n".join(output).rstrip() + "\n"


def render_export(
    snapshot: RecordingJobSnapshot,
    options: ExportOptions,
    *,
    session_dir=None,
    references=None,
    recovered=None,
) -> RenderedExport:
    """Render a snapshot; subtitles additionally qualify trusted raw archive I/O."""
    if not isinstance(snapshot, RecordingJobSnapshot) or not isinstance(
        options, ExportOptions
    ):
        raise DocumentValidationError("immutable snapshot and typed options required")
    value = snapshot.to_dict()
    gap_fill_state = None
    gap_fill_sha256 = None
    if options.format in {"srt", "vtt"}:
        from .subtitles import (
            SubtitleUnavailableError,
            qualify_subtitles,
            render_subtitles,
        )

        if session_dir is None:
            raise SubtitleUnavailableError(
                "subtitle_archive_unavailable", "Trusted recording storage is required."
            )
        public = qualify_subtitles(session_dir, value, speakers=options.speakers)
        public["warnings"] = (
            ["subtitle_transcript_only"]
            if any(
                (options.summary, options.notes, options.tasks, options.participants)
            )
            else []
        )
        content = render_subtitles(public, options.format)
    else:
        from scarecrow.recording_recovered_intervals import (
            read_recording_recovered_intervals,
        )

        if recovered is None:
            recovered = read_recording_recovered_intervals(session_dir)
        gap_fill_state = recovered.sidecar_state
        gap_fill_sha256 = recovered.sidecar_sha256
        public = public_projection(value, options, recovered.export_rows())
        if options.uses_references:
            from scarecrow.enrichment.export_snapshot import ExportReferences

            if not isinstance(references, ExportReferences):
                raise DocumentValidationError("frozen reference evidence required")
            public["references"] = references.rows
            if references.identity["state"] in {"stale", "unavailable"}:
                public["warnings"].append("references_unavailable")
        content = (
            (
                json.dumps(public, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
            ).encode()
            if options.format == "json"
            else _lines(public, markdown=options.format == "md").encode()
        )
    if len(content) > MAX_EXPORT_BYTES:
        raise DocumentCapacityError("export artifact exceeds byte budget")
    identity = {
        "schema_version": SCHEMA_VERSION,
        "recording_id": value["recording_id"],
        "source_sha256": value["source_digest"],
        "input_digest": value["input_digest"],
        "projection_digest": value["projection_digest"],
        "options_digest": options.digest,
        "public_digest": sha256(canonical(public)),
    }
    if gap_fill_state is not None:
        identity["gap_fill_sidecar"] = {
            "state": gap_fill_state,
            "sha256": gap_fill_sha256,
        }
    references_identity = references.identity_json if options.uses_references else None
    if references_identity is not None:
        identity["enrichment"] = json.loads(references_identity)
    return RenderedExport(
        content,
        options.format,
        sha256(canonical(identity)),
        options.digest,
        tuple(public["warnings"]),
        gap_fill_state,
        gap_fill_sha256,
        references_identity,
    )
