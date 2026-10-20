"""Run the roster attribution replay gate on a stopped recording.

    uv run python scripts/roster_replay_gate.py <recording-dir> [--out report.json]

Reads the recording (never writes to it), re-embeds each located turn with the
real speech-stack embedder, and prints a counts-only JSON report. Exit code is
0 for PASS, 1 for FAIL, 2 for INCONCLUSIVE or BLOCKED. Needs the embedding
child (the speech-stack venv), so it is not part of the test suite; the gate
logic itself is covered with synthetic voices in ``tests/test_roster_replay``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from scarecrow.live_speaker_detection import LiveSpeakerDetector, load_owner_library
from scarecrow.roster_replay import replay_roster

EXIT = {"PASS": 0, "FAIL": 1}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("recording", type=Path)
    parser.add_argument("--out", type=Path, help="also write the report here")
    parser.add_argument("--timeout", type=float, default=1800.0)
    parser.add_argument(
        "--use-owner-library",
        action="store_true",
        help="match roster members against the enrolled voice library "
        "(read only); without it the gate scores clustering and binding order only",
    )
    args = parser.parse_args(argv)

    def detector(queue_size: int) -> LiveSpeakerDetector:
        # The enrolled voices are only read on explicit request.
        return LiveSpeakerDetector(
            library_loader=load_owner_library
            if args.use_owner_library
            else (lambda: None),
            queue_size=queue_size,
            stop_timeout=30.0,
        )

    def say(message: str) -> None:
        print(message, file=sys.stderr, flush=True)

    say("building turn audio map and replaying (this embeds every located turn)")
    report = replay_roster(
        args.recording, detector_factory=detector, timeout=args.timeout, progress=say
    )
    text = json.dumps(report, indent=2, sort_keys=True)
    print(text)
    if args.out:
        args.out.write_text(text + "\n")
    return EXIT.get(report["status"], 2)


if __name__ == "__main__":
    raise SystemExit(main())
