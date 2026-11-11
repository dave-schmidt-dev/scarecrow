"""Post-stop exact archive membership; no inference or live activation authority."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .recording_document import RecordingDocumentError, _read_file_safe
from .recording_document_projection import scope_key
from .session.archive_spans import (
    ArchiveSpanError,
    canonical_asset_id,
    load_archive_spans,
    resolve_archive_asset,
)
from .session.archive_turn_spans import iter_archive_turn_spans
from .session_layout import SPEAKER_OPS, resolve_relative
from .source_sample_clock import ClockEnvelope, canonical_digest


def archive_recording_id(session, recording_id):
    """Resolve only the existing durable rename identity, never a registry claim."""
    if recording_id != session.name:
        return recording_id
    from .session.rename_handoff import AddressBook

    resolved = AddressBook(session.parent).resolve(session.name)
    return resolved.recording_id if resolved.status == "current" else recording_id


def _partition(row, entry, registry, session, resolved_assets):
    """Partition unknown spans; an entire turn must prove one contiguous context."""
    assets = {asset["audio_asset_id"]: asset for asset in registry["assets"]}
    partitions, current, reasons = [], None, []
    for raw in row["span_map"]["spans"]:
        span = ClockEnvelope.from_dict(raw, resource_incarnation="poststop-reader")
        ctx = span.context
        reason = None
        stem = canonical_asset_id(ctx.audio_asset_id)
        asset = assets.get(stem)
        wire = ctx.wire_identity()
        wire["audio_asset_id"] = stem
        start, count = span.archive_sample_start, span.sample_count
        if ctx.routing_revision is not None or ctx.aec_revision is not None:
            reason = "filtered_or_aec_archive_unqualified"
        elif (
            ctx.source != entry.source or asset is None or wire not in asset["contexts"]
        ):
            reason = "archive_context_mismatch"
        elif (
            span.availability != "available"
            or span.evidence_kind != "archive_write_ack"
        ):
            reason = "partial_or_unknown_source_clock"
        elif (
            start is None
            or count is None
            or not 0 <= start < start + count <= asset["written_frames"]
        ):
            reason = "archive_extent_unavailable"
        if reason:
            reasons.append(reason)
            current = None
            continue
        if stem not in resolved_assets:
            resolved_assets[stem] = resolve_archive_asset(session, registry, stem)
        if (
            current is not None
            and current["context"] == wire
            and current["end_frame"] == start
        ):
            current["end_frame"] += count
        else:
            current = {
                "context": wire,
                "start_frame": start,
                "end_frame": start + count,
            }
            partitions.append(current)
    if reasons:
        return partitions, reasons[0]
    if len(partitions) != 1:
        return partitions, "cross_context_or_gapped_turn"
    return partitions, None


def qualified_archive_turns(session_dir, recording_id, entries):
    """Stream C v1 rows, proving both raw-line and original canonical anchors.

    C enforces 256 KiB per row and 128 MiB per recording. Any malformed,
    conflicting, pending or foreign journal invalidates its detached result.
    Complete raw assets and existing archive-write evidence are mandatory.
    """
    from .recording_document_io import source_entry_anchors

    session = Path(session_dir)
    transcript = [entry for entry in entries if entry.entry_type == "transcript"]
    empty = {
        "schema": 1,
        "recording_id": recording_id,
        "qualified": {},
        "unavailable": {
            entry.entry_id: "archive_spans_unavailable" for entry in transcript
        },
    }
    if (session / ".active").exists() or (session / ".active").is_symlink():
        return {**empty, "reason": "recording_not_stopped"}
    if any(
        (session / name).exists()
        for name in ("phone_import.json", "iphone_events.jsonl")
    ):
        return {**empty, "reason": "phone_archive_unsupported"}
    try:
        stable_id = archive_recording_id(session, recording_id)
        registry = load_archive_spans(session, stable_id)
        raw = _read_file_safe(session / "transcript.jsonl")
        anchors = source_entry_anchors(raw)
        by_turn = {f"line-{entry.line_index}": entry for entry in transcript}
        qualified, unavailable, resolved_assets = {}, {}, {}
        journal_hash = hashlib.sha256()
        seen = set()
        for row in iter_archive_turn_spans(session, stable_id):
            journal_hash.update(bytes.fromhex(canonical_digest(row)))
            entry = by_turn.get(row["turn_id"])
            if entry is None:
                raise ArchiveSpanError("foreign journal turn")
            anchor = anchors.get(entry.entry_id)
            if (
                anchor is None
                or anchor["source_digest"] != entry.source_digest
                or anchor["raw_line_digest"] != row["source_digest"]
            ):
                raise ArchiveSpanError("journal source anchor mismatch")
            seen.add(entry.entry_id)
            partitions, reason = _partition(
                row, entry, registry, session, resolved_assets
            )
            if reason:
                unavailable[entry.entry_id] = reason
                continue
            qualified[entry.entry_id] = {
                "turn_id": row["turn_id"],
                "source_digest": entry.source_digest,
                "raw_line_digest": row["source_digest"],
                "span_map_digest": row["span_map"]["digest"],
                "partitions": partitions,
            }
        unavailable.update(
            {
                entry.entry_id: "missing_durable_turn_map"
                for entry in transcript
                if entry.entry_id not in seen
            }
        )
        return {
            "schema": 1,
            "recording_id": stable_id,
            "qualified": qualified,
            "unavailable": unavailable,
            "journal_digest": journal_hash.hexdigest(),
            "registry_digest": canonical_digest(registry),
        }
    except (
        ArchiveSpanError,
        RecordingDocumentError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
    ):
        return {**empty, "reason": "archive_spans_unavailable"}


def _live_identities(session, entries):
    """Use only durable, resolved live identities; placeholders never seed names."""
    from .live_speaker_labels import (
        fold,
        speaker_entries,
        validate_op,
    )
    from .recording_voice_assignments import live_journal_view

    raw = _read_file_safe(SPEAKER_OPS.at(session), max_bytes=2 * 1024 * 1024)
    ops = []
    for line in raw.splitlines():
        if line.strip():
            if len(line) > 16384:
                raise ValueError("speaker journal row capacity")
            ops.append(validate_op(json.loads(line)))
    view = live_journal_view(ops, entries)
    state = fold(ops, speaker_entries(entries))
    names = {}
    for entry_id, (name, _automatic) in view.names.items():
        speaker_id = state.assignments.get(entry_id)
        info = state.speakers.get(speaker_id, {})
        if not any(info.get(key) for key in ("default", "placeholder", "provisional")):
            names[entry_id] = (speaker_id, name)
    return names, hashlib.sha256(raw).hexdigest()


def reconcile_recording(session_dir, recording_id, entries=None):
    """Align only explicitly proven run/segment/source/cluster memberships.

    Legacy diarization sidecars have no source-bound run/context receipt and
    cannot create memberships. Existing producer membership fields may qualify
    only against this turn's exact raw archive context. Derived names retain
    live_detect provenance; this does not infer human approval or voice accuracy.
    """
    from .recording_document_io import parse_source_entries

    session = Path(session_dir)
    if entries is None:
        _, entries = parse_source_entries(_read_file_safe(session / "transcript.jsonl"))
        entries = bind_archive_memberships(session, recording_id, entries)
    spans = qualified_archive_turns(session, recording_id, entries)
    result = {**spans, "mapping": {}, "memberships": {}}
    groups = {}
    for entry in entries:
        proof = spans["qualified"].get(entry.entry_id)
        if proof is None:
            continue
        context = proof["partitions"][0]["context"]
        if not (
            entry.membership_proven
            and entry.run_id
            and entry.cluster_label
            and entry.segment_id == context["segment_id"]
            and entry.source == context["source"]
        ):
            result["unavailable"][entry.entry_id] = "cluster_membership_unbound"
            continue
        key = scope_key(
            entry.run_id, entry.segment_id, entry.source, entry.cluster_label
        )
        groups.setdefault(key, []).append(entry)
        result["memberships"][entry.entry_id] = key
    try:
        names, result["speaker_journal_digest"] = _live_identities(session, entries)
    except (OSError, ValueError, TypeError, KeyError, RecordingDocumentError):
        names = {}
    for key, members in groups.items():
        identities = {
            names[entry.entry_id] for entry in members if entry.entry_id in names
        }
        if len(identities) != 1:
            for entry in members:
                result["unavailable"][entry.entry_id] = "live_identity_unresolved"
            continue
        speaker_id, name = identities.pop()
        entry = members[0]
        result["mapping"][key] = {
            "name": name,
            "provenance": "live_detect",
            "remember": False,
            "run_id": entry.run_id,
            "segment_id": entry.segment_id,
            "source": entry.source,
            "cluster_label": entry.cluster_label,
            "live_speaker_id": speaker_id,
            "membership_digest": canonical_digest(
                [spans["qualified"][member.entry_id] for member in members]
            ),
        }
    result["digest"] = canonical_digest(result)
    return result


def _input_digest(path):
    """Bound and pin the actual raw input descriptor; never hash a derivative."""
    import os
    import stat
    import time

    from .recording_document_io import _identity

    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > 16 * 1024**3:
            raise ArchiveSpanError("archive input is not bounded regular audio")
        digest, total, deadline = hashlib.sha256(), 0, time.monotonic() + 15
        while chunk := os.read(fd, 1024 * 1024):
            total += len(chunk)
            if total > 16 * 1024**3 or time.monotonic() > deadline:
                raise ArchiveSpanError("archive input hashing bound exceeded")
            digest.update(chunk)
        if _identity(before) != _identity(os.fstat(fd)) or _identity(
            before
        ) != _identity(path.lstat()):
            raise ArchiveSpanError("archive input changed during read")
        return digest.hexdigest(), list(_identity(before))
    finally:
        os.close(fd)


def freeze_archive_input(session_dir, audio_path, invocation_id, source, segment_id):
    """Bind the actual diarizer input to complete raw C contexts before inference."""
    import uuid

    session, actual = Path(session_dir), Path(audio_path)
    if str(uuid.UUID(invocation_id)) != invocation_id:
        raise ArchiveSpanError("invalid diarization invocation identity")
    recording_id = archive_recording_id(session, session.name)
    registry = load_archive_spans(session, recording_id)
    assets = [
        asset
        for asset in registry["assets"]
        if asset["source"] == source and asset["segment_id"] == str(segment_id)
    ]
    if len(assets) != 1 or any(
        context["routing_revision"] is not None or context["aec_revision"] is not None
        for context in assets[0]["contexts"]
    ):
        raise ArchiveSpanError("raw archive context is ambiguous or unqualified")
    asset = assets[0]
    resolved = resolve_archive_asset(session, registry, asset["audio_asset_id"])
    if actual.is_symlink() or actual != resolved:
        raise ArchiveSpanError("diarizer input is not the validated raw asset")
    digest, descriptor = _input_digest(actual)
    return {
        "version": 1,
        "invocation_id": invocation_id,
        "recording_id": recording_id,
        "asset": asset,
        "registry_digest": canonical_digest(registry),
        "input_sha256": digest,
        "input_descriptor": descriptor,
    }


def _frame_intervals(binding, segments):
    from fractions import Fraction

    from .source_sample_clock import identity

    if not isinstance(segments, list) or len(segments) > 8192:
        raise ArchiveSpanError("archive cluster interval capacity")
    rate, extent = binding["asset"]["sample_rate"], binding["asset"]["written_frames"]
    result = []
    for item in segments:
        if any(type(item.get(key)) not in (int, float) for key in ("start", "end")):
            raise ArchiveSpanError("invalid archive cluster boundary")
        start, end = (
            Fraction(str(item["start"])) * rate,
            Fraction(str(item["end"])) * rate,
        )
        if (
            start.denominator != 1
            or end.denominator != 1
            or not 0 <= start < end <= extent
        ):
            raise ArchiveSpanError(
                "cluster intervals do not reach exact archive frames"
            )
        cluster = identity(item["speaker"], "cluster_label")
        result.append(
            {"start_frame": int(start), "end_frame": int(end), "cluster_label": cluster}
        )
    return result


def finish_archive_input(session_dir, audio_path, prepared_audio, binding, segments):
    """Revalidate raw identity and the frame-preserving mono transform before commit."""
    import soundfile as sf

    asset = binding["asset"]
    current = freeze_archive_input(
        session_dir,
        audio_path,
        binding["invocation_id"],
        asset["source"],
        asset["segment_id"],
    )
    if current != binding:
        raise ArchiveSpanError("diarization input or registry changed")
    prepared = Path(prepared_audio)
    if prepared.is_symlink() or not prepared.is_file():
        raise ArchiveSpanError("prepared diarizer input unavailable")
    info = sf.info(prepared)
    if (
        info.frames != asset["written_frames"]
        or info.samplerate != asset["sample_rate"]
    ):
        raise ArchiveSpanError("diarizer transform has no exact frame-axis identity")
    receipt = {
        "version": 1,
        "binding": binding,
        "intervals": _frame_intervals(binding, segments),
    }
    receipt["digest"] = canonical_digest(receipt)
    if len(json.dumps(receipt).encode()) > 256 * 1024:
        raise ArchiveSpanError("archive cluster receipt capacity")
    return receipt


def _run_receipts(session, spans):
    """Validate producer receipts against actual current input and registry bytes."""
    receipts = {}
    for proof in spans["qualified"].values():
        ctx = proof["partitions"][0]["context"]
        key = (ctx["source"], ctx["segment_id"])
        if key in receipts:
            continue
        # Segment ids are strings here, so the name is built as text.
        suffix = "" if key[1] == "1" else "_seg" + key[1]
        prefix = "diarization_"  # layout-ok: text: family prefix for a string id
        path = resolve_relative(session, prefix + key[0] + suffix + ".json")
        try:
            data = json.loads(_read_file_safe(path))
            receipt = data["archive_reconciliation"]
            if (
                set(receipt) != {"version", "binding", "intervals", "digest"}
                or type(receipt["version"]) is not int
                or receipt["version"] != 1
                or receipt["digest"]
                != canonical_digest({k: v for k, v in receipt.items() if k != "digest"})
            ):
                raise ArchiveSpanError("invalid archive cluster receipt")
            binding = receipt["binding"]
            asset = binding["asset"]
            registry = load_archive_spans(session, spans["recording_id"])
            actual = resolve_archive_asset(session, registry, asset["audio_asset_id"])
            current = freeze_archive_input(
                session, actual, binding["invocation_id"], *key
            )
            if current != binding and actual.suffix == ".flac":
                from .session import audio_compaction  # lazy: import cycle

                # A verified FLAC stands only for its recorded original.
                original = audio_compaction.original_input(
                    session, asset["audio_asset_id"], current["input_sha256"]
                )
                if original is not None:
                    current["input_sha256"], current["input_descriptor"] = original
            if (
                current != binding
                or data.get("run_id") != binding["invocation_id"]
                or ctx not in asset["contexts"]
                or data["channel"] != key[0]
                or str(data["segment"]) != key[1]
                or receipt["intervals"] != _frame_intervals(binding, data["segments"])
            ):
                raise ArchiveSpanError("archive cluster input/context changed")
            receipts[key] = receipt
        except (
            ArchiveSpanError,
            RecordingDocumentError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
        ):
            receipts[key] = None
    return receipts


def bind_archive_memberships(session_dir, recording_id, entries):
    """Derive new invocation membership without changing proven capture scopes."""
    from dataclasses import replace

    session = Path(session_dir)
    spans = qualified_archive_turns(session, recording_id, entries)
    receipts = _run_receipts(session, spans)
    result = []
    for entry in entries:
        proof = spans["qualified"].get(entry.entry_id)
        if proof is None or (entry.run_id and entry.membership_proven):
            result.append(entry)
            continue
        part = proof["partitions"][0]
        ctx = part["context"]
        receipt = receipts.get((ctx["source"], ctx["segment_id"]))
        hits = (
            []
            if receipt is None
            else [
                value
                for value in receipt["intervals"]
                if value["start_frame"] < part["end_frame"]
                and value["end_frame"] > part["start_frame"]
            ]
        )
        labels = {hit["cluster_label"] for hit in hits}
        cursor = part["start_frame"]
        for hit in sorted(hits, key=lambda item: item["start_frame"]):
            if hit["start_frame"] > cursor:
                break
            cursor = max(cursor, hit["end_frame"])
        if len(labels) == 1 and cursor >= part["end_frame"]:
            entry = replace(
                entry,
                run_id=receipt["binding"]["invocation_id"],
                segment_id=ctx["segment_id"],
                cluster_label=labels.pop(),
                membership_proven=True,
            )
        result.append(entry)
    return result
