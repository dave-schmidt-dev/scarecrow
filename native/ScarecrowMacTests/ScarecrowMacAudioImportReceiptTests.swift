import CryptoKit
import Foundation
import XCTest
@testable import ScarecrowMac

/// Generated in-memory WAV fixtures keep receipt verification tests private.
final class ScarecrowMacAudioImportReceiptTests: XCTestCase {
    private var root: URL!

    override func setUpWithError() throws {
        root = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-audio-import-receipt-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(
            at: root,
            withIntermediateDirectories: false,
            attributes: [.posixPermissions: 0o700])
    }

    override func tearDown() {
        if let root { try? FileManager.default.removeItem(at: root) }
    }

    func testPCM16ReceiptVerificationIsCachedForAnUnchangedScan() throws {
        let recordingID = "2026-11-23_12-00-00_audioimport_\(UUID().uuidString.lowercased())"
        let session = root.appendingPathComponent(recordingID, isDirectory: true)
        try FileManager.default.createDirectory(
            at: session,
            withIntermediateDirectories: false,
            attributes: [.posixPermissions: 0o700])
        let audioURL = session.appendingPathComponent("audio_sys.wav")
        try writeMonoPCM16WAV(to: audioURL)
        let audioData = try Data(contentsOf: audioURL)
        let transcriptData = try transcriptBytes()
        try transcriptData.write(to: session.appendingPathComponent("transcript.jsonl"))

        let source = Data("synthetic source identity".utf8)
        let receipt: [String: Any] = [
            "schema_version": 1,
            "origin": "audio-file-import",
            "stage_id": UUID().uuidString.lowercased(),
            "intent_id": UUID().uuidString.lowercased(),
            "intent_digest": digest(Data("synthetic intent".utf8)),
            "recording_id": recordingID,
            "source": [
                "sha256": digest(source),
                "bytes": source.count,
                "format": "wav",
                "verification": "mac-attested",
            ],
            "audio_file": "audio_sys.wav",
            "audio_sha256": digest(audioData),
            "audio_bytes": audioData.count,
            "sample_rate": 16_000,
            "channels": 1,
            "sample_format": "s16le",
            "frames": 16_000,
            "transcript_file": "transcript.jsonl",
            "transcript_sha256": digest(transcriptData),
            "transcript_bytes": transcriptData.count,
            "transcript_entries": 2,
            "transcript_segments": 1,
            "speaker_input": "auto_detect",
        ]
        let receiptData = try JSONSerialization.data(withJSONObject: receipt, options: [.sortedKeys])
        try receiptData.write(to: session.appendingPathComponent("audio_import.json"))

        let first = try XCTUnwrap(ScarecrowMacAudioImportReceipt.loadAndVerify(session: session))
        XCTAssertEqual(first.frames, 16_000)
        XCTAssertEqual(first.audioSHA256, digest(audioData))
        XCTAssertEqual(
            ScarecrowMacAudioImportReceipt.fullVerificationCountForTesting(recordingID: recordingID),
            1)

        let second = try XCTUnwrap(ScarecrowMacAudioImportReceipt.loadAndVerify(session: session))
        XCTAssertEqual(second, first)
        XCTAssertEqual(
            ScarecrowMacAudioImportReceipt.fullVerificationCountForTesting(recordingID: recordingID),
            1,
            "an unchanged rescan should reuse the verified content proof")
    }

    private func writeMonoPCM16WAV(to url: URL) throws {
        let frameCount = 16_000
        let dataBytes = frameCount * MemoryLayout<Int16>.size
        var wav = Data()
        wav.append(contentsOf: "RIFF".utf8)
        wav.appendLittleEndian(UInt32(dataBytes + 36))
        wav.append(contentsOf: "WAVEfmt ".utf8)
        wav.appendLittleEndian(UInt32(16))
        wav.appendLittleEndian(UInt16(1))
        wav.appendLittleEndian(UInt16(1))
        wav.appendLittleEndian(UInt32(16_000))
        wav.appendLittleEndian(UInt32(16_000 * MemoryLayout<Int16>.size))
        wav.appendLittleEndian(UInt16(MemoryLayout<Int16>.size))
        wav.appendLittleEndian(UInt16(16))
        wav.append(contentsOf: "data".utf8)
        wav.appendLittleEndian(UInt32(dataBytes))
        for index in 0..<frameCount {
            let phase = 2 * Double.pi * 440 * Double(index) / 16_000
            wav.appendLittleEndian(UInt16(bitPattern: Int16(sin(phase) * 12_000)))
        }
        XCTAssertEqual(wav.count, dataBytes + 44)
        try wav.write(to: url)
    }

    private func transcriptBytes() throws -> Data {
        let events: [[String: Any]] = [
            ["type": "note", "tag": "SPEAKERS", "text": ""],
            [
                "type": "transcript",
                "source": "sys",
                "text": "synthetic PCM16 phrase",
                "import_audio_range": [
                    "start_frame": 0,
                    "end_frame": 16_000,
                    "precision": "stt_chunk",
                ],
            ],
        ]
        return try events.reduce(into: Data()) { result, event in
            result.append(try JSONSerialization.data(withJSONObject: event, options: [.sortedKeys]))
            result.append(0x0A)
        }
    }

    private func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
}

private extension Data {
    mutating func appendLittleEndian<T: FixedWidthInteger>(_ value: T) {
        var littleEndian = value.littleEndian
        Swift.withUnsafeBytes(of: &littleEndian) { bytes in
            append(contentsOf: bytes)
        }
    }
}
