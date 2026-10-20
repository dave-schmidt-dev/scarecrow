import Combine
import Foundation

/// Backend settings are authoritative; this model retains only drafts and pending intents.
@MainActor
public final class ScarecrowEnrichmentConfigurationModel: ObservableObject {
    @Published public private(set) var configuration: ScarecrowEnrichmentConfiguration?
    @Published public private(set) var entries: [ScarecrowCatalogEntry] = []
    @Published public private(set) var isSupported = false
    @Published public private(set) var isBusy = false
    @Published public private(set) var errorMessage: String?
    @Published public private(set) var hasPending = false
    @Published public private(set) var removedEntry: ScarecrowCatalogEntry?
    private var client: ScarecrowEnrichmentClient?
    private var task: Task<Void, Never>?
    private var generation = 0
    private var needsReload = false
    private var removedEntryLibrary: String?
    @Published public private(set) var pendingArchive = ""
    private var pending: (action: String, fields: [String: Any], id: String)?
    public var isEnabled: Bool { configuration?.mode == .localCatalog }

    public init() {}
    public func configure(bridge: any ScarecrowBridgeServing) {
        task?.cancel(); generation &+= 1
        isBusy = false; needsReload = false; configuration = nil; entries = []
        let service = ScarecrowEnrichmentClient(bridge: bridge)
        client = service
        service.onEvent = { [weak self, weak service] event in
            guard let self, let service, client === service else { return }
            receive(event)
        }
        isSupported = service.isSupported
        if isSupported { reload() }
    }
    private func receive(_ event: ScarecrowEnrichmentTransportEvent) {
        switch event {
        case .connection(_, _, _):
            generation &+= 1; task?.cancel(); isBusy = false
            isSupported = client?.isSupported == true
            configuration = nil; entries = []
            if isSupported { reload() }
        case .update(let update, _):
            if let value = update.configuration, value.libraryID == client?.libraryID {
                if isBusy { needsReload = true } else { reload() }
            }
        }
    }
    public func reload() {
        guard let client, client.isSupported, !isBusy else { return }
        let token = generation
        isBusy = true
        task = Task { [weak self] in
            defer { if let self, generation == token, needsReload { needsReload = false; isBusy = false; reload() } }
            do {
                let state = try await client.configuration()
                let rows = state.catalogStatus == "valid" ? try await client.catalog(configuration: state) : []
                guard let self, generation == token, !Task.isCancelled else { return }
                configuration = state; entries = rows; isBusy = false
                if removedEntryLibrary != state.libraryID { removedEntry = nil; removedEntryLibrary = nil }
                errorMessage = state.settingsError ?? state.catalogError ?? (hasPending ? "An earlier save awaits confirmation." : nil)
            } catch {
                guard let self, generation == token, !Task.isCancelled else { return }
                isBusy = false; errorMessage = error.localizedDescription
            }
        }
    }
    public func setMode(_ mode: ScarecrowEnrichmentMode) async -> Bool {
        guard let state = configuration else { return false }
        return await mutate("settings_update", fields: ["library_id": state.libraryID,
            "expected_settings_revision": state.settingsRevision, "mode": mode.rawValue])
    }
    public func save(_ entry: ScarecrowCatalogEntry, expectedRevision: Int? = nil) async -> Bool {
        guard let state = configuration else { return false }
        return await mutate("catalog_upsert", fields: ["library_id": state.libraryID,
            "expected_catalog_revision": expectedRevision ?? state.catalogRevision, "entry": entry.dictionary])
    }
    public func remove(_ entry: ScarecrowCatalogEntry) async {
        guard let state = configuration else { return }
        if await mutate("catalog_remove", fields: ["library_id": state.libraryID,
            "expected_catalog_revision": state.catalogRevision, "entry_id": entry.id]) {
            removedEntry = entry; removedEntryLibrary = state.libraryID
        }
    }
    public func undoRemoval() async {
        guard let entry = removedEntry, removedEntryLibrary == configuration?.libraryID else { return }
        if await save(entry) { removedEntry = nil }
    }
    public func retryPending() async -> Bool {
        guard let pending else { return false }
        return await perform(pending)
    }
    public func discardRetry() {
        pending = nil; hasPending = false; pendingArchive = ""
        errorMessage = "Retry discarded locally. Reload to verify the saved catalog."
        reload()
    }
    private func mutate(_ action: String, fields: [String: Any]) async -> Bool {
        guard !isBusy, pending == nil else {
            errorMessage = "Retry or discard the unconfirmed action first."; return false
        }
        let id = UUID().uuidString
        let intent = (action: action, fields: fields.merging(["command_id": id]) { _, new in new }, id: id)
        pending = intent; hasPending = true
        rememberPending()
        return await perform(intent)
    }
    private func perform(_ intent: (action: String, fields: [String: Any], id: String)) async -> Bool {
        guard let client, client.isSupported, !isBusy,
              intent.fields["library_id"] as? String == client.libraryID else { return false }
        let token = generation
        isBusy = true; errorMessage = nil
        defer { if generation == token, needsReload { needsReload = false; isBusy = false; reload() } }
        do {
            let raw = try await client.request(intent.action, fields: intent.fields)
            let state = try ScarecrowEnrichmentConfiguration.decode(raw)
            guard generation == token, state.libraryID == client.libraryID,
                  let receipt = state.receipt, receipt.commandID == intent.id,
                  receipt.action == intent.action, receipt.requestDigest == (try Self.intentDigest(intent.action, intent.fields)) else { throw ScarecrowBridgeClientError.invalidFrame }
            let rows = state.catalogStatus == "valid" ? try await client.catalog(configuration: state) : []
            guard generation == token, !Task.isCancelled else { return false }
            configuration = state; entries = rows; pending = nil; hasPending = false; pendingArchive = ""; isBusy = false
            return true
        } catch {
            guard generation == token else { return false }
            isBusy = false
            errorMessage = "Save not confirmed. Retry uses the same action. \(error.localizedDescription)"
            return false
        }
    }
    static func intentDigest(_ action: String, _ fields: [String: Any]) throws -> String {
        if action == "settings_update" {
            return try ScarecrowRecordingIntent.digest(["action": action,
                "mode": fields["mode"] ?? NSNull(), "expected_revision": fields["expected_settings_revision"] ?? NSNull()])
        }
        var entry = fields["entry"] as? [String: Any]
        if let metadata = entry?["metadata"] as? [String: String] {
            // Owner-defined keys become a codepoint-sorted list for cross-language receipts.
            let keys = metadata.keys.sorted { $0.unicodeScalars.lexicographicallyPrecedes($1.unicodeScalars) }
            entry?["metadata"] = keys.map { [$0, metadata[$0]!] }
        }
        return try ScarecrowRecordingIntent.digest(["action": action,
            "expected_revision": fields["expected_catalog_revision"] ?? NSNull(),
            "entry": entry as Any? ?? NSNull(), "entry_id": fields["entry_id"] ?? NSNull()])
    }

    public func restorePending(_ archive: String) {
        guard pending == nil, let data = Data(base64Encoded: archive), data.count <= 128*1024,
              let raw = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let action = raw["action"] as? String, ["settings_update", "catalog_upsert", "catalog_remove"].contains(action),
              let fields = raw["fields"] as? [String: Any],
              let id = ScarecrowEnrichmentWire.identifier(raw["id"]), fields["command_id"] as? String == id,
              fields["library_id"] is String else { return }
        pending = (action, fields, id); hasPending = true; pendingArchive = archive
        errorMessage = "An earlier save awaits confirmation."
    }
    private func rememberPending() {
        guard let pending,
              let data = try? JSONSerialization.data(withJSONObject: ["action": pending.action,
                "fields": pending.fields, "id": pending.id]), data.count <= 128*1024 else { return }
        pendingArchive = data.base64EncodedString()
    }

}
