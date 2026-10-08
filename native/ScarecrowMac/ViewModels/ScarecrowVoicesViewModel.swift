import Foundation

/// One identity in the Voices list; derived from the canonical library, never stored separately.
public struct ScarecrowVoiceRow: Equatable, Identifiable, Sendable {
    public let label: String
    public let name: String
    public let colorHex: String?
    public let reference: ScarecrowVoiceReference?
    public var id: String { label }
}

/// Where a reference's canonical audio span lives; supplied by the host, never invented here.
public struct ScarecrowVoiceClipSource: Equatable, Sendable {
    public let recordingID: String
    public let entryID: String
    public let expectedRevision: Int
    public let expectedSourceSHA256: String
    public let snapshotDigest: String

    public init(recordingID: String, entryID: String, expectedRevision: Int,
                expectedSourceSHA256: String, snapshotDigest: String) {
        self.recordingID = recordingID
        self.entryID = entryID
        self.expectedRevision = expectedRevision
        self.expectedSourceSHA256 = expectedSourceSHA256
        self.snapshotDigest = snapshotDigest
    }
}

/// Accessibility identifiers shared by the view and the keyboard focus-order contract.
public enum ScarecrowVoicesID {
    public static let remember = "scarecrow.voices.remember"
    public static let importPreview = "scarecrow.voices.import.preview"
    public static func color(_ label: String) -> String { "scarecrow.voices.\(label).color" }
    public static func name(_ label: String) -> String { "scarecrow.voices.\(label).name" }
    public static func play(_ label: String) -> String { "scarecrow.voices.\(label).play" }
    public static func load(_ label: String) -> String { "scarecrow.voices.\(label).load" }
    public static func reassign(_ label: String) -> String { "scarecrow.voices.\(label).reassign" }
    public static func remove(_ label: String) -> String { "scarecrow.voices.\(label).remove" }
    public static func confirm(_ label: String) -> String { "scarecrow.voices.\(label).confirm" }
}

/// Drives the Mac Voices Settings card. All state lives in the Python reference store; this model
/// only mirrors the last snapshot and sends explicit, confirmed commands.
@MainActor
public final class ScarecrowVoicesViewModel: ObservableObject {
    public static let removalNotice = "Removal affects future suggestions only. Names and past recordings stay unchanged."
    public static let disabledNotice = "Voices is disabled. Your voice library is unchanged."
    public static let activeNotice = "Active reference · calibrated"
    public static let unqualifiedNotice = "Unqualified reference · not used for matching"
    public static let nameOnlyNotice = "Name only · no voice reference"
    public static let noClipReason = "reference-audio-unloaded"
    public static let incompleteReason = "Audio is incomplete, so this cannot be confirmed yet."

    public enum ClipState: Equatable, Sendable {
        case unloaded, loading, verified
        case incomplete(String)
    }

    @Published public private(set) var library: ScarecrowVoiceLibrary?
    @Published public private(set) var notice: String?
    @Published public private(set) var isBusy = false
    @Published public private(set) var nameDrafts: [String: String] = [:]
    @Published public private(set) var clipStates: [String: ClipState] = [:]
    @Published public private(set) var importPlan: ScarecrowVoiceImportPlan?
    /// Awaiting the owner's explicit confirmation; nothing is sent until `confirm…` is called.
    @Published public private(set) var pendingRemoval: String?
    @Published public private(set) var pendingReassign: (label: String, target: String)?

    private let client: ScarecrowVoiceClient
    private let realWireReceipt: String?
    private let player: ScarecrowVoicePlayer
    private var clips: [String: ScarecrowVerifiedClip] = [:]
    private var importEntries: [ScarecrowVoiceImportEntry] = []

    public init(client: ScarecrowVoiceClient, realWireReceipt: String? = nil) {
        self.client = client
        self.realWireReceipt = realWireReceipt
        self.player = ScarecrowVoicePlayer(realWireReceipt: realWireReceipt)
    }

    // MARK: Derived state

    public var isEnabled: Bool { library?.enabled == true }
    public var rememberOn: Bool { library?.rememberOn ?? true }
    public var canMutate: Bool { isEnabled && !isBusy }

    public var rows: [ScarecrowVoiceRow] {
        guard let library else { return [] }
        return library.labels.map { label in
            ScarecrowVoiceRow(label: label, name: library.names[label] ?? library.references[label]?.name ?? label,
                              colorHex: library.colors[label], reference: library.references[label])
        }
    }

    public var tentativeRows: [ScarecrowVoiceRow] { rows.filter { $0.reference?.isPending == true } }

    /// Reference state is always visible; pending and unqualified references are never described as matching.
    public func statusText(for row: ScarecrowVoiceRow) -> String {
        guard let reference = row.reference else { return Self.nameOnlyNotice }
        if reference.isPending { return ScarecrowVoiceReviewViewModel.pendingNotice }
        if reference.isUsedForMatching { return Self.activeNotice }
        return Self.unqualifiedNotice
    }

    /// Nil means playback is available; otherwise the visible reason it is disabled.
    public func playbackDisabledReason(for label: String) -> String? {
        guard let receipt = realWireReceipt, ScarecrowVoicePlayback.isRealWireReceipt(receipt) else {
            return ScarecrowVoicePlayback.missingReceipt
        }
        guard library?.references[label] != nil else { return "no-reference" }
        return clips[label] == nil ? Self.noClipReason : nil
    }

    /// Nil means Confirm is enabled. Confirm needs the complete verified PCM for this reference.
    public func confirmDisabledReason(for label: String) -> String? {
        guard canMutate else { return isEnabled ? "busy" : Self.disabledNotice }
        switch clipStates[label] ?? .unloaded {
        case .verified: return nil
        case .loading: return "Loading audio…"
        case .incomplete(let why): return "\(Self.incompleteReason) (\(why))"
        case .unloaded: return "Load the reference audio to review it."
        }
    }

    /// Top-to-bottom order of the controls the keyboard can reach given current state; disabled
    /// controls are skipped, matching AppKit's key-view loop for standard SwiftUI controls.
    public func focusOrder(hasClipSource: Bool, hasHistoricalEntries: Bool) -> [String] {
        guard canMutate else { return [] }
        var order = [ScarecrowVoicesID.remember]
        for row in rows {
            order += [ScarecrowVoicesID.color(row.label), ScarecrowVoicesID.name(row.label)]
            guard row.reference != nil else { continue }
            if playbackDisabledReason(for: row.label) == nil { order.append(ScarecrowVoicesID.play(row.label)) }
            if hasClipSource { order.append(ScarecrowVoicesID.load(row.label)) }
            if library?.labels.contains(where: { $0 != row.label && library?.references[$0] == nil }) == true {
                order.append(ScarecrowVoicesID.reassign(row.label))
            }
            order.append(ScarecrowVoicesID.remove(row.label))
        }
        order += tentativeRows.filter { confirmDisabledReason(for: $0.label) == nil }.map { ScarecrowVoicesID.confirm($0.label) }
        if hasHistoricalEntries { order.append(ScarecrowVoicesID.importPreview) }
        return order
    }

    // MARK: Library

    public func refresh() async {
        await run { self.library = try await self.client.readLibrary() }
    }

    public func setRemember(_ on: Bool) async {
        guard canMutate else { return }
        await run { self.library = try await self.client.setRemember(on) }
    }

    public func setNameDraft(label: String, value: String) {
        nameDrafts[label] = value
    }

    public func nameDraft(for label: String, savedName: String) -> String {
        nameDrafts[label] ?? savedName
    }

    /// Keeps the submitted draft when the bridge fails and clears only the matching draft on success.
    @discardableResult
    public func rename(label: String, to name: String) async -> Bool {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard canMutate, !trimmed.isEmpty else { return false }
        if library?.names[label] == trimmed {
            if nameDrafts[label] == name { nameDrafts[label] = nil }
            return true
        }
        nameDrafts[label] = name
        let saved = await run { self.library = try await self.client.rename(label: label, name: trimmed) }
        if saved, nameDrafts[label] == name { nameDrafts[label] = nil }
        return saved
    }

    public func setColor(label: String, hex: String) async {
        guard canMutate, ScarecrowMacSettings.identityColors.contains(hex) else { return }
        await run { self.library = try await self.client.setColor(label: label, color: hex) }
    }

    // MARK: Destructive actions (explicit confirmation)

    public func requestRemoval(label: String) {
        guard canMutate, library?.references[label] != nil else { return }
        pendingRemoval = label
    }

    public func cancelPending() { pendingRemoval = nil; pendingReassign = nil }

    public func confirmRemoval() async {
        guard canMutate, let label = pendingRemoval else { return }
        pendingRemoval = nil
        await run {
            self.library = try await self.client.remove(label: label, confirmed: true)
            self.clips[label] = nil
            self.clipStates[label] = nil
        }
    }

    public func requestReassign(label: String, target: String) {
        guard canMutate, label != target, library?.references[label] != nil,
              library?.references[target] == nil else { return }
        pendingReassign = (label, target)
    }

    public func confirmReassign() async {
        guard canMutate, let pending = pendingReassign else { return }
        pendingReassign = nil
        await run {
            self.library = try await self.client.reassign(label: pending.label, to: pending.target, confirmed: true)
            self.clips[pending.label] = nil
            self.clipStates[pending.label] = nil
        }
    }

    // MARK: Reference audio, playback, tentative review

    public func loadClip(label: String, recordingID: String, entryID: String, expectedRevision: Int,
                         expectedSourceSHA256: String, snapshotDigest: String) async {
        clipStates[label] = .loading
        do {
            clips[label] = try await client.load(
                recordingID: recordingID, entryID: entryID, expectedRevision: expectedRevision,
                expectedSourceSHA256: expectedSourceSHA256, snapshotDigest: snapshotDigest)
            clipStates[label] = .verified
        } catch {
            clips[label] = nil
            clipStates[label] = .incomplete(Self.describe(error))
        }
    }

    /// Pulls the reference audio through the 3.1 voice clip path; only a fully verified clip enables Confirm.
    public func loadClip(label: String, source: ScarecrowVoiceClipSource) async {
        await loadClip(label: label, recordingID: source.recordingID, entryID: source.entryID,
                       expectedRevision: source.expectedRevision,
                       expectedSourceSHA256: source.expectedSourceSHA256, snapshotDigest: source.snapshotDigest)
    }

    @discardableResult
    public func play(label: String) -> ScarecrowVoicePlaybackResult {
        if let reason = playbackDisabledReason(for: label) { return .unavailable(reason) }
        return clips[label].map { player.play($0) } ?? .unavailable(Self.noClipReason)
    }

    /// Re-affirms a tentative reference's name under the current Remember preference.
    public func confirmTentative(label: String) async {
        guard confirmDisabledReason(for: label) == nil, let name = library?.names[label] else { return }
        await run {
            let admission = try await self.client.confirmReference(
                label: label, name: name, rememberOn: self.rememberOn, confirmed: true, jobID: nil)
            if case .rejected(let reason) = admission { self.notice = "Voice reference rejected: \(reason)" }
            self.library = try await self.client.readLibrary()
        }
    }

    // MARK: Historical import (preview, then confirm)

    public func previewImport(_ entries: [ScarecrowVoiceImportEntry]) async {
        guard canMutate, !entries.isEmpty else { return }
        await run {
            self.importPlan = try await self.client.previewImport(entries)
            self.importEntries = entries
        }
    }

    public func confirmImport() async {
        guard canMutate, let plan = importPlan, !plan.add.isEmpty else { return }
        let entries = importEntries
        await run {
            let result = try await self.client.confirmImport(entries, digest: plan.digest, confirmed: true)
            self.notice = "Imported \(result.applied) names. Voice references were not created."
            self.importPlan = nil
            self.library = try await self.client.readLibrary()
        }
    }

    public func cancelImport() { importPlan = nil; importEntries = [] }

    // MARK: Plumbing

    @discardableResult
    private func run(_ work: @MainActor () async throws -> Void) async -> Bool {
        guard !isBusy else { return false }
        isBusy = true
        defer { isBusy = false }
        notice = nil
        do {
            try await work()
            return true
        } catch {
            notice = Self.describe(error)
            return false
        }
    }

    private static func describe(_ error: Error) -> String {
        switch error as? ScarecrowVoiceClipError {
        case .unavailable(let why): return why
        case .remote(let message): return message
        case .timeout: return "The voice service did not answer in time."
        default: return "Voice service request failed."
        }
    }
}
