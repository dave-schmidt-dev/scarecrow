import AppKit
import AVFAudio
import CloudKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

@MainActor
public final class ScarecrowMacNearbyViewModel: ObservableObject {
    public enum State: Equatable { case notPaired, pairing, confirming(String), paired, deniedOrUnavailable(String) }

    @Published public private(set) var state: State = .notPaired
    @Published public private(set) var status = "No iPhone paired."
    @Published public private(set) var pairedAt: Date?
    @Published public private(set) var lastSeenAt: Date?
    @Published public private(set) var peerInstallID: String?
    @Published public private(set) var peerDisplayName: String?
    @Published public private(set) var isTransferActive = false
    private let keychain: ScarecrowNearbyKeychain
    private let pairingServer: ScarecrowNearbyPairingServer
    @Published public private(set) var recordingsDirectory: URL
    private let onRecordingCommitted: @MainActor @Sendable () -> Void
    private var receiver: ScarecrowNearbyReceiver?
    private var approval: CheckedContinuation<Bool, Never>?
    private var foregroundEligible = false

    public init(
        keychain: ScarecrowNearbyKeychain = .init(service: "com.zerodelta.scarecrow.mac.nearby"),
        recordingsDirectory: URL? = nil,
        onRecordingCommitted: @escaping @MainActor @Sendable () -> Void = {}
    ) {
        self.keychain = keychain
        self.pairingServer = ScarecrowNearbyPairingServer(keychain: keychain)
        self.recordingsDirectory = (recordingsDirectory ?? ScarecrowMacLibraryLocation.resolve()).standardizedFileURL
        self.onRecordingCommitted = onRecordingCommitted
        refreshPairState()
    }

    public func setForegroundEligible(_ eligible: Bool) {
        foregroundEligible = eligible
        if !eligible {
            approval?.resume(returning: false); approval = nil
            pairingServer.stop()
        }
        reconcileTransferListener()
    }

    public func startPairing() {
        approval?.resume(returning: false); approval = nil
        receiver?.stop(); receiver = nil
        state = .pairing
        status = "Opening a two-minute pairing window"
        do {
            try pairingServer.start(
                onStatus: { [weak self] message in self?.status = message },
                approval: { [weak self] code in
                    guard let self else { return false }
                    self.state = .confirming(code)
                    return await withCheckedContinuation { self.approval = $0 }
                },
                onPaired: { [weak self] pair in
                    self?.applyPair(pair)
                    self?.reconcileTransferListener()
                })
        } catch {
            state = .deniedOrUnavailable(error.localizedDescription)
            status = error.localizedDescription
        }
    }

    public func confirm() { approval?.resume(returning: true); approval = nil }
    public func deny() { approval?.resume(returning: false); approval = nil }

    public func forget() {
        approval?.resume(returning: false); approval = nil
        pairingServer.stop(); receiver?.stop(); receiver = nil
        if let pairs = try? keychain.loadPairs() { pairs.forEach { ScarecrowNearbyContactStore.remove(pairID: $0.pairID); try? keychain.removePair($0.pairID) } }
        state = .notPaired
        pairedAt = nil
        lastSeenAt = nil
        peerInstallID = nil
        peerDisplayName = nil
        status = "Pair forgotten. Nearby credentials were removed."
    }

    public func refresh() {
        refreshPairState()
    }

    @discardableResult
    public func reconfigure(recordingsDirectory: URL) -> Bool {
        guard !isTransferActive else {
            status = "Wait for the current direct transfer to finish before changing folders."
            return false
        }
        self.recordingsDirectory = recordingsDirectory.standardizedFileURL
        reconcileTransferListener()
        return true
    }

    @_spi(Testing) public func receiveReceiverStatus(_ message: String) {
        switch message {
        case "Authenticating paired iPhone", "Receiving direct recording":
            isTransferActive = true
        case "Ready for direct transfers from the paired iPhone",
             "Direct recording committed",
             "Direct transfer failed; iCloud retry remains available",
             "Direct transfer listener stopped",
             "Direct transfers paused":
            isTransferActive = false
        default:
            break
        }
        status = message
    }

    private func refreshPairState() {
        if let pair = try? keychain.selectedPair() {
            applyPair(pair)
            status = "Paired. Direct listener starts only while Scarecrow is active."
        } else {
            state = .notPaired
            pairedAt = nil
            lastSeenAt = nil
            peerInstallID = nil
            peerDisplayName = nil
            status = "No iPhone paired."
        }
    }

    @_spi(Testing) public func applyPair(_ pair: ScarecrowNearbyPairRecord) {
        state = .paired
        pairedAt = pair.pairedAt
        lastSeenAt = ScarecrowNearbyContactStore.lastSeen(pairID: pair.pairID)
        peerInstallID = pair.peerInstallID
        peerDisplayName = pair.peerDisplayName
    }

    private func reconcileTransferListener() {
        receiver?.stop(); receiver = nil
        guard foregroundEligible, let pair = try? keychain.selectedPair() else {
            if state == .paired { status = "Paired; direct transfers paused while Scarecrow is not active." }
            return
        }
        do {
            let receiver = ScarecrowNearbyReceiver(
                pair: pair,
                identity: try keychain.loadOrCreateIdentity(),
                committer: ScarecrowMacCanonicalCommitter(recordingsDirectory: recordingsDirectory),
                onStatus: { [weak self] message in
                    Task { @MainActor in self?.receiveReceiverStatus(message) }
                },
                onCommitted: { [weak self] in
                    Task { @MainActor in self?.onRecordingCommitted() }
                })
            try receiver.start()
            self.receiver = receiver
        } catch {
            state = .deniedOrUnavailable(error.localizedDescription)
            status = error.localizedDescription
        }
    }
}
