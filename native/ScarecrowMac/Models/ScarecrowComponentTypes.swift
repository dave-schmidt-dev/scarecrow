import Foundation

enum ScarecrowComponentRole: String, CaseIterable, Identifiable, Sendable {
    case transcription, diarization, voiceIdentification, summarization
    var id: String { rawValue }
    var title: String {
        switch self {
        case .transcription: return "Transcription · Parakeet 1.1B"
        case .diarization: return "Diarization · pyannote"
        case .voiceIdentification: return "Voice identification · WeSpeaker"
        case .summarization: return "Summarization · Qwen4 GGUF"
        }
    }
}

enum ScarecrowComponentState: String, Sendable {
    case unknown, absentDaemon, missingDependency, stale, error, timeout, loading, loaded
    var title: String {
        switch self {
        case .absentDaemon: return "Daemon absent"
        case .missingDependency: return "Missing dependency"
        default: return rawValue.capitalized
        }
    }
    var action: String {
        switch self {
        case .unknown: return "Request an explicit runtime observation."
        case .absentDaemon: return "Check the daemon separately, then refresh."
        case .missingDependency: return "Resolve the reported dependency separately."
        case .stale: return "Refresh expired evidence."
        case .error: return "Inspect the readiness service, then retry."
        case .timeout: return "Retry after the bounded probe has finished."
        case .loading: return "Refresh to observe completion; no load is requested here."
        case .loaded: return "Refresh to verify this runtime observation is current."
        }
    }
}

struct ScarecrowComponentIdentity: Equatable, Sendable {
    var modelID: String
    var revision: String?
    var runtime: String?
    var location: String?
    var format: String?
    var quantization: String?
    var verifiedSizeBytes: Int64?
    var verifiedLicense: String?

    var isValid: Bool {
        !modelID.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && [modelID, revision, runtime, location, format, quantization, verifiedLicense]
                .compactMap { $0 }.allSatisfy { $0.count <= 512 }
            && (verifiedSizeBytes.map { $0 >= 0 } ?? true)
    }

    var details: String {
        [revision.map { "Revision: \($0)" }, runtime.map { "Runtime: \($0)" },
         location.map { "Location: \($0)" }, format.map { "Format: \($0)" },
         quantization.map { "Quantization: \($0)" },
         verifiedSizeBytes.map { "Verified size: \($0) bytes" },
         verifiedLicense.map { "Verified license: \($0)" }]
            .compactMap { $0 }.joined(separator: " · ")
    }
}

struct ScarecrowComponentEvidence: Sendable {
    var identity: ScarecrowComponentIdentity
    var source: String
    var observedAt: Date
    var isValid: Bool {
        identity.isValid && !source.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && source.count <= 512 && observedAt.timeIntervalSince1970.isFinite
    }
}

struct ScarecrowComponentObservation: Sendable {
    var role: ScarecrowComponentRole
    var state: ScarecrowComponentState
    var observedAt: Date
    var source: String
    var asset: ScarecrowComponentEvidence?
    var runtime: ScarecrowComponentEvidence?
    var dependency: String?

    var isValid: Bool {
        !source.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && source.count <= 512 && observedAt.timeIntervalSince1970.isFinite
            && (asset?.isValid ?? true) && (runtime?.isValid ?? true)
            && (dependency?.count ?? 0) <= 512
            && (state != .missingDependency || !(dependency ?? "").isEmpty)
    }
}

struct ScarecrowComponentRow: Identifiable {
    let role: ScarecrowComponentRole
    let configured: ScarecrowComponentIdentity?
    let observation: ScarecrowComponentObservation?
    let state: ScarecrowComponentState
    var id: ScarecrowComponentRole { role }
    var loadedIdentity: ScarecrowComponentIdentity? {
        state == .loaded ? observation?.runtime?.identity : nil
    }

    init(role: ScarecrowComponentRole, configured: ScarecrowComponentIdentity?,
         observation: ScarecrowComponentObservation?, now: Date, maxAge: TimeInterval) {
        self.role = role
        self.configured = configured
        self.observation = observation
        guard let observation else { state = .unknown; return }
        let stamps = [observation.observedAt, observation.asset?.observedAt,
                      observation.runtime?.observedAt].compactMap { $0 }
        if !observation.isValid || observation.role != role || !maxAge.isFinite || maxAge <= 0
            || !now.timeIntervalSince1970.isFinite || stamps.contains(where: { $0 > now }) {
            state = .error
        } else if stamps.contains(where: { now.timeIntervalSince($0) > maxAge }) {
            state = .stale
        } else if observation.state == .loaded && observation.runtime == nil {
            state = .unknown
        } else {
            state = observation.state
        }
    }
}

/// Selection is a reference only. Metadata never establishes runtime readiness.
struct ScarecrowGGUFAsset: Equatable, Sendable {
    let path: String
    let sha256: String
    let sizeBytes: Int64
    let architecture: String
    let name: String?
    let quantization: String?
    let license: String?
    var isValid: Bool {
        path.hasPrefix("/") && path.count <= 4096 && sizeBytes > 0
            && sha256.count == 64 && sha256.allSatisfy { "0123456789abcdef".contains($0) }
            && !architecture.isEmpty && architecture.count <= 512
            && [name, quantization, license].compactMap { $0 }.allSatisfy { $0.count <= 512 }
    }
}

struct ScarecrowGGUFLoadReceipt: Equatable, Sendable {
    let ownerID: String
    let assetSHA256: String
    let runtime: String
    let synthetic: Bool
}

struct ScarecrowGGUFSelection: Equatable, Sendable {
    let revision: Int
    let asset: ScarecrowGGUFAsset?
    let receipt: ScarecrowGGUFLoadReceipt?
    let invalidated: Bool
    var isValid: Bool {
        revision >= 0 && revision < 9_007_199_254_740_992
            && (asset?.isValid ?? true)
            && (receipt.map {
                !invalidated && asset != nil && $0.assetSHA256 == asset?.sha256
                    && !$0.ownerID.isEmpty && $0.ownerID.count <= 512
                    && !$0.runtime.isEmpty && $0.runtime.count <= 512
            } ?? true)
    }
    var loadVerified: Bool { isValid && !invalidated && receipt != nil }
}
