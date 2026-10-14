import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowLiveSummaryAttributionTests: XCTestCase {
    func testDecodeAcceptsBothCanonicalTextFormsAndRetainsFullStoredText() throws {
        let items = try summaryItems([
            wireItem(label: "Avery", body: "opens the class", speakerIDs: ["speaker-a"]),
            wireItem(label: "Blake", body: "closes the task", speakerIDs: ["speaker-b"], separator: " "),
        ])

        XCTAssertEqual(items.map(\.text), ["Avery: opens the class", "Blake closes the task"])
        XCTAssertEqual(items[0].attribution?.speakerIDs, ["speaker-a"])
        XCTAssertEqual(items[0].attribution?.label, "Avery")
        XCTAssertEqual(items[0].attribution?.body, "opens the class")
        XCTAssertEqual(items[1].attribution?.body, "closes the task")
    }

    func testInvalidMetadataFallsBackToFullTextIncludingPossessiveAndHomework() throws {
        let oversizedBody = String(repeating: "x", count: ScarecrowLiveSummaryAttribution.maximumBodyBytes + 1)
        let invalid: [(text: String, attribution: [String: Any])] = [
            ("Avery: keeps the whole item", ["speaker_ids": [String](), "label": "Avery", "body": "keeps the whole item"]),
            ("Avery: keeps the whole item", ["speaker_ids": ["speaker-a"], "label": "  ", "body": "keeps the whole item"]),
            ("Avery: keeps the whole item", ["speaker_ids": ["speaker-a"], "label": "Avery", "body": "  "]),
            ("Avery: keeps the whole item", ["speaker_ids": ["speaker-a"], "label": "Avery", "body": "different body"]),
            ("Avery: 's book", ["speaker_ids": ["speaker-a"], "label": "Avery", "body": "'s book"]),
            ("Avery: ’s book", ["speaker_ids": ["speaker-a"], "label": "Avery", "body": "’s book"]),
            ("Avery: \(oversizedBody)", ["speaker_ids": ["speaker-a"], "label": "Avery", "body": oversizedBody]),
            ("Avery: keeps the whole item", ["speaker_ids": ["speaker-a", 4] as [Any], "label": "Avery", "body": "keeps the whole item"]),
        ]
        for testCase in invalid {
            let item = try XCTUnwrap(summaryItems([["text": testCase.text, "attribution": testCase.attribution]]).first)
            XCTAssertNil(item.attribution)
            XCTAssertEqual(item.text, testCase.text)
        }

        let legacy = try XCTUnwrap(summaryItems(["Homework: must stay text"]).first)
        XCTAssertNil(legacy.attribution)
        XCTAssertEqual(legacy.text, "Homework: must stay text")
        XCTAssertNil(ScarecrowLiveSummaryItem("Legacy initializer").attribution)
    }

    func testGroupingResetsForSpeakerChangesUnattributedItemsAndTimeLabels() throws {
        let items = try summaryItems([
            wireItem(label: "Avery", body: "opens the class", speakerIDs: ["speaker-a"], time: 0),
            wireItem(label: "Avery", body: "shares the agenda", speakerIDs: ["speaker-a"], time: 30),
            wireItem(label: "Blake", body: "asks about timing", speakerIDs: ["speaker-b"], time: 40),
            wireItem(label: "Avery", body: "sets a date", speakerIDs: ["speaker-a"], time: 50),
            ["text": "Homework: must stay text", "t": 60],
            wireItem(label: "Avery", body: "assigns a follow-up", speakerIDs: ["speaker-a"], time: 90),
            wireItem(label: "Avery", body: "starts a new time stretch", speakerIDs: ["speaker-a"], time: 120),
        ])

        let groups = ScarecrowLiveSummaryItemList.groups(for: items)
        XCTAssertEqual(groups.map { $0.rows.count }, [2, 1, 1, 1, 1, 1])
        XCTAssertEqual(groups.compactMap { $0.attribution?.label }, ["Avery", "Blake", "Avery", "Avery", "Avery"])
        XCTAssertNil(groups[3].attribution)
        XCTAssertTrue(groups[0].rows[0].showsTime)
        XCTAssertFalse(groups[0].rows[1].showsTime)
        XCTAssertTrue(groups[5].rows[0].showsTime)
        XCTAssertEqual(groups[0].rows.map(\.visibleText), ["opens the class", "shares the agenda"])
        XCTAssertEqual(groups[0].rows.map(\.accessibilityText), [
            "0 seconds into the recording: Avery: opens the class",
            "Avery: shares the agenda",
        ])
        XCTAssertEqual(groups[3].rows[0].visibleText, "Homework: must stay text")
        XCTAssertEqual(groups[3].rows[0].accessibilityText, "Homework: must stay text")
    }

    func testGroupingRequiresBothCanonicalSpeakerIDsAndLabel() throws {
        let items = try summaryItems([
            wireItem(label: "Avery", body: "first", speakerIDs: ["speaker-a"]),
            wireItem(label: "Avery", body: "second", speakerIDs: ["speaker-a"]),
            wireItem(label: "Renamed", body: "third", speakerIDs: ["speaker-a"]),
            wireItem(label: "Renamed", body: "fourth", speakerIDs: ["speaker-b"]),
        ])

        XCTAssertEqual(ScarecrowLiveSummaryItemList.groups(for: items).map { $0.rows.count }, [2, 1, 1])
    }

    func testJointSpeakerBodyKeepsMeaningfulIndividualNames() throws {
        let body = "Avery spoke before Blake responded."
        let items = try summaryItems([
            wireItem(label: "Avery, Blake", body: body, speakerIDs: ["speaker-a", "speaker-b"]),
            wireItem(label: "Avery, Blake", body: "Blake added the deadline.", speakerIDs: ["speaker-a", "speaker-b"]),
        ])

        let group = try XCTUnwrap(ScarecrowLiveSummaryItemList.groups(for: items).first)
        XCTAssertEqual(group.attribution?.label, "Avery, Blake")
        XCTAssertEqual(group.rows.map(\.visibleText), [body, "Blake added the deadline."])
        XCTAssertEqual(group.rows[0].accessibilityText, "Avery, Blake: \(body)")
    }

    func testSeparateSectionsAndOlderHistoryPartitionRestartGrouping() throws {
        let items = try summaryItems([
            wireItem(label: "Avery", body: "older one", speakerIDs: ["speaker-a"]),
            wireItem(label: "Avery", body: "older two", speakerIDs: ["speaker-a"]),
            wireItem(label: "Avery", body: "recent point", speakerIDs: ["speaker-a"]),
        ])
        let older = ScarecrowLiveSummaryItemList.groups(for: Array(items.prefix(2)))
        let recent = ScarecrowLiveSummaryItemList.groups(for: Array(items.suffix(1)))

        XCTAssertEqual(older.map { $0.rows.count }, [2])
        XCTAssertEqual(recent.map { $0.rows.count }, [1])
        XCTAssertEqual(older.first?.attribution?.speakerIDs, recent.first?.attribution?.speakerIDs)
    }

    func testRenderedListKeepsOneHeaderAndWrapsBodiesAtNarrowAndWideWidths() throws {
        let body = "The team should review the written plan together before the next class meeting."
        let items = try summaryItems([
            wireItem(label: "Avery", body: body, speakerIDs: ["speaker-a"]),
            wireItem(label: "Avery", body: "Then send the final notes to everyone.", speakerIDs: ["speaker-a"]),
        ])

        for width in [CGFloat(360), CGFloat(190)] {
            let host = NSHostingView(rootView: ScarecrowLiveSummaryItemList(
                key: "key_points", title: "Key points", items: items
            ).frame(width: width, alignment: .leading))
            host.frame = NSRect(x: 0, y: 0, width: width, height: 240)
            let rendered = try ScarecrowRenderedText.read(host).lowercased()
            XCTAssertEqual(host.bounds.width, width)
            XCTAssertTrue(rendered.contains("review"), rendered)
            XCTAssertTrue(rendered.contains("written plan"), rendered)
            XCTAssertTrue(rendered.contains("final notes"), rendered)
            XCTAssertEqual(rendered.components(separatedBy: "avery").count - 1, 1, rendered)
            XCTAssertFalse(rendered.contains("avery:"), rendered)
        }
    }

    private func summaryItems(_ values: [Any]) throws -> [ScarecrowLiveSummaryItem] {
        try ScarecrowLiveSummary.decode([
            "session_id": "synthetic-attribution",
            "revision": 1,
            "updated_at": 1_700_000_000,
            "sections": ["key_points": values],
        ]).keyPoints
    }

    private func wireItem(label: String, body: String, speakerIDs: [String],
                          time: Double? = nil, separator: String = ": ") -> [String: Any] {
        var item: [String: Any] = [
            "text": label + separator + body,
            "attribution": ["speaker_ids": speakerIDs, "label": label, "body": body],
        ]
        if let time { item["t"] = time }
        return item
    }
}
