import AppKit
import SwiftUI
@_spi(Testing) import ScarecrowShared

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

/// Test-only host. Invalid inputs stop before any production root is constructed.
@MainActor
private final class FixtureOwner: ObservableObject {
    let nonce: String
    let directory: URL
    let suite: String
    let defaults: UserDefaults
    let bridge: FixtureBridge
    let recorder: ScarecrowLocalRecorderViewModel
    let nearby: ScarecrowMacNearbyViewModel
    let destination: ScarecrowDesign.Destination
    let width: CGFloat
    private var renderedRequests: Set<String> = []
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
        suite = "ScarecrowRootUI.\(nonce)"
        defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        defaults.set(true, forKey: "ScarecrowMacSidebarExpanded")
        if let size = env["SCARECROW_UI_TEXT_SIZE"] {
            defaults.set(size, forKey: ScarecrowMacTextSize.userDefaultsKey)
        }
        width = env["SCARECROW_UI_WIDTH"] == "1040" ? 1040 : 720
        destination = env["SCARECROW_UI_DESTINATION"] == "capture" ? .capture : .settings
        bridge = FixtureBridge(directory: directory, nonce: nonce,
                               extremes: env["SCARECROW_UI_EXTREMES"] == "1")
        recorder = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: FixturePermission())
        let keychain = ScarecrowNearbyKeychain(service: suite, defaults: defaults, useVolatileStore: true)
        nearby = ScarecrowMacNearbyViewModel(keychain: keychain, recordingsDirectory: directory)
        precondition(nearby.state == .notPaired)
        bridge.audit()
    }

    var root: some View {
        ScarecrowMacContentView(model: recorder, recordingsDirectory: directory,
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
                // Only this test application's exact titled window is touched.
                for window in NSApp.windows where window.title == self.title {
                    guard window.accessibilityIdentifier() != "scarecrow.root.fixture.\(self.nonce)" else { continue }
                    window.setContentSize(NSSize(width: self.width, height: 800))
                    window.setAccessibilityIdentifier("scarecrow.root.fixture.\(self.nonce)")
                }
            }
    }
    /// Render the existing mounted content only. No WindowServer or replacement view.
    private func renderPendingRequests() {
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

/// Only the existing correlated component commands are simulated.
@MainActor
private final class FixtureBridge: ScarecrowBridgeServing, ScarecrowComponentCommandServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var listeners: [UUID: @MainActor (ScarecrowBridgeConnectionState) -> Void] = [:]
    let directory: URL
    let nonce: String
    let extremes: Bool
    var calls: [String] = []
    var revision = 0
    var asset: [String: Any]?
    init(directory: URL, nonce: String, extremes: Bool) {
        self.directory = directory; self.nonce = nonce; self.extremes = extremes
    }
    func connect() async {
        onConnectionState?(.connected)
        for callback in listeners.values { callback(.connected) }
    }
    func disconnect() { onConnectionState?(.disconnected) }
    func reconfigure(recordingsDirectory: URL) async {
        precondition(recordingsDirectory.standardizedFileURL == directory)
    }
    func send(command: String, payload: [String: String]) async throws {
        fatalError("Forbidden runtime command in fixture: \(command)")
    }
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {
        fatalError("Forbidden owner decision in fixture")
    }
    func subscribeComponentConnectionStates(
        _ callback: @escaping @MainActor (ScarecrowBridgeConnectionState) -> Void
    ) -> ScarecrowBridgeCancellable {
        let id = UUID(); listeners[id] = callback
        return ScarecrowBridgeAnyCancellable { [weak self] in
            Task { @MainActor in self?.listeners.removeValue(forKey: id) }
        }
    }
    func sendComponentCommand(name: String, payload: [String: Any], requestID: String,
                              timeout: TimeInterval) async throws -> ScarecrowRecordingDocumentResponse {
        guard ["component_settings", "component_inspect", "component_select", "component_clear"].contains(name),
              let generation = payload["generation"], timeout > 0, timeout <= 30 else {
            fatalError("Forbidden component command in fixture")
        }
        calls.append(name)
        defer { audit() }
        var body: [String: Any] = ["request_id": requestID, "generation": generation, "load_verified": false]
        if name == "component_inspect" {
            guard let path = payload["path"] as? String else { throw FixtureError.invalid }
            body["asset"] = makeAsset(path: path)
        } else {
            if name == "component_select" {
                guard payload["expected_revision"] as? Int == revision,
                      let path = payload["path"] as? String else { throw FixtureError.invalid }
                guard payload["verify"] as? Bool == false else { throw FixtureError.ownerUnavailable }
                asset = makeAsset(path: path); revision += 1
            }
            if name == "component_clear" {
                guard payload["expected_revision"] as? Int == revision else { throw FixtureError.invalid }
                if asset != nil { asset = nil; revision += 1 }
            }
            body["selection"] = ["revision": revision, "asset": asset as Any? ?? NSNull(),
                                 "receipt": NSNull(), "invalidated": false]
            body["applies_to"] = "next_summary_admission"
        }
        return .init(requestID: requestID, command: name, ok: true, state: "idle",
                     payloadData: try JSONSerialization.data(withJSONObject: body))
    }
    private func makeAsset(path: String) -> [String: Any] {
        ["path": path, "sha256": String(repeating: "a", count: 64), "size": 128,
         "metadata": ["architecture": extremes ? String(repeating: "A", count: 512) : "gemma4",
                      "tensor_count": 1, "name": extremes ? String(repeating: "N", count: 512) : "Synthetic model",
                      "license": extremes ? String(repeating: "L", count: 512) as Any : NSNull(),
                      "quantization": NSNull()]]
    }
    func audit() {
        // This file proves synthetic transport state, never rendered UI reachability.
        let body: [String: Any] = ["nonce": nonce, "pid": ProcessInfo.processInfo.processIdentifier,
            "bundle_id": Bundle.main.bundleIdentifier!, "executable": Bundle.main.executableURL!.path,
            "calls": calls, "revision": revision, "asset_path": asset?["path"] ?? NSNull(),
            "forbidden_commands": [], "synthetic": true]
        do { try JSONSerialization.data(withJSONObject: body, options: [.sortedKeys]).write(
            to: directory.appendingPathComponent("audit.json"), options: .atomic) }
        catch { fatalError("Cannot retain fixture audit: \(error)") }
    }
    private enum FixtureError: Error { case invalid, ownerUnavailable }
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
