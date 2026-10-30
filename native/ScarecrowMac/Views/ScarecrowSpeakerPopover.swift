import AppKit
import Foundation
import SwiftUI
import ScarecrowShared

/// Sends one live speaker op; throwing keeps the popover open with the error.
public typealias ScarecrowSpeakerOpHandler = @MainActor (ScarecrowLiveSpeakerOp) async throws -> Void
public typealias ScarecrowSpeakerAddPersonHandler = @MainActor (String, String?) async throws -> ScarecrowLiveSpeaker
/// Reads saved voice names for one frozen turn without writing the journal.
public typealias ScarecrowVoiceSuggestionHandler = @MainActor (ScarecrowVoiceSuggestionRequest) async throws -> ScarecrowVoiceSuggestionReply

/// What selecting a saved name would do, resolved against the current session.
public enum ScarecrowSpeakerNameChoice: Equatable, Sendable {
    case assign(speakerID: String)
    case addParticipant(name: String)
    case createSpeaker(name: String)
    case unavailable(reason: String)

    public var isUnavailable: Bool {
        if case .unavailable = self { return true }
        return false
    }
}

/// View model driving the speaker popover's rename, merge, split, and undo actions.
///
/// The popover owns this as a `@StateObject`, so typed text survives row re-rendering. The turn,
/// source and session-bound operation handlers stay frozen; Undo can refresh with each snapshot.
@MainActor
public final class ScarecrowSpeakerPopoverViewModel: ObservableObject, Identifiable {
    public let id = UUID()
    public let originalTurns: [ScarecrowSpeakerTurn]
    @Published public private(set) var turn: ScarecrowSpeakerTurn
    @Published public var nameText: String
    @Published public var addPersonText = ""
    @Published public private(set) var otherSpeakers: [ScarecrowLiveSpeaker]
    @Published public private(set) var lastHumanOpID: String?
    @Published public private(set) var newSpeakerID: String?
    /// Inline error from the last failed op; the popover stays open while it shows.
    @Published public private(set) var errorText: String?
    @Published public private(set) var isSending = false
    /// Recognition evidence for this turn only; never a manual picker entry.
    @Published public private(set) var suggestions: [ScarecrowVoiceSuggestion] = []
    /// Searchable saved names, kept separate from recognized suggestions.
    @Published public private(set) var savedNames: [ScarecrowSavedVoiceName] = []
    @Published public private(set) var suggestionStatus: ScarecrowVoiceSuggestionStatus?
    @Published public private(set) var isSuggestionsLoading = false
    @Published public var savedNameQuery = ""
    public var onOp: ScarecrowSpeakerOpHandler?
    public var onAddPerson: ScarecrowSpeakerAddPersonHandler?
    public var onSuggestions: ScarecrowVoiceSuggestionHandler?
    public var onDismiss: (() -> Void)?

    let boundSessionID: String?
    private var suggestionRequest = 0
    var lastClusterKey: String?
    var lastLibraryFingerprint: String?
    var lastSuggestionSessionID: String?
    var lastSuggestionSource: String?
    @Published var suggestionErrorText: String?

    /// The journal id, or the runtime's sticky per-source default (`ls:<source>`) before a
    /// snapshot names the turn. Transcript entries without a source are `mic` in the runtime.
    public var speakerID: String {
        if let id = turn.speakerID, !id.isEmpty { return id }
        let source = turn.source.flatMap { $0.isEmpty ? nil : $0 } ?? "mic"
        return "ls:\(source)"
    }

    /// Kept for callers; every turn is addressable through its journal or default id.
    public var isAddressable: Bool { !speakerID.isEmpty }

    /// True while the owner's declared participants close the set: only they can be picked, and
    /// the open-set tools (rename, merge, new speaker, split) do not apply.
    public var isRosterMode: Bool { otherSpeakers.contains(where: \.isRoster) }

    /// The declared participants in roster order, the turn's current speaker included.
    public var rosterMembers: [ScarecrowLiveSpeaker] { otherSpeakers.filter(\.isRoster) }

    /// True when Save sends `label`, renaming the speaker on every line: a confirmed numbered
    /// voice, or a known source default while live detection is off (then the source default is
    /// the only way to name anyone).
    public var canRenameSpeakerGlobally: Bool {
        guard !isRosterMode, let current = otherSpeakers.first(where: { $0.id == speakerID }) else { return false }
        guard !current.isProvisional else { return false }
        return Self.isNumberedVoice(current.id) || (Self.isSourceDefault(current.id) && !isDetectionActive)
    }

    /// True when Save names the voice from this line only, as a new speaker. While detection is
    /// on, a source default still covers every line not yet matched to a voice, so renaming it
    /// would give one name to different people; a pending or unknown voice has no name to edit.
    public var namesVoiceFromThisLine: Bool {
        guard !isRosterMode, !turn.id.isEmpty, isDetectionActive else { return false }
        guard let current = otherSpeakers.first(where: { $0.id == speakerID }) else { return true }
        return current.isProvisional || Self.isSourceDefault(current.id) || Self.isUnknownVoice(current.id)
    }

    /// The name field shows when Save can do either.
    public var canNameSpeaker: Bool { canRenameSpeakerGlobally || namesVoiceFromThisLine }

    /// Live detection is on this session once a numbered or pending voice exists, or this line's
    /// own speaker is a numbered or unknown voice.
    public var isDetectionActive: Bool {
        otherSpeakers.contains { Self.isNumberedVoice($0.id) || $0.isProvisional }
            || Self.isNumberedVoice(speakerID) || Self.isUnknownVoice(speakerID)
    }

    /// Only confirmed numbered voices may be merged globally.
    public var canMergeSpeakerGlobally: Bool {
        guard !isRosterMode, let current = otherSpeakers.first(where: { $0.id == speakerID }) else { return false }
        return Self.isNumberedVoice(current.id) && !current.isProvisional
    }

    /// Merge targets exclude the turn's own speaker and every provisional candidate.
    public var mergeTargets: [ScarecrowLiveSpeaker] {
        guard canMergeSpeakerGlobally else { return [] }
        return otherSpeakers.filter { $0.id != speakerID && Self.isNumberedVoice($0.id) && !$0.isProvisional }
    }

    public var canUndo: Bool {
        guard let id = lastHumanOpID else { return false }
        return !id.isEmpty
    }

    /// The name shown for this turn, including a configured source fallback.
    public var currentSpeakerName: String {
        otherSpeakers.first(where: { $0.id == speakerID })?.name ?? turn.speakerName
    }

    /// Recognition evidence only: current-turn matches, bounded and deduplicated.
    public var visibleSuggestions: [ScarecrowVoiceSuggestion] {
        guard suggestionStatus?.offersRecognition != false else { return [] }
        let currentKey = ScarecrowParticipantRows.identity(currentSpeakerName)
        var seen: Set<String> = []
        return Array(suggestions.filter { suggestion in
            let key = ScarecrowParticipantRows.identity(suggestion.name)
            guard !key.isEmpty, key != currentKey, seen.insert(key).inserted else { return false }
            return true
        }.prefix(3))
    }

    /// Saved names as manual choices: no suggestion duplicates, no picker duplicates.
    public var manualSavedNames: [ScarecrowSavedVoiceName] {
        let suggestionKeys = Set(visibleSuggestions.map {
            ScarecrowParticipantRows.identity($0.name)
        })
        let pickerKeys = Set(assignableSpeakers.map {
            ScarecrowParticipantRows.identity($0.name)
        })
        let currentKey = ScarecrowParticipantRows.identity(currentSpeakerName)
        var seen: Set<String> = []
        return savedNames.filter { item in
            let key = ScarecrowParticipantRows.identity(item.name)
            guard !key.isEmpty, key != currentKey,
                  !suggestionKeys.contains(key), !pickerKeys.contains(key),
                  seen.insert(key).inserted else { return false }
            return true
        }
    }

    /// Searchable manual names; an empty query shows the bounded first page.
    public var filteredSavedNames: [ScarecrowSavedVoiceName] {
        let query = ScarecrowParticipantRows.identity(savedNameQuery)
        let matches = query.isEmpty ? manualSavedNames : manualSavedNames.filter {
            ScarecrowParticipantRows.identity($0.name).contains(query)
        }
        return Array(matches.prefix(50))
    }

    /// Whether the popover has anything to say about saved names right now.
    public var showsVoiceNameChoices: Bool {
        onSuggestions != nil
            && (isSuggestionsLoading || !visibleSuggestions.isEmpty
                || !manualSavedNames.isEmpty || suggestionNotice != nil)
    }

    /// Visible, content-free reason the saved-name section cannot offer a match.
    public var suggestionNotice: String? {
        if let suggestionErrorText { return suggestionErrorText }
        guard let suggestionStatus else { return nil }
        if suggestionStatus == .ok, visibleSuggestions.isEmpty, manualSavedNames.isEmpty {
            return "No other saved voice names to choose."
        }
        return suggestionStatus.notice
    }

    /// Resolve a saved name against this session without merging or enrolling.
    public func nameChoice(for name: String) -> ScarecrowSpeakerNameChoice {
        let value = ScarecrowParticipantRows.canonicalName(name)
        let key = ScarecrowParticipantRows.identity(value)
        guard !value.isEmpty, !key.isEmpty, !turn.id.isEmpty else {
            return .unavailable(reason: "Choose a name for this turn.")
        }
        if key == ScarecrowParticipantRows.identity(currentSpeakerName) {
            return .unavailable(reason: "This turn already has that name.")
        }
        if isRosterMode {
            if let member = rosterMembers.first(where: {
                ScarecrowParticipantRows.identity($0.name) == key
            }) {
                return member.id == speakerID
                    ? .unavailable(reason: "This turn already has that name.")
                    : .assign(speakerID: member.id)
            }
            return isRosterFull
                ? .unavailable(reason: "Participants are full.")
                : .addParticipant(name: value)
        }
        let existing = otherSpeakers.filter {
            $0.id != speakerID
                && (!$0.isDefault || $0.isConfigured)
                && ScarecrowParticipantRows.identity($0.name) == key
        }.sorted {
            if $0.isHuman != $1.isHuman { return $0.isHuman }
            return $0.id < $1.id
        }.first
        if let existing {
            return .assign(speakerID: existing.id)
        }
        return .createSpeaker(name: value)
    }

    public func nameChoiceHelp(for name: String) -> String {
        switch nameChoice(for: name) {
        case let .assign(speakerID):
            let shown = otherSpeakers.first(where: { $0.id == speakerID })?.name ?? speakerID
            return "Assign this turn to \(shown)"
        case let .addParticipant(name):
            return "Add \(name) to participants and assign this turn"
        case let .createSpeaker(name):
            return "Name this voice from this turn as \(name)"
        case let .unavailable(reason):
            return reason
        }
    }

    /// Validate before the annotation callback, then bind the journal assignment again.
    func addSuggestedParticipant(
        named name: String, binding: ScarecrowVoiceSuggestionBinding
    ) async {
        guard !isSending, !turn.id.isEmpty, !isRosterFull else { return }
        isSending = true
        errorText = nil
        defer { isSending = false }
        do {
            guard let onOp, let onAddPerson else {
                throw NSError(domain: "ScarecrowSpeakerEditor", code: 1,
                    userInfo: [NSLocalizedDescriptionKey:
                        "Participant editing is unavailable. Your change has not been saved."])
            }
            try await onOp(.validateSuggestionBinding(binding))
            let member = try await onAddPerson(name, turn.source)
            if !otherSpeakers.contains(where: { $0.id == member.id }) {
                otherSpeakers.append(member)
            }
            do {
                try await onOp(.assignSavedName(
                    binding: binding, speakerID: member.id, name: nil, createNew: false))
            } catch {
                errorText = "Added \(member.name) to participants, but this turn was not assigned. \(error.localizedDescription)"
                return
            }
            onDismiss?()
        } catch {
            errorText = error.localizedDescription
        }
    }

    /// Read saved names for this frozen turn; stale replies never replace state.
    public func loadSuggestions(force: Bool = false) async {
        guard let onSuggestions, !turn.id.isEmpty else { return }
        suggestionRequest += 1
        let requestID = suggestionRequest
        suggestionErrorText = nil
        isSuggestionsLoading = true
        defer { if requestID == suggestionRequest { isSuggestionsLoading = false } }
        let request = ScarecrowVoiceSuggestionRequest(
            entryID: turn.id,
            source: turn.source.flatMap { $0.isEmpty ? nil : $0 } ?? "mic",
            refresh: force,
            clusterKey: lastClusterKey,
            libraryFingerprint: lastLibraryFingerprint
        )
        if force {
            suggestions = []
            savedNames = []
            suggestionStatus = nil
            lastSuggestionSessionID = nil
            lastSuggestionSource = nil
            lastClusterKey = nil
            lastLibraryFingerprint = nil
        }
        do {
            let reply = try await onSuggestions(request)
            guard requestID == suggestionRequest else { return }
            guard replyMatchesCurrentTurn(reply, request: request, allowRebind: force) else {
                suggestions = []
                savedNames = []
                suggestionStatus = nil
                // Retain the last accepted binding for an explicit refresh request.
                // A nil status keeps choices unavailable until that reply succeeds.
                suggestionErrorText = "Saved voice names changed; refresh."
                return
            }
            let hasClusterEvidence = reply.status.offersRecognition
                && reply.clusterKey != nil
            suggestions = hasClusterEvidence ? reply.suggestions : []
            savedNames = reply.status == .libraryUnavailable
                || reply.status == .detectionUnavailable
                || reply.status == .stale
                ? [] : reply.savedNames
            suggestionStatus = reply.status
            lastSuggestionSessionID = reply.sessionID
            lastSuggestionSource = reply.source
            lastClusterKey = reply.clusterKey
            lastLibraryFingerprint = reply.libraryFingerprint
        } catch {
            guard requestID == suggestionRequest else { return }
            suggestions = []
            savedNames = []
            suggestionStatus = nil
            lastSuggestionSessionID = nil
            lastSuggestionSource = nil
            lastClusterKey = nil
            lastLibraryFingerprint = nil
            suggestionErrorText = error.localizedDescription
        }
    }

    private func replyMatchesCurrentTurn(
        _ reply: ScarecrowVoiceSuggestionReply,
        request: ScarecrowVoiceSuggestionRequest,
        allowRebind: Bool
    ) -> Bool {
        guard reply.entryID == turn.id, reply.entryID == request.entryID else { return false }
        if let boundSessionID, reply.sessionID != boundSessionID { return false }
        guard let source = reply.source, !source.isEmpty else { return false }
        if reply.status == .stale {
            return true
        }
        guard Self.normalizedSource(source) == Self.normalizedSource(request.source) else {
            return false
        }
        if !allowRebind {
            if let clusterKey = request.clusterKey, reply.clusterKey != clusterKey {
                return false
            }
            if let fingerprint = request.libraryFingerprint,
               reply.libraryFingerprint != fingerprint {
                return false
            }
        }
        return true
    }

    static func normalizedSource(_ source: String?) -> String {
        switch (source ?? "mic").lowercased() {
        case "mic", "microphone": return "mic"
        case "sys", "system": return "sys"
        default: return (source ?? "").lowercased()
        }
    }

    public init(
        turn: ScarecrowSpeakerTurn,
        otherSpeakers: [ScarecrowLiveSpeaker] = [],
        lastHumanOpID: String? = nil,
        newSpeakerID: String? = nil,
        onOp: ScarecrowSpeakerOpHandler? = nil,
        onAddPerson: ScarecrowSpeakerAddPersonHandler? = nil,
        onSuggestions: ScarecrowVoiceSuggestionHandler? = nil,
        onDismiss: (() -> Void)? = nil,
        originalTurns: [ScarecrowSpeakerTurn] = [],
        sessionID: String? = nil
    ) {
        self.originalTurns = originalTurns.isEmpty ? [turn] : originalTurns
        self.turn = turn
        self.nameText = turn.speakerName
        self.otherSpeakers = otherSpeakers
        self.lastHumanOpID = lastHumanOpID
        self.newSpeakerID = newSpeakerID
        self.onOp = onOp
        self.onAddPerson = onAddPerson
        self.onSuggestions = onSuggestions
        self.onDismiss = onDismiss
        self.boundSessionID = sessionID
    }

    /// Refreshes handlers and Undo without changing the frozen edit addresses or draft.
    public func update(
        turn: ScarecrowSpeakerTurn,
        otherSpeakers: [ScarecrowLiveSpeaker],
        lastHumanOpID: String?,
        newSpeakerID: String?,
        onOp: ScarecrowSpeakerOpHandler?,
        onAddPerson: ScarecrowSpeakerAddPersonHandler? = nil,
        onDismiss: (() -> Void)?
    ) {
        // Source and merge target identities/names are frozen for this editor lifetime.
        if self.lastHumanOpID != lastHumanOpID { self.lastHumanOpID = lastHumanOpID }
        if self.newSpeakerID != newSpeakerID { self.newSpeakerID = newSpeakerID }
        // The first handler captures the session in which this frozen turn was presented.
        // Replacing it across session replacement could send an old entry into the new session.
        self.onDismiss = onDismiss
    }

    /// Enter and the Save button both land here; one in-flight save sends exactly one op:
    /// a new named speaker for this line, or a rename of the speaker on every line.
    public func saveRename() async {
        let trimmed = nameText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        if namesVoiceFromThisLine {
            // Enter on the untouched prefill, or a placeholder, would move this line to a new
            // speaker no better named than before.
            guard !Self.isPlaceholder(trimmed, prefill: turn.speakerName) else { return }
            await perform(.createAssignment(entryID: turn.id, scope: .turn, name: trimmed))
        } else if canRenameSpeakerGlobally {
            await perform(.label(speakerID: speakerID, name: trimmed))
        }
    }

    public func merge(into targetSpeakerID: String) async {
        guard canMergeSpeakerGlobally, mergeTargets.contains(where: { $0.id == targetSpeakerID }) else { return }
        await perform(.merge(fromSpeakerID: speakerID, intoSpeakerID: targetSpeakerID))
    }

    /// Correct one transcript entry without changing the speaker identity globally.
    public func assignTurn(to targetSpeakerID: String) async {
        guard assignableSpeakers.contains(where: { $0.id == targetSpeakerID }) else { return }
        await perform(.assign(entryID: turn.id, speakerID: targetSpeakerID, scope: .turn))
    }

    /// Adds a roster member and assigns this entry through the same Undo-aware op path as a pick.
    public func addPerson() async {
        await addParticipant(named: addPersonText, clearDraft: true)
    }

    /// An explicit participant addition: a saved name never silently joins a roster.
    private func addParticipant(named raw: String, clearDraft: Bool = false) async {
        let name = ScarecrowParticipantRows.canonicalName(raw)
        guard !turn.id.isEmpty, !name.isEmpty, !isRosterFull else { return }
        let entryID = turn.id
        let source = turn.source
        let existing = rosterMembers.first(where: {
            ScarecrowParticipantRows.identity($0.name) == ScarecrowParticipantRows.identity(name)
        })
        await perform({
            let member: ScarecrowLiveSpeaker
            if let existing {
                member = existing
            } else {
                guard let onAddPerson else {
                    throw ScarecrowBridgeClientError.commandFailed(
                        "Participant editing is unavailable. Your change has not been saved.", code: "invalid_state")
                }
                member = try await onAddPerson(name, source)
                if !otherSpeakers.contains(where: { $0.id == member.id }) {
                    otherSpeakers.append(member)
                }
            }
            return .assign(entryID: entryID, speakerID: member.id, scope: .turn)
        }, onSuccess: { if clearDraft { addPersonText = "" } })
    }

    public var isRosterFull: Bool { rosterMembers.count >= ScarecrowParticipantRows.maximumRows }

    public func splitTurn() async {
        guard !isRosterMode else { return }
        await perform(.createAssignment(entryID: turn.id, scope: .turn))
    }

    public func splitFollowing() async {
        guard !isRosterMode else { return }
        await perform(.createAssignment(entryID: turn.id, scope: .following))
    }

    /// Only an explicit owner selection can switch the frozen original edit address.
    public func selectTurn(_ entryID: String) {
        guard !isSending, let selected = originalTurns.first(where: { $0.id == entryID }), selected.id != turn.id else { return }
        suggestionRequest += 1
        turn = selected
        nameText = selected.speakerName
        errorText = nil
        suggestions = []
        savedNames = []
        suggestionStatus = nil
        suggestionErrorText = nil
        lastClusterKey = nil
        lastLibraryFingerprint = nil
        lastSuggestionSessionID = nil
        lastSuggestionSource = nil
        Task { await loadSuggestions() }
    }

    /// True for a split segment below the first, which can rejoin its parent line.
    public var canJoinWithLineAbove: Bool {
        guard let parentEntryID = turn.parentEntryID else { return false }
        return turn.id != "\(parentEntryID)~1"
    }

    public func joinWithLineAbove() async {
        guard let parentEntryID = turn.parentEntryID else { return }
        await perform(.unsplit(entryID: parentEntryID))
    }

    /// Any whole line, in either mode, can be removed from the transcript; Undo brings it back.
    /// A split part cannot: rejoin the line first (removing the whole line hides every part).
    public var canRemoveLine: Bool { turn.canRemoveLine }

    public func removeLine() async {
        guard canRemoveLine else { return }
        await perform(.exclude(entryID: turn.id))
    }

    public func undo() async {
        guard let opID = lastHumanOpID, !opID.isEmpty else { return }
        await perform(.undo(targetOpID: opID))
    }

    /// Dismisses only after the op succeeds; a failure stays open with the error inline.
    func perform(_ op: ScarecrowLiveSpeakerOp) async {
        await perform { op }
    }

    private func perform(
        _ makeOp: () async throws -> ScarecrowLiveSpeakerOp,
        onSuccess: () -> Void = {}
    ) async {
        guard !isSending else { return }
        isSending = true
        errorText = nil
        defer { isSending = false }
        do {
            guard let onOp else { throw NSError(domain: "ScarecrowSpeakerEditor", code: 1,
                userInfo: [NSLocalizedDescriptionKey: "Speaker editing is unavailable. Your change has not been saved."]) }
            let op = try await makeOp()
            try await onOp(op)
            onSuccess()
            onDismiss?()
        } catch {
            errorText = error.localizedDescription
        }
    }

    /// Lowercased names shown for a voice nobody has named yet (`ScarecrowSpeakerTurn.defaultName`
    /// and the truncated-snapshot stand-in); naming a voice from a line never creates one of them.
    private static let placeholderNames: Set<String> = ["mic speaker", "system speaker", "speaker", "unidentified"]

    /// The untouched prefill or a placeholder name, `Speaker <n>` included, in any case.
    private static func isPlaceholder(_ name: String, prefill: String) -> Bool {
        let lowered = name.lowercased()
        return lowered == prefill.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            || placeholderNames.contains(lowered)
            || lowered.range(of: #"^speaker\s+[0-9]+$"#, options: .regularExpression) != nil
    }

    static func isNumberedVoice(_ id: String) -> Bool {
        guard id.hasPrefix("ls:"), let number = Int(id.dropFirst(3)) else { return false }
        return number > 0
    }

    private static func isSourceDefault(_ id: String) -> Bool {
        id == "ls:mic" || id == "ls:sys"
    }

    /// The runtime's unmatched voice (`ls:unknown:<hex>`) or the client's stand-in for a line a
    /// truncated snapshot left out (`unidentified:<entryID>`).
    private static func isUnknownVoice(_ id: String) -> Bool {
        id.hasPrefix("ls:unknown:") || id.hasPrefix("unidentified:")
    }
}

/// Popover anchored to the speaker turn chip offering rename, merge, split, and undo operations.
public struct ScarecrowSpeakerPopover: View {
    @StateObject var viewModel: ScarecrowSpeakerPopoverViewModel
    @Environment(\.scarecrowTextScale) var textScale
    private let inputs: Inputs?

    /// Latest row inputs, re-applied to the retained view model on every render.
    private struct Inputs {
        let turn: ScarecrowSpeakerTurn
        let otherSpeakers: [ScarecrowLiveSpeaker]
        let lastHumanOpID: String?
        let newSpeakerID: String?
        let onOp: ScarecrowSpeakerOpHandler?
        let onAddPerson: ScarecrowSpeakerAddPersonHandler?
        let onDismiss: (() -> Void)?
    }

    public init(viewModel: ScarecrowSpeakerPopoverViewModel) {
        _viewModel = StateObject(wrappedValue: viewModel)
        inputs = nil
    }

    public init(
        turn: ScarecrowSpeakerTurn,
        otherSpeakers: [ScarecrowLiveSpeaker] = [],
        lastHumanOpID: String? = nil,
        newSpeakerID: String? = nil,
        onOp: ScarecrowSpeakerOpHandler? = nil,
        onAddPerson: ScarecrowSpeakerAddPersonHandler? = nil,
        onSuggestions: ScarecrowVoiceSuggestionHandler? = nil,
        onDismiss: (() -> Void)? = nil,
        sessionID: String? = nil
    ) {
        // StateObject evaluates this once per popover lifetime; later renders go through update.
        _viewModel = StateObject(wrappedValue: ScarecrowSpeakerPopoverViewModel(
            turn: turn,
            otherSpeakers: otherSpeakers,
            lastHumanOpID: lastHumanOpID,
            newSpeakerID: newSpeakerID,
            onOp: onOp,
            onAddPerson: onAddPerson,
            onSuggestions: onSuggestions,
            onDismiss: onDismiss,
            sessionID: sessionID
        ))
        inputs = Inputs(
            turn: turn, otherSpeakers: otherSpeakers, lastHumanOpID: lastHumanOpID,
            newSpeakerID: newSpeakerID, onOp: onOp, onAddPerson: onAddPerson, onDismiss: onDismiss)
    }

    private func applyInputs() {
        guard let inputs else { return }
        viewModel.update(
            turn: inputs.turn, otherSpeakers: inputs.otherSpeakers,
            lastHumanOpID: inputs.lastHumanOpID, newSpeakerID: inputs.newSpeakerID,
            onOp: inputs.onOp, onAddPerson: inputs.onAddPerson, onDismiss: inputs.onDismiss)
    }

    private func save() {
        Task { await viewModel.saveRename() }
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            if viewModel.originalTurns.count > 1 {
                Picker("Original turn", selection: Binding(get: { viewModel.turn.id }, set: { viewModel.selectTurn($0) })) {
                    ForEach(viewModel.originalTurns) { turn in
                        Text("\(ScarecrowLiveSummary.formatElapsed(turn.elapsed ?? 0)) · \(turn.text.prefix(60))").tag(turn.id)
                    }
                }
                .accessibilityIdentifier("scarecrow.speakerPopover.originalTurn")
            }
            if viewModel.isRosterMode {
                rosterSection
                voiceNameSection
            } else {
                openSetSections
            }

            if viewModel.canJoinWithLineAbove {
                Divider()
                Button("Rejoin original line") {
                    Task { await viewModel.joinWithLineAbove() }
                }
                .scarecrowFont(ScarecrowFont.label)
                .help("Undo the automatic split and show all parts of this line as one line again")
                .accessibilityIdentifier("scarecrow.speakerPopover.joinLine")
            }

            Divider()

            // Remove line
            Button {
                Task { await viewModel.removeLine() }
            } label: {
                Label("Remove line", systemImage: "minus.circle")
            }
            .scarecrowFont(ScarecrowFont.label)
            .disabled(!viewModel.canRemoveLine)
            .help(viewModel.canRemoveLine
                  ? "Remove this line from the transcript. Undo brings it back."
                  : ScarecrowSpeakerTurn.rejoinToRemoveHelp)
            .accessibilityIdentifier("scarecrow.speakerPopover.removeLine")

            // Undo
            Button("Undo last") {
                Task { await viewModel.undo() }
            }
            .scarecrowFont(ScarecrowFont.label)
            .disabled(!viewModel.canUndo)
            .accessibilityIdentifier("scarecrow.speakerPopover.undo")

            if let errorText = viewModel.errorText {
                Text(errorText)
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowError)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("scarecrow.speakerPopover.error")
            }
        }
        .disabled(viewModel.isSending)
        .padding(ScarecrowDesign.Spacing.m)
        .frame(minWidth: 220)
        .onAppear {
            applyInputs()
            Task { await viewModel.loadSuggestions() }
        }
        .onChange(of: inputs?.turn) { _, _ in applyInputs() }
        .onChange(of: inputs?.otherSpeakers) { _, _ in applyInputs() }
        .onChange(of: inputs?.lastHumanOpID) { _, _ in applyInputs() }
        .onChange(of: inputs?.newSpeakerID) { _, _ in applyInputs() }
    }

    /// The widest the participants list may grow, at standard text size, before names end in an
    /// ellipsis. It scales with the text size setting so a name under 24 characters never does.
    static let rosterMaximumWidth: CGFloat = 360

    /// Every declared participant, the turn's current speaker checked; a pick assigns this turn only.
    var rosterSection: some View { rosterContent }

    /// Rename, merge, assign, split and rejoin: the tools of an open set of speakers.
    @ViewBuilder private var openSetSections: some View {
        if viewModel.canNameSpeaker {
            // Rename
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text("SPEAKER NAME")
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowTextSecondary)

                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    TextField("Speaker name", text: $viewModel.nameText)
                        .textFieldStyle(.roundedBorder)
                        .scarecrowFont(ScarecrowFont.body)
                        .onSubmit(save)
                        .accessibilityIdentifier("scarecrow.speakerPopover.rename")

                    Button(viewModel.namesVoiceFromThisLine ? "Name this voice" : "Save", action: save)
                        .keyboardShortcut(.defaultAction)
                        .scarecrowFont(ScarecrowFont.label)
                        .help(viewModel.namesVoiceFromThisLine
                              ? "Name this voice from this line"
                              : "Rename this speaker on every line")
                        .accessibilityIdentifier("scarecrow.speakerPopover.save")
                }
            }
        }
        voiceNameSection
        if !viewModel.assignableSpeakers.isEmpty {
            assignmentSection
        }
        if viewModel.canMergeSpeakerGlobally {
            Divider()
            // Merge
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Menu {
                    ForEach(viewModel.mergeTargets) { speaker in
                        Button(viewModel.assignmentDisplayName(for: speaker)) {
                            Task { await viewModel.merge(into: speaker.id) }
                        }
                    }
                } label: {
                    Text("Merge into…")
                        .scarecrowFont(ScarecrowFont.label)
                }
                .disabled(viewModel.mergeTargets.isEmpty)
                .accessibilityIdentifier("scarecrow.speakerPopover.merge")
            }
        }
        Divider()

        // Split
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Text("WRONG SPEAKER? MOVE TO A NEW ONE")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextSecondary)

            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Button("This line") {
                    Task { await viewModel.splitTurn() }
                }
                .scarecrowFont(ScarecrowFont.label)
                .help("Give only this line to a new speaker")
                .accessibilityIdentifier("scarecrow.speakerPopover.splitTurn")

                Button("This line onward") {
                    Task { await viewModel.splitFollowing() }
                }
                .scarecrowFont(ScarecrowFont.label)
                .help("Give this line and the lines after it to a new speaker")
                .accessibilityIdentifier("scarecrow.speakerPopover.splitFollowing")
            }
        }

    }
}
