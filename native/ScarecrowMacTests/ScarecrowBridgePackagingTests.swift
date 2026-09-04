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

    func testBuiltAppCarriesAnExpandedBuildStamp() throws {
        // The plist source contract only proves the token is present. This is
        // the built product, so it proves xcodebuild actually substituted it --
        // a shipped literal "$(SCARECROW_BUILD_STAMP)" would be an unanswerable
        // "which version is installed", which is the whole point of the key.
        //
        // Under the gate the value is the project default "unknown" because the
        // test build passes no stamp; only the installer build supplies one.
        // Expansion, not the particular value, is what this asserts.
        let stamp = try XCTUnwrap(
            Bundle.main.object(forInfoDictionaryKey: "ScarecrowBuildStamp") as? String)

        XCTAssertFalse(stamp.isEmpty, "build stamp is empty")
        XCTAssertFalse(stamp.contains("$("), "Info.plist build variable was not expanded")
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
