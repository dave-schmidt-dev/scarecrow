import CryptoKit
import Foundation
import ScarecrowShared

/// Canonical PCM (float32 little-endian interleaved) that passed full verification.
public struct ScarecrowVerifiedClip: Equatable, Sendable {
    public let clipRequestID: String
    public let sampleRate: Int
    public let channels: Int
    public let frameCount: Int
    public let sha256: String
    public let data: Data

    /// Re-verifies every invariant, so a clip value cannot exist unverified.
    init(clipRequestID: String, sampleRate: Int, channels: Int, frameCount: Int,
         sha256: String, data: Data) throws {
        guard ScarecrowVoiceWire.allowedRates.contains(sampleRate) else {
            throw ScarecrowVoiceClipError.invalidManifest("unsupported sample rate")
        }
        guard (1...2).contains(channels) else {
            throw ScarecrowVoiceClipError.invalidManifest("channels must be 1 or 2")
        }
        guard frameCount > 0, frameCount <= ScarecrowVoiceWire.maxSeconds * sampleRate else {
            throw ScarecrowVoiceClipError.invalidManifest("clip exceeds 30 seconds")
        }
        guard data.count == frameCount * 4 * channels else {
            throw ScarecrowVoiceClipError.digestMismatch("total length mismatch")
        }
        guard Self.digest(data) == sha256 else {
            throw ScarecrowVoiceClipError.digestMismatch("whole-buffer SHA-256 mismatch")
        }
        self.clipRequestID = clipRequestID
        self.sampleRate = sampleRate
        self.channels = channels
        self.frameCount = frameCount
        self.sha256 = sha256
        self.data = data
    }

    static func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
}

/// Opens one clip and pulls bounded pages in order through the document command seam.
/// Fails closed: `confirmAvailable` is true only after the whole clip verified.
@MainActor
public final class ScarecrowVoiceClient {
    public private(set) var confirmAvailable = false
    public private(set) var verifiedClip: ScarecrowVerifiedClip?
    public private(set) var activeClipRequestID: String?

    private let transport: any ScarecrowBridgeServing
    private let deadline: TimeInterval
    let makeRequestID: () -> String
    private var confirmsInFlight: [String: Task<ScarecrowVoiceAdmission, Error>] = [:]
    private var clipCleanupTask: Task<Void, Never>?
    private var clipCleanupGeneration = 0

    public init(transport: any ScarecrowBridgeServing, requestDeadline: TimeInterval = 10,
                makeRequestID: @escaping () -> String = { UUID().uuidString }) {
        self.transport = transport
        self.deadline = min(30, max(0.01, requestDeadline))
        self.makeRequestID = makeRequestID
    }

    public func load(recordingID: String, entryID: String, expectedRevision: Int,
                     expectedSourceSHA256: String, snapshotDigest: String) async throws -> ScarecrowVerifiedClip {
        let clipID = try await beginClipRequest()
        confirmAvailable = false
        verifiedClip = nil
        do {
            let open: ScarecrowVoiceOpenPayload = try await request(
                ScarecrowVoiceWire.openCommand, id: clipID,
                payload: ScarecrowVoiceWire.openPayload(
                    recordingID: recordingID, entryID: entryID, expectedRevision: expectedRevision,
                    expectedSourceSHA256: expectedSourceSHA256, snapshotDigest: snapshotDigest))
            let clip = try await pull(open, clipID: clipID, snapshotDigest: snapshotDigest)
            guard activeClipRequestID == clipID else {
                throw ScarecrowVoiceClipError.cancelled
            }
            verifiedClip = clip
            guard await sendCancel(clipID) else {
                throw ScarecrowVoiceClipError.unavailable("voice clip transport could not be released")
            }
            guard activeClipRequestID == clipID else {
                throw ScarecrowVoiceClipError.cancelled
            }
            activeClipRequestID = nil
            confirmAvailable = true
            return clip
        } catch {
            let stillActive = activeClipRequestID == clipID
            if stillActive {
                confirmAvailable = false
                verifiedClip = nil
                activeClipRequestID = nil
                await enqueueCancel(clipID).value
            }
            throw (error is CancellationError) ? ScarecrowVoiceClipError.cancelled : error
        }
    }

    /// Reference-bound clip loader: sends person_id and reference_id, verifying full PCM page proof.
    public func loadReferenceClip(personID: String, referenceID: String) async throws -> ScarecrowVerifiedClip {
        try await loadReferenceResponse(
            personID: personID,
            referenceID: referenceID,
            requireManagedEcho: false
        ).clip
    }

    /// Returns a verified reference clip and a permit tied to the server's full manifest.
    public func loadManagedReferenceClip(
        personID: String,
        referenceID: String
    ) async throws -> ScarecrowManagedVerifiedClip {
        let response = try await loadReferenceResponse(
            personID: personID,
            referenceID: referenceID,
            requireManagedEcho: true
        )
        let manifest = response.open.manifest
        let permit = ScarecrowManagedClipPermit(
            personID: personID,
            referenceID: referenceID,
            clipRequestID: response.clip.clipRequestID,
            manifestID: response.open.manifestID,
            sourceDigest: manifest.sourceDigest,
            snapshotDigest: manifest.snapshotDigest,
            requestDigest: manifest.requestDigest,
            pcmDigest: response.clip.sha256
        )
        guard permit.authorizes(
            response.clip,
            personID: personID,
            referenceID: referenceID
        ) else {
            throw ScarecrowVoiceClipError.pageRejected("managed reference proof is invalid")
        }
        guard activeClipRequestID == nil, verifiedClip == response.clip else {
            throw ScarecrowVoiceClipError.cancelled
        }
        return ScarecrowManagedVerifiedClip(clip: response.clip, permit: permit)
    }

    private func loadReferenceResponse(
        personID: String,
        referenceID: String,
        requireManagedEcho: Bool
    ) async throws -> (clip: ScarecrowVerifiedClip, open: ScarecrowVoiceOpenPayload) {
        let clipID = try await beginClipRequest()
        confirmAvailable = false
        verifiedClip = nil
        do {
            let open: ScarecrowVoiceOpenPayload = try await request(
                ScarecrowVoiceWire.openCommand, id: clipID,
                payload: ScarecrowVoiceWire.referenceOpenPayload(personID: personID, referenceID: referenceID))
            if requireManagedEcho {
                guard open.personID == personID, open.referenceID == referenceID else {
                    throw ScarecrowVoiceClipError.pageRejected("reference response does not match request")
                }
            }
            let clip = try await pull(open, clipID: clipID, snapshotDigest: open.manifest.snapshotDigest)
            guard activeClipRequestID == clipID else {
                throw ScarecrowVoiceClipError.cancelled
            }
            verifiedClip = clip
            guard await sendCancel(clipID) else {
                throw ScarecrowVoiceClipError.unavailable("voice clip transport could not be released")
            }
            guard activeClipRequestID == clipID else {
                throw ScarecrowVoiceClipError.cancelled
            }
            activeClipRequestID = nil
            confirmAvailable = true
            return (clip, open)
        } catch {
            let stillActive = activeClipRequestID == clipID
            if stillActive {
                confirmAvailable = false
                verifiedClip = nil
                activeClipRequestID = nil
                await enqueueCancel(clipID).value
            }
            throw (error is CancellationError) ? ScarecrowVoiceClipError.cancelled : error
        }
    }

    /// Best-effort backend cancel of the active clip; the local state is cleared first.
    public func cancel() async {
        if let id = clearActiveClip() {
            await enqueueCancel(id).value
        }
    }

    /// Immediately invalidates the current clip so a late page cannot be played.
    @discardableResult
    public func cancelActiveClip() -> String? {
        let id = clearActiveClip()
        if let id {
            _ = enqueueCancel(id)
        }
        return id
    }

    private func beginClipRequest() async throws -> String {
        while let cleanup = clipCleanupTask {
            await cleanup.value
        }
        guard activeClipRequestID == nil else {
            throw ScarecrowVoiceClipError.unavailable("another voice clip request is still active")
        }
        let id = makeRequestID()
        activeClipRequestID = id
        return id
    }

    private func enqueueCancel(_ clipID: String) -> Task<Void, Never> {
        clipCleanupGeneration &+= 1
        let generation = clipCleanupGeneration
        let previous = clipCleanupTask
        let task = Task { @MainActor [weak self] in
            await previous?.value
            await self?.sendCancel(clipID)
            guard let self, self.clipCleanupGeneration == generation else { return }
            self.clipCleanupTask = nil
        }
        clipCleanupTask = task
        return task
    }

    private func clearActiveClip() -> String? {
        let id = activeClipRequestID
        activeClipRequestID = nil
        confirmAvailable = false
        verifiedClip = nil
        return id
    }

    // MARK: - Isolated inference jobs and pending references

    /// Enqueues one exact-excerpt job. `.unavailable` means no trusted source artifact exists yet.
    public func submitInference(recordingID: String, entryID: String, expectedRevision: Int,
                                expectedSourceSHA256: String,
                                snapshotDigest: String) async throws -> ScarecrowVoiceSubmitPayload {
        try await request(ScarecrowVoiceWire.submitCommand, id: makeRequestID(),
                          payload: ScarecrowVoiceWire.submitPayload(
                            recordingID: recordingID, entryID: entryID, expectedRevision: expectedRevision,
                            expectedSourceSHA256: expectedSourceSHA256, snapshotDigest: snapshotDigest))
    }

    public func inferenceStatus() async throws -> ScarecrowVoiceInferenceStatus {
        try await request(ScarecrowVoiceWire.statusCommand, id: makeRequestID(), payload: [:])
    }

    public func cancelInference(jobID: String) async throws -> ScarecrowVoiceInferenceCancelPayload {
        try await request(ScarecrowVoiceWire.inferenceCancelCommand, id: makeRequestID(),
                          payload: ScarecrowVoiceWire.inferenceCancelPayload(jobID: jobID))
    }

    public func stopInference() async throws -> ScarecrowVoiceInferenceStopPayload {
        try await request(ScarecrowVoiceWire.stopCommand, id: makeRequestID(), payload: [:])
    }

    public func readReferences() async throws -> ScarecrowVoiceReferenceSnapshot {
        try await request(ScarecrowVoiceWire.referenceCommand, id: makeRequestID(),
                          payload: ScarecrowVoiceWire.referenceReadPayload())
    }

    /// Explicit confirmation only. Concurrent identical confirms share one request, and the service
    /// creates at most one pending reference per label, so a repeat reports `alreadyPending`.
    /// The result is `.pending` only when a reference exists; `.unavailable` keeps just the name.
    public func confirmReference(label: String, name: String, rememberOn: Bool, confirmed: Bool,
                                 jobID: String?) async throws -> ScarecrowVoiceAdmission {
        let key = "\(label)\u{0}\(name)\u{0}\(rememberOn)\u{0}\(confirmed)\u{0}\(jobID ?? "")"
        if let running = confirmsInFlight[key] { return try await running.value }
        let task = Task { @MainActor [self] () throws -> ScarecrowVoiceAdmission in
            let payload: ScarecrowVoiceConfirmPayload = try await request(
                ScarecrowVoiceWire.referenceCommand, id: makeRequestID(),
                payload: ScarecrowVoiceWire.referenceConfirmPayload(
                    label: label, name: name, rememberOn: rememberOn, confirmed: confirmed, jobID: jobID))
            guard payload.label == label, payload.schema == "voice_reference_confirm_v1" else {
                throw ScarecrowVoiceClipError.pageRejected("confirm response does not match request")
            }
            return ScarecrowVoiceAdmission.from(payload)
        }
        confirmsInFlight[key] = task
        defer { confirmsInFlight[key] = nil }
        return try await task.value
    }

    private func sendCancel(_ clipID: String) async -> Bool {
        guard let response: ScarecrowVoiceCancelPayload = try? await request(
            ScarecrowVoiceWire.cancelCommand,
            id: makeRequestID(),
            payload: ScarecrowVoiceWire.cancelPayload(clipRequestID: clipID)
        ) else {
            return false
        }
        return response.clipRequestID == clipID && response.cancelled
    }

    private func pull(_ open: ScarecrowVoiceOpenPayload, clipID: String,
                      snapshotDigest: String) async throws -> ScarecrowVerifiedClip {
        let manifest = open.manifest
        let pcm = manifest.pcm
        try validate(open, clipID: clipID)
        // The manifest must be bound to the snapshot this request named. source_digest is the
        // producer's audio-artifact hash, which the client cannot know in advance.
        guard manifest.snapshotDigest == snapshotDigest,
              ScarecrowHex.isLowercaseSHA256(manifest.sourceDigest),
              ScarecrowHex.isLowercaseSHA256(manifest.requestDigest) else {
            throw ScarecrowVoiceClipError.invalidManifest("manifest not bound to requested snapshot")
        }
        let pageCount = (pcm.totalBytes + manifest.pageBytes - 1) / manifest.pageBytes
        var buffer = Data()
        buffer.reserveCapacity(pcm.totalBytes)
        var cursor = open.cursor
        for index in 0..<pageCount {
            guard activeClipRequestID == clipID else { throw ScarecrowVoiceClipError.cancelled }
            let offset = buffer.count
            let page: ScarecrowVoicePagePayload = try await request(
                ScarecrowVoiceWire.pageCommand, id: makeRequestID(),
                payload: ScarecrowVoiceWire.pagePayload(clipRequestID: clipID, offset: offset, cursor: cursor))
            guard activeClipRequestID == clipID else { throw ScarecrowVoiceClipError.cancelled }
            let data = try verify(page, open: open, clipID: clipID, index: index, offset: offset, cursor: cursor)
            buffer.append(data)
            cursor = page.nextCursor
        }
        guard buffer.count == pcm.totalBytes else {
            throw ScarecrowVoiceClipError.digestMismatch("total length mismatch")
        }
        return try ScarecrowVerifiedClip(
            clipRequestID: clipID, sampleRate: pcm.sampleRate, channels: pcm.channels,
            frameCount: pcm.frameCount, sha256: pcm.sha256, data: buffer)
    }

    private func validate(_ open: ScarecrowVoiceOpenPayload, clipID: String) throws {
        let m = open.manifest, pcm = m.pcm
        func bad(_ why: String) -> ScarecrowVoiceClipError { .invalidManifest(why) }
        guard open.clipRequestID == clipID, m.requestID == clipID else { throw bad("clip request mismatch") }
        guard m.spec == ScarecrowVoiceWire.transportSpec else { throw bad("unsupported transport spec") }
        guard pcm.spec == ScarecrowVoiceWire.pcmSpec, pcm.format == ScarecrowVoiceWire.pcmFormat else {
            throw bad("unsupported PCM format")
        }
        guard ScarecrowVoiceWire.allowedRates.contains(pcm.sampleRate) else { throw bad("unsupported sample rate") }
        guard (1...2).contains(pcm.channels) else { throw bad("channels must be 1 or 2") }
        guard pcm.frameCount > 0, pcm.frameCount <= ScarecrowVoiceWire.maxSeconds * pcm.sampleRate else {
            throw bad("clip exceeds 30 seconds")
        }
        guard pcm.totalBytes == pcm.frameCount * pcm.bytesPerFrame else { throw bad("total length mismatch") }
        guard ScarecrowHex.isLowercaseSHA256(pcm.sha256), ScarecrowHex.isLowercaseSHA256(open.cursor) else {
            throw bad("expected lowercase SHA-256 values")
        }
        guard m.pageBytes > 0, m.pageBytes <= ScarecrowVoiceWire.maxPageBytes,
              m.pageBytes % pcm.bytesPerFrame == 0 else { throw bad("page size must be bounded and frame aligned") }
        guard open.offset == 0, !open.manifestID.isEmpty else { throw bad("open must start at offset 0") }
    }

    private func verify(_ page: ScarecrowVoicePagePayload, open: ScarecrowVoiceOpenPayload,
                        clipID: String, index: Int, offset: Int, cursor: String) throws -> Data {
        func reject(_ why: String) -> ScarecrowVoiceClipError { .pageRejected(why) }
        let manifest = open.manifest
        guard page.clipRequestID == clipID else { throw reject("cross-request page") }
        guard page.manifestID == open.manifestID else { throw reject("manifest mismatch") }
        guard page.index == index, page.offset == offset else { throw reject("duplicate, skipped or out-of-order page") }
        guard page.cursor == cursor else { throw reject("cursor mismatch") }
        guard ScarecrowHex.isLowercaseSHA256(page.nextCursor), ScarecrowHex.isLowercaseSHA256(page.sha256) else {
            throw reject("malformed cursor or digest")
        }
        // Bound the encoded size before decoding: base64 of 64 KiB is at most 87,384 characters.
        guard page.data.utf8.count <= 4 * ((ScarecrowVoiceWire.maxPageBytes + 2) / 3) else {
            throw reject("page larger than 64 KiB")
        }
        guard let data = Data(base64Encoded: page.data) else { throw reject("invalid base64 payload") }
        guard data.count <= ScarecrowVoiceWire.maxPageBytes, data.count <= manifest.pageBytes else {
            throw reject("page larger than 64 KiB")
        }
        let expected = min(manifest.pageBytes, manifest.pcm.totalBytes - offset)
        guard data.count == expected else { throw reject("truncated or wrong-size page") }
        guard data.count % manifest.pcm.bytesPerFrame == 0 else { throw reject("page is not frame aligned") }
        guard ScarecrowVerifiedClip.digest(data) == page.sha256 else { throw reject("page digest mismatch") }
        let last = offset + data.count == manifest.pcm.totalBytes
        guard page.complete == last else { throw reject("completion flag mismatch") }
        return data
    }

    func request<T: Decodable>(
        _ name: String,
        id: String,
        payload: [String: Any],
        timeout: TimeInterval? = nil
    ) async throws -> T {
        let response = try await send(name, id: id, payload: payload, timeout: timeout)
        guard response.requestID == id, response.command == name else {
            throw ScarecrowVoiceClipError.pageRejected("response does not match request")
        }
        guard response.ok else {
            if response.errorCode == "unavailable" {
                throw ScarecrowVoiceClipError.unavailable(response.error ?? "voice service unavailable")
            }
            throw ScarecrowVoiceClipError.remote(response.error ?? response.errorCode ?? "voice clip request failed")
        }
        do { return try JSONDecoder().decode(T.self, from: response.payloadData) }
        catch { throw ScarecrowVoiceClipError.pageRejected("malformed \(name) payload") }
    }

    /// One bounded request: the deadline cancels the in-flight transport call.
    private func send(
        _ name: String,
        id: String,
        payload: [String: Any],
        timeout: TimeInterval? = nil
    ) async throws -> ScarecrowRecordingDocumentResponse {
        let transport = self.transport
        let deadline = min(600, max(0.01, timeout ?? self.deadline))
        let work = Task { @MainActor in
            try await transport.sendDocumentCommand(
                name: name,
                payload: payload,
                requestID: id,
                timeout: deadline
            )
        }
        let timedOut = TimedOutFlag()
        let timer = Task { @MainActor in
            try? await Task.sleep(for: .seconds(deadline))
            guard !Task.isCancelled else { return }
            timedOut.value = true
            work.cancel()
        }
        defer { timer.cancel() }
        do {
            return try await withTaskCancellationHandler(operation: { try await work.value },
                                                         onCancel: { work.cancel() })
        } catch {
            if timedOut.value { throw ScarecrowVoiceClipError.timeout }
            throw error
        }
    }
}

@MainActor
private final class TimedOutFlag { var value = false }
