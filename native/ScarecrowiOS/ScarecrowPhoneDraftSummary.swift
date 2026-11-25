import Foundation
import FoundationModels
import ScarecrowShared
import UIKit

/// A generated draft stores source identities and transcript entry IDs only.
public struct ScarecrowPhoneDraftSummaryRecord: Codable, Equatable, Sendable {
    public let sessionID: String
    public let audioSHA256: String
    public let eventsSHA256: String
    public let derivedEventsFileName: String?
    public let entryIDs: [String]
    public let generatedAt: Date

    public init(
        sessionID: String,
        audioSHA256: String,
        eventsSHA256: String,
        derivedEventsFileName: String?,
        entryIDs: [String],
        generatedAt: Date = Date()
    ) {
        self.sessionID = sessionID
        self.audioSHA256 = audioSHA256
        self.eventsSHA256 = eventsSHA256
        self.derivedEventsFileName = derivedEventsFileName
        self.entryIDs = entryIDs
        self.generatedAt = generatedAt
    }

    public func matches(_ detail: ScarecrowSavedRecordingDetail) -> Bool {
        guard !detail.isIncomplete,
              let eventsSHA256 = detail.eventsSHA256,
              Set(detail.lines.map(\.id)).count == detail.lines.count else { return false }
        let linesByID = Dictionary(uniqueKeysWithValues: detail.lines.map { ($0.id, $0) })
        return sessionID == detail.sessionID &&
            audioSHA256 == detail.audioSHA256 &&
            self.eventsSHA256 == eventsSHA256 &&
            derivedEventsFileName == detail.derivedEventsFileName &&
            !entryIDs.isEmpty &&
            Set(entryIDs).count == entryIDs.count &&
            entryIDs.allSatisfy { linesByID[$0]?.canSeek == true }
    }

    public func excerpts(in detail: ScarecrowSavedRecordingDetail) -> [ScarecrowSavedTranscriptLine] {
        guard matches(detail) else { return [] }
        let linesByID = Dictionary(uniqueKeysWithValues: detail.lines.map { ($0.id, $0) })
        return entryIDs.compactMap { linesByID[$0] }
    }
}

@MainActor
public protocol ScarecrowPhoneDraftSummarySelecting {
    func availability() async -> ScarecrowDraftSummaryAvailability
    /// Returns one-based ordinals into the supplied chunk.
    func selectOrdinals(in lines: [String]) async throws -> [Int]
}

@Generable(description: "Transcript passage ordinals selected for a short local draft summary.")
public struct ScarecrowDraftExcerptSelection {
    @Guide(description: "One-based transcript passage numbers, in source order.")
    public var ordinals: [Int]
}

@available(iOS 26.0, *)
@MainActor
public struct ScarecrowFoundationModelsDraftSelector: ScarecrowPhoneDraftSummarySelecting {
    public init() {}

    public func availability() async -> ScarecrowDraftSummaryAvailability {
        switch SystemLanguageModel.default.availability {
        case .available:
            return .available
        case .unavailable(let reason):
            return .unavailable(Self.unavailableMessage(for: reason))
        }
    }

    static func unavailableMessage(for reason: SystemLanguageModel.Availability.UnavailableReason) -> String {
        switch reason {
        case .appleIntelligenceNotEnabled:
            return "Turn on Apple Intelligence to generate an on-device draft."
        case .deviceNotEligible:
            return "This iPhone does not support the on-device model."
        case .modelNotReady:
            return "The on-device model is still downloading or preparing."
        @unknown default:
            return "The on-device model is not available right now."
        }
    }

    public func selectOrdinals(in lines: [String]) async throws -> [Int] {
        let model = SystemLanguageModel.default
        let session = LanguageModelSession(
            model: model,
            instructions: "Select one to three substantial transcript passages that capture concrete decisions, insights, or next steps. Return only their one-based passage numbers in the order shown. Do not write a summary or add names."
        )
        let transcript = lines.enumerated().map { index, line in
            "\(index + 1). \(line)"
        }.joined(separator: "\n")
        let prompt = "Choose up to three representative passages from this transcript excerpt.\n\(transcript)"

        do {
            let response = try await session.respond(to: prompt, generating: ScarecrowDraftExcerptSelection.self)
            return response.content.ordinals
        } catch let cancellation as CancellationError {
            throw cancellation
        } catch {
            try Task.checkCancellation()
            if Self.isContextWindowError(error) {
                throw ScarecrowDraftSelectorError.contextWindowExceeded
            }
            throw ScarecrowPhoneDraftSummaryError.generationFailed
        }
    }

    private static func isContextWindowError(_ error: Error) -> Bool {
        if #available(iOS 27.0, *),
           let modelError = error as? LanguageModelError,
           case .contextSizeExceeded = modelError {
            return true
        }
        if let sessionError = error as? LanguageModelSession.GenerationError,
           case .exceededContextWindowSize = sessionError {
            return true
        }
        return false
    }
}

public enum ScarecrowDraftSelectorError: Error {
    case contextWindowExceeded
}

@MainActor
enum ScarecrowPhoneDraftSummaryEngine {
    private static let maximumLineCharacters = 1_600
    private static let maximumChunkCharacters = 2_500
    private static let maximumTranscriptCharacters = 250_000
    private static let maximumChunks = 160
    private static let maximumRequests = 320
    private static let maximumSelectionsPerChunk = 3
    private static let maximumExcerpts = 24

    static func isEligible(_ detail: ScarecrowSavedRecordingDetail) -> Bool {
        !detail.isIncomplete &&
            detail.eventsSHA256 != nil &&
            !detail.lines.isEmpty &&
            Set(detail.lines.map(\.id)).count == detail.lines.count &&
            detail.lines.allSatisfy(\.canSeek) &&
            detail.lines.allSatisfy { !$0.text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
    }

    static func ineligibilityMessage(for detail: ScarecrowSavedRecordingDetail) -> String {
        if detail.isIncomplete {
            return ScarecrowPhoneDraftSummaryError.incompleteRecording.localizedDescription
        }
        return ScarecrowPhoneDraftSummaryError.transcriptUnavailable.localizedDescription
    }

    static func generate(
        detail: ScarecrowSavedRecordingDetail,
        selector: any ScarecrowPhoneDraftSummarySelecting,
        onProgress: (ScarecrowDraftSummaryProgress) -> Void
    ) async throws -> ScarecrowPhoneDraftSummaryRecord {
        guard !detail.isIncomplete else { throw ScarecrowPhoneDraftSummaryError.incompleteRecording }
        guard let eventsSHA256 = detail.eventsSHA256,
              !detail.lines.isEmpty,
              Set(detail.lines.map(\.id)).count == detail.lines.count,
              detail.lines.allSatisfy(\.canSeek),
              detail.lines.allSatisfy({ !$0.text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }) else {
            throw ScarecrowPhoneDraftSummaryError.transcriptUnavailable
        }

        let totalCharacters = detail.lines.reduce(0) { $0 + $1.text.count }
        guard totalCharacters <= maximumTranscriptCharacters else {
            throw ScarecrowPhoneDraftSummaryError.transcriptTooLong
        }
        guard detail.lines.allSatisfy({ $0.text.count <= maximumLineCharacters }) else {
            throw ScarecrowPhoneDraftSummaryError.lineTooLong
        }

        var pending = try makeChunks(detail.lines)
        guard !pending.isEmpty, pending.count <= maximumChunks else {
            throw ScarecrowPhoneDraftSummaryError.transcriptTooLong
        }
        var candidates: [String] = []
        var completed = 0
        var requests = 0

        while !pending.isEmpty {
            try Task.checkCancellation()
            guard requests < maximumRequests else { throw ScarecrowPhoneDraftSummaryError.transcriptTooLong }
            requests += 1
            let chunk = pending.removeFirst()
            onProgress(.init(completedChunks: completed, totalChunks: completed + pending.count + 1))
            do {
                let ordinals = try await selector.selectOrdinals(in: chunk.map(\.text))
                try Task.checkCancellation()
                guard !ordinals.isEmpty else { throw ScarecrowPhoneDraftSummaryError.selectionEmpty }
                guard ordinals.count <= maximumSelectionsPerChunk,
                      Set(ordinals).count == ordinals.count,
                      ordinals.allSatisfy({ (1...chunk.count).contains($0) }) else {
                    throw ScarecrowPhoneDraftSummaryError.invalidSelection
                }
                candidates.append(contentsOf: ordinals.sorted().map { chunk[$0 - 1].id })
                completed += 1
                onProgress(.init(completedChunks: completed, totalChunks: completed + pending.count))
            } catch ScarecrowDraftSelectorError.contextWindowExceeded {
                guard chunk.count > 1 else { throw ScarecrowPhoneDraftSummaryError.lineTooLong }
                let midpoint = chunk.count / 2
                pending.insert(Array(chunk[midpoint...]), at: 0)
                pending.insert(Array(chunk[..<midpoint]), at: 0)
            }
        }

        try Task.checkCancellation()
        let ids = selectEvenly(candidates, maximumCount: maximumExcerpts)
        guard !ids.isEmpty else { throw ScarecrowPhoneDraftSummaryError.selectionEmpty }
        return ScarecrowPhoneDraftSummaryRecord(
            sessionID: detail.sessionID,
            audioSHA256: detail.audioSHA256,
            eventsSHA256: eventsSHA256,
            derivedEventsFileName: detail.derivedEventsFileName,
            entryIDs: ids)
    }

    private static func makeChunks(
        _ lines: [ScarecrowSavedTranscriptLine]
    ) throws -> [[ScarecrowSavedTranscriptLine]] {
        var chunks: [[ScarecrowSavedTranscriptLine]] = []
        var current: [ScarecrowSavedTranscriptLine] = []
        var characterCount = 0
        for line in lines {
            try Task.checkCancellation()
            guard line.text.count <= maximumLineCharacters else { throw ScarecrowPhoneDraftSummaryError.lineTooLong }
            if !current.isEmpty && characterCount + line.text.count > maximumChunkCharacters {
                chunks.append(current)
                current = []
                characterCount = 0
            }
            current.append(line)
            characterCount += line.text.count
        }
        if !current.isEmpty { chunks.append(current) }
        return chunks
    }

    private static func selectEvenly(_ candidateIDs: [String], maximumCount: Int) -> [String] {
        guard candidateIDs.count > maximumCount else { return candidateIDs }
        return (0..<maximumCount).map { index in
            candidateIDs[(index * candidateIDs.count) / maximumCount]
        }
    }
}

@MainActor
public final class ScarecrowPhoneDraftSummaryController: ObservableObject {
    @Published public private(set) var draft: ScarecrowPhoneDraftSummaryRecord?
    @Published public private(set) var isGenerating = false
    @Published public private(set) var progress: ScarecrowDraftSummaryProgress?
    @Published public private(set) var errorMessage: String?
    @Published public private(set) var unavailableMessage: String?

    private let selector: any ScarecrowPhoneDraftSummarySelecting
    private var currentDetail: ScarecrowSavedRecordingDetail?
    private var operation = 0
    private var generationTask: Task<Void, Never>?

    public init(selector: (any ScarecrowPhoneDraftSummarySelecting)? = nil) {
        if let selector {
            self.selector = selector
        } else {
            self.selector = ScarecrowFoundationModelsDraftSelector()
        }
    }

    public func load(detail: ScarecrowSavedRecordingDetail) {
        guard currentDetail != detail else { return }
        cancel()
        currentDetail = detail
        draft = nil
        errorMessage = nil
        unavailableMessage = nil
        guard ScarecrowPhoneDraftSummaryEngine.isEligible(detail) else { return }
        do {
            let stored = try ScarecrowPhoneDraftSummaryStore.load(audioURL: detail.audioURL)
            if stored?.matches(detail) == true { draft = stored }
        } catch {
            errorMessage = ScarecrowPhoneDraftSummaryError.storage("read").localizedDescription
        }
    }

    public func generate(
        detail: ScarecrowSavedRecordingDetail,
        isCaptureActive: Bool,
        shouldBlockGeneration: @escaping @MainActor () -> Bool
    ) {
        guard !isGenerating else { return }
        guard !isCaptureActive else {
            errorMessage = ScarecrowPhoneDraftSummaryError.captureActive.localizedDescription
            return
        }
        guard !shouldBlockGeneration() else { return }
        guard ScarecrowPhoneDraftSummaryEngine.isEligible(detail) else {
            errorMessage = ScarecrowPhoneDraftSummaryEngine.ineligibilityMessage(for: detail)
            return
        }
        load(detail: detail)

        operation += 1
        let request = operation
        generationTask?.cancel()
        isGenerating = true
        progress = .init(completedChunks: 0, totalChunks: 1)
        errorMessage = nil
        unavailableMessage = nil
        let selector = self.selector

        generationTask = Task { [weak self] in
            guard let self else { return }
            defer { self.finish(request) }
            let availability = await selector.availability()
            guard !Task.isCancelled, self.operation == request else { return }
            guard !shouldBlockGeneration() else { return }
            if case .unavailable(let message) = availability {
                self.unavailableMessage = message
                return
            }
            do {
                let result = try await ScarecrowPhoneDraftSummaryEngine.generate(
                    detail: detail,
                    selector: selector,
                    onProgress: { [weak self] value in
                        guard let self, self.operation == request else { return }
                        self.progress = value
                    })
                try Task.checkCancellation()
                guard self.operation == request,
                      self.currentDetail == detail,
                      !shouldBlockGeneration() else { return }
                try ScarecrowPhoneDraftSummaryStore.save(result, audioURL: detail.audioURL)
                self.draft = result
            } catch is CancellationError {
                return
            } catch let failure as ScarecrowPhoneDraftSummaryError {
                guard self.operation == request, !Task.isCancelled else { return }
                self.errorMessage = failure.localizedDescription
            } catch {
                guard self.operation == request, !Task.isCancelled else { return }
                self.errorMessage = ScarecrowPhoneDraftSummaryError.generationFailed.localizedDescription
            }
        }
    }

    public func cancel() {
        operation += 1
        generationTask?.cancel()
        generationTask = nil
        isGenerating = false
        progress = nil
    }

    public func close() {
        cancel()
        currentDetail = nil
        draft = nil
        errorMessage = nil
        unavailableMessage = nil
    }

    private func finish(_ request: Int) {
        guard operation == request else { return }
        generationTask = nil
        isGenerating = false
        progress = nil
    }
}

private enum ScarecrowPhoneDraftSummaryStore {
    private static let directoryName = "PhoneDraftSummary"
    private static let fileName = "draft.json"
    private static let maximumStoredBytes = 16_384
    private static let maximumStoredIDs = 24

    static func load(audioURL: URL) throws -> ScarecrowPhoneDraftSummaryRecord? {
        let url = storeURL(audioURL: audioURL)
        guard FileManager.default.fileExists(atPath: url.path) else { return nil }
        let values = try Data(contentsOf: url, options: .mappedIfSafe)
        guard values.count <= maximumStoredBytes else { throw ScarecrowPhoneDraftSummaryError.storage("size") }
        let record = try JSONDecoder().decode(ScarecrowPhoneDraftSummaryRecord.self, from: values)
        guard !record.entryIDs.isEmpty,
              record.entryIDs.count <= maximumStoredIDs,
              Set(record.entryIDs).count == record.entryIDs.count,
              record.entryIDs.allSatisfy({ !$0.isEmpty }) else {
            throw ScarecrowPhoneDraftSummaryError.storage("format")
        }
        return record
    }

    static func save(_ record: ScarecrowPhoneDraftSummaryRecord, audioURL: URL) throws {
        guard !record.entryIDs.isEmpty,
              record.entryIDs.count <= maximumStoredIDs,
              Set(record.entryIDs).count == record.entryIDs.count,
              record.entryIDs.allSatisfy({ !$0.isEmpty }) else {
            throw ScarecrowPhoneDraftSummaryError.invalidSelection
        }
        let directory = storeURL(audioURL: audioURL).deletingLastPathComponent()
        let target = storeURL(audioURL: audioURL)
        try ScarecrowPrivateFiles.createDirectory(at: directory)
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o700,
             .protectionKey: FileProtectionType.completeUntilFirstUserAuthentication],
            ofItemAtPath: directory.path)
        let directoryAttributes = try FileManager.default.attributesOfItem(atPath: directory.path)
        guard ((directoryAttributes[.posixPermissions] as? NSNumber)?.intValue ?? 0) & 0o777 == 0o700 else {
            throw ScarecrowPhoneDraftSummaryError.storage("directory protection")
        }
        var resourceValues = URLResourceValues()
        resourceValues.isExcludedFromBackup = true
        var protectedDirectory = directory
        try protectedDirectory.setResourceValues(resourceValues)
        let backupValues = try protectedDirectory.resourceValues(forKeys: [.isExcludedFromBackupKey])
        guard backupValues.isExcludedFromBackup == true else {
            throw ScarecrowPhoneDraftSummaryError.storage("backup protection")
        }
        let data = try JSONEncoder().encode(record)
        guard data.count <= maximumStoredBytes else { throw ScarecrowPhoneDraftSummaryError.storage("size") }

        if FileManager.default.fileExists(atPath: target.path) {
            _ = try load(audioURL: audioURL)
        }
        let temporary = directory.appendingPathComponent("draft-\(UUID().uuidString).tmp")
        guard ScarecrowPrivateFiles.createFile(at: temporary) else {
            throw ScarecrowPhoneDraftSummaryError.storage("temporary file")
        }
        defer { try? FileManager.default.removeItem(at: temporary) }
        try data.write(to: temporary)
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o600,
             .protectionKey: FileProtectionType.completeUntilFirstUserAuthentication],
            ofItemAtPath: temporary.path)
        let temporaryAttributes = try FileManager.default.attributesOfItem(atPath: temporary.path)
        guard ((temporaryAttributes[.posixPermissions] as? NSNumber)?.intValue ?? 0) & 0o777 == 0o600 else {
            throw ScarecrowPhoneDraftSummaryError.storage("file protection")
        }

        if FileManager.default.fileExists(atPath: target.path) {
            _ = try FileManager.default.replaceItemAt(target, withItemAt: temporary)
        } else {
            try FileManager.default.moveItem(at: temporary, to: target)
        }
    }

    private static func storeURL(audioURL: URL) -> URL {
        audioURL.deletingLastPathComponent()
            .appendingPathComponent(directoryName, isDirectory: true)
            .appendingPathComponent(fileName, isDirectory: false)
    }
}
