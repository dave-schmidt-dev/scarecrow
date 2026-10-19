import Foundation

/// The Mac refused a phone package because the recordings volume would drop
/// below its free-space floor. Retryable: the phone keeps the recording and
/// delivers it again once space is freed.
public struct ScarecrowMacImportQuotaError: LocalizedError, Equatable, Sendable {
    public let requiredBytes: Int64
    public let availableBytes: Int64

    public var errorDescription: String? {
        "Not enough free disk space for this phone recording. Free some space and the iPhone will send it again."
    }
}

/// Aggregate disk-space admission for phone imports. Each in-flight transfer
/// reserves twice its declared bytes, because the transfer stage and the
/// canonical copy coexist until commit, and is admitted only while the volume
/// keeps `floorBytes` free after every reservation. A paired peer therefore
/// cannot fill the disk with one large package or a stream of them.
public final class ScarecrowMacImportQuota: @unchecked Sendable {
    public typealias Capacity = @Sendable () throws -> Int64

    public static let defaultFloorBytes: Int64 = 5 * 1_024 * 1_024 * 1_024

    private let capacity: Capacity
    private let floorBytes: Int64
    private let lock = NSLock()
    private var reservations: [UUID: Int64] = [:]

    public convenience init(recordingsDirectory: URL, floorBytes: Int64 = defaultFloorBytes) {
        self.init(floorBytes: floorBytes) {
            try Self.availableCapacity(near: recordingsDirectory)
        }
    }

    init(floorBytes: Int64, capacity: @escaping Capacity) {
        self.floorBytes = max(0, floorBytes)
        self.capacity = capacity
    }

    public var reservedBytes: Int64 { lock.withLock { reservations.values.reduce(0, +) } }

    /// Reserves space for one package or throws `ScarecrowMacImportQuotaError`.
    /// Release the returned token on every exit path.
    public func reserve(audioBytes: Int64, eventsBytes: Int64?) throws -> UUID {
        let available = try capacity()
        return try lock.withLock {
            guard audioBytes >= 0, (eventsBytes ?? 0) >= 0 else {
                throw ScarecrowMacImportQuotaError(requiredBytes: .max, availableBytes: available)
            }
            let (package, packageOverflow) = audioBytes.addingReportingOverflow(eventsBytes ?? 0)
            let (staged, stagedOverflow) = package.multipliedReportingOverflow(by: 2)
            let (withFloor, floorOverflow) = staged.addingReportingOverflow(floorBytes)
            let (required, reservedOverflow) = withFloor.addingReportingOverflow(
                reservations.values.reduce(0, +))
            guard !(packageOverflow || stagedOverflow || floorOverflow || reservedOverflow),
                  required <= available else {
                throw ScarecrowMacImportQuotaError(
                    requiredBytes: required, availableBytes: available)
            }
            let token = UUID()
            reservations[token] = staged
            return token
        }
    }

    public func release(_ token: UUID) { _ = lock.withLock { reservations.removeValue(forKey: token) } }

    /// Free bytes for important usage on the volume holding `directory`, read
    /// from its nearest existing ancestor because the library may not exist yet.
    static func availableCapacity(near directory: URL) throws -> Int64 {
        var url = directory.standardizedFileURL
        while !FileManager.default.fileExists(atPath: url.path), url.path != "/" {
            url = url.deletingLastPathComponent()
        }
        let values = try url.resourceValues(forKeys: [.volumeAvailableCapacityForImportantUsageKey])
        guard let bytes = values.volumeAvailableCapacityForImportantUsage else {
            throw CocoaError(.fileReadUnknown)
        }
        return bytes
    }
}
