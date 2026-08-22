import Foundation

/// Owner-only s16le WAV writer.
///
/// Hand-rolled rather than `AVAudioFile` for one reason that matters to the
/// contract: this file must be testable with no audio hardware and no session
/// category, and it must control the exact moment durability is proven.
/// `AVAudioFile` owns its own close semantics; INV-1 requires that we own them.
///
/// INV-2 applied one device inward: exactly one thread ever touches this handle.
/// The type carries no locks because it is never shared — the session writer's
/// serial queue is its single owner, and nothing else is given a reference.
final class WAVWriter {
    /// Present from the moment the file exists until durability is *proven*.
    /// Its absence is the only evidence a reader may accept that the file is
    /// complete. Written first, removed last.
    static let incompleteSuffix = "incomplete"

    let url: URL
    let incompleteMarkerURL: URL
    private let sampleRate: Int
    private let channels: Int
    private var handle: FileHandle
    private(set) var sampleCount: Int = 0
    private(set) var isClosed = false
    /// Separate from `isClosed` on purpose.  Both states stop writes, but only
    /// one of them has a durable file behind it, and a single flag would make
    /// `closeDurably` answer "abandoned" with the verdict belonging to
    /// "already finished".
    private var isAbandoned = false

    private static let headerByteCount = 44

    /// The largest data chunk a RIFF header can describe.  Both size fields are
    /// `UInt32`, and the RIFF field carries the 36 bytes of header on top.
    ///
    /// Swift's `UInt32(_:)` **traps** on overflow rather than wrapping, so
    /// without this the close of a >4 GiB recording is a crash on the one path
    /// whose entire job is not losing the recording.  Roughly 37 hours of
    /// 16 kHz mono — remote, and this app records continuously.
    static let riffCeiling = Int(UInt32.max) - 36
    private let maxDataByteCount: Int

    /// `maxDataByteCount` is a parameter only so the refusal above it can be
    /// reached by a test without writing four gigabytes.  Production never
    /// passes it.
    init(
        url: URL,
        sampleRate: Int,
        channels: Int = 1,
        maxDataByteCount: Int = WAVWriter.riffCeiling
    ) throws {
        self.url = url
        self.incompleteMarkerURL = url.appendingPathExtension(WAVWriter.incompleteSuffix)
        self.sampleRate = sampleRate
        self.channels = channels
        self.maxDataByteCount = maxDataByteCount

        // Marker before bytes: a crash between these two lines must leave a file
        // that reads as incomplete, never one that reads as complete-and-empty.
        //
        // Guarded like every other step of the start, and it was not.  An
        // unguarded `try` here throws a raw Foundation error, which
        // `IOSSessionWriter` maps to its catch-all `start_failed` — a code the
        // session contract does not list, for the first failure in the sequence.
        do {
            try Data().write(to: incompleteMarkerURL, options: .atomic)
        } catch {
            throw SessionWriterError.startFailed(
                code: "wav_marker_create_failed",
                detail: incompleteMarkerURL.lastPathComponent
            )
        }
        guard FileManager.default.createFile(
            atPath: url.path,
            contents: nil,
            attributes: [.posixPermissions: 0o600]
        ) else {
            try? FileManager.default.removeItem(at: incompleteMarkerURL)
            throw SessionWriterError.startFailed(code: "wav_create_failed", detail: url.lastPathComponent)
        }
        do {
            self.handle = try FileHandle(forWritingTo: url)
            try handle.write(contentsOf: WAVWriter.header(sampleRate: sampleRate, channels: channels, dataByteCount: 0))
        } catch {
            try? FileManager.default.removeItem(at: url)
            try? FileManager.default.removeItem(at: incompleteMarkerURL)
            throw SessionWriterError.startFailed(code: "wav_open_failed", detail: url.lastPathComponent)
        }
    }

    func append(_ samples: [Int16]) throws {
        guard !isClosed else {
            throw SessionWriterError.writeFailed(code: "wav_write_after_close", detail: url.lastPathComponent)
        }
        guard !samples.isEmpty else { return }
        var data = Data(capacity: samples.count * 2)
        for sample in samples {
            let unsigned = UInt16(bitPattern: sample)
            data.append(UInt8(unsigned & 0xFF))
            data.append(UInt8(unsigned >> 8))
        }
        do {
            try handle.write(contentsOf: data)
        } catch {
            throw SessionWriterError.writeFailed(code: "wav_write_failed", detail: url.lastPathComponent)
        }
        sampleCount += samples.count
    }

    /// Flush, patch the RIFF sizes, `F_FULLFSYNC`, close, and only then drop the
    /// incomplete marker. Any failure leaves the marker in place: an unclean
    /// close marks the file incomplete, never silently truncated.
    @discardableResult
    func closeDurably() -> Result<Int, SessionWriterError> {
        guard !isAbandoned else {
            return .failure(.closeFailed(code: "wav_abandoned", detail: url.lastPathComponent))
        }
        guard !isClosed else { return .success(sampleCount) }
        isClosed = true
        // `append` takes interleaved samples, so `sampleCount` already counts
        // every channel.  Scaling it by `channels` again declares a file twice
        // the size of the one on disk, and a reader that trusts the header runs
        // off the end of it.
        let dataByteCount = sampleCount * 2
        guard dataByteCount <= maxDataByteCount else {
            try? handle.close()
            return .failure(.closeFailed(code: "wav_too_large", detail: url.lastPathComponent))
        }
        do {
            try handle.synchronize()
            try handle.seek(toOffset: 0)
            try handle.write(contentsOf: WAVWriter.header(
                sampleRate: sampleRate,
                channels: channels,
                dataByteCount: dataByteCount
            ))
            try handle.synchronize()
            // fsync alone only promises the bytes reached the device; F_FULLFSYNC
            // makes the device flush its own write cache. On a phone that can
            // lose power mid-meeting, that difference is the whole point.
            if fcntl(handle.fileDescriptor, F_FULLFSYNC) == -1 && fsync(handle.fileDescriptor) == -1 {
                return .failure(.closeFailed(code: "wav_fsync_failed", detail: url.lastPathComponent))
            }
            try handle.close()
        } catch {
            try? handle.close()
            return .failure(.closeFailed(code: "wav_close_failed", detail: url.lastPathComponent))
        }
        do {
            try FileManager.default.removeItem(at: incompleteMarkerURL)
        } catch {
            return .failure(.closeFailed(code: "wav_marker_not_cleared", detail: url.lastPathComponent))
        }
        return .success(sampleCount)
    }

    /// Abandon on a failed transactional start: close the handle but leave the
    /// incomplete marker standing, because nothing about this file was proven.
    func abandon() {
        guard !isClosed else { return }
        isClosed = true
        isAbandoned = true
        try? handle.close()
    }

    private static func header(sampleRate: Int, channels: Int, dataByteCount: Int) -> Data {
        var data = Data(capacity: headerByteCount)
        func appendASCII(_ text: String) { data.append(contentsOf: Array(text.utf8)) }
        func appendUInt32(_ value: UInt32) { withUnsafeBytes(of: value.littleEndian) { data.append(contentsOf: $0) } }
        func appendUInt16(_ value: UInt16) { withUnsafeBytes(of: value.littleEndian) { data.append(contentsOf: $0) } }

        let bitsPerSample = 16
        let blockAlign = channels * bitsPerSample / 8
        appendASCII("RIFF")
        appendUInt32(UInt32(36 + dataByteCount))
        appendASCII("WAVE")
        appendASCII("fmt ")
        appendUInt32(16)
        appendUInt16(1)                                     // PCM
        appendUInt16(UInt16(channels))
        appendUInt32(UInt32(sampleRate))
        appendUInt32(UInt32(sampleRate * blockAlign))        // byte rate
        appendUInt16(UInt16(blockAlign))
        appendUInt16(UInt16(bitsPerSample))
        appendASCII("data")
        appendUInt32(UInt32(dataByteCount))
        return data
    }
}
