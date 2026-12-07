import AppKit
import XCTest
@testable import ScarecrowMac

/// Pins the in-app agenda instructions to the parser they describe.
@MainActor
final class ScarecrowAgendaFormatHelpTests: XCTestCase {
    func testExampleImportsExactlyAsTheHelpDescribes() {
        let parsed = ScarecrowAgendaMarkdown.parse(ScarecrowAgendaFormatHelp.example)

        XCTAssertEqual(parsed.skipped, 0, "the heading is ignored, not counted as skipped")
        XCTAssertEqual(parsed.items.map(\.text), [
            "Approve the Q1 budget",
            "Hiring update",
            "Review last week's actions",
            "Vendor contract renewal",
            "Roadmap changes",
        ])
        XCTAssertEqual(parsed.items.map(\.priority), [true, true, false, false, false])
        XCTAssertEqual(parsed.items.map { $0.manual == .done }, [false, false, true, false, false])
    }

    func testEveryMarkerNamedInTheRulesIsAccepted() {
        let parsed = ScarecrowAgendaMarkdown.parse("- a\n* b\n+ c\n1. d\n1) e\n- [ ] f\n- [x] g\nplain line\n\n## Heading")

        XCTAssertEqual(parsed.items.map(\.text), ["a", "b", "c", "d", "e", "f", "g"])
        XCTAssertEqual(parsed.skipped, 1, "only the plain line is skipped and counted")
    }

    func testIndentedSubItemImportsAsOrdinaryItem() {
        let parsed = ScarecrowAgendaMarkdown.parse("- parent\n    - child")

        XCTAssertEqual(parsed.items.map(\.text), ["parent", "child"])
    }

    func testRulesQuoteTheRealLimits() {
        let rules = ScarecrowAgendaFormatHelp.rules.joined(separator: "\n")

        XCTAssertTrue(rules.contains("Up to 40 items, 200 characters each."))
        XCTAssertTrue(rules.contains("up to 64 KB"))
        XCTAssertEqual(ScarecrowAgendaMarkdown.maxInputBytes, 64 * 1024)
    }

    func testCopyExamplePutsTheExampleOnThePasteboard() {
        let pasteboard = NSPasteboard.withUniqueName()
        defer { pasteboard.releaseGlobally() }

        ScarecrowAgendaFormatHelp.copyExample(to: pasteboard)

        XCTAssertEqual(pasteboard.string(forType: .string), ScarecrowAgendaFormatHelp.example)
    }

    func testEmptyStateDoesNotPromiseCarryForward() {
        XCTAssertFalse(ScarecrowAgendaFormatHelp.emptyStateCopy.localizedCaseInsensitiveContains("earlier recording"))
        XCTAssertTrue(ScarecrowAgendaFormatHelp.emptyStateCopy.contains("!"))
    }
}
