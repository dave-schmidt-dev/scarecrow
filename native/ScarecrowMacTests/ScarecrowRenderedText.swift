import AppKit
import Vision
import XCTest

/// Reads text from an owned NSHostingView's offscreen render, even with the console locked.
/// Never captures the screen or traverses another application's accessibility tree.
@MainActor
enum ScarecrowRenderedText {
    static func read(
        _ host: NSView,
        customWords: [String] = [],
        usesLanguageCorrection: Bool = false,
        renderScale: CGFloat = 1
    ) throws -> String {
        host.layoutSubtreeIfNeeded()
        let rep: NSBitmapImageRep
        if renderScale == 1 {
            rep = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        } else {
            let scale = max(1, renderScale)
            let size = host.bounds.size
            rep = try XCTUnwrap(NSBitmapImageRep(
                bitmapDataPlanes: nil,
                pixelsWide: Int(ceil(size.width * scale)),
                pixelsHigh: Int(ceil(size.height * scale)),
                bitsPerSample: 8,
                samplesPerPixel: 4,
                hasAlpha: true,
                isPlanar: false,
                colorSpaceName: .deviceRGB,
                bytesPerRow: 0,
                bitsPerPixel: 0))
            rep.size = size
        }
        host.effectiveAppearance.performAsCurrentDrawingAppearance {
            host.cacheDisplay(in: host.bounds, to: rep)
        }
        let image = try XCTUnwrap(rep.cgImage)
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.recognitionLanguages = ["en-US"]
        request.usesLanguageCorrection = usesLanguageCorrection
        request.customWords = customWords
        try VNImageRequestHandler(cgImage: image).perform([request])
        // Joining wrapped lines lets a sentence remain an assertion at any fixture width.
        return (request.results ?? []).compactMap { $0.topCandidates(1).first?.string }
            .joined(separator: " ")
    }
}
