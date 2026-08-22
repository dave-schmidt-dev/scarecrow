import AVFoundation

/// Converts hardware capture buffers to the contract's PCM: 16 kHz, mono,
/// signed 16-bit little-endian.
///
/// One converter instance is kept for the whole session on purpose.
/// `AVAudioConverter` carries resampler state, and a sample-rate conversion is a
/// filter with memory — discarding it per buffer restarts the filter every
/// ~10 ms and leaves an audible click at every buffer boundary. Reusing it makes
/// the conversion continuous across buffers, which is the same reason the
/// framing core carries an anchor instead of re-deriving time per frame.
public final class PCMConverter {
    public let inputFormat: AVAudioFormat
    public let outputFormat: AVAudioFormat
    private let converter: AVAudioConverter

    public init?(inputFormat: AVAudioFormat, sampleRate: Double = 16_000) {
        guard let outputFormat = AVAudioFormat(
            commonFormat: .pcmFormatInt16,
            sampleRate: sampleRate,
            channels: 1,
            interleaved: true
        ), let converter = AVAudioConverter(from: inputFormat, to: outputFormat) else {
            return nil
        }
        self.inputFormat = inputFormat
        self.outputFormat = outputFormat
        self.converter = converter
    }

    /// Returns the converted samples, or throws with a stable code. Never
    /// returns partially-converted audio silently: a conversion failure is a
    /// visible error, because silently short buffers are indistinguishable from
    /// quiet audio downstream.
    public func convert(_ buffer: AVAudioPCMBuffer) throws -> [Int16] {
        guard buffer.frameLength > 0 else { return [] }
        let ratio = outputFormat.sampleRate / inputFormat.sampleRate
        // Slack covers the resampler's filter delay, which can emit slightly more
        // than the naive ratio implies on the first buffers of a session.
        let capacity = AVAudioFrameCount((Double(buffer.frameLength) * ratio).rounded(.up)) + 1_024
        guard let output = AVAudioPCMBuffer(pcmFormat: outputFormat, frameCapacity: capacity) else {
            throw SessionWriterError.writeFailed(code: "pcm_output_buffer_failed", detail: "converter")
        }

        var supplied = false
        var conversionError: NSError?
        let status = converter.convert(to: output, error: &conversionError) { _, inputStatus in
            if supplied {
                inputStatus.pointee = .noDataNow
                return nil
            }
            supplied = true
            inputStatus.pointee = .haveData
            return buffer
        }

        switch status {
        case .haveData, .inputRanDry:
            break
        case .endOfStream:
            return []
        case .error:
            throw SessionWriterError.writeFailed(code: "pcm_conversion_failed", detail: "converter")
        @unknown default:
            throw SessionWriterError.writeFailed(code: "pcm_conversion_unknown", detail: "converter")
        }

        // Unreachable, and deliberately kept rather than forced. `output` is
        // built from `outputFormat`, which `init?` always constructs as
        // `.pcmFormatInt16`, and `int16ChannelData` is non-nil for exactly that
        // format. The invariant is pinned by
        // `PCMConverterTests.testOutputFormatIsExactlyTheContractPCM`, so this
        // arm becomes reachable only if that test is changed to allow another
        // output format -- at which point it is doing real work again. Do not
        // write a test for it in the meantime: it cannot fail, and a test that
        // cannot fail is one more green line arguing this file is covered.
        guard let channel = output.int16ChannelData else {
            throw SessionWriterError.writeFailed(code: "pcm_output_not_int16", detail: "converter")
        }
        return Array(UnsafeBufferPointer(start: channel[0], count: Int(output.frameLength)))
    }

    /// Flush whatever the resampler is still holding.
    ///
    /// Measured on this toolchain: a rate conversion retains part of each input
    /// buffer in its filter and emits it on a later call. Across a session that
    /// is latency, not loss — but at the end of capture there is no later call,
    /// so those samples are the tail of the recording and vanish unless they are
    /// asked for. Same failure INV-1 names, one layer above the file.
    public func drain() throws -> [Int16] {
        guard let output = AVAudioPCMBuffer(pcmFormat: outputFormat, frameCapacity: 4_096) else {
            throw SessionWriterError.writeFailed(code: "pcm_output_buffer_failed", detail: "converter-drain")
        }
        var conversionError: NSError?
        let status = converter.convert(to: output, error: &conversionError) { _, inputStatus in
            inputStatus.pointee = .endOfStream
            return nil
        }
        // The `int16ChannelData` half of this guard is unreachable for the same
        // constructor invariant as the one in `convert()` above. The `status`
        // half is not, and it is the reason this line is on the TASKS queue:
        // a genuine conversion error and an empty tail leave by the same door,
        // spelled `[]`, while `convert()` throws a code for the same condition.
        // That asymmetry is not repairable here alone -- the only caller,
        // `AVAudioCaptureEngine.stop()`, discards both outcomes in the same
        // statement -- so the repair is recorded against the call site, and
        // changing this line by itself would only move the silence.
        guard status != .error, let channel = output.int16ChannelData else { return [] }
        return Array(UnsafeBufferPointer(start: channel[0], count: Int(output.frameLength)))
    }
}
