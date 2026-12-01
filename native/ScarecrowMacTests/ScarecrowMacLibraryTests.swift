import CryptoKit
import Foundation
import SwiftUI
import XCTest
@testable @_spi(Testing) import ScarecrowMac
@_spi(Testing) import ScarecrowShared

@MainActor
extension ScarecrowMacTests {
    func testFieldSignalVisibleFixturesCoverEveryRequiredState() {
        let expected: [ScarecrowDesign.FieldSignalState] = [
            .idle, .recording, .paused, .processing,
            .pending, .degraded, .interrupted, .error,
        ]

        XCTAssertEqual(ScarecrowDesign.fieldSignalFixtures, expected)
        XCTAssertEqual(expected.map(\.label), [
            "IDLE", "RECORDING", "PAUSED", "PROCESSING",
            "PENDING", "DEGRADED", "INTERRUPTED", "ERROR",
        ])
        for state in ScarecrowDesign.fieldSignalFixtures {
            XCTAssertFalse(state.label.isEmpty)
            XCTAssertFalse(state.title.isEmpty)
            XCTAssertFalse(state.defaultDetail.isEmpty)
            XCTAssertEqual(state.label, state.rawValue.uppercased())
        }
    }

    func testSharedDestinationMetadataDescribesAllCrossPlatformSurfaces() {
        XCTAssertEqual(
            ScarecrowDesign.Destination.allCases.map(\.title),
            ["Capture", "Recordings", "Settings"])
        XCTAssertEqual(
            ScarecrowDesign.Destination.allCases.map(\.navigationIdentifier),
            ["scarecrow.nav.capture", "scarecrow.nav.recordings", "scarecrow.nav.settings"])
        XCTAssertEqual(
            ScarecrowDesign.Destination.allCases.map(\.pageIdentifier),
            ["scarecrow.page.capture", "scarecrow.page.recordings", "scarecrow.page.settings"])
        XCTAssertTrue(ScarecrowDesign.Destination.allCases.allSatisfy { !$0.symbolName.isEmpty })
    }

    func testMacShellUsesAllSharedDestinations() {
        let destinations = ScarecrowMacContentView.availableDestinations
        XCTAssertEqual(destinations.map(\.title), ["Capture", "Recordings", "Settings"])
    }

    func testMacSettingsUseSharedThreeCardOrderAndPhoneLikeContentWidth() {
        XCTAssertEqual(
            ScarecrowMacContentView.settingsCards.map(\.title),
            ["Device & transfer", "Recordings", "Access"])
        XCTAssertEqual(ScarecrowMacContentView.settingsCards.count, 3)
        XCTAssertGreaterThanOrEqual(ScarecrowMacContentView.settingsContentMaxWidth, 620)
        XCTAssertLessThanOrEqual(ScarecrowMacContentView.settingsContentMaxWidth, 680)
    }

    func testRecordingMetadataUsesSessionSidecarWithoutMovingCanonicalAssets() throws {
        let root = try temporaryDirectory(for: self)
        defer { try? FileManager.default.removeItem(at: root) }
        let sessionID = "2026-08-29_11-00-00"
        let session = root.appendingPathComponent(sessionID, isDirectory: true)
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        try Data([1, 2, 3]).write(to: session.appendingPathComponent("audio.wav"))
        try Data("{}\n".utf8).write(to: session.appendingPathComponent("transcript.jsonl"))
        let manifestURL = session.appendingPathComponent("manifest.json")
        let manifest = Data("immutable-manifest".utf8)
        try manifest.write(to: manifestURL)

        let store = ScarecrowMacRecordingMetadataStore(recordingsDirectory: root)
        try store.update(sessionID: sessionID, displayTitle: "  Weekly review  ", details: " Decisions ")
        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)

        XCTAssertEqual(row.id, sessionID)
        XCTAssertEqual(row.canonicalDirectoryName, sessionID)
        XCTAssertEqual(row.name, "Weekly review")
        XCTAssertEqual(row.details, "Decisions")
        XCTAssertEqual(row.location, .mac)
        XCTAssertNil(row.transferBadge)
        XCTAssertEqual(row.enabledActions, Set(ScarecrowMacRecordingRow.Action.allCases))
        XCTAssertTrue(FileManager.default.fileExists(atPath: session.path))
        XCTAssertEqual(try Data(contentsOf: manifestURL), manifest)
        XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent(
            ScarecrowMacRecordingMetadataStore.sidecarName).path))
    }

    func testArtifactLoaderNormalizesTranscriptAndBoundsCanonicalReads() async throws {
        let root = try temporaryDirectory(for: self)
        defer { try? FileManager.default.removeItem(at: root) }
        let session = root.appendingPathComponent("2026-08-30_18-30-59")
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        try Data([1, 2, 3]).write(to: session.appendingPathComponent("audio.wav"))
        let transcript = """
        {"type":"transcript","source":"mic","text":"Hello"}
        {"type":"transcript","source":"sys","text":"Hi back"}
        {"type":"note","text":"Decision captured"}

        """
        try Data(transcript.utf8).write(to: session.appendingPathComponent("transcript.jsonl"))
        try Data("# Summary\n\nReadable".utf8).write(to: session.appendingPathComponent("summary.md"))
        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        let loader = ScarecrowMacArtifactLoader(recordingsDirectory: root)
        let transcriptArtifact = try XCTUnwrap(row.artifacts.first { $0.kind == .transcript })
        let summaryArtifact = try XCTUnwrap(row.artifacts.first { $0.kind == .summary })

        let loadedTranscript = try await loader.load(transcriptArtifact)
        XCTAssertEqual(
            loadedTranscript.text,
            "[MIC] Hello\n\n[SYSTEM] Hi back\n\n[EVENT] Decision captured")
        let loadedSummary = try await loader.load(summaryArtifact)
        XCTAssertEqual(loadedSummary.text, "# Summary\n\nReadable")

        let outside = root.deletingLastPathComponent().appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: outside, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: outside) }
        let outsideURL = outside.appendingPathComponent("summary.md")
        try Data("private".utf8).write(to: outsideURL)
        do {
            _ = try await loader.load(.init(kind: .summary, url: outsideURL))
            XCTFail("expected containment failure")
        } catch let error as ScarecrowMacArtifactLoadError {
            XCTAssertEqual(error, .outsideLibrary)
        }

        let boundedLoader = ScarecrowMacArtifactLoader(recordingsDirectory: root, maximumBytes: 4)
        do {
            _ = try await boundedLoader.load(summaryArtifact)
            XCTFail("expected size failure")
        } catch let error as ScarecrowMacArtifactLoadError {
            XCTAssertEqual(error, .tooLarge(maximumBytes: 4))
        }
    }

    func testRecordingRailExposesOnlyActivelyRenderedElapsedText() {
        let active = ScarecrowRecordingRail(
            isRecording: true,
            elapsed: "00:27",
            accessibilityIdentifier: "active",
            action: {},
            leading: { EmptyView() },
            trailing: { EmptyView() })
        let idle = ScarecrowRecordingRail(
            isRecording: false,
            elapsed: "00:00",
            accessibilityIdentifier: "idle",
            action: {},
            leading: { EmptyView() },
            trailing: { EmptyView() })
        XCTAssertEqual(active.visibleElapsedText, "00:27")
        XCTAssertNil(idle.visibleElapsedText)
    }

    func testArtifactButtonIdentifiersAreRecordingSpecificAndDeterministic() {
        XCTAssertEqual(
            ScarecrowMacContentView.artifactButtonIdentifier(
                sessionID: "2026-08-30_18-30-59", kind: .transcript),
            "scarecrow.recording.2026-08-30_18-30-59.artifact.transcript")
        XCTAssertEqual(
            ScarecrowMacContentView.artifactButtonIdentifier(
                sessionID: "2026-08-30_18-30-59", kind: .summary),
            "scarecrow.recording.2026-08-30_18-30-59.artifact.summary")
        XCTAssertNotEqual(
            ScarecrowMacContentView.artifactButtonIdentifier(
                sessionID: "2026-08-30_18-30-59", kind: .summary),
            ScarecrowMacContentView.artifactButtonIdentifier(
                sessionID: "2026-08-30_18-31-00", kind: .summary))
        XCTAssertEqual(
            ScarecrowMacContentView.artifactButtonAccessibilityLabel(
                sessionID: "2026-08-30_18-30-59", kind: .transcript),
            "Open transcript for 2026-08-30_18-30-59")
        XCTAssertEqual(
            ScarecrowMacContentView.artifactButtonAccessibilityLabel(
                sessionID: "2026-08-30_18-30-59", kind: .summary),
            "Open summary for 2026-08-30_18-30-59")
    }

    func testArtifactViewerDismissControlHasFixedFooterAutomationContract() {
        XCTAssertEqual(
            ScarecrowMacContentView.artifactViewerFooterIdentifier,
            "scarecrow.artifact-viewer.footer")
        XCTAssertEqual(
            ScarecrowMacContentView.artifactViewerDismissIdentifier,
            "scarecrow.artifact-viewer.footer.done")
    }

    func testSummaryMarkdownParserSupportsGeneratedSummaryBlocksAndInlineMarkup() throws {
        let fence = "\u{60}\u{60}\u{60}"
        let markdown = """
        # Review

        A **bold** paragraph with \u{60}inline code\u{60} and a [link](https://example.com).

        - First item
        * Second item

        1. Ordered one
        2. Ordered two

        \(fence)swift
        let answer = 42
        \(fence)
        """
        XCTAssertEqual(
            ScarecrowSummaryMarkdown.blocks(from: markdown),
            [
                .heading(level: 1, text: "Review"),
                .paragraph(
                    "A **bold** paragraph with \u{60}inline code\u{60} and a [link](https://example.com)."),
                .unorderedList(["First item", "Second item"]),
                .orderedList(["Ordered one", "Ordered two"]),
                .code(language: "swift", text: "let answer = 42"),
            ])
        let inline = try XCTUnwrap(ScarecrowSummaryMarkdown.inlineAttributedString(
            "**Bold** with \u{60}code\u{60} and a [link](https://example.com)"))
        XCTAssertEqual(String(inline.characters), "Bold with code and a link")
    }

    func testSummaryMarkdownParserFallsBackToSelectablePlainTextOnFailure() {
        let malformed = "Before\n\n\u{60}\u{60}\u{60}swift\nlet unfinished = true"
        XCTAssertEqual(
            ScarecrowSummaryMarkdown.blocks(from: malformed),
            [.plain(malformed)])
    }

    func testRecordingResolverSeparatesLocationTransferAndActionGuards() {
        let received = ScarecrowMacRecordingResolver.resolve(
            hasValidatedMacAsset: true,
            hasVerifiedIPhoneAsset: false,
            isComplete: true,
            isQuarantined: false,
            transferBadge: .received)
        XCTAssertEqual(received.location, .mac)
        XCTAssertEqual(received.transferBadge, .received)
        XCTAssertEqual(received.enabledActions, Set(ScarecrowMacRecordingRow.Action.allCases))

        let both = ScarecrowMacRecordingResolver.resolve(
            hasValidatedMacAsset: true,
            hasVerifiedIPhoneAsset: true,
            isComplete: true,
            isQuarantined: false,
            transferBadge: .received)
        XCTAssertEqual(both.location, .both)

        for guarded in [
            ScarecrowMacRecordingResolver.resolve(
                hasValidatedMacAsset: false, hasVerifiedIPhoneAsset: false,
                isComplete: true, isQuarantined: false, transferBadge: nil),
            ScarecrowMacRecordingResolver.resolve(
                hasValidatedMacAsset: true, hasVerifiedIPhoneAsset: false,
                isComplete: false, isQuarantined: false, transferBadge: nil),
            ScarecrowMacRecordingResolver.resolve(
                hasValidatedMacAsset: true, hasVerifiedIPhoneAsset: false,
                isComplete: true, isQuarantined: true, transferBadge: nil),
        ] {
            XCTAssertTrue(guarded.enabledActions.isEmpty)
        }
    }

    func testLibrarySummaryAggregatesKnownPositiveBytesDeterministically() {
        let directory = URL(fileURLWithPath: "/tmp/recordings/../recordings")
        func row(id: String, bytes: Int64?) -> ScarecrowMacRecordingRow {
            ScarecrowMacRecordingRow(
                id: id,
                canonicalDirectoryName: id,
                recordedAt: Date(timeIntervalSince1970: 1),
                source: .local,
                byteCount: bytes,
                location: .mac,
                transferBadge: nil,
                enabledActions: [],
                audioURL: directory.appendingPathComponent("\(id).wav"))
        }
        let summary = ScarecrowMacLibrarySummary(
            rows: [row(id: "one", bytes: 10), row(id: "two", bytes: nil), row(id: "three", bytes: -5), row(id: "four", bytes: 32)],
            recordingsDirectory: directory)
        XCTAssertEqual(summary.recordingCount, 4)
        XCTAssertEqual(summary.totalLocalBytes, 42)
        XCTAssertEqual(summary.unknownSizeCount, 2)
        XCTAssertEqual(summary.recordingsDirectory.path, "/tmp/recordings")
    }

    func testNearbyRefreshRestoresExplicitUnpairedStateAndStatus() throws {
        let suiteName = "scarecrow-mac-pair-\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defer { ScarecrowTestSuite.remove(defaults, suite: suiteName) }
        let keychain = ScarecrowNearbyKeychain(service: "com.zerodelta.scarecrow.tests.\(UUID().uuidString)", defaults: defaults)
        let model = ScarecrowMacNearbyViewModel(keychain: keychain)
        model.refresh()
        XCTAssertEqual(model.state, .notPaired)
        XCTAssertEqual(model.status, "No iPhone paired.")
        XCTAssertNil(model.peerInstallID)
        XCTAssertNil(model.peerDisplayName)
    }

    func testNearbyRefreshExposesStoredPeerNameWithoutReplacingIdentity() throws {
        let suiteName = "scarecrow-mac-pair-\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defer { ScarecrowTestSuite.remove(defaults, suite: suiteName) }
        let keychain = ScarecrowNearbyKeychain(
            service: "com.zerodelta.scarecrow.tests.\(UUID().uuidString)",
            defaults: defaults,
            useVolatileStore: true)
        let identity = ScarecrowInstallIdentity.make()
        let pair = try ScarecrowNearbyPairRecord.make(
            peerInstallID: identity.installID,
            peerDisplayName: "Owner’s iPhone",
            peerPublicIdentity: identity.publicKeyRaw)
        try keychain.savePair(pair)
        defer { try? keychain.removePair(pair.pairID) }
        XCTAssertEqual(try keychain.selectedPair(), pair)
        let model = ScarecrowMacNearbyViewModel(keychain: keychain)
        XCTAssertEqual(model.peerDisplayName, "Owner’s iPhone")
        XCTAssertEqual(model.peerInstallID, identity.installID)
    }

    func testLibraryLocationResolutionPrioritizesEnvironmentAndPersistsStandardLocalPath() throws {
        let home = URL(fileURLWithPath: "/Users/tester")
        XCTAssertEqual(
            ScarecrowMacLibraryLocation.resolve(
                environment: ["SCARECROW_DEFAULT_RECORDINGS_DIR": "/tmp/env/../override"],
                savedPath: "/tmp/saved",
                homeDirectory: home).path,
            "/tmp/override")
        XCTAssertEqual(
            ScarecrowMacLibraryLocation.resolve(environment: [:], savedPath: "/tmp/saved/../library", homeDirectory: home).path,
            "/tmp/library")
        XCTAssertEqual(
            ScarecrowMacLibraryLocation.resolve(environment: [:], savedPath: nil, homeDirectory: home).path,
            "/Users/tester/recordings")
        XCTAssertTrue(ScarecrowMacLibraryLocation.hasEnvironmentOverride(
            environment: ["SCARECROW_DEFAULT_RECORDINGS_DIR": "/tmp/override"]))
        XCTAssertFalse(ScarecrowMacLibraryLocation.hasEnvironmentOverride(environment: [:]))

        let root = try temporaryDirectory(for: self)
        let suiteName = "scarecrow.tests.library-location.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defer {
            ScarecrowTestSuite.remove(defaults, suite: suiteName)
            try? FileManager.default.removeItem(at: root)
        }
        let persisted = try ScarecrowMacLibraryLocation.validateAndPersist(
            root.appendingPathComponent("nested/../library"), defaults: defaults)
        XCTAssertEqual(persisted.path, root.appendingPathComponent("library").path)
        XCTAssertEqual(defaults.string(forKey: ScarecrowMacLibraryLocation.userDefaultsKey), persisted.path)
    }

    func testFolderChangeIsDisabledWhileRecorderHasActiveWorkAndReconnectsWhenIdle() async {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        for state in [ScarecrowBridgeRuntimeState.recording, .paused, .processing] {
            bridge.emit(.init(name: "status", state: state, text: nil, source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
            XCTAssertFalse(model.canChangeRecordingsDirectory)
        }
        bridge.emit(.init(name: "status", state: .idle, text: nil, source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertTrue(model.canChangeRecordingsDirectory)
        let directory = URL(fileURLWithPath: "/tmp/recordings/../new-library")
        await model.reconfigure(recordingsDirectory: directory)
        XCTAssertEqual(bridge.reconfiguredDirectories, ["/tmp/new-library"])
    }

    func testCatalogAndNearbyModelsReconfigureTheirRecordingRoot() throws {
        let first = URL(fileURLWithPath: "/tmp/recordings")
        let selected = URL(fileURLWithPath: "/tmp/recordings/../new-library")
        let catalog = ScarecrowMacRecordingsViewModel(recordingsDirectory: first)
        catalog.reconfigure(recordingsDirectory: selected)
        XCTAssertEqual(catalog.recordingsDirectory.path, "/tmp/new-library")

        let suiteName = "scarecrow-mac-pair-\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defer { ScarecrowTestSuite.remove(defaults, suite: suiteName) }
        let keychain = ScarecrowNearbyKeychain(service: "com.zerodelta.scarecrow.tests.\(UUID().uuidString)", defaults: defaults)
        let nearby = ScarecrowMacNearbyViewModel(keychain: keychain, recordingsDirectory: first)
        nearby.reconfigure(recordingsDirectory: selected)
        XCTAssertEqual(nearby.recordingsDirectory.path, "/tmp/new-library")

        nearby.receive(.receiving)
        XCTAssertTrue(nearby.isTransferActive)
        XCTAssertFalse(nearby.reconfigure(recordingsDirectory: first))
        XCTAssertEqual(nearby.recordingsDirectory.path, "/tmp/new-library")
        nearby.receive(.committed)
        XCTAssertFalse(nearby.isTransferActive)
        XCTAssertTrue(nearby.reconfigure(recordingsDirectory: first))
        XCTAssertEqual(nearby.recordingsDirectory.path, "/tmp/recordings")
    }

    func testCatalogRejectsSameSizeTamperingOfImportedAudio() async throws {
        let root = try temporaryDirectory(for: self)
        defer { try? FileManager.default.removeItem(at: root) }
        let audio = Data("original-audio".utf8)
        let digest = SHA256.hash(data: audio).map { String(format: "%02x", $0) }.joined()
        let made = try SessionManifestDocument.make(
            sessionID: "10000000-0000-4000-8000-0000000000aa",
            chunkSHA256: digest,
            chunkBytes: Int64(audio.count),
            createdAt: Date(timeIntervalSince1970: 1_777_000_400))
        let committed = try await ScarecrowMacCanonicalCommitter(recordingsDirectory: root).commit(
            .init(
                document: made.document,
                manifestDigest: made.manifestDigest,
                audioData: audio,
                eventsData: nil),
            onProgress: { _ in })
        let directory = try XCTUnwrap(committed.receiptURL?.deletingLastPathComponent())
        let audioURL = directory.appendingPathComponent("audio.wav")

        XCTAssertEqual(try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().count, 1)
        try Data("tampered-audio".utf8).write(to: audioURL, options: .atomic)
        XCTAssertEqual(try Data(contentsOf: audioURL).count, audio.count)
        XCTAssertTrue(try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().isEmpty)
    }

    func testShareExporterSanitizesCopyAndRejectsOutsideOrGuardedAssets() throws {
        let root = try temporaryDirectory(for: self).resolvingSymlinksInPath()
        let exports = try temporaryDirectory(for: self).resolvingSymlinksInPath()
        defer {
            try? FileManager.default.removeItem(at: root)
            try? FileManager.default.removeItem(at: exports)
        }
        let session = root.appendingPathComponent("2026-08-29_11-30-00", isDirectory: true)
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        let audio = session.appendingPathComponent("audio.wav")
        // Closed, valid mono PCM WAV: four synthetic samples, no owner audio.
        let bytes = Data([
            82, 73, 70, 70, 44, 0, 0, 0, 87, 65, 86, 69,
            102, 109, 116, 32, 16, 0, 0, 0, 1, 0, 1, 0,
            128, 62, 0, 0, 0, 125, 0, 0, 2, 0, 16, 0,
            100, 97, 116, 97, 8, 0, 0, 0, 9, 8, 7, 6, 5, 4, 3, 2])
        try bytes.write(to: audio)
        try Data().write(to: session.appendingPathComponent("transcript.jsonl"))
        let row = ScarecrowMacRecordingRow(
            id: "2026-08-29_11-30-00",
            canonicalDirectoryName: "2026-08-29_11-30-00",
            displayTitle: "../Quarterly / Review",
            recordedAt: Date(timeIntervalSince1970: 1),
            source: .local,
            byteCount: Int64(bytes.count),
            location: .mac,
            transferBadge: nil,
            enabledActions: Set(ScarecrowMacRecordingRow.Action.allCases),
            audioURL: audio)
        let exporter = ScarecrowMacShareExporter(recordingsDirectory: root, exportDirectory: exports)
        let exported = try exporter.export(row)
        XCTAssertEqual(try Data(contentsOf: exported), bytes)
        XCTAssertFalse(exported.lastPathComponent.contains(".."))
        XCTAssertEqual(try Data(contentsOf: audio), bytes)

        let guarded = ScarecrowMacRecordingRow(
            id: row.id,
            canonicalDirectoryName: row.canonicalDirectoryName,
            recordedAt: row.recordedAt,
            source: row.source,
            byteCount: row.byteCount,
            location: row.location,
            transferBadge: row.transferBadge,
            enabledActions: [],
            audioURL: row.audioURL)
        XCTAssertThrowsError(try exporter.export(guarded))

        let outside = root.deletingLastPathComponent().appendingPathComponent("outside-\(UUID().uuidString).wav")
        try bytes.write(to: outside)
        defer { try? FileManager.default.removeItem(at: outside) }
        let escaped = ScarecrowMacRecordingRow(
            id: row.id,
            canonicalDirectoryName: row.canonicalDirectoryName,
            recordedAt: row.recordedAt,
            source: row.source,
            byteCount: row.byteCount,
            location: row.location,
            transferBadge: row.transferBadge,
            enabledActions: [.shareAudio],
            audioURL: outside)
        XCTAssertThrowsError(try exporter.export(escaped))
    }
}
