"""A recording at the source-entry ceiling still publishes, edits and undoes."""

from __future__ import annotations

import json

from scarecrow import recording_document_history as history
from scarecrow import recording_voice_assignments as rva
from scarecrow.live_speaker_labels import JOURNAL_FILENAME
from scarecrow.recording_document import MAX_DOCUMENT_BYTES, MAX_HISTORY_BYTES
from scarecrow.recording_document_store import MAX_SOURCE_ENTRIES
from tests import test_live_speaker_publication as base


def test_ceiling_recording_publishes_edits_and_undoes_within_budgets(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(base, "N_ENTRIES", MAX_SOURCE_ENTRIES)
    # One retained operation forces the publication into the checkpoint at the
    # next edit, the worst case for the document size (checkpoint plus state).
    monkeypatch.setattr(history, "MAX_HISTORY_ENTRIES", 1)
    store, session = base._seed(tmp_path)
    ops = [
        base._op("l", op="label", speaker_id="ls:60", name="Human Hana"),
        base._op(
            "a", op="assign", entry_id="line_0", speaker_id="ls:60", scope="following"
        ),
        base._op(
            "b",
            op="assign",
            entry_id="line_1000",
            speaker_id="ls:60",
            scope="following",
        ),
    ]
    (session / JOURNAL_FILENAME).write_text("".join(json.dumps(o) + "\n" for o in ops))

    assert rva.publish_live_speakers(store, base.SESSION, session_dir=session)
    doc = store.load_document(base.SESSION)
    assert len(doc.entry_voice_overrides) == MAX_SOURCE_ENTRIES
    assert history.history_bytes(doc.history) < MAX_HISTORY_BYTES // 4

    base._human_override(store, "line_1301", "Later Fix", "post-publish")
    assert (session / "recording_document.json").stat().st_size < MAX_DOCUMENT_BYTES
    doc = store.load_document(base.SESSION)
    assert doc.entry_voice_overrides["line_1301"]["name"] == "Later Fix"
    store.undo(
        base.SESSION,
        mutation_id="undo-last",
        expected_revision=doc.revision,
        expected_source_sha256=doc.source_sha256,
    )
    restored = store.load_document(base.SESSION)
    assert restored.entry_voice_overrides["line_1301"]["name"] == "Human Hana"
