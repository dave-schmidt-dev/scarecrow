import Foundation
import ScarecrowShared

/// Bounded archive extraction page. One page of speaker evidence plus the
/// identity a caller needs to reject a mixed page set after archive mutation.
public struct ScarecrowNearbyResultPage: Equatable, Sendable {
    public let revision: Int
    public let sourceDigest: String
    public let extractionDigest: String
    public let summaryChunk: String
    public let summaryComplete: Bool
    public let summaryCursor: Int
    public let summaryCurrency: ScarecrowNearbyResultSummaryCurrency
    public let labels: [ScarecrowNearbyResultLabel]
    public let labelTotal: Int?
    public let nextCursor: Int?

    public init(
        revision: Int,
        sourceDigest: String,
        extractionDigest: String,
        summaryChunk: String,
        summaryComplete: Bool,
        summaryCursor: Int,
        summaryCurrency: ScarecrowNearbyResultSummaryCurrency,
        labels: [ScarecrowNearbyResultLabel],
        labelTotal: Int? = nil,
        nextCursor: Int?
    ) {
        self.revision = revision
        self.sourceDigest = sourceDigest
        self.extractionDigest = extractionDigest
        self.summaryChunk = summaryChunk
        self.summaryComplete = summaryComplete
        self.summaryCursor = summaryCursor
        self.summaryCurrency = summaryCurrency
        self.labels = labels
        self.labelTotal = labelTotal
        self.nextCursor = nextCursor
    }
}

/// Test seam and production contract for paged archive result evidence.
@MainActor
public protocol ScarecrowNearbyResultPageProviding {
    func page(
        sessionID: String,
        pairID: String,
        manifestDigest: String,
        cursor: Int,
        summaryCursor: Int,
        byteBudget: Int,
        expectedRevision: Int?,
        expectedSourceDigest: String?
    ) async throws -> ScarecrowNearbyResultPage
}

/// Adapter over the existing bridge document command. The Python leaf verifies
/// the receipt, import index, assets and original pair admission before any
/// archive document is loaded.
@MainActor
public final class ScarecrowMacBridgeResultPageProvider: ScarecrowNearbyResultPageProviding {
    public static let commandName = "phone_result_snapshot"
    public static let pageByteBudget = 120_000

    private let bridge: any ScarecrowBridgeServing

    public init(bridge: any ScarecrowBridgeServing) {
        self.bridge = bridge
    }

    public func page(
        sessionID: String,
        pairID: String,
        manifestDigest: String,
        cursor: Int,
        summaryCursor: Int,
        byteBudget: Int,
        expectedRevision: Int?,
        expectedSourceDigest: String?
    ) async throws -> ScarecrowNearbyResultPage {
        var payload: [String: Any] = [
            "session_id": sessionID,
            "pair_id": pairID,
            "manifest_digest": manifestDigest,
            "cursor": cursor,
            "summary_cursor": summaryCursor,
            "byte_budget": byteBudget,
        ]
        if let expectedRevision { payload["expected_revision"] = expectedRevision }
        if let expectedSourceDigest { payload["expected_source_sha256"] = expectedSourceDigest }
        let response: ScarecrowRecordingDocumentResponse
        do {
            response = try await bridge.sendDocumentCommand(
                name: Self.commandName,
                payload: payload,
                requestID: UUID().uuidString)
        } catch let error as ScarecrowBridgeClientError {
            if case .commandFailed(_, let code) = error {
                switch code {
                case "unavailable":
                    throw ScarecrowNearbyResultsProviderError.unavailable
                case "stale":
                    throw ScarecrowNearbyResultsProviderError.archiveChanged
                default:
                    break
                }
            }
            throw ScarecrowNearbyResultsProviderError.notReady
        } catch {
            throw ScarecrowNearbyResultsProviderError.notReady
        }
        guard response.ok else {
            switch response.errorCode {
            case "unavailable", "document_not_found":
                throw ScarecrowNearbyResultsProviderError.unavailable
            case "stale", "document_conflict":
                throw ScarecrowNearbyResultsProviderError.archiveChanged
            default:
                throw ScarecrowNearbyResultsProviderError.notReady
            }
        }
        return try Self.decode(
            response.payloadDictionary,
            sessionID: sessionID,
            pairID: pairID,
            manifestDigest: manifestDigest)
    }

    static func decode(
        _ payload: [String: Any],
        sessionID: String,
        pairID: String,
        manifestDigest: String
    ) throws -> ScarecrowNearbyResultPage {
        guard let version = payload["v"] as? Int, version == ScarecrowNearbyResultsVersion.version,
              payload["session_id"] as? String == sessionID,
              payload["pair_id"] as? String == pairID,
              payload["manifest_digest"] as? String == manifestDigest,
              let revision = payload["revision"] as? Int, revision >= 0,
              let sourceDigest = payload["source_sha256"] as? String,
              ScarecrowHex.isLowercaseSHA256(sourceDigest),
              let extractionDigest = payload["extraction_digest"] as? String,
              ScarecrowHex.isLowercaseSHA256(extractionDigest),
              let rawCurrency = payload["summary_currency"] as? String,
              let currency = ScarecrowNearbyResultSummaryCurrency(rawValue: rawCurrency),
              let rawLabels = payload["labels"] as? [[Any]],
              rawLabels.count <= ScarecrowNearbyResultsVersion.maximumLabels,
              let labelTotal = payload["label_total"] as? Int,
              (0 ... ScarecrowNearbyResultsVersion.maximumLabels).contains(labelTotal),
              let hasMore = payload["has_more"] as? Bool,
              let summaryComplete = payload["summary_complete"] as? Bool,
              let summaryCursor = payload["summary_cursor"] as? Int,
              summaryCursor >= 0 else {
            throw ScarecrowNearbyResultsProviderError.notReady
        }
        let summaryChunk: String
        if let raw = payload["summary_chunk"] {
            if raw is NSNull {
                summaryChunk = ""
            } else if let text = raw as? String {
                summaryChunk = text
            } else {
                throw ScarecrowNearbyResultsProviderError.notReady
            }
        } else {
            summaryChunk = ""
        }
        var labels: [ScarecrowNearbyResultLabel] = []
        labels.reserveCapacity(rawLabels.count)
        for row in rawLabels {
            guard row.count == 3,
                  let entryID = row[0] as? String,
                  let kind = row[1] as? String,
                  let value = row[2] as? String else {
                throw ScarecrowNearbyResultsProviderError.notReady
            }
            let speaker: ScarecrowNearbyResultSpeaker
            switch kind {
            case "confirmed": speaker = .confirmed(name: value)
            case "recording_local": speaker = .recordingLocal(id: value)
            default: throw ScarecrowNearbyResultsProviderError.notReady
            }
            do {
                labels.append(try ScarecrowNearbyResultLabel(entryID: entryID, speaker: speaker))
            } catch {
                throw ScarecrowNearbyResultsProviderError.notReady
            }
        }
        let nextCursor = payload["next_cursor"] as? Int
        if hasMore && summaryComplete {
            guard let nextCursor, nextCursor > 0 else {
                throw ScarecrowNearbyResultsProviderError.notReady
            }
        } else if hasMore && !summaryComplete {
            guard nextCursor == nil, labels.isEmpty, !summaryChunk.isEmpty else {
                throw ScarecrowNearbyResultsProviderError.notReady
            }
        } else if payload["next_cursor"] != nil, !(payload["next_cursor"] is NSNull) {
            throw ScarecrowNearbyResultsProviderError.notReady
        }
        return ScarecrowNearbyResultPage(
            revision: revision,
            sourceDigest: sourceDigest,
            extractionDigest: extractionDigest,
            summaryChunk: summaryChunk,
            summaryComplete: summaryComplete,
            summaryCursor: summaryCursor,
            summaryCurrency: currency,
            labels: labels,
            labelTotal: labelTotal,
            nextCursor: hasMore ? nextCursor : nil)
    }
}
