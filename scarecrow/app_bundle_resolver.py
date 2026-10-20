"""Map an audio process to the top-level ``.app`` bundle that contains it.

Browsers and conferencing apps play audio from helper processes that live inside
the parent's bundle (``Foo.app/Contents/Frameworks/.../Foo Helper.app``). The HAL
reports each helper under its own bundle identifier, so grouping cannot rely on
identifier text. This module derives the group from data instead: the process's
executable path decides which outermost ``.app`` contains it, and that bundle's
``Info.plist`` names the picker row. No bundle identifiers are guessed or listed.

Everything here is best-effort. A failed lookup returns ``None`` and the caller
keeps the process as an ungrouped, exact-identifier row (the pre-grouping
behaviour); it never fails an observation.
"""

from __future__ import annotations

import ctypes
import plistlib
from collections.abc import Callable
from contextlib import suppress
from pathlib import PurePosixPath

_LIBPROC = "/usr/lib/libproc.dylib"
_PATH_BUFFER_SIZE = 4096  # PROC_PIDPATHINFO_MAXSIZE
_MAX_PLIST_BYTES = 1 << 20

# Resolves a pid to ``(top-level app bundle id, display name)`` or ``None``.
AppResolver = Callable[[int], "tuple[str, str | None] | None"]


def proc_pid_path(pid: int) -> str | None:
    """Return the executable path of ``pid`` through libproc, or ``None``."""
    # Fixed system path: a library search honours DYLD_FALLBACK_LIBRARY_PATH,
    # which hosts and the test runner override.
    proc = ctypes.CDLL(_LIBPROC, use_errno=True)
    buffer = ctypes.create_string_buffer(_PATH_BUFFER_SIZE)
    written = proc.proc_pidpath(ctypes.c_int(pid), buffer, ctypes.c_uint32(len(buffer)))
    if written <= 0:
        return None
    return buffer.raw[:written].decode("utf-8", "surrogateescape")


def top_level_app_path(executable_path: str) -> PurePosixPath | None:
    """Return the outermost ``*.app`` directory in an absolute executable path."""
    path = PurePosixPath(executable_path)
    if not path.is_absolute():
        return None
    for index, part in enumerate(path.parts):
        if index and part.lower().endswith(".app") and len(part) > len(".app"):
            return PurePosixPath(*path.parts[: index + 1])
    return None


def read_app_identity(app_path: PurePosixPath) -> tuple[str, str | None] | None:
    """Read ``(CFBundleIdentifier, display name)`` from the bundle's Info.plist."""
    plist = app_path / "Contents" / "Info.plist"
    try:
        with open(plist, "rb") as handle:
            raw = handle.read(_MAX_PLIST_BYTES + 1)
        if len(raw) > _MAX_PLIST_BYTES:
            return None
        info = plistlib.loads(raw)
    except Exception:
        return None
    if not isinstance(info, dict):
        return None
    identifier = info.get("CFBundleIdentifier")
    if not isinstance(identifier, str) or not identifier:
        return None
    name = next(
        (
            info[key]
            for key in ("CFBundleDisplayName", "CFBundleName")
            if isinstance(info.get(key), str) and info[key].strip()
        ),
        app_path.stem,
    )
    return identifier, name


def make_app_resolver(
    *,
    path_of: Callable[[int], str | None] = proc_pid_path,
    identity_of: Callable[
        [PurePosixPath], tuple[str, str | None] | None
    ] = read_app_identity,
) -> AppResolver:
    """Build a pid resolver with a per-instance cache of bundle reads.

    Build one per observation pass: a browser with many helpers then reads its
    ``Info.plist`` once, and a changed bundle is re-read on the next pass.
    """
    cache: dict[PurePosixPath, tuple[str, str | None] | None] = {}

    def resolve(pid: int) -> tuple[str, str | None] | None:
        with suppress(Exception):
            executable = path_of(pid)
            app = top_level_app_path(executable) if executable else None
            if app is None:
                return None
            if app not in cache:
                cache[app] = identity_of(app)
            return cache[app]
        return None

    return resolve
