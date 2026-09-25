import AppKit
import AVFAudio
import CloudKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

/// Speech-stack daemon protocol version supported by this client.
public enum ScarecrowSpeechDaemonProtocol {
    public static let version = 2
    public static let requestFrameType: UInt8 = 1
    public static let resultFrameType: UInt8 = 2
    public static let errorFrameType: UInt8 = 3

    public static func request(audioPath: String, requestID: String = UUID().uuidString, timeout: TimeInterval) throws -> Data {
        let payload = try JSONSerialization.data(withJSONObject: [
            "protocol_version": version,
            "request_id": requestID,
            "kind": "stt_path",
            "params": ["audio_path": audioPath],
            "lane": "interactive",
            "timeout": timeout,
        ], options: [])
        return frame(type: requestFrameType, payload: payload)
    }

    public static func frame(type: UInt8, payload: Data) -> Data {
        var length = UInt32(payload.count + 1).bigEndian
        var data = Data(bytes: &length, count: MemoryLayout<UInt32>.size)
        data.append(type)
        data.append(payload)
        return data
    }

    public static func transcript(frameType: UInt8, payload: Data) throws -> String {
        guard let object = try JSONSerialization.jsonObject(with: payload) as? [String: Any] else {
            throw ScarecrowMacError.speechStack("malformed response")
        }
        if frameType == errorFrameType {
            let errorClass = (object["error_class"] as? String) ?? (object["error_type"] as? String) ?? ""
            let message = (object["message"] as? String) ?? "speech daemon error"
            if errorClass.caseInsensitiveCompare("busy") == .orderedSame { throw ScarecrowMacError.busy }
            if errorClass.caseInsensitiveCompare("timeout") == .orderedSame { throw ScarecrowMacError.timeout("speech request") }
            throw ScarecrowMacError.speechStack(message)
        }
        guard frameType == resultFrameType,
              let result = object["result"] as? [String: Any],
              let text = result["text"] as? String else {
            throw ScarecrowMacError.speechStack("response has no transcript")
        }
        return text
    }
}

/// A single framed request/response over the speech-stack Unix-domain socket.
public struct ScarecrowUnixSpeechStack: ScarecrowSpeechStack {
    public let socketPath: String
    public let maximumResponseBytes: Int

    public init(socketPath: String, maximumResponseBytes: Int = 64 * 1024) {
        self.socketPath = socketPath
        self.maximumResponseBytes = maximumResponseBytes
    }

    public func transcribe(wavURL: URL, timeout: TimeInterval) async throws -> String {
        try await withTimeout(seconds: timeout, operation: "speech request") {
            try Self.sendRequest(
                socketPath: socketPath,
                wavURL: wavURL,
                maximumResponseBytes: maximumResponseBytes,
                timeout: timeout)
        }
    }

    private static func sendRequest(
        socketPath: String,
        wavURL: URL,
        maximumResponseBytes: Int,
        timeout: TimeInterval
    ) throws -> String {
        if socketPath.isEmpty { throw ScarecrowMacError.speechStack("socket path is empty") }
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { throw ScarecrowMacError.speechStack("could not open socket") }
        defer { _ = close(fd) }
        var socketTimeout = timeval(
            tv_sec: Int(timeout.rounded(.down)),
            tv_usec: Int32((timeout.truncatingRemainder(dividingBy: 1) * 1_000_000).rounded()))
        guard setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &socketTimeout, socklen_t(MemoryLayout<timeval>.size)) == 0,
              setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &socketTimeout, socklen_t(MemoryLayout<timeval>.size)) == 0 else {
            throw ScarecrowMacError.speechStack("could not configure socket timeout")
        }
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let pathBytes = Array(socketPath.utf8) + [0]
        guard pathBytes.count <= MemoryLayout.size(ofValue: address.sun_path) else { throw ScarecrowMacError.speechStack("socket path is too long") }
        withUnsafeMutableBytes(of: &address.sun_path) { destination in
            destination.copyBytes(from: pathBytes)
        }
        let addressLength = socklen_t(MemoryLayout<sockaddr_un>.size)
        let connected = withUnsafePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, addressLength) }
        }
        guard connected == 0 else {
            if errno == EBUSY { throw ScarecrowMacError.busy }
            throw ScarecrowMacError.speechStack(String(cString: strerror(errno)))
        }
        let request = try ScarecrowSpeechDaemonProtocol.request(audioPath: wavURL.path, timeout: timeout)
        var sent = 0
        while sent < request.count {
            let count = request.withUnsafeBytes { bytes in
                send(fd, bytes.baseAddress?.advanced(by: sent), request.count - sent, 0)
            }
            guard count > 0 else { throw ScarecrowMacError.speechStack("request was not fully sent") }
            sent += count
        }
        let header = try receiveExactly(fd: fd, count: MemoryLayout<UInt32>.size)
        let frameLength = header.withUnsafeBytes { UInt32(bigEndian: $0.loadUnaligned(as: UInt32.self)) }
        guard frameLength >= 1, frameLength <= maximumResponseBytes else {
            throw ScarecrowMacError.speechStack("empty or oversized response")
        }
        let body = try receiveExactly(fd: fd, count: Int(frameLength))
        guard let frameType = body.first else { throw ScarecrowMacError.speechStack("empty response") }
        return try ScarecrowSpeechDaemonProtocol.transcript(frameType: frameType, payload: body.dropFirst())
    }

    private static func receiveExactly(fd: Int32, count: Int) throws -> Data {
        var result = Data()
        var buffer = [UInt8](repeating: 0, count: min(4096, count))
        while result.count < count {
            let received = recv(fd, &buffer, min(buffer.count, count - result.count), 0)
            if received < 0, errno == EAGAIN || errno == EWOULDBLOCK {
                throw ScarecrowMacError.timeout("speech request")
            }
            guard received > 0 else { throw ScarecrowMacError.speechStack("connection closed before a complete response") }
            result.append(contentsOf: buffer[0..<received])
        }
        return result
    }
}

public enum ScarecrowSpeechStackEndpoint {
    public static let defaultsKey = "SpeechStackSocketPath"

    public static func resolve(defaults: UserDefaults = .standard, bundle: Bundle = .main) -> String? {
        resolve(
            override: defaults.string(forKey: defaultsKey),
            stamped: bundle.object(forInfoDictionaryKey: defaultsKey) as? String)
    }

    public static func resolve(override: String?, stamped: String?) -> String? {
        [override, stamped]
            .compactMap { $0?.trimmingCharacters(in: .whitespacesAndNewlines) }
            .first { !$0.isEmpty }
    }
}

public struct ScarecrowLatestSession: Equatable, Sendable {
    public let sessionID: String
    public let recordedAt: Date?

    public init(sessionID: String, recordedAt: Date? = nil) throws {
        guard ScarecrowMacCoordinator.isValidSessionID(sessionID) else { throw ScarecrowMacError.invalidSessionID }
        self.sessionID = sessionID
        self.recordedAt = recordedAt
    }
}

public protocol ScarecrowLatestSessionProviding: Sendable {
    func fetchLatestSession() async throws -> ScarecrowLatestSession
}

/// The pointer is a single exact record. There are no queries, indexes,
/// subscriptions, or directory scans in the Mac lane.
public struct ScarecrowCloudKitLatestSessionProvider: ScarecrowLatestSessionProviding, @unchecked Sendable {
    public static let recordName = "latest-session"
    public static let recordType = "LatestSession"

    private let database: any ScarecrowCloudDatabase
    private let fetchTimeout: TimeInterval

    public init(database: any ScarecrowCloudDatabase, fetchTimeout: TimeInterval = 10) {
        self.database = database
        self.fetchTimeout = fetchTimeout
    }

    public func fetchLatestSession() async throws -> ScarecrowLatestSession {
        do {
            let record = try await withTimeout(seconds: fetchTimeout, operation: "Latest iCloud session fetch") {
                try await database.record(for: CKRecord.ID(recordName: Self.recordName))
            }
            guard record.recordType == Self.recordType, record.recordID.recordName == Self.recordName,
                  let sessionID = record["session_id"] as? String else {
                throw ScarecrowMacError.invalidRecord("LatestSession pointer is incomplete")
            }
            let recordedAt = (record["created_at"] as? Date) ?? (record["recorded_at"] as? Date)
            return try ScarecrowLatestSession(sessionID: sessionID, recordedAt: recordedAt)
        } catch let error as ScarecrowCloudError {
            switch error {
            case .accountUnavailable: throw ScarecrowMacError.accountUnavailable
            case .permissionDenied: throw ScarecrowMacError.permissionDenied
            case .recordNotFound: throw ScarecrowMacError.recordNotFound(Self.recordName)
            default: throw ScarecrowMacError.invalidRecord(error.localizedDescription)
            }
        } catch is TimeoutError {
            throw ScarecrowMacError.timeout("Latest iCloud session fetch")
        } catch let error as ScarecrowMacError {
            throw error
        } catch {
            throw ScarecrowMacError.invalidRecord(error.localizedDescription)
        }
    }
}
