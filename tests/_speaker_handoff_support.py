"""Shared synthetic recording builder for speaker handoff tests."""

from __future__ import annotations

import json
from types import SimpleNamespace

from scarecrow.live_speaker_labels import JOURNAL_FILENAME
from scarecrow.native_runtime.summary_versions import prepare_pipeline_admission
from scarecrow.recording_summary_selection import processing_summary_lease
from scarecrow.summarizer.generation import generate_summary_version
from tests.test_summary_release_currency import _MarkerSession
from tests.test_summary_requests import (
    ExistingOwner,
    FakeCompletion,
    fake_pdf,
    synthetic,
)


def _selected_live_split_recording(
    tmp_path,
    identity_case="library-named",
    *,
    exclude_second_turn=False,
    undo_exclusion=False,
):
    store, session, job = synthetic(tmp_path)
    events = (
        [{"type": "session_start", "mic_speaker_default_identity": "Configured Mic"}]
        if identity_case == "configured-default"
        else []
    ) + [
        {
            "type": "transcript",
            "text": "One  two three four.",
            "source": "mic",
            "elapsed": 1.0,
            "words": [
                [i, i + 0.3, word]
                for i, word in enumerate(["One", "two", "three", "four."])
            ],
        },
        {
            "type": "transcript",
            "text": "The second turn has its own speaker.",
            "source": "sys",
            "elapsed": 2.0,
        },
    ]
    source = "".join(json.dumps(event) + "\n" for event in events).encode()
    (session / "transcript.jsonl").write_bytes(source)
    doc = store.load_document(session.name)
    split_parent, other_turn = [
        entry for entry in doc.entries if entry.entry_type == "transcript"
    ]
    journal_ops = []
    if identity_case != "configured-default":
        detect = {
            "op": "detect",
            "op_id": "split-parent-name",
            "ts": 1.0,
            "entry_id": split_parent.entry_id,
            "speaker_id": "ls:60",
            "confidence": 0.9,
        }
        if identity_case == "library-named":
            detect["name"] = "Library Lee"
        elif identity_case == "human-confirmed":
            detect["name"] = "Initial Library Name"
        elif identity_case == "provisional":
            detect.update(name="Provisional Pat", provisional=True)
        journal_ops.append(detect)
    journal_ops.append(
        {
            "op": "split",
            "op_id": "split-line",
            "ts": 2.0,
            "entry_id": split_parent.entry_id,
            "at_words": [2],
        }
    )
    if identity_case == "human-confirmed":
        journal_ops.append(
            {
                "op": "label",
                "op_id": "human-confirmation",
                "ts": 2.5,
                "speaker_id": "ls:60",
                "name": "Confirmed Lee",
            }
        )
    journal_ops.append(
        {
            "op": "detect",
            "op_id": "second-turn-name",
            "ts": 3.0,
            "entry_id": other_turn.entry_id,
            "speaker_id": "ls:61",
            "name": "Library Other",
            "confidence": 0.9,
        }
    )
    if exclude_second_turn:
        journal_ops.append(
            {
                "op": "exclude",
                "op_id": "delete-second-turn",
                "ts": 4.0,
                "entry_id": other_turn.entry_id,
            }
        )
    if undo_exclusion:
        if not exclude_second_turn:
            raise ValueError("undo requires the synthetic exclusion")
        journal_ops.append(
            {
                "op": "undo",
                "op_id": "undo-delete-second-turn",
                "ts": 5.0,
                "target_op_id": "delete-second-turn",
            }
        )
    journal = "".join(json.dumps(op) + "\n" for op in journal_ops).encode()
    (session / JOURNAL_FILENAME).write_bytes(journal)
    marker = _MarkerSession(session)
    admission = prepare_pipeline_admission(
        store, SimpleNamespace(session_dir=session), job, context_budget=8192
    )
    owner = ExistingOwner(FakeCompletion())
    with processing_summary_lease(SimpleNamespace(session_dir=session)):
        result = generate_summary_version(
            store, admission, owner=owner, select=True, pdf_adapter=fake_pdf
        )
    assert result.selection == "selected"
    return (
        store,
        session,
        marker,
        owner,
        admission,
        source,
        journal,
        split_parent.entry_id,
    )
