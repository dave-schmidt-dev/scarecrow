import AppKit
import SwiftUI
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

@MainActor
private final class TextSizeBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {
        XCTAssertFalse(["start", "stop", "recover", "resume"].contains(command))
    }
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {
        XCTFail("Font rendering must not request a decision")
    }
}

/// Render real font modifiers and native views without ordering any window.
@MainActor
final class ScarecrowTextSizeRenderTests: XCTestCase {
    private func fitting<V: View>(_ view: V) -> CGSize {
        let host = NSHostingView(rootView: view.fixedSize())
        host.frame = NSRect(x: 0, y: 0, width: 720, height: 200)
        host.layoutSubtreeIfNeeded()
        return host.fittingSize
    }

    private func settle(_ host: NSView) {
        host.layoutSubtreeIfNeeded()
        host.window?.displayIfNeeded()
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
    }

    private func descendants(_ view: NSView) -> [NSView] {
        [view] + view.subviews.flatMap { descendants($0) }
    }

    func testSharedTokensDirectSemanticFontsAndControlsActuallyGrow() {
        // These are glyph measurements, not enum values or outer fixed frames.
        for font in [ScarecrowFont.body, .caption, .section, .eyebrow,
                     .system(.title2, weight: .bold), .caption2.monospacedDigit()] {
            let sizes = ScarecrowMacTextSize.allCases.map { choice in
                fitting(Text("Synthetic recording text 123")
                    .scarecrowFont(font)
                    .environment(\.scarecrowTextScale, choice.scaleFactor))
            }
            for index in 1..<sizes.count {
                XCTAssertGreaterThan(sizes[index].width, sizes[index - 1].width)
                XCTAssertGreaterThan(sizes[index].height, sizes[index - 1].height)
            }
        }
        let controls = ScarecrowMacTextSize.allCases.map { choice in
            fitting(Button("Synthetic action") {}
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .environment(\.scarecrowTextScale, choice.scaleFactor))
        }
        XCTAssertGreaterThan(controls[1].width, controls[0].width)
        XCTAssertGreaterThan(controls[2].width, controls[1].width)
    }

    func testActualNoticeUpdatesFontAndWrapsWithoutClipping() async throws {
        let text = "Synthetic microphone guidance remains readable while reviewing a narrow recording window."
        let host = NSHostingView(rootView: ScarecrowCaptureNoticeText(
            text: text, identifier: "synthetic.font.notice")
            .environment(\.scarecrowTextScale, ScarecrowMacTextSize.standard.scaleFactor))
        host.frame = NSRect(x: 0, y: 0, width: 280, height: 240)
        settle(host)
        let field = try XCTUnwrap(descendants(host).compactMap { $0 as? NSTextField }.first)
        var points: [CGFloat] = []
        for choice in ScarecrowMacTextSize.allCases {
            host.rootView = ScarecrowCaptureNoticeText(text: text, identifier: "synthetic.font.notice")
                .environment(\.scarecrowTextScale, choice.scaleFactor)
            await Task.yield()
            settle(host)
            XCTAssertTrue(descendants(host).contains { $0 === field }, "Update the existing native notice")
            let font = try XCTUnwrap(field.font)
            points.append(font.pointSize)
            XCTAssertEqual(field.stringValue, text)
            let rendered = field.convert(try XCTUnwrap(field.cell).drawingRect(forBounds: field.bounds), to: host)
            XCTAssertGreaterThanOrEqual(rendered.minX, host.bounds.minX, choice.title)
            XCTAssertLessThanOrEqual(rendered.maxX, host.bounds.maxX, choice.title)
            XCTAssertLessThanOrEqual(field.bounds.width, 280, choice.title)
            let required = (text as NSString).boundingRect(
                with: NSSize(width: field.bounds.width, height: .greatestFiniteMagnitude),
                options: [.usesLineFragmentOrigin, .usesFontLeading], attributes: [.font: font])
            XCTAssertGreaterThanOrEqual(field.bounds.height, ceil(required.height))
        }
        XCTAssertGreaterThan(points[1], points[0])
        XCTAssertGreaterThan(points[2], points[1])
    }

    func testPersistedChoiceReachesActualRootAndSurvivesRemount() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let suite = "ScarecrowTextSize.\(UUID().uuidString)"
        let preferences = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { ScarecrowTestSuite.remove(preferences, suite: suite) }
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(suite)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        preferences.set(ScarecrowMacTextSize.standard.rawValue, forKey: ScarecrowMacTextSize.userDefaultsKey)
        preferences.set(ScarecrowSettingsSection.models.rawValue,
                        forKey: ScarecrowSettingsSection.storageKey)
        var points: [CGFloat] = []
        for choice in ScarecrowMacTextSize.allCases {
            preferences.set(choice.rawValue, forKey: ScarecrowMacTextSize.userDefaultsKey)
            let bridge = TextSizeBridge()
            let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
            let nearby = ScarecrowMacNearbyViewModel(keychain: ScarecrowNearbyKeychain(
                service: suite, defaults: preferences, useVolatileStore: true), recordingsDirectory: directory)
            let root = ScarecrowMacContentView(model: model, recordingsDirectory: directory,
                componentClient: ScarecrowComponentClient { role, completion in
                    completion(.success(.init(role: role, state: .unknown, observedAt: Date(), source: "synthetic font test")))
                    return {}
                }, componentDraftStorage: preferences, nearbyModel: nearby, initialDestination: .settings)
            let host = NSHostingView(rootView: root.defaultAppStorage(preferences))
            host.frame = NSRect(x: 0, y: 0, width: 720, height: 1200)
            let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
            window.isReleasedWhenClosed = false
            window.contentView = host
            defer { window.close(); model.disconnect() }
            await ScarecrowHostingAccessibility.drain(host)
            let materializedPath = await ScarecrowHostingAccessibility.scrollUntilElement(
                "models.gguf.path", in: host, scrollViewIdentifier: "scarecrow.page.settings")
            XCTAssertNotNil(materializedPath, "The actual Settings scroll view must materialize the Models path field")
            settle(host)
            let field = try XCTUnwrap(descendants(host).compactMap { $0 as? NSTextField }.first {
                $0.accessibilityIdentifier() == "models.gguf.path"
            })
            points.append(try XCTUnwrap(field.font).pointSize)
            XCTAssertEqual(preferences.string(forKey: ScarecrowMacTextSize.userDefaultsKey), choice.rawValue)
            XCTAssertFalse(window.isVisible)
        }
        XCTAssertGreaterThan(points[1], points[0], "Actual root must apply the saved preference")
        XCTAssertGreaterThan(points[2], points[1])
    }

    func testRepresentativeCaptureRecordingsAndSettingsTextFitsAtNarrowWidths() throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent("ScarecrowFontLayout.\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        defer { model.disconnect() }
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: directory,
            initialRows: [ScarecrowRecordingDetailTests.row()])
        let client = ScarecrowRecordingDocumentClient(bridge: TextSizeBridge(), recordingsDirectory: directory)
        let settings = ScarecrowModelsViewModel(client: ScarecrowComponentClient { role, completion in
            completion(.success(.init(role: role, state: .unknown, observedAt: Date(), source: "synthetic font test")))
            return {}
        }, draftStorage: nil)
        defer { settings.cancelRefresh(); settings.cancelSelection() }

        for width in [CGFloat(380), 720] {
            for choice in ScarecrowMacTextSize.allCases {
                let views: [(String, AnyView)] = [
                    ("Capture audio", AnyView(ScarecrowCaptureAudioPopover(model: model))),
                    ("Models Settings", AnyView(ScarecrowMacContentView.modelsSettingsCard(model: settings))),
                    ("Recording library", AnyView(ScarecrowRecordingLibraryView(library: library, client: client, autoRefresh: false,
                        rename: { _ in }, editDetails: { _ in }, share: { _ in }, recover: { _ in }))),
                    ("Signal rail", AnyView(ScarecrowFieldSignalRail(state: .idle, detail: "Synthetic capture is ready")))
                ]
                for (name, view) in views {
                    let host = NSHostingView(rootView: view
                        .scarecrowFont(.body)
                        .environment(\.scarecrowTextScale, choice.scaleFactor))
                    host.frame = NSRect(x: 0, y: 0, width: width, height: 800)
                    host.layoutSubtreeIfNeeded()
                    XCTAssertLessThanOrEqual(host.fittingSize.width, width + 1, "\(name), \(choice.title), viewport \(width)")
                    XCTAssertGreaterThan(host.fittingSize.height, 0)
                    // These are the actual wide text producers. Their native glyph
                    // drawing regions must fit, and the complete text must wrap.
                    let fields = descendants(host).compactMap { $0 as? NSTextField }
                    let measured: [NSTextField]
                    if name == "Capture audio" {
                        measured = fields.filter { $0.identifier?.rawValue == "scarecrow.audio.input.status" }
                        XCTAssertEqual(measured.count, 1)
                        XCTAssertEqual(measured.first?.stringValue, "No active microphone")
                    } else if name == "Models Settings" {
                        let headings = fields.filter { $0.identifier?.rawValue.hasPrefix("models.role-heading.") == true }
                        XCTAssertEqual(headings.count, settings.rows.count)
                        XCTAssertFalse(headings.isEmpty)
                        let actions = fields.filter { $0.identifier?.rawValue.hasPrefix("component-action-") == true }
                        XCTAssertEqual(actions.count, settings.rows.count)
                        XCTAssertFalse(actions.isEmpty)
                        for row in settings.rows {
                            let action = try XCTUnwrap(actions.first {
                                $0.identifier?.rawValue == "component-action-\(row.role.rawValue)"
                            })
                            XCTAssertEqual(action.stringValue, row.state.action)
                        }
                        measured = headings + actions
                    } else { measured = [] }
                    for field in measured {
                        let cell = try XCTUnwrap(field.cell)
                        let font = try XCTUnwrap(field.font)
                        let drawing = cell.drawingRect(forBounds: field.bounds)
                        let rendered = field.convert(drawing, to: host)
                        let label = "\(name), \(choice.title), \(field.stringValue)"
                        XCTAssertGreaterThanOrEqual(rendered.minX, host.bounds.minX, label)
                        XCTAssertLessThanOrEqual(rendered.maxX, host.bounds.maxX, label)
                        let role: ScarecrowFont
                        if name == "Capture audio" { role = .caption }
                        else if field.identifier?.rawValue.hasPrefix("component-action-") == true { role = .body }
                        else { role = .section }
                        XCTAssertEqual(font.pointSize, role.pointSize(scale: choice.scaleFactor), accuracy: 0.01)
                        let required = (field.stringValue as NSString).boundingRect(
                            with: NSSize(width: drawing.width, height: .greatestFiniteMagnitude),
                            options: [.usesLineFragmentOrigin, .usesFontLeading], attributes: [.font: font])
                        XCTAssertGreaterThanOrEqual(drawing.height, ceil(required.height), label)
                    }
                }
            }
        }
    }
}
