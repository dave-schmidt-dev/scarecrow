import CryptoKit
import XCTest
@testable import ScarecrowMac

private func sha(_ data: Data) -> String { ScarecrowVerifiedClip.digest(data) }

/// Synthetic canonical PCM plus the page producer's wire shape; no real bridge, network or audio.
private struct FakeClip {
    let rate: Int, channels: Int, frames: Int
    let data: Data
    var pageBytes = 65_536
    var manifestID = "manifest-1"

    init(rate: Int = 48_000, channels: Int, seconds: Int) {
        self.rate = rate
        self.channels = channels
        frames = rate * seconds
        var bytes = Data(capacity: frames * channels * 4)
        for frame in 0..<frames {
            for channel in 0..<channels {
                let value = Float(sin(Double(frame) * 0.01 * Double(channel + 1)))
                withUnsafeBytes(of: value.bitPattern.littleEndian) { bytes.append(contentsOf: $0) }
            }
        }
        data = bytes
    }

    var snapshotDigest = sha(Data("x".utf8))

    func cursor(_ offset: Int) -> String { sha(Data("\(manifestID):\(offset)".utf8)) }

    func open(id: String, rate overrideRate: Int? = nil, channels overrideChannels: Int? = nil,
              sha256: String? = nil) -> [String: Any] {
        let r = overrideRate ?? rate, c = overrideChannels ?? channels
        return ["clip_request_id": id, "manifest_id": manifestID, "cursor": cursor(0), "offset": 0,
                "expires_in_seconds": 20.0,
                "manifest": ["pcm": ["source_start_frame": 0, "frame_count": frames, "sample_rate": r,
                                     "channels": c, "total_bytes": data.count,
                                     "sha256": sha256 ?? sha(data),
                                     "format": ScarecrowVoiceWire.pcmFormat, "spec": ScarecrowVoiceWire.pcmSpec],
                             "page_bytes": pageBytes, "spec": ScarecrowVoiceWire.transportSpec,
                             "request_id": id, "source_digest": sha(Data("s".utf8)),
                             "snapshot_digest": snapshotDigest, "request_digest": sha(Data("r".utf8))]]
    }

    func page(id: String, offset: Int) -> [String: Any] {
        let end = min(offset + pageBytes, data.count)
        let slice = data.subdata(in: offset..<end)
        return ["clip_request_id": id, "manifest_id": manifestID, "index": offset / pageBytes,
                "offset": offset, "data": slice.base64EncodedString(), "sha256": sha(slice),
                "cursor": cursor(offset), "next_cursor": cursor(end), "complete": end == data.count]
    }
}

@MainActor
private final class VoiceFakeBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var calls: [(name: String, payload: [String: Any])] = []
    /// Returns the response payload for a command, or nil to hang until cancelled.
    var handler: (String, [String: Any], String) -> [String: Any]? = { _, _, _ in [:] }
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}

    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        calls.append((name, payload))
        guard let body = handler(name, payload, requestID) else {
            while !Task.isCancelled { try await Task.sleep(for: .milliseconds(5)) }
            throw CancellationError()
        }
        return ScarecrowRecordingDocumentResponse(
            requestID: requestID, command: name, ok: true, state: "idle",
            payloadData: try JSONSerialization.data(withJSONObject: body))
    }
}

private typealias Outcome = (VoiceFakeBridge, ScarecrowVoiceClient, Result<ScarecrowVerifiedClip, Error>)

@MainActor
final class ScarecrowVoicePlaybackTests: XCTestCase {
    private let clipID = "clip-1"

    private func load(_ clip: FakeClip, tamper: @escaping (inout [String: Any], Int) -> Void = { _, _ in },
                      openBody: [String: Any]? = nil, deadline: TimeInterval = 5,
                      hang: Bool = false) async -> Outcome {
        let bridge = VoiceFakeBridge()
        let id = clipID
        bridge.handler = { name, payload, _ in
            switch name {
            case ScarecrowVoiceWire.openCommand: return openBody ?? clip.open(id: id)
            case ScarecrowVoiceWire.pageCommand:
                if hang { return nil }
                let offset = payload["offset"] as! Int
                var page = clip.page(id: id, offset: offset)
                tamper(&page, offset / clip.pageBytes)
                return page
            default: return ["clip_request_id": id, "cancelled": true]
            }
        }
        let client = ScarecrowVoiceClient(transport: bridge, requestDeadline: deadline, makeRequestID: { id })
        let digest = sha(Data("x".utf8))
        do {
            let value = try await client.load(recordingID: "r", entryID: "e", expectedRevision: 1,
                                              expectedSourceSHA256: digest, snapshotDigest: digest)
            return (bridge, client, .success(value))
        } catch { return (bridge, client, .failure(error)) }
    }

    private func assertRejected(_ outcome: Outcome, file: StaticString = #filePath, line: UInt = #line) {
        guard case .failure = outcome.2 else { return XCTFail("expected rejection", file: file, line: line) }
        XCTAssertFalse(outcome.1.confirmAvailable, file: file, line: line)
        XCTAssertNil(outcome.1.verifiedClip, file: file, line: line)
        XCTAssertTrue(outcome.0.calls.contains { $0.name == ScarecrowVoiceWire.cancelCommand },
                      "failed clips are cancelled", file: file, line: line)
    }

    func testMaxClipsPageAt64KiBAndReassembleToSource() async throws {
        for channels in [1, 2] {
            let clip = FakeClip(channels: channels, seconds: 30)
            let (bridge, client, result) = await load(clip)
            let loaded = try result.get()
            XCTAssertEqual(loaded.sha256, sha(clip.data))
            XCTAssertEqual(loaded.frameCount, clip.frames)
            XCTAssertEqual(loaded.data, clip.data)
            XCTAssertTrue(client.confirmAvailable)
            let pages = bridge.calls.filter { $0.name == ScarecrowVoiceWire.pageCommand }
            XCTAssertEqual(pages.count, (clip.data.count + 65_535) / 65_536)
            for index in 0..<pages.count {
                let page = clip.page(id: clipID, offset: index * 65_536)
                let raw = Data(base64Encoded: page["data"] as! String)!
                XCTAssertLessThanOrEqual(raw.count, 65_536)
                let frame = try JSONSerialization.data(withJSONObject: page)
                XCTAssertLessThan(frame.count, ScarecrowVoiceWire.maxFrameBytes)
            }
        }
    }

    func testTruncatedPageRejected() async {
        let clip = FakeClip(channels: 1, seconds: 1)
        assertRejected(await load(clip, tamper: { page, index in
            guard index == 1 else { return }
            let data = Data(Data(base64Encoded: page["data"] as! String)!.dropLast(4))
            page["data"] = data.base64EncodedString()
            page["sha256"] = sha(data)
        }))
    }

    func testDuplicatePageRejected() async {
        let clip = FakeClip(channels: 1, seconds: 1)
        let id = clipID
        assertRejected(await load(clip, tamper: { page, index in
            if index == 1 { page = clip.page(id: id, offset: 0) }
        }))
    }

    func testOutOfOrderPageRejected() async {
        let clip = FakeClip(channels: 1, seconds: 1)
        assertRejected(await load(clip, tamper: { page, index in
            if index == 1 { page["index"] = 2 }
        }))
        assertRejected(await load(clip, tamper: { page, index in
            if index == 1 { page["offset"] = 3 * 65_536 }
        }))
    }

    func testCrossRequestAndCursorMismatchRejected() async {
        let clip = FakeClip(channels: 1, seconds: 1)
        assertRejected(await load(clip, tamper: { page, index in
            if index == 0 { page["clip_request_id"] = "other-clip" }
        }))
        assertRejected(await load(clip, tamper: { page, index in
            if index == 1 { page["cursor"] = clip.cursor(0) }
        }))
        assertRejected(await load(clip, tamper: { page, index in
            if index == 0 { page["manifest_id"] = "other-manifest" }
        }))
        assertRejected(await load(clip, tamper: { page, index in
            if index == 0 { page["next_cursor"] = "nothex" }
        }))
    }

    func testOversizePageRejected() async {
        let clip = FakeClip(channels: 1, seconds: 1)
        assertRejected(await load(clip, tamper: { page, index in
            guard index == 0 else { return }
            let big = Data(count: 65_536 + 4)
            page["data"] = big.base64EncodedString()
            page["sha256"] = sha(big)
        }))
    }

    func testBadWholeBufferHashRejected() async {
        let clip = FakeClip(channels: 2, seconds: 1)
        assertRejected(await load(clip, openBody: clip.open(id: clipID, sha256: sha(Data("bad".utf8)))))
        // A corrupted page that still matches its own page digest fails the whole-buffer check.
        assertRejected(await load(clip, tamper: { page, index in
            guard index == 0 else { return }
            var data = Data(base64Encoded: page["data"] as! String)!
            data[0] ^= 0xff
            page["data"] = data.base64EncodedString()
            page["sha256"] = sha(data)
        }))
    }

    func testBadRateAndChannelsRejected() async {
        let clip = FakeClip(channels: 1, seconds: 1)
        assertRejected(await load(clip, openBody: clip.open(id: clipID, rate: 22_050)))
        assertRejected(await load(clip, openBody: clip.open(id: clipID, channels: 3)))
        assertRejected(await load(clip, openBody: clip.open(id: clipID, channels: 0)))
    }

    func testOverThirtySecondsRejected() async {
        assertRejected(await load(FakeClip(rate: 16_000, channels: 1, seconds: 31)))
    }

    func testPageDeadlineFailsClosedAndCancels() async {
        let outcome = await load(FakeClip(channels: 1, seconds: 1), deadline: 0.05, hang: true)
        guard case .failure(let error) = outcome.2 else { return XCTFail("expected timeout") }
        XCTAssertEqual(error as? ScarecrowVoiceClipError, .timeout)
        assertRejected(outcome)
    }

    func testSchedulingMatchesCanonicalArtifact() async throws {
        for channels in [1, 2] {
            let clip = FakeClip(channels: channels, seconds: 30)
            let loaded = try await load(clip).2.get()
            let schedule = try ScarecrowVoicePlayback.schedule(for: loaded)
            XCTAssertEqual(schedule.startFrame, 0)
            XCTAssertEqual(schedule.sampleCount, clip.frames)
            XCTAssertEqual(schedule.sha256, sha(clip.data))
            let buffer = try ScarecrowVoicePlayback.makeBuffer(from: loaded)
            XCTAssertFalse(buffer.format.isInterleaved)
            XCTAssertEqual(Int(buffer.format.channelCount), channels)
            XCTAssertEqual(Int(buffer.frameLength), clip.frames)
        }
    }

    func testPlaybackUnavailableWithoutReceiptAndStartsNoEngine() async throws {
        let loaded = try await load(FakeClip(channels: 1, seconds: 1)).2.get()
        for receipt in [nil, "", "anything", "scarecrow.pcm-real-wire.v1:not-a-digest"] as [String?] {
            let player = ScarecrowVoicePlayer(realWireReceipt: receipt)
            XCTAssertEqual(player.play(loaded), .unavailable("pcm-real-wire-receipt-missing"))
        }
    }

    func testManifestForDifferentSnapshotRejected() async {
        var clip = FakeClip(channels: 1, seconds: 1)
        clip.snapshotDigest = sha(Data("other-snapshot".utf8))
        assertRejected(await load(clip))
    }

    func testRealWireReceiptRequiresStructuredDigest() {
        XCTAssertTrue(ScarecrowVoicePlayback.isRealWireReceipt(
            ScarecrowVoicePlayback.realWireReceiptPrefix + sha(Data("receipt".utf8))))
        XCTAssertFalse(ScarecrowVoicePlayback.isRealWireReceipt(sha(Data("receipt".utf8))))
    }

    func testVoiceCommandsRouteAsDocumentResponses() {
        for name in ScarecrowVoiceWire.commands {
            XCTAssertTrue(ScarecrowBridgeFrameParser.documentCommands.contains(name))
            XCTAssertTrue(ScarecrowBridgeFrameParser.isDocumentReply(["type": "response", "command": name]))
        }
    }
}
