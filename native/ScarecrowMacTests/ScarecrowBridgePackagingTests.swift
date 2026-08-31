import Foundation
import XCTest
import ScarecrowMac

final class ScarecrowBridgePackagingTests: XCTestCase {
    func testBuiltAppStampsExecutableRepositoryLauncher() throws {
        let launcher = try XCTUnwrap(
            Bundle.main.object(forInfoDictionaryKey: "ScarecrowBridgeLauncher") as? String)

        XCTAssertFalse(launcher.contains("$("), "Info.plist build variable was not expanded")
        XCTAssertTrue(launcher.hasSuffix("/scripts/native_bridge_launch.sh"))
        XCTAssertTrue(FileManager.default.isExecutableFile(atPath: launcher))
    }

    func testResolvedLauncherUsesRepositoryScriptRatherThanSystemPython() throws {
        // Validate the stamped build product instead of synchronously opening
        // project.pbxproj from the sandboxed test host. That File Provider read
        // can block indefinitely and is not runtime packaging evidence.
        let stamped = try XCTUnwrap(
            Bundle.main.object(forInfoDictionaryKey: "ScarecrowBridgeLauncher") as? String)
        let command = ScarecrowBridgeConfiguration.launcherCommand(
            environment: [:],
            infoLauncher: stamped)

        XCTAssertEqual(command, [stamped])
        XCTAssertTrue(stamped.hasSuffix("/scripts/native_bridge_launch.sh"))
        XCTAssertFalse(stamped.contains("/usr/bin/python"))
    }

    func testPackagedLauncherContractUsesPrivateApplicationSupportSocket() throws {
        // Keep packaging tests hermetic. Launching the repository script from
        // the sandboxed XCTest host can leave Process.waitUntilExit blocked on
        // a File Provider open even though the launcher succeeds from the gate.
        let launcher = try XCTUnwrap(
            Bundle.main.object(forInfoDictionaryKey: "ScarecrowBridgeLauncher") as? String)
        let applicationSupport = URL(fileURLWithPath: "/private/scarecrow-test-support")

        XCTAssertEqual(
            ScarecrowBridgeConfiguration.launcherCommand(
                environment: [:],
                infoLauncher: launcher),
            [launcher])
        XCTAssertEqual(
            ScarecrowBridgeConfiguration.socketPath(
                environment: [:],
                applicationSupport: applicationSupport),
            "/private/scarecrow-test-support/Scarecrow/Runtime/native-bridge.sock")
        XCTAssertTrue(launcher.hasSuffix("/scripts/native_bridge_launch.sh"))
        XCTAssertFalse(launcher.contains("python3"))
    }
}
