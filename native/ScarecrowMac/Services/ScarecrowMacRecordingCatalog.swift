import AppKit
import AVFAudio
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

/// Reads validated local lifecycle rows and durably indexed phone imports.
public struct ScarecrowMacRecordingCatalog: Sendable {
    struct ActiveMarker {
        let fields: [String: Any]
        let digest: String
    }

    private static let legacyProcessingPhases: Set<String> = [
        "compress", "diarize", "summarize", "review", "awaiting-decision",
    ]
    /// Native recovery evidence that lives in the state directory under either layout.
    private static let protectedRecoveryStateFiles: [ScarecrowSessionLayout.StateFile] = [
        .nativePipeline, .nativeProcessingControl, .nativeDecisions,
    ]
    /// Import evidence that is recording-root content under either layout.
    private static let protectedRecoveryRootFiles: Set<String> = [
        "phone_import.json", "iphone_events.jsonl",
    ]

    /// Attached files block moving an interrupted capture to the Trash, as the runtime does, but
    /// not recovering or reprocessing it. An unresolvable layout counts as holding some.
    private func holdsAttachments(_ directory: URL) -> Bool {
        guard let manifest = try? ScarecrowSessionLayout.url(.attachments, in: directory) else { return true }
        return pathExists(manifest) || pathExists(directory.appendingPathComponent("attachments"))
    }

    private struct ImportIndexEntry: Decodable {
        let audioSHA256: String
        let audioBytes: Int64
        let directory: String
        let eventsSHA256: String?
        let eventsBytes: Int64?
        let manifestDigest: String

        private enum CodingKeys: String, CodingKey {
            case audioSHA256 = "audio_sha256"
            case audioBytes = "audio_bytes"
            case directory
            case eventsSHA256 = "events_sha256"
            case eventsBytes = "events_bytes"
            case manifestDigest = "manifest_digest"
        }

        private enum LegacyCodingKeys: String, CodingKey {
            case audioSHA256
            case audioBytes
            case directory
            case eventsSHA256
            case eventsBytes
            case manifestDigest
        }

        init(from decoder: Decoder) throws {
            if let canonical = try? decoder.container(keyedBy: CodingKeys.self),
               let audioSHA256 = try? canonical.decode(String.self, forKey: .audioSHA256),
               let audioBytes = try? canonical.decode(Int64.self, forKey: .audioBytes),
               let directory = try? canonical.decode(String.self, forKey: .directory),
               let manifestDigest = try? canonical.decode(String.self, forKey: .manifestDigest) {
                self.audioSHA256 = audioSHA256
                self.audioBytes = audioBytes
                self.directory = directory
                self.eventsSHA256 = try canonical.decodeIfPresent(String.self, forKey: .eventsSHA256)
                self.eventsBytes = try canonical.decodeIfPresent(Int64.self, forKey: .eventsBytes)
                self.manifestDigest = manifestDigest
                return
            }

            let legacy = try decoder.container(keyedBy: LegacyCodingKeys.self)
            audioSHA256 = try legacy.decode(String.self, forKey: .audioSHA256)
            audioBytes = try legacy.decode(Int64.self, forKey: .audioBytes)
            directory = try legacy.decode(String.self, forKey: .directory)
            eventsSHA256 = try legacy.decodeIfPresent(String.self, forKey: .eventsSHA256)
            eventsBytes = try legacy.decodeIfPresent(Int64.self, forKey: .eventsBytes)
            manifestDigest = try legacy.decode(String.self, forKey: .manifestDigest)
        }
    }
    private struct IndexedPhoneRecording {
        let sessionID: String
        let entry: ImportIndexEntry
    }

    private let recordingsDirectory: URL

    public init(recordingsDirectory: URL) {
        self.recordingsDirectory = recordingsDirectory
    }

    public func load() throws -> [ScarecrowMacRecordingRow] {
        guard isDirectory(recordingsDirectory) else { return [] }
        let metadata = try ScarecrowMacRecordingMetadataStore(recordingsDirectory: recordingsDirectory).load()
        let indexedPhoneDirectories = try phoneDirectories()
        let candidates = try FileManager.default.contentsOfDirectory(
            at: recordingsDirectory,
            includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        )
        return candidates.compactMap { directory in
            guard !directory.lastPathComponent.hasPrefix("."), isDirectory(directory),
                  let lease = try? ScarecrowRecordingArchiveOperations.beginRead(
                    root: recordingsDirectory, recordingID: directory.lastPathComponent) else { return nil }
            defer { lease.close() }
            if let indexed = indexedPhoneDirectories[directory.lastPathComponent] {
                return phoneRow(directory, indexed: indexed, metadata: metadata[indexed.sessionID])
            }
            if directory.lastPathComponent.contains("_audioimport_") {
                return audioImportRow(directory, metadata: metadata[directory.lastPathComponent])
            }
            return localRow(directory, metadata: metadata[directory.lastPathComponent])
        }.sorted { left, right in
            if left.recordedAt != right.recordedAt { return left.recordedAt > right.recordedAt }
            return left.name < right.name
        }
    }

    public func canonicalArtifacts(in sessionDirectory: URL) -> [ScarecrowMacRecordingRow.Artifact] {
        let resolvedRoot = recordingsDirectory.resolvingSymlinksInPath().standardizedFileURL
        let rootPrefix = resolvedRoot.path + "/"
        let session = sessionDirectory.resolvingSymlinksInPath().standardizedFileURL
        guard session.path.hasPrefix(rootPrefix) else { return [] }
        return ScarecrowMacRecordingRow.Artifact.Kind.allCases.compactMap { kind in
            let resolved: URL
            if kind == .html || kind == .pdf {
                guard let legacy = try? ScarecrowSessionLayout.legacyOutputURL(
                    named: kind.filename, in: session) else { return nil }
                resolved = legacy.resolvingSymlinksInPath().standardizedFileURL
                // A tucked entry must stay inside this recording: a link out of
                // legacy_outputs must not surface another recording's report.
                guard resolved.path.hasPrefix(session.path + "/") else { return nil }
            } else {
                resolved = session.appendingPathComponent(kind.filename) // layout-ok: transcript and summary artifact kinds are recording-root content
                    .resolvingSymlinksInPath().standardizedFileURL
            }
            guard resolved.path.hasPrefix(rootPrefix), isRegularFile(resolved) else { return nil }
            return .init(kind: kind, url: resolved)
        }
    }

    private func phoneDirectories() throws -> [String: IndexedPhoneRecording] {
        let indexURL = recordingsDirectory.appendingPathComponent(".native-import-index.json")
        guard isRegularFile(indexURL) else { return [:] }
        let data = try Data(contentsOf: indexURL, options: .mappedIfSafe)
        guard data.count <= 4 * 1_024 * 1_024 else { return [:] }
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw ScarecrowCloudError.invalidRecord("native import index root is not an object")
        }
        let decoder = JSONDecoder()
        return object.reduce(into: [:]) { result, item in
            let (sessionID, value) = item
            guard let entryData = try? JSONSerialization.data(withJSONObject: value),
                  let entry = try? decoder.decode(ImportIndexEntry.self, from: entryData) else {
                ScarecrowLog.shared.warning(
                    ScarecrowLogCategory.importer,
                    "Skipping unreadable catalog index entry for \(sessionID)")
                return
            }
            guard entry.directory == URL(fileURLWithPath: entry.directory).lastPathComponent,
                  !entry.directory.hasPrefix(".") else { return }
            result[entry.directory] = .init(sessionID: sessionID, entry: entry)
        }
    }

    private func phoneRow(
        _ directory: URL,
        indexed: IndexedPhoneRecording,
        metadata: ScarecrowMacRecordingMetadata?
    ) -> ScarecrowMacRecordingRow? {
        let receiptURL = directory.appendingPathComponent("phone_import.json")
        let audioURL = directory.appendingPathComponent("audio.wav")
        let iphoneEventsURL = directory.appendingPathComponent("iphone_events.jsonl")
        guard isRegularFile(receiptURL), isRegularFile(audioURL),
              isRegularFile(iphoneEventsURL),
              let data = try? Data(contentsOf: receiptURL, options: .mappedIfSafe),
              data.count <= 256 * 1_024,
              let receipt = try? PhoneImportReceipt.decodeCanonical(data),
              receipt.status == "imported",
              receipt.sessionID == indexed.sessionID,
              receipt.manifestDigest == indexed.entry.manifestDigest,
              receipt.audioSHA256 == indexed.entry.audioSHA256,
              receipt.audioByteCount == indexed.entry.audioBytes,
              receipt.eventsSHA256 == indexed.entry.eventsSHA256,
              receipt.eventsByteCount == indexed.entry.eventsBytes,
              regularFileByteCount(audioURL) == receipt.audioByteCount,
              fileSHA256(audioURL) == receipt.audioSHA256 else { return nil }
        let canonicalEventsAreValid: Bool
        if let expectedBytes = receipt.eventsByteCount,
           let expectedDigest = receipt.eventsSHA256 {
            canonicalEventsAreValid = regularFileByteCount(iphoneEventsURL) == expectedBytes
                && fileSHA256(iphoneEventsURL) == expectedDigest
        } else {
            canonicalEventsAreValid = regularFileByteCount(iphoneEventsURL) == 0
        }
        guard canonicalEventsAreValid else { return nil }
        let byteCount = safeDirectoryByteCount(directory)
        // A mid-migration import stays listed but offers no action, like a local one.
        let midMigration = (try? ScarecrowSessionLayout.stateDirectory(for: directory)) == nil
        let resolved = ScarecrowMacRecordingResolver.resolve(
            hasValidatedMacAsset: true,
            hasVerifiedIPhoneAsset: false,
            isComplete: true,
            isQuarantined: false,
            transferBadge: .received)
        let processing = phoneProcessingPresentation(
            directory: directory,
            sessionID: indexed.sessionID,
            midMigration: midMigration)
        let actions: Set<ScarecrowMacRecordingRow.Action>
        if midMigration {
            actions = []
        } else if case .phoneImportResume = processing.disposition, processing.state == .interrupted {
            actions = processing.canTrashInterruptedImport ? [.recover, .trash] : [.recover]
        } else if processing.canTrashInterruptedImport {
            actions = [.trash]
        } else if processing.state == .complete {
            actions = resolved.enabledActions
        } else {
            actions = resolved.enabledActions.subtracting([.shareAudio, .trash])
        }
        return .init(
            id: indexed.sessionID,
            canonicalDirectoryName: directory.lastPathComponent,
            displayTitle: metadata?.displayTitle,
            details: metadata?.details,
            recordedAt: receipt.importedAt,
            source: .phone,
            byteCount: byteCount,
            location: resolved.location,
            transferBadge: resolved.transferBadge,
            phoneImportReceiptSHA256: SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined(),
            enabledActions: actions,
            audioURL: audioURL,
            audioInventory: ScarecrowMacRecordingAudioInventory.scan(session: directory, libraryRoot: recordingsDirectory),
            artifacts: canonicalArtifacts(in: directory),
            processingState: processing.state,
            processingPhase: processing.phase,
            recoveryDisposition: processing.disposition
        )
    }

    /// Imported audio addresses never fall through to the native Mac row.
    /// A missing or invalid receipt stays visible but has no recovery or share action.
    private func audioImportRow(
        _ directory: URL,
        metadata: ScarecrowMacRecordingMetadata?
    ) -> ScarecrowMacRecordingRow? {
        let name = directory.lastPathComponent
        let recordedAt = timestamp(from: name)
            ?? (try? directory.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate)
            ?? .distantPast
        let receipt = ScarecrowMacAudioImportReceipt.loadAndVerify(session: directory)
        let activeURL = directory.appendingPathComponent(".active")
        let active = pathExists(activeURL)
        let marker = active && isRegularFile(activeURL) ? activeMarker(at: activeURL) : nil
        let phase = marker?.fields["phase"] as? String
        var state: ScarecrowMacRecordingRow.ProcessingState = .complete
        var disposition: ScarecrowMacRecordingRow.RecoveryDisposition = .none
        var actions: Set<ScarecrowMacRecordingRow.Action> = []

        if !Self.isAudioImportAddress(name) || receipt == nil {
            state = .interruptedRecordingManual
            disposition = .audioImportUnavailable(
                reason: "The imported-audio receipt or its files failed verification. Keep this recording unchanged.")
        } else if active {
            guard let receipt, let marker,
                  marker.fields["owner"] as? String == "local-capture",
                  marker.fields["origin"] as? String == "audio-file-import",
                  marker.fields["intent_id"] as? String == receipt.intentID,
                  marker.fields["intent_digest"] as? String == receipt.intentDigest,
                  let pid = recordingWireInteger(marker.fields["pid"]), pid > 0,
                  let markerPhase = marker.fields["phase"] as? String,
                  !markerPhase.isEmpty else {
                state = .interruptedRecordingManual
                disposition = .audioImportUnavailable(
                    reason: "The imported-audio recovery marker is invalid. Keep this recording unchanged.")
                return makeAudioImportRow(
                    directory, metadata: metadata, recordedAt: recordedAt,
                    receipt: receipt, state: state, phase: phase, disposition: disposition, actions: [])
            }
            if recordingWireBoolean(marker.fields["import_held"]) == true {
                state = .interrupted
                disposition = .audioImportResume(
                    stageID: receipt.stageID, intentID: receipt.intentID, intentDigest: receipt.intentDigest)
                actions = [.recover]
            } else if markerOwnerIsLive(marker.fields, markerURL: activeURL) {
                state = .processing
                disposition = .audioImportUnavailable(reason: "Imported audio is still processing.")
            } else {
                state = .interrupted
                disposition = .audioImportResume(
                    stageID: receipt.stageID, intentID: receipt.intentID, intentDigest: receipt.intentDigest)
                actions = [.recover]
            }
        } else if let receipt {
            let completionURL = directory.appendingPathComponent("audio_import_complete.json")
            if pathExists(completionURL) {
                if receipt.completionMarkerMatches(session: directory) {
                    let resolved = ScarecrowMacRecordingResolver.resolve(
                        hasValidatedMacAsset: true,
                        hasVerifiedIPhoneAsset: false,
                        isComplete: true,
                        isQuarantined: false,
                        transferBadge: nil)
                    actions = resolved.enabledActions.intersection([.rename, .editDetails, .shareAudio, .trash])
                } else {
                    state = .interruptedRecordingManual
                    disposition = .audioImportUnavailable(
                        reason: "The imported-audio completion receipt failed verification. Keep this recording unchanged.")
                }
            } else {
                state = .interrupted
                disposition = .audioImportResume(
                    stageID: receipt.stageID, intentID: receipt.intentID, intentDigest: receipt.intentDigest)
                actions = [.recover]
            }
        } else {
            state = .interruptedRecordingManual
            disposition = .audioImportUnavailable(
                reason: "The imported-audio receipt failed verification. Keep this recording unchanged.")
        }
        return makeAudioImportRow(
            directory, metadata: metadata, recordedAt: recordedAt,
            receipt: receipt, state: state, phase: phase, disposition: disposition, actions: actions)
    }

    private func makeAudioImportRow(
        _ directory: URL,
        metadata: ScarecrowMacRecordingMetadata?,
        recordedAt: Date,
        receipt: ScarecrowMacAudioImportReceipt?,
        state: ScarecrowMacRecordingRow.ProcessingState,
        phase: String?,
        disposition: ScarecrowMacRecordingRow.RecoveryDisposition,
        actions: Set<ScarecrowMacRecordingRow.Action>
    ) -> ScarecrowMacRecordingRow {
        let resolved = ScarecrowMacRecordingResolver.resolve(
            hasValidatedMacAsset: receipt != nil,
            hasVerifiedIPhoneAsset: false,
            isComplete: state == .complete,
            isQuarantined: false,
            transferBadge: nil)
        return .init(
            id: directory.lastPathComponent,
            canonicalDirectoryName: directory.lastPathComponent,
            displayTitle: metadata?.displayTitle,
            details: metadata?.details,
            recordedAt: recordedAt,
            source: .imported,
            importedSourceFormat: receipt?.source.format,
            importedSourceSHA256: receipt?.source.sha256,
            importedSourceBytes: receipt.map { Int64($0.source.bytes) },
            byteCount: safeDirectoryByteCount(directory),
            location: resolved.location,
            transferBadge: nil,
            enabledActions: actions,
            audioURL: directory.appendingPathComponent("audio_sys.wav"),
            audioInventory: ScarecrowMacRecordingAudioInventory.scan(
                session: directory,
                libraryRoot: recordingsDirectory,
                durationReader: ScarecrowMacRecordingAudioInventory.audioDuration,
                frameReader: ScarecrowRecordingMixedAlignment.audioFrames,
                verifiedAudioImportReceipt: receipt),
            artifacts: canonicalArtifacts(in: directory),
            processingState: state,
            processingPhase: phase,
            recoveryDisposition: disposition)
    }

    private static func isAudioImportAddress(_ value: String) -> Bool {
        value.range(
            of: #"^[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}_audioimport_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"#,
            options: .regularExpression) != nil
    }

    private func localRow(
        _ directory: URL,
        metadata: ScarecrowMacRecordingMetadata?
    ) -> ScarecrowMacRecordingRow? {
        let name = directory.lastPathComponent
        guard !name.hasSuffix("_phone") else { return nil }
        // Readers stay permissive: a folder without a timestamp prefix is still a
        // recording, dated by when the directory was created.
        let recordedAt = timestamp(from: name) ?? directoryDate(directory)
        let activeURL = directory.appendingPathComponent(".active")
        let active = pathExists(activeURL)
        guard active || isRegularFile(directory.appendingPathComponent("transcript.jsonl")) else { return nil }
        let marker = active && isRegularFile(activeURL) ? activeMarker(at: activeURL) : nil
        // This mirrors the Python session liveness protection: a process that
        // still owns the marker is never exposed or mutated by the catalog.
        let liveOwner = active && markerOwnerIsLive(marker?.fields, markerURL: activeURL)
        let entries: (root: [String], state: [String])
        do {
            entries = try ScarecrowSessionLayout.entryNames(in: directory)
        } catch ScarecrowSessionLayout.LayoutError.inTransition {
            // A mid-migration recording stays listed, but never as a normal
            // complete or empty one, and the catalog never offers an action.
            return transitionRow(directory, libraryRoot: recordingsDirectory,
                                metadata: metadata, recordedAt: recordedAt)
        } catch {
            return nil
        }
        // Root dot files stay out of the row, as they always have; the state
        // directory is read whole because its staging names start with a dot.
        let files = entries.root.filter { !$0.hasPrefix(".") }.map { directory.appendingPathComponent($0) }
        let audioURL = files.sorted(by: { $0.lastPathComponent < $1.lastPathComponent }).first(where: { file in
            let filename = file.lastPathComponent.lowercased()
            return isRegularFile(file)
                && filename.hasPrefix("audio")
                && (filename.hasSuffix(".wav") || filename.hasSuffix(".flac")
                    || (liveOwner && (filename.hasSuffix(".incomplete") || filename.hasSuffix(".partial"))))
                && (liveOwner || (!filename.hasSuffix(".incomplete") && !filename.hasSuffix(".partial")))
        }) ?? files.sorted(by: { $0.lastPathComponent < $1.lastPathComponent }).first(where: {
            let filename = $0.lastPathComponent.lowercased()
            return isRegularFile($0) && filename.hasPrefix("audio")
                && [".wav", ".flac", ".incomplete", ".partial", ".tmp"].contains {
                    filename.hasSuffix($0)
                }
        })
        if !active && audioURL == nil { return nil }
        let hasUnsafeAudio = files.contains { file in
            let name = file.lastPathComponent.lowercased()
            return name.hasPrefix("audio")
                && [".incomplete", ".partial", ".tmp"].contains { name.hasSuffix($0) }
        }
        let processingState: ScarecrowMacRecordingRow.ProcessingState
        let recoveryDisposition: ScarecrowMacRecordingRow.RecoveryDisposition
        // A dead, phaseless local capture that still has audio may move to Trash
        // (recoverable) without being recovered; the backend re-proves every fact.
        var interruptedCaptureMayTrash = false
        let markerOwner = marker?.fields["owner"] as? String
        let markerOwnerSupportsLegacyReprocess = marker.map {
            !$0.fields.keys.contains("owner") || $0.fields["owner"] is NSNull
        } ?? false
        let markerOwnerIsLegacyReview =
            markerOwner != "local-capture" && markerOwner != "native-import-supervisor"
        let markerPhase = marker?.fields["phase"] as? String
        // State files follow the layout; an unresolvable layout counts as
        // protected, the same fail-closed answer an unreadable folder gets.
        let protectedEvidence = Self.protectedRecoveryRootFiles.contains {
            pathExists(directory.appendingPathComponent($0))
        } || Self.protectedRecoveryStateFiles.contains { file in
            guard let url = try? ScarecrowSessionLayout.url(file, in: directory) else { return true }
            return pathExists(url)
        }
        if liveOwner {
            if markerPhase == "awaiting-decision" {
                processingState = .awaitingDecision
            } else if ["compress", "diarize", "summarize", "review"].contains(markerPhase ?? "") {
                processingState = .processing
            } else {
                processingState = .active
            }
            let reason = "This recording is still active. Stop it from Capture before recovery."
            recoveryDisposition = markerOwnerIsLegacyReview
                ? .legacyUnavailable(reason: reason) : .unavailable(reason: reason)
        } else if active, marker == nil {
            processingState = .interruptedRecordingManual
            recoveryDisposition = .legacyUnavailable(
                reason: "The recovery marker is unreadable. Keep the files unchanged for manual review.")
        } else if active, markerOwner == "native-import-supervisor" {
            processingState = .interruptedRecordingManual
            recoveryDisposition = .unavailable(
                reason: "This recording belongs to an import. Mac legacy recovery is unavailable.")
        } else if active, markerOwnerSupportsLegacyReprocess, protectedEvidence {
            processingState = markerPhase == "awaiting-decision" ? .awaitingDecision : .interrupted
            recoveryDisposition = .legacyUnavailable(
                reason: "This recording contains protected native/import data and cannot use legacy recovery.")
        } else if active, markerOwnerSupportsLegacyReprocess,
                  markerPhase == nil || Self.legacyProcessingPhases.contains(markerPhase ?? ""),
                  let marker {
            if hasUnsafeAudio || audioURL == nil || !isRegularFile(directory.appendingPathComponent("transcript.jsonl")) {
                processingState = markerPhase == nil ? .interruptedRecordingManual
                    : (markerPhase == "awaiting-decision" ? .awaitingDecision : .interrupted)
                recoveryDisposition = .legacyUnavailable(
                    reason: "Audio or transcript evidence is incomplete. Keep this recording unchanged.")
            } else {
                processingState = markerPhase == nil ? .interruptedRecording
                    : (markerPhase == "awaiting-decision" ? .awaitingDecision : .interrupted)
                recoveryDisposition = .legacyReprocess(markerDigest: marker.digest)
            }
        } else if active, markerOwner == "local-capture", markerPhase == nil, !protectedEvidence,
                  Self.hasNoAudioFiles(in: directory) {
            processingState = .interruptedRecordingManual
            recoveryDisposition = .noRecoverableAudio(
                reason: "This recording stopped before any audio was saved, so there is nothing to recover.")
        } else if active, markerOwner == "local-capture", markerPhase == nil {
            processingState = hasUnsafeAudio ? .interruptedRecordingManual : .interruptedRecording
            recoveryDisposition = .nativeResume
            interruptedCaptureMayTrash = !protectedEvidence && !holdsAttachments(directory)
                && isRegularFile(directory.appendingPathComponent("transcript.jsonl"))
        } else if active, markerOwner == "local-capture", markerPhase == "recorded" {
            guard let pipelineURL = try? ScarecrowSessionLayout.url(.nativePipeline, in: directory),
                  let controlURL = try? ScarecrowSessionLayout.url(.nativeProcessingControl, in: directory) else { return nil }
            let captureLayout = ScarecrowMacRecoveryCaptureEvidence.durableWAVLayout(in: directory)
            let hasSafePipelineCheckpoint: Bool
            let hasSafeProcessingControl: Bool
            if let captureLayout {
                hasSafePipelineCheckpoint = !pathExists(pipelineURL)
                    || ScarecrowMacRecoveryCaptureEvidence.hasValidNativeV2PipelineCheckpoint(
                        at: pipelineURL, matching: captureLayout)
                hasSafeProcessingControl = !pathExists(controlURL)
                    || ScarecrowMacRecoveryCaptureEvidence.hasValidProcessingControl(
                        at: controlURL, matching: captureLayout)
            } else {
                hasSafePipelineCheckpoint = !pathExists(pipelineURL)
                hasSafeProcessingControl = !pathExists(controlURL)
            }
            let completePinnedRecoveryEvidence = !hasUnsafeAudio
                && captureLayout != nil
                && isRegularFile(directory.appendingPathComponent("transcript.jsonl"))
            if Self.hasStructuralPinnedSummaryJob(marker), hasSafePipelineCheckpoint,
               hasSafeProcessingControl, completePinnedRecoveryEvidence {
                processingState = .interrupted
                recoveryDisposition = .nativeResume
            } else {
                processingState = .interruptedRecordingManual
                recoveryDisposition = .unavailable(
                    reason: "This recorded session lacks safe pinned recovery evidence. Keep its files unchanged.")
            }
        } else if active, markerOwner == "local-capture", let phase = markerPhase {
            if phase == "awaiting-decision" {
                processingState = .awaitingDecision
            } else if ["compress", "diarize", "summarize", "review"].contains(phase) {
                processingState = .interrupted
            } else {
                processingState = .interruptedRecordingManual
            }
            recoveryDisposition = ["compress", "diarize", "summarize", "review", "awaiting-decision"].contains(phase)
                ? .nativeResume
                : .unavailable(reason: "The native recovery phase is not recognized.")
        } else if active {
            processingState = .interruptedRecordingManual
            let reason = "The recovery marker is not a recognized local recording owner."
            recoveryDisposition = markerOwnerIsLegacyReview
                ? .legacyUnavailable(reason: reason) : .unavailable(reason: reason)
        } else if (files.map(\.lastPathComponent) + entries.state).contains(where: {
            $0.hasSuffix(".incomplete") && ScarecrowSessionLayout.isUnfinishedName($0)
        }) {
            // An unfinished-audio marker hides the recording wherever the layout
            // keeps it, exactly as a flat root marker always has.
            return nil
        } else {
            processingState = .complete
            recoveryDisposition = .none
        }
        let resolved = ScarecrowMacRecordingResolver.resolve(
            hasValidatedMacAsset: true,
            hasVerifiedIPhoneAsset: false,
            isComplete: processingState == .complete,
            isQuarantined: false,
            transferBadge: nil)
        let enabledActions: Set<ScarecrowMacRecordingRow.Action>
        if processingState == .complete {
            enabledActions = resolved.enabledActions
        } else {
            switch recoveryDisposition {
            case .nativeResume:
                enabledActions = interruptedCaptureMayTrash ? [.recover, .reprocess, .trash] : [.recover, .reprocess]
            case .legacyReprocess: enabledActions = [.recover]
            case .noRecoverableAudio: enabledActions = [.trash]
            case .none, .legacyUnavailable, .audioImportResume, .audioImportUnavailable,
                 .phoneImportResume, .phoneImportUnavailable, .unavailable:
                enabledActions = []
            }
        }
        return .init(
            id: name,
            canonicalDirectoryName: name,
            displayTitle: metadata?.displayTitle ?? ScarecrowMacTypedRecordingName.read(session: directory),
            details: metadata?.details,
            recordedAt: recordedAt,
            source: .local,
            byteCount: safeDirectoryByteCount(directory),
            location: resolved.location,
            transferBadge: resolved.transferBadge,
            enabledActions: enabledActions,
            audioURL: audioURL ?? directory.appendingPathComponent("audio.wav"),
            audioInventory: ScarecrowMacRecordingAudioInventory.scan(session: directory, libraryRoot: recordingsDirectory),
            artifacts: canonicalArtifacts(in: directory),
            processingState: processingState,
            processingPhase: markerPhase,
            recoveryDisposition: recoveryDisposition
        )
    }

    /// Recognize only the persisted shape of an immutable pre-admission job.
    /// The runtime remains responsible for validating the complete payload and
    /// its asset before it accepts a recovery command.
    private static func hasStructuralPinnedSummaryJob(_ marker: ActiveMarker?) -> Bool {
        guard let payload = marker?.fields["summary_job"] as? [String: Any],
              payload.count == 2,
              let selection = payload["selection"] as? [String: Any],
              let asset = selection["asset"] as? [String: Any],
              let path = asset["path"] as? String, !path.isEmpty,
              asset["sha256"] as? String != nil,
              asset["size"] is NSNumber,
              asset["metadata"] as? [String: Any] != nil,
              let generation = payload["generation"] as? [String: Any],
              generation["output_budget"] is NSNumber else { return false }
        return true
    }

    /// Creation date of a directory whose name carries no timestamp, falling back to its
    /// modification date and finally the distant past so it still sorts deterministically.
    private func directoryDate(_ directory: URL) -> Date {
        let values = try? directory.resourceValues(forKeys: [.creationDateKey, .contentModificationDateKey])
        return values?.creationDate ?? values?.contentModificationDate ?? .distantPast
    }

    private func timestamp(from name: String) -> Date? {
        guard name.count >= 19 else { return nil }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = .current
        formatter.dateFormat = "yyyy-MM-dd_HH-mm-ss"
        return formatter.date(from: String(name.prefix(19)))
    }

    private func safeDirectoryByteCount(_ directory: URL) -> Int64? {
        guard let entries = try? ScarecrowSessionLayout.entryNames(in: directory),
              let stateDirectory = try? ScarecrowSessionLayout.stateDirectory(for: directory) else { return nil }
        var total: Int64 = 0
        // Visible state files count toward the recording's size wherever the
        // layout keeps them, so a migrated recording reports the same total as
        // a flat one holding the same files. Dot files never counted.
        for (base, names) in [(directory, entries.root), (stateDirectory, entries.state)] {
            for name in names where !name.hasPrefix(".") {
                let file = base.appendingPathComponent(name)
                guard isRegularFile(file) else { continue }
                var info = stat()
                guard lstat(file.path, &info) == 0, info.st_size >= 0,
                      total <= Int64.max - info.st_size else { return nil }
                total += info.st_size
            }
        }
        return total
    }

    private func isDirectory(_ url: URL) -> Bool {
        var info = stat()
        return lstat(url.path, &info) == 0 && (info.st_mode & S_IFMT) == S_IFDIR
    }

    func isRegularFile(_ url: URL) -> Bool {
        var info = stat()
        return lstat(url.path, &info) == 0 && (info.st_mode & S_IFMT) == S_IFREG
    }

    func activeMarker(at url: URL) -> ActiveMarker? {
        guard let data = try? Data(contentsOf: url, options: .mappedIfSafe),
              data.count <= 64 * 1_024,
              let marker = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        else { return nil }
        let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        return ActiveMarker(fields: marker, digest: digest)
    }

    func pathExists(_ url: URL) -> Bool {
        var info = stat()
        return lstat(url.path, &info) == 0
    }

    func markerOwnerIsLive(_ marker: [String: Any]?, markerURL: URL) -> Bool {
        guard let rawPID = (marker?["pid"] as? NSNumber)?.int32Value,
              rawPID > 0 else { return false }
        guard kill(rawPID, 0) == 0 else {
            // EPERM proves a process exists but belongs to another account;
            // fail safe just as the Python owner check does.
            return errno == EPERM
        }
        guard let storedCreateTime = (marker?["create_time"] as? NSNumber)?.doubleValue else {
            return true // Legacy marker: a live PID remains protected.
        }
        var info = proc_bsdinfo()
        let read = proc_pidinfo(
            rawPID,
            PROC_PIDTBSDINFO,
            0,
            &info,
            Int32(MemoryLayout<proc_bsdinfo>.size))
        guard read == Int32(MemoryLayout<proc_bsdinfo>.size) else {
            return true // Cannot disprove identity, so never expose it.
        }
        let currentCreateTime = Double(info.pbi_start_tvsec)
            + Double(info.pbi_start_tvusec) / 1_000_000
        if currentCreateTime == storedCreateTime { return true }
        // Match the Python fallback for clock-adjusted create-time readings:
        // a process begun after the marker cannot own it, while an older one
        // remains protected rather than risking a live recording.
        guard let values = try? markerURL.resourceValues(
            forKeys: [.contentModificationDateKey]),
            let markerMTime = values.contentModificationDate?.timeIntervalSince1970
        else { return true }
        return currentCreateTime <= markerMTime + 5
    }

    private func regularFileByteCount(_ url: URL) -> Int64? {
        var info = stat()
        guard lstat(url.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG,
              info.st_size >= 0 else { return nil }
        return info.st_size
    }

    private func fileSHA256(_ url: URL) -> String? {
        guard isRegularFile(url), let handle = try? FileHandle(forReadingFrom: url) else { return nil }
        defer { try? handle.close() }
        var hasher = SHA256()
        do {
            while let data = try handle.read(upToCount: 1_024 * 1_024), !data.isEmpty {
                hasher.update(data: data)
            }
            return hasher.finalize().map { String(format: "%02x", $0) }.joined()
        } catch {
            return nil
        }
    }
}
