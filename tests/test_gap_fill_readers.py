"""Readers of ``stt_gap_fills.jsonl``: the export overlay and its fail-closed cases.

Recovered text is shown only by text exports, marked as recovered, in session
clock order. An absent, corrupt, symlinked or stale sidecar must reproduce
today's export bytes exactly, and subtitles never change.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from scarecrow import gap_fills as store
from scarecrow.batch_jobs.dropped_intervals import SIDECAR_NAME as GAPS_NAME
from scarecrow.recording_document_store import RecordingDocumentStore
from tests.test_recording_export_storage import export


def _seed(tmp_path):
    session = tmp_path / "recording"
    session.mkdir()
    lines = [
        {"type": "transcript", "source": "sys", "text": "Before", "elapsed": 1.0},
        {"type": "transcript", "source": "sys", "text": "After", "elapsed": 20.0},
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines)
    )
    (session / GAPS_NAME).write_text(
        json.dumps({"schema": "scarecrow.stt_gaps.v2", "intervals": []})
    )
    return RecordingDocumentStore(tmp_path), session


def _fill(session, text="Recovered words", start_s=8.0, status=store.FILLED):
    return {
        "schema": store.SCHEMA,
        "interval_id": f"gap-{int(start_s * 1000):016d}",
        "gaps_sha256": store.gaps_digest(session),
        "source": "sys",
        "start_s": start_s,
        "duration_s": 3.0,
        "bucket": "timeout_drops",
        "bounds": "audio",
        "status": status,
        "reason": None,
        "text": text if status == store.FILLED else "",
        "ranges": [],
        "audio_seconds": 3.0,
        "truncated_seconds": 0.0,
        "unlocated_seconds": 0.0,
        "provenance": {"kind": "after_stop_stt", "engine": "fake", "model": "fake"},
    }


def _artifact(session, receipt) -> bytes:
    return (session / receipt["relative_path"]).read_bytes()


@pytest.mark.parametrize("format", ["md", "txt"])
def test_text_exports_place_recovered_text_in_clock_order(tmp_path, format):
    documents, session = _seed(tmp_path)
    baseline = _artifact(session, export(documents, format))
    store.write_rows(
        session,
        [_fill(session), _fill(session, start_s=30.0, status=store.FAILED)],
    )
    receipt = export(documents, format)
    text = _artifact(session, receipt).decode()
    assert text != baseline.decode()
    assert receipt["gap_fill_sidecar"] == {
        "state": "present",
        "sha256": hashlib.sha256(
            (session / store.SIDECAR_NAME).read_bytes()
        ).hexdigest(),
    }
    body = text[text.index("Before") :]
    assert body.index("Before") < body.index("Recovered words") < body.index("After")
    assert "[00:00:08.000] [recovered] Recovered words" in body
    assert text.count("[recovered]") == 1  # the failed row adds nothing


def test_json_export_marks_recovered_rows_without_a_speaker(tmp_path):
    documents, session = _seed(tmp_path)
    store.write_rows(session, [_fill(session)])
    public = json.loads(_artifact(session, export(documents, "json")))
    assert [row["text"] for row in public["transcript"]] == [
        "Before",
        "Recovered words",
        "After",
    ]
    recovered = public["transcript"][1]
    assert recovered["recovered"] is True and "speaker" not in recovered
    assert not any(
        row.get("recovered") for i, row in enumerate(public["transcript"]) if i != 1
    )


def test_snapshot_digest_and_projection_share_readable_bytes(tmp_path):
    _, session = _seed(tmp_path)
    rows = [_fill(session)]
    store.write_rows(session, rows)
    raw = (session / store.SIDECAR_NAME).read_bytes()
    snapshot = store.read_gap_fill_snapshot(session)
    assert snapshot.state == store.PRESENT
    assert snapshot.sha256 == hashlib.sha256(raw).hexdigest()
    assert list(snapshot.fills) == rows

    path = session / store.SIDECAR_NAME
    path.write_bytes(b"{malformed}\n")
    malformed = path.read_bytes()
    snapshot = store.read_gap_fill_snapshot(session)
    assert snapshot.state == store.PRESENT
    assert snapshot.sha256 == hashlib.sha256(malformed).hexdigest()
    assert snapshot.fills == ()


def test_malformed_unbounded_integer_binds_digest_without_projection(tmp_path):
    _, session = _seed(tmp_path)
    row = _fill(session)
    row["start_s"] = 10**4000
    path = session / store.SIDECAR_NAME
    path.write_text(json.dumps(row) + "\n")
    raw = path.read_bytes()
    snapshot = store.read_gap_fill_snapshot(session)
    assert snapshot.state == store.PRESENT
    assert snapshot.sha256 == hashlib.sha256(raw).hexdigest()
    assert snapshot.fills == ()


def _corrupt(session):
    with (session / store.SIDECAR_NAME).open("ab") as handle:
        handle.write(b"{not json\n")


def _stale(session):
    (session / GAPS_NAME).write_text(
        json.dumps({"schema": "scarecrow.stt_gaps.v2", "intervals": [], "x": 1})
    )


def _symlinked(session):
    real = session.parent / "elsewhere.jsonl"
    (session / store.SIDECAR_NAME).rename(real)
    (session / store.SIDECAR_NAME).symlink_to(real)


def _unknown_schema(session):
    path = session / store.SIDECAR_NAME
    path.write_text(path.read_text().replace(store.SCHEMA, "scarecrow.other.v9"))


@pytest.mark.parametrize(
    "spoil",
    [
        lambda s: (s / store.SIDECAR_NAME).unlink(),
        _corrupt,
        _stale,
        _symlinked,
        _unknown_schema,
    ],
    ids=["absent", "corrupt", "stale", "symlink", "unknown_schema"],
)
@pytest.mark.parametrize("format", ["md", "txt", "json"])
def test_unusable_sidecar_reproduces_todays_export_bytes(tmp_path, spoil, format):
    documents, session = _seed(tmp_path)
    baseline = export(documents, format)
    baseline_bytes = _artifact(session, baseline)
    store.write_rows(session, [_fill(session)])
    assert export(documents, format)["export_id"] != baseline["export_id"]
    spoil(session)
    assert store.read_gap_fills(session) == []
    again = export(documents, format)
    assert again["sha256"] == baseline["sha256"]
    sidecar = session / store.SIDECAR_NAME
    if sidecar.is_symlink():
        expected = {"state": "unavailable", "sha256": None}
    elif sidecar.exists():
        expected = {
            "state": "present",
            "sha256": hashlib.sha256(sidecar.read_bytes()).hexdigest(),
        }
    else:
        expected = {"state": "absent", "sha256": None}
    assert again["gap_fill_sidecar"] == expected
    assert (again["export_id"] == baseline["export_id"]) == (
        expected["state"] == "absent"
    )
    assert _artifact(session, again) == baseline_bytes


def test_subtitles_ignore_the_sidecar(tmp_path):
    from tests.test_recording_export_subtitles import render, seed

    documents, session = seed(tmp_path)
    before = {f: render(documents, session, f) for f in ("srt", "vtt")}
    (session / GAPS_NAME).write_text(
        json.dumps({"schema": "scarecrow.stt_gaps.v2", "intervals": []})
    )
    store.write_rows(session, [_fill(session, start_s=0.5)])
    assert store.read_gap_fills(session)
    assert {f: render(documents, session, f) for f in ("srt", "vtt")} == before


def test_overlay_never_changes_the_document_snapshot(tmp_path):
    documents, session = _seed(tmp_path)
    doc = documents.load_document("recording")
    snapshot = documents.snapshot_for_job("recording", doc.revision)
    store.write_rows(session, [_fill(session)])
    export(documents, "md")
    after = documents.load_document("recording")
    assert (after.revision, after.source_sha256) == (doc.revision, doc.source_sha256)
    assert documents.snapshot_for_job("recording", doc.revision) == snapshot
