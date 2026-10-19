import AppKit
import SwiftUI
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

/// Measures the speaker chip and the participants list on rendered pixels: a roster name shorter
/// than 24 characters must show whole in Capture's narrowest reading column at every text size,
/// and a longer one must stay inside it and end in an ellipsis. Synthetic names only.
@MainActor
final class ScarecrowSpeakerChipWidthTests: XCTestCase {
    private let textScales = ScarecrowMacTextSize.allCases.map(\.scaleFactor)
    private let defaultScale = ScarecrowMacTextSize.defaultChoice.scaleFactor

    /// Names under 24 characters, including the widest letters a font has.
    private let shortNames = [
        String("Alpha Bravo Charlie Delta".prefix(23)),
        "MONTGOMERY CHRISTOPHER",
        String(repeating: "M", count: 23),
        String(repeating: "W", count: 23),
    ]
    /// Far past the limit.
    private let longName = String(repeating: "Alpha Bravo Charlie ", count: 4) + "Delta"

    /// Capture's reading column at the app's minimum window (720 pt) with the live summary at its
    /// stored width, the narrowest the workspace can get: the summary yields down to the floor.
    private var minimumReadingWidth: CGFloat {
        let window: CGFloat = 720
        let sidebar = ScarecrowMacContentView.sidebarRailWidth + 1
        let panel = ScarecrowMacContentView.liveSummaryPanelWidth(
            windowWidth: window, sidebarWidth: sidebar, stored: 320, collapsed: false)
        return window - sidebar - 1 - panel - ScarecrowMacContentView.liveSummaryHandleWidth
    }

    func testMinimumReadingWidthIsCapturesFloor() {
        XCTAssertEqual(minimumReadingWidth, ScarecrowMacContentView.captureMinimumWidth)
        XCTAssertLessThan(minimumReadingWidth, ScarecrowTranscriptRowLayout.inlineMinimumWidth,
                          "The narrowest column uses the stacked row")
    }

    // MARK: Turn rows

    func testNamesUnderTwentyFourCharactersShowWholeAtMinimumWidth() throws {
        // The column itself, and the column with a 15 pt always-visible legacy scroll bar beside it.
        for width in [minimumReadingWidth, minimumReadingWidth - 15] {
            for scale in textScales {
                for name in shortNames {
                    XCTAssertLessThan(name.count, 24)
                    let row = try render(
                        turnRow(name), slot: width, scale: scale, png: "short-\(name.prefix(2))-\(scale)")
                    XCTAssertLessThanOrEqual(
                        row.ink.maxX, width + 0.5, "\(name) @\(scale) in \(width): nothing past the column")
                    XCTAssertEqual(row.chipWidth, try naturalChipWidth(name, scale: scale), accuracy: 1.0,
                                   "\(name) @\(scale) in \(width): the chip is not cut")
                }
            }
        }
    }

    func testLongNameTruncatesInsideTheReadingColumn() throws {
        let width = minimumReadingWidth
        for scale in textScales {
            let row = try render(turnRow(longName), slot: width, scale: scale, png: "long-\(scale)")
            let natural = try naturalChipWidth(longName, scale: scale)
            XCTAssertGreaterThan(natural, width, "@\(scale): the name really is wider than the column")
            XCTAssertLessThanOrEqual(row.ink.maxX, width + 0.5, "@\(scale): a long name stops at the column edge")
            XCTAssertGreaterThan(row.chipWidth, width - 8, "@\(scale): and takes the whole width before it truncates")
            XCTAssertLessThan(row.chipWidth, natural - 8, "@\(scale): so it is cut, not squeezed")
        }
    }

    func testInlineRowCapsTheHeaderSoTheTextKeepsItsRoom() throws {
        let width: CGFloat = 700
        XCTAssertGreaterThanOrEqual(width, ScarecrowTranscriptRowLayout.inlineMinimumWidth)
        let header = try render(turnRow(longName, text: ""), slot: width, scale: defaultScale, png: "inline-long")
        XCTAssertLessThanOrEqual(
            header.ink.maxX, width * ScarecrowTranscriptRowLayout.inlineHeaderShare + 0.5,
            "A long name takes its share of the row and no more")
        let withText = try render(turnRow(longName), slot: width, scale: defaultScale)
        XCTAssertLessThanOrEqual(withText.ink.maxX, width + 0.5)
        XCTAssertGreaterThan(withText.ink.maxX, header.ink.maxX, "The text sits beside the header")
    }

    func testShortNamesKeepOneLineAtNaturalWidth() throws {
        let stacked = try render(turnRow("A", text: ""), slot: minimumReadingWidth, scale: defaultScale, png: "short-A")
        let roomy = try render(turnRow("A", text: ""), slot: 900, scale: defaultScale)
        XCTAssertEqual(stacked.ink.maxX, roomy.ink.maxX, accuracy: 1.0)
        XCTAssertEqual(stacked.ink.height, roomy.ink.height, accuracy: 1.0, "A short name stays on one line")
    }

    // MARK: Block rows

    func testBlockRowKeepsShortNamesWholeAndTruncatesALongOneInsideTheColumn() throws {
        let width = minimumReadingWidth
        func blockRow(_ name: String) -> AnyView {
            var block = ScarecrowSpeakerBlock(turn(name, id: "line_0"))
            block.append(turn(name, id: "line_1"))
            return AnyView(ScarecrowSpeakerBlockRow(
                block: block, otherSpeakers: [], lastHumanOpID: nil, newSpeakerID: nil, onSpeakerOp: nil))
        }
        let long = try render(blockRow(longName), slot: width, scale: defaultScale)
        XCTAssertLessThanOrEqual(long.ink.maxX, width + 0.5)
        XCTAssertGreaterThan(long.chipWidth, width - 8)

        for name in shortNames {
            let row = try render(blockRow(name), slot: width, scale: defaultScale)
            XCTAssertLessThanOrEqual(row.ink.maxX, width + 0.5, name)
            XCTAssertEqual(row.chipWidth, try naturalChipWidth(name, scale: defaultScale), accuracy: 1.0, name)
        }
    }

    // MARK: The earlier strip clip

    /// Row A looked clipped at the top of an eight-badge strip. The strip needs more than the
    /// 320 pt the first render gave it, and the hosting view centres overflow: a test frame
    /// artifact, not a layout defect. Sized to its content, every row shows.
    func testEightBadgeStripNeedsMoreThanTheOldTestFrame() {
        let rows = (0..<8).map { turn("A", id: "line_\($0)", colorIndex: $0) }
        let strip = NSHostingView(rootView: VStack(alignment: .leading, spacing: 6) {
            ForEach(rows) { ScarecrowSpeakerTurnRow(turn: $0, onRemoveLine: { _ in }) }
        }
        .padding(12).frame(width: 420).background(Color.scarecrowBackground)
        .environment(\.colorScheme, .dark)
        .environment(\.scarecrowTextScale, defaultScale))
        XCTAssertGreaterThan(strip.fittingSize.height, 320, "The old 320 pt test frame was too short")
    }

    // MARK: Participants list

    /// A popover that has reached its cap is truncating something, so a name under 24 characters
    /// must leave it narrower than the cap at every text size.
    func testRosterPopoverShowsShortMemberNamesWholeAtEveryTextSize() {
        let chrome = CGFloat(ScarecrowDesign.Spacing.m) * 2
        for scale in textScales {
            let cap = ScarecrowSpeakerPopover.rosterMaximumWidth * scale + chrome
            for name in shortNames {
                let width = popoverWidth(listing: name, scale: scale)
                XCTAssertLessThan(width, cap - 1, "\(name) @\(scale): the popover reached its cap")
                XCTAssertGreaterThanOrEqual(width, 220, "The popover keeps its minimum width")
            }
            XCTAssertGreaterThan(
                popoverWidth(listing: String(repeating: "W", count: 23), scale: scale),
                popoverWidth(listing: "A", scale: scale), "@\(scale): the member name really drives the width")
        }
    }

    func testRosterPopoverKeepsALongMemberNameInsideItsMaximumWidth() {
        let chrome = CGFloat(ScarecrowDesign.Spacing.m) * 2
        for scale in textScales {
            let cap = ScarecrowSpeakerPopover.rosterMaximumWidth * scale + chrome
            let width = popoverWidth(listing: longName, scale: scale)
            XCTAssertEqual(width, cap, accuracy: 1.0, "@\(scale): a long member name stops at the cap")
        }
    }

    private func popoverWidth(listing name: String, scale: CGFloat) -> CGFloat {
        let members = [
            ScarecrowLiveSpeaker(id: "ls:1", name: "A", isHuman: false, colorIndex: 0, isRoster: true),
            ScarecrowLiveSpeaker(id: "ls:2", name: name, isHuman: false, colorIndex: 1, isRoster: true),
        ]
        return NSHostingView(rootView: ScarecrowSpeakerPopover(
            turn: turn("A", id: "line_0"), otherSpeakers: members, lastHumanOpID: nil)
            .environment(\.colorScheme, .dark)
            .environment(\.scarecrowTextScale, scale)).fittingSize.width
    }

    // MARK: Rendering

    private func turn(_ name: String, id: String = "line_0", text: String = "ok", colorIndex: Int = 0)
        -> ScarecrowSpeakerTurn
    {
        ScarecrowSpeakerTurn(id: id, elapsed: 61, source: "mic", text: text, speakerID: "ls:1",
                             speakerName: name, parentEntryID: nil, colorIndex: colorIndex)
    }

    private func turnRow(_ name: String, text: String = "ok") -> AnyView {
        AnyView(ScarecrowSpeakerTurnRow(turn: turn(name, text: text)))
    }

    /// The chip alone with every point it wants: the width a name needs to show whole.
    private func naturalChipWidth(_ name: String, scale: CGFloat) throws -> CGFloat {
        let chip = ScarecrowSpeakerChipLabel(name: name, color: Color.scarecrowSpeakerColor(index: 0)).fixedSize()
        return try render(AnyView(chip), slot: 1200, scale: scale).chipWidth
    }

    /// What a row's pixels say: where the ink ends and how wide the tinted chip is.
    private struct Measured {
        let ink: CGRect
        let chipWidth: CGFloat
    }

    /// Renders `view` in a `slot`-wide column, left aligned on black, and measures it.
    private func render(_ view: AnyView, slot: CGFloat, scale: CGFloat, png: String? = nil) throws -> Measured {
        let hostWidth = max(slot, ScarecrowTranscriptRowLayout.inlineMinimumWidth) + 200
        let host = NSHostingView(rootView: view
            .frame(width: slot, alignment: .leading)
            .frame(width: hostWidth, alignment: .leading)
            .padding(.vertical, 4)
            .background(Color.black)
            .environment(\.colorScheme, .dark)
            .environment(\.scarecrowTextScale, scale))
        host.frame = NSRect(x: 0, y: 0, width: hostWidth, height: host.fittingSize.height)
        host.layoutSubtreeIfNeeded()
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.effectiveAppearance.performAsCurrentDrawingAppearance { host.cacheDisplay(in: host.bounds, to: bitmap) }
        if let png { try retain(bitmap, as: png) }
        return try measure(bitmap, hostSize: host.bounds.size)
    }

    /// Set SCARECROW_PARTICIPANTS_RENDER_DIR to an absolute directory to keep PNGs for a visual check.
    private func retain(_ bitmap: NSBitmapImageRep, as name: String) throws {
        guard let path = ProcessInfo.processInfo.environment["SCARECROW_PARTICIPANTS_RENDER_DIR"],
              (path as NSString).isAbsolutePath else { return }
        let directory = URL(fileURLWithPath: path, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        try XCTUnwrap(bitmap.representation(using: .png, properties: [:])).write(
            to: directory.appendingPathComponent("chip-\(name).png"), options: .atomic)
    }

    /// Ink is any pixel that is not the black background. The chip's tint is the most common ink
    /// colour (its fill outnumbers its glyph pixels); a chip column is one with enough tint pixels.
    private func measure(_ bitmap: NSBitmapImageRep, hostSize: CGSize) throws -> Measured {
        let data = try XCTUnwrap(bitmap.bitmapData)
        let wide = bitmap.pixelsWide, high = bitmap.pixelsHigh
        let samples = bitmap.samplesPerPixel, stride = bitmap.bytesPerRow
        func rgb(_ x: Int, _ y: Int) -> (Int, Int, Int) {
            let base = y * stride + x * samples
            return (Int(data[base]), Int(data[base + 1]), Int(data[base + 2]))
        }
        var histogram: [Int: Int] = [:]
        var minX = wide, minY = high, maxX = -1, maxY = -1
        for y in 0..<high {
            for x in 0..<wide {
                let (r, g, b) = rgb(x, y)
                guard r + g + b > 40 else { continue }
                histogram[(r << 16) | (g << 8) | b, default: 0] += 1
                minX = min(minX, x); minY = min(minY, y); maxX = max(maxX, x); maxY = max(maxY, y)
            }
        }
        let tint = try XCTUnwrap(histogram.max(by: { $0.value < $1.value })?.key, "Nothing was drawn")
        let tr = tint >> 16, tg = (tint >> 8) & 255, tb = tint & 255
        var chipMin = wide, chipMax = -1
        for x in 0..<wide {
            var count = 0
            for y in 0..<high {
                let (r, g, b) = rgb(x, y)
                if abs(r - tr) <= 2, abs(g - tg) <= 2, abs(b - tb) <= 2 { count += 1 }
            }
            if count >= 6 { chipMin = min(chipMin, x); chipMax = max(chipMax, x) }
        }
        XCTAssertGreaterThanOrEqual(chipMax, chipMin, "No chip tint was found")
        let scaleX = CGFloat(wide) / hostSize.width, scaleY = CGFloat(high) / hostSize.height
        let ink = CGRect(x: CGFloat(minX) / scaleX, y: CGFloat(minY) / scaleY,
                         width: CGFloat(maxX - minX + 1) / scaleX, height: CGFloat(maxY - minY + 1) / scaleY)
        return Measured(ink: ink, chipWidth: CGFloat(chipMax - chipMin + 1) / scaleX)
    }
}
