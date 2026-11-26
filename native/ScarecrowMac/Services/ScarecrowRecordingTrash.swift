import AppKit
import Foundation

/// One confirmed movement, bound to backend identity/ticket and a locally durable outcome.
@MainActor
public final class ScarecrowRecordingTrash: ObservableObject {
    public struct Pending: Identifiable {
        public let id: String
        public let address: String
        public let detail: String
        public let state: String
        public let finalOutcome: String?
        public let record: ScarecrowTrashRecoveryRecord?

        func isVisible(for selectedAddress: String?) -> Bool {
            selectedAddress == nil || selectedAddress == address
        }
    }
    typealias Send = @MainActor (String, [String: Any], String) async throws -> ScarecrowRecordingDocumentResponse
    typealias Move = @Sendable (URL) throws -> URL
    @Published public private(set) var pendingAddress: String?
    @Published public private(set) var errorMessage: String?
    @Published public private(set) var recovery: [Pending] = []
    private let root: URL
    private let send: Send
    private let load: (String) async throws -> ScarecrowRecordingDocument
    private let move: Move
    private let restoreMove: @Sendable (URL, URL) throws -> Void
    private var locator: ScarecrowTrashRecoveryLocator { .init(root: root) }

    public convenience init(client: ScarecrowRecordingDocumentClient) {
        self.init(root: client.recordingsDirectory, load: { try await client.loadDocument(sessionID: $0) },
                  send: { try await client.bridge.sendDocumentCommand(name: $0, payload: $1, requestID: $2) })
    }
    init(root: URL, load: @escaping (String) async throws -> ScarecrowRecordingDocument,
         send: @escaping Send,
         move: @escaping Move = { source in
             var result: NSURL?
             try FileManager.default.trashItem(at: source, resultingItemURL: &result)
             guard let result else { throw CocoaError(.fileWriteUnknown) }
             return result as URL
         }, restoreMove: @escaping @Sendable (URL, URL) throws -> Void = { try FileManager.default.moveItem(at: $0, to: $1) }) {
        self.root = root.standardizedFileURL; self.load = load; self.send = send
        self.move = move; self.restoreMove = restoreMove
    }
    private func request(_ name: String, _ payload: [String: Any]) async throws -> [String: Any] {
        let id = UUID().uuidString
        let reply = try await send(name, payload, id)
        guard reply.command == name, reply.requestID == id else { throw ScarecrowBridgeClientError.invalidFrame }
        guard reply.ok else { throw ScarecrowBridgeClientError.commandFailed(reply.error ?? "Trash operation failed.", code: reply.errorCode) }
        return reply.payloadDictionary
    }
    private func record(_ raw: [String: Any], expectedAddress: String? = nil) throws -> ScarecrowTrashRecoveryRecord {
        guard recordingWireInteger(raw["schema"]) == 1,
              let id = raw["intent_id"] as? String, UUID(uuidString: id)?.uuidString.lowercased() == id,
              let address = raw["address"] as? String, ScarecrowRecordingExportSelection.component(address),
              expectedAddress == nil || expectedAddress == address,
              let recordingID = raw["recording_id"] as? String, ScarecrowTrashRecoveryLocator.token(recordingID),
              let source = raw["source_digest"] as? String, ScarecrowRecordingExportSelection.hex(source),
              let token = raw["action_token"] as? String, ScarecrowTrashRecoveryLocator.token(token),
              let ticket = raw["movement_ticket"] as? String, ScarecrowTrashRecoveryLocator.token(ticket),
              let resource = raw["resource_identity"] as? String, resource.utf8.count <= 128,
              let encoded = raw["bookmark"] as? String, encoded.utf8.count <= 32768,
              let bookmark = Data(base64Encoded: encoded), !bookmark.isEmpty, bookmark.count <= 24 * 1024 else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let receiptDigest = raw["phone_import_receipt_sha256"] as? String
        guard !raw.keys.contains("phone_import_receipt_sha256")
                || receiptDigest.map(ScarecrowRecordingExportSelection.hex) == true else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        var result = ScarecrowTrashRecoveryRecord(
            id: id, recordingID: recordingID, address: address, sourceDigest: source,
            phoneImportReceiptSHA256: receiptDigest,
            actionToken: token, movementTicket: ticket, resourceIdentity: resource, bookmark: bookmark,
            originalURL: root.appendingPathComponent(address, isDirectory: true),
            resultURL: raw["trash_url"].flatMap { Self.location($0 as? String) }, state: .unknown)
        if let ticket = raw["restore_ticket"] as? String {
            guard ScarecrowTrashRecoveryLocator.token(ticket) else { throw ScarecrowBridgeClientError.invalidFrame }
            result.restoreTicket = ticket
        }
        return result
    }
    nonisolated private static func location(_ text: String?) -> URL? {
        guard let text, text.utf8.count <= 4096 else { return nil }
        if text.hasPrefix("/") { return URL(fileURLWithPath: text, isDirectory: true).standardizedFileURL }
        guard let url = URL(string: text), url.isFileURL, url.host == nil || url.host == "" || url.host == "localhost",
              url.query == nil, url.fragment == nil else { return nil }
        return url.standardizedFileURL
    }
    nonisolated private static func verify(_ record: ScarecrowTrashRecoveryRecord, at location: URL) throws {
        let identity = try ScarecrowTrashRecoveryLocator.sourceIdentity(
            location, phoneImportReceiptSHA256: record.phoneImportReceiptSHA256)
        guard identity.digest == record.sourceDigest, identity.resourceIdentity == record.resourceIdentity,
              try ScarecrowTrashRecoveryLocator(root: record.originalURL.deletingLastPathComponent()).candidate(for: record, selected: location) == location.standardizedFileURL else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
    }
    public func refreshRecovery() async {
        do {
            let raw = try await request("recording_trash_status", [:])
            guard recordingWireInteger(raw["schema"]) == 1, let rows = raw["intents"] as? [[String: Any]], rows.count <= 256 else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            let locator = locator
            let journals = (try? await Task.detached { try locator.records() }.value) ?? []
            recovery = rows.compactMap { row in
                guard let state = row["state"] as? String, ["preparing", "prepared", "moving", "recovery", "restoring"].contains(state),
                      let id = row["intent_id"] as? String, let address = row["address"] as? String,
                      ScarecrowRecordingExportSelection.component(address) else { return nil }
                let remote = try? record(row)
                let local = journals.first { local in
                    local.id == remote?.id && local.address == remote?.address && local.recordingID == remote?.recordingID
                        && local.sourceDigest == remote?.sourceDigest && local.actionToken == remote?.actionToken
                        && local.movementTicket == remote?.movementTicket && local.resourceIdentity == remote?.resourceIdentity
                        && local.bookmark == remote?.bookmark
                }
                return Pending(id: id, address: address, detail: "A move to or from Trash needs attention.", state: state, finalOutcome: row["final_outcome"] as? String, record: local ?? remote)
            }
            if (raw["unreadable_intents"] as? [[String: Any]])?.isEmpty == false {
                errorMessage = "Some recording recovery evidence is unreadable. Other recordings remain available."
            }
        } catch { errorMessage = "Recovery status could not be loaded. \(error.localizedDescription)" }
    }

    public func trash(_ row: ScarecrowMacRecordingRow, confirmed: Bool) async {
        let deadEmptyCapture = row.recoveryDisposition.isNoRecoverableAudio
        let interruptedCapture = row.isInterruptedUnrecoveredCapture
        let interruptedPhoneImport = row.isTrashableInterruptedPhoneImport
        let phoneImportReceiptDigest = row.source == .phone ? row.phoneImportReceiptSHA256 : nil
        let receiptOnlyPhoneImport = row.source == .phone && phoneImportReceiptDigest != nil
            && !row.artifacts.contains { $0.kind == .transcript }
        guard confirmed, pendingAddress == nil,
              row.processingState == .complete || deadEmptyCapture || interruptedCapture || interruptedPhoneImport else { return }
        let address = row.canonicalDirectoryName, intent = UUID().uuidString.lowercased()
        pendingAddress = address; errorMessage = nil
        defer { pendingAddress = nil }
        var prepared: ScarecrowTrashRecoveryRecord?
        do {
            try await ScarecrowRecordingArchiveOperations.freezeAndDrain(root: root, recordingID: address, intentID: intent)
            let document = try await load(address)
            // Imports without a transcript use their verified receipt as the source identity.
            let expectedSourceDigest = receiptOnlyPhoneImport
                ? phoneImportReceiptDigest
                : document.sourceSHA256
            guard document.sessionID == address,
                  deadEmptyCapture || interruptedCapture || interruptedPhoneImport
                    || receiptOnlyPhoneImport || !document.isReadOnly,
                  !document.hasConflict,
                  receiptOnlyPhoneImport || document.correctionStateAvailable,
                  let expectedSourceDigest,
                  ScarecrowRecordingExportSelection.hex(expectedSourceDigest),
                  !receiptOnlyPhoneImport || document.sourceSHA256 == expectedSourceDigest else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            let source = root.appendingPathComponent(address, isDirectory: true)
            let (bookmark, resource) = try await Task.detached {
                (try ScarecrowTrashRecoveryLocator.bookmark(source), try ScarecrowTrashRecoveryLocator.resourceIdentity(source))
            }.value
            var prepare: [String: Any] = ["address": address, "intent_id": intent,
                "native_handles_drained": true, "bookmark": bookmark.base64EncodedString(),
                "resource_identity": resource, "expected_source_sha256": expectedSourceDigest]
            if interruptedCapture { prepare["interrupted_unrecovered"] = true }
            if let phoneImportReceiptDigest {
                prepare["phone_import_receipt_sha256"] = phoneImportReceiptDigest
            }
            let raw = try await request("recording_trash_prepare", prepare)
            var record = try self.record(raw, expectedAddress: address)
            guard record.id == intent, raw["state"] as? String == "prepared", record.resourceIdentity == resource,
                  record.bookmark == bookmark,
                  record.phoneImportReceiptSHA256 == phoneImportReceiptDigest,
                  raw["expected_source_sha256"] as? String == expectedSourceDigest else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            record.state = .moving; prepared = record
            let locator = locator
            try await Task.detached { [record] in try Self.verify(record, at: source); try locator.persist(record) }.value
            let moving = try await request("recording_trash_move", ["intent_id": intent, "movement_ticket": record.movementTicket])
            guard moving["state"] as? String == "moving", try self.record(moving) == self.record(raw) else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            let mover = move
            var resultPersisted = false
            do {
                let result = try await Task.detached { try mover(source) }.value
                record.resultURL = result; record.state = .trashed
                try await Task.detached { [record] in try Self.verify(record, at: result); try locator.persist(record) }.value
                resultPersisted = true
                let receipt = try await request("recording_trash_result", ["intent_id": intent, "movement_ticket": record.movementTicket,
                    "outcome": "trashed", "native_result_persisted": true, "trash_url": result.absoluteString])
                guard receipt["state"] as? String == "trashed", try self.record(receipt).id == record.id else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
            } catch {
                if resultPersisted { throw error }
                // A failure after the syscall is not proof that the original location is intact.
                let intact = (try? await Task.detached { [record] in try Self.verify(record, at: source) }.value) != nil
                record.state = intact ? .failed : .unknown
                try await Task.detached { [record] in try locator.persist(record) }.value
                let receipt = try await request("recording_trash_result", ["intent_id": intent, "movement_ticket": record.movementTicket,
                    "outcome": intact ? "failed" : "unknown", "native_result_persisted": true])
                if intact, receipt["state"] as? String == "failed" {
                    try ScarecrowRecordingArchiveOperations.releaseFence(root: root, recordingID: address, intentID: intent)
                }
                throw error
            }
        } catch {
            if prepared == nil {
                do {
                    let ledger = try ScarecrowRecordingArchiveOperations.readLedger(root: root, recordingID: address)
                    if ledger == nil || ["current", "cancelled", "failed", "restored"].contains(ledger?["state"] as? String ?? "") {
                        try? ScarecrowRecordingArchiveOperations.releaseFence(root: root, recordingID: address, intentID: intent)
                    }
                } catch { /* Unknown durable state retains this recording's fence. */ }
            }
            errorMessage = "Recording could not be moved to Trash. \(error.localizedDescription)"
        }
        await refreshRecovery()
    }

    public func locate(_ pending: Pending, selected: URL) async {
        guard pendingAddress == nil, let record = pending.record else { return }
        pendingAddress = pending.address; defer { pendingAddress = nil }
        do {
            let locator = locator
            try await Task.detached { [record] in try Self.verify(record, at: selected) }.value
            _ = try await request("recording_trash_reconcile", ["intent_id": pending.id, "action": "locate", "location": selected.absoluteString])
            var found = record; found.resultURL = selected; found.state = .unknown
            try await Task.detached { [found] in try locator.persist(found) }.value
            await refreshRecovery()
        } catch { errorMessage = "Selected recording could not be verified. \(error.localizedDescription)" }
    }
    public func restore(_ pending: Pending, confirmed: Bool) async {
        guard confirmed, pendingAddress == nil, var record = pending.record else { return }
        pendingAddress = pending.address; defer { pendingAddress = nil }
        do {
            let locator = locator
            guard let location = try await Task.detached(operation: { [record] in try locator.candidate(for: record) }).value else {
                throw ScarecrowBridgeClientError.unavailable("Locate this recording before restoring it.")
            }
            let ticket: String
            if pending.state == "restoring" {
                guard location.standardizedFileURL == record.originalURL.standardizedFileURL, let existing = record.restoreTicket else {
                    throw ScarecrowBridgeClientError.unavailable("Locate the recording to resolve the earlier restore attempt before trying again.")
                }
                ticket = existing
            } else {
                let raw = try await request("recording_trash_reconcile", ["intent_id": pending.id, "action": "prepare_restore", "location": location.absoluteString])
                guard raw["state"] as? String == "restoring", let issued = raw["restore_ticket"] as? String,
                      ScarecrowTrashRecoveryLocator.token(issued), try self.record(raw).id == record.id else { throw ScarecrowBridgeClientError.invalidFrame }
                ticket = issued
            }
            record.restoreTicket = ticket; record.state = .restoring
            try await Task.detached { [record] in try Self.verify(record, at: location); try locator.persist(record) }.value
            let mover = restoreMove
            var restorePersisted = false
            do {
                let original = record.originalURL
                try await Task.detached {
                    if location.standardizedFileURL != original.standardizedFileURL {
                        guard !FileManager.default.fileExists(atPath: original.path) else { throw CocoaError(.fileWriteFileExists) }
                        try mover(location, original)
                    }
                }.value
                record.resultURL = original; record.state = .restored
                try await Task.detached { [record] in try Self.verify(record, at: original); try locator.persist(record) }.value
                restorePersisted = true
                let receipt = try await request("recording_trash_reconcile", ["intent_id": pending.id, "action": "restore_result",
                    "restore_ticket": ticket, "native_result_persisted": true, "outcome": "restored"])
                guard receipt["state"] as? String == "restored" else { throw ScarecrowBridgeClientError.invalidFrame }
                try? ScarecrowRecordingArchiveOperations.releaseFence(root: root, recordingID: pending.address, intentID: pending.id)
            } catch {
                if restorePersisted { throw error }
                record.state = .unknown
                try await Task.detached { [record] in try locator.persist(record) }.value
                _ = try? await request("recording_trash_reconcile", ["intent_id": pending.id, "action": "restore_result",
                    "restore_ticket": ticket, "native_result_persisted": true, "outcome": "unknown"])
                throw error
            }
            await refreshRecovery()
        } catch { errorMessage = "Recording could not be restored. \(error.localizedDescription)"; await refreshRecovery() }
    }
    public func finishRelease(_ pending: Pending) async {
        guard pendingAddress == nil, pending.state == "recovery",
              ["cancelled", "failed", "restored"].contains(pending.finalOutcome ?? "") else { return }
        pendingAddress = pending.address; defer { pendingAddress = nil }
        do {
            let receipt = try await request("recording_trash_reconcile", ["intent_id": pending.id, "action": "finish_release", "confirmed": true])
            guard receipt["state"] as? String == pending.finalOutcome else { throw ScarecrowBridgeClientError.invalidFrame }
            try? ScarecrowRecordingArchiveOperations.releaseFence(root: root, recordingID: pending.address, intentID: pending.id)
            await refreshRecovery()
        } catch { errorMessage = "Recovery cleanup could not be verified. \(error.localizedDescription)" }
    }

    public func cancelPreparing(_ pending: Pending) async {
        guard pendingAddress == nil, pending.record == nil, ["preparing", "recovery"].contains(pending.state) else { return }
        pendingAddress = pending.address; defer { pendingAddress = nil }
        do {
            let receipt = try await request("recording_trash_reconcile", ["intent_id": pending.id, "action": "cancel_prepare", "confirmed": true])
            guard receipt["state"] as? String == "cancelled" else { throw ScarecrowBridgeClientError.invalidFrame }
            try? ScarecrowRecordingArchiveOperations.releaseFence(root: root, recordingID: pending.address, intentID: pending.id)
            await refreshRecovery()
        } catch { errorMessage = "Preparation could not be cancelled safely. \(error.localizedDescription)" }
    }

    public func keepOriginal(_ pending: Pending) async {
        guard pendingAddress == nil, ["prepared", "moving", "recovery"].contains(pending.state), var record = pending.record else { return }
        pendingAddress = pending.address; defer { pendingAddress = nil }
        do {
            let locator = locator
            record.state = .cancelled; record.resultURL = record.originalURL
            try await Task.detached { [record] in try Self.verify(record, at: record.originalURL); try locator.persist(record) }.value
            let receipt = try await request("recording_trash_result", ["intent_id": pending.id, "movement_ticket": record.movementTicket,
                "outcome": "cancelled", "native_result_persisted": true])
            guard receipt["state"] as? String == "cancelled" else { throw ScarecrowBridgeClientError.invalidFrame }
            try? ScarecrowRecordingArchiveOperations.releaseFence(root: root, recordingID: pending.address, intentID: pending.id)
            await refreshRecovery()
        } catch { errorMessage = "The original recording could not be verified. Locate it before continuing. \(error.localizedDescription)" }
    }

    public func confirmRemoved(_ pending: Pending, confirmed: Bool) async {
        guard confirmed, pendingAddress == nil else { return }
        pendingAddress = pending.address; defer { pendingAddress = nil }
        do {
            _ = try await request("recording_trash_reconcile", ["intent_id": pending.id, "action": "confirm_removed", "confirmed": true])
            if var record = pending.record { record.state = .confirmedRemoved; let locator = locator; try await Task.detached { [record] in try locator.persist(record) }.value }
            await refreshRecovery()
        } catch { errorMessage = "Removal could not be confirmed. \(error.localizedDescription)" }
    }
}
