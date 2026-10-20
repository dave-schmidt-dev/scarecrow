import SwiftUI
import ScarecrowShared

/// Draws an approved motion state and uses its settled SVG when Reduce Motion is on.
struct ScarecrowMotifView: View {
    let motif: ScarecrowMotif
    var size: CGFloat = 20
    var isActive = true
    var isDecorative = false
    var stillAssetTint: Color = .scarecrowAccent
    var reduceMotionOverride: Bool? = nil

    @Environment(\.accessibilityReduceMotion) private var environmentReduceMotion

    private var reduceMotion: Bool { reduceMotionOverride ?? environmentReduceMotion }

    var body: some View {
        Group {
            if let stillAsset = motif.stillAssetName(
                reduceMotion: reduceMotion, isActive: isActive, sizePixels: Int(size)
            ) {
                Image(stillAsset)
                    .resizable()
                    .interpolation(.high)
                    .renderingMode(motif.usesOriginalAssetColors ? .original : .template)
                    .foregroundStyle(stillAssetTint)
                    .accessibilityHidden(true)
            } else if motif.assetName(sizePixels: Int(size)) == nil {
                EmptyView()
            } else {
                TimelineView(.animation(minimumInterval: 1.0 / 30.0, paused: false)) { timeline in
                    let milliseconds = timeline.date.timeIntervalSinceReferenceDate * 1_000
                    ScarecrowMotifCanvas(motif: motif, state: motif.state(atMilliseconds: milliseconds))
                        .accessibilityHidden(true)
                }
            }
        }
        .frame(width: size, height: size)
        .accessibilityLabel(motif.accessibilityLabel)
        .accessibilityHidden(isDecorative)
    }
}

private struct ScarecrowMotifCanvas: View {
    let motif: ScarecrowMotif
    let state: ScarecrowMotif.State

    var body: some View {
        Canvas { context, size in
            var scaled = context
            scaled.scaleBy(x: size.width / 64, y: size.height / 64)
            draw(state, in: &scaled)
        }
        .accessibilityHidden(true)
    }

    private func draw(_ state: ScarecrowMotif.State, in context: inout GraphicsContext) {
        switch state {
        case .still: break
        case .wheat(let scales): drawWheat(scales, in: &context)
        case .compact(let scales): drawCompactWheat(scales, in: &context)
        case .search(let x, let y, let lensOpacity, let highlightOpacity):
            drawSearch(x: x, y: y, lensOpacity: lensOpacity,
                       highlightOpacity: highlightOpacity, in: &context)
        case .save(let offset, let opacity, let ticks):
            drawSave(recordOffsetY: offset, recordOpacity: opacity,
                     settleTicksOpacity: ticks, in: &context)
        case .generate(let kernels): drawKernels(kernels, in: &context)
        case .verify(let progress, let scale): drawVerification(progress: progress, scale: scale, in: &context)
        }
    }

    private func drawWheat(_ scales: [Double], in context: inout GraphicsContext) {
        let stem = Path { path in
            path.move(to: CGPoint(x: 32, y: 57))
            path.addCurve(to: CGPoint(x: 32, y: 8), control1: CGPoint(x: 31, y: 43),
                          control2: CGPoint(x: 32, y: 29))
        }
        context.stroke(stem, with: .color(.scarecrowAccent), style: StrokeStyle(lineWidth: 2.8, lineCap: .round))
        let anchors = [47.0, 43.0, 38.0, 33.0, 28.0, 23.0, 18.0, 14.0]
        for index in 0..<8 {
            let leaf = wheatLeaf(index)
            let scale = CGFloat(index < scales.count ? scales[index] : 0)
            let anchor = anchors[index]
            let transform = CGAffineTransform(translationX: 32, y: anchor)
                .scaledBy(x: scale, y: scale)
                .translatedBy(x: -32, y: -anchor)
            context.fill(leaf.applying(transform), with: .color(.scarecrowAccent))
            context.stroke(leaf.applying(transform), with: .color(.scarecrowAccent),
                           style: StrokeStyle(lineWidth: 0.5, lineCap: .round, lineJoin: .round))
        }
    }

    /// The eight silhouettes and stem use the approved 20 px SVG path coordinates.
    private func wheatLeaf(_ index: Int) -> Path {
        Path { path in
            switch index {
            case 0:
                path.move(to: CGPoint(x: 32, y: 47)); path.addCurve(to: CGPoint(x: 19, y: 36), control1: CGPoint(x: 28, y: 45), control2: CGPoint(x: 23, y: 41)); path.addCurve(to: CGPoint(x: 32, y: 47), control1: CGPoint(x: 25, y: 37), control2: CGPoint(x: 30, y: 40)); path.closeSubpath()
            case 1:
                path.move(to: CGPoint(x: 32, y: 43)); path.addCurve(to: CGPoint(x: 45, y: 31), control1: CGPoint(x: 36, y: 40), control2: CGPoint(x: 41, y: 36)); path.addCurve(to: CGPoint(x: 32, y: 43), control1: CGPoint(x: 39, y: 32), control2: CGPoint(x: 34, y: 36)); path.closeSubpath()
            case 2:
                path.move(to: CGPoint(x: 32, y: 38)); path.addCurve(to: CGPoint(x: 19, y: 27), control1: CGPoint(x: 28, y: 36), control2: CGPoint(x: 23, y: 32)); path.addCurve(to: CGPoint(x: 32, y: 38), control1: CGPoint(x: 25, y: 28), control2: CGPoint(x: 30, y: 31)); path.closeSubpath()
            case 3:
                path.move(to: CGPoint(x: 32, y: 33)); path.addCurve(to: CGPoint(x: 45, y: 21), control1: CGPoint(x: 36, y: 30), control2: CGPoint(x: 41, y: 26)); path.addCurve(to: CGPoint(x: 32, y: 33), control1: CGPoint(x: 39, y: 22), control2: CGPoint(x: 34, y: 26)); path.closeSubpath()
            case 4:
                path.move(to: CGPoint(x: 32, y: 28)); path.addCurve(to: CGPoint(x: 21, y: 17), control1: CGPoint(x: 28, y: 26), control2: CGPoint(x: 24, y: 22)); path.addCurve(to: CGPoint(x: 32, y: 28), control1: CGPoint(x: 26, y: 18), control2: CGPoint(x: 30, y: 21)); path.closeSubpath()
            case 5:
                path.move(to: CGPoint(x: 32, y: 23)); path.addCurve(to: CGPoint(x: 43, y: 11), control1: CGPoint(x: 36, y: 20), control2: CGPoint(x: 40, y: 16)); path.addCurve(to: CGPoint(x: 32, y: 23), control1: CGPoint(x: 38, y: 12), control2: CGPoint(x: 34, y: 16)); path.closeSubpath()
            case 6:
                path.move(to: CGPoint(x: 32, y: 18)); path.addCurve(to: CGPoint(x: 24, y: 9), control1: CGPoint(x: 29, y: 16), control2: CGPoint(x: 26, y: 13)); path.addCurve(to: CGPoint(x: 32, y: 18), control1: CGPoint(x: 28, y: 10), control2: CGPoint(x: 31, y: 13)); path.closeSubpath()
            default:
                path.move(to: CGPoint(x: 32, y: 14)); path.addCurve(to: CGPoint(x: 38, y: 5), control1: CGPoint(x: 34, y: 11), control2: CGPoint(x: 36, y: 8)); path.addCurve(to: CGPoint(x: 32, y: 14), control1: CGPoint(x: 34, y: 7), control2: CGPoint(x: 32, y: 10)); path.closeSubpath()
            }
        }
    }


    private func drawCompactWheat(_ scales: [Double], in context: inout GraphicsContext) {
        var stem = Path(); stem.move(to: CGPoint(x: 32, y: 59)); stem.addLine(to: CGPoint(x: 32, y: 12))
        context.stroke(stem, with: .color(.scarecrowAccent), style: StrokeStyle(lineWidth: 6, lineCap: .round))
        for index in 0..<3 {
            let anchorY = [48.0, 37.0, 26.0][index]
            let scale = CGFloat(index < scales.count ? scales[index] : 0)
            for side in [-1.0, 1.0] {
                var leaf = Path()
                leaf.move(to: CGPoint(x: 32, y: anchorY))
                leaf.addCurve(to: CGPoint(x: 32 + side * 13.4, y: anchorY - 14.6),
                              control1: CGPoint(x: 32 + side * 3.2, y: anchorY - 2.6),
                              control2: CGPoint(x: 32 + side * 9.2, y: anchorY - 7.4))
                leaf.addCurve(to: CGPoint(x: 32, y: anchorY),
                              control1: CGPoint(x: 32 + side * 6.2, y: anchorY - 13.6),
                              control2: CGPoint(x: 32 + side * 1.2, y: anchorY - 7.4))
                leaf.closeSubpath()
                let transform = CGAffineTransform(translationX: 32, y: anchorY)
                    .scaledBy(x: scale, y: scale)
                    .translatedBy(x: -32, y: -anchorY)
                let scaledLeaf = leaf.applying(transform)
                context.fill(scaledLeaf, with: .color(.scarecrowAccent))
                context.stroke(scaledLeaf, with: .color(.scarecrowAccent),
                               style: StrokeStyle(lineWidth: 3, lineCap: .round, lineJoin: .round))
            }
        }
        let tipScale = CGFloat(scales.count > 3 ? scales[3] : 0)
        var tip = Path()
        tip.move(to: CGPoint(x: 32, y: 20))
        tip.addCurve(to: CGPoint(x: 32, y: 7), control1: CGPoint(x: 28.4, y: 17),
                     control2: CGPoint(x: 28.4, y: 11))
        tip.addCurve(to: CGPoint(x: 32, y: 20), control1: CGPoint(x: 35.6, y: 11),
                     control2: CGPoint(x: 35.6, y: 17)); tip.closeSubpath()
        let transform = CGAffineTransform(translationX: 32, y: 20)
            .scaledBy(x: tipScale, y: tipScale)
            .translatedBy(x: -32, y: -20)
        context.fill(tip.applying(transform), with: .color(.scarecrowAccent))
        context.stroke(tip.applying(transform), with: .color(.scarecrowAccent),
                       style: StrokeStyle(lineWidth: 3, lineCap: .round, lineJoin: .round))
    }

    private func drawSearch(x: Double, y: Double, lensOpacity: Double, highlightOpacity: Double,
                            in context: inout GraphicsContext) {
        var furrows = Path()
        for row in [17.0, 32.0, 47.0] {
            furrows.move(to: CGPoint(x: 12, y: row)); furrows.addLine(to: CGPoint(x: 52, y: row))
        }
        context.stroke(furrows, with: .color(.scarecrowAccent.opacity(0.5)),
                       style: StrokeStyle(lineWidth: 3.4, lineCap: .round))
        let hit = Path { path in
            path.move(to: CGPoint(x: x - 6, y: y)); path.addLine(to: CGPoint(x: x + 6, y: y))
        }
        context.stroke(hit, with: .color(.scarecrowAccentStrong.opacity(highlightOpacity * 0.95)),
                       style: StrokeStyle(lineWidth: 5.6, lineCap: .round))
        let lens = Path(ellipseIn: CGRect(x: x - 9, y: y - 9, width: 18, height: 18))
        context.stroke(lens, with: .color(.scarecrowAccent.opacity(lensOpacity)),
                       style: StrokeStyle(lineWidth: 3.4, lineCap: .round, lineJoin: .round))
        var handle = Path(); handle.move(to: CGPoint(x: x + 6.6, y: y + 6.6))
        handle.addLine(to: CGPoint(x: x + 13.4, y: y + 13.4))
        context.stroke(handle, with: .color(.scarecrowAccent.opacity(lensOpacity)),
                       style: StrokeStyle(lineWidth: 4.8, lineCap: .round))
    }

    private func drawSave(recordOffsetY: Double, recordOpacity: Double, settleTicksOpacity: Double,
                          in context: inout GraphicsContext) {
        var record = Path(roundedRect: CGRect(x: 24, y: recordOffsetY, width: 16, height: 22), cornerRadius: 3)
        record.move(to: CGPoint(x: 29, y: recordOffsetY + 8)); record.addLine(to: CGPoint(x: 35, y: recordOffsetY + 8))
        var openingMask = Path()
        openingMask.move(to: CGPoint(x: 8, y: 35)); openingMask.addLine(to: CGPoint(x: 22, y: 35))
        openingMask.addLine(to: CGPoint(x: 26, y: 41)); openingMask.addLine(to: CGPoint(x: 38, y: 41))
        openingMask.addLine(to: CGPoint(x: 42, y: 35)); openingMask.addLine(to: CGPoint(x: 56, y: 35))
        openingMask.addLine(to: CGPoint(x: 56, y: 62)); openingMask.addLine(to: CGPoint(x: 8, y: 62))
        openingMask.closeSubpath()
        var recordClip = Path(CGRect(x: 0, y: 0, width: 64, height: 64))
        recordClip.addPath(openingMask)
        var recordContext = context
        recordContext.clip(to: recordClip, style: FillStyle(eoFill: true))
        recordContext.stroke(record, with: .color(.scarecrowAccent.opacity(recordOpacity)),
                             style: StrokeStyle(lineWidth: 3.4, lineCap: .round, lineJoin: .round))
        if settleTicksOpacity > 0 {
            var ticks = Path()
            ticks.move(to: CGPoint(x: 22, y: 28)); ticks.addLine(to: CGPoint(x: 20, y: 25))
            ticks.move(to: CGPoint(x: 42, y: 28)); ticks.addLine(to: CGPoint(x: 44, y: 25))
            context.stroke(ticks, with: .color(.scarecrowAccentStrong.opacity(settleTicksOpacity)),
                           style: StrokeStyle(lineWidth: 2, lineCap: .round))
        }
        var tray = Path()
        tray.move(to: CGPoint(x: 9, y: 32)); tray.addLine(to: CGPoint(x: 13, y: 51))
        tray.addQuadCurve(to: CGPoint(x: 18, y: 54), control: CGPoint(x: 14, y: 54))
        tray.addLine(to: CGPoint(x: 46, y: 54)); tray.addQuadCurve(to: CGPoint(x: 51, y: 51), control: CGPoint(x: 50, y: 54))
        tray.addLine(to: CGPoint(x: 55, y: 32))
        context.stroke(tray, with: .color(.scarecrowAccent),
                       style: StrokeStyle(lineWidth: 3.4, lineCap: .round, lineJoin: .round))
        openingMask = Path()
        openingMask.move(to: CGPoint(x: 8, y: 35)); openingMask.addLine(to: CGPoint(x: 22, y: 35))
        openingMask.addLine(to: CGPoint(x: 26, y: 41)); openingMask.addLine(to: CGPoint(x: 38, y: 41))
        openingMask.addLine(to: CGPoint(x: 42, y: 35)); openingMask.addLine(to: CGPoint(x: 56, y: 35))
        context.stroke(openingMask, with: .color(.scarecrowAccent),
                       style: StrokeStyle(lineWidth: 3.4, lineCap: .round, lineJoin: .round))
    }

    private func drawKernels(_ kernels: [ScarecrowMotif.Kernel], in context: inout GraphicsContext) {
        for kernel in kernels where kernel.opacity > 0 {
            let x = kernel.x, y = kernel.y
            let transform = CGAffineTransform(translationX: x, y: y)
                .scaledBy(x: kernel.scale, y: kernel.scale)
                .translatedBy(x: -x, y: -y)
            var grain = Path()
            grain.move(to: CGPoint(x: x - 3.6, y: y))
            grain.addCurve(to: CGPoint(x: x + 3.6, y: y), control1: CGPoint(x: x - 2, y: y - 2.2),
                           control2: CGPoint(x: x + 2, y: y - 2.2))
            grain.addCurve(to: CGPoint(x: x - 3.6, y: y), control1: CGPoint(x: x + 2, y: y + 2.2),
                           control2: CGPoint(x: x - 2, y: y + 2.2)); grain.closeSubpath()
            let transformed = grain.applying(transform)
            context.fill(transformed, with: .color(.scarecrowAccent.opacity(kernel.opacity)))
            context.stroke(transformed, with: .color(.scarecrowAccent.opacity(kernel.opacity)),
                           style: StrokeStyle(lineWidth: 0.8, lineCap: .round, lineJoin: .round))
        }
    }

    private func drawVerification(progress: Double, scale: Double, in context: inout GraphicsContext) {
        var record = Path(roundedRect: CGRect(x: 14, y: 6, width: 36, height: 52), cornerRadius: 5)
        record.move(to: CGPoint(x: 22, y: 18)); record.addLine(to: CGPoint(x: 42, y: 18))
        record.move(to: CGPoint(x: 22, y: 27)); record.addLine(to: CGPoint(x: 35, y: 27))
        context.stroke(record, with: .color(.scarecrowAccent.opacity(0.5)),
                       style: StrokeStyle(lineWidth: 3.4, lineCap: .round, lineJoin: .round))
        var check = Path(); check.move(to: CGPoint(x: 20, y: 41)); check.addLine(to: CGPoint(x: 29, y: 50))
        check.addLine(to: CGPoint(x: 45, y: 31))
        let transform = CGAffineTransform(translationX: 32, y: 41)
            .scaledBy(x: scale, y: scale)
            .translatedBy(x: -32, y: -41)
        context.stroke(check.trimmedPath(from: 0, to: progress).applying(transform),
                       with: .color(.scarecrowAccent),
                       style: StrokeStyle(lineWidth: 5.4, lineCap: .round, lineJoin: .round))
    }
}

extension ScarecrowMacContentView {
    static func destinationSidebarMotif(for destination: ScarecrowDesign.Destination) -> ScarecrowMotif? {
        switch destination {
        case .capture: .captureHat
        case .recordings: .recordingsHat
        case .settings: nil
        }
    }

    static func destinationSidebarMotifTint(isSelected: Bool) -> Color {
        isSelected ? .scarecrowAccentInk : .scarecrowTextSecondary
    }

    @ViewBuilder
    func destinationSidebarIcon(for destination: ScarecrowDesign.Destination) -> some View {
        if let motif = Self.destinationSidebarMotif(for: destination) {
            ScarecrowMotifView(
                motif: motif, size: 20, isDecorative: true,
                stillAssetTint: Self.destinationSidebarMotifTint(isSelected: selection == destination))
        } else {
            Image(systemName: destination.symbolName)
        }
    }
}
