import Foundation
import XCTest

final class ScarecrowBridgePackagingTests: XCTestCase {
    func testBuiltAppStampsExecutableRepositoryLauncher() throws {
        let launcher = try XCTUnwrap(
            Bundle.main.object(forInfoDictionaryKey: "ScarecrowBridgeLauncher") as? String)

        XCTAssertFalse(launcher.contains("$("), "Info.plist build variable was not expanded")
        XCTAssertTrue(launcher.hasSuffix("/scripts/native_bridge_launch.sh"))
        XCTAssertTrue(FileManager.default.isExecutableFile(atPath: launcher))
    }

    func testDebugAndReleaseUseRepositoryRelativeLauncherBuildSetting() throws {
        let project = try String(
            contentsOf: repositoryRoot
                .appendingPathComponent("native/ScarecrowMVP.xcodeproj/project.pbxproj"),
            encoding: .utf8)
        let setting = #"SCARECROW_BRIDGE_LAUNCHER = "$(SRCROOT)/../scripts/native_bridge_launch.sh";"#

        XCTAssertEqual(project.components(separatedBy: setting).count - 1, 2)
        XCTAssertFalse(project.contains("/Users/dave"))
        XCTAssertFalse(project.contains(#"SCARECROW_BRIDGE_LAUNCHER = "/usr/bin/python"#))
    }

    func testLauncherCheckUsesRepositoryVenvAndPrivateApplicationSupportSocket() throws {
        let launcher = repositoryRoot.appendingPathComponent("scripts/native_bridge_launch.sh")
        let temporaryHome = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-packaging-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: temporaryHome, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: temporaryHome) }

        let process = Process()
        process.executableURL = launcher
        process.arguments = ["--check"]
        process.environment = ["HOME": temporaryHome.path, "PATH": "/usr/bin:/bin"]
        let output = Pipe()
        process.standardOutput = output
        process.standardError = output
        try process.run()
        process.waitUntilExit()
        let text = String(decoding: output.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)

        XCTAssertEqual(process.terminationStatus, 0, text)
        XCTAssertTrue(text.contains("python=repository-venv"), text)
        XCTAssertTrue(text.contains("socket_scope=application-support"), text)
        XCTAssertTrue(text.contains("permissions=owner-only"), text)
        XCTAssertFalse(text.contains("python3"), text)
        XCTAssertFalse(text.contains("/Users/dave"), text)

        var isDirectory: ObjCBool = false
        let runtime = temporaryHome.appendingPathComponent("Library/Application Support/Scarecrow/Runtime")
        XCTAssertTrue(FileManager.default.fileExists(atPath: runtime.path, isDirectory: &isDirectory))
        XCTAssertTrue(isDirectory.boolValue)
        let permissions = try FileManager.default.attributesOfItem(atPath: runtime.path)[.posixPermissions] as? NSNumber
        XCTAssertEqual(permissions?.intValue, 0o700)
    }

    private var repositoryRoot: URL {
        URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
    }
}
