import SwiftUI
import ScarecrowShared

/// Native SwiftUI port of the owner-approved scarecrow threshing activity indicator.
struct ScarecrowThreshingView: View {
    var size: CGFloat = 24
    var reduceMotionOverride: Bool? = nil
    /// Pins one loop time for deterministic renders (tests and previews).
    var fixedMilliseconds: Double? = nil

    @Environment(\.accessibilityReduceMotion) private var environmentReduceMotion

    private var reduceMotion: Bool { reduceMotionOverride ?? environmentReduceMotion }
    private var tier: Int { ScarecrowThreshing.tier(forSize: size) }

    // Approved threshing tones (dark theme) for body and head; hat/ear and straw
    // use the shared accent tokens.
    private static let bodyTone = Color(red: 0x8c / 255, green: 0x64 / 255, blue: 0x14 / 255)
    private static let headTone = Color(red: 0xf0 / 255, green: 0xd2 / 255, blue: 0x7a / 255)

    var body: some View {
        Group {
            if let fixedMilliseconds {
                canvas(at: fixedMilliseconds)
            } else if reduceMotion {
                canvas(at: ScarecrowThreshing.stillMilliseconds)
            } else {
                TimelineView(.animation(minimumInterval: 1.0 / 30.0, paused: false)) { timeline in
                    let ms = timeline.date.timeIntervalSinceReferenceDate * 1_000
                    canvas(at: ms)
                }
            }
        }
        .frame(width: size, height: size)
    }

    private func canvas(at milliseconds: Double) -> some View {
        let frame = ScarecrowThreshing.frame(atMilliseconds: milliseconds, tier: tier)
        return Canvas { context, canvasSize in
            var scaled = context
            scaled.scaleBy(x: canvasSize.width / 48, y: canvasSize.height / 48)
            Self.draw(frame, tier: tier, time: milliseconds, in: &scaled)
        }
        .accessibilityHidden(true)
    }

    // MARK: - Drawing

    private static func draw(
        _ frame: ScarecrowThreshing.Frame,
        tier: Int,
        time: Double,
        in context: inout GraphicsContext
    ) {
        drawWheat(frame.stalks, tier: tier, in: &context)
        drawGrains(frame.grains, chaff: frame.chaff, tier: tier, in: &context)
        drawLegs(frame, tier: tier, time: time, in: &context)
        if tier > 0 {
            strokePolyline(
                [frame.backShoulder, frame.backArm.elbow, frame.backArm.hand],
                width: 3.6, color: bodyTone.opacity(0.55), in: &context)
        }
        // SVG: translate(0, dip) rotate(-lean, 30, 34)
        var body = context
        body.translateBy(x: 0, y: frame.dip)
        body.concatenate(
            CGAffineTransform(translationX: 30, y: 34)
                .rotated(by: -frame.lean * .pi / 180)
                .translatedBy(x: -30, y: -34))
        drawBodyGroup(frame, tier: tier, time: time, in: &body)
        strokePolyline(
            [frame.frontShoulder, frame.frontArm.elbow, frame.frontArm.hand],
            width: tier > 0 ? 3.6 : 4.2, color: bodyTone, in: &context)
        drawFlail(frame, tier: tier, time: time, in: &context)
    }

    private static func drawBodyGroup(
        _ frame: ScarecrowThreshing.Frame,
        tier: Int,
        time: Double,
        in context: inout GraphicsContext
    ) {
        var jacket = Path()
        jacket.move(to: CGPoint(x: 26.4, y: 24.4))
        jacket.addQuadCurve(to: CGPoint(x: 28.6, y: 22.4), control: CGPoint(x: 26.4, y: 22.4))
        jacket.addLine(to: CGPoint(x: 31.4, y: 22.4))
        jacket.addQuadCurve(to: CGPoint(x: 33.6, y: 24.4), control: CGPoint(x: 33.6, y: 22.4))
        jacket.addLine(to: CGPoint(x: 35, y: 35.8))
        jacket.addQuadCurve(to: CGPoint(x: 25, y: 35.8), control: CGPoint(x: 30, y: 37.4))
        jacket.closeSubpath()
        context.fill(jacket, with: .color(bodyTone))

        if tier > 0 {
            drawFan(x: 30, y: 22.6, ang: -90, len: 3.4, n: 5, spread: 26, t: time,
                    width: 1.1, color: .scarecrowAccentStrong, in: &context)
            drawFan(x: 26.8, y: 36, ang: 95, len: 2.8, n: 3, spread: 28, t: time,
                    width: 1, color: .scarecrowAccentStrong, in: &context)
            drawFan(x: 33.2, y: 36, ang: 85, len: 2.8, n: 3, spread: 28, t: time,
                    width: 1, color: .scarecrowAccentStrong, in: &context)
            drawFan(x: 30, y: 36.6, ang: 90, len: 2.6, n: 3, spread: 26, t: time,
                    width: 1, color: .scarecrowAccentStrong, in: &context)
        }
        if tier == 2 {
            var patchCtx = context
            patchCtx.concatenate(
                CGAffineTransform(translationX: 29, y: 29)
                    .rotated(by: -6 * .pi / 180)
                    .translatedBy(x: -29, y: -29))
            patchCtx.fill(
                Path(CGRect(x: 27.4, y: 27.4, width: 3.4, height: 3.4)),
                with: .color(.scarecrowAccent))
            strokeLine(CGPoint(x: 28, y: 28), CGPoint(x: 30.2, y: 30.2),
                       width: 0.4, color: bodyTone.opacity(0.9), in: &context)
            strokeLine(CGPoint(x: 30.2, y: 28), CGPoint(x: 28, y: 30.2),
                       width: 0.4, color: bodyTone.opacity(0.9), in: &context)
            var belt = Path()
            belt.move(to: CGPoint(x: 26.2, y: 33))
            belt.addQuadCurve(to: CGPoint(x: 34, y: 33), control: CGPoint(x: 30, y: 34.2))
            context.stroke(belt, with: .color(.scarecrowAccentStrong),
                           style: StrokeStyle(lineWidth: 1, lineCap: .round, lineJoin: .round))
        }

        context.fill(Path(ellipseIn: CGRect(x: 30 - 3.4, y: 17.2 - 3.4, width: 6.8, height: 6.8)),
                      with: .color(headTone))
        if tier == 2 {
            context.fill(Path(ellipseIn: CGRect(x: 28.6 - 0.55, y: 16.7 - 0.55, width: 1.1, height: 1.1)),
                          with: .color(bodyTone))
            context.fill(Path(ellipseIn: CGRect(x: 31.1 - 0.55, y: 16.7 - 0.55, width: 1.1, height: 1.1)),
                          with: .color(bodyTone))
            var smile = Path()
            smile.move(to: CGPoint(x: 28.6, y: 18.9))
            smile.addQuadCurve(to: CGPoint(x: 31.4, y: 18.8), control: CGPoint(x: 29.9, y: 19.8))
            context.stroke(smile, with: .color(bodyTone),
                           style: StrokeStyle(lineWidth: 0.45, lineCap: .round, lineJoin: .round))
        }
        if tier > 0 {
            drawFan(x: 26.8, y: 14.6, ang: 200, len: 3, n: 3, spread: 18, t: time,
                    width: 1, color: .scarecrowAccentStrong, in: &context)
            drawFan(x: 33.4, y: 14.6, ang: -20, len: 3, n: 3, spread: 18, t: time,
                    width: 1, color: .scarecrowAccentStrong, in: &context)
        }

        var hat = context
        hat.concatenate(
            CGAffineTransform(translationX: 30, y: 13)
                .rotated(by: -frame.hatLag * 0.9 * .pi / 180)
                .translatedBy(x: -30, y: -13))
        drawHat(frame, tier: tier, in: &hat)
    }

    private static func drawHat(
        _ frame: ScarecrowThreshing.Frame,
        tier: Int,
        in context: inout GraphicsContext
    ) {
        var crown = Path()
        crown.move(to: CGPoint(x: 25.4, y: 11.8))
        crown.addQuadCurve(to: CGPoint(x: 30, y: 4.4), control: CGPoint(x: 25.2, y: 4.4))
        crown.addQuadCurve(to: CGPoint(x: 34.6, y: 11.8), control: CGPoint(x: 34.8, y: 4.4))
        crown.closeSubpath()
        context.fill(crown, with: .color(.scarecrowAccent))
        strokeLine(CGPoint(x: 22.4, y: 12.4), CGPoint(x: 37.6, y: 12.4),
                   width: tier > 0 ? 2.3 : 2.7, color: .scarecrowAccent, in: &context)
        if tier > 0 {
            strokeLine(CGPoint(x: 25.6, y: 10.2), CGPoint(x: 34.4, y: 10.2),
                       width: 1.3, color: bodyTone, in: &context)
            let sw = frame.hatLag * 1.5
            var sprig = Path()
            sprig.move(to: CGPoint(x: 33.4, y: 9.6))
            sprig.addQuadCurve(
                to: CGPoint(x: 36.6 + sw * 0.5, y: 3.4),
                control: CGPoint(x: 36 + sw * 0.3, y: 6.5))
            context.stroke(sprig, with: .color(.scarecrowAccentStrong),
                           style: StrokeStyle(lineWidth: 0.9, lineCap: .round, lineJoin: .round))
            var earCtx = context
            earCtx.concatenate(
                CGAffineTransform(translationX: 36.7 + sw * 0.5, y: 3.6)
                    .rotated(by: (8 + sw) * .pi / 180)
                    .scaledBy(x: 0.38, y: 0.38))
            drawEar(lod: 1, scale: 1, color: .scarecrowAccent, in: &earCtx)
        }
    }

    private static func drawLegs(
        _ frame: ScarecrowThreshing.Frame,
        tier: Int,
        time: Double,
        in context: inout GraphicsContext
    ) {
        let hy = 34 + frame.dip
        let kb = clamp(frame.lean / 13, 0, 1.2)
        let w = tier > 0 ? 3.2 : 3.7
        let fk = CGPoint(x: 28.4 - 1.6 - kb * 3.2, y: (hy + 45) / 2 + 0.4)
        let bk = CGPoint(x: 32 + 0.8 + kb * 0.8, y: (hy + 45) / 2)
        strokePolyline(
            [CGPoint(x: 31, y: hy), bk, CGPoint(x: 34.2, y: groundY - 0.6)],
            width: w, color: bodyTone, in: &context)
        strokePolyline(
            [CGPoint(x: 29, y: hy), fk, CGPoint(x: 25.6 - kb * 0.8, y: groundY - 0.6)],
            width: w, color: bodyTone, in: &context)
        if tier > 0 {
            strokeLine(CGPoint(x: 25.6 - kb * 0.8, y: groundY - 0.2),
                       CGPoint(x: 22.8 - kb * 0.8, y: groundY - 0.2),
                       width: w - 0.3, color: bodyTone, in: &context)
            strokeLine(CGPoint(x: 34.2, y: groundY - 0.2), CGPoint(x: 31.6, y: groundY - 0.2),
                       width: w - 0.3, color: bodyTone, in: &context)
        }
        if tier == 2 {
            drawFan(x: 34.2, y: groundY - 2, ang: 70, len: 3, n: 3, spread: 26, t: time,
                    width: 0.8, color: .scarecrowAccentStrong, in: &context)
            drawFan(x: 25.6 - kb * 0.8, y: groundY - 2, ang: 110, len: 3, n: 3, spread: 26,
                    t: time, width: 0.8, color: .scarecrowAccentStrong, in: &context)
        }
    }

    private static func drawFlail(
        _ frame: ScarecrowThreshing.Frame,
        tier: Int,
        time: Double,
        in context: inout GraphicsContext
    ) {
        strokeLine(
            CGPoint(x: frame.handleStart.x, y: frame.handleStart.y),
            CGPoint(x: frame.tip.x, y: frame.tip.y),
            width: tier > 0 ? 1.9 : 2.3, color: bodyTone, in: &context)
        strokeLine(
            CGPoint(x: frame.beaterStart.x, y: frame.beaterStart.y),
            CGPoint(x: frame.beaterEnd.x, y: frame.beaterEnd.y),
            width: tier > 0 ? 3.6 : 4.2, color: .scarecrowAccent, in: &context)
        let tipR = tier > 0 ? 1.1 : 1.3
        context.fill(
            Path(ellipseIn: CGRect(x: frame.tip.x - tipR, y: frame.tip.y - tipR,
                                   width: tipR * 2, height: tipR * 2)),
            with: .color(.scarecrowAccent))
        let handR = tier > 0 ? 2.0 : 2.2
        context.fill(
            Path(ellipseIn: CGRect(x: frame.frontArm.hand.x - handR,
                                   y: frame.frontArm.hand.y - handR,
                                   width: handR * 2, height: handR * 2)),
            with: .color(headTone))
        if tier > 0 {
            let hx = frame.frontArm.hand.x
            let hy = frame.frontArm.hand.y
            let ex = frame.frontArm.elbow.x
            let ey = frame.frontArm.elbow.y
            let ang = atan2(ey - hy, ex - hx) * 180 / .pi
            drawFan(x: hx + (ex - hx) * 0.25, y: hy + (ey - hy) * 0.25,
                    ang: ang, len: 3, n: 3, spread: 34, t: time,
                    width: 0.9, color: .scarecrowAccentStrong, in: &context)
        }
    }

    private static let groundY = 45.0

    private static func drawWheat(
        _ stalks: [ScarecrowThreshing.Stalk],
        tier: Int,
        in context: inout GraphicsContext
    ) {
        for stalk in stalks {
            var group = context
            group.opacity = stalk.alpha
            let a = stalk.angle * .pi / 180
            let tx = stalk.x + sin(a) * stalk.height
            let ty = groundY - cos(a) * stalk.height
            let ca = a * 0.4
            let cx = stalk.x + sin(ca) * stalk.height * 0.55
            let cy = groundY - cos(ca) * stalk.height * 0.55
            var stem = Path()
            stem.move(to: CGPoint(x: stalk.x, y: groundY))
            stem.addQuadCurve(to: CGPoint(x: tx, y: ty), control: CGPoint(x: cx, y: cy))
            let col: Color = tier > 0 ? .scarecrowAccentStrong : .scarecrowAccent
            let sw = tier > 0 ? 1.2 : 1.9
            group.stroke(stem, with: .color(col),
                         style: StrokeStyle(lineWidth: sw, lineCap: .round, lineJoin: .round))
            if stalk.hasEar {
                let es = tier > 0 ? (stalk.rank != 0 ? 0.82 : 1.0) : 1.2
                let earColor: Color = stalk.rank != 0 ? .scarecrowAccentStrong : .scarecrowAccent
                var earCtx = group
                earCtx.concatenate(
                    CGAffineTransform(translationX: tx, y: ty + 1.2)
                        .rotated(by: stalk.angle * 1.1 * .pi / 180))
                drawEar(lod: tier, scale: es, color: earColor, in: &earCtx)
            }
        }
    }

    private static func drawEar(
        lod: Int, scale: Double, color: Color, in context: inout GraphicsContext
    ) {
        var scaled = context
        scaled.scaleBy(x: scale, y: scale)
        if lod == 0 {
            var sil = Path()
            sil.move(to: CGPoint(x: 0, y: 1.4))
            sil.addQuadCurve(to: CGPoint(x: 0, y: -7), control: CGPoint(x: 2.5, y: -2.4))
            sil.addQuadCurve(to: CGPoint(x: 0, y: 1.4), control: CGPoint(x: -2.5, y: -2.4))
            sil.closeSubpath()
            scaled.fill(sil, with: .color(color))
            return
        }
        let pairs = lod == 1 ? 3 : 4
        for j in 0..<pairs {
            let y = -Double(j) * 2.1
            fillRotatedEllipse(
                cx: -1.25, cy: y, rx: 1.05, ry: 1.9, degrees: -24, color: color, in: &scaled)
            fillRotatedEllipse(
                cx: 1.25, cy: y - 0.8, rx: 1.05, ry: 1.9, degrees: 24, color: color, in: &scaled)
        }
        let tipY = -Double(pairs) * 2.1 - 0.4
        scaled.fill(
            Path(ellipseIn: CGRect(x: -0.95, y: tipY - 1.9, width: 1.9, height: 3.8)),
            with: .color(color))
        if lod == 2 {
            let base = -Double(pairs) * 2.1
            var awns = Path()
            awns.move(to: CGPoint(x: -1, y: base))
            awns.addLine(to: CGPoint(x: -2.2, y: base - 4.5))
            awns.move(to: CGPoint(x: 0, y: base))
            awns.addLine(to: CGPoint(x: 0, y: base - 5.4))
            awns.move(to: CGPoint(x: 1, y: base))
            awns.addLine(to: CGPoint(x: 2.2, y: base - 4.5))
            scaled.opacity = 0.9
            scaled.stroke(awns, with: .color(.scarecrowAccentStrong),
                          style: StrokeStyle(lineWidth: 0.45, lineCap: .round, lineJoin: .round))
        }
    }

    private static func drawGrains(
        _ grains: [ScarecrowThreshing.Grain],
        chaff: [ScarecrowThreshing.Chaff],
        tier: Int,
        in context: inout GraphicsContext
    ) {
        let rx = tier > 0 ? 1.25 : 1.5
        let ry = tier > 0 ? 0.8 : 1.5
        for g in grains {
            var gc = context
            gc.opacity = g.opacity
            fillRotatedEllipse(
                cx: g.x, cy: g.y, rx: rx, ry: ry, degrees: g.rotation,
                color: .scarecrowAccent, in: &gc)
        }
        for c in chaff {
            var cc = context
            cc.opacity = c.opacity
            strokeLine(CGPoint(x: c.x - 1.2, y: c.y), CGPoint(x: c.x + 1.2, y: c.y),
                       width: 0.7, color: .scarecrowAccentStrong, in: &cc)
        }
    }

    private static func drawFan(
        x: Double, y: Double, ang: Double, len: Double, n: Int, spread: Double,
        t: Double, width: Double, color: Color, in context: inout GraphicsContext
    ) {
        var path = Path()
        for j in 0..<n {
            let a = (ang + (Double(j) - Double(n - 1) / 2) * spread
                + sin(t * 0.005 + Double(j) * 1.9) * 4) * .pi / 180
            let l = len * (0.8 + 0.2 * ScarecrowThreshing.hash(Double(j) + x))
            path.move(to: CGPoint(x: x, y: y))
            path.addLine(to: CGPoint(x: x + cos(a) * l, y: y + sin(a) * l))
        }
        context.stroke(path, with: .color(color),
                       style: StrokeStyle(lineWidth: width, lineCap: .round, lineJoin: .round))
    }

    private static func fillRotatedEllipse(
        cx: Double, cy: Double, rx: Double, ry: Double, degrees: Double,
        color: Color, in context: inout GraphicsContext
    ) {
        var local = context
        local.concatenate(
            CGAffineTransform(translationX: cx, y: cy)
                .rotated(by: degrees * .pi / 180)
                .translatedBy(x: -cx, y: -cy))
        local.fill(
            Path(ellipseIn: CGRect(x: cx - rx, y: cy - ry, width: rx * 2, height: ry * 2)),
            with: .color(color))
    }

    private static func strokeLine(
        _ a: CGPoint, _ b: CGPoint, width: Double, color: Color,
        in context: inout GraphicsContext
    ) {
        var path = Path()
        path.move(to: a)
        path.addLine(to: b)
        context.stroke(path, with: .color(color),
                       style: StrokeStyle(lineWidth: width, lineCap: .round, lineJoin: .round))
    }

    private static func strokePolyline(
        _ points: [CGPoint], width: Double, color: Color,
        in context: inout GraphicsContext
    ) {
        guard let first = points.first else { return }
        var path = Path()
        path.move(to: first)
        for p in points.dropFirst() { path.addLine(to: p) }
        context.stroke(path, with: .color(color),
                       style: StrokeStyle(lineWidth: width, lineCap: .round, lineJoin: .round))
    }

    private static func strokePolyline(
        _ points: [ScarecrowThreshing.Point], width: Double, color: Color,
        in context: inout GraphicsContext
    ) {
        strokePolyline(points.map { CGPoint(x: $0.x, y: $0.y) }, width: width, color: color,
                       in: &context)
    }

    private static func clamp(_ x: Double, _ a: Double, _ b: Double) -> Double {
        min(b, max(a, x))
    }
}
