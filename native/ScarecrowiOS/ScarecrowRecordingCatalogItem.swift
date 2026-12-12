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
    public let localOnlyReason: String?
    public let displayTitle: String?
    public let details: String?
    public let location: ScarecrowRecordingLocation
    public let transferBadge: ScarecrowRecordingTransferBadge
    public let enabledActions: Set<ScarecrowRecordingAction>

    public init(record: ScarecrowOutboxRecord, localOnlyReason: String? = nil) {
        id = record.id
        sessionID = record.sessionID
        createdAt = record.createdAt
        audioByteCount = record.audioByteCount
        state = localOnlyReason == nil ? record.state : .failed
        lastError = localOnlyReason ?? record.lastError
        self.localOnlyReason = localOnlyReason
        displayTitle = nil
        details = nil
        location = record.state == .acknowledged ? .mac : .iPhone
        if localOnlyReason != nil {
            transferBadge = .cannotSend
        } else {
            transferBadge = switch record.state {
            case .queued, .staging: .readyToSend
            case .publishing: .sending
            case .published: .waitingForMac
            case .acknowledged: .onMac
            case .failed: record.failureDisposition == .contentInvalid ? .cannotSend : .needsRetry
            }
        }
        if record.isMarkedIncomplete {
            enabledActions = []
        } else if localOnlyReason != nil {
            enabledActions = [.rename, .editDetails, .shareAudio]
        } else {
            enabledActions = record.state == .failed && record.failureDisposition != .contentInvalid
                ? [.rename, .editDetails, .shareAudio, .retryToMac]
                : [.rename, .editDetails, .shareAudio]
        }
    }

    public init(record: ScarecrowRecordingLibraryRecord, localOnlyReason: String? = nil) {
        let resolved = ScarecrowRecordingResolver.resolve(record)
        id = record.id
        sessionID = record.sessionID
        createdAt = record.createdAt
        audioByteCount = record.audioByteCount
        if localOnlyReason != nil {
            state = .failed
        } else {
            state = switch record.transferState {
            case .waiting: .queued
            case .sending: .publishing
            case .awaitingReceipt: .published
            case .sent: record.hasVerifiedMacAsset ? .acknowledged : .published
            case .needsRetry: .failed
            }
        }
        self.localOnlyReason = localOnlyReason
        lastError = localOnlyReason ?? record.lastTransferError
        displayTitle = record.displayTitle
        details = record.details
        location = resolved.location
        transferBadge = localOnlyReason == nil ? resolved.transferBadge : .cannotSend
        var actions = resolved.enabledActions
        if localOnlyReason != nil {
            actions.remove(.sendToMac)
            actions.remove(.retryToMac)
        }
        enabledActions = actions
    }

    public var deliveryStatus: String {
        if localOnlyReason != nil { return "Local only" }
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
