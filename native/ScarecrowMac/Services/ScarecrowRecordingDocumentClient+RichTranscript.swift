import Foundation

struct ScarecrowRichRequest: Equatable {
    let namespace, bridgeID, address: String
    let connectionRevision, selectionGeneration: Int
    let revision: Int
    let sourceDigest, projectionDigest, mappingDigest, inputDigest: String
    let selectedVersionID, manifestDigest, summaryDigest, versionInputDigest, summary: String
    init(namespace: String, bridgeID: String, connectionRevision: Int, selectionGeneration: Int,
         document: ScarecrowRecordingDocument, version: ScarecrowSummaryVersion) throws {
        guard let projection = document.projectionDigest, let mapping = document.mappingDigest,
              let input = document.inputDigest, document.selectedSummaryVersionID == version.versionID,
              version.selected, let summary = document.summaryText,
              ScarecrowRichWire.sha(Data(summary.utf8)) == version.summaryDigest else { throw ScarecrowRichWire.invalid() }
        self.namespace = namespace; self.bridgeID = bridgeID; self.connectionRevision = connectionRevision
        self.selectionGeneration = selectionGeneration; address = document.sessionID; revision = document.revision
        sourceDigest = document.sourceSHA256; projectionDigest = projection; mappingDigest = mapping; inputDigest = input
        selectedVersionID = version.versionID; manifestDigest = version.manifestDigest; summaryDigest = version.summaryDigest
        versionInputDigest = version.inputDigest; self.summary = summary
    }
    var payload: [String: Any] { ["recording_id": address, "expected_revision": revision,
        "expected_input_digest": inputDigest, "version_id": selectedVersionID,
        "manifest_digest": manifestDigest, "summary_digest": summaryDigest] }
}

struct ScarecrowRichEnvelope {
    static let pinKeys: Set<String> = ["recording_key", "revision", "source_digest", "projection_digest", "mapping_digest", "input_digest", "selected_version_id", "version_id", "manifest_digest", "summary_digest", "version_input_digest", "admission_digest", "citation_digest", "citation_status_digest"]
    static let common: Set<String> = pinKeys.union(["recording_id", "item_count", "ref_count", "schema_version", "view", "status", "reason", "origin", "stale", "cursor", "next_cursor", "has_more"])
    let raw: [String: Any]
    let pins: [String: Any]
    let status, reason, origin: String
    let itemCount, refCount: Int
    let citationDigest: String?
    let identity: Data
    init(_ raw: [String: Any], context: ScarecrowRichRequest, view: String) throws {
        var extras = Set<String>()
        if view == "citations" { extras.insert("citation_chunk") }
        if view == "citation_locations" { extras.formUnion(["locations", "locations_digest"]) }
        _ = try ScarecrowRichWire.object(raw, Self.common.union(extras))
        guard try ScarecrowRichWire.integer(raw["schema_version"]) == 1,
              raw["view"] as? String == view, raw["recording_id"] as? String == context.address,
              try ScarecrowRichWire.integer(raw["revision"]) == context.revision,
              try ScarecrowRichWire.digest(raw["source_digest"]) == context.sourceDigest,
              try ScarecrowRichWire.digest(raw["projection_digest"]) == context.projectionDigest,
              try ScarecrowRichWire.digest(raw["mapping_digest"]) == context.mappingDigest,
              try ScarecrowRichWire.digest(raw["input_digest"]) == context.inputDigest,
              try ScarecrowRichWire.identifier(raw["selected_version_id"]) == context.selectedVersionID,
              try ScarecrowRichWire.identifier(raw["version_id"]) == context.selectedVersionID,
              try ScarecrowRichWire.digest(raw["manifest_digest"]) == context.manifestDigest,
              try ScarecrowRichWire.digest(raw["summary_digest"]) == context.summaryDigest,
              try ScarecrowRichWire.digest(raw["version_input_digest"]) == context.versionInputDigest,
              try ScarecrowRichWire.boolean(raw["stale"]) == (context.inputDigest != context.versionInputDigest) else { throw ScarecrowRichWire.invalid() }
        _ = try ScarecrowRichWire.key(raw["recording_key"])
        if !(raw["admission_digest"] is NSNull) { _ = try ScarecrowRichWire.digest(raw["admission_digest"]) }
        for key in ["citation_digest", "citation_status_digest"] where !(raw[key] is NSNull) { _ = try ScarecrowRichWire.digest(raw[key]) }
        status = try ScarecrowRichWire.text(raw["status"], 16); reason = try ScarecrowRichWire.text(raw["reason"], 128)
        origin = try ScarecrowRichWire.text(raw["origin"], 32)
        itemCount = try ScarecrowRichWire.integer(raw["item_count"]); refCount = try ScarecrowRichWire.integer(raw["ref_count"])
        guard ["cited", "partial", "uncited"].contains(status), ["model", "targeted", "human", "export", "unknown"].contains(origin),
              reason.range(of: #"^[A-Za-z_][A-Za-z0-9_]{0,127}$"#, options: .regularExpression) != nil,
              itemCount <= 256, refCount <= 1024, origin != "human" || (status == "uncited" && refCount == 0) else { throw ScarecrowRichWire.invalid() }
        citationDigest = raw["citation_digest"] as? String
        guard citationDigest != nil || (status == "uncited" && itemCount == 0 && refCount == 0) else { throw ScarecrowRichWire.invalid() }
        self.raw = raw; pins = raw.filter { Self.pinKeys.contains($0.key) }
        let invariant = raw.filter { !["view", "cursor", "next_cursor", "has_more", "citation_chunk", "locations", "locations_digest"].contains($0.key) }
        identity = try JSONSerialization.data(withJSONObject: invariant, options: [.sortedKeys, .withoutEscapingSlashes])
    }
}

struct ScarecrowRichSnapshot {
    let context: ScarecrowRichRequest
    let envelope: ScarecrowRichEnvelope
    let artifact: ScarecrowRichArtifact?
    let locations: [ScarecrowRichLocation]
}

extension ScarecrowRecordingDocumentClient {
    /// Assemble and verify every page before exposing any citation or location.
    func readRichTranscript(_ context: ScarecrowRichRequest,
                            isCurrent: @escaping @MainActor () -> Bool = { true }) async throws -> ScarecrowRichSnapshot {
        let deadline = Date().addingTimeInterval(30)
        func check() throws {
            try Task.checkCancellation()
            guard isCurrent(), Date() < deadline else { throw CancellationError() }
        }
        func page(_ view: String, cursor: Int = 0, pins: [String: Any] = [:], locationsDigest: String? = nil) async throws -> ScarecrowRichEnvelope {
            try check()
            var fields = context.payload.merging(pins) { _, new in new }
            fields["view"] = view; fields["cursor"] = cursor; fields["byte_budget"] = 120000
            if let locationsDigest { fields["locations_digest"] = locationsDigest }
            let id = UUID().uuidString
            let response = try await bridge.sendDocumentCommand(name: "recording_summary_read", payload: fields, requestID: id)
            try check()
            guard response.requestID == id, response.command == "recording_summary_read", response.payloadData.count <= 120000 else { throw ScarecrowRichWire.invalid() }
            guard response.ok else { throw ScarecrowBridgeClientError.commandFailed(response.error ?? "Source links could not be read.", code: response.errorCode) }
            return try ScarecrowRichEnvelope(ScarecrowRichWire.json(response.payloadData), context: context, view: view)
        }
        let first = try await page("citation_status")
        guard try ScarecrowRichWire.integer(first.raw["cursor"]) == 0,
              try ScarecrowRichWire.integer(first.raw["next_cursor"]) == 0,
              try !ScarecrowRichWire.boolean(first.raw["has_more"]) else { throw ScarecrowRichWire.invalid() }
        guard let citationDigest = first.citationDigest else {
            return .init(context: context, envelope: first, artifact: nil, locations: [])
        }
        var bytes = Data(), cursor = 0
        for index in 0..<512 {
            let incoming = try await page("citations", cursor: cursor, pins: first.pins)
            guard incoming.identity == first.identity, try ScarecrowRichWire.integer(incoming.raw["cursor"]) == cursor,
                  let chunk = incoming.raw["citation_chunk"] as? String, chunk.unicodeScalars.count <= 4096,
                  try ScarecrowRichWire.integer(incoming.raw["next_cursor"]) == cursor + chunk.unicodeScalars.count else { throw ScarecrowRichWire.invalid() }
            let more = try ScarecrowRichWire.boolean(incoming.raw["has_more"])
            bytes.append(contentsOf: chunk.utf8); cursor += chunk.unicodeScalars.count
            guard bytes.count <= 2*1024*1024, !more || (chunk.unicodeScalars.count == 4096 && index < 511) else { throw ScarecrowRichWire.invalid() }
            if !more { break }
        }
        guard ScarecrowRichWire.sha(bytes) == citationDigest else { throw ScarecrowRichWire.invalid() }
        let artifact = try ScarecrowRichArtifact(bytes)
        guard artifact.versionID == context.selectedVersionID, artifact.summaryDigest == context.summaryDigest,
              artifact.input.inputDigest == context.versionInputDigest,
              artifact.input.admissionDigest == first.pins["admission_digest"] as? String,
              artifact.input.recordingKey == first.pins["recording_key"] as? String,
              artifact.items.count == first.itemCount, artifact.items.reduce(0, { $0+$1.references.count }) == first.refCount else { throw ScarecrowRichWire.invalid() }
        let body = context.summary.components(separatedBy: "\n\n---\n*Generated by Scarecrow")[0].trimmingCharacters(in: .whitespacesAndNewlines)
        guard ScarecrowRichWire.exact(artifact.rendered.text, body) else { throw ScarecrowRichWire.invalid() }
        var locations: [ScarecrowRichLocation] = [], seen = Set<String>(), digest: String?
        cursor = 0
        for index in 0..<128 {
            let incoming = try await page("citation_locations", cursor: cursor, pins: first.pins, locationsDigest: digest)
            let nextDigest = try ScarecrowRichWire.digest(incoming.raw["locations_digest"])
            guard incoming.identity == first.identity, digest == nil || digest == nextDigest,
                  try ScarecrowRichWire.integer(incoming.raw["cursor"]) == cursor,
                  let rows = incoming.raw["locations"] as? [Any], rows.count <= 8,
                  try ScarecrowRichWire.integer(incoming.raw["next_cursor"]) == cursor+rows.count else { throw ScarecrowRichWire.invalid() }
            digest = nextDigest
            for row in rows {
                let location = try ScarecrowRichLocation(row, artifact: artifact)
                guard seen.insert(location.id).inserted else { throw ScarecrowRichWire.invalid() }
                locations.append(location)
            }
            let more = try ScarecrowRichWire.boolean(incoming.raw["has_more"])
            cursor += rows.count
            guard locations.count <= 1024, !more || (rows.count == 8 && index < 127) else { throw ScarecrowRichWire.invalid() }
            if !more { break }
        }
        guard locations.count == first.refCount else { throw ScarecrowRichWire.invalid() }
        try check()
        return .init(context: context, envelope: first, artifact: artifact, locations: locations)
    }
}
