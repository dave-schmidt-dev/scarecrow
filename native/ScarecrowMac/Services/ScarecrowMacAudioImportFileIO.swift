import AVFAudio
import CryptoKit
import Darwin
import Foundation

enum ScarecrowMacAudioImportFileIO {
    private static let sourceChunkFrames: AVAudioFrameCount = 8_192
    private static let hashChunkBytes = 64 * 1_024

    struct StageNames {
        let finalName: String
        let partialName: String
        let manifestName: String
        let manifestPartialName: String

        init(stageID: UUID) {
            let identifier = stageID.uuidString.lowercased()
            finalName = identifier + ".wav"
            partialName = identifier + ".wav.partial"
            manifestName = identifier + ".json"
            manifestPartialName = identifier + ".json.partial"
        }
    }

    struct FileIdentity: Equatable {
        let device: dev_t
        let inode: ino_t
        let byteCount: Int64
        let modificationSeconds: Int64
        let modificationNanoseconds: Int64
        let changeSeconds: Int64
        let changeNanoseconds: Int64
    }

    static func expectedFormat(for url: URL) throws -> ScarecrowMacAudioImportSourceFormat {
        guard url.isFileURL else { throw ScarecrowMacAudioFileImportError.unsupportedFormat }
        switch url.pathExtension.lowercased() {
        case "wav": return .wav
        case "m4a": return .m4a
        case "mp3": return .mp3
        default: throw ScarecrowMacAudioFileImportError.unsupportedFormat
        }
    }

    static func openSource(_ url: URL) throws -> Int32 {
        let descriptor = Darwin.open(url.path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
        guard descriptor >= 0 else { throw ScarecrowMacAudioFileImportError.unsafeLocation }
        var info = stat()
        guard Darwin.fstat(descriptor, &info) == 0,
              info.st_mode & S_IFMT == S_IFREG,
              info.st_size >= 0 else {
            Darwin.close(descriptor)
            throw ScarecrowMacAudioFileImportError.unsafeLocation
        }
        return descriptor
    }

    static func fingerprint(fd: Int32) throws -> FileIdentity {
        var info = stat()
        guard Darwin.fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG, info.st_size >= 0 else {
            throw ScarecrowMacAudioFileImportError.unsafeLocation
        }
        return .init(
            device: info.st_dev,
            inode: info.st_ino,
            byteCount: Int64(info.st_size),
            modificationSeconds: Int64(info.st_mtimespec.tv_sec),
            modificationNanoseconds: Int64(info.st_mtimespec.tv_nsec),
            changeSeconds: Int64(info.st_ctimespec.tv_sec),
            changeNanoseconds: Int64(info.st_ctimespec.tv_nsec))
    }

    static func headerFormat(
        fd: Int32,
        byteCount: Int64
    ) throws -> ScarecrowMacAudioImportSourceFormat {
        var bytes = [UInt8](repeating: 0, count: 12)
        let count = bytes.withUnsafeMutableBytes { Darwin.pread(fd, $0.baseAddress, $0.count, 0) }
        guard count == bytes.count else { throw ScarecrowMacAudioFileImportError.invalidAudio }
        if Array(bytes[0..<4]) == Array("RIFF".utf8), Array(bytes[8..<12]) == Array("WAVE".utf8) {
            return .wav
        }
        if Array(bytes[4..<8]) == Array("ftyp".utf8) { return .m4a }
        let hasID3 = Array(bytes[0..<3]) == Array("ID3".utf8)
        let hasMPEGFrame = bytes[0] == 0xFF && (bytes[1] & 0xE0) == 0xE0
        if hasID3 || hasMPEGFrame { return .mp3 }
        if byteCount > 12 { throw ScarecrowMacAudioFileImportError.unsupportedFormat }
        throw ScarecrowMacAudioFileImportError.invalidAudio
    }

    static func estimateOutputFrames(sourceFrames: AVAudioFramePosition, sourceRate: Double) throws -> Int64 {
        guard sourceFrames > 0, sourceRate.isFinite, sourceRate > 0 else {
            throw ScarecrowMacAudioFileImportError.invalidAudio
        }
        let estimate = ceil(Double(sourceFrames) * Double(ScarecrowMacAudioFileImport.outputSampleRate) / sourceRate)
        guard estimate.isFinite, estimate > 0, estimate <= Double(ScarecrowMacAudioFileImport.maximumOutputFrames) else {
            throw ScarecrowMacAudioFileImportError.durationTooLong
        }
        return Int64(estimate)
    }

    static func prepareInbox(_ root: URL) throws -> Int32 {
        try ensureRoot(root)
        let inbox = root.appendingPathComponent(".audio_import_inbox", isDirectory: true)
        if mkdir(inbox.path, mode_t(0o700)) != 0, errno != EEXIST {
            throw ScarecrowMacAudioFileImportError.ioFailure
        }
        let descriptor = Darwin.open(inbox.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard descriptor >= 0 else { throw ScarecrowMacAudioFileImportError.unsafeLocation }
        var info = stat()
        guard Darwin.fstat(descriptor, &info) == 0,
              info.st_mode & S_IFMT == S_IFDIR,
              info.st_uid == geteuid(),
              Darwin.fchmod(descriptor, mode_t(0o700)) == 0 else {
            Darwin.close(descriptor)
            throw ScarecrowMacAudioFileImportError.unsafeLocation
        }
        return descriptor
    }

    static func openInbox(_ root: URL) throws -> Int32 {
        let inbox = root.appendingPathComponent(".audio_import_inbox", isDirectory: true)
        let descriptor = Darwin.open(inbox.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard descriptor >= 0 else { throw ScarecrowMacAudioFileImportError.unsafeLocation }
        var info = stat()
        guard Darwin.fstat(descriptor, &info) == 0,
              info.st_mode & S_IFMT == S_IFDIR,
              info.st_uid == geteuid(),
              info.st_mode & 0o077 == 0 else {
            Darwin.close(descriptor)
            throw ScarecrowMacAudioFileImportError.unsafeLocation
        }
        return descriptor
    }

    static func ensureRoot(_ root: URL) throws {
        guard root.isFileURL else { throw ScarecrowMacAudioFileImportError.unsafeLocation }
        var info = stat()
        if lstat(root.path, &info) == 0 {
            guard info.st_mode & S_IFMT == S_IFDIR else { throw ScarecrowMacAudioFileImportError.unsafeLocation }
            return
        }
        guard errno == ENOENT else { throw ScarecrowMacAudioFileImportError.ioFailure }
        do {
            try FileManager.default.createDirectory(
                at: root,
                withIntermediateDirectories: false,
                attributes: [.posixPermissions: 0o700])
        } catch { throw ScarecrowMacAudioFileImportError.ioFailure }
        guard lstat(root.path, &info) == 0, info.st_mode & S_IFMT == S_IFDIR else {
            throw ScarecrowMacAudioFileImportError.unsafeLocation
        }
    }

    static func digest(
        fd: Int32,
        byteCount: Int64,
        cancellation: ScarecrowMacAudioImportCancellation,
        onProgress: (Int64) -> Void = { _ in }
    ) throws -> String {
        var hasher = SHA256()
        let storage = UnsafeMutableRawPointer.allocate(byteCount: hashChunkBytes, alignment: 16)
        defer { storage.deallocate() }
        var offset: Int64 = 0
        while offset < byteCount {
            try ScarecrowMacAudioFileImport.checkCancellation(cancellation)
            let wanted = Int(min(Int64(hashChunkBytes), byteCount - offset))
            let count = Darwin.pread(fd, storage, wanted, off_t(offset))
            guard count > 0 else { throw ScarecrowMacAudioFileImportError.ioFailure }
            hasher.update(bufferPointer: UnsafeRawBufferPointer(start: storage, count: count))
            offset += Int64(count)
            onProgress(offset)
        }
        return hasher.finalize().map { String(format: "%02x", $0) }.joined()
    }

    static func verifySourceUnchanged(
        sourceFD: Int32,
        sourceURL: URL,
        initialIdentity: FileIdentity,
        expectedDigest: String,
        cancellation: ScarecrowMacAudioImportCancellation
    ) throws {
        guard try fingerprint(fd: sourceFD) == initialIdentity else {
            throw ScarecrowMacAudioFileImportError.sourceChanged
        }
        let pathFD = try openSource(sourceURL)
        defer { Darwin.close(pathFD) }
        guard try fingerprint(fd: pathFD) == initialIdentity else {
            throw ScarecrowMacAudioFileImportError.sourceChanged
        }
        let actualDigest = try digest(fd: sourceFD, byteCount: initialIdentity.byteCount, cancellation: cancellation)
        guard actualDigest == expectedDigest else { throw ScarecrowMacAudioFileImportError.sourceChanged }
    }

    static func decode(
        audioFile: AVAudioFile,
        sourceFormat: AVAudioFormat,
        outputFD: Int32,
        estimatedFrames: Int64,
        reservedFrames: Int64,
        cancellation: ScarecrowMacAudioImportCancellation,
        progress: ScarecrowMacAudioFileImport.ProgressHandler
    ) throws -> Int64 {
        let outputFormat = AVAudioFormat(
            commonFormat: .pcmFormatInt16,
            sampleRate: Double(ScarecrowMacAudioFileImport.outputSampleRate),
            channels: AVAudioChannelCount(ScarecrowMacAudioFileImport.outputChannels),
            interleaved: false)
        guard let outputFormat, let converter = AVAudioConverter(from: sourceFormat, to: outputFormat) else {
            throw ScarecrowMacAudioFileImportError.invalidAudio
        }
        converter.primeMethod = .normal
        var writtenFrames: Int64 = 0
        var sourceFrames: Int64 = 0
        var converterFinished = false
        let inputBuffer = AVAudioPCMBuffer(pcmFormat: sourceFormat, frameCapacity: sourceChunkFrames)!
        while true {
            try ScarecrowMacAudioFileImport.checkCancellation(cancellation)
            do { try audioFile.read(into: inputBuffer, frameCount: sourceChunkFrames) }
            catch { throw ScarecrowMacAudioFileImportError.invalidAudio }
            guard inputBuffer.frameLength > 0 else { break }
            sourceFrames += Int64(inputBuffer.frameLength)
            let reachedEndOfSource = audioFile.framePosition >= audioFile.length
            let capacity = try outputCapacity(
                inputFrames: Int64(inputBuffer.frameLength),
                sourceRate: sourceFormat.sampleRate)
            let status = try convert(
                input: inputBuffer,
                converter: converter,
                outputFormat: outputFormat,
                isEndOfStream: reachedEndOfSource,
                capacity: capacity,
                outputFD: outputFD,
                writtenFrames: &writtenFrames,
                frameLimit: reservedFrames,
                cancellation: cancellation)
            if status == .endOfStream {
                converterFinished = true
                break
            }
            guard status == .inputRanDry || status == .haveData else {
                throw ScarecrowMacAudioFileImportError.invalidAudio
            }
            progress(.init(
                phase: .decoding,
                framesDecoded: writtenFrames,
                totalFrames: estimatedFrames,
                bytesProcessed: Int64(audioFile.framePosition),
                totalBytes: Int64(audioFile.length)))
        }
        guard sourceFrames > 0 else { throw ScarecrowMacAudioFileImportError.invalidAudio }
        if !converterFinished {
            try flush(
                converter: converter,
                outputFormat: outputFormat,
                outputFD: outputFD,
                writtenFrames: &writtenFrames,
                frameLimit: reservedFrames,
                cancellation: cancellation)
        }
        return writtenFrames
    }

    static func outputCapacity(inputFrames: Int64, sourceRate: Double) throws -> AVAudioFrameCount {
        let estimate = ceil(Double(inputFrames) * Double(ScarecrowMacAudioFileImport.outputSampleRate) / sourceRate) + 1_024
        guard estimate.isFinite, estimate > 0, estimate <= 32_768 else {
            throw ScarecrowMacAudioFileImportError.invalidAudio
        }
        return AVAudioFrameCount(estimate)
    }

    static func convert(
        input: AVAudioPCMBuffer,
        converter: AVAudioConverter,
        outputFormat: AVAudioFormat,
        isEndOfStream: Bool,
        capacity: AVAudioFrameCount,
        outputFD: Int32,
        writtenFrames: inout Int64,
        frameLimit: Int64,
        cancellation: ScarecrowMacAudioImportCancellation
    ) throws -> AVAudioConverterOutputStatus {
        var pendingInput: AVAudioPCMBuffer? = input
        for _ in 0..<16 {
            try ScarecrowMacAudioFileImport.checkCancellation(cancellation)
            guard let output = AVAudioPCMBuffer(pcmFormat: outputFormat, frameCapacity: capacity) else {
                throw ScarecrowMacAudioFileImportError.invalidAudio
            }
            var conversionError: NSError?
            let status = converter.convert(to: output, error: &conversionError) { _, inputStatus in
                if let nextInput = pendingInput {
                    inputStatus.pointee = .haveData
                    pendingInput = nil
                    return nextInput
                }
                inputStatus.pointee = isEndOfStream ? .endOfStream : .noDataNow
                return nil
            }
            guard status != .error, conversionError == nil else {
                throw ScarecrowMacAudioFileImportError.invalidAudio
            }
            try write(output, to: outputFD, writtenFrames: &writtenFrames, frameLimit: frameLimit)
            if status == .inputRanDry, pendingInput == nil, !isEndOfStream { return status }
            if status == .endOfStream { return status }
        }
        throw ScarecrowMacAudioFileImportError.invalidAudio
    }

    static func flush(
        converter: AVAudioConverter,
        outputFormat: AVAudioFormat,
        outputFD: Int32,
        writtenFrames: inout Int64,
        frameLimit: Int64,
        cancellation: ScarecrowMacAudioImportCancellation
    ) throws {
        for _ in 0..<64 {
            try ScarecrowMacAudioFileImport.checkCancellation(cancellation)
            guard let output = AVAudioPCMBuffer(pcmFormat: outputFormat, frameCapacity: 4_096) else {
                throw ScarecrowMacAudioFileImportError.invalidAudio
            }
            var conversionError: NSError?
            let status = converter.convert(to: output, error: &conversionError) { _, inputStatus in
                inputStatus.pointee = .endOfStream
                return nil
            }
            guard status != .error, conversionError == nil else {
                throw ScarecrowMacAudioFileImportError.invalidAudio
            }
            try write(output, to: outputFD, writtenFrames: &writtenFrames, frameLimit: frameLimit)
            if status == .endOfStream { return }
        }
        throw ScarecrowMacAudioFileImportError.invalidAudio
    }

    static func write(
        _ buffer: AVAudioPCMBuffer,
        to fd: Int32,
        writtenFrames: inout Int64,
        frameLimit: Int64
    ) throws {
        let count = Int(buffer.frameLength)
        guard count >= 0 else { throw ScarecrowMacAudioFileImportError.invalidAudio }
        guard count > 0 else { return }
        let (updated, overflow) = writtenFrames.addingReportingOverflow(Int64(count))
        guard !overflow, updated <= frameLimit,
              updated <= ScarecrowMacAudioFileImport.maximumOutputFrames else {
            throw ScarecrowMacAudioFileImportError.outputTooLarge
        }
        guard let samples = buffer.int16ChannelData?[0] else {
            throw ScarecrowMacAudioFileImportError.invalidAudio
        }
        let bytes = Data(bytes: samples, count: count * MemoryLayout<Int16>.size)
        try writeAll(bytes, to: fd)
        writtenFrames = updated
    }

    static func writeWAVHeader(dataBytes: Int64, to fd: Int32) throws {
        guard dataBytes >= 0, dataBytes <= UInt32.max - 36 else {
            throw ScarecrowMacAudioFileImportError.outputTooLarge
        }
        var header = Data()
        header.append(contentsOf: "RIFF".utf8)
        header.appendLE(UInt32(dataBytes + 36))
        header.append(contentsOf: "WAVEfmt ".utf8)
        header.appendLE(UInt32(16))
        header.appendLE(UInt16(1))
        header.appendLE(UInt16(ScarecrowMacAudioFileImport.outputChannels))
        header.appendLE(UInt32(ScarecrowMacAudioFileImport.outputSampleRate))
        header.appendLE(UInt32(ScarecrowMacAudioFileImport.outputSampleRate * ScarecrowMacAudioFileImport.outputChannels * 2))
        header.appendLE(UInt16(ScarecrowMacAudioFileImport.outputChannels * 2))
        header.appendLE(UInt16(16))
        header.append(contentsOf: "data".utf8)
        header.appendLE(UInt32(dataBytes))
        guard header.count == 44 else { throw ScarecrowMacAudioFileImportError.ioFailure }
        try pwriteAll(header, to: fd, offset: 0)
    }

    static func writeAll(_ data: Data, to fd: Int32) throws {
        try data.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { throw ScarecrowMacAudioFileImportError.ioFailure }
            var offset = 0
            while offset < raw.count {
                let count = Darwin.write(fd, base.advanced(by: offset), raw.count - offset)
                if count < 0 && errno == EINTR { continue }
                guard count > 0 else { throw ScarecrowMacAudioFileImportError.ioFailure }
                offset += count
            }
        }
    }

    static func pwriteAll(_ data: Data, to fd: Int32, offset start: off_t) throws {
        try data.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { throw ScarecrowMacAudioFileImportError.ioFailure }
            var written = 0
            while written < raw.count {
                let count = Darwin.pwrite(fd, base.advanced(by: written), raw.count - written, start + off_t(written))
                if count < 0 && errno == EINTR { continue }
                guard count > 0 else { throw ScarecrowMacAudioFileImportError.ioFailure }
                written += count
            }
        }
    }

    static func inspectOutput(
        _ url: URL,
        expectedFrameCount: Int64,
        cancellation: ScarecrowMacAudioImportCancellation
    ) throws -> (digest: String, byteCount: Int64) {
        let fd = Darwin.open(url.path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { throw ScarecrowMacAudioFileImportError.ioFailure }
        defer { Darwin.close(fd) }
        let identity = try fingerprint(fd: fd)
        let (expectedDataBytes, overflow) = expectedFrameCount.multipliedReportingOverflow(by: 2)
        guard !overflow, identity.byteCount == expectedDataBytes + 44 else {
            throw ScarecrowMacAudioFileImportError.ioFailure
        }
        guard let wav = ScarecrowRecoveryWAV.inspect(url, unfinalized: false),
              wav.sampleRate == ScarecrowMacAudioFileImport.outputSampleRate,
              wav.blockAlign == 2,
              wav.frames == expectedFrameCount else {
            throw ScarecrowMacAudioFileImportError.invalidAudio
        }
        let audioFile: AVAudioFile
        do { audioFile = try AVAudioFile(forReading: url) }
        catch { throw ScarecrowMacAudioFileImportError.invalidAudio }
        guard audioFile.length == expectedFrameCount,
              Int(audioFile.processingFormat.channelCount) == ScarecrowMacAudioFileImport.outputChannels,
              audioFile.processingFormat.sampleRate == Double(ScarecrowMacAudioFileImport.outputSampleRate) else {
            throw ScarecrowMacAudioFileImportError.invalidAudio
        }
        let fileDigest = try digest(fd: fd, byteCount: identity.byteCount, cancellation: cancellation)
        return (fileDigest, identity.byteCount)
    }

    static func removeRegularStage(named name: String, from directoryFD: Int32) throws {
        var info = stat()
        if Darwin.fstatat(directoryFD, name, &info, AT_SYMLINK_NOFOLLOW) != 0 {
            if errno == ENOENT { return }
            throw ScarecrowMacAudioFileImportError.ioFailure
        }
        guard info.st_mode & S_IFMT == S_IFREG else {
            throw ScarecrowMacAudioFileImportError.unsafeLocation
        }
        guard Darwin.unlinkat(directoryFD, name, 0) == 0 else {
            throw ScarecrowMacAudioFileImportError.ioFailure
        }
    }

    static func entryExists(_ name: String, in directoryFD: Int32) -> Bool {
        var info = stat()
        return Darwin.fstatat(directoryFD, name, &info, AT_SYMLINK_NOFOLLOW) == 0
    }

    static func cleanup(names: StageNames, recordingsRoot: URL, directoryFD: Int32) {
        let descriptor: Int32
        if directoryFD >= 0 {
            descriptor = directoryFD
        } else if let opened = try? openInbox(recordingsRoot) {
            descriptor = opened
        } else {
            return
        }
        _ = Darwin.unlinkat(descriptor, names.partialName, 0)
        _ = Darwin.unlinkat(descriptor, names.finalName, 0)
        _ = Darwin.unlinkat(descriptor, names.manifestName, 0)
        _ = Darwin.unlinkat(descriptor, names.manifestPartialName, 0)
        if directoryFD < 0 { Darwin.close(descriptor) }
    }

}

private extension Data {
    mutating func appendLE<T: FixedWidthInteger>(_ value: T) {
        var little = value.littleEndian
        Swift.withUnsafeBytes(of: &little) { append(contentsOf: $0) }
    }
}
