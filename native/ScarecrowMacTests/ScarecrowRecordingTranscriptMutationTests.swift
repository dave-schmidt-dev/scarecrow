import Foundation
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowRecordingTranscriptMutationTests: XCTestCase {
    @MainActor
    private final class Harness {
        private struct Stored {
            var revision = 0
            var source = String(repeating: "a", count: 64)
            var input = String(repeating: "b", count: 64)
            var entries: [ScarecrowRecordingEntry]
            var receipts: [ScarecrowRecordingMutationReceipt] = []
            var selectedVersion: String?
            var summary = "Generated summary"
        }

        private var stored: [String: Stored] = [:]
        private var snapshots: [String: [Stored]] = [:]
        private var durablePayload: [String: Any] = [:]
        private var descriptor: ScarecrowRecordingHumanDraft?
        private var binding: [String: Any] = [:]
        private var holdNextEdit = false
        private var held: CheckedContinuation<Void, Never>?
        var editCalls: [(String, [ScarecrowRecordingEntryEdit])] = []
        var inlineOperations: [String] = []
        var summarySubmissions: [(String, Int, String, String, String)] = []

        init(_ row: ScarecrowMacRecordingRow, selectedVersion: String? = nil) {
            stored[row.canonicalDirectoryName] = Stored(
                entries: [ScarecrowRecordingDetailTests.entry("Original words")],
                selectedVersion: selectedVersion)
        }

        func add(_ row: ScarecrowMacRecordingRow, text: String) {
            stored[row.canonicalDirectoryName] = Stored(
                entries: [ScarecrowRecordingDetailTests.entry(text, id: "line_2")])
        }

        func model() -> ScarecrowRecordingDetailViewModel {
            .init(load: { try self.document($0) }, edit: { try await self.apply($0, $1, $2, $3, $4) },
                  undo: { try await self.undo($0, $1, $2) },
                  inlineOperation: { try await self.inline($0) })
        }

        func holdNext() { holdNextEdit = true }
        func release() { held?.resume(); held = nil }
        func waitUntilHeld() async {
            for _ in 0..<200 where held == nil { await Task.yield() }
            XCTAssertNotNil(held)
        }

        func configureRegeneration(_ coordinator: ScarecrowSummaryRegenerationCoordinator,
                                   state: String) {
            coordinator.configureOperations(submit: { address, revision, digest, intent, trigger in
                self.summarySubmissions.append((address, revision, digest, intent, trigger))
                return self.status(intent, digest: String(repeating: "c", count: 64), state: state)
            }, start: { intent, digest in self.status(intent, digest: digest, state: state) },
            status: { intent, digest in self.status(intent, digest: digest, state: state) },
            cancel: { intent, digest in self.status(intent, digest: digest ?? String(repeating: "c", count: 64), state: "cancelled") })
        }

        func isDeleted(_ address: String) -> Bool {
            stored[address]?.entries.first?.isDeleted ?? false
        }

        func transcript(_ address: String) -> ScarecrowRecordingEntry? {
            stored[address]?.entries.first
        }

        private func status(_ intent: String, digest: String, state: String) -> ScarecrowSummaryRegenerationJobStatus {
            .init(intentID: intent, intentDigest: digest, kind: "summary_regeneration", state: state, error: nil)
        }

        private func document(_ address: String) throws -> ScarecrowRecordingDocument {
            guard let value = stored[address] else { throw ScarecrowBridgeClientError.unavailable("Unknown recording") }
            return .init(sessionID: address, sourceSHA256: value.source, revision: value.revision,
                entries: value.entries, receipts: value.receipts, summaryText: value.summary,
                inputDigest: value.input, selectedSummaryVersionID: value.selectedVersion)
        }

        private func apply(_ address: String, _ mutationID: String, _ revision: Int, _ source: String,
                           _ edits: [ScarecrowRecordingEntryEdit]) async throws -> ScarecrowRecordingMutationReceipt {
            guard var value = stored[address], value.revision == revision, value.source == source else {
                throw ScarecrowBridgeClientError.commandFailed("stale", code: "stale")
            }
            editCalls.append((address, edits))
            snapshots[address, default: []].append(value)
            let intent = try ScarecrowRecordingIntent.edit(edits, revision: revision, source: source)
            value.entries = Self.applying(edits, to: value.entries)
            value.revision += 1
            value.input = String(repeating: "d", count: 64)
            let receipt = ScarecrowRecordingMutationReceipt(mutationID: mutationID,
                revision: value.revision, sourceSHA256: source, timestamp: Date(),
                requestDigest: intent, sessionID: address)
            value.receipts.append(receipt)
            stored[address] = value
            if holdNextEdit {
                holdNextEdit = false
                await withCheckedContinuation { held = $0 }
            }
            return receipt
        }

        private func undo(_ address: String, _ revision: Int, _ source: String) async throws -> ScarecrowRecordingMutationReceipt {
            guard let value = stored[address], value.revision == revision, value.source == source,
                  var previous = snapshots[address]?.popLast() else {
                throw ScarecrowBridgeClientError.commandFailed("stale", code: "stale")
            }
            snapshots[address] = snapshots[address]?.isEmpty == true ? nil : snapshots[address]
            let intent = try ScarecrowRecordingIntent.undo(revision: revision, source: source)
            previous.revision = revision + 1
            previous.receipts = value.receipts
            let receipt = ScarecrowRecordingMutationReceipt(mutationID: UUID().uuidString,
                revision: revision + 1, sourceSHA256: source, timestamp: Date(), action: "undo",
                requestDigest: intent, sessionID: address)
            previous.receipts.append(receipt)
            stored[address] = previous
            return receipt
        }

        private func inline(_ wire: [String: Any]) async throws -> ScarecrowHumanDraftResult {
            guard let request = wire["human_draft"] as? [String: Any],
                  let operation = request["operation"] as? String,
                  let intentID = request["intent_id"] as? String,
                  let sequence = request["draft_sequence"] as? Int,
                  let address = wire["session_id"] as? String,
                  var value = stored[address] else { throw ScarecrowBridgeClientError.invalidFrame }
            inlineOperations.append(operation)
            if operation == "save" {
                let payload = try XCTUnwrap(request["payload"] as? [String: Any])
                if descriptor == nil || descriptor?.intentID != intentID {
                    binding = ["recording_id": address, "revision": value.revision,
                        "source_sha256": value.source, "input_digest": value.input,
                        "parent": NSNull(), "intent_id": intentID, "kind": request["kind"]!]
                }
                durablePayload = payload
                let targetIDs = (payload["edits"] as? [[String: Any]])?.compactMap { $0["entry_id"] as? String } ?? []
                let raw: [String: Any] = ["version": 1, "intent_id": intentID, "draft_sequence": sequence,
                    "kind": request["kind"]!, "state": "saved", "binding": binding,
                    "target_entry_ids": targetIDs,
                    "binding_digest": try ScarecrowRecordingIntent.digest(binding),
                    "payload_digest": try ScarecrowRecordingIntent.digest(payload),
                    "request_digest": try ScarecrowRecordingIntent.digest(["binding": binding,
                        "payload": payload, "draft_sequence": sequence])]
                descriptor = try XCTUnwrap(ScarecrowRecordingHumanDraft.decode(raw))
                return .draft(try XCTUnwrap(descriptor))
            }
            guard operation == "seal", let descriptor else { throw ScarecrowBridgeClientError.invalidFrame }
            let edits = try XCTUnwrap((durablePayload["edits"] as? [[String: Any]])?.map { raw -> ScarecrowRecordingEntryEdit in
                guard let entryID = raw["entry_id"] as? String else { throw ScarecrowBridgeClientError.invalidFrame }
                return .init(entryID: entryID, expectedDigest: raw["expected_digest"] as? String,
                    text: raw["text"] as? String ?? "", isDeleted: raw["is_deleted"] as? Bool ?? false,
                    tag: raw["tag"] as? String, entryType: raw["entry_type"] as? String)
            })
            snapshots[address, default: []].append(value)
            value.entries = Self.applying(edits, to: value.entries)
            value.revision += 1
            value.input = String(repeating: "c", count: 64)
            let receipt = ScarecrowRecordingMutationReceipt(mutationID: intentID,
                revision: value.revision, sourceSHA256: value.source, timestamp: Date(),
                action: "human_transcript", requestDigest: descriptor.requestDigest, sessionID: address)
            value.receipts.append(receipt)
            stored[address] = value
            self.descriptor = nil
            return .receipt(receipt)
        }

        private static func applying(_ edits: [ScarecrowRecordingEntryEdit],
                                     to entries: [ScarecrowRecordingEntry]) -> [ScarecrowRecordingEntry] {
            entries.map { entry in
                guard let edit = edits.first(where: { $0.entryID == entry.id }) else { return entry }
                return .init(id: entry.id, lineIndex: entry.lineIndex, sourceDigest: entry.sourceDigest,
                    entryType: entry.entryType, source: entry.source, elapsed: entry.elapsed,
                    timestamp: entry.timestamp, text: edit.text, originalText: entry.originalText,
                    isModified: entry.isModified || edit.text != entry.text,
                    isDeleted: edit.isDeleted, speaker: entry.speaker, annotationID: entry.annotationID,
                    tag: entry.tag, isSidecarAddition: entry.isSidecarAddition, words: entry.words)
            }
        }
    }

    func testRemoveUndoReopenAndExportExcludeDeletedEntry() async throws {
        let row = ScarecrowRecordingDetailTests.row()
        let harness = Harness(row), model = harness.model()
        await model.select(row)
        await model.removeTranscriptLine(try XCTUnwrap(model.entries.first))

        XCTAssertTrue(model.entries.isEmpty)
        XCTAssertTrue(harness.isDeleted(row.canonicalDirectoryName))
        XCTAssertEqual(model.document?.correctedText, "")
        XCTAssertTrue(ScarecrowRecordingExportSheet.subtitleUnavailableReason(try XCTUnwrap(model.document))?.contains("Text export remains available") == true)

        await model.undo()
        XCTAssertEqual(model.entries.first?.text, "Original words")
        let reopened = harness.model()
        await reopened.select(row)
        XCTAssertEqual(reopened.entries.first?.text, "Original words")
    }

    func testRemovalSealsDurableInlineCorrectionBeforeDeleting() async throws {
        let row = ScarecrowRecordingDetailTests.row()
        let harness = Harness(row), model = harness.model()
        await model.select(row)
        let entry = try XCTUnwrap(model.entries.first)
        model.beginInline(kind: "transcript", text: entry.text, entry: entry)
        model.setInlineText("Corrected words")
        await model.flushInline()
        XCTAssertEqual(harness.inlineOperations, ["save"])

        await model.removeTranscriptLine(entry)

        XCTAssertEqual(harness.inlineOperations, ["save", "seal"])
        XCTAssertTrue(harness.isDeleted(row.canonicalDirectoryName))
        XCTAssertEqual(harness.transcript(row.canonicalDirectoryName)?.text, "Corrected words")
        XCTAssertTrue(model.entries.isEmpty)
        XCTAssertEqual(harness.editCalls.last?.1.first?.isDeleted, true)
    }

    func testHeldRemovalReplyCannotReplaceNewRecordingSelection() async throws {
        let first = ScarecrowRecordingDetailTests.row("first")
        let second = ScarecrowRecordingDetailTests.row("second")
        let harness = Harness(first)
        harness.add(second, text: "Other recording")
        let model = harness.model()
        await model.select(first)
        harness.holdNext()
        let removal = Task { await model.removeTranscriptLine(model.entries[0]) }
        await harness.waitUntilHeld()
        await model.select(second)
        harness.release()
        await removal.value

        XCTAssertTrue(harness.isDeleted(first.canonicalDirectoryName))
        XCTAssertEqual(model.row?.canonicalDirectoryName, second.canonicalDirectoryName)
        XCTAssertEqual(model.document?.sessionID, second.canonicalDirectoryName)
        XCTAssertEqual(model.entries.first?.text, "Other recording")
    }

    func testRemovalTriggersCoordinatorWithReloadedSnapshotAndPreservesHumanSelection() async throws {
        for selectedVersion in [Optional<String>.none, "human-summary"] {
            let row = ScarecrowRecordingDetailTests.row(selectedVersion ?? "generated")
            let harness = Harness(row, selectedVersion: selectedVersion)
            let model = harness.model()
            harness.configureRegeneration(model.summaryRegeneration,
                state: selectedVersion == nil ? "completed" : "preserved")
            await model.select(row)
            await model.removeTranscriptLine(try XCTUnwrap(model.entries.first))
            for _ in 0..<200 where harness.summarySubmissions.isEmpty { await Task.yield() }

            let request = try XCTUnwrap(harness.summarySubmissions.first)
            XCTAssertEqual(request.0, row.canonicalDirectoryName)
            XCTAssertEqual(request.1, 1)
            XCTAssertEqual(request.2, String(repeating: "d", count: 64))
            XCTAssertEqual(request.4, "sealed_transcript")
            XCTAssertEqual(model.document?.selectedSummaryVersionID, selectedVersion)
        }
    }
}
