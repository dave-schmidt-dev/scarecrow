import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

final class ScarecrowThreshingTests: XCTestCase {
    func testFrameWrapsSeamlesslyAtLoopBoundary() {
        for tier in 0...2 {
            let a = ScarecrowThreshing.frame(atMilliseconds: 0, tier: tier)
            let b = ScarecrowThreshing.frame(
                atMilliseconds: ScarecrowThreshing.loopMilliseconds, tier: tier)
            XCTAssertEqual(a, b, "tier \(tier) must wrap seamlessly")
        }
    }

    func testTierBoundaries() {
        XCTAssertEqual(ScarecrowThreshing.tier(forSize: 20), 0)
        XCTAssertEqual(ScarecrowThreshing.tier(forSize: 24), 0)
        XCTAssertEqual(ScarecrowThreshing.tier(forSize: 26), 0)
        XCTAssertEqual(ScarecrowThreshing.tier(forSize: 27), 1)
        XCTAssertEqual(ScarecrowThreshing.tier(forSize: 55), 1)
        XCTAssertEqual(ScarecrowThreshing.tier(forSize: 56), 2)
    }

    func testGrainCountInImpactWindow() {
        let expected = [3, 5, 8]
        for tier in 0...2 {
            let inside = ScarecrowThreshing.frame(atMilliseconds: 700, tier: tier)
            XCTAssertEqual(inside.grains.count, expected[tier], "tier \(tier) impact grains")
            let early = ScarecrowThreshing.frame(atMilliseconds: 100, tier: tier)
            XCTAssertEqual(early.grains.count, 0, "tier \(tier) before impact")
            let late = ScarecrowThreshing.frame(atMilliseconds: 900, tier: tier)
            XCTAssertEqual(late.grains.count, 0, "tier \(tier) after impact")
            let start = ScarecrowThreshing.frame(atMilliseconds: 420, tier: tier)
            XCTAssertEqual(start.grains.count, expected[tier], "tier \(tier) at impact start")
            let end = ScarecrowThreshing.frame(atMilliseconds: 859, tier: tier)
            XCTAssertEqual(end.grains.count, expected[tier], "tier \(tier) near impact end")
        }
    }

    func testStillBeaterIsLowerThanRaised() {
        let raised = ScarecrowThreshing.frame(atMilliseconds: 0, tier: 0)
        let still = ScarecrowThreshing.frame(
            atMilliseconds: ScarecrowThreshing.stillMilliseconds, tier: 0)
        XCTAssertGreaterThan(
            still.beaterEnd.y, raised.beaterEnd.y,
            "still frame should show the flail striking (lower tip)")
    }

    func testHatLagIsLiveAcrossTheLoop() {
        let samples = [0.0, 200.0, 420.0, 700.0, 1000.0].map {
            ScarecrowThreshing.frame(atMilliseconds: $0, tier: 1).hatLag
        }
        let unique = Set(samples.map { ($0 * 1000).rounded() / 1000 })
        XCTAssertGreaterThan(unique.count, 1, "hat spring lag must vary across the loop")
    }

    @MainActor
    func testThreshingViewRendersWithAndWithoutReduceMotion() {
        for reduce in [true, false] {
            let view = ScarecrowThreshingView(size: 24, reduceMotionOverride: reduce)
            let renderer = ImageRenderer(content: view)
            renderer.scale = 1
            guard let image = renderer.nsImage else {
                XCTFail("reduceMotion=\(reduce) must render")
                return
            }
            XCTAssertEqual(Double(image.size.width), 24, accuracy: 0.5)
            XCTAssertEqual(Double(image.size.height), 24, accuracy: 0.5)
        }
    }

    func testHandAndBeaterMatchApprovedJS() {
        // Spot-check against docs/motifs/proposals/2026-11-13-threshing-mid state(t).
        let cases: [(Double, Double, Double, Double, Double)] = [
            // t, handX, handY, endX, endY
            (0, 26, 17, 15.950914118704436, 2.5510343692641317),
            (420, 21, 31, 5.063405152908462, 36.945785616649275),
            (700, 22.14814814814815, 28.555555555555554, 5.385152890872831, 33.86786099889307),
        ]
        for c in cases {
            let frame = ScarecrowThreshing.frame(atMilliseconds: c.0, tier: 1)
            XCTAssertEqual(frame.hand.x, c.1, accuracy: 0.01, "t=\(c.0) hand.x")
            XCTAssertEqual(frame.hand.y, c.2, accuracy: 0.01, "t=\(c.0) hand.y")
            XCTAssertEqual(frame.beaterEnd.x, c.3, accuracy: 0.01, "t=\(c.0) end.x")
            XCTAssertEqual(frame.beaterEnd.y, c.4, accuracy: 0.01, "t=\(c.0) end.y")
        }
    }
}
