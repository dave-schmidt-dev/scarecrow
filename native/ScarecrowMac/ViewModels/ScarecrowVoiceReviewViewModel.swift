import Combine
import Foundation

/// Drives voice-name confirmation for one speaker label. Nothing here enrolls a voice on its own:
/// a reference is requested only by an explicit confirm with Remember ON.
@MainActor
public final class ScarecrowVoiceReviewViewModel: ObservableObject {
    public enum Phase: Equatable {
        case idle
        case working
        case namesOnly
        case pending(alreadyPending: Bool)
        case unavailable(String)
        case failed(String)
    }

    public static let pendingNotice = "Pending reference · not used for matching until verified"
    public static let unavailableNotice = "Voice admission unavailable (source audio not ready). The name is saved."
    public static let namesOnlyNotice = "Name saved. No voice reference was kept."

    public let label: String
    @Published public var name: String
    /// Starts ON (the store default); `loadPreference()` adopts the canonical stored value until the owner toggles it.
    @Published public var rememberOn = true {
        didSet { if !applyingStoredPreference { rememberTouched = true } }
    }
    @Published public private(set) var phase: Phase = .idle
    @Published public private(set) var references: ScarecrowVoiceReferenceSnapshot?
    @Published public private(set) var jobID: String?

    private let client: ScarecrowVoiceClient
    private var rememberTouched = false
    private var applyingStoredPreference = false

    public init(client: ScarecrowVoiceClient, label: String, name: String = "") {
        self.client = client
        self.label = label
        self.name = name
    }

    public var trimmedName: String { name.trimmingCharacters(in: .whitespacesAndNewlines) }
    public var canConfirm: Bool { !trimmedName.isEmpty && phase != .working }
    public var confirmTitle: String { rememberOn ? "Save and remember voice" : "Save name" }

    /// Reference state for this label, if the service holds one.
    public var reference: ScarecrowVoiceReference? { references?.references[label] }

    /// Visible state text; a pending reference is never described as used for matching.
    public var statusText: String? {
        if let reference, reference.isPending { return Self.pendingNotice }
        if let reference, reference.isUsedForMatching { return ScarecrowVoicesViewModel.activeNotice }
        switch phase {
        case .idle, .working: return nil
        case .namesOnly: return Self.namesOnlyNotice
        case .pending: return Self.pendingNotice
        case .unavailable(let reason): return Self.unavailableCopy(for: reason)
        case .failed(let message): return message
        }
    }

    /// Maps admission reasons from the Python wire response to a useful next step.
    public static func unavailableCopy(for reason: String) -> String {
        switch reason {
        case "missing_artifact":
            return unavailableNotice
        case "duration_below_10s":
            return "This clip is under 10 seconds. Your name is saved. Choose a longer passage to add a voice sample."
        case "invalid_source_duration":
            return "The clip length could not be verified. Your name is saved. Choose another passage."
        case "capacity_full":
            return "This person already has 10 saved voice clips. Your name is saved. Open Settings > Voices & People to remove a clip before adding another."
        case "capacity_unavailable":
            return "Scarecrow could not verify this person's saved clip count. Your name is saved. Check Settings > Voices & People before trying again."
        default:
            return "The voice sample could not be saved. Your name is saved. Check Settings > Voices & People."
        }
    }

    /// Reads the canonical Remember preference; an explicit user toggle is never overwritten.
    public func loadPreference() async {
        guard let library = try? await client.readLibrary(), !rememberTouched else { return }
        applyingStoredPreference = true
        rememberOn = library.rememberOn
        applyingStoredPreference = false
    }

    public func refresh() async {
        do { references = try await client.readReferences() }
        catch { phase = Self.phase(for: error) }
    }

    /// Requests an exact-excerpt job. Failure or unavailability leaves the name flow untouched.
    public func submitExcerpt(recordingID: String, entryID: String, expectedRevision: Int,
                              expectedSourceSHA256: String, snapshotDigest: String) async {
        do {
            jobID = try await client.submitInference(
                recordingID: recordingID, entryID: entryID, expectedRevision: expectedRevision,
                expectedSourceSHA256: expectedSourceSHA256, snapshotDigest: snapshotDigest).jobID
        } catch {
            jobID = nil
            phase = Self.phase(for: error)
        }
    }

    /// Explicit user action only. The name persists whatever the admission outcome is.
    public func confirm() async {
        guard canConfirm else { return }
        phase = .working
        do {
            let admission = try await client.confirmReference(
                label: label, name: trimmedName, rememberOn: rememberOn, confirmed: true,
                jobID: rememberOn ? jobID : nil)
            switch admission {
            case .pending(let already): phase = .pending(alreadyPending: already)
            case .namesOnly: phase = .namesOnly
            case .unavailable(let reason): phase = .unavailable(reason)
            case .rejected(let reason): phase = .failed("Voice reference rejected: \(reason)")
            }
            await refresh()
        } catch {
            phase = Self.phase(for: error)
        }
    }

    private static func phase(for error: Error) -> Phase {
        if case ScarecrowVoiceClipError.unavailable(let reason) = error { return .unavailable(reason) }
        if case ScarecrowVoiceClipError.remote(let message) = error { return .failed(message) }
        return .failed("Voice service request failed.")
    }
}

/// Builds one review model per recording and speaker label, only when the peer advertised
/// `voice_inference_v1`. Instances are cached so view state survives re-rendering.
@MainActor
public final class ScarecrowVoiceReviewCache: ObservableObject {
    private var models: [String: ScarecrowVoiceReviewViewModel] = [:]

    public init() {}

    public func viewModel(capabilities: Set<String>, bridge: any ScarecrowBridgeServing,
                          recordingID: String, label: String) -> ScarecrowVoiceReviewViewModel? {
        guard capabilities.contains(ScarecrowVoiceWire.inferenceCapability) else { return nil }
        let key = "\(recordingID)\u{0}\(label)"
        if let existing = models[key] { return existing }
        let model = ScarecrowVoiceReviewViewModel(client: ScarecrowVoiceClient(transport: bridge), label: label)
        models[key] = model
        return model
    }
}
