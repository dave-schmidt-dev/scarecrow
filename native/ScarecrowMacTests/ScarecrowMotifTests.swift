import XCTest
import ScarecrowShared
@testable import ScarecrowMac

final class ScarecrowMotifTests: XCTestCase {
    func testApprovedCyclesWrapAtTheirDeclaredDurations() {
        for motif in ScarecrowMotif.allCases where motif.isAnimated {
            guard let cycle = motif.cycleMilliseconds else { return XCTFail("Missing cycle for \(motif)") }
            XCTAssertEqual(motif.state(atMilliseconds: cycle), motif.state(atMilliseconds: 0), motif.rawValue)
        }
    }

    func testEveryMotifUsesOnlyItsApprovedSizesAndAssetNames() {
        XCTAssertEqual(ScarecrowMotif.allCases.count, 9)
        XCTAssertEqual(ScarecrowMotif.allCases.filter(\.usesOriginalAssetColors), [.waitSave, .waitSearch])
        for motif in ScarecrowMotif.allCases {
            let expectedSizes = motif == .waitCompact ? [16, 20, 64] : [20, 64]
            XCTAssertEqual(motif.availableSizes, expectedSizes, motif.rawValue)
            for size in expectedSizes {
                XCTAssertEqual(motif.assetName(sizePixels: size), "\(motif.rawValue)-\(size)")
            }
            XCTAssertNil(motif.assetName(sizePixels: 32), motif.rawValue)
        }
    }

    func testReducedMotionSelectsTheExactSettledAssetAtEverySupportedSize() {
        for motif in ScarecrowMotif.allCases {
            for size in motif.availableSizes {
                let expected = "\(motif.rawValue)-\(size)"
                XCTAssertEqual(motif.stillAssetName(reduceMotion: true, isActive: true, sizePixels: size), expected)
                XCTAssertEqual(motif.stillAssetName(reduceMotion: false, isActive: false, sizePixels: size), expected)
                if motif.isAnimated {
                    XCTAssertNil(motif.stillAssetName(reduceMotion: false, isActive: true, sizePixels: size))
                } else {
                    XCTAssertEqual(motif.stillAssetName(reduceMotion: false, isActive: true, sizePixels: size), expected)
                }
            }
        }
    }

    func testDestinationSidebarUsesApprovedMotifsAndContrastTokens() {
        XCTAssertEqual(ScarecrowMacContentView.destinationSidebarMotif(for: .capture), .captureHat)
        XCTAssertEqual(ScarecrowMacContentView.destinationSidebarMotif(for: .recordings), .recordingsHat)
        XCTAssertNil(ScarecrowMacContentView.destinationSidebarMotif(for: .settings))
        XCTAssertEqual(ScarecrowMacContentView.destinationSidebarMotifTint(isSelected: true), .scarecrowAccentInk)
        XCTAssertEqual(ScarecrowMacContentView.destinationSidebarMotifTint(isSelected: false), .scarecrowTextSecondary)

        let selected = ScarecrowMotifView(
            motif: .captureHat, size: 20, isDecorative: true,
            stillAssetTint: ScarecrowMacContentView.destinationSidebarMotifTint(isSelected: true))
        let inactive = ScarecrowMotifView(
            motif: .recordingsHat, size: 20, isDecorative: true,
            stillAssetTint: ScarecrowMacContentView.destinationSidebarMotifTint(isSelected: false))
        XCTAssertEqual(selected.stillAssetTint, .scarecrowAccentInk)
        XCTAssertEqual(inactive.stillAssetTint, .scarecrowTextSecondary)
    }

    func testAfterStopProcessingStepsUseTheApprovedMotifMapping() {
        XCTAssertEqual(ScarecrowMotif.forProcessingStep(.compress), .waitSave)
        XCTAssertEqual(ScarecrowMotif.forProcessingStep(.diarize), .waitSearch)
        XCTAssertEqual(ScarecrowMotif.forProcessingStep(.generate), .waitGenerate)
        XCTAssertEqual(ScarecrowMotif.forProcessingStep(.review), .waitVerify)
        XCTAssertNil(ScarecrowMotif.forProcessingStep(.admission))
        XCTAssertNil(ScarecrowMotif.forProcessingStep(.speakerReview))
        XCTAssertNil(ScarecrowMotif.forProcessingStep(.publish))
    }

    func testWheatGrowsInOrderAndClearsInReverseOrder() throws {
        guard case .wheat(let initial) = ScarecrowMotif.loadingWheatGrowth.state(atMilliseconds: 0),
              case .wheat(let afterFirst) = ScarecrowMotif.loadingWheatGrowth.state(atMilliseconds: 360),
              case .wheat(let holding) = ScarecrowMotif.loadingWheatGrowth.state(atMilliseconds: 2_880),
              case .wheat(let clearing) = ScarecrowMotif.loadingWheatGrowth.state(atMilliseconds: 3_880)
        else { return XCTFail("Wheat motif should return grain scales") }

        XCTAssertEqual(initial.count, 8)
        XCTAssertTrue(initial.allSatisfy { $0 == 0 })
        XCTAssertEqual(afterFirst[0], 1)
        XCTAssertEqual(afterFirst[1], 0)
        XCTAssertTrue(holding.allSatisfy { $0 == 1 })
        XCTAssertEqual(clearing[7], 0)
        XCTAssertTrue(clearing[0...6].allSatisfy { $0 == 1 })
    }

    func testSearchUsesApprovedRowsAndScanExtents() throws {
        guard case .search(let startX, let startY, let startOpacity, _) =
                ScarecrowMotif.waitSearch.state(atMilliseconds: 0),
              case .search(let firstEndX, let firstEndY, _, _) =
                ScarecrowMotif.waitSearch.state(atMilliseconds: 1_300),
              case .search(let middleStartX, let middleY, _, _) =
                ScarecrowMotif.waitSearch.state(atMilliseconds: 1_700),
              case .search(let lastEndX, let lastY, _, _) =
                ScarecrowMotif.waitSearch.state(atMilliseconds: 4_100)
        else { return XCTFail("Search motif should return lens coordinates") }

        XCTAssertEqual(startX, 32); XCTAssertEqual(startY, 32); XCTAssertEqual(startOpacity, 0)
        XCTAssertEqual(firstEndX, 43); XCTAssertEqual(firstEndY, 17)
        XCTAssertEqual(middleStartX, 43); XCTAssertEqual(middleY, 32)
        XCTAssertEqual(lastEndX, 43); XCTAssertEqual(lastY, 47)
    }

    func testSaveSettlesAtTheApprovedRestOffsetAndReleases() throws {
        guard case .save(let falling, let fallOpacity, _) = ScarecrowMotif.waitSave.state(atMilliseconds: 0),
              case .save(let resting, _, _) = ScarecrowMotif.waitSave.state(atMilliseconds: 1_250),
              case .save(_, let releasing, _) = ScarecrowMotif.waitSave.state(atMilliseconds: 2_799)
        else { return XCTFail("Save motif should return record state") }
        XCTAssertEqual(falling, -12)
        XCTAssertEqual(fallOpacity, 1)
        XCTAssertEqual(resting, 24)
        XCTAssertLessThan(releasing, 0.01)
    }

    func testVerifyCheckTracesHoldsAndErasesOnTheApprovedTimeline() throws {
        guard case .verify(let idle, _) = ScarecrowMotif.waitVerify.state(atMilliseconds: 299),
              case .verify(let traced, _) = ScarecrowMotif.waitVerify.state(atMilliseconds: 1_000),
              case .verify(let erasing, _) = ScarecrowMotif.waitVerify.state(atMilliseconds: 1_950),
              case .verify(let blank, let scale) = ScarecrowMotif.waitVerify.state(atMilliseconds: 2_200)
        else { return XCTFail("Verify motif should return check state") }
        XCTAssertEqual(idle, 0)
        XCTAssertEqual(traced, 1)
        XCTAssertEqual(erasing, 0.5, accuracy: 0.001)
        XCTAssertEqual(blank, 0)
        XCTAssertEqual(scale, 1)
    }

    func testGenerateSamplesGatherHoldDissolveAndBlankPhases() throws {
        guard case .generate(let empty) = ScarecrowMotif.waitGenerate.state(atMilliseconds: 0),
              case .generate(let firstRow) = ScarecrowMotif.waitGenerate.state(atMilliseconds: 1_500),
              case .generate(let thirdRow) = ScarecrowMotif.waitGenerate.state(atMilliseconds: 4_500),
              case .generate(let dissolving) = ScarecrowMotif.waitGenerate.state(atMilliseconds: 5_800),
              case .generate(let blank) = ScarecrowMotif.waitGenerate.state(atMilliseconds: 6_100)
        else { return XCTFail("Generate motif should return kernel state") }

        XCTAssertTrue(empty.isEmpty)
        XCTAssertEqual(firstRow.filter { $0.y == 13 && $0.opacity == 1 }.count, 5)
        XCTAssertEqual(thirdRow.filter { $0.y == 39 && $0.opacity == 1 }.count, 5)
        XCTAssertTrue(dissolving.allSatisfy { $0.opacity < 1 && $0.scale < 1 })
        XCTAssertTrue(blank.isEmpty)

        // The staggered fourth line is still gathering when the dissolve begins.
        for time in stride(from: 0.0, through: 5_400.0, by: 50.0) {
            guard case .generate(let kernels) = ScarecrowMotif.waitGenerate.state(atMilliseconds: time) else {
                return XCTFail("Generate motif should return kernel state at \(time)")
            }
            let completeRows = [13.0, 26.0, 39.0, 52.0].filter { row in
                let rowKernels = kernels.filter { $0.y == row }
                let expectedCount = row == 52 ? 3 : 5
                return rowKernels.count == expectedCount && rowKernels.allSatisfy { $0.opacity == 1 && $0.scale == 1 }
            }
            XCTAssertLessThan(completeRows.count, 4, "All four lines must never be complete at \(time) ms")
        }
    }

    func testCompactWheatUsesFourEaseOutStagesAndReverseEaseInClearing() throws {
        guard case .compact(let empty) = ScarecrowMotif.waitCompact.state(atMilliseconds: 0),
              case .compact(let halfPair) = ScarecrowMotif.waitCompact.state(atMilliseconds: 130),
              case .compact(let firstComplete) = ScarecrowMotif.waitCompact.state(atMilliseconds: 260),
              case .compact(let grown) = ScarecrowMotif.waitCompact.state(atMilliseconds: 1_040),
              case .compact(let clearingTip) = ScarecrowMotif.waitCompact.state(atMilliseconds: 1_545),
              case .compact(let clearingPairThree) = ScarecrowMotif.waitCompact.state(atMilliseconds: 1_680),
              case .compact(let cleared) = ScarecrowMotif.waitCompact.state(atMilliseconds: 1_860)
        else { return XCTFail("Compact wheat should return four growth stages") }

        XCTAssertEqual(empty, [0, 0, 0, 0])
        XCTAssertEqual(halfPair[0], 0.75, accuracy: 0.001)
        XCTAssertEqual(firstComplete, [1, 0, 0, 0])
        XCTAssertEqual(grown, [1, 1, 1, 1])
        XCTAssertEqual(clearingTip[3], 0.75, accuracy: 0.001)
        XCTAssertEqual(clearingPairThree[3], 0)
        XCTAssertEqual(clearingPairThree[2], 0)
        XCTAssertEqual(clearingPairThree[1], 1)
        XCTAssertEqual(cleared, [0, 0, 0, 0])
    }
}
