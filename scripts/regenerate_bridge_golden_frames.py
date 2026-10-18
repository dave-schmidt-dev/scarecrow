#!/usr/bin/env python3
"""Rewrite the replies in ``tests/fixtures/bridge/*.json`` from a real worker.

Each fixture's Swift-owned request envelopes are sent through a real
``NativeBridgeServer`` + ``RuntimeCoordinator`` (see ``tests/_bridge_golden.py``)
and the normalized replies are written back. Requests are never rewritten:
they change only with a Swift encoder change, which the Swift golden-frame
test checks.

Run from the repository root, outside any sandbox that blocks ``/tmp`` Unix
sockets::

    .venv/bin/python scripts/regenerate_bridge_golden_frames.py [--check] [NAME ...]

``--check`` exits 1 when any reply differs, without writing. Review the diff
before committing regenerated replies: a changed reply is a wire change the
Swift decoders must accept.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._bridge_golden import (  # noqa: E402
    FIXTURES,
    PROVENANCE,
    dump_fixture,
    fixture_path,
    load_fixture,
    provenance_entry,
    provenance_key,
    replay,
)


def _record_provenance(names: list[str]) -> None:
    """Pin each fixture's exact bytes in the sensitive-content manifest."""
    manifest = json.loads(PROVENANCE.read_text(encoding="utf-8"))
    for name in names:
        text = fixture_path(name).read_text(encoding="utf-8")
        manifest["files"][provenance_key(name)] = provenance_entry(name, text)
    PROVENANCE.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("names", nargs="*", choices=[[], *FIXTURES], metavar="NAME")
    parser.add_argument("--check", action="store_true", help="report drift only")
    args = parser.parse_args(argv)
    names = args.names or list(FIXTURES)
    scratch = Path(tempfile.mkdtemp(prefix="scarecrow-golden-"))
    drifted: list[str] = []
    try:
        for index, name in enumerate(names, 1):
            print(f"[{index}/{len(names)}] {name}: replaying", flush=True)
            fixture = load_fixture(name)
            replies = replay(name, scratch / name)
            updated = {
                **fixture,
                "exchanges": [
                    {**item, "reply": reply}
                    for item, reply in zip(fixture["exchanges"], replies, strict=True)
                ],
            }
            text = dump_fixture(updated)
            path = fixture_path(name)
            if path.read_text(encoding="utf-8") == text:
                print(f"[{index}/{len(names)}] {name}: unchanged", flush=True)
                continue
            drifted.append(name)
            if args.check:
                print(f"[{index}/{len(names)}] {name}: DRIFT", flush=True)
            else:
                path.write_text(text, encoding="utf-8")
                print(f"[{index}/{len(names)}] {name}: rewritten", flush=True)
        if not args.check:
            _record_provenance(names)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if args.check and drifted:
        print(f"reply drift: {', '.join(drifted)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
