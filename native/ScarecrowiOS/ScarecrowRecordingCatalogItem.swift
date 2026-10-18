import Foundation
import ScarecrowShared

public enum ScarecrowRecordingCatalogState: Equatable, Sendable {
    case loading
    case available
    case unavailable(String)
}

public struct ScarecrowRecordingCatalogItem: Equatable, Identifiable, Sendable {
    public let id: String
    public let sessionID: String
    public let createdAt: Date
    public let audioByteCount: Int64
    public let state: ScarecrowOutboxPackageState
    public let lastError: String?
    public let displayTitle: String?
    public let details: String?
    public let location: ScarecrowRecordingLocation
    public let transferBadge: ScarecrowRecordingTransferBadge
    public let enabledActions: Set<ScarecrowRecordingAction>

    public init(record: ScarecrowOutboxRecord) {
        id = record.id
        sessionID = record.sessionID
        createdAt = record.createdAt
        audioByteCount = record.audioByteCount
        state = record.state
        lastError = record.lastError
        displayTitle = nil
        details = nil
        location = record.state == .acknowledged ? .mac : .iPhone
        transferBadge = switch record.state {
        case .queued, .staging: .readyToSend
        case .publishing: .sending
        case .published: .waitingForMac
        case .acknowledged: .onMac
        case .failed: record.failureDisposition == .contentInvalid ? .cannotSend : .needsRetry
        }
        enabledActions = record.isMarkedIncomplete ? [] : (
            record.state == .failed && record.failureDisposition != .contentInvalid
                ? [.rename, .editDetails, .shareAudio, .retryToMac]
                : [.rename, .editDetails, .shareAudio])
    }

    public init(record: ScarecrowRecordingLibraryRecord) {
        let resolved = ScarecrowRecordingResolver.resolve(record)
        id = record.id
        sessionID = record.sessionID
        createdAt = record.createdAt
        audioByteCount = record.audioByteCount
        state = switch record.transferState {
        case .waiting: .queued
        case .sending: .publishing
        case .awaitingReceipt: .published
        case .sent: record.hasVerifiedMacAsset ? .acknowledged : .published
        case .needsRetry: .failed
        }
        lastError = record.lastTransferError
        displayTitle = record.displayTitle
        details = record.details
        location = resolved.location
        transferBadge = resolved.transferBadge
        enabledActions = resolved.enabledActions
    }

    public var deliveryStatus: String {
        switch state {
        case .queued: return "Waiting to send"
        case .staging: return "Preparing"
        case .publishing: return "Sending"
        case .published: return "Waiting for Mac"
        case .acknowledged: return "Delivered to Mac"
        case .failed: return "Needs retry"
        }
    }
}
