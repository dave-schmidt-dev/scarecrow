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

/// Proof that a managed reference clip came from one fully verified open/page response.
///
/// Only the voice client constructs permits. The stored binding ties playback to the
/// selected person, reference, returned manifest and verified PCM buffer.
public struct ScarecrowManagedClipPermit: Equatable, Sendable {
    public let personID: String
    public let referenceID: String
    public let clipRequestID: String
    public let manifestID: String
    public let sourceDigest: String
    public let snapshotDigest: String
    public let requestDigest: String
    public let pcmDigest: String
    private let proofDigest: String

    init(
        personID: String,
        referenceID: String,
        clipRequestID: String,
        manifestID: String,
        sourceDigest: String,
        snapshotDigest: String,
        requestDigest: String,
        pcmDigest: String
    ) {
        self.personID = personID
        self.referenceID = referenceID
        self.clipRequestID = clipRequestID
        self.manifestID = manifestID
        self.sourceDigest = sourceDigest
        self.snapshotDigest = snapshotDigest
        self.requestDigest = requestDigest
        self.pcmDigest = pcmDigest
        self.proofDigest = Self.digest(
            personID: personID,
            referenceID: referenceID,
            clipRequestID: clipRequestID,
            manifestID: manifestID,
            sourceDigest: sourceDigest,
            snapshotDigest: snapshotDigest,
            requestDigest: requestDigest,
            pcmDigest: pcmDigest
        )
    }

    func authorizes(_ clip: ScarecrowVerifiedClip, personID: String, referenceID: String) -> Bool {
        self.personID == personID
            && self.referenceID == referenceID
            && self.clipRequestID == clip.clipRequestID
            && self.pcmDigest == clip.sha256
            && ScarecrowHex.isLowercaseSHA256(manifestID)
            && ScarecrowHex.isLowercaseSHA256(sourceDigest)
            && ScarecrowHex.isLowercaseSHA256(snapshotDigest)
            && ScarecrowHex.isLowercaseSHA256(requestDigest)
            && Self.digest(
                personID: self.personID,
                referenceID: self.referenceID,
                clipRequestID: self.clipRequestID,
                manifestID: self.manifestID,
                sourceDigest: self.sourceDigest,
                snapshotDigest: self.snapshotDigest,
                requestDigest: self.requestDigest,
                pcmDigest: self.pcmDigest
            ) == proofDigest
    }

    private static func digest(
        personID: String,
        referenceID: String,
        clipRequestID: String,
        manifestID: String,
        sourceDigest: String,
        snapshotDigest: String,
        requestDigest: String,
        pcmDigest: String
    ) -> String {
        let material = [
            personID, referenceID, clipRequestID, manifestID,
            sourceDigest, snapshotDigest, requestDigest, pcmDigest
        ].map { "\($0.utf8.count):\($0)" }.joined()
        return ScarecrowVerifiedClip.digest(Data(material.utf8))
    }
}

public struct ScarecrowManagedVerifiedClip: Sendable {
    public let clip: ScarecrowVerifiedClip
    public let permit: ScarecrowManagedClipPermit

    init(clip: ScarecrowVerifiedClip, permit: ScarecrowManagedClipPermit) {
        self.clip = clip
        self.permit = permit
    }
}

/// Plays legacy clips only with the real-wire receipt. Managed clips use their client-issued proof.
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
        return start(clip)
    }

    /// Plays only a managed clip that carries the client-issued open/page proof.
    public func playManaged(
        _ managedClip: ScarecrowManagedVerifiedClip,
        personID: String,
        referenceID: String
    ) -> ScarecrowVoicePlaybackResult {
        guard managedClip.permit.authorizes(
            managedClip.clip,
            personID: personID,
            referenceID: referenceID
        ) else {
            return .unavailable("managed-clip-proof-mismatch")
        }
        return start(managedClip.clip)
    }

    private func start(_ clip: ScarecrowVerifiedClip) -> ScarecrowVoicePlaybackResult {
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
