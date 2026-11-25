import Combine
import Foundation
import ScarecrowShared

public struct ScarecrowPhoneParticipant: Codable, Equatable, Identifiable, Sendable {
    public let id: UUID
    public let name: String

    public init(id: UUID = UUID(), name: String) {
        self.id = id
        self.name = name
    }
}

public struct ScarecrowPhoneParticipantSource: Codable, Equatable, Hashable, Sendable {
    public let eventsSHA256: String
    public let derivedEventsFileName: String?

    public init(eventsSHA256: String, derivedEventsFileName: String?) {
        self.eventsSHA256 = eventsSHA256
        self.derivedEventsFileName = derivedEventsFileName
    }
}

public struct ScarecrowPhoneParticipantAssignments: Codable, Equatable, Sendable {
    public let source: ScarecrowPhoneParticipantSource
    public var participantByLineID: [String: UUID]

    public init(source: ScarecrowPhoneParticipantSource, participantByLineID: [String: UUID] = [:]) {
        self.source = source
        self.participantByLineID = participantByLineID
    }
}

public struct ScarecrowPhoneParticipantsDocument: Codable, Equatable, Sendable {
    public static let currentSchemaVersion = 1
    public static let maximumParticipants = 32
    public static let maximumNameLength = 48

    public let schemaVersion: Int
    public let sessionID: String
    public let audioSHA256: String
    public var participants: [ScarecrowPhoneParticipant]
    public var assignmentSets: [ScarecrowPhoneParticipantAssignments]

    public init(
        sessionID: String,
        audioSHA256: String,
        participants: [ScarecrowPhoneParticipant] = [],
        assignmentSets: [ScarecrowPhoneParticipantAssignments] = []
    ) {
        schemaVersion = Self.currentSchemaVersion
        self.sessionID = sessionID
        self.audioSHA256 = audioSHA256
        self.participants = participants
        self.assignmentSets = assignmentSets
    }
}

public struct ScarecrowPhoneParticipantLineCaptions: Equatable, Sendable {
    public let primary: String?
    public let secondary: String?

    public init(macCaption: String?, phoneParticipantName: String?) {
        let mac = macCaption?.trimmingCharacters(in: .whitespacesAndNewlines)
        let phone = phoneParticipantName?.trimmingCharacters(in: .whitespacesAndNewlines)
        primary = mac.flatMap { $0.isEmpty ? nil : $0 } ?? phone.map { "iPhone · \($0)" }
        secondary = mac.flatMap { $0.isEmpty ? nil : $0 }.flatMap { _ in
            phone.flatMap { $0.isEmpty ? nil : "iPhone · \($0)" }
        }
    }
}

enum ScarecrowPhoneParticipantsError: Error, LocalizedError {
    case invalidAudio
    case identityMismatch
    case invalidDocument

    var errorDescription: String? {
        switch self {
        case .invalidAudio: "Saved audio could not be verified for participant storage."
        case .identityMismatch: "Participant data belongs to a different saved recording."
        case .invalidDocument: "Participant data could not be read safely."
        }
    }
}

/// Stores phone-only labels beside a verified audio asset, outside transfer packages.
struct ScarecrowPhoneParticipantsStore {
    private let detail: ScarecrowSavedRecordingDetail
    private let directoryURL: URL
    private let documentURL: URL
    private let fileManager = FileManager.default

    init(detail: ScarecrowSavedRecordingDetail) throws {
        let parent = detail.audioURL.deletingLastPathComponent()
        guard detail.audioURL.lastPathComponent == "audio.wav",
              try Self.isRegularNonSymlinkFile(detail.audioURL),
              try Self.isDirectoryNonSymlink(parent),
              try Self.fileSize(detail.audioURL) == detail.audioByteCount else {
            throw ScarecrowPhoneParticipantsError.invalidAudio
        }
        self.detail = detail
        directoryURL = detail.audioURL.deletingLastPathComponent()
            .appendingPathComponent("PhoneParticipants", isDirectory: true)
        documentURL = directoryURL.appendingPathComponent("participants.json")
    }

    func load() throws -> ScarecrowPhoneParticipantsDocument? {
        try verifyAudio()
        guard fileManager.fileExists(atPath: directoryURL.path) else { return nil }
        guard try directoryURL.resourceValues(forKeys: [.isSymbolicLinkKey]).isSymbolicLink != true,
              fileManager.fileExists(atPath: documentURL.path) else { return nil }
        guard try documentURL.resourceValues(forKeys: [.isSymbolicLinkKey]).isSymbolicLink != true,
              try Self.isRegularNonSymlinkFile(documentURL) else {
            throw ScarecrowPhoneParticipantsError.invalidDocument
        }
        let data = try Data(contentsOf: documentURL, options: .mappedIfSafe)
        let document: ScarecrowPhoneParticipantsDocument
        do {
            document = try JSONDecoder().decode(ScarecrowPhoneParticipantsDocument.self, from: data)
        } catch {
            throw ScarecrowPhoneParticipantsError.invalidDocument
        }
        guard Self.isValid(document), document.sessionID == detail.sessionID,
              document.audioSHA256 == detail.audioSHA256 else {
            throw ScarecrowPhoneParticipantsError.identityMismatch
        }
        return document
    }

    func save(_ document: ScarecrowPhoneParticipantsDocument) throws {
        try verifyAudio()
        guard Self.isValid(document), document.sessionID == detail.sessionID,
              document.audioSHA256 == detail.audioSHA256 else {
            throw ScarecrowPhoneParticipantsError.identityMismatch
        }
        if fileManager.fileExists(atPath: directoryURL.path),
           try directoryURL.resourceValues(forKeys: [.isSymbolicLinkKey]).isSymbolicLink == true {
            throw ScarecrowPhoneParticipantsError.invalidDocument
        }
        try ScarecrowPrivateFiles.createDirectory(at: directoryURL)
        try setPrivateBackupExcluded(directoryURL)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        let temporary = directoryURL.appendingPathComponent("participants-\(UUID().uuidString).tmp")
        guard ScarecrowPrivateFiles.createFile(at: temporary) else {
            throw ScarecrowPhoneParticipantsError.invalidDocument
        }
        defer { try? fileManager.removeItem(at: temporary) }
        try encoder.encode(document).write(to: temporary)
        try fileManager.setAttributes(
            [.protectionKey: FileProtectionType.completeUntilFirstUserAuthentication],
            ofItemAtPath: temporary.path)
        try excludeFromBackup(temporary)
        if fileManager.fileExists(atPath: documentURL.path) {
            guard try Self.isRegularNonSymlinkFile(documentURL) else {
                throw ScarecrowPhoneParticipantsError.invalidDocument
            }
            _ = try fileManager.replaceItemAt(documentURL, withItemAt: temporary)
        } else {
            try fileManager.moveItem(at: temporary, to: documentURL)
        }
    }

    private func verifyAudio() throws {
        guard try Self.isRegularNonSymlinkFile(detail.audioURL),
              try Self.fileSize(detail.audioURL) == detail.audioByteCount else {
            throw ScarecrowPhoneParticipantsError.invalidAudio
        }
    }

    private func setPrivateBackupExcluded(_ url: URL) throws {
        try fileManager.setAttributes(
            [.posixPermissions: ScarecrowPrivateFiles.directoryPermissions,
             .protectionKey: FileProtectionType.completeUntilFirstUserAuthentication],
            ofItemAtPath: url.path)
        try excludeFromBackup(url)
    }

    private func excludeFromBackup(_ url: URL) throws {
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        var mutableURL = url
        try mutableURL.setResourceValues(values)
    }

    private static func isRegularNonSymlinkFile(_ url: URL) throws -> Bool {
        let values = try url.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey])
        return values.isRegularFile == true && values.isSymbolicLink != true
    }

    private static func isDirectoryNonSymlink(_ url: URL) throws -> Bool {
        let values = try url.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey])
        return values.isDirectory == true && values.isSymbolicLink != true
    }

    private static func fileSize(_ url: URL) throws -> Int64 {
        let values = try url.resourceValues(forKeys: [.fileSizeKey])
        guard let fileSize = values.fileSize else { throw ScarecrowPhoneParticipantsError.invalidAudio }
        return Int64(fileSize)
    }

    private static func isValid(_ document: ScarecrowPhoneParticipantsDocument) -> Bool {
        guard document.schemaVersion == ScarecrowPhoneParticipantsDocument.currentSchemaVersion,
              !document.sessionID.isEmpty, isDigest(document.audioSHA256),
              document.participants.count <= ScarecrowPhoneParticipantsDocument.maximumParticipants else {
            return false
        }
        let participantIDs = document.participants.map(\.id)
        guard Set(participantIDs).count == participantIDs.count,
              Set(document.participants.map { normalizedNameKey($0.name) }).count == document.participants.count,
              document.participants.allSatisfy({ isValidName($0.name) && normalizedName($0.name) == $0.name }) else {
            return false
        }
        return document.assignmentSets.allSatisfy { set in
            isDigest(set.source.eventsSHA256) &&
                set.participantByLineID.allSatisfy { !$0.key.isEmpty && participantIDs.contains($0.value) }
        }
    }

    static func isDigest(_ value: String) -> Bool {
        value.count == 64 && value.allSatisfy(\.isHexDigit)
    }

    static func normalizedName(_ value: String) -> String {
        value.split(whereSeparator: \.isWhitespace).joined(separator: " ")
    }

    static func normalizedNameKey(_ value: String) -> String {
        normalizedName(value).folding(options: [.caseInsensitive], locale: Locale(identifier: "en_US_POSIX"))
    }

    static func isValidName(_ value: String) -> Bool {
        !value.isEmpty && value.count <= ScarecrowPhoneParticipantsDocument.maximumNameLength &&
            value.utf8.count <= 192 && !value.unicodeScalars.contains(where: CharacterSet.controlCharacters.contains)
    }
}

@MainActor
public final class ScarecrowPhoneParticipantsController: ObservableObject {
    public static let maximumParticipants = ScarecrowPhoneParticipantsDocument.maximumParticipants
    public static let maximumNameLength = ScarecrowPhoneParticipantsDocument.maximumNameLength

    @Published public private(set) var detail: ScarecrowSavedRecordingDetail
    @Published public private(set) var document: ScarecrowPhoneParticipantsDocument?
    @Published public private(set) var storageError: String?
    @Published public private(set) var saveError: String?
    @Published public var editorName = ""
    @Published public private(set) var editingParticipantID: UUID?
    @Published public private(set) var initialEditorName = ""
    @Published public var isEditorPresented = false
    @Published public var isDiscardConfirmationPresented = false
    @Published public var removalParticipantID: UUID?

    private var store: ScarecrowPhoneParticipantsStore?
    private var seekableLineIDs: Set<String> = []
    private var currentLineAssignments: [String: UUID] = [:]

    public init(detail: ScarecrowSavedRecordingDetail) {
        self.detail = detail
        load(for: detail)
    }

    public var participants: [ScarecrowPhoneParticipant] { document?.participants ?? [] }
    public var canEdit: Bool { document != nil && store != nil }

    public func update(detail updated: ScarecrowSavedRecordingDetail) {
        if updated.sessionID == detail.sessionID, updated.audioSHA256 == detail.audioSHA256 {
            detail = updated
            refreshSourceIndexes()
            return
        }
        detail = updated
        load(for: updated)
    }

    public func participant(for lineID: String) -> ScarecrowPhoneParticipant? {
        guard canAssign(lineID: lineID), let document,
              let assignment = currentLineAssignments[lineID] else { return nil }
        return document.participants.first { $0.id == assignment }
    }

    public func canAssign(lineID: String) -> Bool {
        guard canEdit, !detail.isIncomplete, currentAssignmentSource != nil else { return false }
        return seekableLineIDs.contains(lineID)
    }

    public func beginAdd() {
        guard canEdit, participants.count < Self.maximumParticipants else { return }
        editingParticipantID = nil
        editorName = ""
        initialEditorName = ""
        saveError = nil
        isEditorPresented = true
    }

    public func beginRename(_ participant: ScarecrowPhoneParticipant) {
        guard canEdit, participants.contains(where: { $0.id == participant.id }) else { return }
        editingParticipantID = participant.id
        editorName = participant.name
        initialEditorName = participant.name
        saveError = nil
        isEditorPresented = true
    }

    public func requestCloseEditor() {
        if editorName != initialEditorName {
            isDiscardConfirmationPresented = true
        } else {
            discardEditor()
        }
    }

    public func discardEditor() {
        isDiscardConfirmationPresented = false
        isEditorPresented = false
        editingParticipantID = nil
        editorName = ""
        initialEditorName = ""
        saveError = nil
    }

    @discardableResult
    public func saveEditor() -> Bool {
        guard canEdit else { saveError = Self.storageFailureMessage; return false }
        let name = ScarecrowPhoneParticipantsStore.normalizedName(editorName)
        guard ScarecrowPhoneParticipantsStore.isValidName(name) else {
            saveError = "Enter a name up to \(Self.maximumNameLength) characters."
            return false
        }
        guard !participants.contains(where: {
            $0.id != editingParticipantID &&
                ScarecrowPhoneParticipantsStore.normalizedNameKey($0.name) ==
                ScarecrowPhoneParticipantsStore.normalizedNameKey(name)
        }) else {
            saveError = "That participant is already on this recording."
            return false
        }
        guard var changed = document else { saveError = Self.storageFailureMessage; return false }
        if let editingParticipantID,
           let index = changed.participants.firstIndex(where: { $0.id == editingParticipantID }) {
            changed.participants[index] = ScarecrowPhoneParticipant(id: editingParticipantID, name: name)
        } else if editingParticipantID != nil {
            saveError = Self.storageFailureMessage
            return false
        } else {
            guard changed.participants.count < Self.maximumParticipants else {
                saveError = "This recording already has the maximum number of participants."
                return false
            }
            changed.participants.append(ScarecrowPhoneParticipant(name: name))
        }
        guard persist(changed) else { return false }
        discardEditor()
        return true
    }

    public func requestRemoval(_ participant: ScarecrowPhoneParticipant) {
        guard participants.contains(where: { $0.id == participant.id }) else { return }
        removalParticipantID = participant.id
    }

    public func cancelRemoval() { removalParticipantID = nil }

    public func confirmRemoval() {
        guard let id = removalParticipantID else { return }
        removalParticipantID = nil
        removeParticipant(id: id)
    }

    public func removeParticipant(id: UUID) {
        guard var changed = document,
              changed.participants.contains(where: { $0.id == id }) else { return }
        changed.participants.removeAll { $0.id == id }
        for index in changed.assignmentSets.indices {
            changed.assignmentSets[index].participantByLineID =
                changed.assignmentSets[index].participantByLineID.filter { $0.value != id }
        }
        _ = persist(changed)
    }

    public func assign(_ participantID: UUID, to lineID: String) {
        guard canEdit else { saveError = Self.storageFailureMessage; return }
        guard canAssign(lineID: lineID) else {
            saveError = "This passage no longer has a verified audio range. Refresh the recording before assigning it."
            return
        }
        guard participants.contains(where: { $0.id == participantID }),
              let source = currentAssignmentSource, var changed = document else { return }
        var setIndex = changed.assignmentSets.firstIndex { $0.source == source }
        if setIndex == nil {
            changed.assignmentSets.append(.init(source: source))
            setIndex = changed.assignmentSets.indices.last
        }
        guard let setIndex else { return }
        changed.assignmentSets[setIndex].participantByLineID[lineID] = participantID
        _ = persist(changed)
    }

    public func clearAssignment(for lineID: String) {
        guard canEdit else { saveError = Self.storageFailureMessage; return }
        guard canAssign(lineID: lineID), let source = currentAssignmentSource,
              var changed = document,
              let index = changed.assignmentSets.firstIndex(where: { $0.source == source }) else {
            saveError = "This passage assignment changed before it could be cleared. Refresh the recording and try again."
            return
        }
        changed.assignmentSets[index].participantByLineID[lineID] = nil
        _ = persist(changed)
    }

    private var currentAssignmentSource: ScarecrowPhoneParticipantSource? {
        guard let digest = detail.eventsSHA256, ScarecrowPhoneParticipantsStore.isDigest(digest) else { return nil }
        return ScarecrowPhoneParticipantSource(
            eventsSHA256: digest,
            derivedEventsFileName: detail.derivedEventsFileName)
    }

    private func load(for detail: ScarecrowSavedRecordingDetail) {
        do {
            let newStore = try ScarecrowPhoneParticipantsStore(detail: detail)
            let loaded = try newStore.load() ?? ScarecrowPhoneParticipantsDocument(
                sessionID: detail.sessionID, audioSHA256: detail.audioSHA256)
            store = newStore
            document = loaded
            storageError = nil
            saveError = nil
            refreshSourceIndexes()
        } catch {
            store = nil
            document = nil
            storageError = Self.storageFailureMessage
            seekableLineIDs = []
            currentLineAssignments = [:]
        }
    }

    @discardableResult
    private func persist(_ updated: ScarecrowPhoneParticipantsDocument) -> Bool {
        guard let store else { saveError = Self.storageFailureMessage; return false }
        do {
            try store.save(updated)
            document = updated
            saveError = nil
            storageError = nil
            refreshSourceIndexes()
            return true
        } catch {
            saveError = Self.storageFailureMessage
            return false
        }
    }

    private func refreshSourceIndexes() {
        seekableLineIDs = detail.isIncomplete ? [] : Set(detail.lines.filter(\.canSeek).map(\.id))
        guard let source = currentAssignmentSource, let document,
              let current = document.assignmentSets.first(where: { $0.source == source }) else {
            currentLineAssignments = [:]
            return
        }
        currentLineAssignments = current.participantByLineID
    }

    private static let storageFailureMessage = "Could not save iPhone participant changes. Your text is kept; try again."
}
