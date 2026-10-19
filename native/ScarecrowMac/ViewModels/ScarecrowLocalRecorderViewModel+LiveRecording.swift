import Foundation

extension ScarecrowLocalRecorderViewModel {
    /// Applies one `recording_live` event through the ordered mirror. Anything
    /// the mirror cannot prove contiguous becomes an explicit resync request.
    func applyLive(_ update: ScarecrowLiveUpdate) {
        // Taken out of the dictionary so the mirror is uniquely referenced and each
        // delta mutates it in place instead of copying every entry.
        // Taking it out and putting back an unchanged mirror is quiet: no revision, memo kept.
        let known = liveMirrors[update.recordingID] != nil
        liveMirrorWriteIsQuiet = true
        var mirror = liveMirrors.removeValue(forKey: update.recordingID)
            ?? ScarecrowLiveMirror(recordingID: update.recordingID, address: update.address ?? update.recordingID)
        liveMirrorWriteIsQuiet = false
        let outcome = mirror.apply(update)
        switch outcome {
        case .duplicate, .stale:
            liveMirrorWriteIsQuiet = true
            if known { liveMirrors[update.recordingID] = mirror }
            liveMirrorWriteIsQuiet = false
            return
        case .rejected(let reason):
            liveNotice = "Live update refused (\(reason)); showing the last accepted transcript."
        case .needsResync, .applied, .addressRebound:
            liveNotice = nil
        }
        liveMirrors[update.recordingID] = mirror
        if case .resyncRequired = mirror.state { requestLiveResync(recordingID: update.recordingID) }
        else { liveResyncInFlight.remove(update.recordingID) }
    }

    /// A new connection cannot vouch for events missed or replayed meanwhile.
    func liveRecordingsReconnected() {
        for id in liveMirrors.keys {
            liveMirrors[id]?.markReconnected()
            requestLiveResync(recordingID: id)
        }
    }

    /// Re-reads the canonical document at the recording's current address. The
    /// publisher's `resync` event supplies the new baseline digests; the read's
    /// complete entry list then replaces the mirror's entries when its
    /// projection digest matches. Until then deltas are held back and the last
    /// accepted entries stay visible.
    func requestLiveResync(recordingID: String) {
        guard let mirror = liveMirrors[recordingID], case .resyncRequired = mirror.state,
              liveResyncInFlight.insert(recordingID).inserted else { return }
        liveResyncRequestLog.append(recordingID)
        let address = mirror.address
        let bridge = bridge
        Task { [weak self] in
            do {
                let (entries, digest) = try await ScarecrowLocalRecorderViewModel.readLiveDocument(bridge: bridge, address: address)
                if let digest { self?.liveMirrors[recordingID]?.adoptDocument(entries: entries, projectionDigest: digest) }
            } catch {
                self?.liveNotice = "Live transcript could not resync: \(error.localizedDescription)"
            }
            self?.liveResyncInFlight.remove(recordingID)
        }
    }

    /// Every canonical entry of the document at `address`, paged under one
    /// revision/source identity, with the projection digest it was read at.
    static func readLiveDocument(bridge: ScarecrowBridgeServing, address: String) async throws
        -> ([ScarecrowLiveEntry], String?) {
        var payload: [String: Any] = ["session_id": address, "cursor": 0, "byte_budget": 120_000]
        var entries: [ScarecrowLiveEntry] = []
        var digest: String?
        for page in 0..<1_000 {
            let response = try await bridge.sendDocumentCommand(
                name: "recording_document", payload: payload, requestID: UUID().uuidString)
            guard response.ok else {
                throw ScarecrowBridgeClientError.commandFailed(response.error ?? "Failed to load document",
                                                               code: response.errorCode)
            }
            let dict = response.payloadDictionary
            guard let raw = dict["entries"] as? [[String: Any]] else { throw ScarecrowBridgeClientError.invalidFrame }
            let pageDigest = dict["projection_digest"] as? String
            if page == 0 { digest = pageDigest } else if pageDigest != digest { throw ScarecrowBridgeClientError.invalidFrame }
            entries += try raw.map(ScarecrowLiveUpdate.decodeEntry)
            guard recordingWireBoolean(dict["has_more"]) == true else { return (entries, digest) }
            guard let next = recordingWireInteger(dict["next_cursor"]), next > (payload["cursor"] as? Int ?? 0)
            else { throw ScarecrowBridgeClientError.invalidFrame }
            payload["cursor"] = next
            payload["expected_revision"] = dict["revision"]
            payload["expected_source_sha256"] = dict["source_sha256"]
        }
        throw ScarecrowBridgeClientError.invalidFrame
    }

    /// Canonical entries for a recording, exactly as the runtime projected them.
    public func liveEntries(for recordingID: String) -> [ScarecrowLiveEntry] {
        liveMirrors[recordingID]?.orderedEntries ?? []
    }

    /// Short owner-facing text when any live stream is out of sync or moved.
    public var liveSyncNotice: String? {
        if liveMirrors.values.contains(where: { $0.state != .live }) {
            return "Live transcript is resyncing"
        }
        return liveNotice
    }
}
