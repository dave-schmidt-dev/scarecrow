import XCTest
@testable import ScarecrowMac

/// The task line grammar matches `scarecrow/task_lines.py` (`tests/test_task_lines.py`).
@MainActor
final class ScarecrowTaskRowsTests: XCTestCase {
    func testSharedGrammarVectors() {
        let vectors: [(line: String, owner: String, text: String, done: Bool)] = [
            ("- [ ] (Ana) Send the deck", "Ana", "Send the deck", false),
            ("- [x] (Ana) Send the deck", "Ana", "Send the deck", true),
            ("- [X] Plain task", "", "Plain task", true),
            ("- [ ] (A)", "A", "", false),
            ("- [ ] Call Bob (maybe Friday)", "", "Call Bob (maybe Friday)", false),
            ("- [ ] (Ana) Ask about (budget) items", "Ana", "Ask about (budget) items", false),
            ("- [ ] () Empty owner", "", "() Empty owner", false),
            ("- [ ] (Ana)(Bo) nested", "", "(Ana)(Bo) nested", false),
            ("  - [ ]   (Ana)   spaced  ", "Ana", "spaced", false),
            ("- [x]No space", "", "No space", true),
        ]
        for vector in vectors {
            let row = ScarecrowTaskRow(done: vector.done, owner: vector.owner, text: vector.text)
            XCTAssertEqual(ScarecrowTaskRows.parse(vector.line), row, vector.line)
            XCTAssertEqual(ScarecrowTaskRows.parse("- [\(row.done ? "x" : " ")] \(row.task)"), row, vector.line)
            let split = ScarecrowTaskRows.splitOwner(ScarecrowTaskRows.joinOwner(vector.owner, vector.text))
            XCTAssertEqual(split.owner, vector.owner, vector.line)
            XCTAssertEqual(split.text, vector.text, vector.line)
        }
        for line in ["- Plain bullet", "Text", "- [] x", "-[ ] x", ""] {
            XCTAssertNil(ScarecrowTaskRows.parse(line), line)
        }
    }

    func testFreeTypedOwnersReadBack() {
        XCTAssertEqual(ScarecrowTaskRows.joinOwner("  ", "Do it"), "Do it")
        XCTAssertEqual(ScarecrowTaskRows.joinOwner("Ana\nB", "two\nlines"), "(Ana B) two lines")
        XCTAssertEqual(ScarecrowTaskRows.joinOwner("Ana", ""), "(Ana)")
        let cases = [("Ana (PM)", "Ana PM"), ("((Bo))", "Bo"), ("()", ""),
                     (String(repeating: "x", count: 90), String(repeating: "x", count: 80))]
        for (owner, expected) in cases {
            let split = ScarecrowTaskRows.splitOwner(ScarecrowTaskRows.joinOwner(owner, "Do it"))
            XCTAssertEqual(split.owner, expected, owner)
            XCTAssertEqual(split.text, "Do it", owner)
        }
    }

    func testRowsReadOnlyTheActionItemsSection() {
        let summary = """
        ## Checklist
        - [x] Not a task
        ## Action Items

        - [x] (Ana) Send the deck
        - [ ] Book the room
        ## Decisions
        - [ ] Not a task either
        """
        XCTAssertEqual(ScarecrowTaskRows.rows(summary: summary), [
            ScarecrowTaskRow(done: true, owner: "Ana", text: "Send the deck"),
            ScarecrowTaskRow(text: "Book the room"),
        ])
        XCTAssertEqual(ScarecrowTaskRows.rows(summary: "## Summary\nNo tasks."), [])
    }

    func testDraftTextIsDeterministicAndRoundTrips() {
        let rows = [ScarecrowTaskRow(done: true, owner: "A/B", text: "Send \"it\""), ScarecrowTaskRow()]
        let text = ScarecrowTaskRows.draftText(rows)
        XCTAssertEqual(text, #"[{"done":true,"owner":"A/B","text":"Send \"it\""},{"done":false,"owner":"","text":""}]"#)
        XCTAssertEqual(ScarecrowTaskRows.rows(draftText: text), rows)
        // An untouched draft equals its initial text, so it cancels locally.
        let summary = "## Action Items\n- [x] (Ana) One\n- [ ] Two"
        XCTAssertEqual(ScarecrowTaskRows.draftText(summary: summary),
                       ScarecrowTaskRows.draftText(ScarecrowTaskRows.rows(summary: summary)))
        // Plain text, one task per line, reads as open tasks.
        XCTAssertEqual(ScarecrowTaskRows.rows(draftText: "(Ana) One\n\nTwo"),
                       [ScarecrowTaskRow(owner: "Ana", text: "One"), ScarecrowTaskRow(text: "Two")])
    }

    func testPayloadDropsBlankRowsAndIndexesDoneAmongSentRows() {
        let rows = [ScarecrowTaskRow(text: "  "), ScarecrowTaskRow(done: true, owner: "Ana", text: "Send"),
                    ScarecrowTaskRow(), ScarecrowTaskRow(done: true, text: "Book"), ScarecrowTaskRow(owner: "Bo")]
        let payload = ScarecrowTaskRows.payload(draftText: ScarecrowTaskRows.draftText(rows))
        XCTAssertEqual(payload["tasks"] as? [String], ["(Ana) Send", "Book", "(Bo)"])
        XCTAssertEqual(payload["done"] as? [Int], [0, 1])
        let empty = ScarecrowTaskRows.payload(draftText: ScarecrowTaskRows.draftText([ScarecrowTaskRow()]))
        XCTAssertEqual(empty["tasks"] as? [String], [])
        XCTAssertEqual(empty["done"] as? [Int], [])
    }

    func testRowEditsFeedTheSharedDraftAndUndoReverts() async throws {
        let store = ScarecrowRecordingInlineEditingTests.Store()
        store.summary = "Summary\n\n## Action Items\n\n- [ ] (Ana) Original task"
        let model = store.model()
        await model.select(store.row)
        XCTAssertFalse(model.isEditingTaskRows)
        XCTAssertTrue(model.editTaskRows { rows in
            rows[0].text = "Edited task"
            rows[0].done = true
            rows.append(ScarecrowTaskRow(owner: "Bo", text: "Added"))
            rows.append(ScarecrowTaskRow())
        })
        XCTAssertTrue(model.isEditingTaskRows)
        XCTAssertEqual(model.inlineStatus, "Unsaved changes")
        await model.flushInline(seal: true)
        XCTAssertNil(model.inlineDraft)
        XCTAssertEqual(store.receipts.count, 1)
        XCTAssertEqual(store.durablePayload["tasks"] as? [String], ["(Ana) Edited task", "(Bo) Added"])
        XCTAssertEqual(store.durablePayload["done"] as? [Int], [0])
        XCTAssertEqual(model.taskRows, [ScarecrowTaskRow(done: true, owner: "Ana", text: "Edited task"),
                                        ScarecrowTaskRow(owner: "Bo", text: "Added")])
        // Removing the last rows leaves no tasks.
        XCTAssertTrue(model.editTaskRows { $0.removeAll() })
        await model.flushInline(seal: true)
        XCTAssertEqual(store.durablePayload["tasks"] as? [String], [])
        XCTAssertEqual(model.taskRows, [])
        await model.undo()
        await model.undo()
        XCTAssertEqual(model.taskRows, [ScarecrowTaskRow(owner: "Ana", text: "Original task")])
    }

    func testEscapeDropsRowEditsAndOwnerNamesComeFromTheRecording() async throws {
        let store = ScarecrowRecordingInlineEditingTests.Store()
        let model = store.model()
        await model.select(store.row)
        let before = model.taskRows
        XCTAssertTrue(model.editTaskRows { $0[0].owner = "Ana" })
        await model.escapeInline()
        XCTAssertNil(model.inlineDraft)
        XCTAssertEqual(model.taskRows, before)
        XCTAssertTrue(store.receipts.isEmpty)
        XCTAssertEqual(model.taskOwnerNames, model.entries.compactMap(\.speaker).reduce(into: [String]()) { names, name in
            if !names.contains(name) { names.append(name) }
        })
    }
}
