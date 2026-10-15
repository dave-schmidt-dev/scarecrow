import Foundation

/// One person in the Participants editor: a name and the side of the Mac they are heard on.
public struct ScarecrowParticipantRow: Identifiable, Equatable, Sendable {
    /// Mic: in the room with this Mac. System: heard through this Mac (calls, videos, podcasts).
    public enum Side: String, CaseIterable, Sendable {
        case mic, system

        public var title: String { self == .mic ? "Mic" : "System" }
    }

    /// The editor's one line on choosing a side.
    public static let sidesHelp =
        "Mic: people in the room with this Mac. System: people heard through this Mac (calls, videos, podcasts)."

    public let id: UUID
    public var name: String
    public var side: Side
    public var organization = ""
    public var organizationRole: ScarecrowOrganizationRole = .absent
    public var participantID: UUID?
    public var metadataRevision: Int?
    public var memberID: String?
    public var metadataHome: String?

    public init(id: UUID = UUID(), name: String = "", side: Side = .system) {
        self.id = id
        self.name = name
        self.side = side
    }
}

/// How a save from the annotation pane reaches the recorder.
public enum ScarecrowAnnotationSaveRoute: Equatable, Sendable {
    /// Participants typed before Record, held until a session starts.
    case stage
    /// Replace the text of a saved annotation.
    case update(ScarecrowMacSavedAnnotation)
    /// Add a new annotation.
    case create
}

/// The Participants editor's rows and the note text they stand for.
///
/// The recorder reads the note with `scarecrow/diarizer/speakers_note.py`, which is the
/// contract: `parse` reads any note the app or the CLI syntax produces the way Python does,
/// and `serialize` writes the canonical `mic:"A","B" sys:"C"` that Python reads back to the
/// same names and sides.
public struct ScarecrowParticipantRows: Equatable, Sendable {
    /// The live roster's limit, `MAX_ROSTER_MEMBERS` in `scarecrow/live_speaker_roster.py`.
    public static let maximumRows = 12
    /// `MAX_NAME_LENGTH` in `scarecrow/live_speaker_labels.py`; the roster refuses longer names.
    public static let maximumNameLength = 80
    /// Note syntax a name cannot carry: the quote, the name separator, and the escape inside a
    /// quoted name. A colon is kept; `savedName` handles a `mic:`/`sys:` Python would split at.
    static let syntaxCharacters: Set<Character> = ["\"", ",", "\\"]

    public private(set) var rows: [ScarecrowParticipantRow]
    public var metadataNoteSHA256: String?
    public var metadataRosterRevision: String?
    public var originalNote: String?
    public var sourceNote: String?

    public mutating func setOrganization(_ value: String, for id: UUID) {
        if let index = rows.firstIndex(where: { $0.id == id }) { rows[index].organization = value }
    }
    public mutating func setOrganizationRole(_ value: ScarecrowOrganizationRole, for id: UUID) {
        if let index = rows.firstIndex(where: { $0.id == id }) { rows[index].organizationRole = value }
    }
    public var hasOrganizationMetadata: Bool { rows.contains { !$0.organization.isEmpty || $0.organizationRole != .absent || $0.participantID != nil } }
    public mutating func bindMetadata(context: [String: Any], members: [[String: Any]], metadata: ScarecrowParticipantMetadataEnvelope?) throws {
        guard recordingWireInteger(context["version"]) == 1,
              let digest = context["note_sha256"] as? String, digest.count == 64,
              let revision = context["roster_revision"] as? String, !revision.isEmpty else { throw ScarecrowBridgeClientError.invalidFrame }
        if let oldDigest = metadataNoteSHA256, oldDigest != digest, note == originalNote {
            throw ScarecrowBridgeClientError.commandFailed("The source Participants note changed. Your draft is kept; reload the list.", code: "stale")
        }
        if let oldRevision = metadataRosterRevision, oldRevision != revision, note == originalNote {
            throw ScarecrowBridgeClientError.commandFailed("The participant association changed. Your draft is kept; reload the Participants list.", code: "stale")
        }
        for index in rows.indices where !Self.canonicalName(rows[index].name).isEmpty {
            let home = rows[index].side == .mic ? "mic" : "sys"
            let name = Self.savedName(rows[index].name)
            let bareName = sourceNote.map { Self.scan($0).bare.contains(name) } ?? false
            let matches = members.filter { ($0["name"] as? String) == name && (($0["home"] as? String) == home || (bareName && ($0["home"] as? String) == "any")) }
            guard matches.count == 1, let member = matches.first?["id"] as? String else {
                throw ScarecrowBridgeClientError.commandFailed("The participant association changed. Your draft is kept; reload the Participants list.", code: "stale")
            }
            rows[index].memberID = member
            rows[index].metadataHome = matches.first?["home"] as? String
            if let existing = metadata?.participants.first(where: { $0.memberID == member }) {
                if let participant = rows[index].participantID, participant != existing.participantID { throw ScarecrowBridgeClientError.invalidFrame }
                if let revision = rows[index].metadataRevision, revision != existing.revision {
                    throw ScarecrowBridgeClientError.commandFailed("Participant metadata changed. Your draft is kept; reload the list.", code: "stale")
                }
                rows[index].participantID = existing.participantID; rows[index].metadataRevision = existing.revision
                // Populate only untouched organization fields during initial binding.
                if originalNote == nil && rows[index].organization.isEmpty && rows[index].organizationRole == .absent {
                    rows[index].organization = existing.organization; rows[index].organizationRole = existing.organizationRole
                }
            }
        }
        metadataNoteSHA256 = digest; metadataRosterRevision = revision
        if originalNote == nil { originalNote = note }
    }
    public func metadataEnvelope() throws -> ScarecrowParticipantMetadataEnvelope {
        guard let digest = metadataNoteSHA256, let roster = metadataRosterRevision else { throw ScarecrowBridgeClientError.invalidFrame }
        let participants = try rows.filter { !Self.canonicalName($0.name).isEmpty }.map { row -> ScarecrowParticipantMetadata in
            guard let member = row.memberID else { throw ScarecrowBridgeClientError.invalidFrame }
            let value = ScarecrowParticipantMetadata(participantID: row.participantID ?? UUID(), revision: row.metadataRevision.map { $0 + 1 } ?? 0,
                memberID: member, name: Self.savedName(row.name), home: row.metadataHome ?? (row.side == .mic ? "mic" : "sys"), organization: row.organization, organizationRole: row.organizationRole)
            guard value.isValid else { throw ScarecrowBridgeClientError.commandFailed("Organization must be one line of at most 80 characters.", code: "invalid_command") }
            return value
        }
        return .init(noteSHA256: digest, rosterRevision: roster, participants: participants)
    }

    /// Starts from `rows`, or from one empty System row when there are none.
    public init(rows: [ScarecrowParticipantRow] = []) {
        self.rows = rows.isEmpty ? [ScarecrowParticipantRow()] : rows
    }

    /// Rows for a saved, staged or recalled note.
    public init(note: String) {
        self.init(rows: Self.parse(note))
        self.sourceNote = note
    }

    /// True when no row holds a name, so a save would clear the list.
    public var isEmpty: Bool { rows.allSatisfy { Self.canonicalName($0.name).isEmpty } }

    /// False at the roster limit: the Add person control and Return stop adding rows.
    public var canAddRow: Bool { rows.count < Self.maximumRows }

    /// The note this list saves as.
    public var note: String { Self.serialize(rows) }

    /// The names by side, for reading: `Mic: A, B · System: C`.
    public var summary: String {
        let named = rows.filter { !Self.canonicalName($0.name).isEmpty }
        return ScarecrowParticipantRow.Side.allCases.compactMap { side in
            let names = named.filter { $0.side == side }.map { Self.canonicalName($0.name) }
            return names.isEmpty ? nil : "\(side.title): \(names.joined(separator: ", "))"
        }.joined(separator: " · ")
    }

    public mutating func setName(_ name: String, for id: UUID) {
        guard let index = rows.firstIndex(where: { $0.id == id }) else { return }
        rows[index].name = Self.sanitize(name)
    }

    public mutating func setSide(_ side: ScarecrowParticipantRow.Side, for id: UUID) {
        guard let index = rows.firstIndex(where: { $0.id == id }) else { return }
        rows[index].side = side
    }

    /// Appends an empty row on the side of the row above it. Returns its id, or nil at the limit.
    @discardableResult
    public mutating func addRow() -> UUID? {
        guard canAddRow else { return nil }
        let row = ScarecrowParticipantRow(side: rows.last?.side ?? .system)
        rows.append(row)
        return row.id
    }

    /// Removes a row; removing the only row leaves one empty row.
    public mutating func removeRow(_ id: UUID) {
        rows.removeAll { $0.id == id }
        if rows.isEmpty { rows = [ScarecrowParticipantRow()] }
    }

    /// Return in a row's name field never saves. On a named row it moves to the next row,
    /// adding one when this was the last and the limit allows. Returns the row to focus, or
    /// nil when Return does nothing (an empty row, or the last row at the limit).
    public mutating func returnPressed(in id: UUID) -> UUID? {
        guard let index = rows.firstIndex(where: { $0.id == id }),
              !Self.canonicalName(rows[index].name).isEmpty
        else { return nil }
        if index + 1 < rows.count { return rows[index + 1].id }
        return addRow()
    }

    // MARK: Prefill and save routing

    /// Where an opened editor takes its rows from.
    public enum PrefillSource: Equatable, Sendable {
        case staged(String)
        case saved(ScarecrowMacSavedAnnotation)
        case empty
    }

    /// Staged Participants first, then (in a live session) the latest saved Participants note,
    /// else one empty row. A saved note from an ended session never fills the idle editor.
    public static func prefillSource(
        staged: String?, saved: [ScarecrowMacSavedAnnotation], canAnnotate: Bool
    ) -> PrefillSource {
        if let staged, !staged.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            return .staged(staged)
        }
        if canAnnotate, let latest = latestSaved(in: saved) { return .saved(latest) }
        return .empty
    }

    /// The Participants note the recorder's roster follows: the last one created.
    public static func latestSaved(
        in saved: [ScarecrowMacSavedAnnotation]
    ) -> ScarecrowMacSavedAnnotation? {
        saved.last { $0.command == ScarecrowMacAnnotationCategory.speakers.command }
    }

    /// Before Record the list is staged. In a live session a save edits the latest note, whose
    /// update re-applies the roster, whichever note is selected, so the list is never split
    /// across notes; only a session without a Participants note creates one.
    public static func saveRoute(
        selected: ScarecrowMacSavedAnnotation?,
        saved: [ScarecrowMacSavedAnnotation],
        canAnnotate: Bool,
        canStage: Bool
    ) -> ScarecrowAnnotationSaveRoute {
        if selected == nil, !canAnnotate, canStage { return .stage }
        if let target = editTarget(selected: selected, saved: saved, canAnnotate: canAnnotate) {
            return .update(target)
        }
        return .create
    }

    /// The Participants note a save edits and the editor shows: in a live session the latest
    /// one, which the roster follows, whichever note is selected; otherwise the selected note.
    public static func editTarget(
        selected: ScarecrowMacSavedAnnotation?, saved: [ScarecrowMacSavedAnnotation], canAnnotate: Bool
    ) -> ScarecrowMacSavedAnnotation? {
        canAnnotate ? latestSaved(in: saved) ?? selected : selected
    }

    /// An empty list may only clear what is staged: the recorder refuses an empty note.
    public func canSave(via route: ScarecrowAnnotationSaveRoute) -> Bool {
        route == .stage || !isEmpty
    }

    // MARK: Names

    /// What a name field keeps of typed or pasted text: no note syntax, line breaks as spaces,
    /// and at most `maximumNameLength` code points (Python counts code points).
    public static func sanitize(_ name: String) -> String {
        var result = ""
        var scalars = 0
        for character in name where !syntaxCharacters.contains(character) {
            let kept: Character = character.isWhitespace ? " " : character
            scalars += kept.unicodeScalars.count
            guard scalars <= maximumNameLength else { break }
            result.append(kept)
        }
        return result
    }

    /// The name as saved: sanitized, inner whitespace collapsed, trimmed.
    static func canonicalName(_ name: String) -> String {
        sanitize(name).split(whereSeparator: \.isWhitespace).joined(separator: " ")
    }

    /// The name as the note carries it: canonical, minus the colon of any `mic:`/`sys:` that
    /// runs on from earlier text, where Python would split the note. Python never reads such a
    /// name from a note, so only typed text changes.
    static func savedName(_ name: String) -> String {
        var scalars = Array(canonicalName(name).unicodeScalars)
        while let index = scalars.indices.dropFirst().first(where: {
            !scalars[$0 - 1].properties.isWhitespace && startsPrefix(scalars, at: $0)
        }) {
            scalars.remove(at: index + 3)
        }
        return String(String.UnicodeScalarView(scalars))
    }

    /// Case-insensitive identity, as Python's roster de-duplicates with `casefold`.
    static func identity(_ name: String) -> String {
        name.folding(options: [.caseInsensitive], locale: nil)
    }

    // MARK: Note syntax

    /// `mic:"A","B" sys:"C","D"`: named rows only, de-duplicated case-insensitively (first row
    /// wins), every name quoted, an empty side omitted. All rows empty gives "". A name that
    /// starts with `mic:`/`sys:` is written after a space inside its quotes, which Python trims,
    /// so it is not split off as a prefix.
    public static func serialize(_ rows: [ScarecrowParticipantRow]) -> String {
        var seen = Set<String>()
        var groups: [ScarecrowParticipantRow.Side: [String]] = [:]
        for row in rows {
            let name = savedName(row.name)
            guard !name.isEmpty, seen.insert(identity(name)).inserted else { continue }
            groups[row.side, default: []].append(name)
        }
        return [(ScarecrowParticipantRow.Side.mic, "mic:"), (.system, "sys:")].compactMap { side, prefix in
            guard let names = groups[side], !names.isEmpty else { return nil }
            return prefix + names.map { name in
                startsPrefix(Array(name.unicodeScalars), at: 0) ? "\" \(name)\"" : "\"\(name)\""
            }.joined(separator: ",")
        }.joined(separator: " ")
    }

    /// Rows for a note, in `speakers_note_homes` order (mic, sys, then bare names, which go to
    /// Mic), de-duplicated case-insensitively as the roster does. Never truncated to the limit:
    /// a longer note shows every name.
    public static func parse(_ note: String) -> [ScarecrowParticipantRow] {
        let (mic, sys, bare) = scan(note)
        let named: [(String, ScarecrowParticipantRow.Side)] =
            mic.map { ($0, .mic) } + sys.map { ($0, .system) } + bare.map { ($0, .mic) }
        var seen = Set<String>()
        return named.compactMap { name, side in
            let kept = canonicalName(name)
            guard !kept.isEmpty, seen.insert(identity(kept)).inserted else { return nil }
            return ScarecrowParticipantRow(name: kept, side: side)
        }
    }

    /// `_scan_speakers_note`: a repeated `mic:`/`sys:` group replaces the earlier one; bare
    /// names accumulate without the conjunctions "and" and "&".
    static func scan(_ note: String) -> (mic: [String], sys: [String], bare: [String]) {
        var mic: [String] = []
        var sys: [String] = []
        var bare: [String] = []
        for token in tokenize(note) {
            let scalars = Array(token.unicodeScalars)
            if hasPrefix(scalars, at: 0, "mic:") {
                mic = names(in: scalars.dropFirst(4))
            } else if hasPrefix(scalars, at: 0, "sys:") {
                sys = names(in: scalars.dropFirst(4))
            } else {
                bare += names(in: scalars[...])
            }
        }
        return (mic, sys, bare.filter { !["and", "&"].contains($0.lowercased()) })
    }

    /// `_tokenize_speakers_note`: shell-style words, each split again before a `mic:`/`sys:`
    /// prefix that runs on from earlier text. Unbalanced quoting falls back to whitespace.
    static func tokenize(_ note: String) -> [String] {
        let words = shellWords(note)
            ?? note.unicodeScalars.split(whereSeparator: \.properties.isWhitespace).map {
                String(String.UnicodeScalarView($0))
            }
        return words.flatMap { word -> [String] in
            let scalars = Array(word.unicodeScalars)
            var parts: [String] = []
            var start = 0
            for index in scalars.indices.dropFirst()
            where !scalars[index - 1].properties.isWhitespace && startsPrefix(scalars, at: index) {
                parts.append(String(String.UnicodeScalarView(scalars[start..<index])))
                start = index
            }
            parts.append(String(String.UnicodeScalarView(scalars[start...])))
            return parts.filter { !$0.isEmpty }
        }
    }

    /// Python's `shlex.split(text, comments=False)`: whitespace-separated words, single and
    /// double quotes, backslash escapes (inside double quotes only before `"` or `\`).
    /// Returns nil where shlex raises (an open quote or a trailing backslash).
    static func shellWords(_ text: String) -> [String]? {
        let whitespace: Set<Unicode.Scalar> = [" ", "\t", "\r", "\n"]
        var words: [String] = []
        var word = String.UnicodeScalarView()
        var inWord = false
        var quote: Unicode.Scalar?
        var escaping = false
        for scalar in text.unicodeScalars {
            if escaping {
                if let quote, scalar != "\\", scalar != quote { word.append("\\") }
                word.append(scalar)
                escaping = false
            } else if let open = quote {
                if scalar == open {
                    quote = nil
                } else if open == "\"" && scalar == "\\" {
                    escaping = true
                } else {
                    word.append(scalar)
                }
            } else if whitespace.contains(scalar) {
                if inWord { words.append(String(word)) }
                word = String.UnicodeScalarView()
                inWord = false
            } else {
                inWord = true
                if scalar == "\"" || scalar == "'" {
                    quote = scalar
                } else if scalar == "\\" {
                    escaping = true
                } else {
                    word.append(scalar)
                }
            }
        }
        guard !escaping, quote == nil else { return nil }
        if inWord { words.append(String(word)) }
        return words
    }

    /// Comma-separated names with surrounding whitespace removed and empties dropped.
    private static func names(in scalars: ArraySlice<Unicode.Scalar>) -> [String] {
        scalars.split(separator: ",", omittingEmptySubsequences: false).compactMap { part in
            let name = String(String.UnicodeScalarView(part)).trimmingCharacters(in: .whitespacesAndNewlines)
            return name.isEmpty ? nil : name
        }
    }

    /// The letters `_PREFIX_GLUE_RE` matches for `mic:` and `sys:` under `(?i)`: Python's case
    /// folding also takes `İ` and `ı` for `i`, and `ſ` for `s`.
    private static let prefixLetters: [[Set<Unicode.Scalar>]] = [
        [["m", "M"], ["i", "I", "\u{130}", "\u{131}"], ["c", "C"], [":"]],
        [["s", "S", "\u{17F}"], ["y", "Y"], ["s", "S", "\u{17F}"], [":"]],
    ]

    /// A `mic:`/`sys:` at `index` as Python's glue regex sees it.
    private static func startsPrefix(_ scalars: [Unicode.Scalar], at index: Int) -> Bool {
        prefixLetters.contains { letters in
            index + letters.count <= scalars.count
                && zip(scalars[index...], letters).allSatisfy { scalar, allowed in allowed.contains(scalar) }
        }
    }

    /// ASCII case-insensitive match of `prefix` at `index`, as `_scan_speakers_note`'s
    /// `lower().startswith`.
    private static func hasPrefix(_ scalars: [Unicode.Scalar], at index: Int, _ prefix: String) -> Bool {
        let expected = Array(prefix.unicodeScalars)
        guard index + expected.count <= scalars.count else { return false }
        return zip(scalars[index...], expected).allSatisfy { actual, wanted in
            actual == wanted || (actual.isASCII && Character(actual).lowercased() == String(wanted))
        }
    }
}
