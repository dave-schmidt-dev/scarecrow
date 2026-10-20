import AppKit
import SwiftUI
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

/// Never blocks and never replies: the replay owns every inbound frame.
@MainActor
private final class PostStopBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    private(set) var commands: [String] = []
    private var sequence = 0
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws { commands.append(command) }
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {
        XCTFail("The post-stop replay must not answer a decision")
    }

    /// One runtime event framed as `native_bridge/connection.py` sends it, decoded by the client's parser.
    func emit(_ name: String, state: String, _ payload: [String: Any]) throws {
        sequence += 1
        let frame: [String: Any] = [
            "protocol": ScarecrowBridgeFrameParser.protocolName, "version": ScarecrowBridgeFrameParser.version,
            "type": "event", "sequence": sequence, "event": name, "state": state,
            "timestamp": PostStopWire.startedAt + Double(sequence), "payload": payload]
        let data = try JSONSerialization.data(withJSONObject: frame)
        onEvent?(try XCTUnwrap(ScarecrowBridgeFrameParser.parse(data), "\(name) must decode as an event"))
    }
}

/// Real-shape runtime payloads: `_transition`, `emit_transcript` and `LivePublisher._send`.
/// The address book registers a recording under its folder name, so the stable recording id
/// is the original folder and the rename handoff rebinds only the address.
private enum PostStopWire {
    static let startedAt = 1_791_000_000.0
    static let folder = "2026-10-12_10-00-00"
    static let renamed = "2026-10-12_10-00-00_synthetic-review"
    static let sessionPath = "/synthetic/recordings/\(folder)"
    static let micText = "Synthetic microphone line"
    static let systemText = "Synthetic system line"
    static let nextFolder = "2026-10-12_11-00-00"
    static let nextSessionPath = "/synthetic/recordings/\(nextFolder)"
    static var micEntry: [String: Any] { entry("turn-mic", line: 1, source: "mic", elapsed: 1.5, text: micText) }
    static var systemEntry: [String: Any] { entry("turn-sys", line: 2, source: "sys", elapsed: 3.2, text: systemText) }

    static func state(_ sessionID: String) -> [String: Any] {
        ["session_id": sessionID, "started_at": sessionID.isEmpty ? 0.0 : startedAt]
    }

    static func transcript(_ text: String, source: String, elapsed: Double) -> [String: Any] {
        ["text": text, "source": source, "final": true, "elapsed": elapsed]
    }

    static func entry(_ id: String, line: Int, source: String, elapsed: Double, text: String) -> [String: Any] {
        ["entry_id": id, "line_index": line, "source_digest": "sha256:synthetic-\(line)",
         "entry_type": "transcript", "source": source, "elapsed": elapsed,
         "timestamp": "2026-10-12T10:00:0\(line)", "text": text, "original_text": text,
         "is_modified": false, "is_deleted": false, "run_id": NSNull(), "segment_id": "segment-1",
         "cluster_label": NSNull(), "membership_proven": false]
    }

    /// Delta `seq` appends one entry to a prefix of `seq - 1` accepted entries.
    static func delta(seq: Int, entry: [String: Any], recordingID: String = folder,
                      address: String? = nil) -> [String: Any] {
        ["kind": "delta", "recording_id": recordingID, "address": address ?? recordingID, "seq": seq, "generation": 0,
         "status": "accepted", "count": seq, "prefix_digest": "prefix-\(seq)", "suppressed": [Any](),
         "base_count": seq - 1, "base_prefix_digest": "prefix-\(seq - 1)",
         "delta": ["recording_id": recordingID, "revision": seq,
                   "base_projection_digest": seq == 1 ? NSNull() : "projection-\(seq - 1)" as Any,
                   "projection_digest": "projection-\(seq)", "changed": [entry],
                   "removed": [String](), "truncated": false] as [String: Any]]
    }

    static func rebind(seq: Int) -> [String: Any] {
        ["kind": "rebind", "recording_id": folder, "address": renamed, "seq": seq, "generation": 0]
    }
}

/// Wire replay through Stop into the actual root view at Capture: speaker rows must survive the
/// stop-time rename, and the mic/system lane grid must not take their place.
@MainActor
final class ScarecrowPostStopLayoutTests: XCTestCase {
    private struct Mounted {
        let bridge: PostStopBridge
        let model: ScarecrowLocalRecorderViewModel
        let host: NSView
    }

    private func mount() throws -> Mounted {
        let suite = "ScarecrowPostStop.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defaults.set(true, forKey: "ScarecrowMacSidebarExpanded")
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(suite, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let bridge = PostStopBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        let nearby = ScarecrowMacNearbyViewModel(keychain: ScarecrowNearbyKeychain(
            service: suite, defaults: defaults, useVolatileStore: true), recordingsDirectory: directory)
        let root = ScarecrowMacContentView(model: model, recordingsDirectory: directory,
            componentClient: ScarecrowComponentClient { role, completion in
                completion(.success(.init(role: role, state: .unknown, observedAt: Date(), source: "synthetic post-stop")))
                return {}
            }, componentDraftStorage: defaults, nearbyModel: nearby, initialDestination: .capture)
        let host = NSHostingView(rootView: AnyView(root.defaultAppStorage(defaults)))
        host.frame = NSRect(x: 0, y: 0, width: 1280, height: 800)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        addTeardownBlock { @MainActor in
            window.contentView = nil
            window.close()
            model.disconnect()
            ScarecrowTestSuite.remove(defaults, suite: suite)
            try? FileManager.default.removeItem(at: directory)
        }
        return Mounted(bridge: bridge, model: model, host: host)
    }

    /// Recording with live deltas, Stop (PROCESSING still names the session), the rename's
    /// rebind, then a processing frame whose session path is empty because capture has closed.
    private func replayThroughStop(_ bridge: PostStopBridge) throws {
        try bridge.emit("state", state: "recording", PostStopWire.state(PostStopWire.sessionPath))
        try bridge.emit("transcript", state: "recording",
                        PostStopWire.transcript(PostStopWire.micText, source: "mic", elapsed: 1.5))
        try bridge.emit("recording_live", state: "recording", PostStopWire.delta(seq: 1, entry: PostStopWire.micEntry))
        try bridge.emit("transcript", state: "recording",
                        PostStopWire.transcript(PostStopWire.systemText, source: "sys", elapsed: 3.2))
        try bridge.emit("recording_live", state: "recording", PostStopWire.delta(seq: 2, entry: PostStopWire.systemEntry))
        try bridge.emit("state", state: "processing", PostStopWire.state(PostStopWire.sessionPath))
        try bridge.emit("recording_live", state: "processing", PostStopWire.rebind(seq: 3))
        try bridge.emit("lifecycle", state: "processing", ["action": "capture_closed"])
        try bridge.emit("state", state: "processing", PostStopWire.state(""))
    }

    func testSpeakerRowsSurviveStopRenameAndEmptySessionPath() async throws {
        let sink = installLogSink()
        let mounted = try mount()
        await drain(mounted.host)
        try replayThroughStop(mounted.bridge)
        await drain(mounted.host)

        // A coherent replay: nothing is held for resync, so rows cannot pass on stale state.
        let mirror = try XCTUnwrap(mounted.model.liveMirrors[PostStopWire.folder])
        XCTAssertEqual(mirror.state, .live)
        XCTAssertEqual(mirror.lastSeq, 3)
        XCTAssertEqual(mirror.address, PostStopWire.renamed)
        XCTAssertTrue(mirror.isStale(address: PostStopWire.folder))
        XCTAssertEqual(mounted.model.runtimeState, .processing)
        XCTAssertEqual(mounted.model.transcriptLines.count, 2, "The lane grid has content to fall back to")
        XCTAssertNil(mounted.model.pendingDecision)

        let pixels = try PostStopPixels(mounted.host)
        try pixels.retain(as: "processing-after-rename")
        let mic = try XCTUnwrap(pixels.bounds(of: PostStopPixels.micInk),
                                "The mic speaker row must draw its MIC source tag after Stop")
        // The system line is its own speaker row below the mic row, not a lane column beside it.
        let below = CGRect(x: mic.minX - 40, y: mic.maxY + 2, width: mic.width + 200, height: 160)
        XCTAssertNotNil(pixels.bounds(of: PostStopPixels.systemInk, in: below),
                        "The system speaker row must draw its SYS source tag below the mic row")
        XCTAssertEqual(Self.mirrorWarnings(sink), [], "A coherent stop never loses its mirror")

        // A note between the turns takes the turn layout; the render is retained for review.
        mounted.model.savedAnnotations = [.init(command: "note", text: "Synthetic note", elapsed: 2.0)]
        await drain(mounted.host)
        let noted = try PostStopPixels(mounted.host)
        try noted.retain(as: "processing-with-note")
        XCTAssertNotNil(noted.bounds(of: PostStopPixels.micInk), "A note must not displace the speaker rows")
    }

    /// The next session starts while the last recording's mirror remains: no match until its first
    /// delta is the normal path and must stay quiet.
    func testStopAndNextSessionStartLogNoMirrorWarning() throws {
        let sink = installLogSink()
        let (bridge, model) = makeModel()
        try replayThroughStop(bridge)
        try bridge.emit("state", state: "stopped", PostStopWire.state(""))
        try bridge.emit("state", state: "recording", PostStopWire.state(PostStopWire.nextSessionPath))
        try bridge.emit("transcript", state: "recording",
                        PostStopWire.transcript(PostStopWire.micText, source: "mic", elapsed: 1.5))
        XCTAssertNil(model.captureLiveMirror)
        try bridge.emit("recording_live", state: "recording", PostStopWire.delta(
            seq: 1, entry: PostStopWire.micEntry, recordingID: PostStopWire.nextFolder))
        XCTAssertEqual(model.captureLiveMirror?.recordingID, PostStopWire.nextFolder)
        XCTAssertEqual(Self.mirrorWarnings(sink), [])
    }

    /// Each way an active session's mirrors can fail to resolve is reported once, as counts only.
    func testUnresolvedMirrorWarnsOncePerReasonWithoutIdsOrPaths() throws {
        let sink = installLogSink()
        let mic = PostStopWire.transcript(PostStopWire.micText, source: "mic", elapsed: 1.5)

        let noID = makeModel().bridge
        try noID.emit("state", state: "recording", PostStopWire.state(""))
        try noID.emit("recording_live", state: "recording", PostStopWire.delta(seq: 1, entry: PostStopWire.micEntry))
        try noID.emit("transcript", state: "recording", mic)

        let several = makeModel().bridge
        try several.emit("state", state: "recording", PostStopWire.state(PostStopWire.sessionPath))
        try several.emit("recording_live", state: "recording", PostStopWire.delta(seq: 1, entry: PostStopWire.micEntry))
        try several.emit("recording_live", state: "recording", PostStopWire.delta(
            seq: 1, entry: PostStopWire.systemEntry, recordingID: "synthetic-other", address: PostStopWire.folder))
        try several.emit("transcript", state: "recording", mic)

        let lost = makeModel().bridge
        try lost.emit("state", state: "recording", PostStopWire.state(PostStopWire.sessionPath))
        try lost.emit("recording_live", state: "recording", PostStopWire.delta(seq: 1, entry: PostStopWire.micEntry))
        try lost.emit("state", state: "processing", PostStopWire.state(PostStopWire.nextSessionPath))
        try lost.emit("transcript", state: "processing", mic)

        // Exact messages prove the content-free shape: no folder, path, or entry id.
        XCTAssertEqual(Self.mirrorWarnings(sink), [
            "capture_live_mirror_unresolved reason=no_id mirrors=1 matches=0 state=recording",
            "capture_live_mirror_unresolved reason=several mirrors=2 matches=2 state=recording",
            "capture_live_mirror_unresolved reason=none mirrors=1 matches=0 state=processing",
        ])
    }

    private func makeModel() -> (bridge: PostStopBridge, model: ScarecrowLocalRecorderViewModel) {
        let bridge = PostStopBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        addTeardownBlock { @MainActor in model.disconnect() }
        return (bridge, model)
    }

    private func installLogSink() -> ScarecrowMemoryLogSink {
        let sink = ScarecrowMemoryLogSink()
        ScarecrowLog.shared.replaceSinks([sink])
        addTeardownBlock { ScarecrowLog.shared.replaceSinks([]) }
        return sink
    }

    private static func mirrorWarnings(_ sink: ScarecrowMemoryLogSink) -> [String] {
        sink.records.filter {
            $0.level == .warning && $0.category == ScarecrowLogCategory.bridge
                && $0.message.hasPrefix("capture_live_mirror_unresolved")
        }.map(\.message)
    }

    func testStoppedResetClearsTheSpeakerRows() async throws {
        let mounted = try mount()
        await drain(mounted.host)
        try replayThroughStop(mounted.bridge)
        await drain(mounted.host)
        XCTAssertNotNil(try PostStopPixels(mounted.host).bounds(of: PostStopPixels.micInk))

        // Post-processing completion: STOPPED with the empty path, then its pipeline receipt.
        try mounted.bridge.emit("state", state: "stopped", PostStopWire.state(""))
        try mounted.bridge.emit("pipeline_finished", state: "stopped", [
            "success": true, "error": NSNull(), "summary_skipped": false,
            "processing_skipped": false, "discarded": false])
        try mounted.bridge.emit("lifecycle", state: "stopped", ["action": "stopped"])
        await drain(mounted.host)

        XCTAssertEqual(mounted.model.runtimeState, .stopped)
        XCTAssertNil(mounted.model.captureSpeakerTurns)
        XCTAssertTrue(mounted.model.transcriptLines.isEmpty)
        let pixels = try PostStopPixels(mounted.host)
        try pixels.retain(as: "stopped-reset")
        XCTAssertNil(pixels.bounds(of: PostStopPixels.micInk), "A finished session must not keep its speaker rows")
    }

    /// SwiftUI needs AppKit run-loop turns, not just Task yields, to apply model changes.
    private func drain(_ host: NSView) async {
        let deadline = Date().addingTimeInterval(0.25)
        repeat {
            settle(host)
            try? await Task.sleep(for: .milliseconds(5))
        } while Date() < deadline
        host.layoutSubtreeIfNeeded()
    }

    private func settle(_ host: NSView) {
        host.layoutSubtreeIfNeeded()
        host.window?.displayIfNeeded()
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
    }
}

/// The mounted root drawn offscreen into sRGB bytes; points use a top-left origin.
@MainActor
private struct PostStopPixels {
    typealias Ink = (r: Double, g: Double, b: Double)
    let width: Int
    let height: Int
    let scale: CGFloat
    let bytes: [UInt8]
    let image: CGImage

    /// The MIC tag ink only speaker rows draw; nothing else in Capture uses it.
    static var micInk: Ink { ink(ScarecrowSpeakerTurnRow.sourceColor("mic")) }
    /// The SYS tag ink, composited over the opaque Capture background.
    static var systemInk: Ink { ink(ScarecrowSpeakerTurnRow.sourceColor("sys")) }

    private static func ink(_ color: Color) -> Ink {
        let base = NSColor(Color.scarecrowBackground).usingColorSpace(.sRGB) ?? .black
        guard let value = NSColor(color).usingColorSpace(.sRGB) else { return (0, 0, 0) }
        let alpha = Double(value.alphaComponent)
        func blend(_ top: CGFloat, _ bottom: CGFloat) -> Double { Double(top) * alpha + Double(bottom) * (1 - alpha) }
        return (blend(value.redComponent, base.redComponent), blend(value.greenComponent, base.greenComponent),
                blend(value.blueComponent, base.blueComponent))
    }

    init(_ host: NSView) throws {
        host.layoutSubtreeIfNeeded()
        let rep = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.effectiveAppearance.performAsCurrentDrawingAppearance { host.cacheDisplay(in: host.bounds, to: rep) }
        let image = try XCTUnwrap(rep.cgImage)
        let space = try XCTUnwrap(CGColorSpace(name: CGColorSpace.sRGB))
        var buffer = [UInt8](repeating: 0, count: image.width * image.height * 4)
        let drawn = buffer.withUnsafeMutableBytes { raw -> Bool in
            guard let context = CGContext(data: raw.baseAddress, width: image.width, height: image.height,
                                          bitsPerComponent: 8, bytesPerRow: image.width * 4, space: space,
                                          bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { return false }
            context.draw(image, in: CGRect(x: 0, y: 0, width: image.width, height: image.height))
            return true
        }
        XCTAssertTrue(drawn)
        self.image = image
        width = image.width
        height = image.height
        scale = CGFloat(image.width) / host.bounds.width
        bytes = buffer
    }

    /// Bounds, in points, of pixels within `tolerance` of `ink` inside `region` (whole image when nil).
    func bounds(of ink: Ink, in region: CGRect? = nil, tolerance: Double = 0.08) -> CGRect? {
        let area = region ?? CGRect(x: 0, y: 0, width: CGFloat(width) / scale, height: CGFloat(height) / scale)
        let x0 = max(0, Int(area.minX * scale)), x1 = min(width, Int(area.maxX * scale))
        let y0 = max(0, Int(area.minY * scale)), y1 = min(height, Int(area.maxY * scale))
        guard x1 > x0, y1 > y0 else { return nil }
        let target = [ink.r, ink.g, ink.b].map { $0 * 255 }
        let limit = tolerance * 255
        var minX = x1, minY = y1, maxX = -1, maxY = -1, count = 0
        for y in y0..<y1 {
            for x in x0..<x1 {
                let offset = (y * width + x) * 4
                guard bytes[offset + 3] > 242,
                      abs(Double(bytes[offset]) - target[0]) <= limit,
                      abs(Double(bytes[offset + 1]) - target[1]) <= limit,
                      abs(Double(bytes[offset + 2]) - target[2]) <= limit else { continue }
                count += 1
                minX = min(minX, x); minY = min(minY, y); maxX = max(maxX, x); maxY = max(maxY, y)
            }
        }
        // A few stray edge pixels are antialiasing, not a drawn tag.
        guard count >= 4 else { return nil }
        return CGRect(x: CGFloat(minX) / scale, y: CGFloat(minY) / scale,
                      width: CGFloat(maxX - minX + 1) / scale, height: CGFloat(maxY - minY + 1) / scale)
    }

    /// Writes the offscreen render for review only when the run names an absolute directory.
    func retain(as name: String) throws {
        guard let path = ProcessInfo.processInfo.environment["SCARECROW_POST_STOP_RENDER_DIR"],
              (path as NSString).isAbsolutePath else { return }
        let rep = NSBitmapImageRep(cgImage: image)
        let png = try XCTUnwrap(rep.representation(using: .png, properties: [:]))
        try png.write(to: URL(fileURLWithPath: path).appendingPathComponent("post-stop-\(name).png"), options: .atomic)
    }
}
