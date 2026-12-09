import Foundation

/// The Name the owner typed during Capture, read back from `transcript.jsonl`.
///
/// Stop applies that Name by renaming the folder. When Stop never finished (an interrupted or
/// recovered recording) the Library still shows what the owner typed instead of a bare date.
/// The projection mirrors `scarecrow/annotations.py`: identified notes can be updated or deleted
/// by later `annotation_update` / `annotation_delete` events that carry an operation id.
enum ScarecrowMacTypedRecordingName {
    static let maxTranscriptBytes = 16 * 1_024 * 1_024
    static let maxNameLength = 128

    static func read(session: URL) -> String? {
        let url = session.appendingPathComponent("transcript.jsonl")
        guard let values = try? url.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey, .fileSizeKey]),
              values.isRegularFile == true, values.isSymbolicLink != true,
              let size = values.fileSize, size <= maxTranscriptBytes,
              let data = try? Data(contentsOf: url, options: .mappedIfSafe) else { return nil }
        return project(data)
    }

    static func project(_ data: Data) -> String? {
        struct Note { let id: String?; let tag: String; var text: String }
        var notes: [Note] = []
        var indexByID: [String: Int] = [:]
        var deleted: Set<String> = []
        var operationIDs: Set<String> = []
        let note = Data("note".utf8), annotation = Data("annotation_".utf8)
        for line in data.split(separator: UInt8(ascii: "\n")) {
            // Speech lines are the bulk of the file; only parse lines that can be annotations.
            guard line.range(of: note) != nil || line.range(of: annotation) != nil,
                  let event = try? JSONSerialization.jsonObject(with: Data(line)) as? [String: Any],
                  let type = event["type"] as? String else { continue }
            let id = annotationIdentifier(event["annotation_id"])
            switch type {
            case "note":
                let tag = (event["tag"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines).uppercased()
                let text = event["text"] as? String ?? ""
                guard event["annotation_id"] != nil else {
                    notes.append(.init(id: nil, tag: tag, text: text))
                    continue
                }
                // An identified create the recorder would refuse (a blank Name) never exists.
                guard let id, !tag.isEmpty, !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
                      indexByID[id] == nil, !deleted.contains(id) else { continue }
                indexByID[id] = notes.count
                notes.append(.init(id: id, tag: tag, text: text))
            case "annotation_update", "annotation_delete":
                // A replayed operation id is a no-op even when its target is inactive,
                // matching `annotations.project_annotations`.
                guard let id, let operationID = identifier(event["operation_id"]),
                      operationIDs.insert(operationID).inserted,
                      let index = indexByID[id], !deleted.contains(id) else { continue }
                if type == "annotation_delete" {
                    deleted.insert(id)
                } else if let text = event["text"] as? String,
                          !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    notes[index].text = text
                }
            default:
                continue
            }
        }
        let names = notes.filter { $0.tag == "NAME" && !($0.id.map(deleted.contains) ?? false) }
        guard let name = names.last?.text.trimmingCharacters(in: .whitespacesAndNewlines),
              !name.isEmpty else { return nil }
        return String(name.prefix(maxNameLength))
    }

    /// Parses an annotation ID as a UUID, accepting the dashed spelling in either case and the
    /// legacy bare 32-hex spelling. Returns nil for anything else.
    static func uuid(from value: String) -> UUID? {
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        if let id = UUID(uuidString: trimmed) { return id }
        guard trimmed.count == 32, trimmed.allSatisfy({ $0.isASCII && $0.isHexDigit }) else { return nil }
        let digits = Array(trimmed)
        let groups = [0..<8, 8..<12, 12..<16, 16..<20, 20..<32]
        return UUID(uuidString: groups.map { String(digits[$0]) }.joined(separator: "-"))
    }

    /// Canonical key for an annotation ID: UUID spellings share one lowercase dashed key, and
    /// any other bounded ID stays readable so old recordings keep their notes.
    private static func annotationIdentifier(_ value: Any?) -> String? {
        guard let text = identifier(value) else { return nil }
        return uuid(from: text)?.uuidString.lowercased() ?? text
    }

    private static func identifier(_ value: Any?) -> String? {
        guard let text = (value as? String)?.trimmingCharacters(in: .whitespacesAndNewlines),
              !text.isEmpty, text.count <= 128 else { return nil }
        return text
    }
}
