"""Bounded synthetic Swift-output probe using production document/provenance APIs.

This checks fixture projection facts and post-edit source anchors. It does not
authenticate a projection before its first anchored correction.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import importlib
import json
import os
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parents[1]
# Native launch uses -S to avoid unrelated editable .pth directory scans.
# Load installed dependencies from this exact uv environment without executing
# host/source .pth hooks; production module provenance is still checked below.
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
FIXTURE = SOURCE_ROOT / "tests/fixtures/ios_mac_saved_recording.json"
OUTPUT_LIMIT = 16_384
ASSETS = ("audio.wav", "iphone_events.jsonl", "phone_import.json", "transcript.jsonl")


class ProbeError(Exception):
    """A bounded bridge check failed."""


def launch_environment(scratch: Path) -> dict[str, str]:
    """Pin production imports and temporary files for a standalone child."""
    if not scratch.is_absolute() or not scratch.is_dir():
        raise ProbeError("scratch must be an existing absolute directory")
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
        "PYTHONPATH": str(SOURCE_ROOT),
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "TMPDIR": str(scratch),
    }


def _supervise(ack: int, control: int, command: list[str]) -> None:
    """Hold the owned group leader after reporting the workload's real status."""
    os.set_inheritable(ack, False)
    os.set_inheritable(control, False)
    # Only this supervisor owns acknowledgement/control. Workload descendants
    # inherit ordinary output pipes, never these lifetime channels.
    try:
        with (
            subprocess.Popen(command, close_fds=True) as workload,
            selectors.DefaultSelector() as selector,
        ):
            selector.register(control, selectors.EVENT_READ)
            while (code := workload.poll()) is None:
                if selector.select(0.05) and not os.read(control, 1):
                    os.killpg(os.getpgrp(), signal.SIGKILL)
    except OSError:
        code = 127
    try:
        os.write(ack, json.dumps({"exit_code": code}).encode() + b"\n")
    except BrokenPipeError:
        os.killpg(os.getpgrp(), signal.SIGKILL)
    os.close(ack)
    while os.read(control, 1):
        pass
    # Parent disappearance or a failed parent signal still cleans the workload
    # and every member of this retained group before its leader exits.
    os.killpg(os.getpgrp(), signal.SIGKILL)


def run_bounded(
    command: list[str],
    *,
    scratch: Path,
    timeout: float = 10,
    output_limit: int = OUTPUT_LIMIT,
) -> dict:
    """Bound workload output/time; kill the retained leader's group before reap."""
    ack_read, ack_write = os.pipe()
    control_read, control_write = os.pipe()
    child = None
    cleaned = False

    def cleanup() -> None:
        nonlocal cleaned, control_write
        if cleaned or child is None:
            return
        cleaned = True
        failure = None
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except OSError as exc:
            failure = exc  # Permission/ownership failures are never success.
            os.close(control_write)
            control_write = None  # Never close a descriptor number after reuse.
        try:
            child.wait(timeout=1)
        except subprocess.TimeoutExpired as exc:
            raise ProbeError("child group cleanup deadline exceeded") from exc
        if failure is not None:
            raise ProbeError("child group cleanup failed") from failure

    try:
        child = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-S",
                str(Path(__file__).resolve()),
                "--supervisor",
                str(ack_write),
                str(control_read),
                *command,
            ],
            cwd=scratch,
            env=launch_environment(scratch),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            close_fds=True,
            pass_fds=(ack_write, control_read),
        )
        os.close(ack_write)
        ack_write = None
        os.close(control_read)
        control_read = None
        output, errors, acknowledgement = bytearray(), bytearray(), bytearray()
        status = None
        deadline = time.monotonic() + timeout
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ, output)
                selector.register(child.stderr, selectors.EVENT_READ, errors)
                selector.register(ack_read, selectors.EVENT_READ, acknowledgement)
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ProbeError("child deadline exceeded")
                    for key, _ in selector.select(min(remaining, 0.1)):
                        fd = key.fd
                        block = os.read(fd, 4096)
                        if not block:
                            selector.unregister(key.fileobj)
                            if fd == ack_read:
                                try:
                                    status = json.loads(acknowledgement)
                                except (ValueError, UnicodeDecodeError) as exc:
                                    raise ProbeError(
                                        "malformed child acknowledgement"
                                    ) from exc
                                if (
                                    not isinstance(status, dict)
                                    or set(status) != {"exit_code"}
                                    or type(status["exit_code"]) is not int
                                    or not -128 <= status["exit_code"] <= 255
                                ):
                                    raise ProbeError("malformed child acknowledgement")
                                cleanup()
                            continue
                        key.data.extend(block)
                        if len(acknowledgement) > 128:
                            raise ProbeError("child acknowledgement limit exceeded")
                        if len(output) + len(errors) > output_limit:
                            raise ProbeError("child output limit exceeded")
        finally:
            cleanup()
        if status is None:
            raise ProbeError("missing child acknowledgement")
        if status["exit_code"] != 0:
            detail = errors.decode("utf-8", "replace").strip()[:1024]
            raise ProbeError(f"child failed with exit {status['exit_code']}: {detail}")
        try:
            result = json.loads(output)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ProbeError("child returned empty or invalid JSON") from exc
        if not isinstance(result, dict) or result.get("status") != "ok":
            raise ProbeError("child returned invalid success envelope")
        return result
    finally:
        # Close only the exact descriptors this call created. Popen duplicates
        # its own output handles; they are separately closed after leader reap.
        for fd in (ack_read, ack_write, control_read, control_write):
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
        if child is not None:
            if child.stdout is not None:
                child.stdout.close()
            if child.stderr is not None:
                child.stderr.close()


def _production_modules() -> dict:
    if str(SOURCE_ROOT) not in sys.path:
        sys.path.insert(0, str(SOURCE_ROOT))
    modules = {}
    for name in (
        "recording_document",
        "recording_document_io",
        "recording_document_store",
        "recording_document_projection",
    ):
        module = importlib.import_module(f"scarecrow.{name}")
        if Path(module.__file__).resolve() != SOURCE_ROOT / "scarecrow" / f"{name}.py":
            raise ProbeError("production module did not load from source root")
        modules[name] = module
    return modules


def probe(
    recordings_root: Path,
    session_name: str,
    *,
    expected_session_id: str | None = None,
    expected_manifest_digest: str | None = None,
) -> dict:
    """Check only the known synthetic fixture imported by the native test."""
    if not recordings_root.is_absolute() or Path(session_name).name != session_name:
        raise ProbeError("expected absolute recordings root and one session basename")
    if session_name in ("", ".", ".."):
        raise ProbeError("invalid session basename")
    session = recordings_root / session_name
    if session.is_symlink() or session.resolve().parent != recordings_root.resolve():
        raise ProbeError("session must be a contained regular directory")
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    original = {}
    for name in ASSETS:
        path = session / name
        if (
            path.is_symlink()
            or not path.is_file()
            or path.stat().st_size > OUTPUT_LIMIT
        ):
            raise ProbeError("expected a small regular synthetic source asset")
        original[name] = path.read_bytes()
    if original["audio.wav"] != base64.b64decode(fixture["audio_base64"]):
        raise ProbeError("audio differs from synthetic fixture")
    if original["iphone_events.jsonl"] != fixture["events_jsonl"].encode():
        raise ProbeError("events differ from synthetic fixture")
    receipt = json.loads(original["phone_import.json"])
    expected_receipt = json.loads(fixture["receipt_json"])
    if (expected_session_id is None) != (expected_manifest_digest is None):
        raise ProbeError("runtime session and manifest expectations must be paired")
    if expected_session_id is not None:
        if str(uuid.UUID(expected_session_id)) != expected_session_id:
            raise ProbeError("expected canonical runtime UUID")
        if len(expected_manifest_digest) != 64 or any(
            c not in "0123456789abcdef" for c in expected_manifest_digest
        ):
            raise ProbeError("expected runtime SHA256 digest")
        # These expectations come from Swift production manifest creation;
        # Python deliberately does not produce or canonicalize a manifest.
        expected_receipt["session_id"] = expected_session_id
        expected_receipt["manifest_digest"] = expected_manifest_digest
    if any(
        receipt.get(k) != v for k, v in expected_receipt.items() if k != "imported_at"
    ):
        raise ProbeError("receipt identity differs from synthetic fixture")
    rows = [json.loads(line) for line in original["transcript.jsonl"].splitlines()]
    expected_rows = [
        json.loads(line) for line in fixture["transcript_jsonl"].splitlines()
    ]
    expected_rows[0]["session_dir"] = session_name
    if rows != expected_rows:
        raise ProbeError("projection differs from pinned fixture facts")
    modules = _production_modules()
    verify = modules["recording_document_io"].verify_import_provenance
    project = modules["recording_document_projection"].project_recording_document
    conflict_error = modules["recording_document"].DocumentSourceConflictError
    verify(recordings_root, session)
    store = modules["recording_document_store"].RecordingDocumentStore(recordings_root)
    try:
        document = store.load_document(session_name)
        if document.is_read_only or document.has_conflict or document.revision != 0:
            raise ProbeError("expected a fresh usable imported document")
        entries = project(document)["entries"]
        if [e["text"] for e in entries] != fixture["expected"]["texts"]:
            raise ProbeError("production document text mismatch")
        if [e["elapsed"] for e in entries] != fixture["expected"]["elapsed"]:
            raise ProbeError("production document timing mismatch")
        entry = document.entries[0]
        edit = {
            "entry_id": entry.entry_id,
            "expected_digest": entry.source_digest,
            "text": fixture["expected"]["edited_text"],
        }
        guards = {
            "expected_revision": 0,
            "expected_source_sha256": document.source_sha256,
        }
        edited = store.apply_edits(
            session_name, mutation_id="swift-bridge-fixture", edits=[edit], **guards
        )
        replay = store.apply_edits(
            session_name, mutation_id="swift-bridge-fixture", edits=[edit], **guards
        )
        revised = store.load_document(session_name)
        if (
            edited != replay
            or revised.revision != 1
            or revised.entries[0].text != edit["text"]
        ):
            raise ProbeError("correction was not revisioned and idempotent")
        if any(
            (session / name).read_bytes() != data for name, data in original.items()
        ):
            raise ProbeError("sidecar correction changed immutable source bytes")
        # Conflict injection belongs only to an owned exact synthetic copy.
        # The actual imported transcript is never opened for writing.
        with tempfile.TemporaryDirectory(prefix="scarecrow-anchor-conflict-") as temp:
            copied_root = Path(temp)
            copied_session = copied_root / session_name
            shutil.copytree(session, copied_session)
            shutil.copyfile(
                recordings_root / ".native-import-index.json",
                copied_root / ".native-import-index.json",
            )
            copied_store = modules["recording_document_store"].RecordingDocumentStore(
                copied_root
            )
            try:
                verify(copied_root, copied_session)
                anchored = copied_store.load_document(session_name)
                if anchored.revision != 1 or anchored.has_conflict:
                    raise ProbeError("copied correction anchor was not preserved")
                # Anchors prove later changes, not pre-first-edit authenticity.
                (copied_session / "transcript.jsonl").write_bytes(
                    original["transcript.jsonl"] + b"\n"
                )
                conflicted = copied_store.load_document(session_name)
                if not conflicted.has_conflict or not conflicted.is_read_only:
                    raise ProbeError("changed projection was not marked conflicted")
                try:
                    project(conflicted)
                except conflict_error:
                    pass
                else:
                    raise ProbeError("changed source projection was accepted")
            finally:
                copied_store.close()
        return {
            "status": "ok",
            "revision": revised.revision,
            "source_sha256": document.source_sha256,
            "source_conflict_rejected": True,
            "immutable_assets_preserved": True,
            "initial_projection_authenticated": False,
        }
    finally:
        store.close()


def self_test() -> dict:
    """Launch the real CLI from an unrelated cwd with wholly fictional bytes."""
    fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="scarecrow-document-probe-") as temp:
        root = Path(temp)
        session = root / fixture["directory"]
        session.mkdir()
        receipt = json.loads(fixture["receipt_json"])
        (session / "audio.wav").write_bytes(base64.b64decode(fixture["audio_base64"]))
        for name, key in (
            ("iphone_events.jsonl", "events_jsonl"),
            ("phone_import.json", "receipt_json"),
            ("transcript.jsonl", "transcript_jsonl"),
        ):
            (session / name).write_bytes(fixture[key].encode())
        index = {
            receipt["session_id"]: {
                "directory": session.name,
                "manifest_digest": receipt["manifest_digest"],
                "audio_bytes": receipt["audio_byte_count"],
                "audio_sha256": receipt["audio_sha256"],
                "events_bytes": receipt["events_byte_count"],
                "events_sha256": receipt["events_sha256"],
            }
        }
        (root / ".native-import-index.json").write_text(json.dumps(index))
        result = run_bounded(
            [
                sys.executable,
                "-I",
                "-S",
                str(Path(__file__).resolve()),
                "--recordings-root",
                str(root),
                "--session",
                session.name,
            ],
            scratch=root,
        )
        if (session / "transcript.jsonl").read_bytes() != fixture[
            "transcript_jsonl"
        ].encode():
            raise ProbeError("original source changed during probe")
        return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--recordings-root", type=Path)
    parser.add_argument("--session")
    parser.add_argument("--expected-session-id")
    parser.add_argument("--expected-manifest-digest")
    args = parser.parse_args()
    try:
        if args.self_test:
            if any(
                (
                    args.recordings_root,
                    args.session,
                    args.expected_session_id,
                    args.expected_manifest_digest,
                )
            ):
                raise ProbeError("self-test cannot take a recording address")
            result = self_test()
        else:
            if args.recordings_root is None or args.session is None:
                raise ProbeError("recordings-root and session are required")
            result = probe(
                args.recordings_root,
                args.session,
                expected_session_id=args.expected_session_id,
                expected_manifest_digest=args.expected_manifest_digest,
            )
        print(json.dumps(result, sort_keys=True))
        return 0
    except Exception as exc:
        # Fixed, bounded error class: no source text or environment disclosure.
        missing = f" ({exc.name})" if isinstance(exc, ModuleNotFoundError) else ""
        print(f"document probe failed: {type(exc).__name__}{missing}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--supervisor":
        _supervise(int(sys.argv[2]), int(sys.argv[3]), sys.argv[4:])
    else:
        raise SystemExit(main())
