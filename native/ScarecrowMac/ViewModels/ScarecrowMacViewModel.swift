import AppKit
import AVFAudio
import CloudKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

@MainActor
public final class ScarecrowMacViewModel: ObservableObject {
    public typealias Sleep = @Sendable (TimeInterval) async throws -> Void
    public static let defaultPollInterval: TimeInterval = 3

    @Published public private(set) var status = "Starting iCloud watch"
    @Published public private(set) var transcript = ""
    @Published public private(set) var lastRecordingAt: Date?
    @Published public private(set) var isMonitoring = false
    @Published public private(set) var errorMessage: String?
    @Published public private(set) var progressFraction = 0.0

    private let latestSession: any ScarecrowLatestSessionProviding
    private let coordinator: any ScarecrowMacTranscribing
    private let pollInterval: TimeInterval
    private let sleep: Sleep
    private var monitorTask: Task<Void, Never>?
    private var generation = 0
    private var lastHandledSessionID: String?

    public init(
        latestSession: any ScarecrowLatestSessionProviding,
        coordinator: any ScarecrowMacTranscribing,
        pollInterval: TimeInterval = ScarecrowMacViewModel.defaultPollInterval,
        sleep: @escaping Sleep = ScarecrowMacViewModel.defaultSleep
    ) {
        self.latestSession = latestSession
        self.coordinator = coordinator
        self.pollInterval = max(0.01, pollInterval)
        self.sleep = sleep
    }

    public func startMonitoring() {
        guard monitorTask == nil else { return }
        generation += 1
        let runGeneration = generation
        isMonitoring = true
        status = "Checking iCloud…"
        monitorTask = Task { [weak self] in
            guard let self else { return }
            await self.monitorLoop(generation: runGeneration)
        }
    }

    public func stopMonitoring() {
        generation += 1
        monitorTask?.cancel()
        monitorTask = nil
        isMonitoring = false
        status = "Monitoring paused"
    }

    public func refresh() {
        stopMonitoring()
        startMonitoring()
    }

    private func monitorLoop(generation runGeneration: Int) async {
        defer {
            if generation == runGeneration {
                monitorTask = nil
                isMonitoring = false
            }
        }
        while !Task.isCancelled && generation == runGeneration {
            status = "Checking iCloud…"
            do {
                let pointer = try await latestSession.fetchLatestSession()
                lastRecordingAt = pointer.recordedAt
                if pointer.sessionID != lastHandledSessionID {
                    status = "New recording found"
                    progressFraction = 0
                    let result = try await coordinator.run(
                        sessionID: pointer.sessionID,
                        onProgress: { [weak self] progress in
                            Task { @MainActor in
                                guard let self, self.generation == runGeneration else { return }
                                self.status = progress.message
                                self.progressFraction = progress.fraction
                            }
                        },
                        onTranscript: { _ in })
                    guard generation == runGeneration, !Task.isCancelled else { return }
                    transcript = result.transcript
                    lastHandledSessionID = pointer.sessionID
                }
                errorMessage = nil
                status = "Watching iCloud"
            } catch is CancellationError {
                return
            } catch let error as ScarecrowMacError {
                errorMessage = error.localizedDescription
                status = error == .accountUnavailable ? "iCloud unavailable — retrying" : "Couldn’t check iCloud — retrying"
            } catch {
                errorMessage = error.localizedDescription
                status = "Couldn’t check iCloud — retrying"
            }
            guard generation == runGeneration, !Task.isCancelled else { return }
            status = "Next iCloud check in \(Int(pollInterval.rounded())) seconds"
            do { try await sleep(pollInterval) } catch { return }
        }
    }

    public static let defaultSleep: Sleep = { seconds in
        try await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
    }
}

@MainActor
public final class LiveScarecrowMacAccountProvider: ScarecrowMacAccountProviding {
    private let container: CKContainer

    public init(container: CKContainer = CKContainer(identifier: "iCloud.com.zerodelta.scarecrow.ios")) {
        self.container = container
    }

    public func accountState() async -> ScarecrowMacAccountState {
        do {
            return try await container.accountStatus() == .available ? .available : .unavailable
        } catch {
            return .unavailable
        }
    }
}

@MainActor
public protocol ScarecrowMacMicrophonePermissionProviding: AnyObject {
    var recordingPermission: ScarecrowMacMicrophonePermissionState { get }
    func requestRecordingPermission() async -> Bool
}

public enum ScarecrowMacMicrophonePermissionState: Equatable {
    case allowed
    case notRequested
    case denied

    public var label: String {
        switch self {
        case .allowed: "Allowed"
        case .notRequested: "Not requested"
        case .denied: "Denied"
        }
    }

    public var detail: String {
        switch self {
        case .allowed: "Scarecrow can use this Mac’s microphone."
        case .notRequested: "Allow microphone access before recording."
        case .denied: "Microphone access is off. Allow Scarecrow in System Settings."
        }
    }

    public var symbolName: String {
        switch self {
        case .allowed: "checkmark.circle"
        case .notRequested: "mic.badge.plus"
        case .denied: "mic.slash"
        }
    }
}

@MainActor
public final class LiveScarecrowMacMicrophonePermissionProvider: ScarecrowMacMicrophonePermissionProviding {
    public init() {}

    public var recordingPermission: ScarecrowMacMicrophonePermissionState {
        switch AVAudioApplication.shared.recordPermission {
        case .granted: .allowed
        case .undetermined: .notRequested
        case .denied: .denied
        @unknown default: .denied
        }
    }

    public func requestRecordingPermission() async -> Bool {
        switch recordingPermission {
        case .allowed:
            return true
        case .denied:
            return false
        case .notRequested:
            return await AVAudioApplication.requestRecordPermission()
        }
    }
}
