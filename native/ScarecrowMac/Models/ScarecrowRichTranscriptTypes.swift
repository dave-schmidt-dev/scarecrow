import CoreFoundation
import CryptoKit
import Foundation
import ScarecrowShared

/// Strict shared decoding for immutable citation evidence. Offsets remain codepoints.
enum ScarecrowRichWire {
    static func invalid() -> ScarecrowBridgeClientError { .invalidFrame }
    static func object(_ raw: Any?, _ keys: Set<String>) throws -> [String: Any] {
        guard let raw = raw as? [String: Any], Set(raw.keys) == keys else { throw invalid() }
        return raw
    }
    static func integer(_ raw: Any?) throws -> Int {
        guard let number = raw as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
              !["d", "f"].contains(String(cString: number.objCType)),
              let n = Int(number.stringValue), n >= 0 else { throw invalid() }; return n
    }
    static func boolean(_ raw: Any?) throws -> Bool {
        guard let b = recordingWireBoolean(raw) else { throw invalid() }; return b
    }
    static func text(_ raw: Any?, _ bytes: Int, controls: Bool = false) throws -> String {
        guard let s = raw as? String, !s.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty, s.utf8.count <= bytes,
              controls || !s.unicodeScalars.contains(where: { $0.value < 32 || (127...159).contains($0.value) }) else { throw invalid() }
        return s
    }
    static func identifier(_ raw: Any?) throws -> String {
        let s = try text(raw, 128)
        guard s.range(of: #"^[A-Za-z0-9_-]{1,128}$"#, options: .regularExpression) != nil else { throw invalid() }; return s
    }
    static func digest(_ raw: Any?) throws -> String {
        guard let s = raw as? String, ScarecrowHex.isLowercaseSHA256(s) else { throw invalid() }; return s
    }
    static func key(_ raw: Any?) throws -> String {
        let s = try text(raw, 67)
        guard s.hasPrefix("rk:"), ScarecrowHex.isLowercaseSHA256(String(s.dropFirst(3))) else { throw invalid() }; return s
    }
    static func nullable(_ raw: Any?) throws -> String? {
        guard let raw else { throw invalid() }
        if raw is NSNull { return nil }
        return try text(raw, 512)
    }
    static func exact(_ lhs: String, _ rhs: String) -> Bool { lhs.utf8.elementsEqual(rhs.utf8) }
    static func sha(_ bytes: Data) -> String { SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined() }
    /// JSONSerialization otherwise silently accepts duplicate object keys.
    static func json(_ data: Data) throws -> [String: Any] {
        guard data.count <= 2*1024*1024, let text = String(data: data, encoding: .utf8) else { throw invalid() }
        let chars = Array(text.unicodeScalars)
        var index = 0, stack: [Set<String>?] = []
        while index < chars.count {
            let c = chars[index]
            if c == "{" { stack.append([]) }
            else if c == "[" { stack.append(nil) }
            else if c == "}" || c == "]" { guard !stack.isEmpty else { throw invalid() }; stack.removeLast() }
            else if c == "\"" {
                let start = index; index += 1
                while index < chars.count {
                    if chars[index] == "\\" { index += 2; continue }
                    if chars[index] == "\"" { break }; index += 1
                }
                guard index < chars.count else { throw invalid() }
                var next = index+1
                while next < chars.count && CharacterSet.whitespacesAndNewlines.contains(chars[next]) { next += 1 }
                if next < chars.count, chars[next] == ":", !stack.isEmpty, var keys = stack[stack.count-1] {
                    let token = String(String.UnicodeScalarView(chars[start...index]))
                    guard let key = try JSONSerialization.jsonObject(with: Data(token.utf8), options: .fragmentsAllowed) as? String,
                          keys.insert(key).inserted else { throw invalid() }
                    stack[stack.count-1] = keys
                }
            }
            guard stack.count <= 32 else { throw invalid() }; index += 1
        }
        guard stack.isEmpty, let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else { throw invalid() }
        return object
    }
}

struct ScarecrowRichInput: Equatable, Hashable {
    let recordingKey, admissionDigest, inputDigest, sourceDigest, projectionDigest: String
    let revision: Int
    init(_ value: Any?) throws {
        let v = try ScarecrowRichWire.object(value, ["recording_key", "admission_digest", "input_digest", "source_digest", "projection_digest", "revision"])
        recordingKey = try ScarecrowRichWire.key(v["recording_key"])
        admissionDigest = try ScarecrowRichWire.digest(v["admission_digest"])
        inputDigest = try ScarecrowRichWire.digest(v["input_digest"])
        sourceDigest = try ScarecrowRichWire.digest(v["source_digest"])
        projectionDigest = try ScarecrowRichWire.digest(v["projection_digest"])
        revision = try ScarecrowRichWire.integer(v["revision"])
    }
}

struct ScarecrowRichSpan: Equatable, Hashable {
    let entryID: String
    let start, end: Int
    init(_ value: Any?) throws {
        let v = try ScarecrowRichWire.object(value, ["entry_id", "start", "end"])
        entryID = try ScarecrowRichWire.text(v["entry_id"], 128)
        start = try ScarecrowRichWire.integer(v["start"]); end = try ScarecrowRichWire.integer(v["end"])
        guard end > start, end <= 65536 else { throw ScarecrowRichWire.invalid() }
    }
}

/// Closed transcript/prior-summary union; a prior summary has no transcript entry.
struct ScarecrowRichReference: Equatable, Hashable {
    let origin: String
    let input: ScarecrowRichInput?
    let entryID: String?
    let projection, provenance: String?
    let originalSpan: ScarecrowRichSpan?
    let recordingKey, title, versionID, manifestDigest, summaryDigest, inputDigest, admissionDigest: String?
    let start, end: Int
    let quote: String
    let staleAtAdmission: Bool?
    init(_ value: Any?) throws {
        guard let raw = value as? [String: Any] else { throw ScarecrowRichWire.invalid() }
        origin = try ScarecrowRichWire.text(raw["origin"], 32)
        let transcript = origin == "transcript"
        let keys: Set<String> = transcript
            ? ["origin", "input", "entry_id", "projection", "start", "end", "quote", "provenance", "original_span"]
            : ["origin", "recording_key", "title", "version_id", "manifest_digest", "summary_digest", "input_digest", "admission_digest", "start", "end", "quote", "stale_at_admission"]
        let v = try ScarecrowRichWire.object(raw, keys)
        guard transcript || origin == "prior_summary" else { throw ScarecrowRichWire.invalid() }
        start = try ScarecrowRichWire.integer(v["start"]); end = try ScarecrowRichWire.integer(v["end"])
        quote = try ScarecrowRichWire.text(v["quote"], 4096)
        guard end > start, end-start == quote.unicodeScalars.count, end <= (transcript ? 65536 : 8*1024*1024) else { throw ScarecrowRichWire.invalid() }
        if transcript {
            input = try ScarecrowRichInput(v["input"]); entryID = try ScarecrowRichWire.text(v["entry_id"], 128)
            projection = try ScarecrowRichWire.text(v["projection"], 16)
            provenance = try ScarecrowRichWire.text(v["provenance"], 32)
            guard ["original", "effective"].contains(projection!), ["original", "human_correction", "human_addition"].contains(provenance!) else { throw ScarecrowRichWire.invalid() }
            originalSpan = v["original_span"] is NSNull ? nil : try ScarecrowRichSpan(v["original_span"])
            guard originalSpan == nil || (originalSpan?.entryID == entryID && projection == "effective") else { throw ScarecrowRichWire.invalid() }
            recordingKey = nil; title = nil; versionID = nil; manifestDigest = nil; summaryDigest = nil; inputDigest = nil; admissionDigest = nil; staleAtAdmission = nil
        } else {
            input = nil; entryID = nil; projection = nil; provenance = nil; originalSpan = nil
            recordingKey = try ScarecrowRichWire.key(v["recording_key"]); title = try ScarecrowRichWire.text(v["title"], 800)
            versionID = try ScarecrowRichWire.identifier(v["version_id"])
            manifestDigest = try ScarecrowRichWire.digest(v["manifest_digest"]); summaryDigest = try ScarecrowRichWire.digest(v["summary_digest"])
            inputDigest = try ScarecrowRichWire.digest(v["input_digest"]); admissionDigest = try ScarecrowRichWire.digest(v["admission_digest"])
            staleAtAdmission = try ScarecrowRichWire.boolean(v["stale_at_admission"])
        }
    }
}

struct ScarecrowRichItem: Identifiable, Equatable {
    let id, kind, section, text: String
    let owner: String?
    let done: Bool
    let references: [ScarecrowRichReference]
    init(_ raw: Any?, input: ScarecrowRichInput) throws {
        let v = try ScarecrowRichWire.object(raw, ["item_id", "kind", "section", "text", "owner", "done", "source_refs"])
        id = try ScarecrowRichWire.identifier(v["item_id"]); kind = try ScarecrowRichWire.text(v["kind"], 16)
        section = try ScarecrowRichWire.text(v["section"], 32); text = try ScarecrowRichWire.text(v["text"], 8192)
        owner = try ScarecrowRichWire.nullable(v["owner"]); done = try ScarecrowRichWire.boolean(v["done"])
        guard ["claim", "task", "quote"].contains(kind), ["summary", "key_points", "action_items"].contains(section),
              (kind == "task") == (section == "action_items"), kind == "task" || (!done && owner == nil),
              text == text.trimmingCharacters(in: .whitespacesAndNewlines),
              owner.map({ !$0.contains("(") && !$0.contains(")") && $0.utf8.count <= 128 }) ?? true,
              let refs = v["source_refs"] as? [Any], refs.count <= 16 else { throw ScarecrowRichWire.invalid() }
        references = try refs.map(ScarecrowRichReference.init)
        guard Set(references).count == references.count, references.allSatisfy({ $0.input == nil || $0.input == input }),
              kind != "quote" || references.isEmpty || references.contains(where: { ScarecrowRichWire.exact($0.quote, text) }) else { throw ScarecrowRichWire.invalid() }
    }
}

struct ScarecrowRichArtifact: Equatable {
    let input: ScarecrowRichInput
    let versionID, summaryDigest: String
    let items: [ScarecrowRichItem]
    init(_ data: Data) throws {
        let root = try ScarecrowRichWire.object(ScarecrowRichWire.json(data), ["schema_version", "version", "items"])
        guard try ScarecrowRichWire.integer(root["schema_version"]) == 1 else { throw ScarecrowRichWire.invalid() }
        let version = try ScarecrowRichWire.object(root["version"], ["input", "version_id", "summary_digest"])
        input = try ScarecrowRichInput(version["input"]); versionID = try ScarecrowRichWire.identifier(version["version_id"])
        summaryDigest = try ScarecrowRichWire.digest(version["summary_digest"])
        guard let rows = root["items"] as? [Any], rows.count <= 256 else { throw ScarecrowRichWire.invalid() }
        let admitted = input
        items = try rows.map { try ScarecrowRichItem($0, input: admitted) }
        guard Set(items.map(\.id)).count == items.count, items.reduce(0, { $0+$1.references.count }) <= 1024 else { throw ScarecrowRichWire.invalid() }
    }
    /// Mirrors rich_transcript/render.py, proving the whole body before ranges attach.
    var rendered: (text: String, ranges: [String: Range<Int>]) {
        var text = "", ranges: [String: Range<Int>] = [:]
        for (heading, section) in [("Summary", "summary"), ("Key Points", "key_points"), ("Action Items", "action_items")] {
            if section == "action_items" && !items.contains(where: { $0.kind == "task" }) { continue }
            text += (text.isEmpty ? "" : "\n\n") + "## " + heading
            for item in items where item.section == section {
                var prefix = section == "summary" ? (item.kind == "quote" ? "> " : "") : "- "
                if section == "action_items" { prefix = (item.done ? "- [x] " : "- [ ] ") + (item.owner.map { "(\(Self.escape($0))) " } ?? "") }
                text += (section == "summary" ? "\n\n" : "\n") + prefix
                let start = text.unicodeScalars.count; text += Self.escape(item.text)
                ranges[item.id] = start..<text.unicodeScalars.count
            }
        }
        return (text, ranges)
    }
    static func escape(_ text: String) -> String {
        let escaped = text.unicodeScalars.map { "\\`*_{}[]<>()!#|~".unicodeScalars.contains($0) ? "\\"+String($0) : String($0) }.joined()
        if let regex = try? NSRegularExpression(pattern: #"^([0-9]{1,9})\.(?=\s)"#), regex.firstMatch(in: escaped, range: NSRange(escaped.startIndex..., in: escaped)) != nil {
            return regex.stringByReplacingMatches(in: escaped, range: NSRange(escaped.startIndex..., in: escaped), withTemplate: "$1\\\\.")
        }
        if let first = escaped.first, "-+=".contains(first), escaped.dropFirst().first?.isWhitespace == true { return "\\"+escaped }
        return escaped
    }
}

struct ScarecrowRichLocation: Equatable, Identifiable {
    let itemID: String
    let refIndex: Int
    let origin, state: String
    let entryID, provenance: String?
    let start, end: Int?
    let originalSpan: ScarecrowRichSpan?
    let sourceDigest, address: String?
    var id: String { "\(itemID):\(refIndex)" }
    var canJump: Bool { origin == "transcript" && ["exact", "shifted"].contains(state) && start != nil && end != nil }
    init(_ raw: Any?, artifact: ScarecrowRichArtifact) throws {
        guard let v = raw as? [String: Any] else { throw ScarecrowRichWire.invalid() }
        let selectedID = try ScarecrowRichWire.identifier(v["item_id"])
        itemID = selectedID; refIndex = try ScarecrowRichWire.integer(v["ref_index"])
        guard let item = artifact.items.first(where: { $0.id == selectedID }), item.references.indices.contains(refIndex) else { throw ScarecrowRichWire.invalid() }
        let ref = item.references[refIndex]; origin = try ScarecrowRichWire.text(v["origin"], 32); state = try ScarecrowRichWire.text(v["state"], 32)
        guard origin == ref.origin else { throw ScarecrowRichWire.invalid() }
        if origin == "transcript" {
            _ = try ScarecrowRichWire.object(v, ["item_id", "ref_index", "origin", "entry_id", "provenance", "state", "effective_start", "effective_end", "original_span", "entry_source_digest"])
            entryID = try ScarecrowRichWire.text(v["entry_id"], 128); provenance = try ScarecrowRichWire.text(v["provenance"], 32)
            guard entryID == ref.entryID, provenance == ref.provenance, ["exact", "shifted", "changed", "deleted", "unavailable"].contains(state) else { throw ScarecrowRichWire.invalid() }
            start = v["effective_start"] is NSNull ? nil : try ScarecrowRichWire.integer(v["effective_start"])
            end = v["effective_end"] is NSNull ? nil : try ScarecrowRichWire.integer(v["effective_end"])
            originalSpan = v["original_span"] is NSNull ? nil : try ScarecrowRichSpan(v["original_span"])
            if v["entry_source_digest"] is NSNull { sourceDigest = nil }
            else if provenance == "human_addition", v["entry_source_digest"] as? String == "" { sourceDigest = "" }
            else { sourceDigest = try ScarecrowRichWire.digest(v["entry_source_digest"]) }
            address = nil
            guard ["exact", "shifted"].contains(state) ? (start != nil && end != nil && end! > start! && end! <= 65536 && end!-start! == ref.quote.unicodeScalars.count && sourceDigest != nil) : (start == nil && end == nil),
                  originalSpan == nil || originalSpan?.entryID == entryID else { throw ScarecrowRichWire.invalid() }
        } else {
            _ = try ScarecrowRichWire.object(v, ["item_id", "ref_index", "origin", "recording_key", "title", "version_id", "state", "address", "stale_at_admission", "summary_start", "summary_end"])
            guard try ScarecrowRichWire.key(v["recording_key"]) == ref.recordingKey,
                  ScarecrowRichWire.exact(try ScarecrowRichWire.text(v["title"], 800), ref.title ?? ""),
                  try ScarecrowRichWire.identifier(v["version_id"]) == ref.versionID,
                  try ScarecrowRichWire.boolean(v["stale_at_admission"]) == ref.staleAtAdmission,
                  ["exact", "unavailable"].contains(state) else { throw ScarecrowRichWire.invalid() }
            address = try ScarecrowRichWire.nullable(v["address"])
            start = v["summary_start"] is NSNull ? nil : try ScarecrowRichWire.integer(v["summary_start"])
            end = v["summary_end"] is NSNull ? nil : try ScarecrowRichWire.integer(v["summary_end"])
            guard state == "exact" ? (address != nil && start == ref.start && end == ref.end) : (address == nil && start == nil && end == nil) else { throw ScarecrowRichWire.invalid() }
            entryID = nil; provenance = nil; originalSpan = nil; sourceDigest = nil
        }
    }
}

/// Only decoded generated metadata may be echoed to the review service.
struct ScarecrowRichReviewIdentity: Equatable, Sendable {
    let itemID, kind, section: String
    let binding: [String: String]
    var done: Bool
    init?(_ raw: [String: Any]) {
        guard let id = try? ScarecrowRichWire.identifier(raw["item_id"]), raw["kind"] as? String == "task",
              raw["section"] as? String == "action_items", let done = recordingWireBoolean(raw["done"]),
              let binding = raw["item_binding"] as? [String: String],
              Set(binding.keys) == ["version_id", "manifest_digest", "summary_digest", "input_digest", "admission_digest"],
              (try? ScarecrowRichWire.identifier(binding["version_id"])) != nil,
              binding.filter({ $0.key != "version_id" }).allSatisfy({ ScarecrowHex.isLowercaseSHA256($0.value) }),
              raw["owner"] is NSNull || raw["owner"] is String else { return nil }
        itemID = id; kind = "task"; section = "action_items"; self.binding = binding; self.done = done
    }
}
