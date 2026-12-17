"""Synthetic earlier recordings that carry participant organization.

Shared by ``tests/test_organization_recall.py`` and the bridge golden scenario.
The ``session_start`` line holds no path, so a recording's ``rk:`` key is the
same on every run (the golden reply pins it).
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from scarecrow.live_speaker_labels import append_op
from scarecrow.recording_document import compute_digest

#: ``name -> (organization, role)``; ``("", "absent")`` is a row with no org.
People = dict[str, tuple[str, str]]


def write_org_recording(
    root: Path,
    name: str,
    people: People,
    *,
    transcript_only: tuple[str, ...] = (),
    finished: bool = True,
) -> Path:
    """Write a finished recording whose Participants rows hold *people*.

    Args:
        root: The recordings root.
        name: Directory name (``YYYY-MM-DD_HH-MM-SS...``).
        people: Participants rows to journal, in roster order.
        transcript_only: Speakers that only appear in the transcript.
        finished: Whether to write ``session_end``.
    """
    path = Path(root) / name
    path.mkdir(parents=True)
    stamp = f"{name[:10]}T{name[11:19].replace('-', ':')}"
    note = " ".join(f'sys:"{person}"' for person in people)
    events: list[dict] = [
        {"type": "session_start", "schema_version": 1, "timestamp": stamp},
        {"type": "note", "tag": "SPEAKERS", "text": note, "annotation_id": "s1"},
    ]
    for index, speaker in enumerate((*people, *transcript_only)):
        events.append(
            {
                "type": "transcript",
                "elapsed": float(index),
                "text": f"Line {index} about the plan.",
                "source": "sys",
                "speaker": speaker,
            }
        )
    if finished:
        events.append({"type": "session_end", "timestamp": stamp})
    (path / "transcript.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    if people:
        _journal_participants(path, note, people)
    return path


def _journal_participants(path: Path, note: str, people: People) -> None:
    roster = append_op(
        path,
        {
            "op": "roster",
            "members": [
                {"id": f"ls:{index}", "name": person, "home": "sys"}
                for index, person in enumerate(people, 1)
            ],
        },
        entries=[],
    )
    metadata = {
        "version": 1,
        "note_sha256": compute_digest(note),
        "roster_revision": roster["op_id"],
        "participants": [
            {
                "participant_id": str(uuid.uuid4()),
                "revision": 0,
                "member_id": f"ls:{index}",
                "name": person,
                "home": "sys",
                "organization": organization,
                "organizationRole": role,
            }
            for index, (person, (organization, role)) in enumerate(people.items(), 1)
        ],
    }
    append_op(path, {"op": "participant_metadata", "metadata": metadata}, entries=[])
