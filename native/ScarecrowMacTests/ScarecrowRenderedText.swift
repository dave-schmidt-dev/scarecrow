import AppKit
import Vision
import XCTest

/// Reads text from an owned NSHostingView's offscreen render, even with the console locked.
/// Never captures the screen or traverses another application's accessibility tree.
@MainActor
enum ScarecrowRenderedText {
    static func read(_ host: NSView) throws -> String {
        host.layoutSubtreeIfNeeded()
        let rep = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.effectiveAppearance.performAsCurrentDrawingAppearance {
            host.cacheDisplay(in: host.bounds, to: rep)
        }
        let image = try XCTUnwrap(rep.cgImage)
        let request = VNRecognizeTextRequest()
        request.recognitionLevel = .accurate
        request.recognitionLanguages = ["en-US"]
        request.usesLanguageCorrection = false
        try VNImageRequestHandler(cgImage: image).perform([request])
        // Joining wrapped lines lets a sentence remain an assertion at any fixture width.
        return (request.results ?? []).compactMap { $0.topCandidates(1).first?.string }
            .joined(separator: " ")
    }
}
