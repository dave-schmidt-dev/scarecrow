"""Seed synthetic Mac results and serve the real phone-result bridge command.

The native integration test supplies a real Swift-imported archive. This small
helper uses the production archive store, speaker journal, and command router;
it never changes the imported WAV, phone events, timed transcript, or receipt.
"""

# ruff: noqa: E402 -- the isolated interpreter needs its source and site paths first.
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

from scarecrow.live_source_entries import current_source_entries
from scarecrow.live_speaker_changes import active_ops
from scarecrow.live_speaker_labels import append_op, fold, read_ops, speaker_entries
from scarecrow.native_runtime.recording_documents import RecordingDocumentsMixin
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.runtime_protocol import CommandName, RuntimeCommand, RuntimeState

SUMMARY_LOCAL = "Synthetic Mac summary: the team agreed on a paper crane."
SUMMARY_UPDATED = "Updated Mac summary: the team will finish the paper crane."
PAIR_FALLBACK = "11111111-1111-4111-8111-111111111111"
LOCAL_SPEAKER_ID = "ls:roundtrip"


class ProbeRuntime(RecordingDocumentsMixin):
    """Dispatch archive commands through the production Python router."""

    def __init__(self, recordings_root: Path) -> None:
        self.state = RuntimeState.IDLE
        self._init_recording_documents(recordings_root)

    def emit_recording_live(self, **_event) -> None:
        """Satisfy the live-publisher callback without publishing test events."""


def _current(session: Path):
    operations, _ = read_ops(session)
    entries = speaker_entries(current_source_entries(session))
    return operations, active_ops(operations), entries


def _ensure_detect(session: Path) -> tuple[str, str]:
    _, admitted, entries = _current(session)
    detected = next(
        (
            operation
            for operation in reversed(admitted)
            if operation.get("op") == "detect"
            and operation.get("entry_id") == "line_1"
            and operation.get("speaker_id") == LOCAL_SPEAKER_ID
        ),
        None,
    )
    if detected is None:
        detected = append_op(
            session,
            {
                "op": "detect",
                "entry_id": "line_1",
                "speaker_id": LOCAL_SPEAKER_ID,
                "confidence": 0.99,
            },
            entries=entries,
        )
    speaker_id = str(detected["speaker_id"])
    state = fold(read_ops(session)[0], entries)
    return speaker_id, str(state.speakers.get(speaker_id, {}).get("name", ""))


def _seed(session: Path, mode: str) -> None:
    summary = session / "summary.md"
    if mode in {"local", "confirmed"}:
        text = SUMMARY_LOCAL if mode == "local" else SUMMARY_UPDATED
        if not summary.exists() or summary.read_text(encoding="utf-8") != text:
            summary.write_text(text, encoding="utf-8")
    elif mode == "withdrawn":
        summary.unlink(missing_ok=True)

    if mode == "local":
        _ensure_detect(session)
        return

    if mode == "confirmed":
        speaker_id, current_name = _ensure_detect(session)
        if current_name == "Avery":
            return
        _, _, entries = _current(session)
        append_op(
            session,
            {"op": "label", "speaker_id": speaker_id, "name": "Avery"},
            entries=entries,
        )
        return

    if mode == "withdrawn":
        operations, admitted, entries = _current(session)
        detected = next(
            (
                operation
                for operation in reversed(admitted)
                if operation.get("op") == "detect"
                and operation.get("entry_id") == "line_1"
            ),
            None,
        )
        if detected is None:
            return
        speaker_id = str(detected["speaker_id"])
        state = fold(operations, entries)
        if state.speakers.get(speaker_id, {}).get("name") == "Avery":
            label = next(
                operation
                for operation in reversed(admitted)
                if operation.get("op") == "label"
                and operation.get("speaker_id") == speaker_id
                and operation.get("name") == "Avery"
            )
            append_op(
                session,
                {"op": "undo", "target_op_id": label["op_id"]},
                entries=entries,
            )
        operations, admitted, entries = _current(session)
        detect_op = next(
            (
                operation
                for operation in reversed(admitted)
                if operation.get("op") == "detect"
                and operation.get("entry_id") == "line_1"
                and operation.get("speaker_id") == speaker_id
            ),
            None,
        )
        if detect_op is not None:
            append_op(
                session,
                {"op": "undo", "target_op_id": detect_op["op_id"]},
                entries=entries,
            )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--recordings-root", required=True, type=Path)
    parser.add_argument("--recording-id", required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--manifest-digest", required=True)
    parser.add_argument(
        "--mode", choices={"local", "confirmed", "withdrawn", "query"}, required=True
    )
    parser.add_argument("--request-id", default="roundtrip-probe")
    parser.add_argument("--pair-id", default=PAIR_FALLBACK)
    parser.add_argument("--cursor", type=int, default=0)
    parser.add_argument("--summary-cursor", type=int, default=0)
    parser.add_argument("--byte-budget", type=int, default=120_000)
    parser.add_argument("--expected-revision", type=int)
    parser.add_argument("--expected-source-sha256")
    args = parser.parse_args()

    root = args.recordings_root.resolve()
    store = RecordingDocumentStore(root)
    session = store.validate_address(args.recording_id)
    if args.mode != "query":
        _seed(session, args.mode)
        return 0

    runtime = ProbeRuntime(root)
    try:
        payload: dict[str, object] = {
            "session_id": args.session_id,
            "pair_id": args.pair_id,
            "manifest_digest": args.manifest_digest,
            "cursor": args.cursor,
            "summary_cursor": args.summary_cursor,
            "byte_budget": args.byte_budget,
        }
        if args.expected_revision is not None:
            payload["expected_revision"] = args.expected_revision
        if args.expected_source_sha256 is not None:
            payload["expected_source_sha256"] = args.expected_source_sha256
        command = RuntimeCommand(
            name=CommandName.PHONE_RESULT_SNAPSHOT,
            request_id=args.request_id,
            payload=payload,
        )
        response = runtime.dispatch_archive_command(command)
        print(json.dumps(response.to_message(), ensure_ascii=False, sort_keys=True))
    finally:
        runtime.shutdown_recording_documents(wait_timeout=1.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
