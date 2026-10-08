import AppKit
import Darwin
import XCTest

// BEGIN ROOT FIXTURE SCRATCH
/// Same Foundation-only ownership rules compile in the host and test runner.
private enum RootFixtureScratch {
    static let runnerID = "com.zerodelta.scarecrow.mac.project-root-ui-tests.xctrunner"
    static func require(_ condition: Bool, _ reason: String) throws {
        if !condition { throw NSError(domain: "RootFixtureScratch", code: 1,
            userInfo: [NSLocalizedDescriptionKey: reason]) }
    }
    static func directory(_ url: URL) throws {
        var isDirectory: ObjCBool = false
        let resolved = url.resolvingSymlinksInPath().path
        try require(resolved == url.path, "Noncanonical directory: \(url.path) -> \(resolved)")
        try require(FileManager.default.fileExists(atPath: url.path, isDirectory: &isDirectory),
                    "Missing directory: \(url.path)")
        try require(isDirectory.boolValue, "Not a directory: \(url.path)")
    }
    static func identity(_ run: URL, temporary: URL, runID: String) throws {
        let file = run.appendingPathComponent("runner.json")
        try require(file.resolvingSymlinksInPath().path == file.path, "Symlink manifest")
        let value = try JSONSerialization.jsonObject(with: Data(contentsOf: file)) as? [String: String]
        try require(value == ["run_id": runID, "temporary_root": temporary.path,
                              "bundle_id": runnerID], "Foreign runner manifest")
    }
    static func initialize(temporary: URL, runID: String, bundleID: String) throws -> URL {
        try require(UUID(uuidString: runID)?.uuidString == runID && bundleID == runnerID,
                    "Invalid run or runner identity")
        try directory(temporary)
        let run = temporary.appendingPathComponent("scarecrow-mac-ui-\(runID)")
        let fm = FileManager.default
        if fm.fileExists(atPath: run.path) {
            try directory(run); try identity(run, temporary: temporary, runID: runID)
            for child in ["ownership", "renders", "cases"] {
                try directory(run.appendingPathComponent(child))
            }
        } else {
            try require(run.resolvingSymlinksInPath().path == run.path, "Symlink run")
            try fm.createDirectory(at: run, withIntermediateDirectories: false)
            for child in ["ownership", "renders", "cases"] {
                try fm.createDirectory(at: run.appendingPathComponent(child), withIntermediateDirectories: false)
            }
            let value = ["run_id": runID, "temporary_root": temporary.path, "bundle_id": runnerID]
            try JSONSerialization.data(withJSONObject: value).write(
                to: run.appendingPathComponent("runner.json"), options: .atomic)
        }
        return run
    }
    static func validateCase(_ value: URL, nonce: String, runID: String, temporary: URL,
                             home: URL = FileManager.default.homeDirectoryForCurrentUser) throws {
        let expected = home.appendingPathComponent("Library/Containers/\(runnerID)/Data/tmp")
        try require(temporary.path == expected.path && UUID(uuidString: runID)?.uuidString == runID &&
                    UUID(uuidString: nonce)?.uuidString == nonce, "Invalid case root or identity")
        try directory(temporary)
        let run = temporary.appendingPathComponent("scarecrow-mac-ui-\(runID)")
        let cases = run.appendingPathComponent("cases")
        try directory(run); try directory(cases)
        try identity(run, temporary: temporary, runID: runID)
        try require(value.path == cases.appendingPathComponent("scarecrow-mac-\(nonce)").path,
                    "Foreign case ancestry")
        try directory(value)
    }
    static func renderFile(_ directory: URL, requestID: String, suffix: String) throws -> URL {
        try self.directory(directory)
        let suffixes = ["request.json", "response.json"] + (0..<8).map { "\($0).png" }
        try require(UUID(uuidString: requestID)?.uuidString == requestID && suffixes.contains(suffix),
                    "Invalid render request or suffix")
        let file = directory.appendingPathComponent("render-\(requestID).\(suffix)")
        try require(file.resolvingSymlinksInPath().path == file.path, "Symlink render file")
        if FileManager.default.fileExists(atPath: file.path) {
            let values = try file.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey])
            try require(values.isRegularFile == true && values.isSymbolicLink != true,
                        "Render evidence is not a regular file")
        }
        return file
    }
    static func validateRenderRequest(_ data: Data, nonce: String, requestID: String) throws {
        try require(data.count <= 4096 && UUID(uuidString: nonce)?.uuidString == nonce &&
                    UUID(uuidString: requestID)?.uuidString == requestID,
                    "Invalid render identity or oversized request")
        let value = try JSONSerialization.jsonObject(with: data) as? [String: String]
        try require(value == ["nonce": nonce, "request_id": requestID], "Foreign render request")
    }
}
// END ROOT FIXTURE SCRATCH

// BEGIN PACKAGED FRAMEWORK LAUNCH
/// Fixture-only hypothesis: prefer the signed framework packaged with this app.
private enum RootFixturePackagedFramework {
    static func environment(for application: URL) throws -> [String: String] {
        let frameworks = application.appendingPathComponent("Contents/Frameworks")
        let binary = frameworks.appendingPathComponent(
            "ScarecrowShared.framework/Versions/A/ScarecrowShared")
        guard application.lastPathComponent == "ScarecrowMacUIFixture.app",
              application.resolvingSymlinksInPath().path == application.path,
              frameworks.resolvingSymlinksInPath().path == frameworks.path,
              binary.resolvingSymlinksInPath().path == binary.path else {
            throw NSError(domain: "RootFixturePackagedFramework", code: 1)
        }
        let directory = try frameworks.resourceValues(forKeys: [.isDirectoryKey])
        let file = try binary.resourceValues(forKeys: [.isRegularFileKey])
        guard directory.isDirectory == true, file.isRegularFile == true,
              FileManager.default.isReadableFile(atPath: binary.path) else {
            throw NSError(domain: "RootFixturePackagedFramework", code: 2)
        }
        return ["DYLD_FRAMEWORK_PATH": frameworks.path,
                "__XPC_DYLD_FRAMEWORK_PATH": frameworks.path]
    }
}
// END PACKAGED FRAMEWORK LAUNCH

/// External automation of the real root. No installed production app is targeted.
@MainActor
final class ScarecrowMacRootFlowUITests: XCTestCase {
    private var app: XCUIApplication?
    private var nonce = ""
    private var directory: URL?
    private var receiptFile: URL?
    var fixtureNonce: String { nonce }
    func fixtureDirectory() throws -> URL { try XCTUnwrap(directory) }
    // AppKit may expose the fixture window as Window or Dialog.
    private var window: XCUIElement {
        app!.descendants(matching: .any).matching(NSPredicate(
            format: "(elementType == %@ OR elementType == %@) AND title == %@",
            NSNumber(value: XCUIElement.ElementType.window.rawValue),
            NSNumber(value: XCUIElement.ElementType.dialog.rawValue),
            "Scarecrow Root Fixture \(nonce)")).firstMatch
    }
    private var path: XCUIElement { window.textFields["models.gguf.path"] }
    private let explanation = "Refresh checks readiness without loading or downloading models. Saved GGUF references do not activate models or change work already in progress."

    @MainActor
    override func tearDown() async throws {
        app?.terminate()
        let terminated = app == nil || app?.state == .notRunning
        app = nil
        defer { directory = nil; receiptFile = nil; nonce = "" }
        if let directory, let receiptFile {
            XCTAssertTrue(terminated, "Owned fixture remained running during evidence retention")
            try RootFixtureScratch.require(terminated, "Owned fixture termination not confirmed")
            let env = ProcessInfo.processInfo.environment
            let runID = try XCTUnwrap(env["SCARECROW_UI_RUN_ID"])
            let temporary = FileManager.default.temporaryDirectory.resolvingSymlinksInPath()
            // Foundation home is sandbox-relative in Runner; passwd names the account home.
            let ownerDirectory = try XCTUnwrap(getpwuid(getuid())?.pointee.pw_dir)
            let ownerHome = URL(fileURLWithPath: String(cString: ownerDirectory)).standardizedFileURL
            try RootFixtureEvidence.finish(test: self, directory: directory, receipt: receiptFile, nonce: nonce) {
                try RootFixtureScratch.validateCase(directory, nonce: self.nonce, runID: runID,
                                                     temporary: temporary, home: ownerHome)
            }
            UserDefaults(suiteName: "ScarecrowRootUI.\(nonce)")?.removePersistentDomain(forName: "ScarecrowRootUI.\(nonce)")
        }
        try await super.tearDown()
    }
    func launch(destination: String = "settings", scenario: String? = nil,
                extremes: Bool = false) throws {
        continueAfterFailure = false
        let env = ProcessInfo.processInfo.environment
        let product = try XCTUnwrap(env["SCARECROW_UI_FIXTURE_APP"], "Gate must supply exact built fixture URL")
        let url = URL(fileURLWithPath: product).standardizedFileURL
        XCTAssertEqual(url.lastPathComponent, "ScarecrowMacUIFixture.app")
        XCTAssertEqual(Bundle(url: url)?.bundleIdentifier, "com.zerodelta.scarecrow.mac.root-ui-fixture")
        let cache = try XCTUnwrap(env["SCARECROW_UI_DERIVED_DATA"])
        XCTAssertTrue(url.path.hasPrefix(URL(fileURLWithPath: cache).standardizedFileURL.path + "/"))
        nonce = UUID().uuidString
        let temporary = FileManager.default.temporaryDirectory.resolvingSymlinksInPath()
        let runID = try XCTUnwrap(UUID(uuidString: try XCTUnwrap(env["SCARECROW_UI_RUN_ID"]))).uuidString
        XCTAssertEqual(Bundle.main.bundleIdentifier, "com.zerodelta.scarecrow.mac.project-root-ui-tests.xctrunner")
        print("SCARECROW_UI_RUNNER_TMP_OBSERVED", Bundle.main.bundleIdentifier!, temporary.path, runID)
        XCTAssertEqual(temporary.path, env["SCARECROW_UI_EXPECTED_TMP"], "Actual runner temp domain differs from preflight")
        let scratch = try RootFixtureScratch.initialize(temporary: temporary, runID: runID,
                                                        bundleID: Bundle.main.bundleIdentifier!)
        let cases = scratch.appendingPathComponent("cases")
        let directory = cases.appendingPathComponent("scarecrow-mac-\(nonce)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false)
        self.directory = directory
        // Launch by validated URL, never by the production/shared bundle identity.
        let application = XCUIApplication(url: url); app = application
        application.launchEnvironment = ["SCARECROW_UI_NONCE": nonce,
            "SCARECROW_UI_CASE_DIR": directory.path,
            "SCARECROW_UI_RUN_ID": runID, "SCARECROW_UI_RUNNER_TMP": temporary.path,
            "SCARECROW_UI_DESTINATION": destination,
            "SCARECROW_UI_EXTREMES": extremes ? "1" : "0"]
        if let scenario { application.launchEnvironment["SCARECROW_UI_SCENARIO"] = scenario }
        application.launchEnvironment.merge(try RootFixturePackagedFramework.environment(for: url)) { _, packaged in packaged }
        let receipts = scratch.appendingPathComponent("ownership")
        XCTAssertEqual(receipts.path, env["SCARECROW_UI_RECEIPT_DIR"])
        XCTAssertEqual(scratch.appendingPathComponent("renders").path, env["SCARECROW_UI_RENDER_DIR"])
        receiptFile = receipts.appendingPathComponent(nonce + ".json")
        try writeReceipt(completed: false)
        application.launch()
        XCTAssertTrue(window.waitForExistence(timeout: 10), "Owned fixture window absent")
        XCTAssertEqual(application.windows.count, 1, "Unexpected host window")
        let receipt = try audit()
        XCTAssertEqual(receipt["nonce"] as? String, nonce)
        XCTAssertEqual(receipt["bundle_id"] as? String, "com.zerodelta.scarecrow.mac.root-ui-fixture")
        let executable = URL(fileURLWithPath: try XCTUnwrap(receipt["executable"] as? String)).resolvingSymlinksInPath()
        let expectedExecutable = url.appendingPathComponent("Contents/MacOS/ScarecrowMacUIFixture").resolvingSymlinksInPath()
        XCTAssertEqual(executable.path, expectedExecutable.path)
        let pid = try XCTUnwrap(receipt["pid"] as? Int32)
        var info = proc_bsdinfo()
        let count = withUnsafeMutableBytes(of: &info) {
            proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, $0.baseAddress, Int32($0.count))
        }
        XCTAssertEqual(count, Int32(MemoryLayout<proc_bsdinfo>.size))
        var ownership = try JSONSerialization.jsonObject(with: Data(contentsOf: try XCTUnwrap(receiptFile))) as! [String: Any]
        ownership["pid"] = pid; ownership["process_start"] = [info.pbi_start_tvsec, info.pbi_start_tvusec]
        try JSONSerialization.data(withJSONObject: ownership).write(to: try XCTUnwrap(receiptFile), options: .atomic)
        print("SCARECROW_XCUI_FIXTURE_OBSERVED", nonce, pid, url.path)
        attach("bootstrap")
        for id in ["scarecrow.nav.capture", "scarecrow.nav.recordings", "scarecrow.nav.settings"] {
            require(element(id), id)
        }
        print("SCARECROW_XCUI_NAVIGATION_REACHABILITY_QUALIFIED", nonce)
    }
    func writeReceipt(completed: Bool) throws {
        let cases = ["testRootNavigationDraftAndSavedReference", "testRootHelpFocusRecovery",
                     "testRootExpandedMetadataReachability", "testRootMetadataDraftRetry",
                     "testRootVoiceDraftRetry", "testRootLegacyRecoverySuccess",
                     "testRootLegacyRecoveryRefusal"]
        let method = try XCTUnwrap(cases.first { name.contains($0) })
        var body = (try? JSONSerialization.jsonObject(with: Data(contentsOf: try XCTUnwrap(receiptFile))) as? [String: Any]) ?? [:]
        body.merge( ["nonce": nonce, "directory": try XCTUnwrap(directory).path,
                                  "case": method, "completed": completed]) { _, new in new }
        try JSONSerialization.data(withJSONObject: body).write(to: try XCTUnwrap(receiptFile), options: .atomic)
    }
    func audit() throws -> [String: Any] {
        let file = try XCTUnwrap(directory).appendingPathComponent("audit.json")
        let predicate = NSPredicate { _, _ in FileManager.default.fileExists(atPath: file.path) }
        XCTAssertEqual(XCTWaiter.wait(for: [XCTNSPredicateExpectation(predicate: predicate, object: nil)], timeout: 5), .completed)
        let value = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: file)) as? [String: Any])
        XCTAssertEqual(value["synthetic"] as? Bool, true)
        XCTAssertEqual((value["forbidden_commands"] as? [String])?.count, 0)
        return value
    }
    private func element(_ id: String) -> XCUIElement { window.descendants(matching: .any)[id] }
    func appElement(_ id: String) -> XCUIElement { app!.descendants(matching: .any)[id] }
    func appElement(label: String) -> XCUIElement {
        app!.descendants(matching: .any).matching(NSPredicate(format: "label == %@", label)).firstMatch
    }
    func appMenuItem(title: String) -> XCUIElement {
        app!.menuItems.matching(NSPredicate(format: "title == %@", title)).firstMatch
    }
    func firstAppScrollView() -> XCUIElement { app!.scrollViews.firstMatch }
    func appText(containing value: String) -> XCUIElement {
        app!.descendants(matching: .any).matching(
            NSPredicate(format: "label CONTAINS %@ OR value CONTAINS %@", value, value)).firstMatch
    }
    func require(_ item: XCUIElement, _ name: String) {
        XCTAssertTrue(item.waitForExistence(timeout: 5), "Missing actual control: \(name)")
        XCTAssertTrue(item.isHittable, "Unreachable actual control: \(name)")
    }
    private func ownedDebugDescription(of element: XCUIElement) -> String {
        let description = element.debugDescription
        return description.components(separatedBy: "\nPath to element:").first ?? description
    }
    func attachTreeOnly(_ name: String) {
        let tree = XCTAttachment(string: ownedDebugDescription(of: window))
        tree.name = name + ".owned-window.elements"; tree.lifetime = .keepAlways; add(tree)
        for title in ["Rename", "Edit Details", "Share Audio", "Review recovery options"] {
            let item = appMenuItem(title: title)
            guard item.exists, item.isHittable else { continue }
            let menu = XCTAttachment(string: ownedDebugDescription(of: item))
            menu.name = name + ".menu-item." + title.lowercased().replacingOccurrences(of: " ", with: "-")
            menu.lifetime = .keepAlways; add(menu)
        }
    }
    private func press(_ id: String) { let item = element(id); require(item, id); item.click() }
    func pressApp(_ id: String) { let item = appElement(id); require(item, id); item.click() }
    private func enter(_ text: String) {
        require(path, "models.gguf.path"); path.click()
        path.typeKey("a", modifierFlags: .command); path.typeText(text)
        XCTAssertEqual(path.value as? String, text)
    }
    func attach(_ name: String) {
        // Tree-first evidence remains available even if the content renderer fails.
        let tree = XCTAttachment(string: ownedDebugDescription(of: window))
        tree.name = name + ".owned-window.elements"; tree.lifetime = .keepAlways; add(tree)
        do {
            let directory = try XCTUnwrap(directory)
            let requestID = UUID().uuidString
            let request = try RootFixtureScratch.renderFile(directory, requestID: requestID, suffix: "request.json")
            try JSONSerialization.data(withJSONObject: ["nonce": nonce, "request_id": requestID])
                .write(to: request, options: .atomic)
            let response = try RootFixtureScratch.renderFile(directory, requestID: requestID, suffix: "response.json")
            let predicate = NSPredicate { _, _ in FileManager.default.fileExists(atPath: response.path) }
            XCTAssertEqual(XCTWaiter.wait(for: [XCTNSPredicateExpectation(predicate: predicate,
                object: nil)], timeout: 5), .completed, "Owned content renderer did not respond")
            _ = try RootFixtureScratch.renderFile(directory, requestID: requestID, suffix: "response.json")
            let data = try Data(contentsOf: response)
            let value = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
            XCTAssertEqual(value["nonce"] as? String, nonce)
            XCTAssertEqual(value["request_id"] as? String, requestID)
            XCTAssertEqual(value["capture_kind"] as? String, "mounted-view-content")
            try RootFixtureScratch.require(value["error"] == nil,
                "Owned renderer rejected request: \(value["error"] ?? "unknown")")
            XCTAssertEqual(value["root_title"] as? String, "Scarecrow Root Fixture \(nonce)")
            let images = try XCTUnwrap(value["images"] as? [[String: Any]])
            XCTAssertTrue((1...8).contains(images.count))
            XCTAssertEqual(images.first?["is_root"] as? Bool, true)
            let retained = try XCTUnwrap(ProcessInfo.processInfo.environment["SCARECROW_UI_RENDER_DIR"])
            let output = URL(fileURLWithPath: retained).standardizedFileURL
            XCTAssertEqual(output.path, directory.deletingLastPathComponent().deletingLastPathComponent()
                .appendingPathComponent("renders").path)
            try RootFixtureScratch.directory(output)
            for (index, image) in images.enumerated() {
                let file = try RootFixtureScratch.renderFile(directory, requestID: requestID, suffix: "\(index).png")
                XCTAssertEqual(image["file"] as? String, file.lastPathComponent)
                XCTAssertTrue((image["width"] as? Int ?? 0) > 0)
                XCTAssertTrue((image["height"] as? Int ?? 0) > 0)
                let bytes = try Data(contentsOf: file)
                let bitmap = try XCTUnwrap(NSBitmapImageRep(data: bytes))
                XCTAssertEqual(bitmap.pixelsWide, image["width"] as? Int)
                XCTAssertEqual(bitmap.pixelsHigh, image["height"] as? Int)
                let attachment = XCTAttachment(data: bytes, uniformTypeIdentifier: "public.png")
                attachment.name = name + ".mounted-content.\(index)"; attachment.lifetime = .keepAlways; add(attachment)
                let retainedFile = try RootFixtureScratch.renderFile(output, requestID: requestID, suffix: "\(index).png")
                try bytes.write(to: retainedFile, options: .atomic)
            }
            let metadata = XCTAttachment(data: data, uniformTypeIdentifier: "public.json")
            metadata.name = name + ".mounted-content.metadata"; metadata.lifetime = .keepAlways; add(metadata)
            let retainedMetadata = try RootFixtureScratch.renderFile(output, requestID: requestID, suffix: "response.json")
            try data.write(to: retainedMetadata, options: .atomic)
        } catch { XCTFail("Owned mounted-content evidence failed: \(error)") }
    }
    private func waitEnabled(_ id: String) {
        let item = element(id)
        let expectation = XCTNSPredicateExpectation(predicate: NSPredicate(format: "enabled == true"), object: item)
        XCTAssertEqual(XCTWaiter.wait(for: [expectation], timeout: 5), .completed)
    }
    func testRootNavigationDraftAndSavedReference() throws {
        try launch(destination: "capture")
        require(element("scarecrow.nav.settings"), "Settings navigation"); press("scarecrow.nav.settings")
        require(path, "Models path"); enter("/synthetic/navigation.gguf")
        press("models.gguf.inspect"); waitEnabled("models.gguf.save"); press("models.gguf.save")
        waitEnabled("models.gguf.undo")
        let saved = try audit(); XCTAssertEqual(saved["revision"] as? Int, 1)
        // Remounts reread settings; inspection and configuration must not repeat.
        let requests = try XCTUnwrap(saved["calls"] as? [String]).filter { $0 != "component_settings" }
        XCTAssertEqual(requests, ["component_inspect", "component_select"])
        for destination in ["capture", "recordings"] {
            press("scarecrow.nav.\(destination)")
            XCTAssertFalse(path.exists); XCTAssertTrue(element("scarecrow.page.\(destination)").exists)
            attach("navigation.\(destination)")
            press("scarecrow.nav.settings"); require(path, "Returned Models path")
            XCTAssertEqual(path.value as? String, "/synthetic/navigation.gguf")
            let returned = try audit()
            XCTAssertEqual(returned["asset_path"] as? String, "/synthetic/navigation.gguf")
            XCTAssertEqual(returned["revision"] as? Int, 1)
            let returnedRequests = try XCTUnwrap(returned["calls"] as? [String]).filter { $0 != "component_settings" }
            XCTAssertEqual(returnedRequests, requests)
            attach("navigation.\(destination).returned")
        }
        try writeReceipt(completed: true)
        // Scroll restoration has no original viewport assertion; it remains unverified.
    }
    private func assertPathKeyboardFocus() {
        let draft = path.value as? String
        // Application keyboard input does not click or refocus the path element.
        app!.typeKey(.rightArrow, modifierFlags: .command)
        app!.typeText("-focus-probe")
        XCTAssertEqual(path.value as? String, (draft ?? "") + "-focus-probe", "Keyboard focus did not return to the same actual path field")
        // AppKit may coalesce Undo with the original draft; remove only our probe.
        for _ in "-focus-probe" { app!.typeKey(.delete, modifierFlags: []) }
        XCTAssertEqual(path.value as? String, draft, "Deleting the focus probe changed the original draft")
    }
    func testRootHelpFocusRecovery() throws {
        try launch(); require(path, "Models path"); enter("/synthetic/help-draft.gguf")
        // ScarecrowModelsRootRenderTests covers exact 720/1040 layout headlessly; this GUI journey does not drag-resize.
        path.click(); assertPathKeyboardFocus()
        let help = window.buttons["Models help"]; require(help, "Models help"); help.click()
        let actual = app!.staticTexts.matching(NSPredicate(format: "label == %@ OR value == %@", explanation, explanation)).firstMatch
        XCTAssertTrue(actual.waitForExistence(timeout: 5)); XCTAssertTrue(actual.isHittable)
        attach("help.open.720")
        app!.typeKey(.escape, modifierFlags: [])
        XCTAssertTrue(actual.waitForNonExistence(timeout: 5), "Escape did not dismiss actual Help")
        XCTAssertEqual(path.value as? String, "/synthetic/help-draft.gguf")
        assertPathKeyboardFocus()
        attach("help.dismissed.720")
        try writeReceipt(completed: true)
    }
    func testRootExpandedMetadataReachability() throws {
        try launch(extremes: true); require(path, "Models path")
        // Qualify the actual path, Help and disclosure before expanding metadata.
        enter("/synthetic/bootstrap.gguf"); press("models.gguf.inspect"); waitEnabled("models.gguf.save")
        let details = window.descendants(matching: .any).matching(NSPredicate(format: "label == %@", "Reference details")).firstMatch
        require(details, "Reference details")
        require(window.buttons["Models help"], "Models help")
        print("SCARECROW_XCUI_SWIFTUI_REACHABILITY_QUALIFIED", nonce)
        // Byte-limit/no-command checks already run headlessly before the ordered-render guard.
        // Keep the actual UI journey focused on editable Unicode and extreme metadata.
        let valid = "/synthetic/metadata.gguf"
        enter(valid)
        path.typeKey(.rightArrow, modifierFlags: .command)
        for _ in ".gguf" { path.typeKey(.leftArrow, modifierFlags: []) }
        path.typeText("é")
        XCTAssertEqual(path.value as? String, "/synthetic/metadataé.gguf")
        press("models.gguf.inspect"); waitEnabled("models.gguf.save")
        attach("metadata.collapsed")
        require(details, "Reference details")
        // AX disclosure bounds overhang the column; the rendered chevron aligns with the path.
        let chevronOffset = path.frame.minX - details.frame.minX + 6
        details.coordinate(withNormalizedOffset: CGVector(dx: 0, dy: 0.5))
            .withOffset(CGVector(dx: chevronOffset, dy: 0)).click()
        attach("metadata.expanded.before-assertions")
        let expanded = XCTNSPredicateExpectation(
            predicate: NSPredicate(format: "value == 1 OR value == '1'"), object: details)
        XCTAssertEqual(XCTWaiter.wait(for: [expanded], timeout: 5), .completed,
                       "Actual Reference details disclosure did not expand")
        for text in [String(repeating: "N", count: 512), "Architecture: " + String(repeating: "A", count: 512),
                     "License metadata: " + String(repeating: "L", count: 512)] {
            XCTAssertTrue(window.staticTexts.matching(NSPredicate(format: "label == %@ OR value == %@", text, text)).firstMatch.waitForExistence(timeout: 5), "Actual expanded metadata absent")
        }
        for size in ["Standard", "Large", "Extra Large"] {
            let option = window.buttons[size]
            let scroll = window.scrollViews.firstMatch
            for _ in 0..<24 where !option.isHittable {
                let before = option.frame
                let viewport = scroll.frame
                let delta = max(-viewport.height / 2,
                                min(viewport.height / 2, viewport.midY - before.midY))
                scroll.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5))
                    .scroll(byDeltaX: 0, deltaY: delta)
                let after = option.frame
                XCTAssertNotEqual(after.minY, before.minY,
                    "Actual scroll did not move text-size target; before=\(before), after=\(after), viewport=\(viewport), delta=\(delta)")
            }
            require(option, "Text size " + size); option.click()
            let inspect = element("models.gguf.inspect")
            for _ in 0..<24 where !inspect.isHittable {
                let before = inspect.frame
                let viewport = scroll.frame
                let delta = max(-viewport.height / 2,
                                min(viewport.height / 2, viewport.midY - before.midY))
                scroll.coordinate(withNormalizedOffset: CGVector(dx: 0.5, dy: 0.5))
                    .scroll(byDeltaX: 0, deltaY: delta)
                let after = inspect.frame
                XCTAssertNotEqual(after.minY, before.minY,
                    "Actual scroll did not move Models target; before=\(before), after=\(after), viewport=\(viewport), delta=\(delta)")
            }
            require(inspect, "Returned Models controls")
            // ScarecrowModelsRootRenderTests covers exact 720/1040 layout headlessly; this GUI journey does not drag-resize.
            for id in ["inspect", "save", "verify", "reload"] {
                let control = element("models.gguf.\(id)")
                XCTAssertTrue(control.exists)
                XCTAssertTrue(window.frame.contains(control.frame), "Expanded metadata hides \(id)")
            }
            attach("metadata.expanded.\(size).720")
        }
        try writeReceipt(completed: true)
    }
}
