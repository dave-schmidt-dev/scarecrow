"""Exercise native gate cache and result cleanup with synthetic Xcode roots."""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests._native_defaults_fake import fake_defaults_env, install_fake_defaults
from tests.swift_source import ios_app_tests_source, member_body, shared_tests_source

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / "scripts" / "native_mvp_gate.py"

FAKE_XCODEBUILD = """#!/usr/bin/env python3
import json
import os
import pathlib
import sys
import time

args = sys.argv[1:]
def value(flag):
    return args[args.index(flag) + 1] if flag in args else None

derived = pathlib.Path(value("-derivedDataPath"))
derived.mkdir(parents=True, exist_ok=True)
sentinel = derived / "cache-sentinel"
sentinel.touch(exist_ok=True)
result = value("-resultBundlePath")
product_setting = next(
    (arg for arg in args if arg.startswith("CONFIGURATION_BUILD_DIR=")), None
)
products = (
    pathlib.Path(product_setting.partition("=")[2]) if product_setting else None
)
if products:
    products.mkdir(parents=True)
    (products / "fake-product").write_text("built")
entry = {
    "args": args,
    "derived": str(derived),
    "sentinel": sentinel.exists(),
    "result": result,
    "products": str(products) if products else None,
}
with open(os.environ["FAKE_XCODE_LOG"], "a", encoding="utf-8") as stream:
    stream.write(json.dumps(entry) + "\\n")
if result and os.environ.get("FAKE_DEFAULTS_LOG"):
    # One ordered log shared with the fake ``defaults``: a test can then prove
    # which reads of the defaults domain happened before and after a test run.
    with open(os.environ["FAKE_DEFAULTS_LOG"], "a", encoding="utf-8") as stream:
        stream.write(json.dumps({"event": "xcodebuild-test"}) + "\\n")
if result:
    pathlib.Path(result).mkdir(parents=True)
    marker = pathlib.Path(os.environ["FAKE_XCODE_RESULT_MARKER"])
    pending_marker = marker.with_suffix(f".{os.getpid()}.tmp")
    pending_marker.write_text(
        json.dumps(
            {"result": result, "products": str(products) if products else None}
        )
    )
    pending_marker.replace(marker)
if os.environ.get("FAKE_XCODE_HOLD") == "1" and result:
    active = pathlib.Path(os.environ["FAKE_XCODE_ACTIVE"])
    try:
        fd = os.open(active, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        pathlib.Path(os.environ["FAKE_XCODE_OVERLAP"]).touch()
        raise SystemExit(19)
    os.close(fd)
    pathlib.Path(os.environ["FAKE_XCODE_START_DIR"], value("-scheme")).touch()
    try:
        deadline = time.monotonic() + 15
        release = pathlib.Path(os.environ["FAKE_XCODE_RELEASE"])
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        if not release.exists():
            raise SystemExit(20)
    finally:
        active.unlink(missing_ok=True)
if os.environ.get("FAKE_XCODE_FAIL") == "1" and result:
    raise SystemExit(7)
if os.environ.get("FAKE_XCODE_FAIL_SCHEME") == value("-scheme") and result:
    raise SystemExit(7)
if os.environ.get("FAKE_XCODE_BLOCK") == "1" and result:
    while True:
        time.sleep(1)
"""

FAKE_LOCK = """import fcntl
import os
import sys

args = sys.argv[1:]
command = args[args.index("--") + 1:]
def record(event):
    with open(os.environ["FAKE_LOCK_EVENTS"], "a", encoding="utf-8") as stream:
        stream.write(event + "\\n")

with open(os.environ["FAKE_LOCK_FILE"], "a+") as lock:
    record("queued")
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    os.set_inheritable(lock.fileno(), True)
    record("acquired")
    os.execv(command[0], command)
"""


def _tree(root: Path) -> tuple[Path, Path, dict[str, str]]:
    scripts = root / "scripts"
    project = root / "native" / "ScarecrowMVP.xcodeproj"
    fake_bin = root / "fake-bin"
    temp_root = root / "scratch"
    scripts.mkdir(parents=True)
    project.mkdir(parents=True)
    (root / "native" / "ScarecrowMac").mkdir()
    (root / "native" / "ScarecrowMacTests").mkdir()
    (root / "native" / "ScarecrowMac" / "Fake.swift").touch()
    (root / "native" / "ScarecrowMacTests" / "Fake.swift").touch()
    fake_bin.mkdir()
    temp_root.mkdir()
    gate = scripts / "native_mvp_gate.py"
    shutil.copy2(GATE, gate)
    for sibling in (
        "launchservices.py",
        "native_defaults_guard.py",
        "native_gate_temp.py",
    ):
        shutil.copy2(GATE.with_name(sibling), scripts)
    install_fake_defaults(fake_bin)
    fake = fake_bin / "xcodebuild"
    fake.write_text(
        "#!" + sys.executable + "\n" + FAKE_XCODEBUILD.partition("\n")[2],
        encoding="utf-8",
    )
    fake.chmod(0o755)
    lock = fake_bin / "apple-ui-test-lock"
    lock.write_text(
        "#!" + sys.executable + "\n" + FAKE_LOCK,
        encoding="utf-8",
    )
    lock.chmod(0o755)
    log = root / "xcodebuild.jsonl"
    marker = root / "result-path.txt"
    lock_events = root / "lock-events.txt"
    xcode_start = root / "xcode-start"
    xcode_start.mkdir()
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
            "TMPDIR": str(temp_root),
            "FAKE_XCODE_LOG": str(log),
            "FAKE_XCODE_RESULT_MARKER": str(marker),
            "APPLE_UI_TEST_LOCK": str(lock),
            "FAKE_LOCK_FILE": str(root / "apple-ui-test.lockfile"),
            "FAKE_LOCK_EVENTS": str(lock_events),
            "FAKE_XCODE_START_DIR": str(xcode_start),
            "FAKE_XCODE_ACTIVE": str(root / "xcode-test-active"),
            "FAKE_XCODE_OVERLAP": str(root / "xcode-test-overlap"),
            "FAKE_XCODE_RELEASE": str(root / "release-xcode-tests"),
            **fake_defaults_env(root),
        }
    )
    return gate, log, env


def _command(gate: Path, mode: str) -> list[str]:
    if mode != "ios":
        return [sys.executable, str(gate), mode]
    # Exercise product staging directly without inventing simulator discovery.
    return [
        sys.executable,
        "-c",
        "import runpy,sys; gate=runpy.run_path(sys.argv[1]); "
        "gate['_install_signal_handlers'](); "
        "gate['run_tests']('ScarecrowiOSTests', 'platform=iOS Simulator,id=synthetic', "
        "derived_data=sys.argv[2], xcode_timeout=5)",
        str(gate),
        str(gate.parents[1] / ".build/native-ui-derived-data"),
    ]


def _run(
    gate: Path, env: dict[str, str], mode: str = "mac", *arguments: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*_command(gate, mode), *arguments],
        cwd=gate.parents[1],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )


def _entries(log: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in log.read_text().splitlines()]


@pytest.mark.parametrize("mode", ["mac", "shared", "ios"])
def test_gate_reuses_cache_per_checkout_and_keeps_results_transient(
    tmp_path: Path,
    mode: str,
) -> None:
    first_root = tmp_path / "first"
    first_gate, first_log, first_env = _tree(first_root)
    assert _run(first_gate, first_env, mode).returncode == 0
    assert _run(first_gate, first_env, mode).returncode == 0

    first_entries = _entries(first_log)
    first_cache = first_root / ".build" / "native-ui-derived-data"
    assert [entry["derived"] for entry in first_entries] == [str(first_cache)] * (
        2 if mode == "ios" else 4
    )
    assert (first_cache / "cache-sentinel").exists()
    test_entries = [row for row in first_entries if row["result"]]
    assert all(
        not any(str(arg).startswith("-only-testing:") for arg in row["args"])
        for row in test_entries
    )
    result_paths = [Path(str(row["result"])) for row in test_entries]
    assert len(result_paths) == 2
    assert all(not path.exists() for path in result_paths)
    assert len(set(result_paths)) == 2
    assert all(row["products"] is not None for row in test_entries)
    product_paths = [Path(str(row["products"])) for row in test_entries]
    assert len(product_paths) == 2
    assert all(not path.exists() for path in product_paths)
    assert all(
        product.parent == result.parent
        for product, result in zip(product_paths, result_paths, strict=True)
    )
    assert len(set(product_paths)) == 2
    assert all(path.is_relative_to(Path(first_env["TMPDIR"])) for path in product_paths)

    second_root = tmp_path / "second"
    second_gate, second_log, second_env = _tree(second_root)
    assert _run(second_gate, second_env, mode).returncode == 0
    second_cache = second_root / ".build" / "native-ui-derived-data"
    second_entries = _entries(second_log)
    assert {entry["derived"] for entry in second_entries} == {str(second_cache)}
    assert second_cache != first_cache
    assert (second_cache / "cache-sentinel").exists()
    second_products = next(
        Path(str(row["products"])) for row in second_entries if row["products"]
    )
    assert not (second_products / "fake-product").exists()


@pytest.mark.parametrize("mode", ["mac", "shared", "ios"])
def test_failed_xcodebuild_removes_result_but_preserves_cache(
    tmp_path: Path, mode: str
) -> None:
    gate, log, env = _tree(tmp_path / "failure")
    env["FAKE_XCODE_FAIL"] = "1"

    result = _run(gate, env, mode)

    cache = tmp_path / "failure" / ".build" / "native-ui-derived-data"
    test_entry = next(row for row in _entries(log) if row["result"])
    assert result.returncode != 0
    assert "COMMAND_FAILED exit=7" in result.stderr
    assert (cache / "cache-sentinel").exists()
    assert not Path(str(test_entry["result"])).exists()
    assert test_entry["products"] is not None
    products = Path(str(test_entry["products"]))
    assert products.is_relative_to(Path(env["TMPDIR"]))
    assert products.parent == Path(str(test_entry["result"])).parent
    assert not products.exists()


@pytest.mark.parametrize("mode", ["mac", "shared", "ios"])
def test_sigterm_removes_result_but_preserves_cache(tmp_path: Path, mode: str) -> None:
    gate, _log, env = _tree(tmp_path / "interrupted")
    env["FAKE_XCODE_BLOCK"] = "1"
    process = subprocess.Popen(
        _command(gate, mode),
        cwd=gate.parents[1],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        marker = Path(env["FAKE_XCODE_RESULT_MARKER"])
        deadline = time.monotonic() + 10
        while (
            not marker.exists()
            and process.poll() is None
            and time.monotonic() < deadline
        ):
            time.sleep(0.02)
        assert marker.exists(), (
            "fake xcodebuild did not reach its blocked test invocation"
        )
        paths = json.loads(marker.read_text())
        result_path = Path(paths["result"])
        product_path = Path(paths["products"])
        assert (product_path / "fake-product").exists()

        process.send_signal(signal.SIGTERM)
        stdout, stderr = process.communicate(timeout=10)

        cache = tmp_path / "interrupted" / ".build" / "native-ui-derived-data"
        assert process.returncode == 128 + signal.SIGTERM, (stdout, stderr)
        assert (cache / "cache-sentinel").exists()
        assert not result_path.exists()
        assert product_path.is_relative_to(Path(env["TMPDIR"]))
        assert product_path.parent == result_path.parent
        assert not product_path.exists()
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
            process.communicate(timeout=10)


def test_shared_and_mac_gates_serialize_same_checkout_cache(tmp_path: Path) -> None:
    root = tmp_path / "contended"
    gate, log, env = _tree(root)
    env["FAKE_XCODE_HOLD"] = "1"
    env["FAKE_XCODE_FAIL_SCHEME"] = "ScarecrowSharedTests"
    release = Path(env["FAKE_XCODE_RELEASE"])
    lock_events = Path(env["FAKE_LOCK_EVENTS"])
    overlap = Path(env["FAKE_XCODE_OVERLAP"])
    processes: list[subprocess.Popen[str]] = []

    def launch(mode: str) -> subprocess.Popen[str]:
        process = subprocess.Popen(
            _command(gate, mode),
            cwd=gate.parents[1],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        processes.append(process)
        return process

    outcomes: list[tuple[str, str]] = []
    try:
        first = launch("shared")
        deadline = time.monotonic() + 10
        first_started = Path(env["FAKE_XCODE_START_DIR"], "ScarecrowSharedTests")
        while (
            not first_started.exists()
            and first.poll() is None
            and time.monotonic() < deadline
        ):
            time.sleep(0.02)
        assert first_started.exists(), "shared gate did not enter its fake test command"

        second = launch("mac")
        deadline = time.monotonic() + 10
        while (
            (
                not lock_events.exists()
                or lock_events.read_text().splitlines().count("queued") < 2
            )
            and second.poll() is None
            and not overlap.exists()
            and time.monotonic() < deadline
        ):
            time.sleep(0.02)
        events = lock_events.read_text().splitlines() if lock_events.exists() else []
        assert events.count("queued") == 2, (
            "both modes must enter the existing lock wrapper; "
            f"overlap={overlap.exists()}"
        )
        assert events.count("acquired") == 1
        assert len(_entries(log)) == 2
        assert not overlap.exists()
    finally:
        release.touch()
        for process in processes:
            try:
                outcomes.append(process.communicate(timeout=10))
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGTERM)
                outcomes.append(process.communicate(timeout=10))

    first, second = processes
    assert first.returncode != 0 and "COMMAND_FAILED exit=7" in outcomes[0][1]
    assert second.returncode == 0, outcomes[1]
    assert lock_events.read_text().splitlines() == [
        "queued",
        "acquired",
        "queued",
        "acquired",
    ]
    assert not overlap.exists()
    cache = root / ".build" / "native-ui-derived-data"
    assert {entry["derived"] for entry in _entries(log)} == {str(cache)}


@pytest.mark.parametrize(
    "selector",
    [
        "ScarecrowMacTests/ScarecrowReviewPageTests",
        "ScarecrowMacTests/ScarecrowReviewPageTests/testExpiry",
    ],
)
def test_mac_selector_survives_lock_and_reaches_only_test_command(
    tmp_path: Path,
    selector: str,
) -> None:
    gate, log, env = _tree(tmp_path / "selected")
    result = _run(gate, env, "mac", "--only-testing", selector)
    assert result.returncode == 0, result.stderr
    entries = _entries(log)
    assert len(entries) == 2
    assert not any(arg.startswith("-only-testing:") for arg in entries[0]["args"])
    assert entries[1]["args"].count(f"-only-testing:{selector}") == 1
    assert Path(env["FAKE_LOCK_EVENTS"]).read_text().splitlines() == [
        "queued",
        "acquired",
    ]
    assert not Path(entries[1]["result"]).exists()
    assert not Path(entries[1]["products"]).exists()


def test_three_affected_suites_share_one_locked_xcode_invocation(
    tmp_path: Path,
) -> None:
    gate, log, env = _tree(tmp_path / "selected")
    selectors = [
        f"ScarecrowMacTests/{name}"
        for name in [
            "ScarecrowMacLibraryStateTests",
            "ScarecrowReviewPageTests",
            "ScarecrowParticipantMetadataTests",
        ]
    ]
    arguments = [arg for selector in selectors for arg in ("--only-testing", selector)]
    result = _run(gate, env, "mac", *arguments)
    assert result.returncode == 0, result.stderr
    commands = [entry["args"] for entry in _entries(log) if entry["result"]]
    assert len(commands) == 1
    assert [arg for arg in commands[0] if arg.startswith("-only-testing:")] == [
        f"-only-testing:{selector}" for selector in selectors
    ]
    assert Path(env["FAKE_LOCK_EVENTS"]).read_text().splitlines() == [
        "queued",
        "acquired",
    ]
    rejected = _run(gate, env, "mac", *arguments, "--only-testing", selectors[0])
    assert rejected.returncode == 2


@pytest.mark.parametrize(
    "mode,selector",
    [
        (mode, "ScarecrowMacTests/ScarecrowReviewPageTests")
        for mode in ["mac-ui", "all", "ios", "shared", "companion", "cleanup"]
    ]
    + [
        ("mac", selector)
        for selector in [
            "",
            "ScarecrowMacTests",
            "OtherTests/Class",
            "ScarecrowMacTests/*",
            "ScarecrowMacTests/../Class",
            "ScarecrowMacTests/Class/Method/extra",
            "ScarecrowMacTests/Class;echo",
            "ScarecrowMacTests/Class\n",
        ]
    ],
)
def test_selector_rejects_unsafe_or_non_headless_mac_requests(
    tmp_path: Path,
    mode: str,
    selector: str,
) -> None:
    gate, log, env = _tree(tmp_path / "invalid")
    result = subprocess.run(
        [sys.executable, str(gate), mode, "--only-testing", selector],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert "--only-testing requires mac mode" in result.stderr
    assert not log.exists()
    assert not Path(env["FAKE_LOCK_EVENTS"]).exists()


def test_shared_design_source_is_staged_as_test_resource() -> None:
    project = (ROOT / "native/ScarecrowMVP.xcodeproj/project.pbxproj").read_text()
    reference = re.search(
        r"([A-F0-9]{24}) /\* Design source fixture \*/ = \{"
        r"isa = PBXFileReference; explicitFileType = text; "
        r"path = ScarecrowShared/ScarecrowDesign.swift; sourceTree = SOURCE_ROOT; \};",
        project,
    )
    assert reference is not None
    build_file = re.search(
        r"([A-F0-9]{24}) /\* Design source in Shared Tests Resources \*/ = "
        rf"\{{isa = PBXBuildFile; fileRef = {reference[1]}; \}};",
        project,
    )
    assert build_file is not None
    resources = re.search(
        r"A00000000000000000000077 = \{isa = PBXResourcesBuildPhase;"
        r".*?files = \((.*?)\);",
        project,
    )
    assert resources is not None
    resource_ids = re.findall(r"\b[A-F0-9]{24}\b", resources[1])
    assert resource_ids.count(build_file[1]) == 1
    assert (
        "buildPhases = (A00000000000000000000073, "
        "A00000000000000000000043, A00000000000000000000077,);" in project
    )
    source = shared_tests_source()
    case = member_body(
        source,
        "func testRecordingControlUsesExplicitExpandedPresentationState() throws {",
        "\n    }",
    )
    assert (
        'Bundle(for: Self.self).url(forResource: "ScarecrowDesign", '
        'withExtension: "swift")' in case
    )
    assert "XCTUnwrap(" in case and "#filePath" not in case
    assert 'XCTAssertTrue(source.contains("public let isExpanded: Bool"))' in case
    assert 'XCTAssertTrue(source.contains("isExpanded && !isRecording"))' in case
    assert 'XCTAssertFalse(source.contains(".animation("))' in case


def test_ios_source_is_staged_as_test_resource() -> None:
    project = (ROOT / "native/ScarecrowMVP.xcodeproj/project.pbxproj").read_text()
    reference = re.search(
        r"([A-F0-9]{24}) /\* iOS source fixture \*/ = \{"
        r"isa = PBXFileReference; explicitFileType = text; "
        r"path = ScarecrowiOS/ScarecrowiOSContentView.swift; "
        r"sourceTree = SOURCE_ROOT; \};",
        project,
    )
    assert reference is not None
    build_file = re.search(
        r"([A-F0-9]{24}) /\* iOS source in iOS Tests Resources \*/ = "
        rf"\{{isa = PBXBuildFile; fileRef = {reference[1]}; \}};",
        project,
    )
    assert build_file is not None
    resources = re.search(
        r"A0000000000000000000007A = \{isa = PBXResourcesBuildPhase;"
        r".*?files = \((.*?)\);",
        project,
    )
    assert resources is not None
    resource_ids = re.findall(r"\b[A-F0-9]{24}\b", resources[1])
    assert resource_ids.count(build_file[1]) == 1
    assert (
        "buildPhases = (A00000000000000000000078, "
        "A00000000000000000000044, A0000000000000000000007A,);" in project
    )
    source = ios_app_tests_source()
    case = member_body(
        source,
        "func testIdleCaptureGuideUsesViewportFillingResponsiveLargeType() throws {",
        "\n    }",
    )
    assert (
        'Bundle(for: Self.self).url(forResource: "ScarecrowiOSContentView", '
        'withExtension: "swift")' in case
    )
    assert "XCTUnwrap(" in case and "#filePath" not in case
    for assertion in (
        "@ScaledMetric(relativeTo: .largeTitle)",
        "GeometryReader { geometry in",
        "geometry.size.width * 0.16",
        ".frame(maxWidth: .infinity, maxHeight: .infinity)",
    ):
        assert f'XCTAssertTrue(source.contains("{assertion}"))' in case
