import AVFoundation
import Foundation
import ScarecrowShared

/// Result of a playback request; real playback stays gated on the 32.0 smoke receipt.
public enum ScarecrowVoicePlaybackResult: Equatable, Sendable {
    case started
    case unavailable(String)
}

/// Pure description of what will be scheduled, for equality against the canonical artifact.
public struct ScarecrowVoiceSchedule: Equatable, Sendable {
    public let startFrame: Int
    public let sampleCount: Int
    /// SHA-256 of the buffer re-interleaved to canonical float32 little-endian bytes.
    public let sha256: String
}

public enum ScarecrowVoicePlaybackError: Error, Equatable, Sendable {
    case bufferUnavailable
}

public enum ScarecrowVoicePlayback {
    public static let missingReceipt = "pcm-real-wire-receipt-missing"
    /// Prefix of a 32.0 real-wire smoke receipt reference; the suffix is the receipt's SHA-256.
    public static let realWireReceiptPrefix = "scarecrow.pcm-real-wire.v1:"

    /// Accept only a structured receipt reference, never arbitrary nonempty text.
    public static func isRealWireReceipt(_ value: String) -> Bool {
        guard value.hasPrefix(realWireReceiptPrefix) else { return false }
        return ScarecrowHex.isLowercaseSHA256(String(value.dropFirst(realWireReceiptPrefix.count)))
    }

    /// De-interleaves canonical bytes into a float32 non-interleaved buffer. No decode, crop or seek.
    public static func makeBuffer(from clip: ScarecrowVerifiedClip) throws -> AVAudioPCMBuffer {
        guard let format = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: Double(clip.sampleRate),
                                         channels: AVAudioChannelCount(clip.channels), interleaved: false),
              let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(clip.frameCount)),
              let channelData = buffer.floatChannelData else {
            throw ScarecrowVoicePlaybackError.bufferUnavailable
        }
        buffer.frameLength = AVAudioFrameCount(clip.frameCount)
        let channels = clip.channels
        clip.data.withUnsafeBytes { raw in
            for frame in 0..<clip.frameCount {
                for channel in 0..<channels {
                    let bits = raw.loadUnaligned(fromByteOffset: (frame * channels + channel) * 4, as: UInt32.self)
                    channelData[channel][frame] = Float(bitPattern: UInt32(littleEndian: bits))
                }
            }
        }
        return buffer
    }

    /// Canonical interleaved little-endian bytes of a buffer.
    public static func interleavedBytes(of buffer: AVAudioPCMBuffer) -> Data {
        guard let channelData = buffer.floatChannelData else { return Data() }
        let channels = Int(buffer.format.channelCount)
        let frames = Int(buffer.frameLength)
        var out = Data(capacity: frames * channels * 4)
        for frame in 0..<frames {
            for channel in 0..<channels {
                withUnsafeBytes(of: channelData[channel][frame].bitPattern.littleEndian) { out.append(contentsOf: $0) }
            }
        }
        return out
    }

    /// Schedule that playback will use: always from frame 0, over the whole buffer.
    public static func schedule(for clip: ScarecrowVerifiedClip) throws -> ScarecrowVoiceSchedule {
        let buffer = try makeBuffer(from: clip)
        return ScarecrowVoiceSchedule(
            startFrame: 0, sampleCount: Int(buffer.frameLength),
            sha256: ScarecrowVerifiedClip.digest(interleavedBytes(of: buffer)))
    }
}

/// Plays a verified clip. Without a 32.0 real-wire receipt it is unavailable and never starts an engine.
@MainActor
public final class ScarecrowVoicePlayer {
    private let realWireReceipt: String?
    private var engine: AVAudioEngine?
    private var node: AVAudioPlayerNode?

    public init(realWireReceipt: String? = nil) { self.realWireReceipt = realWireReceipt }

    public func play(_ clip: ScarecrowVerifiedClip) -> ScarecrowVoicePlaybackResult {
        guard let receipt = realWireReceipt, ScarecrowVoicePlayback.isRealWireReceipt(receipt) else {
            return .unavailable(ScarecrowVoicePlayback.missingReceipt)
        }
        stop()
        guard let buffer = try? ScarecrowVoicePlayback.makeBuffer(from: clip) else {
            return .unavailable("pcm-buffer-unavailable")
        }
        let engine = AVAudioEngine()
        let node = AVAudioPlayerNode()
        engine.attach(node)
        engine.connect(node, to: engine.mainMixerNode, format: buffer.format)
        node.scheduleBuffer(buffer, at: nil, options: [], completionHandler: nil)
        do { try engine.start() } catch { return .unavailable("audio-engine-unavailable") }
        node.play()
        self.engine = engine
        self.node = node
        return .started
    }

    public func stop() {
        node?.stop()
        engine?.stop()
        node = nil
        engine = nil
    }
}
