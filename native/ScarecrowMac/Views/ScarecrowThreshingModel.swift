import CoreGraphics
import Foundation

/// Pure geometry for the owner-approved scarecrow threshing activity indicator
/// (`docs/motifs/proposals/2026-11-13-threshing-mid/index.html`).
enum ScarecrowThreshing {
    static let loopMilliseconds = 1400.0
    /// TIMP + 40: the Reduce Motion still (flail on the wheat).
    static let stillMilliseconds = 460.0

    struct Point: Equatable {
        var x: Double
        var y: Double
    }

    struct Stalk: Equatable {
        var x: Double
        var height: Double
        var angle: Double
        var alpha: Double
        var hasEar: Bool
        var rank: Int
    }

    struct Grain: Equatable {
        var x: Double
        var y: Double
        var rotation: Double
        var opacity: Double
    }

    struct Chaff: Equatable {
        var x: Double
        var y: Double
        var opacity: Double
    }

    struct Arm: Equatable {
        var elbow: Point
        var hand: Point
    }

    /// Everything the Canvas needs for one deterministic sample.
    struct Frame: Equatable {
        var lean: Double
        var dip: Double
        var hand: Point
        var tip: Point
        var beaterStart: Point
        var beaterEnd: Point
        var handleStart: Point
        var hatLag: Double
        var frontShoulder: Point
        var frontArm: Arm
        var backShoulder: Point
        var backArm: Arm
        var stalks: [Stalk]
        var grains: [Grain]
        var chaff: [Chaff]
    }

    static func tier(forSize size: CGFloat) -> Int {
        if size <= 26 { return 0 }
        if size <= 55 { return 1 }
        return 2
    }

    static func frame(atMilliseconds milliseconds: Double, tier: Int) -> Frame {
        let t = Self.mod(milliseconds, loopMilliseconds)
        let pose = Self.pose(Self.mod(t, loopMilliseconds) / loopMilliseconds)
        let lean = pose[0]
        let hand = Point(x: pose[1], y: pose[2])
        let angle = pose[3]
        let rad = angle * .pi / 180
        let dx = -cos(rad)
        let dy = -sin(rad)
        let tip = Point(x: hand.x + dx * handleLength, y: hand.y + dy * handleLength)
        let beaterAngle = Self.table(beaterTable, t)
        let beaterRad = beaterAngle * .pi / 180
        let bdx = -cos(beaterRad)
        let bdy = -sin(beaterRad)
        let beaterStart = Point(x: tip.x + bdx * 1.6, y: tip.y + bdy * 1.6)
        let beaterEnd = Point(
            x: tip.x + bdx * (beaterLength + 1.6),
            y: tip.y + bdy * (beaterLength + 1.6))
        let hatLag = Self.table(hatTable, t)
        let dip = 1.5 * Self.clamp(lean / 13)
        let stateLean = lean
        let frontShoulder = Self.bodyPoint(lean: stateLean, dip: dip, x: 29, y: 26)
        let backShoulder = Self.bodyPoint(lean: stateLean, dip: dip, x: 31.5, y: 26)
        let frontArm = Self.arm(shoulder: frontShoulder, hand: hand, upper: 5.6, lower: 5.6)
        let backTarget = Point(x: hand.x + dx * -3, y: hand.y + dy * -3)
        let backArm = Self.arm(shoulder: backShoulder, hand: backTarget, upper: 5.4, lower: 5.4)
        let handleStart = Point(x: hand.x - dx * 3, y: hand.y - dy * 3)
        let stalks = Self.wheat(at: t, tier: tier)
        let (grains, chaff) = Self.grainAndChaff(at: t, tier: tier)
        return Frame(
            lean: lean, dip: dip, hand: hand, tip: tip,
            beaterStart: beaterStart, beaterEnd: beaterEnd, handleStart: handleStart,
            hatLag: hatLag,
            frontShoulder: frontShoulder, frontArm: frontArm,
            backShoulder: backShoulder, backArm: backArm,
            stalks: stalks, grains: grains, chaff: chaff)
    }

    // MARK: - Constants (matched to the approved JS)

    private static let impactFraction = 0.30
    private static let impactMilliseconds = loopMilliseconds * impactFraction
    private static let wheatAnchor = 10.0
    private static let stalkSpacing = 7.0
    private static let groundY = 45.0
    private static let scrollOrigin = {
        let raw = (wheatAnchor - 7 - 14 * impactFraction).truncatingRemainder(dividingBy: 14)
        return ((raw + 14).truncatingRemainder(dividingBy: 14))
    }()
    private static let scrollVelocity = 14.0 / loopMilliseconds
    private static let handleLength = 9.0
    private static let beaterLength = 7.0
    private static let floorY = 36.8

    private static let raised: [Double] = [-5, 26, 17, 55]
    private static let raised2: [Double] = [-9, 27, 15, 66]
    private static let strike: [Double] = [13, 21, 31, -35]
    private static let bounce: [Double] = [7, 23, 26, -8]
    private static let settle: [Double] = [10, 22, 29, -22]

    private enum Ease {
        case io, `in`, out
    }

    private struct Key {
        var u: Double
        var pose: [Double]
        var ease: Ease?
    }

    private static let keys: [Key] = [
        Key(u: 0, pose: raised, ease: nil),
        Key(u: 0.12, pose: raised2, ease: .io),
        Key(u: impactFraction, pose: strike, ease: .in),
        Key(u: 0.42, pose: bounce, ease: .out),
        Key(u: 0.54, pose: settle, ease: .io),
        Key(u: 1, pose: raised, ease: .io),
    ]

    // MARK: - Spring tables (6 warm-up passes of 1400 one-ms steps)

    private struct SpringTables {
        var beater: [Double]
        var hat: [Double]
    }

    private static let springs: SpringTables = {
        var beater = [Double](repeating: 0, count: Int(loopMilliseconds))
        var hat = [Double](repeating: 0, count: Int(loopMilliseconds))
        var be = pose(0)[3] * .pi / 180
        var bv = 0.0
        var hx = pose(0)[0]
        var hv = 0.0
        let dt = 0.001
        for _ in 0..<6 {
            for ms in 0..<Int(loopMilliseconds) {
                let p = pose(Double(ms) / loopMilliseconds)
                let a = p[3] * .pi / 180
                bv += (-900 * (be - a) - 18 * bv) * dt
                be += bv * dt
                let tipY = p[2] - handleLength * sin(a)
                if tipY - beaterLength * sin(be) > floorY {
                    be = asin(clamp((tipY - floorY) / beaterLength, -1, 1))
                    if bv < 0 { bv = -bv * 0.15 }
                }
                hv += (-300 * (hx - p[0]) - 8 * hv) * dt
                hx += hv * dt
                beater[ms] = be / (.pi / 180)
                hat[ms] = hx - p[0]
            }
        }
        return SpringTables(beater: beater, hat: hat)
    }()

    private static var beaterTable: [Double] { springs.beater }
    private static var hatTable: [Double] { springs.hat }

    // MARK: - Math

    private static func mod(_ a: Double, _ n: Double) -> Double {
        let r = a.truncatingRemainder(dividingBy: n)
        return r >= 0 ? r : r + n
    }

    private static func clamp(_ x: Double, _ a: Double = 0, _ b: Double = 1) -> Double {
        min(b, max(a, x))
    }

    private static func lerp(_ a: Double, _ b: Double, _ t: Double) -> Double {
        a + (b - a) * t
    }

    private static func ease(_ kind: Ease, _ t: Double) -> Double {
        switch kind {
        case .io:
            return t < 0.5 ? 4 * t * t * t : 1 - pow(-2 * t + 2, 3) / 2
        case .in:
            return pow(t, 2.1)
        case .out:
            return 1 - pow(1 - t, 3)
        }
    }

    /// Deterministic hash matching `hs` in the approved JS.
    static func hash(_ n: Double) -> Double {
        let s = sin(n * 127.1 + 311.7) * 43758.5453
        return s - floor(s)
    }

    private static func pose(_ uRaw: Double) -> [Double] {
        let u = mod(uRaw, 1)
        var i = 1
        while i < keys.count - 1 && u > keys[i].u { i += 1 }
        let a = keys[i - 1]
        let b = keys[i]
        let kind = b.ease ?? .io
        let k = ease(kind, clamp((u - a.u) / (b.u - a.u)))
        return zip(a.pose, b.pose).map { lerp($0, $1, k) }
    }

    private static func table(_ values: [Double], _ ms: Double) -> Double {
        let wrapped = mod(ms, loopMilliseconds)
        let i = Int(floor(wrapped))
        let j = (i + 1) % Int(loopMilliseconds)
        return lerp(values[i], values[j], wrapped - Double(i))
    }

    private static func bodyPoint(lean: Double, dip: Double, x: Double, y: Double) -> Point {
        let th = -lean * .pi / 180
        let dx = x - 30
        let dy = y - 34
        return Point(
            x: 30 + dx * cos(th) - dy * sin(th),
            y: 34 + dx * sin(th) + dy * cos(th) + dip)
    }

    private static func arm(shoulder: Point, hand: Point, upper: Double, lower: Double) -> Arm {
        let dx = hand.x - shoulder.x
        let dy = hand.y - shoulder.y
        let d = hypot(dx, dy)
        let dist = d == 0 ? 1 : d
        let ux = dx / dist
        let uy = dy / dist
        let dd = min(dist, upper + lower - 0.05)
        let a = (upper * upper - lower * lower + dd * dd) / (2 * dd)
        let hh = sqrt(max(0, upper * upper - a * a))
        return Arm(
            elbow: Point(x: shoulder.x + ux * a + uy * hh, y: shoulder.y + uy * a - ux * hh),
            hand: Point(x: shoulder.x + ux * dd, y: shoulder.y + uy * dd))
    }

    // MARK: - Wheat / grain

    private static func wheat(at t: Double, tier: Int) -> [Stalk] {
        var back: [Stalk] = []
        var front: [Stalk] = []
        let scroll = 14 * t / loopMilliseconds
        let ranks: [Int] = tier > 0 ? [1, 0] : [0]
        for k in -6...8 {
            for rank in ranks {
                let u = Double(k) * stalkSpacing + (rank != 0 ? 3.5 : 0)
                let g = floor(u / 14)
                let xg = g * 14 + 7 + scrollOrigin + scroll
                let x = u + scrollOrigin + scroll
                if x < -5 || x > 32 { continue }
                let tau = (xg - wheatAnchor) / scrollVelocity - hash(Double(k) * 3 + Double(rank)) * 45
                let fadeIn = clamp((x + 3) / 8)
                let baseH = (rank != 0 ? 7.2 : 9.2) + hash(Double(k) + Double(rank) * 7) * 1.4
                let sway = 1.7 * sin(2 * .pi * (t / loopMilliseconds + Double(k) / 6 + Double(rank) * 0.2))
                let stalk: Stalk
                if tau < 0 {
                    let near = exp(-pow((x - wheatAnchor) / 8, 2))
                    stalk = Stalk(
                        x: x, height: baseH,
                        angle: sway * (1 - near * 0.7) - near * 2,
                        alpha: fadeIn, hasEar: true, rank: rank)
                } else {
                    let k1 = ease(.out, clamp(tau / 120))
                    let fadeOut = clamp(1 - (x - wheatAnchor - 1) / 15)
                    stalk = Stalk(
                        x: x, height: lerp(baseH, 3.2, k1),
                        angle: (26 + hash(Double(k)) * 10) * k1,
                        alpha: max(0, fadeOut) * 0.9, hasEar: false, rank: rank)
                }
                if rank != 0 { back.append(stalk) } else { front.append(stalk) }
            }
        }
        return back + front
    }

    private static func grainAndChaff(at t: Double, tier: Int) -> ([Grain], [Chaff]) {
        let tau = mod(t - impactMilliseconds, loopMilliseconds)
        guard tau < 440 else { return ([], []) }
        let ts = tau / 1000
        let counts = [3, 5, 8]
        let n = counts[min(max(tier, 0), 2)]
        var grains: [Grain] = []
        grains.reserveCapacity(n)
        for i in 0..<n {
            let vx = -10 + hash(Double(i + 3)) * 32
            let vy = -(17 + hash(Double(i + 8)) * 21)
            let x = wheatAnchor + (Double(i) - Double(n) / 2) * 0.9 + vx * ts
            let y = groundY - 9 + vy * ts + 65 * ts * ts * 2
            grains.append(Grain(
                x: x, y: y,
                rotation: hash(Double(i)) * 80 - 40,
                opacity: 1 - clamp((tau - 250) / 190)))
        }
        var chaff: [Chaff] = []
        if tier == 2 {
            for i in 0..<4 {
                let vx = -14 + hash(Double(i + 30)) * 40
                let vy = -(10 + hash(Double(i + 40)) * 16)
                let x = wheatAnchor + vx * ts * 0.9
                let y = groundY - 10 + vy * ts + 30 * ts * ts
                chaff.append(Chaff(
                    x: x, y: y,
                    opacity: 0.9 * (1 - clamp((tau - 200) / 240))))
            }
        }
        return (grains, chaff)
    }
}
