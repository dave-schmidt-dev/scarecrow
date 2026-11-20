import AppKit
import SwiftUI
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

private typealias Step = ScarecrowProcessingStep.Step
private typealias StepState = ScarecrowProcessingStep.State

/// Never replies: each test owns every inbound frame.
@MainActor
private final class ProcessStepsBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    private var sequence = 0
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {}

    /// One runtime event, framed as the bridge sends it and decoded by the client's parser.
    func emit(_ name: String, state: String, _ payload: [String: Any]) throws {
        sequence += 1
        let data = try StepWire.frame(name, state: state, payload, sequence: sequence)
        onEvent?(try XCTUnwrap(ScarecrowBridgeFrameParser.parse(data), "\(name) must decode as an event"))
    }

    func step(_ step: Step, _ state: StepState, elapsed: Double = 0, detail: String = "",
              error: String? = nil) throws {
        try emit("processing_step", state: "processing",
                 StepWire.payload(step, state.rawValue, elapsed: elapsed, detail: detail,
                                  error: error.map { $0 as Any } ?? NSNull()))
    }
}

/// Synthetic `processing_step` frames in the shape `scarecrow/processing_steps.py` documents.
private enum StepWire {
    static func frame(_ name: String, state: String, _ payload: [String: Any], sequence: Int = 1) throws -> Data {
        try JSONSerialization.data(withJSONObject: [
            "protocol": ScarecrowBridgeFrameParser.protocolName, "version": ScarecrowBridgeFrameParser.version,
            "type": "event", "sequence": sequence, "event": name, "state": state,
            "timestamp": 1_791_000_000.0 + Double(sequence), "payload": payload] as [String: Any])
    }

    static func payload(_ step: Step, _ state: String, elapsed: Any = 0.0, detail: String = "",
                        error: Any = NSNull()) -> [String: Any] {
        ["step": step.rawValue, "state": state, "index": index(step), "total": 7,
         "detail": detail, "elapsed_s": elapsed, "error": error]
    }

    static func index(_ step: Step) -> Int { (Step.allCases.firstIndex(of: step) ?? 0) + 1 }

    static func model(_ step: Step, _ state: StepState, elapsed: Double = 0, detail: String = "",
                      error: String? = nil) -> ScarecrowProcessingStep {
        .init(step: step, state: state, index: index(step), total: 7, detail: detail, elapsed: elapsed, error: error)
    }

    /// The dark BrandMark's straw fill (`scarecrow-mark-dark.svg`); nothing else in the list draws it.
    static let strawInk: StepPixels.Ink = (0xd2 / 255.0, 0xb4 / 255.0, 0x8c / 255.0)
}

@MainActor
final class ScarecrowProcessStepsTests: XCTestCase {
    // MARK: Decode

    func testDecodeReadsTheDocumentedPayloadAndDropsAnythingElse() throws {
        let failed = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(StepWire.frame(
            "processing_step", state: "processing",
            StepWire.payload(.generate, "failed", elapsed: 42.5, error: "RuntimeError during generate"))))
        XCTAssertEqual(failed.name, "processing_step")
        XCTAssertEqual(failed.state, .processing)
        XCTAssertEqual(failed.processingStep, StepWire.model(.generate, .failed, elapsed: 42.5,
                                                              error: "RuntimeError during generate"))
        let skipped = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(StepWire.frame(
            "processing_step", state: "processing",
            StepWire.payload(.speakerReview, "skipped", elapsed: 0, detail: "not needed"))))
        XCTAssertEqual(skipped.processingStep, StepWire.model(.speakerReview, .skipped, detail: "not needed"))
        XCTAssertNil(skipped.processingStep?.error)

        for step in Step.allCases {
            for state in StepState.allCases {
                XCTAssertEqual(ScarecrowProcessingStep.decode(StepWire.payload(step, state.rawValue))?.state, state)
            }
        }

        var missingDetail = StepWire.payload(.compress, "running")
        missingDetail.removeValue(forKey: "detail")
        let malformed: [[String: Any]] = [
            StepWire.payload(.compress, "paused"),
            StepWire.payload(.compress, "running").merging(["step": "transcode"]) { $1 },
            StepWire.payload(.compress, "running").merging(["index": 0]) { $1 },
            StepWire.payload(.compress, "running").merging(["index": 8]) { $1 },
            StepWire.payload(.compress, "running", elapsed: true),
            StepWire.payload(.compress, "running", elapsed: -1.0),
            StepWire.payload(.compress, "failed", error: 7),
            missingDetail,
        ]
        for payload in malformed {
            // A bad progress frame is dropped, never thrown: a throw tears down the bridge.
            let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(
                StepWire.frame("processing_step", state: "processing", payload)))
            XCTAssertEqual(event.name, "processing_step")
            XCTAssertNil(event.processingStep, "\(payload)")
        }
        let status = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(
            StepWire.frame("status", state: "processing", StepWire.payload(.generate, "running"))))
        XCTAssertNil(status.processingStep, "Only processing_step events carry a step")
    }

    // MARK: View model

    func testStepsKeepRunOrderWithOneRowPerStep() throws {
        let (bridge, model) = makeModel()
        try bridge.emit("state", state: "processing", ["session_id": "/synthetic/recordings/run"])
        for step in Step.allCases.reversed() { try bridge.step(step, .pending) }
        XCTAssertEqual(model.processingSteps.map(\.step), Step.allCases)

        try bridge.step(.diarize, .running)
        try bridge.step(.diarize, .running, elapsed: 5.0)
        try bridge.step(.admission, .done, elapsed: 0.4)
        try bridge.step(.diarize, .done, elapsed: 9.2)
        XCTAssertEqual(model.processingSteps.map(\.step), Step.allCases)
        XCTAssertEqual(model.processingSteps.map(\.state),
                       [.done, .done, .pending, .pending, .pending, .pending, .pending])
        XCTAssertEqual(model.processingSteps[1].elapsed, 9.2)
    }

    func testDecisionsAndTheRunsEndKeepTheSteps() throws {
        let (bridge, model) = makeModel()
        try runUpToSpeakerDecision(bridge)
        try bridge.emit("decision_request", state: "processing", [
            "request_id": "synthetic-request", "kind": "speaker", "prompt": "Name this speaker",
            "options": ["Speaker 1"], "context": [String: Any]()])
        XCTAssertNotNil(model.pendingDecision)
        XCTAssertEqual(model.processingSteps.count, 7)
        XCTAssertEqual(model.processingSteps[2].state, .waiting)

        try bridge.step(.speakerReview, .done, elapsed: 30.0)
        try bridge.step(.generate, .failed, elapsed: 12.0, error: "RuntimeError during generate")
        for step in [Step.review, .publish] { try bridge.step(step, .skipped) }
        let finished = model.processingSteps
        try bridge.emit("pipeline_finished", state: "processing", [
            "success": false, "error": "RuntimeError", "summary_skipped": false,
            "processing_skipped": false, "discarded": false])
        try bridge.emit("state", state: "stopped", ["session_id": ""])
        XCTAssertEqual(model.runtimeState, .stopped)
        XCTAssertEqual(model.processingSteps, finished, "The outcome stays readable after the run")
        XCTAssertEqual(finished.map(\.state), [.done, .done, .done, .failed, .skipped, .skipped, .done])
    }

    func testOnlyTheNextRecordingStartClearsTheSteps() throws {
        let (bridge, model) = makeModel()
        try runUpToSpeakerDecision(bridge)
        try bridge.emit("state", state: "stopped", ["session_id": ""])
        try bridge.emit("state", state: "idle", ["session_id": ""])
        XCTAssertEqual(model.processingSteps.count, 7, "A terminal or idle snapshot is not a Start")

        try bridge.emit("state", state: "recording", ["session_id": "/synthetic/recordings/next"])
        XCTAssertEqual(model.processingSteps, [])
    }

    // MARK: Rendering

    func testFailedStepRendersItsPlainError() async throws {
        var steps = Step.allCases.map { StepWire.model($0, .skipped, detail: "stop requested") }
        steps[0] = StepWire.model(.admission, .done, elapsed: 0.4)
        steps[6] = StepWire.model(.compress, .done, elapsed: 3.0)
        steps[1] = StepWire.model(.diarize, .failed, elapsed: 12.6, error: "RuntimeError during diarize")
        let host = mount(ScarecrowProcessStepsView(steps: steps, reduceMotion: false))
        await drain(host)

        let labels = await stepLabels(host, expecting: 7)
        XCTAssertEqual(labels["scarecrow.processing.step.diarize"],
                       "Find speakers, step 2 of 7, failed, 12 s, This step didn’t finish, RuntimeError")
        XCTAssertEqual(labels["scarecrow.processing.step.publish"], "Save recording, step 6 of 7, skipped, Stop requested")
        XCTAssertEqual(labels.keys.filter { $0.hasPrefix("scarecrow.processing.step.") }.count, 7)
        // The error line is drawn in the error colour, wider than the row's symbol.
        let failed = try StepPixels(host)
        try failed.retain(as: "run-failed")
        let error = try XCTUnwrap(failed.bounds(of: StepPixels.ink(.scarecrowError)),
                                  "The failed step must draw its error")
        XCTAssertGreaterThan(error.width, ScarecrowProcessStepRow.indicatorSize * 4)

        steps[1] = StepWire.model(.diarize, .done, elapsed: 12.6)
        let clean = mount(ScarecrowProcessStepsView(steps: steps, reduceMotion: false))
        await drain(clean)
        XCTAssertNil(try StepPixels(clean).bounds(of: StepPixels.ink(.scarecrowError)),
                     "Without a failure nothing draws in the error colour")
    }

    func testScarecrowMarkAppearsOnlyBesideTheRunningStep() async throws {
        for reduceMotion in [false, true] {
            for state in StepState.allCases {
                let host = mount(ScarecrowProcessStepsView(
                    steps: [StepWire.model(.diarize, state, elapsed: 8.0)], reduceMotion: reduceMotion))
                await drain(host)
                let pixels = try StepPixels(host)
                try pixels.retain(as: "\(state.rawValue)-\(reduceMotion ? "still" : "motion")")
                let mark = pixels.bounds(of: StepWire.strawInk)
                XCTAssertEqual(mark != nil, state == .running, "\(state) reduceMotion=\(reduceMotion)")
                XCTAssertEqual(ScarecrowProcessStepRow.mark(for: state, reduceMotion: reduceMotion) != nil,
                               state == .running)
            }
        }

        XCTAssertEqual(ScarecrowMotif.forProcessingStep(.diarize), .waitSearch)
        let running = mount(ScarecrowProcessStepsView(
            steps: [StepWire.model(.diarize, .running, elapsed: 15.0)], reduceMotion: true))
        await drain(running)
        let activePixels = try StepPixels(running)
        XCTAssertNotNil(activePixels.bounds(of: StepPixels.ink(.scarecrowAccent)),
                        "The running diarize step mounts its search motif")
        let mark = try XCTUnwrap(activePixels.bounds(of: StepWire.strawInk))
        XCTAssertLessThanOrEqual(mark.height, ScarecrowProcessMark.size + 6, "Exactly one scarecrow is drawn")

        let done = mount(ScarecrowProcessStepsView(
            steps: [StepWire.model(.diarize, .done, elapsed: 15.0)], reduceMotion: true))
        await drain(done)
        let donePixels = try StepPixels(done)
        XCTAssertNil(donePixels.bounds(of: StepPixels.ink(.scarecrowAccent)),
                     "The terminal done row has no running motif")
    }

    func testReduceMotionKeepsTheRunningStepAndMarkStill() async throws {
        // The generic state helper remains available for steps without an approved motif.
        XCTAssertEqual(ScarecrowProcessStepRow.indicator(for: .running, reduceMotion: false), .spinner)
        XCTAssertEqual(ScarecrowProcessStepRow.mark(for: .running, reduceMotion: false), .sway)
        XCTAssertEqual(ScarecrowProcessStepRow.indicator(for: .waiting, reduceMotion: false),
                       .symbol("hand.raised.fill", pulses: true))
        // With Reduce Motion: fallback spinners and pulses stop, and the scarecrow is still.
        for state in StepState.allCases {
            let indicator = ScarecrowProcessStepRow.indicator(for: state, reduceMotion: true)
            XCTAssertNotEqual(indicator, .spinner, "\(state)")
            if case .symbol(_, let pulses) = indicator { XCTAssertFalse(pulses, "\(state)") }
        }
        XCTAssertEqual(ScarecrowProcessStepRow.mark(for: .running, reduceMotion: true), .still)

        let running = [StepWire.model(.diarize, .running, elapsed: 8.0)]
        let movingDrawn = try await accentAppears { ScarecrowProcessStepsView(steps: running, reduceMotion: false) }
        XCTAssertTrue(movingDrawn, "The running step shows its approved motif")
        let still = mount(ScarecrowProcessStepsView(steps: running, reduceMotion: true))
        await drain(still)
        let pixels = try StepPixels(still)
        XCTAssertNotNil(pixels.bounds(of: StepPixels.ink(.scarecrowAccent)), "The still running motif is drawn")
        XCTAssertNotNil(pixels.bounds(of: StepWire.strawInk), "The scarecrow stays, as a still frame")
    }

    // MARK: Helpers

    private func makeModel() -> (bridge: ProcessStepsBridge, model: ScarecrowLocalRecorderViewModel) {
        let bridge = ProcessStepsBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        addTeardownBlock { @MainActor in model.disconnect() }
        return (bridge, model)
    }

    /// Recording, Stop, every step announced, then the speaker review waiting on the owner.
    private func runUpToSpeakerDecision(_ bridge: ProcessStepsBridge) throws {
        try bridge.emit("state", state: "recording", ["session_id": "/synthetic/recordings/run"])
        try bridge.emit("state", state: "processing", ["session_id": "/synthetic/recordings/run"])
        for step in Step.allCases { try bridge.step(step, .pending) }
        try bridge.step(.admission, .done, elapsed: 0.4)
        try bridge.step(.compress, .done, elapsed: 3.0)
        try bridge.step(.diarize, .done, elapsed: 9.2)
        try bridge.step(.speakerReview, .running)
        try bridge.step(.speakerReview, .waiting, elapsed: 0.2)
    }

    /// A fixed, top-anchored frame: an offscreen window has no display link, so a host that
    /// re-sized itself after the first layout would leave the swaying mark's layer behind.
    private func mount(_ view: ScarecrowProcessStepsView) -> NSView {
        let root = view.padding(ScarecrowDesign.Spacing.m)
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            .background(Color.scarecrowSurface)
        let host = NSHostingView(rootView: AnyView(root))
        host.sizingOptions = []
        host.frame = NSRect(x: 0, y: 0, width: 520, height: 260)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        addTeardownBlock { @MainActor in
            window.contentView = nil
            window.close()
        }
        return host
    }

    /// The moving motif follows the wall clock and fades out between cycles, so one frame can
    /// land in the fade. Mount fresh frames until one draws it, within one cycle and a margin.
    private func accentAppears(_ view: () -> ScarecrowProcessStepsView) async throws -> Bool {
        let deadline = Date().addingTimeInterval((ScarecrowMotif.waitSearch.cycleMilliseconds ?? 4_800) / 1_000 + 1.5)
        repeat {
            let host = mount(view())
            await drain(host)
            if try StepPixels(host).bounds(of: StepPixels.ink(.scarecrowAccent)) != nil { return true }
            try? await Task.sleep(for: .milliseconds(300))
        } while Date() < deadline
        return false
    }

    /// SwiftUI needs AppKit run-loop turns, not just Task yields, to build and draw.
    private func drain(_ host: NSView) async {
        let deadline = Date().addingTimeInterval(0.25)
        repeat {
            settle(host)
            try? await Task.sleep(for: .milliseconds(5))
        } while Date() < deadline
        host.layoutSubtreeIfNeeded()
    }

    private func settle(_ host: NSView) {
        host.layoutSubtreeIfNeeded()
        host.window?.displayIfNeeded()
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
    }

    /// Accessibility labels by identifier, from the mounted tree.
    /// Step row labels once SwiftUI has built that many rows into the accessibility tree,
    /// which it does lazily; whatever is there at the deadline otherwise.
    private func stepLabels(_ host: NSView, expecting count: Int) async -> [String: String] {
        enableAccessibility()
        let deadline = Date().addingTimeInterval(30)
        var labels = accessibilityLabels(host)
        while labels.keys.filter({ $0.hasPrefix("scarecrow.processing.step.") }).count < count, Date() < deadline {
            settle(host)
            try? await Task.sleep(for: .milliseconds(20))
            labels = accessibilityLabels(host)
        }
        return labels
    }

    /// SwiftUI builds no accessibility tree in this process until an assistive client
    /// (VoiceOver, a window manager) sets `AXEnhancedUserInterface` on the app, so the
    /// labels must not depend on what else runs on the host. Make that same request
    /// in-process, and restore the prior value so later tests inherit nothing.
    private func enableAccessibility() {
        let attribute = "AXEnhancedUserInterface" as NSString
        let set = NSSelectorFromString("accessibilitySetValue:forAttribute:")
        let get = NSSelectorFromString("accessibilityAttributeValue:")
        let prior = NSApp.perform(get, with: attribute)?.takeUnretainedValue() ?? NSNumber(value: false)
        _ = NSApp.perform(set, with: NSNumber(value: true), with: attribute)
        addTeardownBlock { @MainActor in _ = NSApp.perform(set, with: prior, with: attribute) }
    }

    private func accessibilityLabels(_ host: NSView) -> [String: String] {
        var seen = Set<ObjectIdentifier>()
        var labels: [String: String] = [:]
        func value(_ object: NSObject, _ key: String) -> AnyObject? {
            let selector = NSSelectorFromString(key)
            guard object.responds(to: selector) else { return nil }
            return object.perform(selector)?.takeUnretainedValue()
        }
        func walk(_ object: NSObject, depth: Int) {
            guard depth < 24, seen.insert(ObjectIdentifier(object)).inserted else { return }
            if let id = value(object, "accessibilityIdentifier") as? String, !id.isEmpty {
                labels[id] = value(object, "accessibilityLabel") as? String ?? ""
            }
            if let view = object as? NSView { for child in view.subviews { walk(child, depth: depth + 1) } }
            for child in value(object, "accessibilityChildren") as? [NSObject] ?? [] { walk(child, depth: depth + 1) }
        }
        walk(host, depth: 0)
        return labels
    }
}

/// The mounted view drawn offscreen into sRGB bytes; points use a top-left origin.
@MainActor
private struct StepPixels {
    typealias Ink = (r: Double, g: Double, b: Double)
    let width: Int
    let height: Int
    let scale: CGFloat
    let bytes: [UInt8]
    let image: CGImage

    static func ink(_ color: Color) -> Ink {
        guard let value = NSColor(color).usingColorSpace(.sRGB) else { return (0, 0, 0) }
        return (Double(value.redComponent), Double(value.greenComponent), Double(value.blueComponent))
    }

    init(_ host: NSView) throws {
        host.layoutSubtreeIfNeeded()
        let rep = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.effectiveAppearance.performAsCurrentDrawingAppearance { host.cacheDisplay(in: host.bounds, to: rep) }
        let image = try XCTUnwrap(rep.cgImage)
        let space = try XCTUnwrap(CGColorSpace(name: CGColorSpace.sRGB))
        var buffer = [UInt8](repeating: 0, count: image.width * image.height * 4)
        let drawn = buffer.withUnsafeMutableBytes { raw -> Bool in
            guard let context = CGContext(data: raw.baseAddress, width: image.width, height: image.height,
                                          bitsPerComponent: 8, bytesPerRow: image.width * 4, space: space,
                                          bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { return false }
            context.draw(image, in: CGRect(x: 0, y: 0, width: image.width, height: image.height))
            return true
        }
        XCTAssertTrue(drawn)
        self.image = image
        width = image.width
        height = image.height
        scale = CGFloat(image.width) / host.bounds.width
        bytes = buffer
    }

    /// Bounds, in points, of opaque pixels within `tolerance` of `ink`; nil below four pixels.
    func bounds(of ink: Ink, tolerance: Double = 0.08) -> CGRect? {
        let target = [ink.r, ink.g, ink.b].map { $0 * 255 }
        let limit = tolerance * 255
        var minX = width, minY = height, maxX = -1, maxY = -1, count = 0
        for y in 0..<height {
            for x in 0..<width {
                let offset = (y * width + x) * 4
                guard bytes[offset + 3] > 242,
                      abs(Double(bytes[offset]) - target[0]) <= limit,
                      abs(Double(bytes[offset + 1]) - target[1]) <= limit,
                      abs(Double(bytes[offset + 2]) - target[2]) <= limit else { continue }
                count += 1
                minX = min(minX, x); minY = min(minY, y); maxX = max(maxX, x); maxY = max(maxY, y)
            }
        }
        guard count >= 4 else { return nil }
        return CGRect(x: CGFloat(minX) / scale, y: CGFloat(minY) / scale,
                      width: CGFloat(maxX - minX + 1) / scale, height: CGFloat(maxY - minY + 1) / scale)
    }

    /// Writes the offscreen render for review only when the run names an absolute directory.
    func retain(as name: String) throws {
        guard let path = ProcessInfo.processInfo.environment["SCARECROW_PROCESS_STEPS_RENDER_DIR"],
              (path as NSString).isAbsolutePath else { return }
        let png = try XCTUnwrap(NSBitmapImageRep(cgImage: image).representation(using: .png, properties: [:]))
        try png.write(to: URL(fileURLWithPath: path).appendingPathComponent("process-steps-\(name).png"),
                      options: .atomic)
    }
}
