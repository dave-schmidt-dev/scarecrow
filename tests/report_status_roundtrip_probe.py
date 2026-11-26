"""Print one real Python automatic-report status response for the Mac test."""

# ruff: noqa: E402 -- the isolated interpreter needs source and site paths first.
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parents[1]
if str(SOURCE_ROOT) not in sys.path:
    sys.path.insert(0, str(SOURCE_ROOT))
if sys.flags.no_site:
    installed_site = (
        Path(sys.executable).absolute().parent.parent
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    if not installed_site.is_dir():
        raise RuntimeError("production uv site-packages is unavailable")
    if str(installed_site) not in sys.path:
        sys.path.append(str(installed_site))

from scarecrow.capture_preferences import CapturePreferencesStore
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.native_runtime.automatic_reports import _update_automatic_status
from scarecrow.native_runtime.primitives import NullCaptureOwner
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from scarecrow.summarizer.requests import safe_id


def main() -> int:
    """Seed one synthetic deferred receipt and dispatch the production command."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--recordings-root", required=True, type=Path)
    parser.add_argument("--recording-id", required=True)
    parser.add_argument("--request-id", required=True)
    args = parser.parse_args()

    recording_id = safe_id(args.recording_id)
    root = args.recordings_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    session = root / recording_id
    session.mkdir(parents=True, exist_ok=True)
    transcript = session / "transcript.jsonl"
    if not transcript.exists():
        transcript.write_text(
            json.dumps(
                {
                    "type": "transcript",
                    "source": "sys",
                    "speaker": "Synthetic participant",
                    "elapsed": 1.0,
                    "text": "Synthetic report status probe.",
                }
            )
            + "\n",
            encoding="utf-8",
        )

    preferences = CapturePreferencesStore(root / "capture_preferences.json")
    runtime = RuntimeCoordinator(
        capture=NullCaptureOwner(preferences_store=preferences), recordings_root=root
    )
    try:
        intent_id = safe_id("auto-report-" + recording_id)
        _update_automatic_status(
            runtime,
            recording_id,
            intent_id,
            state="deferred",
            error="speaker_publication_unproven",
            intent_digest="a" * 64,
        )
        command = RuntimeCommand(
            name=CommandName.RECORDING_REPORT_STATUS,
            request_id=args.request_id,
            payload={"recording_id": recording_id},
        )
        response = runtime.dispatch(command)
        print(json.dumps(response.to_message(), ensure_ascii=False, sort_keys=True))
    finally:
        runtime.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
