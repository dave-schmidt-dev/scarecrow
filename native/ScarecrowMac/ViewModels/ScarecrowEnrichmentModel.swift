import Combine
import Foundation

/// One selected recording's references; stale pages/events never cross selection boundaries.
@MainActor
public final class ScarecrowEnrichmentModel: ObservableObject {
    @Published public private(set) var snapshot: ScarecrowReferencesSnapshot?
    @Published public private(set) var items: [ScarecrowReference] = []
    @Published public private(set) var isSupported = false
    @Published public private(set) var isBusy = false
    @Published public private(set) var errorMessage: String?
    @Published public private(set) var workStatus: String?
    @Published public private(set) var enabled = false
    @Published public private(set) var pendingReferenceID: String?
    private var client: ScarecrowEnrichmentClient?
    private var task: Task<Void, Never>?
    private var generation = 0
    private var needsReload = false
    private var reconciliationID: String?
    @Published public private(set) var pendingArchive = ""
    private var address: String?
    private var recordingID: String?
    private var lastSequence = 0
    private var lastOperationGeneration = -1
    private var lastOperationID: String?
    private var pending: [String: (fields: [String: Any], action: String, id: String, item: ScarecrowReference)] = [:]
    public var hasMore: Bool { snapshot?.nextCursor != nil }
    public var isApplicable: Bool { address != nil && (enabled || !items.isEmpty || errorMessage != nil) }

    public init() {}
    public func configure(bridge: any ScarecrowBridgeServing) {
        task?.cancel(); generation &+= 1
        isBusy = false; needsReload = false; reconciliationID = nil
        snapshot = nil; items = []; recordingID = nil; pendingReferenceID = nil
        lastSequence = 0; lastOperationGeneration = -1; lastOperationID = nil
        let service = ScarecrowEnrichmentClient(bridge: bridge)
        client = service
        service.onEvent = { [weak self, weak service] event in
            guard let self, let service, client === service else { return }
            receive(event)
        }
        isSupported = service.isSupported
        if isSupported { reload() }
    }
    public func select(address: String?) {
        guard self.address != address else { return }
        generation &+= 1; task?.cancel()
        self.address = address; recordingID = nil; snapshot = nil; items = []
        errorMessage = nil; workStatus = nil; isBusy = false; pendingReferenceID = nil
        lastSequence = 0; lastOperationGeneration = -1; lastOperationID = nil
        needsReload = false; reconciliationID = nil
        if address != nil { reload() }
    }
    private func receive(_ event: ScarecrowEnrichmentTransportEvent) {
        switch event {
        case .connection(_, _, _):
            generation &+= 1; task?.cancel(); isBusy = false
            isSupported = client?.isSupported == true
            snapshot = nil; items = []; recordingID = nil
            lastSequence = 0; lastOperationGeneration = -1; lastOperationID = nil
            if isSupported { reload() }
        case .update(let update, let epoch):
            guard epoch == client?.connectionEpoch else { return }
            if let config = update.configuration {
                if config.libraryID == client?.libraryID { enabled = config.mode == .localCatalog; reload() }
                return
            }
            guard update.recordingID == recordingID, update.sequence > lastSequence,
                  let operationGeneration = update.generation,
                  operationGeneration >= lastOperationGeneration else { return }
            if operationGeneration == lastOperationGeneration, let lastOperationID,
               lastOperationID != update.operationID { return }
            lastSequence = update.sequence; lastOperationGeneration = operationGeneration
            lastOperationID = update.operationID; workStatus = update.status
            reload()
        }
    }
    public func reload() {
        guard let client, client.isSupported, let address else { return }
        if isBusy { needsReload = true; return }
        let token = generation
        isBusy = true; errorMessage = nil
        task = Task { [weak self] in
            defer { if let self, generation == token, needsReload { needsReload = false; isBusy = false; reload() } }
            do {
                let config = try await client.configuration()
                guard let target = try await client.resolve(address: address) else {
                    guard let self, generation == token, !Task.isCancelled else { return }
                    enabled = config.mode == .localCatalog; snapshot = nil; items = []; isBusy = false
                    return
                }
                let page = try await client.references(recordingID: target.0, address: target.1)
                guard let self, generation == token, self.address == address, !Task.isCancelled,
                      page.binding.recordingID == target.0 else { return }
                enabled = config.mode == .localCatalog; recordingID = target.0
                snapshot = page; items = page.items; workStatus = page.workStatus; isBusy = false
                pendingReferenceID = pending[key(client, target.0)]?.item.id
                if pendingReferenceID != nil { errorMessage = "An earlier reference action awaits confirmation." }
            } catch {
                guard let self, generation == token, !Task.isCancelled else { return }
                isBusy = false; errorMessage = error.localizedDescription
            }
        }
    }
    public func loadMore() async {
        guard let client, let first = snapshot, let cursor = first.nextCursor, !isBusy else { return }
        let token = generation
        isBusy = true
        defer { if generation == token { isBusy = false; if needsReload { needsReload = false; reload() } } }
        do {
            let page = try ScarecrowReferencesSnapshot.decode(try await client.request("read",
                fields: first.binding.guards.merging(["cursor": cursor]) { _, new in new }))
            guard token == generation, page.binding == first.binding,
                  page.nextCursor.map({ $0 > cursor }) ?? true,
                  Set(items.map(\.id)).isDisjoint(with: page.items.map(\.id)) else { throw ScarecrowBridgeClientError.invalidFrame }
            items += page.items; snapshot = page
        } catch {
            guard token == generation else { return }
            if Self.isTranscriptChanged(error) { needsReload = true } else { errorMessage = error.localizedDescription }
        }
    }
    public func decide(_ item: ScarecrowReference, action: String) async {
        guard let client, let page = snapshot, !isBusy, ["accept", "reject", "undo"].contains(action) else { return }
        let target = key(client, page.binding.recordingID)
        guard pending[target] == nil else { errorMessage = "Resolve the unconfirmed reference action first."; return }
        let id = UUID().uuidString
        var fields = page.binding.guards
        fields["reference_id"] = item.id; fields["expected_decision_revision"] = item.decisionRevision; fields["command_id"] = id
        guard pending.count < 20 else { errorMessage = "Resolve earlier unconfirmed actions first."; return }
        pending[target] = (fields, action, id, item); pendingReferenceID = item.id
        guard rememberPending() else { pending.removeValue(forKey: target); pendingReferenceID = nil; errorMessage = "Pending action storage is full."; return }
        await retryPending()
    }
    public func retryPending() async {
        guard let client, let recordingID, let intent = pending[key(client, recordingID)], !isBusy else { return }
        guard intent.fields["recording_id"] as? String == recordingID,
              intent.fields["reference_id"] as? String == intent.item.id,
              intent.fields["command_id"] as? String == intent.id else { return }
        let token = generation
        isBusy = true; errorMessage = nil
        do {
            var receipt = try ScarecrowEnrichmentReceipt.decode(try await client.request("receipt",
                fields: ["recording_id": recordingID, "command_id": intent.id])["receipt"])
            if receipt == nil {
                receipt = try ScarecrowEnrichmentReceipt.decode(try await client.request(intent.action, fields: intent.fields)["receipt"])
            }
            let result = intent.action == "accept" ? "accepted" : intent.action == "reject" ? "rejected" : "proposed"
            guard token == generation, let receipt, receipt.commandID == intent.id,
                  receipt.referenceID == intent.item.id, receipt.decisionRevision == intent.item.decisionRevision+1,
                  receipt.action == (intent.action == "undo" ? "undo" : "decision"),
                  (intent.action == "undo" || receipt.resultState == result),
                  receipt.requestDigest == (try ScarecrowRecordingIntent.digest([
                    "kind": intent.action == "undo" ? "undo" : "decision", "reference_id": intent.item.id,
                    "expected": intent.item.decisionRevision, "state": intent.action == "undo" ? NSNull() : result as Any])) else { throw ScarecrowBridgeClientError.invalidFrame }
            pending.removeValue(forKey: key(client, recordingID)); pendingReferenceID = nil; isBusy = false
            _ = rememberPending()
            reload()
        } catch {
            if token == generation { isBusy = false; errorMessage = "Action not confirmed. Retry checks its saved receipt. \(error.localizedDescription)" }
        }
    }
    public func discardRetry() {
        if let client, let recordingID { pending.removeValue(forKey: key(client, recordingID)) }
        pendingReferenceID = nil; _ = rememberPending(); reload()
    }
    private func key(_ client: ScarecrowEnrichmentClient, _ recordingID: String) -> String {
        "\(client.libraryID ?? "unconfirmed")|\(recordingID)"
    }
    public func reconcile() async {
        guard let client, let snapshot, !isBusy else { return }
        let token = generation
        let id = reconciliationID ?? UUID().uuidString
        reconciliationID = id; isBusy = true; errorMessage = nil
        do {
            let raw: [String: Any]
            do {
                raw = try await client.request("reconcile", fields: snapshot.binding.guards.merging(["command_id": id]) { _, new in new })
            } catch where Self.isTranscriptChanged(error) && generation == token {
                // The transcript grew since this snapshot: reread the binding and retry once, same command_id.
                let binding = snapshot.binding
                let fresh = try await client.references(recordingID: binding.recordingID, address: binding.address)
                guard generation == token, fresh.binding.recordingID == binding.recordingID else { throw ScarecrowBridgeClientError.invalidFrame }
                raw = try await client.request("reconcile", fields: fresh.binding.guards.merging(["command_id": id]) { _, new in new })
            }
            guard generation == token, raw["operation_id"] as? String == id,
                  let operationGeneration = ScarecrowEnrichmentWire.integer(raw["generation"]) else { throw ScarecrowBridgeClientError.invalidFrame }
            lastOperationID = id; lastOperationGeneration = operationGeneration
            reconciliationID = nil; isBusy = false; workStatus = "reconciling"; reload()
        } catch {
            guard generation == token else { return }
            isBusy = false
            if Self.isTranscriptChanged(error) {
                reload()
                errorMessage = "The transcript is still changing. Try Refresh references again in a moment."
            } else { errorMessage = error.localizedDescription }
        }
    }
    private static func isTranscriptChanged(_ error: Error) -> Bool {
        if case .commandFailed(_, let code)? = error as? ScarecrowBridgeClientError { return code == "transcript_changed" }
        return false
    }
    public func restorePending(_ archive: String) {
        guard pending.isEmpty, let data = Data(base64Encoded: archive), data.count <= 2*1024*1024,
              let raw = try? JSONSerialization.jsonObject(with: data) as? [String: [String: Any]], raw.count <= 20 else { return }
        var recovered: [String: (fields: [String: Any], action: String, id: String, item: ScarecrowReference)] = [:]
        for (key, value) in raw {
            guard let fields = value["fields"] as? [String: Any], let action = value["action"] as? String,
                  ["accept", "reject", "undo"].contains(action), let id = ScarecrowEnrichmentWire.identifier(value["id"]),
                  fields["command_id"] as? String == id, let itemRaw = value["item"],
                  let itemData = try? JSONSerialization.data(withJSONObject: itemRaw),
                  let item = try? JSONDecoder().decode(ScarecrowReference.self, from: itemData) else { return }
            recovered[key] = (fields, action, id, item)
        }
        pending = recovered; pendingArchive = archive
        if let client, let recordingID, let value = pending[key(client, recordingID)] {
            pendingReferenceID = value.item.id
            errorMessage = "An earlier reference action awaits confirmation."
        }
    }
    private func rememberPending() -> Bool {
        var raw: [String: Any] = [:]
        for (key, value) in pending {
            guard let data = try? JSONEncoder().encode(value.item),
                  let item = try? JSONSerialization.jsonObject(with: data) else { return false }
            raw[key] = ["fields": value.fields, "action": value.action, "id": value.id, "item": item]
        }
        guard let data = try? JSONSerialization.data(withJSONObject: raw), data.count <= 2*1024*1024 else { return false }
        pendingArchive = raw.isEmpty ? "" : data.base64EncodedString()
        return true
    }

}
