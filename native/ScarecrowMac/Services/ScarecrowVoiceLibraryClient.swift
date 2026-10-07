import Foundation

/// Canonical-library actions on the existing reference command; there is no second settings store.
extension ScarecrowVoiceClient {
    private func library(_ action: String, _ fields: [String: Any] = [:]) async throws -> ScarecrowVoiceLibrary {
        let value: ScarecrowVoiceLibrary = try await request(
            ScarecrowVoiceWire.referenceCommand, id: makeRequestID(),
            payload: ScarecrowVoiceWire.libraryPayload(action: action, fields))
        guard value.schema == ScarecrowVoiceLibrary.schemaName else {
            throw ScarecrowVoiceClipError.pageRejected("library response schema mismatch")
        }
        return value
    }

    public func readLibrary() async throws -> ScarecrowVoiceLibrary { try await library("library") }

    public func setRemember(_ on: Bool) async throws -> ScarecrowVoiceLibrary {
        try await library("set_remember", ["remember_on": on])
    }

    public func rename(label: String, name: String) async throws -> ScarecrowVoiceLibrary {
        try await library("rename", ["label": label, "name": name])
    }

    public func setColor(label: String, color: String) async throws -> ScarecrowVoiceLibrary {
        try await library("set_color", ["label": label, "color": color])
    }

    /// `confirmed` is sent exactly as given; the service rejects anything but an explicit `true`.
    public func reassign(label: String, to target: String, confirmed: Bool) async throws -> ScarecrowVoiceLibrary {
        try await library("reassign", ["label": label, "to_label": target, "confirmed": confirmed])
    }

    public func remove(label: String, confirmed: Bool) async throws -> ScarecrowVoiceLibrary {
        try await library("remove", ["label": label, "confirmed": confirmed])
    }

    public func previewImport(_ entries: [ScarecrowVoiceImportEntry]) async throws -> ScarecrowVoiceImportPlan {
        let plan: ScarecrowVoiceImportPlan = try await request(
            ScarecrowVoiceWire.referenceCommand, id: makeRequestID(),
            payload: ScarecrowVoiceWire.libraryPayload(action: "import_preview", ["entries": Self.entryDicts(entries)]))
        guard plan.schema == "voice_import_preview_v1" else {
            throw ScarecrowVoiceClipError.pageRejected("import preview schema mismatch")
        }
        return plan
    }

    public func confirmImport(_ entries: [ScarecrowVoiceImportEntry], digest: String,
                              confirmed: Bool) async throws -> ScarecrowVoiceImportResult {
        let result: ScarecrowVoiceImportResult = try await request(
            ScarecrowVoiceWire.referenceCommand, id: makeRequestID(),
            payload: ScarecrowVoiceWire.libraryPayload(
                action: "import_confirm",
                ["entries": Self.entryDicts(entries), "preview_digest": digest, "confirmed": confirmed]))
        guard result.schema == "voice_import_confirm_v1" else {
            throw ScarecrowVoiceClipError.pageRejected("import confirm schema mismatch")
        }
        return result
    }

    private static func entryDicts(_ entries: [ScarecrowVoiceImportEntry]) -> [[String: String]] {
        entries.map { ["label": $0.label, "name": $0.name] }
    }
}
