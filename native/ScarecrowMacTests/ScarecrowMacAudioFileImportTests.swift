import AVFAudio
import CryptoKit
import Foundation
import XCTest
@testable import ScarecrowMac

/// Codec fixtures are generated tones, never user recordings.
final class ScarecrowMacAudioFileImportTests: XCTestCase {
    private var root: URL!

    override func setUpWithError() throws {
        root = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-audio-import-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(
            at: root,
            withIntermediateDirectories: false,
            attributes: [.posixPermissions: 0o700])
    }

    override func tearDown() {
        if let root { try? FileManager.default.removeItem(at: root) }
    }

    func testWAVM4AAndMP3DecodeToPrivateCanonicalPCMWithBoundSourceIdentity() throws {
        let wavURL = try writeToneWAV(named: "input.wav", duration: 1.0, sampleRate: 44_100)
        let cases: [(URL, ScarecrowMacAudioImportSourceFormat)] = [
            (wavURL, .wav),
            (try fixture("m4a"), .m4a),
            (try fixture("mp3"), .mp3),
        ]
        let service = ScarecrowMacAudioFileImport()
        let recordings = root.appendingPathComponent("recordings", isDirectory: true)
        let quota = makeQuota()

        for (source, expectedFormat) in cases {
            let originalBytes = try Data(contentsOf: source)
            let stage = try service.stage(
                sourceURL: source,
                recordingsRoot: recordings,
                quota: quota,
                cancellation: ScarecrowMacAudioImportCancellation())
            defer { try? service.discard(stageID: stage.stageID, recordingsRoot: recordings, quota: quota) }

            XCTAssertEqual(stage.sourceFormat, expectedFormat)
            XCTAssertEqual(stage.sourceByteCount, Int64(originalBytes.count))
            XCTAssertEqual(stage.sourceSHA256, digest(originalBytes))
            XCTAssertEqual(stage.sampleRate, 16_000)
            XCTAssertEqual(stage.channels, 1)
            XCTAssertGreaterThan(stage.frameCount, 0)
            XCTAssertLessThanOrEqual(stage.frameCount, ScarecrowMacAudioFileImport.maximumOutputFrames)
            XCTAssertEqual(stage.duration, Double(stage.frameCount) / 16_000, accuracy: 0.000_001)
            XCTAssertEqual(stage.stagedURL.lastPathComponent, stage.stageID.uuidString.lowercased() + ".wav")
            XCTAssertTrue(stage.stagedURL.path.hasPrefix(recordings.appendingPathComponent(".audio_import_inbox").path))
            XCTAssertEqual(try mode(of: stage.stagedURL.deletingLastPathComponent()), 0o700)
            XCTAssertEqual(try mode(of: stage.stagedURL), 0o600)

            let stagedBytes = try Data(contentsOf: stage.stagedURL)
            XCTAssertEqual(stage.byteCount, Int64(stagedBytes.count))
            XCTAssertEqual(stage.audioSHA256, digest(stagedBytes))
            let decoded = try AVAudioFile(
                forReading: stage.stagedURL,
                commonFormat: .pcmFormatInt16,
                interleaved: false)
            XCTAssertEqual(decoded.length, stage.frameCount)
            XCTAssertEqual(decoded.processingFormat.sampleRate, 16_000)
            XCTAssertEqual(decoded.processingFormat.channelCount, 1)
            XCTAssertEqual(try Data(contentsOf: source), originalBytes, "The selected source remains unchanged")

            let buffer = AVAudioPCMBuffer(pcmFormat: decoded.processingFormat, frameCapacity: 4_096)!
            try decoded.read(into: buffer)
            let samples = try XCTUnwrap(buffer.int16ChannelData?[0])
            let peak = (0..<Int(buffer.frameLength)).map { abs(Int(samples[$0])) }.max() ?? 0
            XCTAssertGreaterThan(peak, 0, "The staged PCM contains decoded tone samples")
            try service.discard(stageID: stage.stageID, recordingsRoot: recordings, quota: quota)
        }
        XCTAssertEqual(quota.reservedBytes, 0)
    }

    func testCancellationCleansPartialOutputAndReleasesReservation() throws {
        let source = try writeToneWAV(named: "long-input.wav", duration: 20, sampleRate: 48_000)
        let recordings = root.appendingPathComponent("recordings", isDirectory: true)
        let quota = makeQuota()
        let cancellation = ScarecrowMacAudioImportCancellation()
        let probe = ProgressProbe()
        let service = ScarecrowMacAudioFileImport()

        XCTAssertThrowsError(try service.stage(
            sourceURL: source,
            recordingsRoot: recordings,
            quota: quota,
            cancellation: cancellation,
            progress: { value in
                probe.append(value)
                if value.phase == .decoding, value.framesDecoded > 0 { cancellation.cancel() }
            })) { error in
                XCTAssertEqual(error as? ScarecrowMacAudioFileImportError, .cancelled)
            }
        XCTAssertTrue(probe.values.contains { $0.phase == .decoding && $0.framesDecoded > 0 })
        XCTAssertEqual(quota.reservedBytes, 0)
        let inbox = recordings.appendingPathComponent(".audio_import_inbox", isDirectory: true)
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: inbox.path), [])
    }

    func testQuotaIsHeldUntilStageClaimAndDiscardReleasesIt() throws {
        let source = try writeToneWAV(named: "input.wav", duration: 0.25, sampleRate: 16_000)
        let recordings = root.appendingPathComponent("recordings", isDirectory: true)
        let quota = makeQuota()
        let service = ScarecrowMacAudioFileImport()
        let stage = try service.stage(
            sourceURL: source,
            recordingsRoot: recordings,
            quota: quota,
            cancellation: ScarecrowMacAudioImportCancellation())
        XCTAssertGreaterThan(quota.reservedBytes, 0)
        XCTAssertThrowsError(try service.releaseQuotaReservation(
            stageID: stage.stageID,
            recordingsRoot: recordings,
            quota: quota)) { error in
                XCTAssertEqual(error as? ScarecrowMacAudioFileImportError, .stageStillPresent)
            }
        XCTAssertGreaterThan(quota.reservedBytes, 0)

        try service.discard(stageID: stage.stageID, recordingsRoot: recordings, quota: quota)
        XCTAssertFalse(FileManager.default.fileExists(atPath: stage.stagedURL.path))
        XCTAssertEqual(quota.reservedBytes, 0)
        try service.discard(stageID: stage.stageID, recordingsRoot: recordings, quota: quota)
        XCTAssertEqual(quota.reservedBytes, 0, "Retrying completed cleanup must be idempotent")
    }

    func testClaimConfirmationReleasesQuotaOnlyAfterInboxFileIsGone() throws {
        let source = try writeToneWAV(named: "input.wav", duration: 0.25, sampleRate: 16_000)
        let recordings = root.appendingPathComponent("recordings", isDirectory: true)
        let quota = makeQuota()
        let service = ScarecrowMacAudioFileImport()
        let stage = try service.stage(
            sourceURL: source,
            recordingsRoot: recordings,
            quota: quota,
            cancellation: ScarecrowMacAudioImportCancellation())
        try FileManager.default.removeItem(at: stage.stagedURL)
        try service.releaseQuotaReservation(stageID: stage.stageID, recordingsRoot: recordings, quota: quota)
        XCTAssertEqual(quota.reservedBytes, 0)
    }

    func testPrivateManifestRestoresAStageAndQuotaAfterRelaunch() throws {
        let source = try writeToneWAV(named: "private-source.wav", duration: 0.25, sampleRate: 16_000)
        let recordings = root.appendingPathComponent("recordings", isDirectory: true)
        let originalQuota = makeQuota()
        let originalService = ScarecrowMacAudioFileImport()
        let original = try originalService.stage(
            sourceURL: source,
            recordingsRoot: recordings,
            quota: originalQuota,
            cancellation: ScarecrowMacAudioImportCancellation())
        defer { try? originalService.discard(stageID: original.stageID, recordingsRoot: recordings, quota: originalQuota) }

        let manifestURL = original.stagedURL.deletingPathExtension().appendingPathExtension("json")
        let manifestData = try Data(contentsOf: manifestURL)
        let manifestObject = try XCTUnwrap(JSONSerialization.jsonObject(with: manifestData) as? [String: Any])
        XCTAssertEqual(Set(manifestObject.keys), [
            "schema_version", "stage_id", "source_sha256", "source_bytes", "source_format",
            "audio_sha256", "audio_bytes", "frames", "sample_rate", "channels", "sample_format",
        ])
        XCTAssertFalse(String(decoding: manifestData, as: UTF8.self).contains(source.path))
        XCTAssertEqual(try mode(of: manifestURL), 0o600)

        let recoveredQuota = makeQuota()
        let recoveredService = ScarecrowMacAudioFileImport()
        let recovered = try XCTUnwrap(recoveredService.recoverPendingStages(
            recordingsRoot: recordings, quota: recoveredQuota).first)
        XCTAssertEqual(recovered.stageID, original.stageID)
        XCTAssertEqual(recovered.stagedURL, original.stagedURL)
        XCTAssertEqual(recovered.audioSHA256, original.audioSHA256)
        XCTAssertEqual(recovered.sourceSHA256, original.sourceSHA256)
        XCTAssertEqual(recovered.sourceFormat, original.sourceFormat)
        XCTAssertEqual(recovered.quotaReservationID == original.quotaReservationID, false)
        XCTAssertEqual(recoveredQuota.reservedBytes, original.byteCount)
        try recoveredService.discard(stageID: recovered.stageID, recordingsRoot: recordings, quota: recoveredQuota)
        XCTAssertEqual(recoveredQuota.reservedBytes, 0)
    }

    func testSidecarOnlyRecoveryReconstructsBeginReceiptAndClaimReleaseRemovesSidecar() throws {
        let source = try writeToneWAV(named: "private-source.wav", duration: 0.25, sampleRate: 16_000)
        let recordings = root.appendingPathComponent("recordings", isDirectory: true)
        let originalQuota = makeQuota()
        let originalService = ScarecrowMacAudioFileImport()
        let original = try originalService.stage(
            sourceURL: source,
            recordingsRoot: recordings,
            quota: originalQuota,
            cancellation: ScarecrowMacAudioImportCancellation())
        defer { try? originalService.discard(stageID: original.stageID, recordingsRoot: recordings, quota: originalQuota) }
        try FileManager.default.removeItem(at: original.stagedURL)

        let recoveredQuota = makeQuota()
        let recoveredService = ScarecrowMacAudioFileImport()
        let recovered = try XCTUnwrap(recoveredService.recoverPendingStages(
            recordingsRoot: recordings, quota: recoveredQuota).first)
        XCTAssertEqual(recovered.stageID, original.stageID)
        XCTAssertFalse(FileManager.default.fileExists(atPath: recovered.stagedURL.path))
        XCTAssertEqual(recovered.audioSHA256, original.audioSHA256)
        XCTAssertGreaterThan(recoveredQuota.reservedBytes, 0)

        try recoveredService.releaseQuotaReservation(
            stageID: recovered.stageID, recordingsRoot: recordings, quota: recoveredQuota)
        XCTAssertFalse(FileManager.default.fileExists(atPath: recovered.stagedURL.deletingPathExtension().appendingPathExtension("json").path))
        XCTAssertEqual(recoveredQuota.reservedBytes, 0)
    }

    func testRecoveryRejectsAudioHashMismatchWithoutReservingQuota() throws {
        let source = try writeToneWAV(named: "private-source.wav", duration: 0.25, sampleRate: 16_000)
        let recordings = root.appendingPathComponent("recordings", isDirectory: true)
        let originalQuota = makeQuota()
        let originalService = ScarecrowMacAudioFileImport()
        let stage = try originalService.stage(
            sourceURL: source,
            recordingsRoot: recordings,
            quota: originalQuota,
            cancellation: ScarecrowMacAudioImportCancellation())
        defer { try? originalService.discard(stageID: stage.stageID, recordingsRoot: recordings, quota: originalQuota) }
        var altered = try Data(contentsOf: stage.stagedURL)
        altered[altered.count - 1] ^= 1
        try altered.write(to: stage.stagedURL)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: stage.stagedURL.path)

        let recoveredQuota = makeQuota()
        XCTAssertThrowsError(try ScarecrowMacAudioFileImport().recoverPendingStages(
            recordingsRoot: recordings, quota: recoveredQuota))
        XCTAssertEqual(recoveredQuota.reservedBytes, 0)
    }

    func testDiscardRefusesToDeleteAudioThatNoLongerMatchesItsManifest() throws {
        let source = try writeToneWAV(named: "private-source.wav", duration: 0.25, sampleRate: 16_000)
        let recordings = root.appendingPathComponent("recordings", isDirectory: true)
        let quota = makeQuota()
        let service = ScarecrowMacAudioFileImport()
        let stage = try service.stage(
            sourceURL: source,
            recordingsRoot: recordings,
            quota: quota,
            cancellation: ScarecrowMacAudioImportCancellation())
        var altered = try Data(contentsOf: stage.stagedURL)
        altered[altered.count - 1] ^= 1
        try altered.write(to: stage.stagedURL)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: stage.stagedURL.path)

        XCTAssertThrowsError(try service.discard(
            stageID: stage.stageID, recordingsRoot: recordings, quota: quota))
        XCTAssertTrue(FileManager.default.fileExists(atPath: stage.stagedURL.path))
        XCTAssertGreaterThan(quota.reservedBytes, 0)
    }

    func testUnsupportedExtensionSymlinkAndMismatchedContainerAreRejected() throws {
        let source = try writeToneWAV(named: "input.wav", duration: 0.1, sampleRate: 16_000)
        let mislabeled = root.appendingPathComponent("mislabeled.mp3")
        try FileManager.default.copyItem(at: source, to: mislabeled)
        let unsupported = root.appendingPathComponent("input.aiff")
        try FileManager.default.copyItem(at: source, to: unsupported)
        let symlink = root.appendingPathComponent("linked.wav")
        try FileManager.default.createSymbolicLink(at: symlink, withDestinationURL: source)
        let recordings = root.appendingPathComponent("recordings", isDirectory: true)
        let quota = makeQuota()
        let service = ScarecrowMacAudioFileImport()

        for (url, expectedError) in [
            (unsupported, ScarecrowMacAudioFileImportError.unsupportedFormat),
            (mislabeled, .unsupportedFormat),
            (symlink, .unsafeLocation),
        ] {
            XCTAssertThrowsError(try service.stage(
                sourceURL: url,
                recordingsRoot: recordings,
                quota: quota,
                cancellation: ScarecrowMacAudioImportCancellation())) { error in
                    XCTAssertEqual(error as? ScarecrowMacAudioFileImportError, expectedError)
                }
        }
        XCTAssertEqual(quota.reservedBytes, 0)
        XCTAssertFalse(FileManager.default.fileExists(atPath: recordings.appendingPathComponent(".audio_import_inbox").path))
    }

    func testQuotaRefusalDoesNotCreateInboxOrLeaveReservation() throws {
        let source = try writeToneWAV(named: "input.wav", duration: 0.1, sampleRate: 16_000)
        let recordings = root.appendingPathComponent("recordings", isDirectory: true)
        let quota = ScarecrowMacImportQuota(floorBytes: 1_000) { 1 }

        XCTAssertThrowsError(try ScarecrowMacAudioFileImport().stage(
            sourceURL: source,
            recordingsRoot: recordings,
            quota: quota,
            cancellation: ScarecrowMacAudioImportCancellation()))
        XCTAssertEqual(quota.reservedBytes, 0)
        XCTAssertFalse(FileManager.default.fileExists(atPath: recordings.path))
    }

    private func makeQuota() -> ScarecrowMacImportQuota {
        ScarecrowMacImportQuota(floorBytes: 0) { 64 * 1_024 * 1_024 * 1_024 }
    }

    private func fixture(_ ext: String) throws -> URL {
        try XCTUnwrap(Bundle(for: Self.self).url(
            forResource: "synthetic-tone",
            withExtension: ext,
            subdirectory: "AudioImport"))
    }

    private func writeToneWAV(named name: String, duration: Double, sampleRate: Double) throws -> URL {
        let url = root.appendingPathComponent(name)
        let frames = AVAudioFrameCount(duration * sampleRate)
        let format = AVAudioFormat(
            commonFormat: .pcmFormatInt16,
            sampleRate: sampleRate,
            channels: 2,
            interleaved: false)!
        let writer = try AVAudioFile(forWriting: url, settings: format.settings, commonFormat: .pcmFormatInt16, interleaved: false)
        let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames)!
        buffer.frameLength = frames
        let data = try XCTUnwrap(buffer.int16ChannelData)
        for channel in 0..<2 {
            for frame in 0..<Int(frames) {
                let phase = 2 * Double.pi * 440 * Double(frame) / sampleRate
                let amplitude = channel == 0 ? 12_000.0 : 6_000.0
                data[channel][frame] = Int16(sin(phase) * amplitude)
            }
        }
        try writer.write(from: buffer)
        return url
    }

    private func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    private func mode(of url: URL) throws -> Int {
        let attributes = try FileManager.default.attributesOfItem(atPath: url.path)
        return try XCTUnwrap(attributes[.posixPermissions] as? Int) & 0o777
    }
}

private final class ProgressProbe: @unchecked Sendable {
    private let lock = NSLock()
    private var valuesStorage: [ScarecrowMacAudioImportProgress] = []

    var values: [ScarecrowMacAudioImportProgress] { lock.withLock { valuesStorage } }
    func append(_ value: ScarecrowMacAudioImportProgress) { lock.withLock { valuesStorage.append(value) } }
}
