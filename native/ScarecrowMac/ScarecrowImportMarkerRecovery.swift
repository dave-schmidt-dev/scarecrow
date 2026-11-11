import CryptoKit
import Darwin
import Foundation
import ScarecrowShared

struct ScarecrowNativeImportMarker {
    let data: Data
    let token: String

    static func make() throws -> Self {
        let token = UUID().uuidString.lowercased()
        var marker: [String: Any] = [
            "owner": "native-import-supervisor", "phase": "native-import-processing",
            "token": token, "pid": getpid(),
            "start": ISO8601DateFormatter().string(from: Date()),
        ]
        var mib = [CTL_KERN, KERN_PROC, KERN_PROC_PID, getpid()]
        var process = kinfo_proc()
        var size = MemoryLayout<kinfo_proc>.stride
        if sysctl(&mib, u_int(mib.count), &process, &size, nil, 0) == 0, size > 0 {
            let started = process.kp_proc.p_starttime
            marker["create_time"] = Double(started.tv_sec) + Double(started.tv_usec) / 1_000_000
        }
        return .init(data: try JSONSerialization.data(withJSONObject: marker,
            options: [.sortedKeys, .withoutEscapingSlashes]), token: token)
    }
}

/// Repairs only finished imports. Catalog reads remain pure and this seam never
/// submits recordings to processing or makes an ownership decision for a pipeline.
struct ScarecrowImportMarkerRecovery: Sendable {
    let recordingsDirectory: URL
    var durability: any ScarecrowMacImportDurability = ScarecrowMacPOSIXImportDurability()
    var beforeRemoval: @Sendable (URL) throws -> Void = { _ in }

    /// Protected native and review evidence that follows the state directory.
    private static let protectedStateFiles: [ScarecrowSessionLayout.StateFile] = [
        .nativePipeline, .nativeProcessingControl, .nativeDecisions, .taskReview, .summaryReview,
    ]
    /// Protected import evidence that is recording-root content under either layout.
    private static let protectedRootFiles = [".pending-decision"]

    /// True when the import holds protected evidence under either layout.
    ///
    /// The state files are resolved through the session layout, and a layout
    /// that cannot be resolved — a mid-migration recording — counts as
    /// protected, so its marker is never removed.
    private static func hasProtectedEvidence(in directory: URL) -> Bool {
        if protectedRootFiles.contains(where: { exists(directory.appendingPathComponent($0)) }) {
            return true
        }
        return protectedStateFiles.contains { file in
            guard let url = try? ScarecrowSessionLayout.url(file, in: directory) else { return true }
            return exists(url)
        }
    }

    func recoverCompletedImports() {
        guard Self.isDirectory(recordingsDirectory),
              let directories = try? FileManager.default.contentsOfDirectory(
                at: recordingsDirectory, includingPropertiesForKeys: nil, options: [.skipsHiddenFiles]) else { return }
        for directory in directories where directory.lastPathComponent.hasSuffix("_phone") {
            clearCompletedMarker(in: directory)
        }
    }

    func clearCompletedMarker(in directory: URL, ownedToken: String? = nil) {
        var markerRemoved = false
        do {
            guard directory.standardizedFileURL.deletingLastPathComponent().path == recordingsDirectory.standardizedFileURL.path,
                  Self.isDirectory(recordingsDirectory), Self.isDirectory(directory),
                  !Self.hasProtectedEvidence(in: directory) else { return }
            let markerURL = directory.appendingPathComponent(".active")
            guard Self.exists(markerURL) else { return }
            let (markerData, identity) = try Self.snapshot(markerURL, maximumBytes: 64 * 1_024)
            guard let marker = try JSONSerialization.jsonObject(with: markerData) as? [String: Any],
                  marker["owner"] as? String == "native-import-supervisor",
                  marker["phase"] as? String == "native-import-processing",
                  let token = marker["token"] as? String,
                  UUID(uuidString: token)?.uuidString.lowercased() == token else { return }
            if let ownedToken {
                guard token == ownedToken else { return }
            } else {
                guard let pid = marker["pid"] as? NSNumber,
                      pid.doubleValue == Double(pid.int32Value), pid.int32Value > 0,
                      let created = marker["create_time"] as? NSNumber,
                      created.doubleValue.isFinite, created.doubleValue > 0,
                      created.doubleValue <= Date().timeIntervalSince1970,
                      kill(pid.int32Value, 0) == -1, errno == ESRCH else { return }
                guard try verifiedCompletedImport(in: directory) else { return }
            }
            // The only owned-token caller follows the committer's validated
            // durable publication. Its unchanged exact marker needs no rehash.
            try beforeRemoval(markerURL)
            let (currentData, currentIdentity) = try Self.snapshot(markerURL, maximumBytes: 64 * 1_024)
            guard currentData == markerData, identity == currentIdentity,
                  !Self.hasProtectedEvidence(in: directory) else { return }
            try FileManager.default.removeItem(at: markerURL)
            markerRemoved = true
            try durability.synchronizeDirectory(at: directory)
        } catch {
            // Removal succeeded even if its directory flush failed. Preserve
            // that distinction while refresh continues with unrelated rows.
            let outcome = markerRemoved
                ? "Completed import marker removed; directory flush failed"
                : "Completed import marker retained"
            ScarecrowLog.shared.warning(ScarecrowLogCategory.importer,
                "\(outcome): \(error.localizedDescription)")
        }
    }

    private func verifiedCompletedImport(in directory: URL) throws -> Bool {
        let receiptData = try Self.snapshot(directory.appendingPathComponent("phone_import.json"), maximumBytes: 256 * 1_024).0
        let receipt = try PhoneImportReceipt.decodeCanonical(receiptData)
        _ = try ScarecrowCanonicalSessionID.validate(receipt.sessionID)
        guard receipt.status == "imported" else { return false }
        let indexData = try Self.snapshot(recordingsDirectory.appendingPathComponent(".native-import-index.json"),
                                          maximumBytes: 4 * 1_024 * 1_024).0
        let index = try decodeMacImportIndex(indexData)
        guard index.entries.values.filter({ $0.directory == directory.lastPathComponent }).count == 1,
              let entry = index[receipt.sessionID], entry.directory == directory.lastPathComponent,
              entry.audioSHA256 == receipt.audioSHA256, entry.audioBytes == receipt.audioByteCount,
              entry.eventsSHA256 == receipt.eventsSHA256, entry.eventsBytes == receipt.eventsByteCount,
              entry.manifestDigest == receipt.manifestDigest else { return false }
        try Self.verify(directory.appendingPathComponent("audio.wav"), bytes: receipt.audioByteCount, digest: receipt.audioSHA256)
        if let bytes = receipt.eventsByteCount, let digest = receipt.eventsSHA256 {
            let eventsURL = directory.appendingPathComponent("iphone_events.jsonl")
            try Self.verify(eventsURL, bytes: bytes, digest: digest)
            let events = try Self.snapshot(eventsURL, maximumBytes: Int(ScarecrowNearbyConstants.maximumEventsBytes)).0
            guard try ScarecrowEventsAsset.decodeCanonicalJSONL(events).eventCounts() == receipt.eventCounts else { return false }
        } else {
            // A true audio-only receipt does not bind an events source. The
            // committer writes an empty compatibility file, but its absence
            // cannot invalidate the verified audio-only receipt.
            guard receipt.eventsByteCount == nil, receipt.eventsSHA256 == nil else { return false }
            let eventsURL = directory.appendingPathComponent("iphone_events.jsonl")
            if Self.exists(eventsURL) {
                try Self.verify(eventsURL, bytes: 0, digest: Self.sha256(Data()))
            }
        }
        let projectionURL = directory.appendingPathComponent("transcript.jsonl")
        if Self.exists(projectionURL) {
            _ = try Self.snapshot(projectionURL, maximumBytes: Int(ScarecrowNearbyConstants.maximumEventsBytes))
        } else {
            // Unknown-only events and legacy audio-only imports have no known
            // projection content. Absence proves no speech completeness.
            guard receipt.eventCounts.values.allSatisfy({ $0 == 0 }) else { return false }
        }
        return true
    }

    private struct Identity: Equatable {
        let device: dev_t
        let inode: ino_t
        let size: off_t
        let modifiedSeconds: Int
        let modifiedNanoseconds: Int
        let changedSeconds: Int
        let changedNanoseconds: Int
    }

    private static func snapshot(_ url: URL, maximumBytes: Int) throws -> (Data, Identity) {
        let fd = open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { throw ScarecrowNearbyError.integrityMismatch }
        defer { close(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG,
              info.st_size >= 0, info.st_size <= maximumBytes else { throw ScarecrowNearbyError.integrityMismatch }
        let data = try FileHandle(fileDescriptor: fd, closeOnDealloc: false).read(upToCount: maximumBytes + 1) ?? Data()
        guard data.count == info.st_size else { throw ScarecrowNearbyError.integrityMismatch }
        return (data, .init(device: info.st_dev, inode: info.st_ino, size: info.st_size,
            modifiedSeconds: info.st_mtimespec.tv_sec, modifiedNanoseconds: info.st_mtimespec.tv_nsec,
            changedSeconds: info.st_ctimespec.tv_sec, changedNanoseconds: info.st_ctimespec.tv_nsec))
    }

    private static func verify(_ url: URL, bytes: Int64, digest: String) throws {
        guard bytes >= 0, bytes <= ScarecrowNearbyConstants.maximumPackageBytes else { throw ScarecrowNearbyError.integrityMismatch }
        let fd = open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { throw ScarecrowNearbyError.integrityMismatch }
        defer { close(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG, info.st_size == bytes else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        let file = FileHandle(fileDescriptor: fd, closeOnDealloc: false)
        var hasher = SHA256()
        var count: Int64 = 0
        while let data = try file.read(upToCount: 256 * 1_024), !data.isEmpty {
            count += Int64(data.count)
            guard count <= bytes else { throw ScarecrowNearbyError.integrityMismatch }
            hasher.update(data: data)
        }
        guard count == bytes, hasher.finalize().map({ String(format: "%02x", $0) }).joined() == digest else {
            throw ScarecrowNearbyError.integrityMismatch
        }
    }

    private static func sha256(_ data: Data) -> String { SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined() }
    private static func exists(_ url: URL) -> Bool { var info = stat(); return lstat(url.path, &info) == 0 }
    private static func isDirectory(_ url: URL) -> Bool {
        var info = stat(); return lstat(url.path, &info) == 0 && info.st_mode & S_IFMT == S_IFDIR
    }
}
