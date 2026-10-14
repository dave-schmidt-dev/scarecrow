"""Executable headless probes of the fixture ownership declarations."""

import subprocess
from pathlib import Path


def assert_fixture_scratch_ownership(source, runner, tmp_path):
    assert_packaged_framework_launch(runner, tmp_path)
    # Execute the exact compiled ownership declarations, not a Python translation.
    begin, end = "// BEGIN ROOT FIXTURE SCRATCH", "// END ROOT FIXTURE SCRATCH"
    helper = source.split(begin)[1].split(end)[0]
    assert (
        runner.split(begin)[1]
        .split(end)[0]
        .replace("private enum RootFixtureScratch", "enum RootFixtureScratch")
        == helper
    )
    boundary = (
        Path(__file__).resolve().parents[1]
        / "native/ScarecrowMacTests/ScarecrowModelsRootRenderTests.swift"
    ).read_text()
    checks = boundary.split("func testMetadataExtremesExpandedRemainReachable", 1)[
        1
    ].split("guard orderedMode", 1)[0]
    for assertion in [
        "utf8.count, 4096",
        "invalid.utf8.count, 4097",
        "f.bridge.calls.count, requests",
        "stringValue, invalid",
    ]:
        assert assertion in checks
    ownership_method = "    private func qualifyOwnedWindow() {"
    assert source.count(ownership_method) == 1
    method_start = source.index(ownership_method)
    method_end = source.index(
        "\n    /// Render the existing mounted content only.", method_start
    )
    initialization = source[method_start:method_end]
    program = tmp_path / "ownership.swift"
    program.write_text(
        "import Foundation\n"
        + helper
        + r"""
let fm = FileManager.default
let input = URL(fileURLWithPath: CommandLine.arguments[1])
try fm.createDirectory(at: input, withIntermediateDirectories: true)
let home = input.resolvingSymlinksInPath()
let root = home.appendingPathComponent(
    "Library/Containers/\(RootFixtureScratch.runnerID)/Data/tmp")
try fm.createDirectory(at: root, withIntermediateDirectories: true)
let id = UUID().uuidString, nonce = UUID().uuidString
let run = try RootFixtureScratch.initialize(temporary: root, runID: id,
                                           bundleID: RootFixtureScratch.runnerID)
let manifest = run.appendingPathComponent("runner.json")
let original = try Data(contentsOf: manifest)
let second = try RootFixtureScratch.initialize(temporary: root, runID: id,
                                              bundleID: RootFixtureScratch.runnerID)
let secondManifest = try Data(contentsOf: manifest)
precondition(second.path == run.path && secondManifest == original)
let value = run.appendingPathComponent("cases/scarecrow-mac-\(nonce)")
try fm.createDirectory(at: value, withIntermediateDirectories: false)
func valid(_ directory: URL = value, _ n: String = nonce, _ r: String = id) throws {
    try RootFixtureScratch.validateCase(directory, nonce: n, runID: r,
                                        temporary: root, home: home)
}
func rejected(_ body: () throws -> Void) {
    do { try body(); fatalError("Accepted foreign ownership") } catch {}
}
try valid()
rejected { try valid(value, UUID().uuidString) }
rejected { try valid(value, nonce, UUID().uuidString) }
rejected { try valid(home) }
rejected { _ = try RootFixtureScratch.initialize(temporary: root, runID: id,
                                                bundleID: "foreign") }
try Data("{}".utf8).write(to: manifest)
rejected { try valid() }
rejected { _ = try RootFixtureScratch.initialize(temporary: root, runID: id,
                                                bundleID: RootFixtureScratch.runnerID) }
let unchanged = try Data(contentsOf: manifest)
precondition(unchanged == Data("{}".utf8))
try original.write(to: manifest)
for key in ["run_id", "temporary_root", "bundle_id"] {
    var foreign = try JSONSerialization.jsonObject(with: original) as! [String: String]
    foreign[key] = "foreign"
    let bytes = try JSONSerialization.data(withJSONObject: foreign)
    try bytes.write(to: manifest)
    rejected { try valid() }
    rejected { _ = try RootFixtureScratch.initialize(temporary: root, runID: id,
        bundleID: RootFixtureScratch.runnerID) }
    let preserved = try Data(contentsOf: manifest)
    precondition(preserved == bytes)
}
try original.write(to: manifest)
let freshNonce = UUID().uuidString
let freshCase = run.appendingPathComponent("cases/scarecrow-mac-\(freshNonce)")
try fm.createDirectory(at: freshCase, withIntermediateDirectories: false)
try valid(freshCase, freshNonce)
let renderID = UUID().uuidString
let requestData = try JSONSerialization.data(withJSONObject:
    ["nonce": nonce, "request_id": renderID])
try RootFixtureScratch.validateRenderRequest(requestData,
    nonce: nonce, requestID: renderID)
rejected { try RootFixtureScratch.validateRenderRequest(requestData,
    nonce: freshNonce, requestID: renderID) }
rejected { try RootFixtureScratch.validateRenderRequest(requestData,
    nonce: nonce, requestID: UUID().uuidString) }
rejected { try RootFixtureScratch.validateRenderRequest(Data("[]".utf8),
    nonce: nonce, requestID: renderID) }
rejected { _ = try RootFixtureScratch.renderFile(value, requestID: "../foreign",
    suffix: "request.json") }
rejected { _ = try RootFixtureScratch.renderFile(value, requestID: renderID,
    suffix: "../foreign") }
let renderFile = try RootFixtureScratch.renderFile(value,
    requestID: renderID, suffix: "request.json")
try requestData.write(to: renderFile)
_ = try RootFixtureScratch.renderFile(value, requestID: renderID,
    suffix: "request.json")
try fm.removeItem(at: renderFile)
try fm.createSymbolicLink(at: renderFile, withDestinationURL: manifest)
rejected { _ = try RootFixtureScratch.renderFile(value, requestID: renderID,
    suffix: "request.json") }
try fm.removeItem(at: renderFile)
try fm.createDirectory(at: renderFile, withIntermediateDirectories: false)
rejected { _ = try RootFixtureScratch.renderFile(value, requestID: renderID,
    suffix: "request.json") }
try fm.removeItem(at: value)
try fm.createSymbolicLink(at: value, withDestinationURL: home)
rejected { try valid() }
try fm.removeItem(at: value)
try Data().write(to: value)
rejected { try valid() }
print("OWNERSHIP_GUARDS_AND_SAME_RUN_REUSE_PASS")
"""
    )
    program.write_text(
        program.read_text()
        + r"""
struct NSSize {
    var width: CGFloat
    var height: CGFloat
}
struct NSPoint {
    var x: CGFloat
    var y: CGFloat
}
struct FixtureFrame {
    var origin: NSPoint
    var size: NSSize
    var width: CGFloat { size.width }
    var height: CGFloat { size.height }
    var midX: CGFloat { origin.x + size.width / 2 }
    var midY: CGFloat { origin.y + size.height / 2 }
    func contains(_ other: FixtureFrame) -> Bool {
        other.origin.x >= origin.x && other.origin.y >= origin.y &&
        other.origin.x + other.width <= origin.x + width &&
        other.origin.y + other.height <= origin.y + height
    }
}
final class Window {
    let title: String
    var identifier: String?
    var isRestorable = true
    var frame: FixtureFrame
    var contentSizeInitializations = 0
    var frontOrders = 0
    init(_ title: String, width: CGFloat = 500, height: CGFloat = 400) {
        self.title = title
        frame = FixtureFrame(origin: NSPoint(x: 20, y: 30),
                             size: NSSize(width: width, height: height))
    }
    func accessibilityIdentifier() -> String? { identifier }
    func setAccessibilityIdentifier(_ value: String) { identifier = value }
    func setContentSize(_ value: NSSize) {
        frame.size = value
        contentSizeInitializations += 1
    }
    func setFrameOrigin(_ value: NSPoint) { frame.origin = value }
    func makeKeyAndOrderFront(_ sender: Any?) { frontOrders += 1 }
}
final class Application {
    let windows: [Window]
    var activations = 0
    init(_ windows: [Window]) { self.windows = windows }
    func activate(ignoringOtherApps: Bool) { activations += 1 }
}
final class FixtureScreen {
    let frame = FixtureFrame(origin: NSPoint(x: 0, y: 0),
                             size: NSSize(width: 1200, height: 900))
    var visibleFrame: FixtureFrame { frame }
}
enum NSScreen {
    static var screens: [FixtureScreen] = []
}
final class GeometryBridge {
    var recordings = 0
    func recordCaptureFollowWindowGeometry(
        screenFrame: FixtureFrame, visibleFrame: FixtureFrame, windowFrame: FixtureFrame
    ) { recordings += 1 }
}
final class Probe {
    let nonce: String
    let title: String
    let width: CGFloat
    let bridge = GeometryBridge()
    init(nonce: String, width: CGFloat) {
        self.nonce = nonce
        title = "Scarecrow Root Fixture \(nonce)"
        self.width = width
    }
"""
        + initialization
        + r"""
    func runQualification() { qualifyOwnedWindow() }
}
let windowNonce = UUID().uuidString
let ownedTitle = "Scarecrow Root Fixture \(windowNonce)"
let owned = Window(ownedTitle)
let foreign = Window("Scarecrow Root Fixture \(UUID().uuidString)")
let windows = [owned, foreign]
let NSApp = Application(windows)
NSScreen.screens = [FixtureScreen()]
let probe = Probe(nonce: windowNonce, width: 720)
probe.runQualification()
precondition(owned.identifier == "scarecrow.root.fixture.\(windowNonce)")
precondition(owned.isRestorable == false && owned.frame.width == 720)
precondition(owned.contentSizeInitializations == 1 && owned.frontOrders == 1)
precondition(
    foreign.identifier == nil && foreign.isRestorable && foreign.frame.width == 500
)
precondition(NSApp.activations == 1 && probe.bridge.recordings == 1)
owned.frame.size.width = 1040
probe.runQualification()
precondition(owned.frame.width == 1040 && owned.contentSizeInitializations == 1)
precondition(owned.frontOrders == 1 && NSApp.activations == 1)
precondition(probe.bridge.recordings == 1)
"""
    )
    result = subprocess.run(
        ["/usr/bin/swift", str(program), str(tmp_path / "home")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OWNERSHIP_GUARDS_AND_SAME_RUN_REUSE_PASS" in result.stdout


def assert_preference_cleanup(ui):
    """Prove exact-domain cleanup with mocked preferences."""
    import plistlib
    from types import SimpleNamespace

    import pytest

    nonce = "8C7B6D98-9950-4E74-A4EC-655EDBE7F6F0"
    domain = "ScarecrowRootUI." + nonce
    absent = f"Error: Domain '{domain}' not found."
    calls = []

    def execute(results):
        iterator = iter(results)

        def run(command, **kwargs):
            calls.append(command)
            assert command == ["/usr/bin/defaults", command[1], domain] + (
                ["-"] if command[1] == "export" else []
            )
            assert command[1] in {"delete", "export"}
            assert kwargs["timeout"] == 10 and kwargs["env"]["LC_ALL"] == "C"
            code, error, *output = next(iterator)
            return SimpleNamespace(
                returncode=code, stderr=error, stdout=output[0] if output else ""
            )

        return run

    assert (
        ui.cleanup_fixture_preferences(nonce, execute=execute([(0, ""), (1, absent)]))
        == "deleted"
    )
    assert (
        ui.cleanup_fixture_preferences(
            nonce, execute=execute([(1, absent), (1, absent)])
        )
        == "already_absent"
    )
    assert [command[1] for command in calls] == ["delete", "export", "delete", "export"]
    for deleted, status in [(0, "deleted"), (1, "already_absent")]:
        for output in [
            plistlib.dumps({}, fmt=fmt).decode("utf-8") for fmt in [plistlib.FMT_XML]
        ]:
            error = "" if deleted == 0 else absent
            assert (
                ui.cleanup_fixture_preferences(
                    nonce, execute=execute([(deleted, error), (0, "", output)])
                )
                == status
            )
    empty = plistlib.dumps({}).decode("utf-8")
    populated = plistlib.dumps({"foreign": "value"}).decode("utf-8")
    for results in [
        [(0, ""), (0, "", populated)],
        [(0, ""), (0, "", empty.replace("<dict/>", "<dict><unknown/></dict>"))],
        [(0, ""), (0, "", plistlib.dumps([]).decode("utf-8"))],
        [(0, ""), (0, "permission denied", empty)],
        [(0, ""), (1, "permission denied", empty)],
        [(0, ""), (0, "permission denied", "{}")],
        [(0, ""), (1, "permission denied", "{}")],
        [(0, ""), (1, "Error: Domain 'foreign' not found.", "{}")],
        *[
            [(0, ""), (0, "", output)]
            for output in [
                '{"foreign": "value"}',
                "{ key = value; }",
                "[]",
                "null",
                "{",
                "",
                '"{}"',
                "{}",
                "{\n}\n",
                "<?xml version='1.0'?><plist><dict>",
            ]
        ],
        [(1, "permission denied")],
        [(0, ""), (0, "")],
        [(1, "Error: Domain 'foreign' not found.")],
    ]:
        with pytest.raises(RuntimeError):
            ui.cleanup_fixture_preferences(nonce, execute=execute(results))
    before = len(calls)
    for invalid in ["../foreign", nonce.lower()]:
        with pytest.raises(ValueError):
            ui.cleanup_fixture_preferences(invalid, execute=execute([]))
    assert len(calls) == before


def assert_gate_preference_failure(ui, gate, fail_test, tmp_path):
    """Cleanup failure preserves the runtime cause and rejects a green gate."""
    from unittest.mock import patch

    import pytest

    with patch.object(
        ui, "collect_run_evidence", return_value=["causal preference cleanup failed"]
    ):
        with pytest.raises(SystemExit, match="causal UI unavailable"):
            gate(fail_test)
        with pytest.raises(SystemExit, match="causal preference cleanup failed"):
            gate(lambda command, **kwargs: None)


def assert_project_test_signing(project, *commands):
    """Bind synthetic targets and both gate commands to the existing Mac team."""
    import re

    from tests._native_mvp_contract_support import configuration_settings

    production = configuration_settings(project, "A00000000000000000000097")
    assert "DEVELOPMENT_TEAM = 4CJ49V6QHW;" in production
    assert "CODE_SIGN_STYLE = Automatic;" in production
    required = (
        'CODE_SIGN_IDENTITY = "Apple Development";',
        "DEVELOPMENT_TEAM = 4CJ49V6QHW;",
        "CODE_SIGN_STYLE = Automatic;",
        "CODE_SIGNING_ALLOWED = YES;",
        "CODE_SIGNING_REQUIRED = YES;",
    )
    for identifier in (
        "B00000000000000000000017",
        "B00000000000000000000018",
        "B00000000000000000000019",
        "B0000000000000000000001A",
    ):
        matches = re.findall(
            rf"^\s*{identifier} = \{{isa = XCBuildConfiguration; "
            r"buildSettings = \{(.*?)\}; name = (?:Debug|Release); \};$",
            project,
            re.MULTILINE,
        )
        assert len(matches) == 1, (
            f"Missing or ambiguous synthetic configuration {identifier}"
        )
        settings = matches[0]
        assert all(value in settings for value in required)
        if identifier in ("B00000000000000000000019", "B0000000000000000000001A"):
            assert "GCC_GENERATE_DEBUGGING_SYMBOLS = NO;" in settings
            assert "ENABLE_TESTABILITY = YES;" in settings
            assert 'SWIFT_OPTIMIZATION_LEVEL = "-Onone";' in settings
        else:
            assert "GCC_GENERATE_DEBUGGING_SYMBOLS" not in settings
    forbidden = (
        "CODE_SIGN_IDENTITY=-",
        "DEVELOPMENT_TEAM=",
        "CODE_SIGN_STYLE=Manual",
        "-allowProvisioningUpdates",
        "-allowProvisioningDeviceRegistration",
    )
    assert not any(value in command for command in commands for value in forbidden)


def assert_prospective_runner_temp(ui, tmp_path, monkeypatch):
    """Host derives only the exact identity; Runner validates its protected ancestry."""
    import plistlib
    from pathlib import Path

    import pytest

    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    runner = tmp_path / "runner.app"
    info = runner / "Contents/Info.plist"
    info.parent.mkdir(parents=True)
    identity = "com.zerodelta.scarecrow.mac.project-root-ui-tests.xctrunner"
    info.write_bytes(plistlib.dumps({"CFBundleIdentifier": identity}))
    assert (
        ui.runner_temp_root(runner)
        == home / "Library/Containers" / identity / "Data/tmp"
    )
    assert not home.exists()
    info.write_bytes(plistlib.dumps({"CFBundleIdentifier": "foreign.runner"}))
    with pytest.raises(SystemExit, match="identity mismatch"):
        ui.runner_temp_root(runner)


def assert_packaged_framework_launch(runner, tmp_path):
    """Execute the exact fixture-only selector and reject missing/redirected bundles."""
    begin = "// BEGIN PACKAGED FRAMEWORK LAUNCH"
    end = "// END PACKAGED FRAMEWORK LAUNCH"
    helper = runner.split(begin)[1].split(end)[0]
    assert (
        "application.launchEnvironment.merge(try "
        "RootFixturePackagedFramework.environment(for: url))" in runner
    )
    program = tmp_path / "packaged-framework.swift"
    program.write_text(
        "import Foundation\n"
        + helper
        + r"""
let fm = FileManager.default
let input = URL(fileURLWithPath: CommandLine.arguments[1])
try fm.createDirectory(at: input, withIntermediateDirectories: true)
let root = input.resolvingSymlinksInPath()
let application = root.appendingPathComponent("ScarecrowMacUIFixture.app")
let frameworks = application.appendingPathComponent("Contents/Frameworks")
let binary = frameworks.appendingPathComponent(
    "ScarecrowShared.framework/Versions/A/ScarecrowShared")
func rejected(_ body: () throws -> Void) {
    do {
        try body(); fatalError("Accepted unowned or unavailable packaged framework")
    } catch {}
}
rejected { _ = try RootFixturePackagedFramework.environment(for: application) }
try fm.createDirectory(at: binary.deletingLastPathComponent(),
                       withIntermediateDirectories: true)
try Data("owned synthetic file; not executed".utf8).write(to: binary)
let actual = try RootFixturePackagedFramework.environment(for: application)
precondition(actual == ["DYLD_FRAMEWORK_PATH": frameworks.path,
                       "__XPC_DYLD_FRAMEWORK_PATH": frameworks.path])
precondition(actual.count == 2)
var launch = ["SCARECROW_UI_NONCE": "owned", "DYLD_FRAMEWORK_PATH": root.path]
launch.merge(actual) { _, packaged in packaged }
precondition(launch["SCARECROW_UI_NONCE"] == "owned")
precondition(launch["DYLD_FRAMEWORK_PATH"] == frameworks.path)
rejected { _ = try RootFixturePackagedFramework.environment(for: root) }
let foreign = root.appendingPathComponent("foreign")
try fm.createDirectory(at: foreign, withIntermediateDirectories: true)
let external = foreign.appendingPathComponent("ScarecrowShared")
try Data("foreign synthetic file".utf8).write(to: external)
try fm.removeItem(at: binary)
try fm.createSymbolicLink(at: binary, withDestinationURL: external)
rejected { _ = try RootFixturePackagedFramework.environment(for: application) }
try fm.removeItem(at: binary)
try fm.createDirectory(at: binary, withIntermediateDirectories: false)
rejected { _ = try RootFixturePackagedFramework.environment(for: application) }
try fm.removeItem(at: frameworks)
try fm.createSymbolicLink(at: frameworks, withDestinationURL: foreign)
rejected { _ = try RootFixturePackagedFramework.environment(for: application) }
print("PACKAGED_FRAMEWORK_GUARDS_PASS")
"""
    )
    completed = subprocess.run(
        ["swift", str(program), str(tmp_path / "packaged-probe")],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0, completed.stderr
    assert "PACKAGED_FRAMEWORK_GUARDS_PASS" in completed.stdout


def transport_export(ui, output, run_id, temporary, product):
    """Model the installed 0.4.0 exporter using bounded synthetic mounted pixels."""
    import base64
    import hashlib
    import json
    import uuid
    from types import SimpleNamespace

    exported = output / "attachments"
    groups, nodes = [], []
    for index, case in enumerate(ui.CASES):
        nonce, request = str(uuid.uuid4()).upper(), str(uuid.uuid4()).upper()
        prefix = f"cases/scarecrow-mac-{nonce}/"
        runner = "com.zerodelta.scarecrow.mac.project-root-ui-tests.xctrunner"
        scratch = temporary / f"scarecrow-mac-ui-{run_id}"
        record = dict(
            nonce=nonce,
            case=case,
            directory=str(scratch / prefix.rstrip("/")),
            completed=True,
            pid=654321,
            process_start=[1, 2],
        )
        audit = dict(
            nonce=nonce,
            pid=654321,
            bundle_id=ui.FIXTURE_ID,
            executable=str(product / "Contents/MacOS/ScarecrowMacUIFixture"),
            synthetic=True,
            forbidden_commands=[],
        )
        from tests.test_native_mac_ui_recordings_evidence import synthetic_records_audit

        audit.update(synthetic_records_audit(case))
        image = f"render-{request}.0.png"
        objects = {
            "runner.json": dict(
                run_id=run_id, temporary_root=str(temporary), bundle_id=runner
            ),
            f"ownership/{nonce}.json": record,
            prefix + "audit.json": audit,
            prefix + f"render-{request}.request.json": dict(
                nonce=nonce, request_id=request
            ),
            prefix + f"render-{request}.response.json": dict(
                nonce=nonce,
                request_id=request,
                capture_kind="mounted-view-content",
                root_title=f"Scarecrow Root Fixture {nonce}",
                images=[dict(file=image, width=1, height=1, is_root=True)],
            ),
        }
        files = {path: json.dumps(value).encode() for path, value in objects.items()}
        files[prefix + image] = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        )
        attachments, entries = [], []

        def attach(name, data, attachments=attachments):
            filename = str(uuid.uuid4()).upper()
            (exported / filename).write_bytes(data)
            attachments.append(
                dict(
                    exportedFileName=filename,
                    suggestedHumanReadableName=name,
                    configurationName="Test Scheme Action",
                    deviceName="My Mac",
                    deviceId="synthetic",
                    isAssociatedWithFailure=False,
                )
            )

        for path, data in files.items():
            token = str(uuid.uuid4()).upper()
            attach(f"scarecrow.payload.{token}.{path.rsplit('.', 1)[-1]}", data)
            entries.append(
                dict(
                    path=path,
                    token=token,
                    size=len(data),
                    sha256=hashlib.sha256(data).hexdigest(),
                )
            )
        binding = dict(v=1, run_id=run_id, nonce=nonce, case=case)
        for kind, body in [
            ("manifest", dict(files=entries)),
            (
                "cleanup",
                dict(
                    case_removed=True,
                    run_removed=index == len(ui.CASES) - 1,
                    fixture_terminated=True,
                    errors=[],
                ),
            ),
        ]:
            attach(
                f"scarecrow.transport.{run_id}.{case}.{nonce}.{kind}_0_{str(uuid.uuid4()).upper()}.json",
                json.dumps(dict(binding, kind=kind, **body)).encode(),
            )
        identifier = f"ScarecrowMacRootFlowUITests/{case}()"
        groups.append(dict(testIdentifier=identifier, attachments=attachments))
        nodes.append(
            dict(nodeType="Test Case", nodeIdentifier=identifier, result="Passed")
        )
    (exported / "manifest.json").write_text(json.dumps(groups))
    results = json.dumps(dict(testNodes=nodes))
    return groups, results, SimpleNamespace


def assert_attachment_transport(ui, tmp_path, monkeypatch):
    """Reject corrupt exports without touching protected Runner paths."""
    import hashlib
    import json
    import uuid
    from pathlib import Path

    run_id = str(uuid.uuid4()).upper()
    temporary = tmp_path / "protected-runner"
    product = tmp_path / "ScarecrowMacUIFixture.app"
    scratch = temporary / f"scarecrow-mac-ui-{run_id}"
    calls = []
    monkeypatch.setattr(
        ui,
        "cleanup_fixture_preferences",
        lambda nonce: calls.append(nonce) or "deleted",
    )
    original_open = Path.open

    def guarded_open(path, *args, **kwargs):
        assert not path.is_relative_to(temporary), "Root accessed Runner container"
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    original_stat = Path.stat

    def guarded_stat(path, *args, **kwargs):
        if path.is_relative_to(temporary):
            raise PermissionError("observable protected Runner filesystem denial")
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", guarded_stat)

    def scenario(kind):
        output = tmp_path / kind
        output.mkdir()

        def execute(command, **kwargs):
            assert kwargs == dict(capture_output=True, text=True, timeout=60)
            if "export" in command:
                assert command[-2:] == ["--filter", "scarecrow.*"]
                groups, results, result_type = transport_export(
                    ui, output, run_id, temporary, product
                )
                exported = output / "attachments"
                a = groups[0]["attachments"]
                manifest_path = exported / a[-2]["exportedFileName"]
                body = json.loads(manifest_path.read_bytes())
                entry = body["files"][1]
                payload_path = exported / a[1]["exportedFileName"]
                if kind == "missing":
                    a.pop()
                elif kind == "foreign":
                    body["files"][0]["path"] = "../foreign.json"
                elif kind == "identity":
                    body["run_id"] = str(uuid.uuid4()).upper()
                elif kind == "digest":
                    entry["sha256"] = "0" * 64
                elif kind == "unfinished":
                    record = json.loads(payload_path.read_bytes())
                    record["completed"] = False
                    data = json.dumps(record).encode()
                    payload_path.write_bytes(data)
                    entry.update(
                        size=len(data), sha256=hashlib.sha256(data).hexdigest()
                    )
                elif kind in {"cleanup", "run-cleanup"}:
                    cleanup_path = exported / a[-1]["exportedFileName"]
                    cleanup = json.loads(cleanup_path.read_bytes())
                    if kind == "cleanup":
                        cleanup["errors"] = ["permission denied"]
                    else:
                        cleanup["case_removed"] = False
                    cleanup_path.write_text(json.dumps(cleanup))
                elif kind == "redirected":
                    foreign = output / "foreign"
                    foreign.write_bytes(payload_path.read_bytes())
                    payload_path.unlink()
                    payload_path.symlink_to(foreign)
                elif kind == "oversized":
                    payload_path.write_bytes(b"x" * (8 * 1024 * 1024 + 1))
                elif kind == "export-path":
                    a[0]["exportedFileName"] = "../foreign"
                elif kind == "test-identity":
                    groups[0]["testIdentifier"] = "Foreign/test()"
                elif kind == "export-suffix":
                    a[-2]["suggestedHumanReadableName"] += ".foreign"
                elif kind == "export-uuid":
                    name = a[-2]["suggestedHumanReadableName"]
                    a[-2]["suggestedHumanReadableName"] = (
                        name.split("_0_")[0] + "_0_" + "-" * 36 + ".json"
                    )
                elif kind == "duplicate-envelope":
                    duplicate = dict(
                        a[-2], exportedFileName=str(uuid.uuid4()) + ".json"
                    )
                    (exported / duplicate["exportedFileName"]).write_bytes(
                        manifest_path.read_bytes()
                    )
                    a.append(duplicate)
                elif kind == "envelope-case":
                    body["case"] = ui.CASES[1]
                elif kind == "envelope-nonce":
                    body["nonce"] = str(uuid.uuid4()).upper()
                manifest_path.write_text(json.dumps(body))
                (exported / "manifest.json").write_text(json.dumps(groups))
                execute.results = results
                execute.result_type = result_type
                return result_type(returncode=0, stdout="synthetic export", stderr="")
            return execute.result_type(returncode=0, stdout=execute.results, stderr="")

        monkeypatch.setattr(ui.subprocess, "run", execute)
        errors = ui.collect_run_evidence(
            scratch,
            output,
            run_id=run_id,
            temporary=temporary,
            product=product,
        )
        return errors, output

    errors, output = scenario("valid")
    assert errors == [] and len(calls) == len(ui.CASES)
    ownership = list((output / "scratch-evidence/ownership").glob("*.json"))
    assert len(ownership) == len(ui.CASES)
    for kind in [
        "missing",
        "foreign",
        "identity",
        "digest",
        "unfinished",
        "cleanup",
        "run-cleanup",
        "redirected",
        "oversized",
        "export-path",
        "test-identity",
        "export-suffix",
        "export-uuid",
        "duplicate-envelope",
        "envelope-case",
        "envelope-nonce",
    ]:
        errors, _ = scenario(kind)
        assert errors, kind
