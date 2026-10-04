import Foundation
import CryptoKit
import XCTest

/// Runner-local transport. Only this process reads or removes its protected scratch.
@MainActor
enum RootFixtureEvidence {
    static let cases = ["testRootNavigationDraftAndSavedReference", "testRootHelpFocusRecovery",
                        "testRootExpandedMetadataReachability"]
    private static var retained: Set<String> = []
    private static var activeRun: String?
    static func finish(test: XCTestCase, directory: URL, receipt: URL, nonce: String,
                       validate: () throws -> Void) throws {
        let fm = FileManager.default
        let run = directory.deletingLastPathComponent().deletingLastPathComponent()
        let runID = String(run.lastPathComponent.dropFirst("scarecrow-mac-ui-".count))
        let method = try required(cases.first { test.name.contains($0) }, "Unknown journey")
        let binding: [String: Any] = ["v": 1, "run_id": runID, "nonce": nonce, "case": method]
        func attach(_ body: [String: Any], kind: String) throws {
            var envelope = binding; envelope.merge(body) { _, new in new }; envelope["kind"] = kind
            let bytes = try JSONSerialization.data(withJSONObject: envelope, options: [.sortedKeys])
            let attachment = XCTAttachment(data: bytes, uniformTypeIdentifier: "public.json")
            attachment.name = "scarecrow.transport.\(runID).\(method).\(nonce).\(kind).json"
            attachment.lifetime = .keepAlways; test.add(attachment)
        }
        var retentionError: Error?
        var requestIDs: Set<String> = []
        do {
            try validate()
            try require(activeRun == nil || activeRun == runID, "Runner switched run identity")
            activeRun = runID
            let children = try fm.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)
            try require(children.count <= 256, "Too many case evidence files")
            var files: [[String: Any]] = []
            var total = 0
            for file in [run.appendingPathComponent("runner.json"), receipt] + children.sorted(by: { $0.path < $1.path }) {
                let relative = String(file.path.dropFirst(run.path.count + 1))
                if file.deletingLastPathComponent() == directory && file.lastPathComponent != "audit.json" {
                    let name = file.lastPathComponent
                    try require(name.hasPrefix("render-") && name.count > 44, "Unexpected case file")
                    let id = String(name.dropFirst(7).prefix(36))
                    let suffix = String(name.dropFirst(44))
                    try require(UUID(uuidString: id)?.uuidString == id &&
                        (["request.json", "response.json"] + (0..<8).map { "\($0).png" }).contains(suffix),
                        "Unexpected render suffix")
                    requestIDs.insert(id)
                }
                let values = try file.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey, .fileSizeKey])
                let maximum = file.pathExtension == "png" ? 8 * 1024 * 1024 : 1024 * 1024
                try require(file.resolvingSymlinksInPath().path == file.path && values.isRegularFile == true &&
                    values.isSymbolicLink != true && (values.fileSize ?? maximum + 1) <= maximum, "Unbounded evidence file")
                let bytes = try Data(contentsOf: file)
                total += bytes.count
                try require(bytes.count <= maximum && total <= 128 * 1024 * 1024, "Unbounded evidence payload")
                let token = UUID().uuidString
                let payload = XCTAttachment(data: bytes, uniformTypeIdentifier: file.pathExtension == "png" ? "public.png" : "public.json")
                payload.name = "scarecrow.payload.\(token).\(file.pathExtension)"
                payload.lifetime = .keepAlways; test.add(payload)
                files.append(["path": relative, "size": bytes.count, "sha256": SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined(),
                              "token": token])
            }
            try attach(["files": files], kind: "manifest")
        } catch { retentionError = error }
        var cleanup: [String: Any] = ["case_removed": false, "run_removed": false,
                                     "fixture_terminated": true, "errors": [String]()]
        do {
            try validate()
            // Revalidate every remaining leaf, including partial renders, before exact deletion.
            for file in try fm.contentsOfDirectory(at: directory, includingPropertiesForKeys: [.isSymbolicLinkKey, .isRegularFileKey]) {
                let values = try file.resourceValues(forKeys: [.isSymbolicLinkKey, .isRegularFileKey])
                try require(file.resolvingSymlinksInPath().path == file.path && values.isRegularFile == true &&
                            values.isSymbolicLink != true, "Redirected cleanup leaf")
                if file.lastPathComponent != "audit.json" {
                    let leaf = file.lastPathComponent
                    try require(leaf.hasPrefix("render-") && leaf.count > 44, "Foreign cleanup leaf")
                    let id = String(leaf.dropFirst(7).prefix(36))
                    let suffix = String(leaf.dropFirst(44))
                    try require(UUID(uuidString: id)?.uuidString == id &&
                        (["request.json", "response.json"] + (0..<8).map { "\($0).png" }).contains(suffix),
                        "Foreign cleanup render")
                    requestIDs.insert(id)
                }
            }
            let renders = run.appendingPathComponent("renders")
            try require(renders.resolvingSymlinksInPath().path == renders.path, "Redirected render directory")
            for id in requestIDs {
                try require(UUID(uuidString: id)?.uuidString == id, "Invalid cleanup request")
                for suffix in ["response.json"] + (0..<8).map({ "\($0).png" }) {
                    let file = renders.appendingPathComponent("render-\(id).\(suffix)")
                    if fm.fileExists(atPath: file.path) {
                        let values = try file.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey])
                        try require(file.resolvingSymlinksInPath().path == file.path && values.isRegularFile == true &&
                                    values.isSymbolicLink != true, "Redirected retained render")
                        try fm.removeItem(at: file)
                    }
                }
            }
            try require(receipt.resolvingSymlinksInPath().path == receipt.path, "Redirected ownership receipt")
            try fm.removeItem(at: directory); try fm.removeItem(at: receipt)
            cleanup["case_removed"] = true
            try require(retained.insert(method).inserted, "Duplicate journey cleanup")
            if retained == Set(cases) {
                for child in ["cases", "ownership", "renders"] {
                    let url = run.appendingPathComponent(child)
                    try require(url.resolvingSymlinksInPath().path == url.path &&
                        fm.contentsOfDirectory(atPath: url.path).isEmpty, "Foreign remaining run content")
                }
                try require(Set(fm.contentsOfDirectory(atPath: run.path)) == Set(["runner.json", "cases", "ownership", "renders"]),
                            "Foreign run leaf")
                try fm.removeItem(at: run); cleanup["run_removed"] = true
            }
        } catch { cleanup["errors"] = [String(describing: error)] }
        if let retentionError { cleanup["errors"] = (cleanup["errors"] as! [String]) + [String(describing: retentionError)] }
        try attach(cleanup, kind: "cleanup")
        try require((cleanup["errors"] as! [String]).isEmpty, "Runner evidence retention or cleanup failed: \(cleanup)")
    }
    private static func require(_ value: Bool, _ message: String) throws {
        if !value { throw NSError(domain: "RootFixtureEvidence", code: 1, userInfo: [NSLocalizedDescriptionKey: message]) }
    }
    private static func required<T>(_ value: T?, _ message: String) throws -> T {
        try require(value != nil, message); return value!
    }
}
