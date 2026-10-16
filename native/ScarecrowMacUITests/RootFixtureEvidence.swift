import Foundation
import CoreFoundation
import CryptoKit
import XCTest
import Darwin

/// Runner-local transport. Only this process reads or removes its protected scratch.
@MainActor
enum RootFixtureEvidence {
    // Run-directory cleanup keys on this list: it must equal the gate's CASES.
    static let cases = ["testRootHelpFocusRecovery", "testRootLegacyRecoverySuccess",
                        "testRootCaptureFollowAndParticipants",
                        "testRootCaptureRoutingSelectionPendingAppliedFailureAndAllReturn"]
    private static var retained: Set<String> = []
    private static var activeRun: String?
    static func finish(test: XCTestCase, directory: URL, receipt: URL, nonce: String,
                       validate: () throws -> Void) throws {
        let fm = FileManager.default
        let run = directory.deletingLastPathComponent().deletingLastPathComponent()
        let runID = String(run.lastPathComponent.dropFirst("scarecrow-mac-ui-".count))
        let method = try required(cases.first { test.name.contains($0) }, "Unknown journey")
        let binding: [String: Any] = ["v": 1, "run_id": runID, "nonce": nonce, "case": method]
        var retiredRunIDs: [String]?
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
            if let rawRetiredRunIDs = ProcessInfo.processInfo.environment["SCARECROW_UI_RETIRED_RUN_IDS"] {
                let requested = try parseRetiredRunIDs(rawRetiredRunIDs, currentRunID: runID)
                let temporary = run.deletingLastPathComponent()
                let expectedTemporary = try required(
                    ProcessInfo.processInfo.environment["SCARECROW_UI_EXPECTED_TMP"],
                    "Missing expected Runner temporary root"
                )
                try require(temporary.path == expectedTemporary, "Runner temporary root mismatch")
                retiredRunIDs = try retireEmptyRunnerRoots(
                    requested, currentRunID: runID, temporary: temporary
                )
            }
            _ = try validatedRecords(directory: directory, method: method)
            let children = try fm.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)
                .filter { $0.lastPathComponent != "recordings" }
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
        if let retiredRunIDs { cleanup["retired_run_ids"] = retiredRunIDs }
        do {
            try validate()
            _ = try validatedRecords(directory: directory, method: method)
            // Revalidate every remaining leaf, including partial renders, before exact deletion.
            for file in try fm.contentsOfDirectory(at: directory, includingPropertiesForKeys: [.isSymbolicLinkKey, .isRegularFileKey]) {
                if file.lastPathComponent == "recordings" { continue }
                if file.lastPathComponent.hasPrefix("fixture-control-") {
                    try validateControl(file, directory: directory, method: method)
                    continue
                }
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
            try removeRecords(directory: directory, method: method)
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
    // BEGIN ROOT FIXTURE RECORDS
    static let scenarios = ["testRootMetadataDraftRetry": "metadata-retry",
        "testRootVoiceDraftRetry": "voices-retry", "testRootLegacyRecoverySuccess": "recovery-success",
        "testRootLegacyRecoveryRefusal": "recovery-refusal",
        "testRootCaptureFollowAndParticipants": "capture-follow",
        "testRootCaptureRoutingSelectionPendingAppliedFailureAndAllReturn": "capture-follow"]
    static let sessions = ["metadata-retry": "2026-10-08_12-00-01",
        "recovery-success": "2026-10-08_12-00-03", "recovery-refusal": "2026-10-08_12-00-04"]
    static let recordLimits = ["audio.wav": 64, "transcript.jsonl": 1024, ".active": 4096,
        ".native-pipeline.json": 1024, "manifest.json": 1024, "audio.wav.partial": 0,
        ".recording-library-metadata.json": 4096]

    static func validateControl(_ file: URL, directory: URL, method: String) throws {
        let name = file.lastPathComponent
        let id = String(name.dropFirst("fixture-control-".count).prefix(36))
        try require(UUID(uuidString: id)?.uuidString == id &&
            name == "fixture-control-\(id).request.json", "Foreign fixture control")
        let scenario = scenarios[method]
        let data = try recordBytes(file, maximum: 4096)
        let body = try required(try JSONSerialization.jsonObject(with: data) as? [String: String], "Invalid control")
        let operation = body["operation"] ?? ""
        let allowed = method == "testRootCaptureRoutingSelectionPendingAppliedFailureAndAllReturn" ? Set(["routing-active", "routing-failed"]) :
            scenario == "capture-follow" ? Set(["append-late-transcript", "enter-idle"]) :
            scenario == "metadata-retry" ? Set(["release-metadata-blocker"]) :
            scenario == "recovery-success" ? Set(["remove-manual-fixture-marker", "release-recovery-validation"]) :
            scenario == "recovery-refusal" ? Set(["release-recovery-validation"]) : Set<String>()
        try require(allowed.contains(operation), "Foreign control scenario or operation")
        try require(body == ["nonce": String(directory.lastPathComponent.dropFirst("scarecrow-mac-".count)),
            "request_id": id, "scenario": scenario!, "operation": operation], "Foreign control binding")
    }
    static func recordDirectory(_ url: URL) throws {
        let v = try url.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey])
        try require(url.resolvingSymlinksInPath().path == url.path &&
            v.isDirectory == true && v.isSymbolicLink != true, "Redirected recording directory: \(url.path) -> \(url.resolvingSymlinksInPath().path)")
    }
    static func recordBytes(_ url: URL, maximum: Int) throws -> Data {
        let v = try url.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey, .fileSizeKey])
        try require(url.resolvingSymlinksInPath().path == url.path && v.isRegularFile == true &&
            v.isSymbolicLink != true && (v.fileSize ?? maximum + 1) <= maximum,
            "Unbounded recording leaf")
        let bytes = try Data(contentsOf: url)
        try require(bytes.count <= maximum, "Oversized recording leaf")
        return bytes
    }
    static func parseRetiredRunIDs(_ raw: String, currentRunID: String) throws -> [String] {
        try require(UUID(uuidString: currentRunID)?.uuidString == currentRunID, "Invalid current Runner ID")
        try require(raw.utf8.count <= 1024, "Oversized Runner retirement request")
        let value = try JSONSerialization.jsonObject(with: Data(raw.utf8))
        guard let ids = value as? [String] else {
            throw NSError(domain: "RootFixtureEvidence", code: 1,
                          userInfo: [NSLocalizedDescriptionKey: "Runner retirement request must be a JSON array"])
        }
        try require(ids.count <= 8, "Too many Runner retirement IDs")
        var seen = Set<String>()
        for id in ids {
            try require(UUID(uuidString: id)?.uuidString == id && id != currentRunID && seen.insert(id).inserted,
                        "Invalid, active, or duplicate Runner retirement ID")
        }
        return ids
    }
    static func retireEmptyRunnerRoots(_ ids: [String], currentRunID: String, temporary: URL) throws -> [String] {
        let fm = FileManager.default
        try require(UUID(uuidString: currentRunID)?.uuidString == currentRunID &&
                    ids.count <= 8 && Set(ids).count == ids.count, "Invalid Runner retirement request")
        try recordDirectory(temporary)
        var retired: [String] = []
        for id in ids {
            try require(UUID(uuidString: id)?.uuidString == id && id != currentRunID,
                        "Invalid or active Runner retirement ID")
            let run = temporary.appendingPathComponent("scarecrow-mac-ui-\(id)")
            if !fm.fileExists(atPath: run.path) {
                try require(run.resolvingSymlinksInPath().path == run.path, "Redirected absent Runner root")
                retired.append(id)
                continue
            }
            try recordDirectory(run)
            try require(Set(try fm.contentsOfDirectory(atPath: run.path)) ==
                        Set(["runner.json", "cases", "ownership", "renders"]), "Unexpected Runner root contents")
            let folders = ["cases", "ownership", "renders"].map { run.appendingPathComponent($0) }
            for folder in folders {
                try recordDirectory(folder)
                try require(try fm.contentsOfDirectory(atPath: folder.path).isEmpty, "Runner root is not empty")
            }
            let manifest = run.appendingPathComponent("runner.json")
            let identity = try JSONSerialization.jsonObject(with: recordBytes(manifest, maximum: 1024)) as? [String: String]
            try require(identity == ["run_id": id, "temporary_root": temporary.path,
                                    "bundle_id": "com.zerodelta.scarecrow.mac.project-root-ui-tests.xctrunner"],
                        "Foreign Runner identity manifest")
            for folder in folders {
                try require(folder.path.withCString({ rmdir($0) }) == 0, "Could not remove empty Runner folder")
            }
            try require(manifest.path.withCString({ unlink($0) }) == 0 &&
                        run.path.withCString({ rmdir($0) }) == 0, "Could not remove empty Runner root")
            retired.append(id)
        }
        return retired
    }
    static func libraryUIFiles(root: URL, scenario: String?) throws -> [URL] {
        let names = [".recording-library-ui-state.json", ".recording-library-ui-state.lock"]
        let present = try FileManager.default.contentsOfDirectory(atPath: root.path).filter { names.contains($0) }
        guard !present.isEmpty else { return [] }
        try require(scenario == "recovery-success" && Set(present) == Set(names), "Foreign library UI files")
        let files = names.map { root.appendingPathComponent($0) }
        let bytes = try recordBytes(files[0], maximum: 64 * 1024)
        try require(try recordBytes(files[1], maximum: 0).isEmpty, "Nonempty library UI lock")
        let body = try required(try JSONSerialization.jsonObject(with: bytes) as? [String: Any], "Invalid library UI state")
        let requiredKeys: Set<String> = ["version", "libraryIdentity", "revision", "query", "filter", "detailAnchors", "detailTabs"]
        try require(requiredKeys.isSubset(of: Set(body.keys)) && Set(body.keys).isSubset(of: requiredKeys.union(["selection", "libraryAnchor"])), "Foreign library UI schema")
        func integer(_ value: Any?) -> Int64? {
            guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
                  ["s", "i", "l", "q"].contains(String(cString: number.objCType)) else { return nil }
            return number.int64Value
        }
        var info = stat()
        try require(lstat(root.path, &info) == 0, "Missing library root identity")
        let identity = SHA256.hash(data: Data("\(root.path)|\(info.st_dev)|\(info.st_ino)".utf8)).map { String(format: "%02x", $0) }.joined()
        let addresses: Set<String> = ["2026-10-08_12-00-03", "2026-10-08_12-00-05"]
        try require(integer(body["version"]) == 1 && (integer(body["revision"]) ?? -1) >= 0 &&
                    body["libraryIdentity"] as? String == identity && body["query"] as? String == "" &&
                    ["All", "Active", "Processing", "Ready", "Interrupted", "Needs recovery"].contains(body["filter"] as? String ?? ""), "Foreign library UI identity or values")
        for key in ["selection", "libraryAnchor"] where body[key] != nil {
            try require(addresses.contains(body[key] as? String ?? ""), "Foreign library UI address")
        }
        let anchors = try required(body["detailAnchors"] as? [String: String], "Invalid detail anchors")
        let tabs = try required(body["detailTabs"] as? [String: String], "Invalid detail tabs")
        try require(anchors.count <= 2 && tabs.count <= 2 && Set(anchors.keys).isSubset(of: addresses) &&
                    Set(tabs.keys).isSubset(of: addresses) && anchors.values.allSatisfy { !$0.isEmpty && $0.utf8.count <= 256 && !$0.contains("\0") } &&
                    tabs.values.allSatisfy { ["Transcript", "Summary"].contains($0) }, "Foreign library UI details")
        return files
    }
    static func archiveLockState(root: URL, scenario: String?) throws -> (directory: URL, files: [URL])? {
        let fm = FileManager.default
        guard try fm.contentsOfDirectory(atPath: root.path).contains(".trash-intents") else { return nil }
        try require(scenario == "recovery-success", "Foreign archive lock directory")
        let directory = root.appendingPathComponent(".trash-intents", isDirectory: true)
        try recordDirectory(directory)
        let addresses = ["2026-10-08_12-00-03", "2026-10-08_12-00-05"]
        let allowed = Set(addresses.map { address in
            SHA256.hash(data: Data(address.utf8)).map { String(format: "%02x", $0) }.joined() + ".lock"
        } + ["transaction.lock"])
        let names = try fm.contentsOfDirectory(atPath: directory.path)
        try require(names.count <= 3 && Set(names).isSubset(of: allowed), "Foreign archive lock child")
        let files = names.map { directory.appendingPathComponent($0) }
        for file in files { try require(try recordBytes(file, maximum: 0).isEmpty, "Nonempty archive lock") }
        return (directory, files)
    }
    static func recordInventory(directory: URL, method: String) throws -> [[String: Any]] {
        try recordDirectory(directory)
        let fm = FileManager.default, root = directory.appendingPathComponent("recordings")
        let present = try fm.contentsOfDirectory(atPath: directory.path).contains("recordings")
        guard present else {
            try require(sessions[scenarios[method] ?? ""] == nil, "Missing synthetic recordings")
            return []
        }
        try recordDirectory(root)
        let scenario = scenarios[method], session = sessions[scenario ?? ""]
        let sidecars = try libraryUIFiles(root: root, scenario: scenario)
        let archive = try archiveLockState(root: root, scenario: scenario)
        let children = try fm.contentsOfDirectory(atPath: root.path).map { root.appendingPathComponent($0) }
        var entries: [[String: Any]] = [], seen = Set<String>(), manualPartial = false
        var metadataSidecar = false
        func retain(_ file: URL, relative: String) throws {
            let bytes = try recordBytes(file, maximum: recordLimits[file.lastPathComponent]!)
            entries.append(["path": relative, "size": bytes.count,
                "sha256": SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()])
        }
        for child in children {
            if sidecars.contains(where: { $0.path == child.path }) { continue }
            if let archive, child.path == archive.directory.path { continue }
            if child.lastPathComponent == ".recording-library-metadata.json" && scenario == "metadata-retry" {
                metadataSidecar = true
                try retain(child, relative: "recordings/.recording-library-metadata.json")
            } else {
                let manual = scenario == "recovery-success" && child.lastPathComponent == "2026-10-08_12-00-05"
                let nameDigest = SHA256.hash(data: Data(child.lastPathComponent.utf8)).map { String(format: "%02x", $0) }.joined()
                try require(child.lastPathComponent == session || manual, "Foreign recordings child sha256=\(nameDigest)")
                try recordDirectory(child)
                let leaves = try fm.contentsOfDirectory(atPath: child.path).map { child.appendingPathComponent($0) }
                let allowed = manual ? Set([".active", "audio.wav.partial"]) :
                    scenario == "metadata-retry" ? Set(["audio.wav", "transcript.jsonl", "manifest.json"]) :
                    Set(["audio.wav", "transcript.jsonl", ".active", ".native-pipeline.json"])
                for leaf in leaves {
                    try require(allowed.contains(leaf.lastPathComponent), "Foreign recording leaf")
                    if !manual { seen.insert(leaf.lastPathComponent) }
                    if manual && leaf.lastPathComponent == "audio.wav.partial" { manualPartial = true }
                    try retain(leaf, relative: "recordings/\(child.lastPathComponent)/\(leaf.lastPathComponent)")
                }
            }
        }
        if session != nil { try require(seen.isSuperset(of: ["audio.wav", "transcript.jsonl"]), "Missing synthetic assets") }
        if scenario == "metadata-retry" {
            try require(metadataSidecar && seen.contains("manifest.json"), "Missing metadata parity assets")
        }
        if scenario == "recovery-success" { try require(manualPartial, "Missing manual recovery row") }
        return entries.sorted { ($0["path"] as! String) < ($1["path"] as! String) }
    }
    static func validateRouting(_ audit: [String: Any], method: String) throws {
        let route = audit["capture_routing"]
        guard scenarios[method] == "capture-follow" else {
            try require(route == nil, "Foreign routing proof"); return
        }
        // Older follow fixtures may omit the new initial-only routing audit.
        guard let route else {
            try require(method == "testRootCaptureFollowAndParticipants", "Missing routing proof"); return
        }
        var expected: [String: Any] = ["synthetic_only": true, "qualified": false, "live_audio": false,
            "revision": 0, "mode": "all", "included": [String](), "excluded": [String](),
            "state": "unsupported", "control_request_id": NSNull(), "commands": [[String: Any]]()]
        if method == "testRootCaptureRoutingSelectionPendingAppliedFailureAndAllReturn" {
            let value = try required(route as? [String: Any], "Invalid routing proof")
            let request = try required(value["control_request_id"] as? String, "Missing routing control")
            try require(UUID(uuidString: request)?.uuidString == request, "Invalid routing control identity")
            expected["revision"] = 3; expected["state"] = "active"
            expected["included"] = ["test.synthetic.music"]; expected["control_request_id"] = request
            expected["commands"] = [
                ["changes": ["routing_mode": "include"], "revision": 1],
                ["changes": ["include_bundle_ids": ["test.synthetic.music"]], "revision": 2],
                ["changes": ["routing_mode": "all"], "revision": 3]]
        }
        try require(try JSONSerialization.data(withJSONObject: route, options: [.sortedKeys]) ==
            JSONSerialization.data(withJSONObject: expected, options: [.sortedKeys]), "Foreign synthetic routing proof")
    }
    static func validatedRecords(directory: URL, method: String) throws -> [[String: Any]] {
        let bytes = try recordBytes(directory.appendingPathComponent("audit.json"), maximum: 1024 * 1024)
        let audit = try required(try JSONSerialization.jsonObject(with: bytes) as? [String: Any], "Invalid audit")
        try require(audit["scenario"] as? String == scenarios[method], "Foreign fixture scenario")
        try validateRouting(audit, method: method)
        let declared = try required(audit["records_manifest"] as? [[String: Any]], "Missing records manifest")
        let actual = try recordInventory(directory: directory, method: method)
        try require(try JSONSerialization.data(withJSONObject: declared, options: [.sortedKeys]) ==
            JSONSerialization.data(withJSONObject: actual, options: [.sortedKeys]), "Recording hash inventory mismatch")
        return actual
    }
    static func removeRecords(directory: URL, method: String) throws {
        let records = try validatedRecords(directory: directory, method: method)
        let fm = FileManager.default, root = directory.appendingPathComponent("recordings")
        guard try fm.contentsOfDirectory(atPath: directory.path).contains("recordings") else { return }
        try recordDirectory(root)
        if scenarios[method] == "metadata-retry" {
            try fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: root.path)
        }
        let sidecars = try libraryUIFiles(root: root, scenario: scenarios[method])
        let archive = try archiveLockState(root: root, scenario: scenarios[method])
        for file in sidecars { try fm.removeItem(at: file) }
        if let archive {
            for file in archive.files { try fm.removeItem(at: file) }
            try fm.removeItem(at: archive.directory)
        }
        for record in records { try fm.removeItem(at: directory.appendingPathComponent(record["path"] as! String)) }
        var folders = sessions[scenarios[method] ?? ""].map { [$0] } ?? []
        if scenarios[method] == "recovery-success" { folders.append("2026-10-08_12-00-05") }
        for session in folders {
            let folder = root.appendingPathComponent(session)
            try recordDirectory(folder)
            try require(fm.contentsOfDirectory(atPath: folder.path).isEmpty, "Foreign remaining recording")
            try fm.removeItem(at: folder)
        }
        try require(fm.contentsOfDirectory(atPath: root.path).isEmpty, "Foreign remaining recordings")
        try fm.removeItem(at: root)
    }
    // END ROOT FIXTURE RECORDS
    private static func require(_ value: Bool, _ message: String) throws {
        if !value { throw NSError(domain: "RootFixtureEvidence", code: 1, userInfo: [NSLocalizedDescriptionKey: message]) }
    }
    private static func required<T>(_ value: T?, _ message: String) throws -> T {
        try require(value != nil, message); return value!
    }
}
