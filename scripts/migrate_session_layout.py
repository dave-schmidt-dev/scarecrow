#!/usr/bin/env python3
"""Convert recording folders between the flat and hidden state layouts.

Usage:
    uv run python scripts/migrate_session_layout.py --all --root DIR  # dry run
    uv run python scripts/migrate_session_layout.py --all --root DIR --apply
    uv run python scripts/migrate_session_layout.py --to flat REC... --apply

The default is a dry run that changes nothing. ``--to hidden`` (the default)
moves every state file into the recording's ``.scarecrow/`` directory;
``--to flat`` moves them back. The move order, refusals and crash resume are
described in ``scripts/_migrate_session_layout_steps.py``; every move is an
exclusive rename, never a copy or an overwrite, and a rerun finishes any
interrupted conversion.

``--include-pending`` also converts a recording that has a pending decision
or an incomplete turn journal (both move unchanged and stay pending); a live
recording, unfinished audio and phone imports are still refused.

A dry run writes nothing at all, the log file included (``--debug`` turns
the log on). Whole-run refusals (exit 2): a runtime is listening on any of
its sockets (the app's Application Support default, this checkout's
``.runtime``, or the configured one), or
(``--to hidden``) no layout-aware app has recorded under the root yet. Exit 1
means a recording was refused, stopped or failed verification; exit 0 means
every recording was converted or already in the requested layout.
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import os
import socket
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from scarecrow.native_bridge.framing import default_socket_path  # noqa: E402
from scarecrow.recording_document import DocumentNotFoundError  # noqa: E402
from scarecrow.session_layout import (  # noqa: E402
    LAYOUT_CLIENT_MARKER_NAME,
)
from scripts._migrate_session_layout_steps import (  # noqa: E402
    FLAT,
    HIDDEN,
    Inspection,
    PublishFailedError,
    RefusedError,
    StoppedError,
    apply_inspection,
    inspect_recording,
)
from scripts._tuck_legacy_outputs import (  # noqa: E402
    TuckRefusedError,
    apply_tuck,
    candidate_names,
    plan_tuck,
)

logger = logging.getLogger("migrate_session_layout")

EXIT_FAILED = 1
EXIT_REFUSED_RUN = 2
_SOCKET_TIMEOUT_SECONDS = 1.0
_APP_SOCKET = Path("Library/Application Support/Scarecrow/Runtime/native-bridge.sock")
_NOT_LISTENING = (
    FileNotFoundError,
    ConnectionRefusedError,
)


def runtime_socket_paths() -> list[Path]:
    """Every endpoint a runtime may listen on.

    The Mac app and ``scripts/native_bridge_launch.sh`` default to the
    Application Support path; a runtime started from this checkout without
    the launcher uses the repo's ``.runtime``; the environment may name a
    third. All are probed: an override inherited by this shell says nothing
    about where an already-running runtime listens.
    """
    paths = [
        default_socket_path(PROJECT_ROOT),
        PROJECT_ROOT / ".runtime" / "native-bridge.sock",
        Path.home() / _APP_SOCKET,
    ]
    return list(dict.fromkeys(paths))


def runtime_is_running(socket_paths: Sequence[Path] | None = None) -> bool:
    """Return True when any runtime socket accepts a connection."""
    paths = runtime_socket_paths() if socket_paths is None else socket_paths
    return any([_listening(path) for path in paths])


def _listening(path: Path) -> bool:
    """Return True when a connection to ``path`` succeeds.

    A missing socket file or a refused connection means nothing listens. Any
    other error (permissions, a stuck listener) cannot prove the runtime is
    down, so it counts as running and the whole run is refused.
    """
    if not os.path.lexists(path):
        return False
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(_SOCKET_TIMEOUT_SECONDS)
    try:
        client.connect(os.fspath(path))
    except _NOT_LISTENING:
        return False
    except OSError:
        logger.warning("runtime socket %s is not connectable but not absent", path)
        return True
    finally:
        client.close()
    return True


def configure_logging(log_dir: Path, debug: bool) -> None:
    """Log to a rotating file (WARNING and up, DEBUG with ``--debug``)."""
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        log_dir / "migrate_session_layout.log", maxBytes=1_000_000, backupCount=3
    )
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    for old in [h for h in root.handlers if isinstance(h, type(handler))]:
        root.removeHandler(old)
        old.close()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    handler.setLevel(logging.DEBUG if debug else logging.INFO)


def build_parser() -> argparse.ArgumentParser:
    """Return the command-line parser."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("recordings", nargs="*", type=Path, help="recording folders")
    parser.add_argument("--to", choices=(HIDDEN, FLAT), default=HIDDEN)
    parser.add_argument("--all", action="store_true", help="every recording in --root")
    parser.add_argument("--root", type=Path, help="the recordings root directory")
    parser.add_argument("--apply", action="store_true", help="make the changes")
    parser.add_argument("--debug", action="store_true", help="DEBUG file logging")
    parser.add_argument(
        "--include-pending",
        action="store_true",
        help="also convert recordings with a pending decision or an incomplete "
        "turn journal; both move unchanged",
    )
    parser.add_argument(
        "--tuck-legacy",
        action="store_true",
        help="after a recording is settled hidden, move allowlisted legacy root "
        "outputs into .scarecrow/legacy_outputs/",
    )
    return parser


def _say(line: str) -> None:
    """Print one result line now (long runs show progress as they go)."""
    print(line, flush=True)


def _targets(args: argparse.Namespace) -> list[tuple[Path, Path]]:
    """Return ``(recording, root)`` pairs from the arguments."""
    if args.all:
        root = Path(os.path.abspath(args.root))
        found = []
        for name in sorted(os.listdir(root)):
            child = root / name
            if name.startswith(".") or not (child.is_dir() or child.is_symlink()):
                continue
            found.append((child, root))
        return found
    pairs = []
    for given in args.recordings:
        recording = Path(os.path.abspath(given))
        root = Path(os.path.abspath(args.root)) if args.root else recording.parent
        pairs.append((recording, root))
    return pairs


def _verify(recording: Path) -> None:
    """Load the recording document and its selected summary the normal way."""
    from scarecrow.recording_document_store import RecordingDocumentStore

    RecordingDocumentStore(recording.parent).load_document(recording.name)


def _kept_note(insp: Inspection, recording: Path, *, tuck_legacy: bool = False) -> str:
    """Return the "left in place" suffix for a result line.

    With ``--tuck-legacy``, the names the tuck pass takes are omitted here
    because they are reported on the tuck suffix instead (or would be tucked on
    apply). A legacy name the pass leaves alone is still listed.
    """
    kept = insp.kept
    if tuck_legacy:
        try:
            tucking = set(candidate_names(recording))
        except TuckRefusedError:
            tucking = set()
        kept = [name for name in kept if name not in tucking]
    return f"; left in place: {', '.join(kept)}" if kept else ""


def _tuck_suffix(
    recording: Path,
    args: argparse.Namespace,
    *,
    require_settled: bool,
) -> str:
    """Plan or apply the tuck pass; return the line suffix (may be empty).

    Raises:
        TuckRefusedError: The tuck must not run; the caller prints and counts failure.
    """
    names = plan_tuck(
        recording,
        require_settled=require_settled,
        include_pending=args.include_pending,
    )
    if not args.apply:
        return f"; would tuck: {', '.join(names)}" if names else ""
    apply_tuck(recording, names)
    return f"; tucked: {', '.join(names)}" if names else ""


def _convert(recording: Path, root: Path, args: argparse.Namespace) -> bool:
    """Handle one recording and print its line; return True when it is fine."""
    name = recording.name
    try:
        insp = inspect_recording(
            recording, args.to, root, include_pending=args.include_pending
        )
    except RefusedError as exc:
        _say(f"{name}: refused: {exc}")
        logger.warning("%s: refused: %s", name, exc)
        return False
    kept = _kept_note(insp, recording, tuck_legacy=args.tuck_legacy)
    if not args.apply or (insp.action == "already" and not insp.restart):
        line = f"{name}: {insp.describe()}{kept}"
        if args.tuck_legacy and args.to == HIDDEN:
            try:
                # A settled hidden recording is tucked (or previewed) as it
                # stands. Anything the conversion still has to settle first
                # (a convert, resume, finish or restart seen in a dry run) is
                # previewed without the settled check; apply settles it, then
                # tucks with the check.
                settled = insp.action == "already" and not insp.restart
                line += _tuck_suffix(recording, args, require_settled=settled)
            except TuckRefusedError as exc:
                _say(f"{name}: tuck refused: {exc}")
                logger.warning("%s: tuck refused: %s", name, exc)
                return False
        _say(line)
        return True
    try:
        apply_inspection(recording, insp)
    except (StoppedError, RefusedError) as exc:
        _say(f"{name}: stopped: {exc}; left in transition, resolve and rerun")
        logger.error("%s: stopped: %s", name, exc)
        return False
    except PublishFailedError as exc:
        _say(
            f"{name}: moved, but the root summary copy was not written ({exc}); "
            "rerun to retry"
        )
        logger.error("%s: root summary publish failed: %s", name, exc)
        return False
    unverified = ""
    try:
        _verify(recording)
    except DocumentNotFoundError:
        unverified = "; no recording document to verify"
    except Exception as exc:
        _say(f"{name}: moved but verification failed ({type(exc).__name__})")
        logger.error("%s: verification failed: %s", name, type(exc).__name__)
        return False
    line = (
        f"{name}: converted to {args.to} ({len(insp.entries)} entries)"
        f"{unverified}{kept}"
    )
    if args.tuck_legacy and args.to == HIDDEN:
        try:
            line += _tuck_suffix(recording, args, require_settled=True)
        except TuckRefusedError as exc:
            _say(f"{name}: tuck refused: {exc}")
            logger.warning("%s: tuck refused: %s", name, exc)
            return False
    _say(line)
    return True


def main(
    argv: Sequence[str] | None = None,
    *,
    runtime_running: Callable[[], bool] = runtime_is_running,
    log_dir: Path | None = None,
) -> int:
    """Run the migration; ``runtime_running`` is injectable for tests."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.all and (args.recordings or not args.root):
        parser.error("--all takes --root DIR and no recording paths")
    if not args.all and not args.recordings:
        parser.error("name recording folders, or use --all --root DIR")
    if args.tuck_legacy and args.to == FLAT:
        parser.error("--tuck-legacy cannot be combined with --to flat")
    if args.apply or args.debug:
        configure_logging(log_dir or PROJECT_ROOT / ".logs", args.debug)
    elif not logging.getLogger().handlers:
        # A dry run writes nothing, the log included; results go to stdout.
        logging.getLogger().addHandler(logging.NullHandler())
    if runtime_running():
        _say(
            "refused: the Scarecrow runtime is running (a runtime socket "
            "accepted a connection). Quit the Scarecrow app as well, then rerun."
        )
        return EXIT_REFUSED_RUN
    targets = _targets(args)
    if args.to == HIDDEN:
        for root in dict.fromkeys(root for _, root in targets):
            marker = root / LAYOUT_CLIENT_MARKER_NAME
            if not os.path.lexists(marker):
                _say(
                    f"refused: {marker} is absent, so no layout-aware app has "
                    "recorded here and an older installed app would misread "
                    "converted recordings. Nothing was changed."
                )
                return EXIT_REFUSED_RUN
    mode = "apply" if args.apply else "dry run"
    _say(f"{mode}: {len(targets)} recording(s), to {args.to}")
    ok = 0
    failed = 0
    for recording, root in targets:
        try:
            good = _convert(recording, root, args)
        except OSError as exc:
            _say(f"{recording.name}: failed: {os.strerror(exc.errno or 0)}; stopping")
            logger.exception("%s: failed", recording.name)
            return EXIT_FAILED
        ok, failed = ok + good, failed + (not good)
    _say(f"done: {ok} fine, {failed} refused or failed")
    return EXIT_FAILED if failed else 0


if __name__ == "__main__":
    sys.exit(main())
