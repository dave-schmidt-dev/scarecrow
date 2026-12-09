"""The Mac Participants rows editor's note syntax, pinned against the Python parser.

The rows editor saves ``mic:"A","B" sys:"C"`` (``ScarecrowParticipantRows.serialize``
in ``native/ScarecrowMac/Models``). These are the exact strings it writes for four
synthetic lists: they must parse to the same names and sides here, drive the live
roster when a saved note is updated, and appear verbatim in the Swift test so the
two copies cannot drift. A colon stays in a name; a ``mic:``/``sys:`` the tokenizer
would split at is written so it cannot be. Synthetic names only.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scarecrow.diarizer import parse_speakers_note
from scarecrow.diarizer.speakers_note import speakers_note_homes
from tests.test_live_speaker_roster_runtime import _Session

SWIFT_TEST = (
    Path(__file__).resolve().parents[1]
    / "native/ScarecrowMacTests/ScarecrowParticipantRowsTests.swift"
)

# (note as the Swift serializer writes it, mic names, sys names)
FIXTURES = [
    (
        'mic:"Ada Quill","Bo Reyes" sys:"Cy Ng"',
        ["Ada Quill", "Bo Reyes"],
        ["Cy Ng"],
    ),
    (
        'sys:"Dee O\'Hara","Eli Park-Vance","Zoë Ångström"',
        [],
        ["Dee O'Hara", "Eli Park-Vance", "Zoë Ångström"],
    ),
    (
        'mic:"Fay Red Lu","Ivy" sys:"Gil Jr.","Hal sys:Ito"',
        ["Fay Red Lu", "Ivy"],
        ["Gil Jr.", "Hal sys:Ito"],
    ),
    (
        'mic:"Research: Alpha" sys:" SYS:Bo","Halm\u0131cIto"',
        ["Research: Alpha"],
        ["SYS:Bo", "Halm\u0131cIto"],
    ),
]


def _homes(mic: list[str], sys_names: list[str]) -> list[tuple[str, str]]:
    return [*((name, "mic") for name in mic), *((name, "sys") for name in sys_names)]


@pytest.mark.parametrize(("note", "mic", "sys_names"), FIXTURES)
def test_serialized_rows_parse_to_the_same_names_and_sides(
    note: str, mic: list[str], sys_names: list[str]
) -> None:
    """Quoted names keep their spaces and apostrophes; an empty side is omitted."""
    info = parse_speakers_note(note)
    assert (info.mic_speakers, info.sys_speakers) == (mic, sys_names)
    assert speakers_note_homes(note) == _homes(mic, sys_names)


@pytest.mark.parametrize(
    ("typed", "quoted_as_typed"),
    [("SYS:Bo", 'sys:"SYS:Bo"'), ("Halm\u0131c:Ito", 'sys:"Halm\u0131c:Ito"')],
)
def test_the_fixture_names_would_split_if_quoted_as_typed(
    typed: str, quoted_as_typed: str
) -> None:
    """Why the last fixture spaces one name and drops a colon from another."""
    assert speakers_note_homes(quoted_as_typed) != [(typed, "sys")]


def test_the_swift_test_carries_the_same_strings() -> None:
    """Each fixture is a Swift raw string literal in the rows model's tests."""
    swift = SWIFT_TEST.read_text(encoding="utf-8")
    for note, _, _ in FIXTURES:
        assert f'#"{note}"#' in swift, note


def test_updating_the_saved_note_with_rows_reapplies_the_roster(tmp_path) -> None:
    """The editor updates the latest Participants note; the roster follows the edit."""
    session = _Session(tmp_path)
    (first, first_mic, first_sys), (second, second_mic, second_sys) = FIXTURES[::2]
    assert session.speaker(first, "00000000-0000-0000-0000-0000000000a1").ok
    assert session.update("00000000-0000-0000-0000-0000000000a1", second).ok

    rosters = session.rosters()
    assert len(rosters) == 2
    members = [[(m["name"], m["home"]) for m in op["members"]] for op in rosters]
    assert members == [_homes(first_mic, first_sys), _homes(second_mic, second_sys)]
    assert [m["name"] for m in session.snapshot()["roster"]] == second_mic + second_sys
