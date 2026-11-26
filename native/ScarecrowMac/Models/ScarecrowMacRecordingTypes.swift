import AppKit
import AVFAudio
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

public struct ScarecrowMacRecordingRow: Identifiable, Equatable, Sendable {
    public enum Source: String, Sendable { case local = "Mac", phone = "iPhone", imported = "Imported" }

    public enum Location: String, Sendable {
        case mac = "Mac"
        case both = "Both"
    }

    public enum TransferBadge: String, Sendable {
        case received = "Received"
    }

    public enum Action: String, CaseIterable, Sendable {
        case rename
        case editDetails
        case shareAudio
        case trash
        case reprocess
        case recover
    }

    public enum ProcessingState: String, Sendable {
        case complete
        case active
        case processing
        case interrupted
        case interruptedRecording = "interrupted-recording"
        case interruptedRecordingManual = "interrupted-recording-manual"
        case awaitingDecision = "awaiting-decision"
    }

    public enum RecoveryDisposition: Equatable, Sendable {
        case none
        case nativeResume
        case legacyReprocess(markerDigest: String)
        case legacyUnavailable(reason: String)
        case audioImportResume(stageID: String, intentID: String, intentDigest: String)
        case audioImportUnavailable(reason: String)
        case phoneImportResume(directory: String, pairID: String, intentID: String, intentDigest: String)
        case phoneImportUnavailable(reason: String)
        case unavailable(reason: String)
        /// A dead capture that never wrote audio: nothing to process, only Move to Trash.
        case noRecoverableAudio(reason: String)

        public var isNoRecoverableAudio: Bool {
            if case .noRecoverableAudio = self { return true }
            return false
        }
    }

    public struct Artifact: Identifiable, Equatable, Sendable {
        public enum Kind: String, CaseIterable, Sendable {
            case transcript, summary, html, pdf

            var filename: String {
                switch self {
                case .transcript: return "transcript.jsonl"
                case .summary: return "summary.md"
                case .html: return "summary.html"
                case .pdf: return "summary.pdf"
                }
            }
        }
        public var id: Kind { kind }
        public let kind: Kind
        public let url: URL
    }

    public let id: String
    public let canonicalDirectoryName: String
    public let displayTitle: String?
    public let details: String?
    public let recordedAt: Date
    public let source: Source
    public let importedSourceFormat: String?
    public let importedSourceSHA256: String?
    public let importedSourceBytes: Int64?
    public let byteCount: Int64?
    public let location: Location
    public let transferBadge: TransferBadge?
    public let phoneImportReceiptSHA256: String?
    public let enabledActions: Set<Action>
    public internal(set) var audioInventory: ScarecrowMacRecordingAudioInventory
    public let audioURL: URL
    public let artifacts: [Artifact]
    public let processingPhase: String?
    public let processingState: ProcessingState
    public let recoveryDisposition: RecoveryDisposition

    public var name: String { displayTitle ?? canonicalDirectoryName }
    public var importedSourceDescription: String? {
        guard source == .imported,
              let format = importedSourceFormat,
              let digest = importedSourceSHA256,
              let bytes = importedSourceBytes else { return nil }
        let size = ByteCountFormatter.string(fromByteCount: bytes, countStyle: .file)
        return "Source: \(format.uppercased()) · SHA-256 \(digest.prefix(12))… · \(size) · checked on this Mac"
    }

    /// A dead native capture, cut off mid-recording, that still has audio and was never
    /// recovered. The catalog grants `.trash` to exactly this shape, and Move to Trash
    /// sends the backend an explicit `interrupted_unrecovered` signal for it.
    public var isInterruptedUnrecoveredCapture: Bool {
        enabledActions.contains(.trash) && processingPhase == nil
            && recoveryDisposition == .nativeResume
            && [.interruptedRecording, .interruptedRecordingManual].contains(processingState)
    }

    /// An imported iPhone recording whose interrupted processing is safe to move.
    public var isTrashableInterruptedPhoneImport: Bool {
        guard source == .phone, processingState == .interrupted,
              phoneImportReceiptSHA256 != nil, enabledActions.contains(.trash) else { return false }
        switch recoveryDisposition {
        case .phoneImportResume, .phoneImportUnavailable: return true
        case .none, .legacyReprocess, .legacyUnavailable, .audioImportResume,
             .audioImportUnavailable, .unavailable, .noRecoverableAudio, .nativeResume: return false
        }
    }

    /// Legacy recordings awaiting review, and native captures cut off mid-recording.
    public var needsRecovery: Bool {
        switch recoveryDisposition {
        case .legacyReprocess, .legacyUnavailable, .noRecoverableAudio, .audioImportResume, .phoneImportResume: true
        case .nativeResume: [.interruptedRecording, .interruptedRecordingManual].contains(processingState)
        case .none, .audioImportUnavailable, .phoneImportUnavailable, .unavailable: false
        }
    }

    public init(
        id: String,
        canonicalDirectoryName: String,
        displayTitle: String? = nil,
        details: String? = nil,
        recordedAt: Date,
        source: Source,
        importedSourceFormat: String? = nil,
        importedSourceSHA256: String? = nil,
        importedSourceBytes: Int64? = nil,
        byteCount: Int64?,
        location: Location,
        transferBadge: TransferBadge?,
        phoneImportReceiptSHA256: String? = nil,
        enabledActions: Set<Action>,
        audioURL: URL,
        audioInventory: ScarecrowMacRecordingAudioInventory = .init(),
        artifacts: [Artifact] = [],
        processingState: ProcessingState = .complete,
        processingPhase: String? = nil,
        recoveryDisposition: RecoveryDisposition = .none
    ) {
        self.id = id
        self.canonicalDirectoryName = canonicalDirectoryName
        self.displayTitle = displayTitle
        self.details = details
        self.recordedAt = recordedAt
        self.source = source
        self.importedSourceFormat = importedSourceFormat
        self.importedSourceSHA256 = importedSourceSHA256
        self.importedSourceBytes = importedSourceBytes
        self.byteCount = byteCount
        self.location = location
        self.transferBadge = transferBadge
        self.phoneImportReceiptSHA256 = phoneImportReceiptSHA256
        self.enabledActions = enabledActions
        self.audioURL = audioURL
        self.audioInventory = audioInventory
        self.artifacts = artifacts
        self.processingState = processingState
        self.processingPhase = processingPhase
        self.recoveryDisposition = recoveryDisposition
    }
}

extension ScarecrowLegacyRecoveryNotice {
    /// The Capture banner for every catalog row that needs recovery, or nil.
    public static func catalogNotice(for rows: [ScarecrowMacRecordingRow]) -> ScarecrowLegacyRecoveryNotice? {
        let remaining = rows.filter(\.needsRecovery)
        guard !remaining.isEmpty else { return nil }
        let empty = remaining.filter(\.recoveryDisposition.isNoRecoverableAudio)
        let imports = remaining.filter {
            if case .audioImportResume = $0.recoveryDisposition { return true }
            if case .phoneImportResume = $0.recoveryDisposition { return true }
            return false
        }
        let legacy = remaining.filter {
            $0.recoveryDisposition != .nativeResume && !$0.recoveryDisposition.isNoRecoverableAudio
                && !isAudioImportResume($0.recoveryDisposition)
        }
        var sentences: [String] = []
        let interrupted = remaining.count - legacy.count - empty.count - imports.count
        if interrupted > 0 {
            sentences.append(interrupted == 1
                ? "1 recording was interrupted before it finished. Open Recordings and choose Recover to process it."
                : "\(interrupted) recordings were interrupted before they finished. Open Recordings and choose Recover to process them.")
        }
        if !empty.isEmpty {
            sentences.append(empty.count == 1
                ? "1 interrupted recording has no audio to recover. Open Recordings to move it to Trash."
                : "\(empty.count) interrupted recordings have no audio to recover. Open Recordings to move them to Trash.")
        }
        if !imports.isEmpty {
            sentences.append(imports.count == 1
                ? "1 imported recording is paused and can resume from its saved checkpoint."
                : "\(imports.count) imported recordings are paused and can resume from their saved checkpoints.")
        }
        if !legacy.isEmpty {
            let count = legacy.count
            let noun = count == 1 ? "recording" : "recordings"
            sentences.append("\(count) interrupted legacy \(noun) \(count == 1 ? "needs" : "need") review. Open Recordings to review available recovery options.")
            if legacy.contains(where: { if case .legacyUnavailable = $0.recoveryDisposition { return true }; return false }) {
                sentences.append("Some require manual review because their evidence is incomplete or protected.")
            }
            if legacy.contains(where: { $0.processingState == .awaitingDecision }) {
                sentences.append("Reprocessing an earlier decision starts a new decision flow.")
            }
        }
        return .init(count: remaining.count, message: sentences.joined(separator: " "))
    }

    private static func isAudioImportResume(
        _ disposition: ScarecrowMacRecordingRow.RecoveryDisposition
    ) -> Bool {
        if case .audioImportResume = disposition { return true }
        if case .phoneImportResume = disposition { return true }
        return false
    }
}

public struct ScarecrowMacArtifactDocument: Equatable, Sendable {
    public let kind: ScarecrowMacRecordingRow.Artifact.Kind
    public let title: String
    public let text: String
}

public enum ScarecrowSummaryMarkdownBlock: Equatable, Sendable {
    case heading(level: Int, text: String)
    case paragraph(String)
    case unorderedList([String])
    case orderedList([String])
    case code(language: String?, text: String)
    case plain(String)
}

public enum ScarecrowSummaryMarkdown {
    private static let codeFence = "\u{60}\u{60}\u{60}"

    private enum ParseError: Error {
        case unclosedCodeFence
    }

    public static func blocks(from markdown: String) -> [ScarecrowSummaryMarkdownBlock] {
        do {
            return try parse(markdown)
        } catch {
            return [.plain(markdown)]
        }
    }

    public static func inlineAttributedString(_ markdown: String) -> AttributedString? {
        try? AttributedString(markdown: markdown)
    }

    private static func parse(_ markdown: String) throws -> [ScarecrowSummaryMarkdownBlock] {
        let lines = markdown.components(separatedBy: .newlines)
        var blocks: [ScarecrowSummaryMarkdownBlock] = []
        var index = 0
        while index < lines.count {
            let line = lines[index]
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            if trimmed.isEmpty {
                index += 1
                continue
            }
            if trimmed.hasPrefix(codeFence) {
                let languageText = String(trimmed.dropFirst(codeFence.count))
                    .trimmingCharacters(in: .whitespaces)
                var codeLines: [String] = []
                index += 1
                while index < lines.count,
                      !lines[index].trimmingCharacters(in: .whitespaces)
                        .hasPrefix(codeFence) {
                    codeLines.append(lines[index])
                    index += 1
                }
                guard index < lines.count else { throw ParseError.unclosedCodeFence }
                blocks.append(.code(
                    language: languageText.isEmpty ? nil : languageText,
                    text: codeLines.joined(separator: "\n")))
                index += 1
                continue
            }
            if let heading = heading(from: line) {
                blocks.append(.heading(level: heading.level, text: heading.text))
                index += 1
                continue
            }
            if unorderedItem(from: line) != nil {
                var items: [String] = []
                while index < lines.count, let item = unorderedItem(from: lines[index]) {
                    items.append(item)
                    index += 1
                }
                blocks.append(.unorderedList(items))
                continue
            }
            if orderedItem(from: line) != nil {
                var items: [String] = []
                while index < lines.count, let item = orderedItem(from: lines[index]) {
                    items.append(item)
                    index += 1
                }
                blocks.append(.orderedList(items))
                continue
            }
            var paragraphLines: [String] = []
            while index < lines.count, !startsBlock(lines[index]) {
                paragraphLines.append(lines[index].trimmingCharacters(in: .whitespaces))
                index += 1
            }
            blocks.append(.paragraph(paragraphLines.joined(separator: " ")))
        }
        return blocks
    }

    private static func startsBlock(_ line: String) -> Bool {
        let trimmed = line.trimmingCharacters(in: .whitespaces)
        return trimmed.isEmpty
            || trimmed.hasPrefix(codeFence)
            || heading(from: line) != nil
            || unorderedItem(from: line) != nil
            || orderedItem(from: line) != nil
    }

    private static func heading(from line: String) -> (level: Int, text: String)? {
        let trimmed = line.trimmingCharacters(in: .whitespaces)
        let hashes = trimmed.prefix { $0 == "#" }
        guard (1...6).contains(hashes.count) else { return nil }
        let remainder = trimmed.dropFirst(hashes.count)
        guard remainder.first == " " else { return nil }
        return (
            hashes.count,
            String(remainder.dropFirst()).trimmingCharacters(in: .whitespaces))
    }

    private static func unorderedItem(from line: String) -> String? {
        let trimmed = line.trimmingCharacters(in: .whitespaces)
        guard let prefix = ["- ", "* ", "+ "].first(where: trimmed.hasPrefix) else {
            return nil
        }
        return String(trimmed.dropFirst(prefix.count))
    }

    private static func orderedItem(from line: String) -> String? {
        let trimmed = line.trimmingCharacters(in: .whitespaces)
        let digits = trimmed.prefix { $0.isNumber }
        guard !digits.isEmpty else { return nil }
        let remainder = trimmed.dropFirst(digits.count)
        if remainder.hasPrefix(". ") || remainder.hasPrefix(") ") {
            return String(remainder.dropFirst(2))
        }
        return nil
    }
}

public enum ScarecrowMacArtifactLoadError: Error, Equatable, LocalizedError {
    case unsupported
    case outsideLibrary
    case invalidFile
    case tooLarge(maximumBytes: Int)
    case unreadable
    case malformedTranscript(line: Int)

    public var errorDescription: String? {
        switch self {
        case .unsupported: "This artifact opens in its default app."
        case .outsideLibrary: "The artifact is outside the Scarecrow recordings library."
        case .invalidFile: "The canonical artifact is no longer available."
        case .tooLarge(let maximumBytes):
            "The artifact exceeds the \(ByteCountFormatter.string(fromByteCount: Int64(maximumBytes), countStyle: .file)) viewer limit."
        case .unreadable: "The artifact could not be read as UTF-8 text."
        case .malformedTranscript(let line): "Transcript line \(line) is not valid JSONL."
        }
    }
}
