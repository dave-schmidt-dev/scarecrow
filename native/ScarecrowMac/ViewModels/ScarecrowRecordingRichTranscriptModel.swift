import Combine
import Foundation

/// One library/connection/selection's fully verified navigation, never partial pages.
@MainActor
final class ScarecrowRecordingRichTranscriptModel: ObservableObject {
    typealias Read = (ScarecrowRichRequest, @escaping @MainActor () -> Bool) async throws -> ScarecrowRichSnapshot
    @Published private(set) var snapshot: ScarecrowRichSnapshot?
    @Published private(set) var isLoading = false
    @Published private(set) var errorMessage: String?
    @Published private(set) var connectionRevision = 0
    @Published private(set) var supported = false
    @Published private(set) var jumpGeneration = 0
    @Published var target: String?
    @Published var highlightedEntry: String?
    @Published var highlightedItem: String?
    var highlightedRange: Range<Int>?
    var read: Read?
    private(set) var bridgeID = "synthetic"
    private var bridge: (any ScarecrowBridgeServing)?
    private var connection: AnyCancellable?
    private var task: Task<Void, Never>?
    private var generation = 0
    private(set) var context: ScarecrowRichRequest?
    func configure(client: ScarecrowRecordingDocumentClient) {
        invalidate(); bridge = client.bridge; bridgeID = String(describing: ObjectIdentifier(client.bridge))
        read = { try await client.readRichTranscript($0, isCurrent: $1) }
        connection?.cancel()
        if let live = client.bridge as? ScarecrowBridgeClient {
            connection = Publishers.CombineLatest3(live.$connectionRevision, live.$connectionState,
                                                   live.$negotiatedCapabilities).sink { [weak self] revision, state, capabilities in
                guard let self else { return }
                let available = state == .connected && capabilities.contains("rich_transcript_v1")
                if connectionRevision != revision || supported != available { invalidate() }
                connectionRevision = revision; supported = available
            }
        } else { supported = false }
    }
    func invalidate() {
        generation &+= 1; task?.cancel(); task = nil; context = nil; snapshot = nil
        isLoading = false; errorMessage = nil; target = nil; highlightedEntry = nil; highlightedItem = nil; highlightedRange = nil
    }
    func load(_ value: ScarecrowRichRequest, document: ScarecrowRecordingDocument) {
        guard supported, let read, context != value else { return }
        invalidate(); context = value; let token = generation; isLoading = true
        guard matches(document) else {
            isLoading = false; errorMessage = "Source links no longer match this recording."; return
        }
        task = Task { [weak self] in
            do {
                let result = try await read(value) { [weak self] in
                    guard let self else { return false }
                    return generation == token && context == value && supported && connectionRevision == value.connectionRevision
                }
                guard let self, !Task.isCancelled, generation == token, context == value,
                      result.context == value, connectionRevision == value.connectionRevision else { return }
                guard result.locations.allSatisfy({ !$0.canJump || Self.span($0, snapshot: result, document: document) != nil }) else {
                    throw ScarecrowRichWire.invalid()
                }
                snapshot = result; isLoading = false
            } catch {
                guard let self, generation == token, context == value, !Task.isCancelled else { return }
                snapshot = nil; isLoading = false; errorMessage = "Source links could not be verified. Reload to retry."
            }
        }
    }
    func configureForTesting(read: @escaping Read, connectionRevision: Int = 0) {
        invalidate(); self.read = read; self.connectionRevision = connectionRevision; supported = true
    }
    func matches(_ document: ScarecrowRecordingDocument) -> Bool {
        guard let context else { return false }
        return document.sessionID == context.address && document.revision == context.revision
            && document.sourceSHA256 == context.sourceDigest && document.projectionDigest == context.projectionDigest
            && document.mappingDigest == context.mappingDigest && document.inputDigest == context.inputDigest
            && document.selectedSummaryVersionID == context.selectedVersionID && document.summaryText.map { ScarecrowRichWire.exact($0, context.summary) } == true
    }
    func items(for entryID: String) -> [ScarecrowRichItem] {
        guard let snapshot, let artifact = snapshot.artifact else { return [] }
        let ids = Set(snapshot.locations.filter { $0.entryID == entryID }.map(\.itemID))
        return artifact.items.filter { ids.contains($0.id) }
    }
    func locations(for item: ScarecrowRichItem) -> [ScarecrowRichLocation] {
        snapshot?.locations.filter { $0.itemID == item.id } ?? []
    }
    func select(_ location: ScarecrowRichLocation, document: ScarecrowRecordingDocument?, highlightItem: Bool = false) -> Bool {
        guard let snapshot, let document, matches(document), snapshot.locations.contains(location),
              let span = Self.span(location, snapshot: snapshot, document: document) else { return false }
        highlightedEntry = span.entryID; highlightedItem = highlightItem ? location.itemID : nil; highlightedRange = span.range
        target = "rich.transcript."+span.entryID; jumpGeneration &+= 1; return true
    }
    /// A backend location is actionable only when the currently captured projection agrees.
    private static func span(_ location: ScarecrowRichLocation, snapshot: ScarecrowRichSnapshot,
                             document: ScarecrowRecordingDocument) -> (entryID: String, range: Range<Int>)? {
        guard location.canJump, let entry = document.entries.first(where: { $0.id == location.entryID }), !entry.isDeleted,
              entry.sourceDigest == location.sourceDigest,
              let start = location.start, let end = location.end, start >= 0, start < end, end <= entry.text.unicodeScalars.count,
              let item = snapshot.artifact?.items.first(where: { $0.id == location.itemID }), item.references.indices.contains(location.refIndex),
              ScarecrowRichWire.exact(String(String.UnicodeScalarView(Array(entry.text.unicodeScalars)[start..<end])), item.references[location.refIndex].quote) else { return nil }
        return (entry.id, start..<end)
    }
    func select(_ item: ScarecrowRichItem, from entry: ScarecrowRecordingEntry? = nil) {
        guard snapshot?.artifact?.items.contains(item) == true else { return }
        highlightedItem = item.id
        highlightedEntry = entry?.id
        highlightedRange = nil
        if let entry, let citation = locations(for: item).first(where: { $0.entryID == entry.id && $0.canJump }),
           let start = citation.start, let end = citation.end {
            highlightedRange = start..<end
        }
        target = item.section == "action_items" ? "rich.task."+item.id : "rich.item."+item.id
        jumpGeneration &+= 1
    }
}
