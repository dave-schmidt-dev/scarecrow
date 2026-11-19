import AVFoundation
import SwiftUI
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

@MainActor
final class ScarecrowRepairedAudioRefreshTests: XCTestCase {
    func testRepairReloadsOnlyTheAddressedAudioInventory() async throws {
        let root = try temporaryDirectory(for: self).resolvingSymlinksInPath()
        let addresses = ["2026-11-11_10-00-00", "2026-11-11_10-00-01"]
        for address in addresses {
            let session = root.appendingPathComponent(address, isDirectory: true)
            try FileManager.default.createDirectory(at: session, withIntermediateDirectories: false)
            try Data(#"{"type":"transcript","text":"synthetic"}"#.utf8)
                .write(to: session.appendingPathComponent("transcript.jsonl"))
        }
        let catalog = ScarecrowMacRecordingCatalog(recordingsDirectory: root)
        let suite = "ScarecrowRepair.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }
        let library = ScarecrowMacRecordingsViewModel(
            recordingsDirectory: root, initialRows: try catalog.load(), defaults: defaults)

        func inventory(_ address: String) throws -> ScarecrowMacRecordingAudioInventory {
            try XCTUnwrap(library.rows.first { $0.id == address }).audioInventory
        }
        let stale = try addresses.map(inventory)
        for (address, original) in zip(addresses, stale) {
            XCTAssertNotNil(original.unavailableReason)
            let session = root.appendingPathComponent(address, isDirectory: true)
            try writeAudio(to: session.appendingPathComponent("audio.wav"))
            let disk = ScarecrowMacRecordingAudioInventory.scan(session: session, libraryRoot: root)
            XCTAssertGreaterThan(try XCTUnwrap(disk.channels.first?.duration), 0)
        }

        func deliver(_ name: String, sequence: Int) async throws {
            let frame: [String: Any] = [
                "protocol": ScarecrowBridgeFrameParser.protocolName,
                "version": ScarecrowBridgeFrameParser.version, "type": "event",
                "sequence": sequence, "event": name, "state": "stopped",
                "timestamp": Double(sequence), "payload": ["recording_address": addresses[0]]
            ]
            let data = try JSONSerialization.data(withJSONObject: frame)
            let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(data))
            await library.applyBridgeEvent(event)
        }

        try await deliver("pipeline_finished", sequence: 1)
        XCTAssertEqual(try addresses.map(inventory), stale)
        try await deliver("recording_audio_repaired", sequence: 2)
        let repaired = try inventory(addresses[0])
        XCTAssertNil(repaired.unavailableReason)
        XCTAssertGreaterThan(try XCTUnwrap(repaired.channels.first?.duration), 0)
        XCTAssertEqual(try inventory(addresses[1]), stale[1])
    }

    func testRepairEventReachesOnlyTheAddressedRowInTheMountedLibrary() async throws {
        let root = try temporaryDirectory(for: self).resolvingSymlinksInPath()
        let addresses = [LandingWire.folder, LandingWire.otherFolder]
        for address in addresses {
            let session = root.appendingPathComponent(address, isDirectory: true)
            try FileManager.default.createDirectory(at: session, withIntermediateDirectories: false)
            try Data(#"{"type":"transcript","text":"synthetic"}"#.utf8)
                .write(to: session.appendingPathComponent("transcript.jsonl"))
        }

        let suite = "ScarecrowRepair.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        let bridge = LandingBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: root,
            initialRows: try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load(), defaults: defaults)
        let nearby = ScarecrowMacNearbyViewModel(keychain: ScarecrowNearbyKeychain(
            service: suite, defaults: defaults, useVolatileStore: true), recordingsDirectory: root)
        let view = ScarecrowMacContentView(model: model, recordingsDirectory: root,
            componentClient: ScarecrowComponentClient { role, completion in
                completion(.success(.init(role: role, state: .unknown, observedAt: Date(), source: "synthetic repair")))
                return {}
            }, componentDraftStorage: defaults, nearbyModel: nearby, recordingsModel: library,
            initialDestination: .capture)
        let host = NSHostingView(rootView: view.defaultAppStorage(defaults))
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 800),
                              styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer {
            window.contentView = nil
            window.close()
            model.disconnect()
            ScarecrowTestSuite.remove(defaults, suite: suite)
        }
        let harness = ScarecrowLandOnRecordingTests()
        await harness.drain(host)

        func inventory(_ address: String) throws -> ScarecrowMacRecordingAudioInventory {
            try XCTUnwrap(library.rows.first { $0.id == address }).audioInventory
        }
        let otherBefore = try inventory(addresses[1])
        for address in addresses {
            XCTAssertNotNil(try inventory(address).unavailableReason)
            try writeAudio(to: root.appendingPathComponent(address).appendingPathComponent("audio.wav"))
        }
        try bridge.emit("recording_audio_repaired", state: "stopped", ["recording_address": addresses[0]])
        await harness.drain(host)

        let repaired = try inventory(addresses[0])
        XCTAssertNil(repaired.unavailableReason)
        XCTAssertGreaterThan(try XCTUnwrap(repaired.channels.first?.duration), 0)
        XCTAssertEqual(try inventory(addresses[1]), otherBefore)
    }

    private func writeAudio(to url: URL) throws {
        let format = try XCTUnwrap(AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1))
        let file = try AVAudioFile(forWriting: url, settings: format.settings)
        let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 160))
        buffer.frameLength = 160
        try XCTUnwrap(buffer.floatChannelData)[0].initialize(repeating: 0, count: 160)
        try file.write(from: buffer)
    }
}
