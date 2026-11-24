import CryptoKit
import Darwin
import Foundation

/// Prepares a private, verified clip without reading or hashing audio on the main actor.
enum ScarecrowSavedLineAudioSlice {
    private static let readSize = 1_048_576

    static func prepare(
        detail: ScarecrowSavedRecordingDetail,
        range: ScarecrowSavedLineFrameRange
    ) throws -> URL {
        guard range.startFrame >= 0,
              range.endFrame > range.startFrame,
              range.endFrame <= detail.wavFrameCount else {
            throw ScarecrowSavedLinePlaybackError.rangeUnavailable
        }
        let pcmByteCount = range.frameCount * 2
        guard pcmByteCount <= Int64(UInt32.max) - 36 else {
            throw ScarecrowSavedLinePlaybackError.rangeUnavailable
        }

        let sourceDescriptor = detail.audioURL.path.withCString {
            Darwin.open($0, O_RDONLY | O_NOFOLLOW)
        }
        guard sourceDescriptor >= 0 else {
            throw ScarecrowSavedLinePlaybackError.sourceMismatch
        }
        let source = FileHandle(fileDescriptor: sourceDescriptor, closeOnDealloc: false)
        var sourceOpen = true
        defer {
            if sourceOpen { try? source.close() }
        }

        var fileInfo = stat()
        guard Darwin.fstat(sourceDescriptor, &fileInfo) == 0,
              fileInfo.st_mode & S_IFMT == S_IFREG,
              fileInfo.st_size == detail.audioByteCount else {
            throw ScarecrowSavedLinePlaybackError.sourceMismatch
        }
        let fileByteCount = Int64(fileInfo.st_size)
        try source.seek(toOffset: 0)
        guard let wavHeader = try source.read(upToCount: 44), wavHeader.count == 44,
              try ScarecrowSavedLineTimeline.decodeMono16kFrameCount(
                wavHeader: wavHeader, fileByteCount: fileByteCount) == detail.wavFrameCount else {
            throw ScarecrowSavedLinePlaybackError.invalidWAV
        }

        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-saved-line-\(UUID().uuidString)", isDirectory: true)
        let createdDirectory = directory.path.withCString { Darwin.mkdir($0, S_IRWXU) == 0 }
        guard createdDirectory else {
            throw ScarecrowSavedLinePlaybackError.playbackUnavailable("Saved line playback could not prepare audio.")
        }
        let outputURL = directory.appendingPathComponent("slice.wav")
        let outputDescriptor = outputURL.path.withCString {
            Darwin.open($0, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, S_IRUSR | S_IWUSR)
        }
        guard outputDescriptor >= 0 else {
            try? FileManager.default.removeItem(at: directory)
            throw ScarecrowSavedLinePlaybackError.playbackUnavailable("Saved line playback could not prepare audio.")
        }
        let output = FileHandle(fileDescriptor: outputDescriptor, closeOnDealloc: false)
        var outputOpen = true
        var published = false
        defer {
            if outputOpen { try? output.close() }
            if !published { try? FileManager.default.removeItem(at: directory) }
        }

        try output.write(contentsOf: makeWAVHeader(pcmByteCount: UInt32(pcmByteCount)))
        let requestedStart = 44 + range.startFrame * 2
        let requestedEnd = requestedStart + pcmByteCount
        var fileOffset: Int64 = 44
        var copiedByteCount: Int64 = 0
        var digest = SHA256()
        digest.update(data: wavHeader)

        while true {
            try Task.checkCancellation()
            guard let chunk = try source.read(upToCount: readSize), !chunk.isEmpty else { break }
            digest.update(data: chunk)
            let chunkStart = fileOffset
            let chunkEnd = chunkStart + Int64(chunk.count)
            let copyStart = max(chunkStart, requestedStart)
            let copyEnd = min(chunkEnd, requestedEnd)
            if copyStart < copyEnd {
                let lower = Int(copyStart - chunkStart)
                let upper = Int(copyEnd - chunkStart)
                try output.write(contentsOf: chunk.subdata(in: lower..<upper))
                copiedByteCount += Int64(upper - lower)
            }
            fileOffset = chunkEnd
        }

        let actualDigest = digest.finalize().map { String(format: "%02x", $0) }.joined()
        guard fileOffset == fileByteCount,
              copiedByteCount == pcmByteCount,
              actualDigest == detail.audioSHA256 else {
            throw ScarecrowSavedLinePlaybackError.sourceMismatch
        }
        try output.synchronize()
        try output.close()
        outputOpen = false
        try source.close()
        sourceOpen = false
        published = true
        return outputURL
    }

    static func remove(_ fileURL: URL) {
        try? FileManager.default.removeItem(at: fileURL.deletingLastPathComponent())
    }

    private static func makeWAVHeader(pcmByteCount: UInt32) -> Data {
        var data = Data()
        func append32(_ value: UInt32) {
            data.append(contentsOf: withUnsafeBytes(of: value.littleEndian, Array.init))
        }
        func append16(_ value: UInt16) {
            data.append(contentsOf: withUnsafeBytes(of: value.littleEndian, Array.init))
        }
        data.append(contentsOf: Array("RIFF".utf8))
        append32(36 + pcmByteCount)
        data.append(contentsOf: Array("WAVEfmt ".utf8))
        append32(16)
        append16(1)
        append16(1)
        append32(16_000)
        append32(32_000)
        append16(2)
        append16(16)
        data.append(contentsOf: Array("data".utf8))
        append32(pcmByteCount)
        return data
    }
}
