import AppKit
import AVFAudio
import CryptoKit
import Darwin
import Foundation
import SwiftUI
@_spi(Testing) import ScarecrowShared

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
    private let resultPages: (any ScarecrowNearbyResultPageProviding)?
    @Published public private(set) var recordingsDirectory: URL
    private let onRecordingCommitted: @MainActor @Sendable () -> Void
    private let onImportPublished: @MainActor @Sendable (ScarecrowMacCanonicalCommitResult) -> Void
    private var receiver: ScarecrowNearbyReceiver?
    /// One aggregate disk reservation ledger that outlives receiver restarts.
    var importQuota: ScarecrowMacImportQuota
    private var approval: CheckedContinuation<Bool, Never>?
    private var foregroundEligible = false

    public init(
        keychain: ScarecrowNearbyKeychain = ScarecrowMacNearbyViewModel.defaultKeychain(),
        recordingsDirectory: URL? = nil,
        importQuota: ScarecrowMacImportQuota? = nil,
        onRecordingCommitted: @escaping @MainActor @Sendable () -> Void = {},
        onImportPublished: @escaping @MainActor @Sendable (ScarecrowMacCanonicalCommitResult) -> Void = { _ in },
        resultPages: (any ScarecrowNearbyResultPageProviding)? = nil
    ) {
        self.keychain = keychain
        self.pairingServer = ScarecrowNearbyPairingServer(keychain: keychain)
        self.resultPages = resultPages
        let directory = (recordingsDirectory ?? ScarecrowMacLibraryLocation.resolve()).standardizedFileURL
        self.recordingsDirectory = directory
        self.importQuota = importQuota ?? ScarecrowMacImportQuota(recordingsDirectory: directory)
        self.onRecordingCommitted = onRecordingCommitted
        self.onImportPublished = onImportPublished
        refreshPairState()
    }

    /// The app's pairing Keychain. Under XCTest it is an in-memory store, so a
    /// test host never reads the installed app's item and triggers an access prompt.
    nonisolated public static func defaultKeychain(
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> ScarecrowNearbyKeychain {
        let service = "com.zerodelta.scarecrow.mac.nearby"
        guard environment["XCTestConfigurationFilePath"] != nil || NSClassFromString("XCTestCase") != nil
        else { return .init(service: service) }
        return .init(service: "\(service).xctest", defaults: .standard, useVolatileStore: true)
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
    public func reconfigure(
        recordingsDirectory: URL,
        importQuota: ScarecrowMacImportQuota? = nil
    ) -> Bool {
        guard !isTransferActive else {
            status = "Wait for the current direct transfer to finish before changing folders."
            return false
        }
        self.recordingsDirectory = recordingsDirectory.standardizedFileURL
        self.importQuota = importQuota ?? ScarecrowMacImportQuota(recordingsDirectory: self.recordingsDirectory)
        reconcileTransferListener()
        return true
    }

    /// Applies a receiver event. Transfer activity follows the event case.
    @_spi(Testing) public func receive(_ event: ScarecrowNearbyReceiverEvent) {
        if let active = event.transferActivity { isTransferActive = active }
        status = event.statusText
    }

    /// Shows a status note that is not a receiver event. It never changes
    /// transfer activity.
    @_spi(Testing) public func receiveReceiverStatus(_ message: String) {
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
            let resultsProvider = resultPages.map { pages in
                ScarecrowNearbyResultsProvider(
                    recordingsDirectory: recordingsDirectory,
                    pairID: pair.pairID,
                    pages: pages,
                    fence: { [weak self] in
                        guard let self else { return false }
                        return self.foregroundEligible
                            && (try? self.keychain.selectedPair())?.pairID == pair.pairID
                    })
            }
            let receiver = ScarecrowNearbyReceiver(
                pair: pair,
                identity: try keychain.loadOrCreateIdentity(),
                committer: ScarecrowMacCanonicalCommitter(recordingsDirectory: recordingsDirectory),
                quota: importQuota,
                resultsProvider: resultsProvider,
                onStatus: { [weak self] event in
                    Task { @MainActor in self?.receive(event) }
                },
                onCommitted: { [weak self] in
                    Task { @MainActor in self?.onRecordingCommitted() }
                },
                onPublished: { [weak self] result in
                    Task { @MainActor in self?.onImportPublished(result) }
                })
            try receiver.start()
            self.receiver = receiver
        } catch {
            state = .deniedOrUnavailable(error.localizedDescription)
            status = error.localizedDescription
        }
    }
}
