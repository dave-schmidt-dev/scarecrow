import AppKit
import Combine
import SwiftUI
@_spi(Testing) import ScarecrowShared

// BEGIN ROOT FIXTURE SCRATCH
/// Same Foundation-only ownership rules compile in the host and test runner.
enum RootFixtureScratch {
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

/// Test-only host. Invalid inputs stop before any production root is constructed.
@MainActor
private final class FixtureOwner: ObservableObject {
    let nonce: String
    let directory: URL
    let suite: String
    let defaults: UserDefaults
    let bridge: FixtureBridge
    let recordingsDirectory: URL
    let scenario: FixtureScenario?
    let recorder: ScarecrowLocalRecorderViewModel
    let nearby: ScarecrowMacNearbyViewModel
    let destination: ScarecrowDesign.Destination
    let width: CGFloat
    private var renderedRequests: Set<String> = []
    private var followTransitionObservation: AnyCancellable?
    var title: String { "Scarecrow Root Fixture \(nonce)" }

    init() {
        let env = ProcessInfo.processInfo.environment
        guard let nonce = env["SCARECROW_UI_NONCE"], UUID(uuidString: nonce) != nil,
              let path = env["SCARECROW_UI_CASE_DIR"],
              Bundle.main.bundleIdentifier == "com.zerodelta.scarecrow.mac.root-ui-fixture" else {
            fatalError("Fixture requires explicit isolated launch inputs")
        }
        let directory = URL(fileURLWithPath: path).standardizedFileURL
        guard let runID = env["SCARECROW_UI_RUN_ID"], let root = env["SCARECROW_UI_RUNNER_TMP"] else {
            fatalError("Fixture requires explicit runner ownership inputs")
        }
        do {
            try RootFixtureScratch.validateCase(directory, nonce: nonce, runID: runID,
                temporary: URL(fileURLWithPath: root).standardizedFileURL)
        } catch { fatalError("Fixture scratch ownership rejected: \(error)") }
        self.nonce = nonce; self.directory = directory
        let scenarioValue = FixtureScenario.resolve(env)
        let recordingsURL = scenarioValue == nil ? directory : directory.appendingPathComponent("recordings")
        if let scenarioValue {
            do { try FixtureScenarioSupport.prepare(scenarioValue, recordingsDirectory: recordingsURL) }
            catch { fatalError("Synthetic scenario setup failed: \(error)") }
        }
        scenario = scenarioValue
        recordingsDirectory = recordingsURL
        suite = "ScarecrowRootUI.\(nonce)"
        defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        defaults.set(true, forKey: "ScarecrowMacSidebarExpanded")
        if let size = env["SCARECROW_UI_TEXT_SIZE"] {
            defaults.set(size, forKey: ScarecrowMacTextSize.userDefaultsKey)
        }
        width = env["SCARECROW_UI_WIDTH"] == "1040" ? 1040 : 720
        switch scenarioValue {
        case .captureFollow: destination = .capture
        case .metadataRetry, .recoverySuccess, .recoveryRefusal: destination = .recordings
        case .voicesRetry: destination = .settings
        case nil: destination = env["SCARECROW_UI_DESTINATION"] == "capture" ? .capture : .settings
        }
        bridge = FixtureBridge(directory: directory, recordingsDirectory: recordingsURL,
            nonce: nonce, scenario: scenarioValue, extremes: env["SCARECROW_UI_EXTREMES"] == "1")
        recorder = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: FixturePermission())
        let keychain = ScarecrowNearbyKeychain(service: suite, defaults: defaults, useVolatileStore: true)
        nearby = ScarecrowMacNearbyViewModel(keychain: keychain, recordingsDirectory: recordingsURL)
        precondition(nearby.state == .notPaired)
        if scenarioValue == .captureFollow {
            followTransitionObservation = recorder.$isFollowingTranscript.removeDuplicates().sink {
                [weak bridge] following in bridge?.recordCaptureFollowTransition(following)
            }
        }
        bridge.audit()
    }

    var root: some View {
        ScarecrowMacContentView(model: recorder, recordingsDirectory: recordingsDirectory,
            componentClient: ScarecrowComponentClient { role, completion in
                completion(.success(.init(role: role, state: .unknown,
                    observedAt: Date(), source: "Synthetic UI fixture"))); return {}
            }, selectionClient: ScarecrowBridgeGGUFSelectionClient(bridge: bridge),
            componentDraftStorage: defaults, nearbyModel: nearby, initialDestination: destination)
            .defaultAppStorage(defaults)
            .task {
                while !Task.isCancelled {
                    self.renderPendingRequests()
                    do { try await Task.sleep(for: .milliseconds(100)) } catch { return }
                }
            }
            .onAppear {
                self.qualifyOwnedWindow()
            }
    }

    private func qualifyOwnedWindow() {
        let matches = NSApp.windows.filter { $0.title == title }
        guard matches.count == 1, let window = matches.first else {
            fatalError("The nonce-owned fixture window is absent or ambiguous")
        }
        let identifier = "scarecrow.root.fixture.\(nonce)"
        guard window.accessibilityIdentifier() != identifier else { return }
        window.isRestorable = false
        window.setContentSize(NSSize(width: width, height: 800))
        window.setAccessibilityIdentifier(identifier)
        guard let screen = NSScreen.screens.first else {
            fatalError("The fixture requires a primary display")
        }
        let visible = screen.visibleFrame
        let frame = window.frame
        guard frame.width <= visible.width, frame.height <= visible.height else {
            fatalError("The fixture window does not fit the primary visible frame")
        }
        window.setFrameOrigin(NSPoint(x: visible.midX - frame.width / 2,
                                      y: visible.midY - frame.height / 2))
        guard visible.contains(window.frame) else {
            fatalError("The centered fixture window is outside the primary visible frame")
        }
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
        bridge.recordCaptureFollowWindowGeometry(screenFrame: screen.frame,
            visibleFrame: visible, windowFrame: window.frame)
    }

    /// Render the existing mounted content only. No WindowServer or replacement view.
    private func renderPendingRequests() {
        bridge.processPendingControlRequests()
        guard let files = try? FileManager.default.contentsOfDirectory(at: directory,
            includingPropertiesForKeys: nil) else { return }
        for file in files where file.lastPathComponent.hasSuffix(".request.json") {
            let id = file.lastPathComponent.replacingOccurrences(of: "render-", with: "")
                .replacingOccurrences(of: ".request.json", with: "")
            guard !renderedRequests.contains(id) else { continue }
            renderedRequests.insert(id)
            var validated = false
            do {
                let request = try RootFixtureScratch.renderFile(directory, requestID: id, suffix: "request.json")
                try RootFixtureScratch.require(request.path == file.path, "Foreign request filename")
                try RootFixtureScratch.validateRenderRequest(Data(contentsOf: request), nonce: nonce, requestID: id)
                validated = true
                try renderOwnedContent(requestID: id)
            } catch {
                print("OWNED_CONTENT_RENDER_REJECTED", id, error)
                if validated, let response = try? RootFixtureScratch.renderFile(directory,
                    requestID: id, suffix: "response.json"),
                   let data = try? JSONSerialization.data(withJSONObject: [
                    "nonce": nonce, "request_id": id, "error": String(describing: error),
                    "capture_kind": "mounted-view-content", "root_title": title]) {
                    try? data.write(to: response, options: .atomic)
                }
            }
        }
    }
    private func renderOwnedContent(requestID: String) throws {
        let roots = NSApp.windows.filter { $0.title == title &&
            $0.accessibilityIdentifier() == "scarecrow.root.fixture.\(nonce)" }
        try RootFixtureScratch.require(roots.count == 1, "Owned render window absent or ambiguous")
        let root = roots[0]
        func attached(_ value: NSWindow) -> Bool {
            var current: NSWindow? = value
            for _ in 0..<8 {
                if current === root { return true }
                current = current?.parent
            }
            return false
        }
        let windows = [root] + NSApp.windows.filter { $0 !== root && $0.isVisible && attached($0) }
        try RootFixtureScratch.require(windows.count <= 8, "Too many attached fixture windows")
        var images: [[String: Any]] = []
        for (index, window) in windows.enumerated() {
            guard let view = window.contentView else { throw NSError(domain: "OwnedRender", code: 1) }
            view.layoutSubtreeIfNeeded()
            guard let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) else {
                throw NSError(domain: "OwnedRender", code: 2)
            }
            view.cacheDisplay(in: view.bounds, to: bitmap)
            guard let png = bitmap.representation(using: .png, properties: [:]),
                  bitmap.pixelsWide > 0, bitmap.pixelsHigh > 0 else {
                throw NSError(domain: "OwnedRender", code: 3)
            }
            let output = try RootFixtureScratch.renderFile(directory, requestID: requestID,
                                                           suffix: "\(index).png")
            try png.write(to: output, options: .atomic)
            images.append(["file": output.lastPathComponent, "width": bitmap.pixelsWide,
                "height": bitmap.pixelsHigh, "frame": NSStringFromRect(window.frame),
                "bounds": NSStringFromRect(view.bounds), "is_root": window === root])
        }
        let response: [String: Any] = ["nonce": nonce, "request_id": requestID,
            "capture_kind": "mounted-view-content", "root_title": title, "images": images,
            "occlusion_verified": false]
        let file = try RootFixtureScratch.renderFile(directory, requestID: requestID, suffix: "response.json")
        bridge.audit()
        try JSONSerialization.data(withJSONObject: response).write(to: file, options: .atomic)
    }
}

@MainActor
private final class FixturePermission: ScarecrowMacMicrophonePermissionProviding {
    var recordingPermission: ScarecrowMacMicrophonePermissionState = .allowed
    func requestRecordingPermission() async -> Bool {
        fatalError("Fixture must never request OS recording permission")
    }
}

@main
@MainActor
struct ScarecrowMacUIFixtureApp: App {
    @StateObject private var fixture = FixtureOwner()
    var body: some Scene {
        Window(fixture.title, id: "root-fixture") { fixture.root }
            .windowStyle(.hiddenTitleBar)
            .defaultSize(width: fixture.width, height: 800)
    }
}
