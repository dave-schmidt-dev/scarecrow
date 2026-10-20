import Foundation
import ScarecrowShared

/// The approved dark Scarecrow motifs used while the Mac recorder works.
enum ScarecrowMotif: String, CaseIterable {
    case loadingWheatGrowth = "loading-wheat-growth"
    case waitSave = "wait-save-record-settles-into-tray"
    case waitSearch = "wait-search-lens-sweeps-furrows"
    case waitGenerate = "wait-generate-grain-gathers-into-lines"
    case waitVerify = "wait-verify-check-over-record"
    case waitCompact = "wait-compact-pared-down-wheat"
    case recordingsHat = "recordings-hat-over-open-inbox"
    case captureHat = "capture-hat-topped-microphone"
    case refreshArrow = "refresh-continuous-circular-arrow"

    var cycleMilliseconds: Double? {
        switch self {
        case .loadingWheatGrowth: 5_840
        case .waitSave: 2_800
        case .waitSearch: 4_800
        case .waitGenerate: 7_200
        case .waitVerify: 2_400
        case .waitCompact: 2_000
        case .recordingsHat, .captureHat, .refreshArrow: nil
        }
    }

    var isAnimated: Bool { cycleMilliseconds != nil }
    var usesOriginalAssetColors: Bool { self == .waitSearch || self == .waitSave }

    /// Asset names are separate because each approved size has its own markup.
    var availableSizes: [Int] { self == .waitCompact ? [16, 20, 64] : [20, 64] }

    func assetName(sizePixels: Int) -> String? {
        guard availableSizes.contains(sizePixels) else { return nil }
        return "\(rawValue)-\(sizePixels)"
    }

    /// Selects the approved still frame when motion is reduced or inactive.
    func stillAssetName(reduceMotion: Bool, isActive: Bool, sizePixels: Int) -> String? {
        guard let assetName = assetName(sizePixels: sizePixels),
              reduceMotion || !isActive || !isAnimated else { return nil }
        return assetName
    }

    var accessibilityLabel: String {
        switch self {
        case .loadingWheatGrowth: "Wheat offshoots grow one at a time"
        case .waitSave: "Saving: a record settles into an open tray"
        case .waitSearch: "Searching: a lens scans along rows of text"
        case .waitGenerate: "Generating: grain gathers into lines of text"
        case .waitVerify: "Verifying: a check is traced over a record"
        case .waitCompact: "Busy: a simplified wheat sprig grows"
        case .recordingsHat: "Hat and open inbox"
        case .captureHat: "Field hat and microphone"
        case .refreshArrow: "Single circular refresh arrow"
        }
    }

    /// Returns the indeterminate motif used beside a running Process step.
    static func forProcessingStep(_ step: ScarecrowProcessingStep.Step) -> Self? {
        switch step {
        case .compress: .waitSave
        case .diarize: .waitSearch
        case .generate: .waitGenerate
        case .review: .waitVerify
        case .admission, .speakerReview, .publish: nil
        }
    }

    /// Samples the approved phase timeline. Times wrap at the contract cycle.
    func state(atMilliseconds milliseconds: Double) -> State {
        guard let cycleMilliseconds else { return .still }
        let time = Self.wrapped(milliseconds, cycle: cycleMilliseconds)
        return switch self {
        case .loadingWheatGrowth: .wheat(scales: Self.wheatScales(at: time))
        case .waitSearch: Self.searchState(at: time)
        case .waitSave: Self.saveState(at: time)
        case .waitGenerate: Self.generateState(at: time)
        case .waitVerify: Self.verifyState(at: time)
        case .waitCompact: .compact(scales: Self.compactScales(at: time))
        case .recordingsHat, .captureHat, .refreshArrow: .still
        }
    }

    enum State: Equatable {
        case still
        case wheat(scales: [Double])
        case compact(scales: [Double])
        case search(x: Double, y: Double, lensOpacity: Double, highlightOpacity: Double)
        case save(recordOffsetY: Double, recordOpacity: Double, settleTicksOpacity: Double)
        case generate(kernels: [Kernel])
        case verify(checkProgress: Double, scale: Double)
    }

    struct Kernel: Equatable {
        let x: Double
        let y: Double
        let scale: Double
        let opacity: Double
    }

    private static let wheatAnchors = [47.0, 43.0, 38.0, 33.0, 28.0, 23.0, 18.0, 14.0]

    private static func wheatScales(at time: Double) -> [Double] {
        wheatAnchors.enumerated().map { index, _ in
            let growStart = Double(index) * 360
            let growEnd = growStart + 360
            if time < growEnd { return clamp((time - growStart) / 360) }
            if time < 3_600 { return 1 }

            let reverseIndex = 7 - index
            let clearStart = 3_600 + Double(reverseIndex) * 280
            return 1 - clamp((time - clearStart) / 280)
        }
    }

    private static func searchState(at time: Double) -> State {
        let position: (x: Double, y: Double)
        let lensOpacity: Double
        let highlightOpacity: Double
        switch time {
        case 0..<300:
            let p = easeOut(time / 300)
            position = interpolate(from: (32, 32), to: (21, 17), progress: p)
            lensOpacity = p
            highlightOpacity = p
        case 300..<1_300:
            let p = easeInOut((time - 300) / 1_000)
            position = interpolate(from: (21, 17), to: (43, 17), progress: p)
            lensOpacity = 1; highlightOpacity = 1
        case 1_300..<1_700:
            let p = (time - 1_300) / 400
            position = interpolate(from: (43, 17), to: (43, 32), progress: p)
            lensOpacity = 1; highlightOpacity = 1
        case 1_700..<2_700:
            let p = (time - 1_700) / 1_000
            position = interpolate(from: (43, 32), to: (21, 32), progress: p)
            lensOpacity = 1; highlightOpacity = 1
        case 2_700..<3_100:
            let p = (time - 2_700) / 400
            position = interpolate(from: (21, 32), to: (21, 47), progress: p)
            lensOpacity = 1; highlightOpacity = 1
        case 3_100..<4_100:
            let p = (time - 3_100) / 1_000
            position = interpolate(from: (21, 47), to: (43, 47), progress: p)
            lensOpacity = 1; highlightOpacity = 1
        case 4_100..<4_500:
            let p = easeIn((time - 4_100) / 400)
            position = interpolate(from: (43, 47), to: (32, 32), progress: p)
            lensOpacity = 1 - p
            highlightOpacity = 1 - p
        default:
            position = (32, 32)
            lensOpacity = 0; highlightOpacity = 0
        }
        return .search(x: position.x, y: position.y, lensOpacity: lensOpacity,
                       highlightOpacity: highlightOpacity)
    }

    private static func saveState(at time: Double) -> State {
        if time < 850 {
            let progress = easeIn(time / 850)
            return .save(recordOffsetY: -12 + 36 * progress, recordOpacity: 1, settleTicksOpacity: 0)
        }
        if time < 1_250 {
            let progress = (time - 850) / 400
            let bounce = 2.4 * (1 - progress) * sin(progress * 2 * .pi)
            let ticks = progress < 0.3 ? progress / 0.3 : max(0, (1 - progress) / 0.7)
            return .save(recordOffsetY: 24 + bounce, recordOpacity: 1,
                         settleTicksOpacity: clamp(ticks))
        }
        if time < 2_300 {
            return .save(recordOffsetY: 24, recordOpacity: 1, settleTicksOpacity: 0)
        }
        let progress = easeIn((time - 2_300) / 500)
        return .save(recordOffsetY: 24, recordOpacity: 1 - progress, settleTicksOpacity: 0)
    }

    private static func generateState(at time: Double) -> State {
        let rows: [(y: Double, xs: [Double])] = [
            (13, [14.2, 23.8, 33.4, 43, 52.6]),
            (26, [14.2, 23.8, 33.4, 43, 52.6]),
            (39, [14.2, 23.8, 33.4, 43, 52.6]),
            (52, [14.2, 23.8, 33.4]),
        ]
        let offsets = [0.0, 1_500, 3_000, 4_500]
        var kernels: [Kernel] = []
        for (rowIndex, row) in rows.enumerated() {
            for (kernelIndex, targetX) in row.xs.enumerated() {
                let start = offsets[rowIndex] + Double(kernelIndex) * 150
                if time < start || time >= 6_100 { continue }
                let gatherProgress = clamp((time - start) / 700)
                let direction = kernelIndex.isMultiple(of: 2) ? 1.0 : -1.0
                let startX = targetX + direction * 12
                let startY = row.y + (rowIndex.isMultiple(of: 2) ? -6 : 6)
                let gatheredX = startX + (targetX - startX) * gatherProgress
                let gatheredY = startY + (row.y - startY) * gatherProgress
                if time < 5_400 {
                    if gatherProgress == 0 { continue }
                    kernels.append(Kernel(x: gatheredX,
                                          y: gatheredY,
                                          scale: gatherProgress, opacity: gatherProgress))
                } else {
                    let dissolveProgress = clamp((time - 5_400) / 700)
                    kernels.append(Kernel(x: gatheredX, y: gatheredY - 8 * dissolveProgress,
                                          scale: gatherProgress * (1 - dissolveProgress * 0.45),
                                          opacity: gatherProgress * (1 - dissolveProgress)))
                }
            }
        }
        return .generate(kernels: kernels)
    }


    private static func compactScales(at time: Double) -> [Double] {
        var scales = (0..<4).map { index -> Double in
            let start = Double(index) * 260
            return easeOut(clamp((time - start) / 260))
        }
        if time >= 1_040 { scales = [1, 1, 1, 1] }
        if time >= 1_500 {
            for index in 0..<4 {
                let clearStart = 1_500 + Double(index) * 90
                let growthIndex = 3 - index
                scales[growthIndex] = 1 - easeIn(clamp((time - clearStart) / 90))
            }
        }
        return scales
    }

    private static func verifyState(at time: Double) -> State {
        let check: Double
        if time < 300 { check = 0 }
        else if time < 1_000 { check = easeInOut((time - 300) / 700) }
        else if time < 1_700 { check = 1 }
        else if time < 2_200 { check = 1 - easeInOut((time - 1_700) / 500) }
        else { check = 0 }

        let scale: Double
        if (1_000..<1_250).contains(time) {
            let progress = (time - 1_000) / 250
            scale = progress < 0.5
                ? 1 + 0.12 * (progress * 2)
                : 1.12 - 0.12 * ((progress - 0.5) * 2)
        } else {
            scale = 1
        }
        return .verify(checkProgress: check, scale: scale)
    }

    private static func wrapped(_ value: Double, cycle: Double) -> Double {
        let remainder = value.truncatingRemainder(dividingBy: cycle)
        return remainder < 0 ? remainder + cycle : remainder
    }

    private static func clamp(_ value: Double) -> Double { min(1, max(0, value)) }
    private static func easeIn(_ value: Double) -> Double { value * value }
    private static func easeOut(_ value: Double) -> Double { 1 - pow(1 - value, 2) }
    private static func easeInOut(_ value: Double) -> Double {
        let p = clamp(value)
        return p * p * (3 - 2 * p)
    }
    private static func interpolate(from: (Double, Double), to: (Double, Double), progress: Double)
        -> (x: Double, y: Double) {
        (from.0 + (to.0 - from.0) * progress, from.1 + (to.1 - from.1) * progress)
    }
}
