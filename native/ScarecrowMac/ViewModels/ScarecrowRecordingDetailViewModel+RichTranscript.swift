import Combine
import Foundation

extension ScarecrowRecordingDetailViewModel {
    func configureRichTranscript(client: ScarecrowRecordingDocumentClient) {
        richTranscript.configure(client: client)
        richRelay = richTranscript.objectWillChange.sink { [weak self] _ in self?.objectWillChange.send() }
    }
    var richRequest: ScarecrowRichRequest? {
        guard let document, let version = summaryVersions.first(where: { $0.selected }),
              inlineDraft == nil, !hasDraft, richTranscript.supported else { return nil }
        return try? .init(namespace: namespace, bridgeID: richTranscript.bridgeID,
            connectionRevision: richTranscript.connectionRevision, selectionGeneration: generation,
            document: document, version: version)
    }
    func refreshRichTranscript() {
        guard let request = richRequest, let document else { richTranscript.invalidate(); return }
        richTranscript.load(request, document: document)
    }
    var verifiedRichArtifact: ScarecrowRichArtifact? {
        guard inlineDraft == nil, !hasDraft, let document, richTranscript.matches(document),
              richRequest == richTranscript.context else { return nil }
        return richTranscript.snapshot?.artifact
    }
    func richItems(sectionText: String) -> [ScarecrowRichItem]? {
        guard let artifact = verifiedRichArtifact else { return nil }
        let heading = sectionText.components(separatedBy: "\n").first
        let section = heading == "## Summary" ? "summary" : heading == "## Key Points" ? "key_points" : nil
        guard let section else { return nil }
        return artifact.items.filter { $0.section == section }
    }
    /// Position selects only after the complete ordered task list matches the verified objects.
    func verifiedTaskItem(_ index: Int) -> ScarecrowRichItem? {
        guard let artifact = verifiedRichArtifact else { return nil }
        let tasks = artifact.items.filter { $0.section == "action_items" }
        let rows = taskRows
        guard tasks.indices.contains(index), Self.richTasksMatch(tasks, rows: rows) else { return nil }
        return tasks[index]
    }
    static func richTasksMatch(_ items: [ScarecrowRichItem], rows: [ScarecrowTaskRow]) -> Bool {
        items.count == rows.count && zip(items, rows).allSatisfy { item, row in
            item.kind == "task" && item.section == "action_items"
                && ScarecrowRichWire.exact(ScarecrowRichArtifact.escape(item.text), row.text)
                && ScarecrowRichWire.exact(ScarecrowRichArtifact.escape(item.owner ?? ""), row.owner) && item.done == row.done
        }
    }
    func navigateRichSource(_ location: ScarecrowRichLocation) {
        guard verifiedRichArtifact != nil, richTranscript.select(location, document: document, highlightItem: isSideBySide) else { return }
        if !isSideBySide { selectedTab = "Transcript" }
    }
    // The reverse link will retain its originating transcript entry on wide windows.
    func navigateRichItem(_ item: ScarecrowRichItem, from entry: ScarecrowRecordingEntry? = nil) {
        guard verifiedRichArtifact != nil else { return }
        if item.kind == "task" {
            guard taskRows.indices.contains(where: { verifiedTaskItem($0)?.id == item.id }) else { return }
            if !isSideBySide { selectedTab = "Transcript" }
        } else if !isSideBySide { selectedTab = "Summary" }
        richTranscript.select(item, from: isSideBySide ? entry : nil)
    }
    func verifiedReferences(for entry: ScarecrowRecordingEntry) -> [ScarecrowReference] {
        guard inlineDraft == nil, !hasDraft, let document, let snapshot = references.snapshot,
              references.isSupported, snapshot.status == "valid", snapshot.binding.address == document.sessionID,
              !entry.isDeleted else { return [] }
        return references.items.filter { ref in
            guard ref.sourceID == entry.id, ref.sourceDigest == entry.sourceDigest,
                  ["exact", "shifted"].contains(ref.mappingStatus), ref.start >= 0, ref.end <= entry.text.unicodeScalars.count else { return false }
            return ScarecrowRichWire.exact(String(String.UnicodeScalarView(Array(entry.text.unicodeScalars)[ref.start..<ref.end])), ref.surface)
        }
    }
}
