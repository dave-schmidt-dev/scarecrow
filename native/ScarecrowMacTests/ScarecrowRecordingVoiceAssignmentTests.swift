import Foundation
import XCTest
@testable import ScarecrowMac

final class ScarecrowRecordingVoiceAssignmentTests: XCTestCase {
    func testCanonicalWireCommandsAndOpaqueMappingDecode() throws {
        for name in ["recording_voice_read", "recording_voice_assign", "recording_voice_preview", "recording_voice_bulk_assign", "recording_snapshot", "recording_summary_select"] {
            XCTAssertTrue(ScarecrowBridgeFrameParser.documentCommands.contains(name))
        }
        let digest = String(repeating: "a", count: 64)
        let payload: [String: Any] = ["schema": "recording_voices_v1", "recording_id": "synthetic",
            "revision": 7, "source_sha256": digest, "mapping_digest": digest,
            "projection_digest": digest, "effective_mapping": ["opaque": ["name": "Human", "library_person_id": "future-id"]]]
        let voices = try XCTUnwrap(ScarecrowRecordingVoices.fromPayload(payload))
        XCTAssertEqual(voices.recordingID, "synthetic")
        XCTAssertEqual(voices.revision, 7)
        XCTAssertEqual(voices.projectionDigest, digest)
        var invalid = payload
        invalid["revision"] = true
        XCTAssertNil(ScarecrowRecordingVoices.fromPayload(invalid))
        invalid = payload
        invalid["schema"] = "unknown"
        XCTAssertNil(ScarecrowRecordingVoices.fromPayload(invalid))
    }

    func testSelectionStateIsDecodedWithoutClaimingRegeneration() throws {
        let digest = String(repeating: "a", count: 64)
        let payload: [String: Any] = ["session_id": "synthetic", "source_sha256": digest,
            "revision": 2, "has_conflict": false, "is_read_only": false, "has_more": false,
            "next_cursor": NSNull(), "entries": [], "history": [], "receipts": [],
            "retained_corrections": [], "summary_chunks": [], "summary_available": false,
            "projection_digest": digest, "mapping_digest": digest, "input_digest": digest,
            "selected_summary_version_id": "v1", "selected_summary_input_digest": digest,
            "selected_summary_stale": true]
        let document = try XCTUnwrap(ScarecrowRecordingDocument.fromPayload(payload))
        XCTAssertEqual(document.selectedSummaryVersionID, "v1")
        XCTAssertEqual(document.selectedSummaryInputDigest, digest)
        XCTAssertTrue(document.selectedSummaryStale)
        XCTAssertEqual(document.inputDigest, digest)
    }

    @MainActor
    func testBulkSpeakerAssignmentViewModelFlow() async throws {
        let digest = String(repeating: "a", count: 64)
        let row = ScarecrowMacRecordingRow(
            id: "rec-1",
            canonicalDirectoryName: "rec-1",
            displayTitle: "Test Recording",
            recordedAt: Date(),
            source: .local,
            byteCount: nil,
            location: .mac,
            transferBadge: nil,
            enabledActions: [],
            audioURL: URL(fileURLWithPath: "/synthetic/rec-1/audio.wav"),
            processingState: .complete
        )
        let entry1 = ScarecrowRecordingEntry(
            id: "entry-1",
            lineIndex: 0,
            sourceDigest: digest,
            entryType: "transcript",
            source: "mic",
            elapsed: 0.0,
            timestamp: "00:00",
            text: "Synthetic greeting from Local Host",
            originalText: "Synthetic greeting from Local Host",
            isModified: false,
            isDeleted: false,
            speaker: "SPEAKER_0"
        )
        let entry2 = ScarecrowRecordingEntry(
            id: "entry-2",
            lineIndex: 1,
            sourceDigest: digest,
            entryType: "transcript",
            source: "sys",
            elapsed: 1.0,
            timestamp: "00:01",
            text: "Synthetic response from Remote Guest",
            originalText: "Synthetic response from Remote Guest",
            isModified: false,
            isDeleted: false,
            speaker: "Remote Guest"
        )
        var doc = ScarecrowRecordingDocument(
            sessionID: "rec-1",
            sourceSHA256: digest,
            revision: 0,
            entries: [entry1, entry2],
            history: [],
            receipts: [],
            summaryText: nil,
            isReadOnly: false
        )

        let previewResponse: [String: Any] = [
            "recording_id": "rec-1",
            "revision": 0,
            "source_sha256": digest,
            "projection_digest": digest,
            "total_count": 2,
            "ineligible_identity_count": 0,
            "cursor": 0,
            "next_cursor": NSNull(),
            "entries": [
                ["entry_id": "entry-1", "source": "mic", "source_digest": digest,
                 "speaker": "SPEAKER_0", "text": "Synthetic greeting from Local Host"],
                ["entry_id": "entry-2", "source": "sys", "source_digest": digest,
                 "speaker": "Remote Guest", "text": "Synthetic response from Remote Guest"]
            ]
        ]

        var assignedNames: [String] = []
        var assignedIDs: [[String]] = []

        let model = ScarecrowRecordingDetailViewModel(
            load: { _ in doc },
            edit: { _, _, _, _, _ in throw ScarecrowBridgeClientError.invalidFrame },
            undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame },
            bulkSpeakerPreview: { _, _, _, _, _, _, _ in previewResponse },
            bulkSpeakerAssign: { address, name, selectedItems, rev, sha, proj, mutID in
                assignedNames.append(name)
                assignedIDs.append(selectedItems.compactMap { $0["entry_id"] as? String })
                let intent = try ScarecrowRecordingIntent.digest([
                    "action": "bulk_assign_speakers",
                    "recording_id": address,
                    "name": name,
                    "entry_ids": selectedItems.compactMap { $0["entry_id"] as? String },
                    "selected_items": selectedItems,
                    "expected_revision": rev,
                    "expected_source_sha256": sha,
                    "expected_projection_digest": proj,
                ])
                let receipt = ScarecrowRecordingMutationReceipt(
                    mutationID: mutID,
                    revision: rev + 1,
                    sourceSHA256: sha,
                    timestamp: Date(timeIntervalSince1970: 1000),
                    action: "bulk_assign_speakers",
                    requestDigest: intent,
                    sessionID: address,
                    ok: true
                )
                // Update local document
                doc = ScarecrowRecordingDocument(
                    sessionID: "rec-1",
                    sourceSHA256: digest,
                    revision: 1,
                    entries: [
                        ScarecrowRecordingEntry(
                            id: "entry-1",
                            lineIndex: 0,
                            sourceDigest: digest,
                            entryType: "transcript",
                            source: "mic",
                            elapsed: 0.0,
                            timestamp: "00:00",
                            text: "Synthetic greeting from Local Host",
                            originalText: "Synthetic greeting from Local Host",
                            isModified: false,
                            isDeleted: false,
                            speaker: name
                        ),
                        entry2
                    ],
                    history: [],
                    receipts: [receipt],
                    summaryText: nil,
                    isReadOnly: false
                )
                return receipt
            }
        )

        await model.select(row)
        XCTAssertTrue(model.canBulkAssignSpeakers)

        // Open preview
        await model.openBulkSpeakerAssignment()
        XCTAssertTrue(model.isBulkSpeakerActive)
        XCTAssertEqual(model.bulkSpeakerPreviewEntries.count, 2)
        XCTAssertTrue(model.bulkSpeakerSelectedEntryIDs.isEmpty)
        XCTAssertEqual(model.bulkSpeakerBoundProjectionDigest, digest)

        // Source filtering limits bulk selection and preserves other sources.
        model.bulkSpeakerSourceFilter = .mic
        XCTAssertEqual(model.bulkSpeakerVisiblePreviewEntries.count, 1)
        model.selectAllVisibleBulkSpeakerEntries()
        XCTAssertEqual(model.bulkSpeakerSelectedEntryIDs, ["entry-1"])
        model.bulkSpeakerTargetName = "Local Host"
        let success = await model.commitBulkSpeakerAssignment()
        XCTAssertTrue(success)
        XCTAssertFalse(model.isBulkSpeakerActive)
        XCTAssertEqual(assignedNames, ["Local Host"])
        XCTAssertEqual(assignedIDs, [["entry-1"]])
        XCTAssertEqual(model.document?.revision, 1)
        XCTAssertEqual(model.document?.entries.first?.speaker, "Local Host")
        XCTAssertEqual(model.document?.entries.last?.speaker, "Remote Guest")
    }

    @MainActor
    func testBulkSpeakerAssignmentAccumulatesMicSelectionAcrossLargePages() async throws {
        let digest = String(repeating: "b", count: 64)
        let row = ScarecrowMacRecordingRow(
            id: "rec-large",
            canonicalDirectoryName: "rec-large",
            displayTitle: "Large Synthetic Recording",
            recordedAt: Date(),
            source: .local,
            byteCount: nil,
            location: .mac,
            transferBadge: nil,
            enabledActions: [],
            audioURL: URL(fileURLWithPath: "/synthetic/rec-large/audio.wav"),
            processingState: .complete
        )
        let doc = ScarecrowRecordingDocument(
            sessionID: "rec-large",
            sourceSHA256: digest,
            revision: 0,
            entries: [],
            history: [],
            receipts: [],
            summaryText: nil,
            isReadOnly: false
        )
        let model = ScarecrowRecordingDetailViewModel(
            load: { _ in doc },
            edit: { _, _, _, _, _ in throw ScarecrowBridgeClientError.invalidFrame },
            undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame },
            bulkSpeakerPreview: { address, revision, sourceSHA, _, _, cursor, pageSize in
                guard let revision, let sourceSHA else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                let end = min(cursor + pageSize, 5_001)
                let entries: [[String: Any]] = (cursor..<end).map { index in
                    [
                        "entry_id": "entry-\(index)",
                        "source": index.isMultiple(of: 2) ? "mic" : "sys",
                        "source_digest": digest,
                        "speaker": index.isMultiple(of: 2) ? "Remote Guest" : "Local Host",
                        "text": "Synthetic line \(index)",
                    ]
                }
                let nextCursor: Any = end < 5_001 ? end : NSNull()
                return [
                    "recording_id": address,
                    "revision": revision,
                    "source_sha256": sourceSHA,
                    "projection_digest": digest,
                    "total_count": 5_001,
                    "ineligible_identity_count": 0,
                    "cursor": cursor,
                    "next_cursor": nextCursor,
                    "entries": entries,
                ]
            },
            bulkSpeakerAssign: { _, _, _, _, _, _, _ in
                throw ScarecrowBridgeClientError.invalidFrame
            }
        )

        await model.select(row)
        XCTAssertTrue(model.canBulkAssignSpeakers)
        await model.openBulkSpeakerAssignment()

        XCTAssertTrue(model.isBulkSpeakerActive)
        XCTAssertEqual(model.bulkSpeakerPreviewTotalCount, 5_001)
        XCTAssertEqual(model.bulkSpeakerPreviewEntries.count, 50)
        XCTAssertEqual(model.bulkSpeakerPreviewRangeLabel, "Showing 1-50 of 5001")

        model.bulkSpeakerSourceFilter = .mic
        model.selectAllVisibleBulkSpeakerEntries()
        let firstPageMicIDs = Set(
            (0..<50).filter { $0.isMultiple(of: 2) }.map { "entry-\($0)" }
        )
        XCTAssertEqual(model.bulkSpeakerSelectedEntryIDs, firstPageMicIDs)

        await model.loadNextBulkSpeakerPage()
        XCTAssertEqual(model.bulkSpeakerPreviewCursor, 50)
        XCTAssertEqual(model.bulkSpeakerPreviewRangeLabel, "Showing 51-100 of 5001")
        XCTAssertEqual(model.bulkSpeakerSelectedEntryIDs, firstPageMicIDs)
        model.selectAllVisibleBulkSpeakerEntries()
        XCTAssertEqual(model.bulkSpeakerSelectedEntryIDs.count, 50)
        XCTAssertTrue(model.bulkSpeakerSelectedEntryIDs.isSuperset(of: firstPageMicIDs))
        XCTAssertEqual(
            model.bulkSpeakerSelectionItems(for: model.bulkSpeakerSelectedEntryIDs)?.count,
            50
        )
    }

    @MainActor
    func testBulkSpeakerAssignmentStaleRejection() async throws {
        let digest = String(repeating: "a", count: 64)
        let row = ScarecrowMacRecordingRow(
            id: "rec-2",
            canonicalDirectoryName: "rec-2",
            displayTitle: "Test Stale",
            recordedAt: Date(),
            source: .local,
            byteCount: nil,
            location: .mac,
            transferBadge: nil,
            enabledActions: [],
            audioURL: URL(fileURLWithPath: "/synthetic/rec-2/audio.wav"),
            processingState: .complete
        )
        let doc = ScarecrowRecordingDocument(
            sessionID: "rec-2",
            sourceSHA256: digest,
            revision: 0,
            entries: [],
            history: [],
            receipts: [],
            summaryText: nil,
            isReadOnly: false
        )

        let model = ScarecrowRecordingDetailViewModel(
            load: { _ in doc },
            edit: { _, _, _, _, _ in throw ScarecrowBridgeClientError.invalidFrame },
            undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame },
            bulkSpeakerPreview: { _, _, _, _, _, _, _ in
                throw ScarecrowBridgeClientError.commandFailed("stale", code: ScarecrowRecorderErrorCode.stale.rawValue)
            },
            bulkSpeakerAssign: { _, _, _, _, _, _, _ in
                throw ScarecrowBridgeClientError.commandFailed("stale", code: ScarecrowRecorderErrorCode.stale.rawValue)
            }
        )

        await model.select(row)
        await model.openBulkSpeakerAssignment()
        XCTAssertNil(model.document)
        XCTAssertNotNil(model.errorMessage)
        XCTAssertTrue(model.errorMessage?.contains("Reload") == true)
    }
}
