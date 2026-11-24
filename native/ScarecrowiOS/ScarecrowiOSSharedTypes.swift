import AVFoundation
import Combine
import CryptoKit
import Foundation
import ScarecrowShared
import SwiftUI
import UIKit

public enum ScarecrowiOSAccountState: Equatable, Sendable {
    case checking
    case available
    case unavailable
}

public enum ScarecrowiOSMicrophoneState: Equatable, Sendable {
    case unknown
    case authorized
    case denied
}

public enum ScarecrowiOSCaptureState: Equatable, Sendable {
    case idle
    case recording
    case failure(message: String)
}

public enum ScarecrowiOSDeliveryState: Equatable, Sendable {
    case idle
    case uploading(sessionID: String)
    case success(sessionID: String)
    case failure(sessionID: String?, message: String)
}

@MainActor
public final class ScarecrowiOSNearbyViewModel: ObservableObject {
    public static let localDisplayNameDefaultsKey = "ScarecrowNearby.localDisplayName"
    public enum State: Equatable {
        case notPaired, discovering, confirming(String), paired, deniedOrUnavailable(String)
    }

    @Published public private(set) var state: State = .notPaired
    @Published public private(set) var status = "No Mac paired"
    @Published public private(set) var pairedAt: Date?
    @Published public private(set) var lastSeenAt: Date?
    @Published public private(set) var peerInstallID: String?
    @Published public private(set) var peerDisplayName: String?
    @Published public private(set) var localDisplayName: String
    @Published public private(set) var localDisplayNameDraft: String
    private let keychain: ScarecrowNearbyKeychain
    private let client: any ScarecrowNearbyPairing
    private let defaults: UserDefaults
    private let fallbackDisplayName: String
    private var approval: CheckedContinuation<Bool, Never>?

    public init(
        keychain: ScarecrowNearbyKeychain = .init(service: "com.zerodelta.scarecrow.ios.nearby"),
        defaults: UserDefaults = .standard,
        client: (any ScarecrowNearbyPairing)? = nil,
        defaultDisplayName: String? = nil
    ) {
        self.keychain = keychain
        self.client = client ?? ScarecrowNearbyPairingClient(keychain: keychain)
        self.defaults = defaults
        self.fallbackDisplayName = ScarecrowNearbyPairingOffer.normalizedDisplayName(
            defaultDisplayName ?? UIDevice.current.name) ?? "iPhone"
        let savedDisplayName = ScarecrowNearbyPairingOffer.normalizedDisplayName(
            defaults.string(forKey: Self.localDisplayNameDefaultsKey)) ?? fallbackDisplayName
        self.localDisplayName = savedDisplayName
        self.localDisplayNameDraft = savedDisplayName
        defaults.set(savedDisplayName, forKey: Self.localDisplayNameDefaultsKey)
        refresh()
    }

    public func updateLocalDisplayNameDraft(_ value: String) {
        localDisplayNameDraft = value
    }

    public func commitLocalDisplayNameDraft() {
        setLocalDisplayName(localDisplayNameDraft)
    }

    public func setLocalDisplayName(_ value: String) {
        localDisplayName = ScarecrowNearbyPairingOffer.normalizedDisplayName(value) ?? fallbackDisplayName
        localDisplayNameDraft = localDisplayName
        defaults.set(localDisplayName, forKey: Self.localDisplayNameDefaultsKey)
    }

    public func refresh() {
        if let pair = try? keychain.selectedPair() {
            applyPair(pair)
            status = "Paired. Send recordings when your Mac is nearby."
        } else {
            state = .notPaired
            pairedAt = nil
            lastSeenAt = nil
            peerInstallID = nil
            peerDisplayName = nil
            status = "No Mac paired"
        }
    }

    @_spi(Testing) public func applyPair(_ pair: ScarecrowNearbyPairRecord) {
        state = .paired
        pairedAt = pair.pairedAt
        lastSeenAt = ScarecrowNearbyContactStore.lastSeen(pairID: pair.pairID)
        peerInstallID = pair.peerInstallID
        peerDisplayName = pair.peerDisplayName
    }

    public func startPairing() {
        commitLocalDisplayNameDraft()
        approval?.resume(returning: false); approval = nil
        state = .discovering
        status = "Discovering a Mac in pairing mode"
        Task {
            do {
                _ = try await client.pair(
                    displayName: localDisplayName,
                    timeout: ScarecrowNearbyConstants.pairingWindow,
                    onStatus: { [weak self] message in self?.status = message }) { [weak self] code in
                    guard let self else { return false }
                    self.state = .confirming(code)
                    return await withCheckedContinuation { self.approval = $0 }
                }
                refresh()
            } catch {
                state = .deniedOrUnavailable(error.localizedDescription)
                status = error.localizedDescription
            }
        }
    }

    public func confirm() { approval?.resume(returning: true); approval = nil }
    public func deny() { approval?.resume(returning: false); approval = nil }

    public func forget() {
        approval?.resume(returning: false); approval = nil
        if let pairs = try? keychain.loadPairs() { pairs.forEach { ScarecrowNearbyContactStore.remove(pairID: $0.pairID); try? keychain.removePair($0.pairID) } }
        state = .notPaired
        pairedAt = nil
        lastSeenAt = nil
        peerInstallID = nil
        peerDisplayName = nil
        status = "Pair forgotten. Direct transfer credentials were removed."
    }
}

@MainActor
public protocol ScarecrowiOSAccountProviding {
    func accountState() async -> ScarecrowiOSAccountState
}

@MainActor
public protocol ScarecrowiOSMicrophoneProviding {
    func currentState() -> ScarecrowiOSMicrophoneState
    func requestAccess() async -> ScarecrowiOSMicrophoneState
}

@MainActor
public protocol ScarecrowiOSAudioRecording: AnyObject {
    var isRecording: Bool { get }
    func start() throws
    func stop()
    func close() async -> ScarecrowSpeechCloseOutcome
}

public extension ScarecrowiOSAudioRecording {
    /// Existing recorder implementations only know how to stop synchronously.
    /// They remain usable in tests and integrations while live capture provides
    /// the stronger asynchronous close acknowledgement.
    func close() async -> ScarecrowSpeechCloseOutcome {
        stop()
        return .unavailable
    }
}

@MainActor
public protocol ScarecrowiOSLiveAudioRecording: ScarecrowiOSAudioRecording {
    var onTranscripts: (@Sendable ([ScarecrowSpeechTranscript]) -> Void)? { get set }
    var onPeak: (@Sendable (Double) -> Void)? { get set }
    var onCaptureIssue: (@Sendable (ScarecrowSpeechCaptureIssue) -> Void)? { get set }
    var onCaptureTransition: (@Sendable (ScarecrowCaptureTransitionRecord) -> Void)? { get set }
    var onModelState: (@Sendable (ScarecrowSpeechModelState) -> Void)? { get set }
    var onAdvancingFrames: (@Sendable (Int64) -> Void)? { get set }
    var currentAudioSampleFrame: Int64 { get }
    var lastAudioProgressAt: Date? { get }
    func markBackgroundCaptureStalled(since date: Date)
    func pause()
    func resume() throws
}

public extension ScarecrowiOSLiveAudioRecording {
    /// Recorders with no mid-recording failure source report nothing.
    var onCaptureIssue: (@Sendable (ScarecrowSpeechCaptureIssue) -> Void)? {
        get { nil }
        set {}
    }
    var onCaptureTransition: (@Sendable (ScarecrowCaptureTransitionRecord) -> Void)? {
        get { nil }
        set {}
    }
    var onModelState: (@Sendable (ScarecrowSpeechModelState) -> Void)? {
        get { nil }
        set {}
    }
    var onAdvancingFrames: (@Sendable (Int64) -> Void)? {
        get { nil }
        set {}
    }
    var currentAudioSampleFrame: Int64 { 0 }
    var lastAudioProgressAt: Date? { nil }
    func markBackgroundCaptureStalled(since date: Date) {}
}

extension ScarecrowSpeechEngine: ScarecrowiOSLiveAudioRecording {}

@MainActor
public protocol ScarecrowiOSAudioRecorderProviding {
    func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording
}

public enum ScarecrowAudioMeter {
    /// Maps a linear PCM peak into a display level using a -60 dB noise floor.
    public static func displayLevel(forLinearPeak peak: Double) -> Double {
        guard peak.isFinite, peak > 0 else { return 0 }
        let decibels = 20 * log10(min(peak, 1))
        return min(max((decibels + 60) / 60, 0), 1)
    }
}

public enum ScarecrowAnnotationAction: String, CaseIterable, Identifiable, Sendable {
    case speaker
    case context
    case task
    case note

    public var id: String { rawValue }
    public var title: String { rawValue.capitalized }
    public var accessibilityIdentifier: String { "scarecrow.annotationAction.\(rawValue)" }
    public var symbolName: String {
        switch self {
        case .speaker: return "person.wave.2"
        case .context: return "text.quote"
        case .task: return "checkmark.circle"
        case .note: return "note.text"
        }
    }
}

public enum ScarecrowSpokenAnnotationName: String, CaseIterable, Equatable, Sendable {
    case speakers
    case context
    case task
    case note
    case title

    public var confirmationName: String { rawValue }
}

public struct ScarecrowSpokenAnnotationCommand: Equatable, Sendable {
    public let name: ScarecrowSpokenAnnotationName
    public let value: String

    /// Recognizes only `Scarecrow <name> <value>`. Speech punctuation around
    /// the wake word and command is ignored, matching is case-insensitive, and
    /// repeated whitespace is collapsed into one deterministic value.
    public static func parse(_ text: String) -> Self? {
        let words = text.split(whereSeparator: { $0.isWhitespace }).map(String.init)
        guard words.count >= 3,
              commandToken(words[0]).localizedCaseInsensitiveCompare("Scarecrow") == .orderedSame,
              let name = ScarecrowSpokenAnnotationName.allCases.first(where: {
                  $0.rawValue.localizedCaseInsensitiveCompare(commandToken(words[1])) == .orderedSame
              }) else { return nil }
        return .init(name: name, value: words.dropFirst(2).joined(separator: " "))
    }

    /// Returns true only while a transcript is a complete command or an
    /// unambiguous prefix of one, so volatile control fragments stay hidden.
    public static func isCommandOrPrefix(_ text: String) -> Bool {
        let words = text.split(whereSeparator: { $0.isWhitespace }).map(String.init)
        guard let first = words.first,
              commandToken(first).localizedCaseInsensitiveCompare("Scarecrow") == .orderedSame else {
            return false
        }
        guard words.count >= 2 else { return true }
        let candidate = commandToken(words[1]).lowercased()
        guard !candidate.isEmpty,
              ScarecrowSpokenAnnotationName.allCases.contains(where: {
                  $0.rawValue.hasPrefix(candidate)
              }) else { return false }
        return words.count == 2 || parse(text) != nil
    }

    private static func commandToken(_ token: String) -> String {
        token.trimmingCharacters(in: .punctuationCharacters)
    }
}

/// The three destinations exposed at the iPhone app root.
///
/// Inputs and nearby connection details intentionally live under Settings;
/// the shared destination model still describes those surfaces for the Mac
/// shell and cross-platform metadata.
public enum ScarecrowiOSRootDestination: String, CaseIterable, Hashable, Identifiable, Sendable {
    case capture
    case recordings
    case settings

    public var id: String { rawValue }

    public var sharedDestination: ScarecrowDesign.Destination {
        switch self {
        case .capture: return .capture
        case .recordings: return .recordings
        case .settings: return .settings
        }
    }

    public var title: String { sharedDestination.title }
    public var navigationIdentifier: String { sharedDestination.navigationIdentifier }
    public var pageIdentifier: String { sharedDestination.pageIdentifier }
    public var symbolName: String { sharedDestination.symbolName }
}

/// Stable identifiers for the surfaces consolidated under the iOS Settings tab.
public enum ScarecrowiOSSettingsSurface: String, CaseIterable, Identifiable, Sendable {
    case access
    case nearbyTransfer

    public var id: String { rawValue }
    public var accessibilityIdentifier: String { "scarecrow.settings.\(rawValue)" }
}
