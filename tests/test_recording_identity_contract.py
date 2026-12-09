"""Recording identity rules distinguish strict creation names from readers."""

from __future__ import annotations

import pytest

from scarecrow.automatic_report_index import (
    _ENTRY_PATTERN,
    _entry_name,
    pending_report_index_directory,
    register_pending_automatic_report,
)
from scarecrow.enrichment.validation import validate_identifier
from scarecrow.native_runtime.automatic_reports import _automatic_report_intent_id
from scarecrow.recording_document import validate_address_format
from scarecrow.recording_identity import (
    automatic_report_intent_id,
    is_capture_dir_name,
    is_recording_id,
    recording_id_from_intent_id,
)
from scarecrow.session import Session
from scarecrow.session.rename_handoff import AddressBook
from scarecrow.summarizer.requests import safe_id


def _session_shapes(tmp_path):
    shapes = []
    sessions = []
    names = [
        "2026-01-01_00-00-00",
        f"2026-01-01_00-00-01_{'a' * 60}",
        "2026-01-01_00-00-02_meeting-2",
        "2026-01-01_00-00-03_meeting-99",
    ]
    for name in names:
        session = Session(base_dir=tmp_path, name=name)
        sessions.append(session)
        shapes.append(session.session_dir.name)

    renamed = Session(base_dir=tmp_path, name="2026-01-01_00-00-04")
    sessions.append(renamed)
    renamed.rename("First rename")
    renamed.rename("Second rename")
    shapes.append(renamed.session_dir.name)
    return shapes, sessions


def test_recording_identity_contract_accepts_created_session_shapes(tmp_path):
    shapes, sessions = _session_shapes(tmp_path)
    book = AddressBook(tmp_path)
    try:
        for recording_id in shapes:
            assert is_capture_dir_name(recording_id)
            assert is_recording_id(recording_id)
            assert safe_id(recording_id) == recording_id
            assert validate_identifier(recording_id, "recording ID") == recording_id
            assert validate_address_format(recording_id) == recording_id

            entry_name = _entry_name(recording_id)
            assert _ENTRY_PATTERN.fullmatch(entry_name)
            register_pending_automatic_report(tmp_path, recording_id, "meeting-report")
            assert (pending_report_index_directory(tmp_path) / entry_name).is_file()
            intent_id = automatic_report_intent_id(recording_id)
            assert intent_id == _automatic_report_intent_id(recording_id)
            assert recording_id_from_intent_id(intent_id) == recording_id

            book.register(recording_id, recording_id)
            assert book.current_address(recording_id) == recording_id
    finally:
        for session in sessions:
            session.finalize()
            session.release_active_marker()


@pytest.mark.parametrize(
    "recording_id",
    ["2026-01-01_00-00-00_Mixed", "Standup"],
)
def test_recording_identity_readers_keep_legacy_shapes(recording_id):
    assert is_recording_id(recording_id)
    assert not is_capture_dir_name(recording_id)
    assert safe_id(recording_id) == recording_id
    assert validate_identifier(recording_id, "recording ID") == recording_id
    assert validate_address_format(recording_id) == recording_id
    assert _ENTRY_PATTERN.fullmatch(_entry_name(recording_id))
    intent_id = automatic_report_intent_id(recording_id)
    assert recording_id_from_intent_id(intent_id) == recording_id


def test_recording_identity_rejects_ids_outside_reader_alphabet():
    for value in ("", "contains space", "../traversal", "unicode-ë"):
        assert not is_recording_id(value)
    with pytest.raises(ValueError, match="invalid_recording_id"):
        automatic_report_intent_id("contains space")
