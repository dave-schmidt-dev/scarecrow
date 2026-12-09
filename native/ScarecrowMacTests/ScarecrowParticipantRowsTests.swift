import XCTest
@testable import ScarecrowMac

/// The Participants rows editor's model: note syntax shared with
/// `scarecrow/diarizer/speakers_note.py`, Return and row limits, prefill and save routing.
/// Synthetic names only.
final class ScarecrowParticipantRowsTests: XCTestCase {
    typealias Rows = ScarecrowParticipantRows
    typealias Row = ScarecrowParticipantRow

    /// The exact notes the serializer writes for three synthetic lists. The same strings are
    /// parsed by Python in `tests/test_participants_rows_contract.py`; keep both in step.
    static let sharedFixtures: [(rows: [Row], note: String, parsed: [String])] = [
        (
            [Row(name: "Ada Quill", side: .mic), Row(name: "Bo Reyes", side: .mic), Row(name: "Cy Ng", side: .system)],
            #"mic:"Ada Quill","Bo Reyes" sys:"Cy Ng""#,
            ["Ada Quill/mic", "Bo Reyes/mic", "Cy Ng/system"]
        ),
        (
            [
                Row(name: "Dee O'Hara", side: .system), Row(name: "  Eli   Park-Vance ", side: .system),
                Row(name: "dee o'hara", side: .mic), Row(name: "Zoë Ångström", side: .system),
            ],
            #"sys:"Dee O'Hara","Eli Park-Vance","Zoë Ångström""#,
            ["Dee O'Hara/system", "Eli Park-Vance/system", "Zoë Ångström/system"]
        ),
        (
            [
                Row(name: #"Fay "Red" Lu"#, side: .mic), Row(name: "Gil, Jr.", side: .system),
                Row(name: "Hal sys:Ito", side: .system), Row(name: #"Ivy\"#, side: .mic),
            ],
            #"mic:"Fay Red Lu","Ivy" sys:"Gil Jr.","Hal sys:Ito""#,
            ["Fay Red Lu/mic", "Ivy/mic", "Gil Jr./system", "Hal sys:Ito/system"]
        ),
        (
            // A colon stays; a prefix Python would split off is spaced (at the start) or loses its colon.
            [Row(name: "Research: Alpha", side: .mic), Row(name: "SYS:Bo", side: .system), Row(name: "Halmıc:Ito", side: .system)],
            #"mic:"Research: Alpha" sys:" SYS:Bo","HalmıcIto""#,
            ["Research: Alpha/mic", "SYS:Bo/system", "HalmıcIto/system"]
        ),
    ]

    private func pairs(_ rows: [Row]) -> [String] { rows.map { "\($0.name)/\($0.side.rawValue)" } }

    // MARK: Note syntax

    func testSharedFixturesSerializeExactlyAndParseBack() {
        for fixture in Self.sharedFixtures {
            XCTAssertEqual(Rows.serialize(fixture.rows), fixture.note)
            XCTAssertEqual(pairs(Rows.parse(fixture.note)), fixture.parsed, fixture.note)
            XCTAssertEqual(Rows(note: fixture.note).note, fixture.note, "Round trip is stable")
        }
    }

    func testEveryNameIsQuotedAndAnEmptySideIsOmitted() {
        XCTAssertEqual(Rows.serialize([Row(name: "Ada Quill", side: .mic)]), #"mic:"Ada Quill""#)
        XCTAssertEqual(Rows.serialize([Row(name: "Bo", side: .system)]), #"sys:"Bo""#)
        XCTAssertEqual(
            Rows.serialize([Row(name: "Bo", side: .system), Row(name: "Ada", side: .mic)]),
            #"mic:"Ada" sys:"Bo""#, "Mic is written first whatever the row order")
    }

    func testEmptyRowsSerializeToNothingAndAreDropped() {
        XCTAssertEqual(Rows.serialize([Row(), Row(name: "   ", side: .mic)]), "")
        XCTAssertTrue(Rows(rows: [Row(), Row(name: " ")]).isEmpty)
        XCTAssertEqual(Rows.serialize([Row(), Row(name: "Ada", side: .mic), Row()]), #"mic:"Ada""#)
    }

    func testDuplicatesAreDroppedCaseInsensitivelyAcrossSides() {
        let rows = [Row(name: "Ada Quill", side: .system), Row(name: "ADA QUILL", side: .mic), Row(name: "Bo", side: .mic)]
        XCTAssertEqual(Rows.serialize(rows), #"mic:"Bo" sys:"Ada Quill""#, "The first row wins")
    }

    func testSyntaxCharactersAreStrippedFromTypedNames() {
        var rows = Rows()
        let id = rows.rows[0].id
        rows.setName(#"Ada, "Q" \Quill: mic:x"#, for: id)
        XCTAssertEqual(rows.rows[0].name, "Ada Q Quill: mic:x", "A colon is a name character")
        rows.setName("Ada\nQuill\tJr", for: id)
        XCTAssertEqual(rows.rows[0].name, "Ada Quill Jr", "Pasted line breaks become spaces")
        rows.setName("Ada ", for: id)
        XCTAssertEqual(rows.rows[0].name, "Ada ", "A space typed before the next word is kept while editing")
    }

    /// Python splits a note before a `mic:`/`sys:` (in its `(?i)` case set, so `ı` and `ſ` too) that
    /// runs on from earlier text: only that colon is dropped on save, and a name starting with one is
    /// written after a space inside its quotes. De-duplication compares the saved names.
    func testOnlyAPrefixPythonWouldSplitChangesOnSave() {
        let cases: [(String, String)] = [
            ("Research: Alpha", #"sys:"Research: Alpha""#), ("Hal sys:Ito", #"sys:"Hal sys:Ito""#),
            ("xmic::B", #"sys:"xmicB""#), ("Haſyſ:Ito", #"sys:"HaſyſIto""#), ("mIc:Bo", #"sys:" mIc:Bo""#),
        ]
        for (name, note) in cases {
            XCTAssertEqual(Rows.serialize([Row(name: name, side: .system)]), note, name)
            XCTAssertEqual(Rows(note: note).note, note, "Round trip is stable")
        }
        XCTAssertEqual(
            Rows.serialize([Row(name: "Halsys:Ito", side: .mic), Row(name: "halsysito", side: .system)]),
            #"mic:"HalsysIto""#)
    }

    func testNamesAreCappedAtTheRosterNameLength() {
        let long = String(repeating: "a", count: 100)
        XCTAssertEqual(Rows.sanitize(long).unicodeScalars.count, Rows.maximumNameLength)
        // Python counts code points: a two-scalar character is never split.
        let accented = String(repeating: "e\u{301}", count: 50)
        XCTAssertEqual(Rows.sanitize(accented).unicodeScalars.count, 80)
    }

    func testParseFollowsThePythonNoteRules() {
        // Each expectation is `speakers_note_homes` (bare names, home "any", go to Mic),
        // de-duplicated as the roster does.
        let cases: [(String, [String])] = [
            ("Ada,Bo", ["Ada/mic", "Bo/mic"]),
            ("mic:Ada sys:Bo,Cy", ["Ada/mic", "Bo/system", "Cy/system"]),
            ("mic:Ada,sys:Bo", ["Ada/mic", "Bo/system"]),
            ("mic:Ada mic:Bo", ["Bo/mic"]),
            ("Ada and Bo & Cy", ["Ada/mic", "Bo/mic", "Cy/mic"]),
            (#"sys:"Dr Quill",Bo"#, ["Dr Quill/system", "Bo/system"]),
            ("Ada sys:Bo", ["Bo/system", "Ada/mic"]),
            ("mic:Ada sys:ada,Bo", ["Ada/mic", "Bo/system"]),
            (#"mic:Ada\ Quill"#, ["Ada Quill/mic"]),
            ("sys:'Bo Reyes'", ["Bo Reyes/system"]),
            (#"sys:"Dee ""Red"" Lu",Cy"#, ["Dee Red Lu/system", "Cy/system"]),
            ("MIC:Ada SYS:Bo", ["Ada/mic", "Bo/system"]),
            (#"sys:"Halmıc:Ito""#, ["Hal/system", "mıc:Ito/mic"]),
            ("", []),
            ("and", []),
        ]
        for (note, expected) in cases {
            XCTAssertEqual(pairs(Rows.parse(note)), expected, note)
        }
    }

    /// Every case in `tests/fixtures/speakers_note_cases.json` also runs through
    /// `parse_speakers_note` in `tests/test_diarizer_notes_and_paths.py`.
    func testTheSharedSpeakersNoteFixtureMatchesPython() throws {
        let url = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("tests/fixtures/speakers_note_cases.json")
        let cases = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [[String: Any]])
        XCTAssertFalse(cases.isEmpty)
        for fixture in cases {
            let label = fixture["name"] as? String ?? "unnamed"
            let rows = Rows.parse(try XCTUnwrap(fixture["note"] as? String, label))
            XCTAssertEqual(rows.filter { $0.side == .mic }.map(\.name), fixture["mic"] as? [String], label)
            XCTAssertEqual(rows.filter { $0.side == .system }.map(\.name), fixture["sys"] as? [String], label)
        }
    }

    func testUnbalancedQuotesFallBackToWhitespaceSplitting() {
        // Python reads `"Ada` (the quote is kept); a row cannot hold a quote, so it is stripped.
        XCTAssertEqual(pairs(Rows.parse(#"sys:"Ada Quill"#)), ["Ada/system", "Quill/mic"])
        XCTAssertEqual(pairs(Rows.parse("Dee O'Hara")), ["Dee/mic", "O'Hara/mic"])
        XCTAssertNil(Rows.shellWords(#"mic:Ada\"#), "A trailing escape fails like shlex")
    }

    func testALongerNoteShowsEveryName() {
        let names = (1...14).map { "Guest \($0)" }
        let rows = Rows(note: "sys:" + names.map { "\"\($0)\"" }.joined(separator: ","))
        XCTAssertEqual(rows.rows.count, 14, "Prefill never drops people")
        XCTAssertFalse(rows.canAddRow)
    }

    func testSummaryReadsBySide() {
        XCTAssertEqual(Rows(note: #"sys:"Cy Ng" mic:"Ada Quill",Bo"#).summary, "Mic: Ada Quill, Bo · System: Cy Ng")
    }

    // MARK: Rows

    func testTheFirstRowIsSystemAndNewRowsInheritTheSideAbove() {
        var rows = Rows()
        XCTAssertEqual(rows.rows.map(\.side), [.system])
        rows.setSide(.mic, for: rows.rows[0].id)
        rows.addRow()
        XCTAssertEqual(rows.rows.map(\.side), [.mic, .mic])
    }

    func testReturnMovesOnAddsARowAtTheEndAndStopsAtTheLimit() {
        var rows = Rows()
        let first = rows.rows[0].id
        XCTAssertNil(rows.returnPressed(in: first), "Return on an empty row does nothing")
        XCTAssertEqual(rows.rows.count, 1)

        rows.setName("Ada", for: first)
        let second = rows.returnPressed(in: first)
        XCTAssertEqual(rows.rows.count, 2)
        XCTAssertEqual(second, rows.rows[1].id, "The last named row adds and focuses a new row")

        rows.setName("Bo", for: rows.rows[1].id)
        rows.addRow()
        XCTAssertEqual(rows.returnPressed(in: first), rows.rows[1].id, "A middle row moves to the next row")
        XCTAssertEqual(rows.rows.count, 3, "Moving on adds nothing")

        while rows.canAddRow { rows.addRow() }
        XCTAssertEqual(rows.rows.count, Rows.maximumRows)
        let last = rows.rows[Rows.maximumRows - 1].id
        rows.setName("Guest", for: last)
        XCTAssertNil(rows.returnPressed(in: last), "No thirteenth row")
        XCTAssertNil(rows.addRow())
        XCTAssertEqual(rows.rows.count, 12)
    }

    func testRemovingTheOnlyRowLeavesOneEmptyRow() {
        var rows = Rows(note: #"mic:"Ada""#)
        rows.removeRow(rows.rows[0].id)
        XCTAssertEqual(rows.rows.count, 1)
        XCTAssertTrue(rows.isEmpty)
    }

    // MARK: Prefill and save routing

    private func note(_ text: String, command: String = "speaker") -> ScarecrowMacSavedAnnotation {
        ScarecrowMacSavedAnnotation(command: command, text: text, elapsed: 1)
    }

    func testPrefillPrefersStagedThenTheLatestSavedNoteThenOneEmptyRow() {
        let older = note(#"mic:"Ada""#)
        let latest = note(#"mic:"Ada" sys:"Bo""#)
        let saved = [older, note("an aside", command: "note"), latest]
        XCTAssertEqual(Rows.prefillSource(staged: "sys:Cy", saved: saved, canAnnotate: true), .staged("sys:Cy"))
        XCTAssertEqual(Rows.prefillSource(staged: "  ", saved: saved, canAnnotate: true), .saved(latest))
        XCTAssertEqual(Rows.prefillSource(staged: nil, saved: saved, canAnnotate: true), .saved(latest))
        XCTAssertEqual(
            Rows.prefillSource(staged: nil, saved: saved, canAnnotate: false), .empty,
            "An interrupted session's notes never fill the idle editor")
        XCTAssertEqual(Rows.prefillSource(staged: nil, saved: [], canAnnotate: true), .empty)
        XCTAssertEqual(Rows().rows.count, 1)
    }

    func testSaveUpdatesTheLatestParticipantsNoteInsteadOfCreatingAnother() {
        let older = note(#"mic:"Ada""#)
        let latest = note(#"sys:"Bo""#)
        let saved = [older, latest, note("an aside", command: "note")]
        XCTAssertEqual(Rows.saveRoute(selected: nil, saved: saved, canAnnotate: true, canStage: false), .update(latest))
        XCTAssertEqual(
            Rows.saveRoute(selected: older, saved: saved, canAnnotate: true, canStage: false), .update(latest),
            "The roster follows the latest note, so a selected older note never takes the edit")
        XCTAssertEqual(Rows.saveRoute(selected: nil, saved: [], canAnnotate: true, canStage: false), .create)
        XCTAssertEqual(Rows.saveRoute(selected: nil, saved: saved, canAnnotate: false, canStage: true), .stage)
        XCTAssertEqual(
            Rows.saveRoute(selected: nil, saved: saved, canAnnotate: false, canStage: false), .create,
            "Never an update outside a live session")
    }

    /// In a live session the editor shows, saves and deletes the latest note whichever one is
    /// selected; outside one, the selected note.
    func testTheEditTargetIsTheLatestNoteInALiveSession() {
        let older = note(#"mic:"Ada""#)
        let latest = note(#"sys:"Bo""#)
        let saved = [older, latest]
        XCTAssertEqual(Rows.editTarget(selected: older, saved: saved, canAnnotate: true), latest)
        XCTAssertEqual(Rows.editTarget(selected: nil, saved: saved, canAnnotate: true), latest)
        XCTAssertEqual(Rows.editTarget(selected: older, saved: saved, canAnnotate: false), older)
        XCTAssertNil(Rows.editTarget(selected: nil, saved: saved, canAnnotate: false))
    }

    /// Delete removes the Participants note the editor shows and a save edits, never a hidden
    /// older one that happens to be selected. Other categories delete the selected note.
    func testDeleteRemovesTheParticipantsNoteTheEditorShows() {
        let older = note(#"mic:"Ada""#)
        let latest = note(#"sys:"Bo""#)
        let aside = note("an aside", command: "note")
        let saved = [older, aside, latest]
        func target(_ selected: ScarecrowMacSavedAnnotation?, live: Bool) -> ScarecrowMacSavedAnnotation? {
            ScarecrowMacContentView.annotationDeleteTarget(selected: selected, saved: saved, canAnnotate: live)
        }
        XCTAssertEqual(
            target(older, live: true), latest,
            "The editor shows and saves the latest note, so Delete must remove that one")
        XCTAssertEqual(target(latest, live: true), latest)
        XCTAssertEqual(target(older, live: false), older, "Outside a live session the selected note")
        XCTAssertEqual(target(aside, live: true), aside, "Other categories are unchanged")
        XCTAssertNil(target(nil, live: true), "Nothing selected never deletes the latest note")
    }

    func testAnEmptyListOnlyClearsWhatIsStaged() {
        let empty = Rows()
        XCTAssertTrue(empty.canSave(via: .stage))
        XCTAssertFalse(empty.canSave(via: .create))
        XCTAssertFalse(empty.canSave(via: .update(note(#"mic:"Ada""#))), "Delete removes a saved list")
        XCTAssertTrue(Rows(note: #"mic:"Ada""#).canSave(via: .create))
    }
}
