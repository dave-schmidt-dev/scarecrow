"""The Swift reader validator keeps accepting every legacy recording shape.

Task 1.2 split strict creation names from reader rules: Python readers accept
legacy ids (``tests/test_recording_identity_contract.py``), and the native
library must keep listing and addressing those same folders, so the Swift
session-id validator may not be tightened and the catalog may not drop a
folder for lacking a timestamp prefix.
"""

from __future__ import annotations

from tests.swift_source import ROOT

CORE_TYPES = ROOT / "native" / "ScarecrowMac" / "Models" / "ScarecrowMacCoreTypes.swift"
CATALOG = (
    ROOT / "native" / "ScarecrowMac" / "Services" / "ScarecrowMacRecordingCatalog.swift"
)

# The pinned predicate, exactly as the Swift source spells it (whitespace aside).
_SWIFT_PREDICATE = (
    "!value.isEmpty && value.count <= 128 && value.unicodeScalars.allSatisfy {"
    " ($0.value >= 48 && $0.value <= 57) || ($0.value >= 65 && $0.value <= 90) ||"
    ' ($0.value >= 97 && $0.value <= 122) || $0 == "." || $0 == "_" || $0 == "-"'
    " }"
)

# Legacy reader shapes from tests/test_recording_identity_contract.py: accepted
# by readers even though a new capture directory is never created with them.
LEGACY_READER_SHAPES = (
    "2026-01-01_00-00-00",
    "2026-01-01_00-00-00_Mixed",
    "2026-01-01_00-00-02_meeting-2",
    "2026-01-01_00-00-02_meeting-2-renamed",
    "Standup",
    "a" * 128,
)


def _compact(source: str) -> str:
    return "".join(source.split())


def _validator_source() -> str:
    source = CORE_TYPES.read_text(encoding="utf-8")
    start = source.index("public enum ScarecrowMacSessionIDValidator")
    return source[start:]


def _swift_validator_accepts(value: str) -> bool:
    """The Swift predicate transcribed, so the contract runs on the host."""
    if not value or len(value) > 128:
        return False
    return all(
        48 <= ord(character) <= 57
        or 65 <= ord(character) <= 90
        or 97 <= ord(character) <= 122
        or character in ".-_"
        for character in value
    )


def test_validator_predicate_stays_pinned_in_swift_source() -> None:
    """The validator keeps its length bound and reader alphabet in Swift."""
    assert _compact(_SWIFT_PREDICATE) in _compact(_validator_source())


def test_validator_accepts_every_legacy_reader_shape() -> None:
    """Each shape Python readers accept also passes the Swift validator."""
    from scarecrow.recording_identity import is_recording_id

    for shape in LEGACY_READER_SHAPES:
        assert is_recording_id(shape)
        assert _swift_validator_accepts(shape), shape


def test_validator_alphabet_covers_the_python_reader_alphabet() -> None:
    """Every reader-legal character, and no reader-illegal one, passes."""
    from scarecrow.recording_identity import is_recording_id

    for character in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-":
        assert is_recording_id(character)
        assert _swift_validator_accepts(character)

    for shape in ("", "contains space", "../traversal", "unicode-ë", "a" * 129):
        assert not is_recording_id(shape)
        assert not _swift_validator_accepts(shape)


def test_catalog_keeps_listing_folders_without_a_timestamp_prefix() -> None:
    """A legacy folder stays listed, dated by its creation date."""
    source = CATALOG.read_text(encoding="utf-8")
    local_row = source[source.index("    private func localRow(") :]
    local_row = local_row[: local_row.index("\n    private func ", 10)]

    assert 'guard !name.hasSuffix("_phone") else { return nil }' in local_row
    recorded_at = "let recordedAt = timestamp(from: name) ?? directoryDate(directory)"
    assert recorded_at in local_row
    helper = source[source.index("    private func directoryDate(") :]
    assert "creationDateKey" in helper[: helper.index("    private func timestamp(")]
    # A timestamped folder still parses its own timestamp first.
    timestamp_at = local_row.index("timestamp(from: name)")
    assert timestamp_at < local_row.index("directoryDate(directory)")
