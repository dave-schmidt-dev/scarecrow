import AVFoundation
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowMacLibraryStateTests: XCTestCase {
    private func scratch() throws -> URL {
        let root = FileManager.default.temporaryDirectory.resolvingSymlinksInPath().appendingPathComponent("scarecrow-library-test-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: root) }
        return root
    }
    private func syntheticInventory(_ root: URL) throws -> ScarecrowRecordingAudioChannel {
        let session = root.appendingPathComponent("synthetic")
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        for name in ["audio.wav", "audio_seg2.wav", "transcript.jsonl"] { try Data([0]).write(to: session.appendingPathComponent(name)) }
        let inventory = ScarecrowMacRecordingAudioInventory.scan(session: session, libraryRoot: root,
            durationReader: { $0.lastPathComponent == "audio.wav" ? 2 : 3 })
        return try XCTUnwrap(inventory.channels.first)
    }
    func testRelaunchRestoresAndStaleWriteCannotOverwriteNewerState() throws {
        let root = try scratch(); let store = ScarecrowLibraryReadingStateStore(root: root)
        var state = ScarecrowLibraryReadingState(libraryIdentity: store.identity)
        state.selection = "synthetic"; state.query = "Alice"; state.libraryAnchor = "synthetic"
        state.setDetailAnchor("entry2", for: "synthetic"); state.revision = 2
        try store.save(state); XCTAssertEqual(store.load(), state)
        var old = state; old.query = "old"; old.revision = 1; try store.save(old)
        XCTAssertEqual(store.load(), state)
        state.retainExisting([])
        XCTAssertNil(state.selection); XCTAssertNil(state.libraryAnchor); XCTAssertTrue(state.detailAnchors.isEmpty)
        let other = try scratch()
        XCTAssertNotEqual(ScarecrowLibraryReadingStateStore(root: other).identity, store.identity)
        XCTAssertNil(ScarecrowLibraryReadingStateStore(root: other).load().selection)
    }
    func testSegmentClockAndBidirectionalSeeking() throws {
        let channel = try syntheticInventory(scratch())
        XCTAssertEqual(channel.duration, 5)
        XCTAssertEqual(channel.locate(2.5)?.index, 1); XCTAssertEqual(channel.locate(2.5)?.offset, 0.5)
        XCTAssertEqual(channel.locate(1.5)?.index, 0); XCTAssertEqual(channel.locate(1.5)?.offset, 1.5)
        XCTAssertEqual(channel.globalPosition(index: 1, localTime: 0.5), 2.5)
        let unknown = ScarecrowRecordingAudioChannel(name: "mic", segments: [.init(number: 1, url: URL(fileURLWithPath: "/synthetic"), duration: nil)])
        XCTAssertNil(unknown.locate(0)); XCTAssertNil(unknown.duration)
    }
    func testInventoryRefusesMissingDuplicateSymlinkAndIncompleteAssets() throws {
        let root = try scratch(); _ = try syntheticInventory(root); let session = root.appendingPathComponent("synthetic")
        try FileManager.default.moveItem(at: session.appendingPathComponent("audio_seg2.wav"), to: session.appendingPathComponent("audio_seg3.wav"))
        XCTAssertNotNil(ScarecrowMacRecordingAudioInventory.scan(session: session, libraryRoot: root).channels.first?.unavailableReason)
        try FileManager.default.moveItem(at: session.appendingPathComponent("audio_seg3.wav"), to: session.appendingPathComponent("audio_seg2.wav"))
        try Data([1]).write(to: session.appendingPathComponent("audio.flac"))
        XCTAssertNotNil(ScarecrowMacRecordingAudioInventory.scan(session: session, libraryRoot: root).channels.first?.unavailableReason)
        try FileManager.default.removeItem(at: session.appendingPathComponent("audio.flac"))
        try Data().write(to: session.appendingPathComponent("audio.wav.incomplete"))
        XCTAssertNotNil(ScarecrowMacRecordingAudioInventory.scan(session: session, libraryRoot: root).unavailableReason)
        try FileManager.default.removeItem(at: session.appendingPathComponent("audio.wav.incomplete"))
        try FileManager.default.removeItem(at: session.appendingPathComponent("audio_seg2.wav"))
        try FileManager.default.createSymbolicLink(at: session.appendingPathComponent("audio_seg2.wav"), withDestinationURL: session.appendingPathComponent("audio.wav"))
        XCTAssertNotNil(ScarecrowMacRecordingAudioInventory.scan(session: session, libraryRoot: root).channels.first?.unavailableReason)
    }
    func testSequentialPlaybackEOFSeekCancelAndErrorCleanupWithoutAudioDevice() throws {
        let channel = try syntheticInventory(scratch())
        var callbacks: [(Result<Void, Error>) -> Void] = []; var plays: [(Int, Double)] = []; var cancels = 0
        let service = ScarecrowRecordingPlayback(segmentPlayer: { segment, offset, completion in
            plays.append((segment.number, offset)); callbacks.append(completion); return { cancels += 1 }
        })
        service.playVerifiedChannel(channel, recordingID: "synthetic")
        XCTAssertTrue(service.isPlaying); XCTAssertEqual(plays.last?.0, 1)
        callbacks.last?(.success(())); XCTAssertEqual(plays.last?.0, 2); XCTAssertEqual(service.position, 2)
        service.seek(to: 2.5); XCTAssertEqual(plays.last?.0, 2); XCTAssertEqual(plays.last?.1, 0.5)
        service.seek(to: 1); XCTAssertEqual(plays.last?.0, 1); XCTAssertEqual(service.position, 1)
        let stale = callbacks.last!; service.stop(); stale(.success(()))
        XCTAssertNil(service.recordingID); XCTAssertFalse(service.isPlaying); XCTAssertGreaterThan(cancels, 0)
        service.playVerifiedChannel(channel, recordingID: "synthetic")
        callbacks.last?(.failure(CocoaError(.fileReadUnknown))); XCTAssertNotNil(service.error); XCTAssertFalse(service.isPlaying)
        service.playVerifiedChannel(channel, recordingID: "synthetic")
        callbacks.last?(.success(())); callbacks.last?(.success(()))
        XCTAssertEqual(service.position, 5); XCTAssertFalse(service.isPlaying)
    }
    func testSpeakerExcerptsUseIndependentOffsetsAndFenceReplacedCallbacks() throws {
        let channel = try syntheticInventory(scratch())
        var callbacks: [(Result<Void, Error>) -> Void] = []
        var offsets: [Double] = []
        let service = ScarecrowRecordingPlayback(segmentPlayer: { _, offset, completion in
            offsets.append(offset); callbacks.append(completion); return {}
        })
        service.playVerifiedExcerpts(channel, bounds: [(0.5, 1.0), (1.5, 2.5)], recordingID: "synthetic")
        XCTAssertEqual(offsets, [0.5])
        XCTAssertFalse(service.canSeek)
        callbacks[0](.success(()))
        XCTAssertEqual(offsets, [0.5, 1.5])
        let stale = callbacks[1]
        service.stop()
        stale(.success(()))
        XCTAssertFalse(service.isPlaying)
        XCTAssertNil(service.recordingID)
        service.playVerifiedExcerpts(channel, bounds: [(0.5, 3.0), (1.5, 2.5)], recordingID: "synthetic")
        XCTAssertNotNil(service.error)
        XCTAssertFalse(service.isPlaying)
    }

    func testSpeakerSamplePreparationRejectsChangedAudioAndStopsOnReplacement() async throws {
        let root = try scratch()
        let channel = try syntheticInventory(root)
        let segment = try XCTUnwrap(channel.segments.first)
        let range = ScarecrowSpeakerAudioRange(file: segment.url.lastPathComponent, start: 0.25,
            end: 1, duration: 2, byteCount: segment.byteCount,
            modified: try XCTUnwrap(segment.modifiedAt).timeIntervalSince1970)
        let sample = ScarecrowSpeakerAudioSample(isExactQuote: true, ranges: [range])
        var offsets: [Double] = []
        let service = ScarecrowRecordingPlayback(segmentPlayer: { _, offset, _ in
            offsets.append(offset); return {}
        })
        let marker = root.appendingPathComponent("synthetic/.active")
        try JSONSerialization.data(withJSONObject: ["phase": "awaiting-decision", "decision": [
            "request_id": "speaker-test", "kind": "speaker", "context": ["recording_id": "synthetic"]
        ]]).write(to: marker)
        service.playSpeakerSample(sample, recordingID: "synthetic", libraryRoot: root, requestID: "speaker-test")
        XCTAssertTrue(service.isPreparing)
        for _ in 0..<100 where service.isPreparing { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertNil(service.error)
        XCTAssertTrue(service.isPlaying)
        XCTAssertEqual(offsets, [0.25])
        service.stop()
        XCTAssertFalse(service.isPlaying)
        try Data([1, 2]).write(to: segment.url)
        service.playSpeakerSample(sample, recordingID: "synthetic", libraryRoot: root, requestID: "speaker-test")
        for _ in 0..<100 where service.isPreparing { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertNotNil(service.error)
        XCTAssertEqual(offsets, [0.25], "Changed audio must never start playback")
    }

    func testSpeakerRequestCannotReadActiveCaptureOrAnotherDecision() async throws {
        let root = try scratch(); let channel = try syntheticInventory(root)
        let segment = try XCTUnwrap(channel.segments.first)
        let range = ScarecrowSpeakerAudioRange(file: "audio.wav", start: 0, end: 1, duration: 2,
            byteCount: segment.byteCount, modified: try XCTUnwrap(segment.modifiedAt).timeIntervalSince1970)
        let sample = ScarecrowSpeakerAudioSample(isExactQuote: true, ranges: [range])
        let service = ScarecrowRecordingPlayback(segmentPlayer: { _, _, _ in XCTFail("Protected audio played"); return {} })
        let marker = root.appendingPathComponent("synthetic/.active")
        for value: [String: Any] in [[:], ["phase": "compress"], ["phase": "awaiting-decision", "decision": ["request_id": "other", "kind": "speaker"]]] {
            try JSONSerialization.data(withJSONObject: value).write(to: marker)
            service.playSpeakerSample(sample, recordingID: "synthetic", libraryRoot: root, requestID: "speaker-test")
            for _ in 0..<100 where service.isPreparing { try await Task.sleep(for: .milliseconds(10)) }
            XCTAssertNotNil(service.error)
            XCTAssertFalse(service.isPlaying)
        }
    }

    func testRealPlayerEndsEachSilentExcerptAndAdvancesWithoutAnAudioPrompt() async throws {
        let root = try scratch(); _ = try syntheticInventory(root)
        let url = root.appendingPathComponent("synthetic/audio.wav")
        let format = try XCTUnwrap(AVAudioFormat(standardFormatWithSampleRate: 8000, channels: 1))
        let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 16000))
        buffer.frameLength = 16000
        buffer.floatChannelData?.pointee.initialize(repeating: 0, count: 16000)
        do { let file = try AVAudioFile(forWriting: url, settings: format.settings); try file.write(from: buffer) }
        let inventory = ScarecrowMacRecordingAudioInventory.scan(session: url.deletingLastPathComponent(), libraryRoot: root,
                                                                 durationReader: { _ in 2 })
        let segment = try XCTUnwrap(inventory.channels.first?.segments.first)
        var ends: [Double] = []
        let service = ScarecrowRecordingPlayback(playerFactory: { item in
            ends.append(item.forwardPlaybackEndTime.seconds)
            let player = AVPlayer(playerItem: item); player.isMuted = true; return player
        })
        service.playVerifiedExcerpts(.init(name: "speaker", segments: [segment, segment]),
            bounds: [(0.1, 0.3), (0.6, 0.8)], recordingID: "synthetic")
        for _ in 0..<200 where service.isPlaying { try await Task.sleep(for: .milliseconds(20)) }
        XCTAssertEqual(ends, [0.3, 0.8])
        XCTAssertFalse(service.isPlaying, "The real player must stop at the second excerpt boundary")
        service.stop()
        XCTAssertNil(service.recordingID)
    }

    private func row(_ address: String, title: String, state: ScarecrowMacRecordingRow.ProcessingState = .complete,
                     actions: Set<ScarecrowMacRecordingRow.Action> = []) -> ScarecrowMacRecordingRow {
        .init(id: address, canonicalDirectoryName: address, displayTitle: title, recordedAt: Date(timeIntervalSince1970: 0),
              source: .local, byteCount: 1, location: .mac, transferBadge: nil, enabledActions: actions,
              audioURL: URL(fileURLWithPath: "/synthetic/audio.wav"), processingState: state)
    }
    func testVisibleCountTracksAsynchronousSearchAndFilter() async throws {
        let root = try scratch()
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: root, initialRows: [row("alpha", title: "Alpha"), row("beta", title: "Beta")])
        library.configureSearch(operation: { _, _ in
            try await Task.sleep(for: .milliseconds(20))
            return .init(results: [.init(address: "beta", snippet: "Phrase", matchCount: 1, revision: 0)])
        })
        library.search("Phrase")
        XCTAssertEqual(library.matchingCount, 0)
        for _ in 0..<100 where library.isSearching { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertFalse(library.isSearching); XCTAssertEqual(library.matchingCount, 1)
        XCTAssertEqual(library.visibleRows.map(\.canonicalDirectoryName), ["beta"])
        library.filter = .active; XCTAssertEqual(library.matchingCount, 0)
        library.filter = .all; XCTAssertEqual(library.matchingCount, 1)
    }
    func testCountLabelNamesTheFilterAndFollowsIt() throws {
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: try scratch(), initialRows: [
            row("alpha", title: "Alpha"), row("beta", title: "Beta", state: .interrupted),
            row("gamma", title: "Gamma", state: .interruptedRecording), row("delta", title: "Delta", state: .active)])
        XCTAssertEqual(library.matchingCountLabel, "4 recordings")
        library.filter = .interrupted; XCTAssertEqual(library.matchingCountLabel, "Interrupted: 2")
        library.filter = .active; XCTAssertEqual(library.matchingCountLabel, "Active: 1")
        library.filter = .processing; XCTAssertEqual(library.matchingCountLabel, "Processing: 0")
        library.filter = .interrupted; library.search("Gamma")
        XCTAssertEqual(library.matchingCountLabel, "Interrupted: 1")
    }
    func testTrashIsOfferedOnlyForVerifiedCompleteRowsAndExplainsEveryRefusal() {
        let trashable = row("alpha", title: "Alpha", actions: Set(ScarecrowMacRecordingRow.Action.allCases))
        XCTAssertNil(ScarecrowMacRecordingsViewModel.trashUnavailableReason(trashable))
        let unverified = row("beta", title: "Beta")
        XCTAssertEqual(ScarecrowMacRecordingsViewModel.trashUnavailableReason(unverified),
                       "This recording's files could not be verified, so it cannot move to Trash.")
        let states: [ScarecrowMacRecordingRow.ProcessingState] = [.active, .processing, .awaitingDecision, .interrupted,
                                                                  .interruptedRecording, .interruptedRecordingManual]
        for state in states {
            // A stale action set never overrides the live lifecycle state (INV-5).
            let protected = row("p", title: "P", state: state, actions: [.trash])
            let reason = ScarecrowMacRecordingsViewModel.trashUnavailableReason(protected)
            XCTAssertNotNil(reason, "\(state) must refuse Trash")
            XCTAssertFalse(reason?.isEmpty ?? true)
        }
        XCTAssertEqual(ScarecrowMacRecordingsViewModel.trashUnavailableReason(row("a", title: "A", state: .active)),
                       "Recording is in progress. Stop it before moving it to Trash.")
    }
    func testTrashDrainStopsTheRowPlayingWithoutWaitingOnItsOwnLease() async throws {
        let root = try scratch(); let channel = try syntheticInventory(root)
        let playback = ScarecrowRecordingPlayback(segmentPlayer: { _, _, _ in { } })
        playback.playVerifiedChannel(channel, recordingID: "synthetic")
        XCTAssertTrue(playback.isPlaying); XCTAssertEqual(playback.recordingID, "synthetic")
        try await ScarecrowRecordingArchiveOperations.freezeAndDrain(root: root, recordingID: "synthetic",
                                                                     intentID: "intent-library", timeout: 2)
        XCTAssertNil(playback.recordingID); XCTAssertFalse(playback.isPlaying)
        playback.playVerifiedChannel(channel, recordingID: "synthetic")
        XCTAssertNotNil(playback.error, "A fenced recording cannot start playback again")
        XCTAssertFalse(playback.isPlaying)
        try ScarecrowRecordingArchiveOperations.releaseFence(root: root, recordingID: "synthetic", intentID: "intent-library")
    }
    func testModelNavigationAndRelaunchKeepReadingStateAndRemovedRowsClearSelection() async throws {
        let root = try scratch(); let rows = [row("alpha", title: "Alpha")]
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: root, initialRows: rows)
        library.selectRecording("alpha"); library.setLibraryAnchor("alpha"); library.setDetailAnchor("entry2", address: "alpha")
        library.search("Alpha")
        try await Task.sleep(for: .milliseconds(300))
        let restored = ScarecrowMacRecordingsViewModel(recordingsDirectory: root, initialRows: rows)
        XCTAssertEqual(restored.selectedRecording, "alpha"); XCTAssertEqual(restored.query, "Alpha")
        XCTAssertEqual(restored.readingState.detailAnchors["alpha"], "entry2")
        restored.loadRowsOverride = { [] }; restored.refresh()
        for _ in 0..<100 where restored.isRefreshing { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertNil(restored.selectedRecording); XCTAssertTrue(restored.readingState.detailAnchors.isEmpty)
        restored.reconfigure(recordingsDirectory: try scratch())
        XCTAssertNil(restored.selectedRecording); XCTAssertEqual(restored.query, "")
    }

    func testSearchTypingKeepsSpacesWhileEffectiveQueryIsNormalized() async throws {
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: try scratch())
        var received: [String] = []
        library.configureSearch(operation: { query, _ in received.append(query); return .init(results: []) })
        library.search("foo"); library.search(library.query + " ")
        XCTAssertEqual(library.query, "foo ")
        library.search(library.query + "bar ")
        XCTAssertEqual(library.query, "foo bar ")
        for _ in 0..<100 where library.isSearching { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertEqual(received, ["foo bar"])
    }

    func testSelectionSurvivesLoadingAndFailedCatalogUntilSuccessfulPrune() async throws {
        let root = try scratch(); let store = ScarecrowLibraryReadingStateStore(root: root)
        var state = store.load(); state.selection = "alpha"; state.revision = 1; try store.save(state)
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: root)
        library.selectRecording(nil)
        XCTAssertEqual(library.selectedRecording, "alpha")
        library.loadRowsOverride = {
            try await Task.sleep(for: .milliseconds(20)); throw CocoaError(.fileReadUnknown)
        }
        library.refresh(); library.selectRecording(nil)
        for _ in 0..<100 where library.isRefreshing { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertEqual(library.selectedRecording, "alpha")
        XCTAssertEqual(store.load().selection, "alpha")
        library.loadRowsOverride = { [] }; library.refresh()
        for _ in 0..<100 where library.isRefreshing { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertNil(library.selectedRecording)
    }

    func testJustWrittenTabAndAnchorSurviveBound() throws {
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: try scratch())
        for index in 0..<128 { library.setDetailTab("Transcript", address: "z\(index)") }
        library.setDetailTab("Summary", address: "alpha")
        XCTAssertEqual(library.readingState.detailTabs.count, 128)
        XCTAssertEqual(library.readingState.detailTabs["alpha"], "Summary")
        var state = library.readingState
        for index in 0..<128 { state.setDetailAnchor("old", for: "z\(index)") }
        state.setDetailAnchor("latest", for: "alpha")
        XCTAssertEqual(state.detailAnchors.count, 128); XCTAssertEqual(state.detailAnchors["alpha"], "latest")
    }

    func testPendingAnchorsFlushOnSwitchLeavingAndTeardownWithoutStaleOverwrite() async throws {
        let root = try scratch(); let other = try scratch(); let rows = [row("alpha", title: "Alpha")]
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: root, initialRows: rows)
        library.selectRecording("alpha"); library.setDetailAnchor("last-before-switch", address: "alpha")
        library.reconfigure(recordingsDirectory: other)
        let store = ScarecrowLibraryReadingStateStore(root: root)
        for _ in 0..<100 where store.load().detailAnchors["alpha"] == nil { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertEqual(store.load().detailAnchors["alpha"], "last-before-switch")
        var transient: ScarecrowMacRecordingsViewModel? = .init(recordingsDirectory: root, initialRows: rows)
        transient?.setDetailAnchor("last-before-teardown", address: "alpha")
        weak var released = transient; transient = nil
        for _ in 0..<100 where released != nil { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertNil(released); XCTAssertEqual(store.load().detailAnchors["alpha"], "last-before-teardown")
        let stale = ScarecrowMacRecordingsViewModel(recordingsDirectory: root, initialRows: rows)
        stale.setDetailAnchor("must-not-overwrite", address: "alpha")
        var newer = store.load(); newer.revision += 100; newer.setDetailAnchor("newer", for: "alpha"); try store.save(newer)
        stale.flushReadingState()
        try await Task.sleep(for: .milliseconds(200))
        XCTAssertEqual(store.load().detailAnchors["alpha"], "newer")
    }

}
