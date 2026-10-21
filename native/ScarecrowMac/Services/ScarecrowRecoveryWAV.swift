import Darwin
import Foundation

/// What a capture WAV holds, read without ever opening it for writing.
///
/// A recorder that died mid-capture leaves the RIFF and `data` sizes at their
/// open-time values (often zero) while every recorded frame is on disk, so the
/// length comes from the file size, not from the header.
public struct ScarecrowRecoveryWAVInfo: Equatable, Sendable {
    public let sampleRate: Int
    public let blockAlign: Int
    /// Where the audio frames start, which is also where the `data` size field ends.
    public let dataOffset: Int64
    /// The size the header claims, which may be zero or stale.
    public let declaredDataBytes: Int64
    public let fileSize: Int64
    /// Whole frames actually present and believed, in bytes.
    public let dataBytes: Int64

    public var frames: Int64 { dataBytes / Int64(blockAlign) }
    public var duration: Double { Double(frames) / Double(sampleRate) }
    /// True when the header does not describe the bytes on disk.
    public var headerDiffers: Bool { declaredDataBytes != dataBytes }
}

public enum ScarecrowRecoveryWAV {
    private static let maxHeader = 4096
    private static let pcmFormats: Set<UInt16> = [1, 3, 0xFFFE]

    /// Parses `url` read-only. Returns nil for anything that is not a plain PCM WAV.
    ///
    /// - Parameter unfinalized: the writer's `.incomplete` sentinel exists, so the
    ///   header size is not trusted even when it is non-zero.
    public static func inspect(_ url: URL, unfinalized: Bool) -> ScarecrowRecoveryWAVInfo? {
        guard let (handle, size) = openRegular(url) else { return nil }
        defer { try? handle.close() }
        guard let head = try? handle.read(upToCount: maxHeader) else { return nil }
        return parse(head: head, fileSize: size, unfinalized: unfinalized)
    }

    /// Pure header parse, separate from file access so it can be tested on bytes.
    static func parse(head: Data, fileSize: Int64, unfinalized: Bool) -> ScarecrowRecoveryWAVInfo? {
        let bytes = [UInt8](head)
        guard bytes.count >= 12, bytes[0..<4].elementsEqual("RIFF".utf8),
              bytes[8..<12].elementsEqual("WAVE".utf8) else { return nil }
        func u16(_ at: Int) -> Int { Int(bytes[at]) | Int(bytes[at + 1]) << 8 }
        func u32(_ at: Int) -> Int64 {
            Int64(bytes[at]) | Int64(bytes[at + 1]) << 8 | Int64(bytes[at + 2]) << 16 | Int64(bytes[at + 3]) << 24
        }
        var offset = 12
        var sampleRate = 0
        var blockAlign = 0
        while offset + 8 <= bytes.count {
            let id = String(decoding: bytes[offset..<offset + 4], as: UTF8.self)
            let chunkSize = u32(offset + 4)
            let body = offset + 8
            if id == "fmt " {
                guard chunkSize >= 16, body + 16 <= bytes.count,
                      pcmFormats.contains(UInt16(u16(body))) else { return nil }
                sampleRate = Int(u32(body + 4))
                blockAlign = u16(body + 12)
            } else if id == "data" {
                guard sampleRate > 0, blockAlign > 0 else { return nil }
                let available = fileSize - Int64(body)
                guard available > 0 else { return nil }
                let trusted = !unfinalized && chunkSize > 0 && chunkSize != 0xFFFF_FFFF && chunkSize <= available
                let claimed = trusted ? chunkSize : available
                let whole = claimed - claimed % Int64(blockAlign)
                guard whole > 0 else { return nil }
                return .init(sampleRate: sampleRate, blockAlign: blockAlign, dataOffset: Int64(body),
                             declaredDataBytes: chunkSize, fileSize: fileSize, dataBytes: whole)
            }
            offset = body + Int(chunkSize) + Int(chunkSize & 1)
            if offset < 0 { return nil }
        }
        return nil
    }

    /// Writes a playable copy of `source` into `directory`, leaving `source` untouched.
    ///
    /// The copy keeps the original header and chunks, with the RIFF and `data`
    /// sizes corrected and any trailing partial frame left out. `progress`
    /// receives the fraction written; the copy stops early if the task is cancelled.
    public static func writePlayableCopy(
        of source: URL, info: ScarecrowRecoveryWAVInfo, to destination: URL,
        progress: (Double) -> Void = { _ in }
    ) throws {
        let riffLimit = Int64(UInt32.max)
        guard info.dataOffset + info.dataBytes - 8 <= riffLimit, let (reader, size) = openRegular(source),
              size >= info.dataOffset + info.dataBytes else { throw CocoaError(.fileReadCorruptFile) }
        defer { try? reader.close() }
        guard FileManager.default.createFile(atPath: destination.path, contents: nil,
                                             attributes: [.posixPermissions: 0o600]),
              let writer = try? FileHandle(forWritingTo: destination) else { throw CocoaError(.fileWriteUnknown) }
        defer { try? writer.close() }
        var header = Data(try reader.read(upToCount: Int(info.dataOffset)) ?? Data())
        guard header.count == Int(info.dataOffset) else { throw CocoaError(.fileReadCorruptFile) }
        header.replaceSubrange(4..<8, with: littleEndian32(info.dataOffset + info.dataBytes - 8))
        header.replaceSubrange(Int(info.dataOffset) - 4..<Int(info.dataOffset), with: littleEndian32(info.dataBytes))
        try writer.write(contentsOf: header)
        var remaining = info.dataBytes
        while remaining > 0 {
            try Task.checkCancellation()
            guard let chunk = try reader.read(upToCount: Int(min(1 << 20, remaining))), !chunk.isEmpty else {
                throw CocoaError(.fileReadCorruptFile)
            }
            try writer.write(contentsOf: chunk)
            remaining -= Int64(chunk.count)
            progress(Double(info.dataBytes - remaining) / Double(info.dataBytes))
        }
    }

    private static func littleEndian32(_ value: Int64) -> Data {
        Data((0..<4).map { UInt8(truncatingIfNeeded: value >> (8 * Int64($0))) })
    }

    private static func openRegular(_ url: URL) -> (FileHandle, Int64)? {
        let descriptor = Darwin.open(url.path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
        guard descriptor >= 0 else { return nil }
        var info = stat()
        guard fstat(descriptor, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG, info.st_size >= 0 else {
            Darwin.close(descriptor)
            return nil
        }
        return (FileHandle(fileDescriptor: descriptor, closeOnDealloc: true), Int64(info.st_size))
    }
}
