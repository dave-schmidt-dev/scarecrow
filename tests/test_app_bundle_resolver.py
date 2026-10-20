"""Top-level app bundle resolution for helper grouping (REAL-ROUTE M5)."""

import os
import plistlib
import sys
from pathlib import PurePosixPath

import pytest

from scarecrow.app_bundle_resolver import (
    make_app_resolver,
    proc_pid_path,
    read_app_identity,
    top_level_app_path,
)

HELPER_EXECUTABLE = (
    "/Applications/Example.app/Contents/Frameworks/Example Framework.framework"
    "/Versions/1/Helpers/Example Helper.app/Contents/MacOS/Example Helper"
)


def test_helper_inside_a_bundle_resolves_to_the_outermost_app():
    assert top_level_app_path(HELPER_EXECUTABLE) == PurePosixPath(
        "/Applications/Example.app"
    )
    assert top_level_app_path("/Applications/Plain.app/Contents/MacOS/Plain") == (
        PurePosixPath("/Applications/Plain.app")
    )


@pytest.mark.parametrize(
    "path",
    [
        "/usr/bin/afplay",
        "/System/Library/Frameworks/WebKit.framework/XPCServices/x.xpc/y",
        "relative/Example.app/Contents/MacOS/x",
        "/.app/Contents/MacOS/x",
        "",
    ],
)
def test_paths_outside_an_app_bundle_do_not_group(path):
    assert top_level_app_path(path) is None


@pytest.mark.parametrize("binary", [False, True])
def test_identity_and_display_name_come_from_info_plist(tmp_path, binary):
    app = tmp_path / "Example.app"
    (app / "Contents").mkdir(parents=True)
    fmt = plistlib.FMT_BINARY if binary else plistlib.FMT_XML
    info = {"CFBundleIdentifier": "com.example", "CFBundleName": "Example Short"}
    plist = app / "Contents" / "Info.plist"
    plist.write_bytes(plistlib.dumps(info, fmt=fmt))
    assert read_app_identity(PurePosixPath(app)) == ("com.example", "Example Short")
    info["CFBundleDisplayName"] = "Example Display"
    plist.write_bytes(plistlib.dumps(info, fmt=fmt))
    assert read_app_identity(PurePosixPath(app)) == ("com.example", "Example Display")


def test_missing_or_unusable_info_plist_means_no_grouping(tmp_path):
    app = tmp_path / "Bad.app"
    assert read_app_identity(PurePosixPath(app)) is None
    (app / "Contents").mkdir(parents=True)
    plist = app / "Contents" / "Info.plist"
    plist.write_bytes(b"not a plist")
    assert read_app_identity(PurePosixPath(app)) is None
    plist.write_bytes(plistlib.dumps({"CFBundleName": "No identifier"}))
    assert read_app_identity(PurePosixPath(app)) is None
    plist.write_bytes(plistlib.dumps({"CFBundleIdentifier": "com.x"}))
    assert read_app_identity(PurePosixPath(app)) == ("com.x", "Bad")  # path stem


def test_resolver_reads_each_bundle_once_and_never_raises():
    reads = []
    paths = {1: HELPER_EXECUTABLE, 2: HELPER_EXECUTABLE, 3: "/usr/bin/afplay"}

    def identity(app):
        reads.append(app)
        return "com.example", "Example"

    def path_of(pid):
        if pid == 4:
            raise OSError("process gone")
        return paths.get(pid)

    resolve = make_app_resolver(path_of=path_of, identity_of=identity)
    assert resolve(1) == resolve(2) == ("com.example", "Example")
    assert resolve(3) is None and resolve(4) is None and resolve(5) is None
    assert reads == [PurePosixPath("/Applications/Example.app")]


@pytest.mark.skipif(sys.platform != "darwin", reason="libproc is macOS only")
def test_libproc_reports_the_running_interpreter_path_and_rejects_dead_pids():
    path = proc_pid_path(os.getpid())
    assert path is not None and path.startswith("/")
    assert proc_pid_path(2**30) is None
