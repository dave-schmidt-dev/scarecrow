import AppKit
import AVFAudio
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowLibraryCardStatusTests: XCTestCase {
    private typealias Row = ScarecrowMacRecordingRow
    private typealias AX = ScarecrowHostingAccessibility

    private func writeSilence(to url: URL, seconds: Int) throws {
        let format = try XCTUnwrap(AVAudioFormat(standardFormatWithSampleRate: 8_000, channels: 1))
        let file = try AVAudioFile(forWriting: url, settings: format.settings)
        let second = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 8_000))
        second.frameLength = second.frameCapacity
        try XCTUnwrap(second.floatChannelData)[0].initialize(repeating: 0, count: Int(second.frameLength))
        for _ in 0..<seconds { try file.write(from: second) }
    }

    func testCatalogLengthMatchesLongestParallelAudioFile() throws {
        let root = try temporaryDirectory(for: self).resolvingSymlinksInPath()
        let address = "2026-10-11_10-00-00"
        let session = root.appendingPathComponent(address, isDirectory: true)
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: false)
        try Data(#"{"type":"transcript","text":"synthetic"}"#.utf8)
            .write(to: session.appendingPathComponent("transcript.jsonl"))
        let catalog = ScarecrowMacRecordingCatalog(recordingsDirectory: root)
        // Read after adding each channel so selecting only mic or only system cannot pass.
        for (filename, seconds, label) in [("audio.wav", 5, "0:05"), ("audio_sys.wav", 83, "1:23")] {
            let url = session.appendingPathComponent(filename)
            try writeSilence(to: url, seconds: seconds)
            let audio = try AVAudioFile(forReading: url)
            let measured = Double(audio.length) / audio.processingFormat.sampleRate
            XCTAssertEqual(measured, Double(seconds), accuracy: 0.01)
            let row = try XCTUnwrap(catalog.load().first { $0.id == address })
            XCTAssertEqual(try XCTUnwrap(row.recordedDuration), measured, accuracy: 0.01)
            XCTAssertEqual(row.lengthLabel, label)
            XCTAssertEqual(row.libraryStatusLine, "\(label) · Ready")
        }
    }

    private func row(in root: URL, day: Int = 11, state: Row.ProcessingState,
                     duration: Double?, unavailable: Bool = false, title: String? = nil) -> Row {
        let address = "2026-10-\(day)_10-00-00"
        let url = root.appendingPathComponent(address + "/audio.wav")
        let channel = ScarecrowRecordingAudioChannel(name: "mic", segments: [
            .init(number: 1, url: url, duration: duration)
        ], unavailableReason: unavailable ? "Audio unavailable" : nil)
        let date = Calendar.current.date(from: DateComponents(year: 2026, month: 10, day: day, hour: 10))!
        return Row(id: address, canonicalDirectoryName: address, displayTitle: title, recordedAt: date,
                   source: .local, byteCount: nil, location: .mac, transferBadge: nil, enabledActions: [],
                   audioURL: url, audioInventory: .init(channels: [channel]), processingState: state)
    }

    func testDurationRoundsAndFoldsIntoEachStatus() throws {
        let root = try temporaryDirectory(for: self)
        let processing = row(in: root, state: .processing, duration: 3725)
        XCTAssertEqual(processing.lengthLabel, "1:02:05")
        XCTAssertEqual(processing.libraryStatusLine, "1:02:05 · Processing")
        let pending = row(in: root, state: .awaitingDecision, duration: 3599.6)
        XCTAssertEqual(pending.libraryStatusLine, "1:00:00 · Awaiting a decision")
        for duration: Double? in [nil, 0, -1, .infinity, .nan, 83] {
            let invalid = row(in: root, state: .processing, duration: duration, unavailable: duration == 83)
            XCTAssertNil(invalid.recordedDuration)
            XCTAssertNil(invalid.lengthLabel)
            XCTAssertEqual(invalid.libraryStatusLine, "Processing")
        }
    }

    private func texts(of element: NSObject) -> Set<String> {
        // AX can expose one visible string through both its value and its label.
        Set(["AXValue", "AXLabel", "AXTitle"].compactMap { AX.value(element, $0) as? String })
    }

    func testMountedCardsShowLengthStatusTitleAndDateOnce() async throws {
        let root = try temporaryDirectory(for: self)
        let suite = "ScarecrowLibraryCardStatusTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        let rows = [
            row(in: root, state: .complete, duration: 83),
            row(in: root, day: 12, state: .processing, duration: 5, title: "Planning session"),
            row(in: root, day: 13, state: .awaitingDecision, duration: 137),
            row(in: root, day: 14, state: .interrupted, duration: 199)
        ]
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: root, initialRows: rows, defaults: defaults)
        let bridge = LandingBridge()
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: root)
        let view = ScarecrowRecordingLibraryView(library: library, client: client, autoRefresh: false)
        AX.enable(for: self)
        let bounds = NSRect(x: 0, y: 0, width: 1100, height: 1600)
        let window = NSWindow(contentRect: bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        defer { window.close() }
        let host = NSHostingView(rootView: view.defaultAppStorage(defaults))
        host.frame = bounds
        window.contentView = host
        await AX.drain(host)
        let labels = ["1:23 · Ready", "0:05 · Processing", "2:17 · Awaiting a decision", "3:19 · Processing interrupted"]
        for (row, label) in zip(rows, labels) {
            let found = await AX.element("scarecrow.recordings.status." + row.id, in: host)
            XCTAssertTrue(texts(of: try XCTUnwrap(found)).contains(label), row.id)
            // Scope the count to this card. The library filter also says "Processing".
            let container = await AX.element("scarecrow.recording." + row.id, in: host)
            let content = cardText(try XCTUnwrap(container))
            func count(_ phrase: String) -> Int { content.components(separatedBy: phrase).count - 1 }
            let parts = label.components(separatedBy: " · ")
            for phrase in parts { XCTAssertEqual(count(phrase), 1, "\(row.id) \(phrase)") }
            let date = row.recordedAt.formatted(date: .abbreviated, time: .shortened)
            XCTAssertEqual(count(date), 1, row.id)
            if let title = row.displayTitle { XCTAssertEqual(count(title), 1) }
        }
        try retainRender(host)
    }

    private func cardText(_ card: NSObject) -> String {
        var seen = Set<ObjectIdentifier>()
        func read(_ node: NSObject) -> [String] {
            guard seen.insert(ObjectIdentifier(node)).inserted else { return [] }
            let children = AX.value(node, "accessibilityChildren") as? [NSObject] ?? []
            return Array(texts(of: node)) + children.flatMap { read($0) }
        }
        return read(card).joined(separator: "\n")
    }

    private func retainRender(_ host: NSView) throws {
        guard let path = ProcessInfo.processInfo.environment["SCARECROW_LIBRARY_STATUS_RENDER_DIR"] else { return }
        guard (path as NSString).isAbsolutePath else { return XCTFail("Expected an absolute render directory") }
        let directory = URL(fileURLWithPath: path, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.effectiveAppearance.performAsCurrentDrawingAppearance { host.cacheDisplay(in: host.bounds, to: bitmap) }
        try XCTUnwrap(bitmap.representation(using: .png, properties: [:])).write(
            to: directory.appendingPathComponent("library-card-length-status.png"), options: .atomic)
    }
}
