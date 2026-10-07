import Foundation

extension ScarecrowLocalRecorderViewModel {
    /// Applies one `recording_live` event through the ordered mirror. Anything
    /// the mirror cannot prove contiguous becomes an explicit resync request.
    func applyLive(_ update: ScarecrowLiveUpdate) {
        var mirror = liveMirrors[update.recordingID]
            ?? ScarecrowLiveMirror(recordingID: update.recordingID, address: update.address ?? update.recordingID)
        let outcome = mirror.apply(update)
        switch outcome {
        case .duplicate, .stale:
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
    /// publisher's next `resync` event supplies the new baseline; until then
    /// deltas are held back rather than merged.
    func requestLiveResync(recordingID: String) {
        guard let mirror = liveMirrors[recordingID], case .resyncRequired = mirror.state,
              liveResyncInFlight.insert(recordingID).inserted else { return }
        liveResyncRequestLog.append(recordingID)
        let address = mirror.address
        let bridge = bridge
        Task { [weak self] in
            do {
                _ = try await bridge.sendDocumentCommand(
                    name: "recording_document",
                    payload: ["session_id": address, "cursor": 0, "byte_budget": 120_000],
                    requestID: UUID().uuidString)
            } catch {
                self?.liveNotice = "Live transcript could not resync: \(error.localizedDescription)"
            }
            self?.liveResyncInFlight.remove(recordingID)
        }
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
