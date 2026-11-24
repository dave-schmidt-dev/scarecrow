import CryptoKit
import Foundation
import ScarecrowShared
@testable import ScarecrowiOS
import XCTest

@MainActor
final class ScarecrowSavedLineAudioSliceTests: XCTestCase {
    func testSliceStreamsVerificationAndCleansFailedTemporaryFiles() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("saved-slice-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let audioURL = root.appendingPathComponent("audio.wav")
        let samples = (0..<1_600).map { Int16($0 - 800) }
        try writeWAV(samples, to: audioURL)
        let audioData = try Data(contentsOf: audioURL)
        let detail = ScarecrowSavedRecordingDetail(
            sessionID: "00000000-0000-4000-8000-0000000000e2",
            audioURL: audioURL,
            audioSHA256: digest(audioData),
            audioByteCount: Int64(audioData.count),
            eventsSHA256: nil,
            derivedEventsFileName: nil,
            wavFrameCount: 1_600,
            lines: [],
            isIncomplete: false)
        let range = ScarecrowSavedLineFrameRange(startFrame: 10, endFrame: 30)

        let sliceURL = try ScarecrowSavedLineAudioSlice.prepare(detail: detail, range: range)
        let slice = try Data(contentsOf: sliceURL)
        XCTAssertEqual(try ScarecrowSavedLineTimeline.decodeMono16kFrameCount(wavData: slice), 20)
        XCTAssertEqual(
            try ScarecrowSavedLineTimeline.pcmSlice(
                wavData: slice,
                range: .init(startFrame: 0, endFrame: 20)),
            try ScarecrowSavedLineTimeline.pcmSlice(wavData: audioData, range: range))
        let attributes = try FileManager.default.attributesOfItem(atPath: sliceURL.path)
        XCTAssertEqual((attributes[.posixPermissions] as? NSNumber)?.intValue, 0o600)
        ScarecrowSavedLineAudioSlice.remove(sliceURL)
        XCTAssertFalse(FileManager.default.fileExists(atPath: sliceURL.deletingLastPathComponent().path))

        let hugeRange = ScarecrowSessionEvent.transcriptSegment(
            text: "invalid huge range",
            rangeStartMilliseconds: Int64.max - 1,
            rangeEndMilliseconds: Int64.max,
            captureOffsetMilliseconds: 0,
            commitSequence: 1)
        let hugeLine = try XCTUnwrap(ScarecrowSavedLineTimeline.resolveLines(
            events: [hugeRange], wavFrameCount: 1_600, allowSeek: true).first)
        XCTAssertEqual(hugeLine.seekability, .ambiguous)
        XCTAssertEqual(ScarecrowSavedLineTimeline.frames(fromMilliseconds: .max), .max)

        var changedAudio = audioData
        changedAudio[changedAudio.count - 1] ^= 0xff
        try changedAudio.write(to: audioURL, options: .atomic)
        let before = temporarySliceDirectories()
        XCTAssertThrowsError(try ScarecrowSavedLineAudioSlice.prepare(detail: detail, range: range))
        XCTAssertEqual(temporarySliceDirectories(), before)
    }

    private func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    private func temporarySliceDirectories() -> Set<String> {
        let urls = (try? FileManager.default.contentsOfDirectory(
            at: FileManager.default.temporaryDirectory,
            includingPropertiesForKeys: nil)) ?? []
        return Set(urls.filter { $0.lastPathComponent.hasPrefix("scarecrow-saved-line-") }
            .map(\.lastPathComponent))
    }

    private func writeWAV(_ samples: [Int16], to url: URL) throws {
        let writer = ScarecrowWAVWriter(url: url)
        try writer.open()
        try samples.withUnsafeBufferPointer { try writer.append($0) }
        try writer.closeDurably()
    }
}
