import Foundation

/// The one typed capability adapter. It never owns the bridge's onEvent callback.
@MainActor
public final class ScarecrowEnrichmentClient {
    public static let capability = "recording_enrichment_v1"
    public private(set) var isSupported = false
    public private(set) var connectionEpoch = 0
    public private(set) var libraryID: String?
    public var onEvent: ((ScarecrowEnrichmentTransportEvent) -> Void)?
    private let bridge: any ScarecrowBridgeServing
    private var subscription: ScarecrowBridgeCancellable?

    public init(bridge: any ScarecrowBridgeServing) {
        self.bridge = bridge
        subscription = bridge.subscribeEnrichmentEvents { [weak self] event in
            guard let self else { return }
            if case .connection(let state, let capabilities, let epoch) = event {
                connectionEpoch = epoch
                isSupported = state == .connected && capabilities.contains(Self.capability)
                if state != .connected { libraryID = nil }
            }
            onEvent?(event)
        }
    }

    public func request(_ action: String, fields: [String: Any] = [:], requestID: String = UUID().uuidString) async throws -> [String: Any] {
        try Task.checkCancellation()
        guard isSupported else {
            throw ScarecrowBridgeClientError.commandFailed("This recorder does not support references.", code: "unsupported_capability")
        }
        let epoch = connectionEpoch
        let response = try await bridge.sendDocumentCommand(name: "recording_enrichment",
            payload: ["action": action].merging(fields) { _, new in new }, requestID: requestID)
        try Task.checkCancellation()
        guard epoch == connectionEpoch, isSupported else { throw CancellationError() }
        guard response.requestID == requestID, response.command == "recording_enrichment" else { throw ScarecrowBridgeClientError.invalidFrame }
        guard response.ok else {
            throw ScarecrowBridgeClientError.commandFailed(response.error ?? "Reference action was refused.", code: response.errorCode)
        }
        return try ScarecrowEnrichmentWire.object(response.payloadData)
    }

    public func configuration() async throws -> ScarecrowEnrichmentConfiguration {
        let fields: [String: Any] = libraryID.map { ["library_id": $0] } ?? [:]
        let value = try ScarecrowEnrichmentConfiguration.decode(try await request("settings_read", fields: fields))
        if let libraryID, libraryID != value.libraryID { throw ScarecrowBridgeClientError.invalidFrame }
        libraryID = value.libraryID
        return value
    }

    public func catalog(configuration: ScarecrowEnrichmentConfiguration) async throws -> [ScarecrowCatalogEntry] {
        var cursor: Int? = 0
        var entries: [ScarecrowCatalogEntry] = []
        var pages = 0
        while let current = cursor {
            pages += 1
            guard pages <= 500, entries.count <= 500 else { throw ScarecrowBridgeClientError.invalidFrame }
            let raw = try await request("catalog_read", fields: ["library_id": configuration.libraryID,
                "cursor": current, "expected_catalog_revision": configuration.catalogRevision,
                "catalog_digest": configuration.catalogDigest as Any? ?? NSNull()])
            let nextConfiguration = try ScarecrowEnrichmentConfiguration.decode(raw)
            guard nextConfiguration.libraryID == configuration.libraryID,
                  nextConfiguration.catalogRevision == configuration.catalogRevision,
                  nextConfiguration.catalogDigest == configuration.catalogDigest,
                  let rows = raw["entries"] as? [[String: Any]], rows.count <= 20 else { throw ScarecrowBridgeClientError.invalidFrame }
            entries += try rows.map(ScarecrowCatalogEntry.decode)
            let next = ScarecrowEnrichmentWire.integer(raw["next_cursor"])
            guard raw["next_cursor"] is NSNull || (next != nil && next! > current && next! <= 500) else { throw ScarecrowBridgeClientError.invalidFrame }
            cursor = next
        }
        guard entries.count == configuration.catalogCount, Set(entries.map(\.id)).count == entries.count else { throw ScarecrowBridgeClientError.invalidFrame }
        return entries
    }

    public func resolve(address: String) async throws -> (String, String)? {
        let folder = URL(fileURLWithPath: address).lastPathComponent
        guard ScarecrowEnrichmentWire.identifier(folder) != nil else { throw ScarecrowBridgeClientError.invalidFrame }
        let raw = try await request("resolve", fields: ["address": folder])
        if raw["status"] as? String == "absent" { return nil }
        guard let id = ScarecrowEnrichmentWire.identifier(raw["recording_id"]),
              let current = ScarecrowEnrichmentWire.identifier(raw["address"]) else { throw ScarecrowBridgeClientError.invalidFrame }
        return (id, current)
    }

    public func references(recordingID: String, address: String) async throws -> ScarecrowReferencesSnapshot {
        try ScarecrowReferencesSnapshot.decode(try await request("snapshot", fields: ["recording_id": recordingID, "address": address]))
    }
}
