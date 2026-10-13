"""A fake ``defaults`` command so tests never read the app's real defaults domain.

Tests put the directory returned by ``install_fake_defaults`` first on ``PATH``.
The fake models one domain, ``com.zerodelta.scarecrow.mac``:

* ``FAKE_DEFAULTS_STATE``: JSON file mapping key to value; ``delete`` edits it.
* ``FAKE_DEFAULTS_SEQUENCE``: optional JSON list of key-name lists; the Nth
  ``export`` returns the Nth list (the last one repeats), to model a lane that
  changes the domain while it runs.
* ``FAKE_DEFAULTS_LOG``: every call is appended as one JSON line, with whether
  a ``defaults-backup-*.plist`` already existed in ``FAKE_DEFAULTS_BACKUP_DIR``.
  A fake ``xcodebuild`` test run may append ``{"event": "xcodebuild-test"}`` to
  the same file so ``call_sequence`` shows their relative order.
* ``FAKE_DEFAULTS_EXPORT_MODE``: ``fail`` exits 1, ``garbage`` prints a non-plist.
* ``FAKE_DEFAULTS_DELETE_FAIL``: a key whose ``delete`` exits 1.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

DOMAIN = "com.zerodelta.scarecrow.mac"

_FAKE = """#!{python}
import glob
import json
import os
import plistlib
import sys

args = sys.argv[1:]
backup_dir = os.environ.get("FAKE_DEFAULTS_BACKUP_DIR", "")
with open(os.environ["FAKE_DEFAULTS_LOG"], "a", encoding="utf-8") as stream:
    stream.write(json.dumps({{
        "argv": args,
        "backup_present": bool(
            backup_dir
            and glob.glob(os.path.join(backup_dir, "defaults-backup-*.plist"))
        ),
    }}) + "\\n")
if len(args) < 2 or args[1] != {domain!r}:
    sys.exit(65)
state_path = os.environ.get("FAKE_DEFAULTS_STATE", "")
state = json.load(open(state_path, encoding="utf-8")) if state_path else {{}}
if args[0] == "export" and args[2:] == ["-"]:
    mode = os.environ.get("FAKE_DEFAULTS_EXPORT_MODE", "")
    if mode == "fail":
        print("fake defaults: export refused", file=sys.stderr)
        sys.exit(1)
    if mode == "garbage":
        print("this is not a plist")
        sys.exit(0)
    sequence = os.environ.get("FAKE_DEFAULTS_SEQUENCE", "")
    if sequence:
        counter = sequence + ".count"
        calls = int(open(counter).read()) if os.path.exists(counter) else 0
        open(counter, "w").write(str(calls + 1))
        snapshots = json.load(open(sequence, encoding="utf-8"))
        state = {{key: True for key in snapshots[min(calls, len(snapshots) - 1)]}}
    sys.stdout.buffer.write(plistlib.dumps(state))
elif args[0] == "delete" and len(args) == 3:
    if args[2] == os.environ.get("FAKE_DEFAULTS_DELETE_FAIL"):
        sys.exit(1)
    state.pop(args[2], None)
    json.dump(state, open(state_path, "w", encoding="utf-8"))
else:
    sys.exit(64)
"""


def install_fake_defaults(bin_dir: Path) -> Path:
    """Write the fake as ``bin_dir/defaults`` and return its path."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake = bin_dir / "defaults"
    fake.write_text(
        _FAKE.format(python=sys.executable, domain=DOMAIN), encoding="utf-8"
    )
    fake.chmod(0o755)
    return fake


def fake_defaults_env(
    root: Path, keys: dict[str, object] | None = None
) -> dict[str, str]:
    """Return the environment variables a fake-defaults run needs.

    ``root`` receives the state file and the call log; ``keys`` is the domain's
    initial content (default: two test keys and one app key).
    """
    state = root / "defaults-state.json"
    state.write_text(
        json.dumps(
            keys
            if keys is not None
            else {
                "com.zerodelta.scarecrow.tests.a.install-generation": "g",
                "com.zerodelta.scarecrow.tests.b.install-generation": "g",
                "recordingsPath": "/synthetic",
            }
        ),
        encoding="utf-8",
    )
    return {
        "FAKE_DEFAULTS_STATE": str(state),
        "FAKE_DEFAULTS_LOG": str(root / "defaults-log.jsonl"),
    }


def _log_entries(root: Path) -> list[dict[str, Any]]:
    log = root / "defaults-log.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def defaults_calls(root: Path) -> list[dict[str, object]]:
    """Return the logged fake-defaults calls in order."""
    return [entry for entry in _log_entries(root) if "argv" in entry]


def call_sequence(root: Path) -> list[str]:
    """Return every logged event in order: a defaults verb or ``xcodebuild-test``."""
    return [
        entry["event"] if "event" in entry else entry["argv"][0]
        for entry in _log_entries(root)
    ]
