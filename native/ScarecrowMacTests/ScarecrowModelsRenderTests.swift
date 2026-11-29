import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ModelsRenderSelection: ScarecrowGGUFSelectionServing {
    static func asset(_ name: String) -> ScarecrowGGUFAsset {
        .init(path: "/synthetic/\(name).gguf", sha256: String(repeating: "a", count: 64),
              sizeBytes: 128, architecture: "gemma4", name: name, quantization: nil, license: nil)
    }
    var selection = ScarecrowGGUFSelection(revision: 0, asset: asset("previous"), receipt: nil, invalidated: false)
    var inspections = 0
    var saves = 0
    var pending: (@MainActor (Result<ScarecrowGGUFAsset, Error>) -> Void)?
    func snapshot(completion: @escaping Completion) -> Cancel { completion(.success(selection)); return {} }
    func inspect(path: String, completion: @escaping @MainActor (Result<ScarecrowGGUFAsset, Error>) -> Void) -> Cancel {
        inspections += 1; pending = completion; return {}
    }
    func save(asset: ScarecrowGGUFAsset, expectedRevision: Int, completion: @escaping Completion) -> Cancel {
        guard expectedRevision == selection.revision else {
            completion(.failure(NSError(domain: "stale", code: 1))); return {}
        }
        saves += 1
        selection = .init(revision: selection.revision + 1, asset: asset, receipt: nil, invalidated: false)
        completion(.success(selection)); return {}
    }
    func qualifyAndSave(asset: ScarecrowGGUFAsset, expectedRevision: Int,
                        progress: @escaping @MainActor (String) -> Void,
                        completion: @escaping Completion) -> Cancel {
        guard expectedRevision == selection.revision else {
            completion(.failure(NSError(domain: "stale", code: 1)))
            return {}
        }
        saves += 1
        let receipt = ScarecrowGGUFLoadReceipt(ownerID: "synthetic-owner",
            assetSHA256: asset.sha256, runtime: "fixture", synthetic: true)
        selection = .init(revision: selection.revision + 1, asset: asset,
            receipt: receipt, invalidated: false)
        completion(.success(selection))
        return {}
    }
    var clearFailure = false
    var clears = 0
    func clear(expectedRevision: Int, completion: @escaping Completion) -> Cancel {
        guard expectedRevision == selection.revision, !clearFailure else {
            completion(.failure(NSError(domain: "clear", code: 1))); return {}
        }
        clears += 1
        selection = .init(revision: selection.revision + 1, asset: nil, receipt: nil, invalidated: false)
        completion(.success(selection)); return {}
    }
    func verify(selection: ScarecrowGGUFSelection, progress: @escaping @MainActor (String) -> Void,
                completion: @escaping Completion) -> Cancel {
        completion(.failure(NSError(domain: "owner", code: 1,
            userInfo: [NSLocalizedDescriptionKey: "Processing owner verification unavailable"]))); return {}
    }
}

@MainActor
final class ScarecrowModelsRenderTests: XCTestCase {
    private var windows: [NSWindow] = []
    override func tearDown() {
        for window in windows { window.contentView = nil; window.close() }
        windows.removeAll()
        super.tearDown()
    }
    private func descendants(_ view: NSView) -> [NSView] { [view] + view.subviews.flatMap(descendants) }
    private func model(service: ModelsRenderSelection? = nil,
                       state: ScarecrowComponentState = .unknown) -> ScarecrowModelsViewModel {
        let now = Date(timeIntervalSince1970: 1_000)
        let client = ScarecrowComponentClient { role, completion in
            let identity = ScarecrowComponentIdentity(modelID: "synthetic-\(role.rawValue)")
            let evidence = ScarecrowComponentEvidence(identity: identity, source: "fixture", observedAt: now)
            completion(.success(.init(role: role, state: state, observedAt: now, source: "fixture",
                asset: evidence, runtime: state == .loaded ? evidence : nil,
                dependency: state == .missingDependency ? "synthetic dependency" : nil)))
            return {}
        }
        return .init(client: client, selectionClient: service, clock: { now }, draftStorage: nil)
    }
    private func render(_ model: ScarecrowModelsViewModel, width: Int, name: String) throws -> NSHostingView<AnyView> {
        let host = NSHostingView(rootView: AnyView(
            ScarecrowMacContentView.modelsSettingsCard(model: model, scrollsReadiness: true)
                .frame(height: 592)))
        host.frame = NSRect(x: 0, y: 0, width: width, height: 592)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.appearance = NSAppearance(named: .darkAqua)
        window.contentView = host
        windows.append(window)
        host.layoutSubtreeIfNeeded()
        try export(host, name: name)
        return host
    }
    private func export(_ host: NSView, name: String) throws {
        host.layoutSubtreeIfNeeded()
        host.window?.displayIfNeeded()
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.effectiveAppearance.performAsCurrentDrawingAppearance {
            host.cacheDisplay(in: host.bounds, to: bitmap)
        }
        if let directory = ProcessInfo.processInfo.environment["SCARECROW_MODELS_RENDER_DIR"] {
            let data = try XCTUnwrap(bitmap.representation(using: .png, properties: [:]))
            try data.write(to: URL(fileURLWithPath: directory).appendingPathComponent("models.task12.2.clear.\(name).png"))
        }
    }
    private func button(_ id: String, in host: NSView) throws -> ScarecrowModelsAction.Button {
        try XCTUnwrap(descendants(host).compactMap { $0 as? ScarecrowModelsAction.Button }
            .first { $0.identifier?.rawValue == "models.gguf.\(id)" })
    }
    func testMountedPrimaryControlsContainedAndReadableAtNormalAndNarrowWidths() throws {
        for width in [380, 660] {
            let service = ModelsRenderSelection(); let model = model(service: service)
            model.ggufPath = ModelsRenderSelection.asset("candidate").path
            let host = try render(model, width: width, name: "controls.\(width)")
            let buttons = descendants(host).compactMap { $0 as? ScarecrowModelsAction.Button }
            XCTAssertEqual(Set(buttons.compactMap { $0.identifier?.rawValue }),
                Set(["refresh", "choose", "inspect", "save", "verify", "reload"].map { "models.gguf.\($0)" }))
            for button in buttons {
                let rect = host.convert(button.bounds, from: button)
                XCTAssertGreaterThanOrEqual(rect.minX, 0, button.title)
                XCTAssertLessThanOrEqual(rect.maxX, CGFloat(width), button.title)
                XCTAssertGreaterThan(rect.height, 20)
                let textWidth = (button.title as NSString).size(withAttributes: [.font: button.font!]).width
                XCTAssertGreaterThanOrEqual(rect.width, textWidth + 12, button.title)
                XCTAssertEqual(button.accessibilityLabel(), button.title)
                XCTAssertTrue(button.acceptsFirstResponder == button.isEnabled)
                XCTAssertGreaterThan(button.visibleRect.height, 20)
            }
            XCTAssertTrue(try button("inspect", in: host).isEnabled)
            XCTAssertFalse(try button("save", in: host).isEnabled)
            XCTAssertEqual(try button("refresh", in: host).emphasis, .prominent)
            for id in ["choose", "inspect", "save", "verify", "reload"] {
                XCTAssertEqual(try button(id, in: host).emphasis, .standard, id)
            }
            XCTAssertNotNil(descendants(host).first { $0.accessibilityIdentifier() == "models.gguf.path" })
        }
    }
    func testProductionSettingsCardCompositionAtBothWidths() throws {
        for width in [380, 660] {
            let service = ModelsRenderSelection(); let model = model(service: service)
            model.ggufPath = ModelsRenderSelection.asset("candidate").path
            let host = NSHostingView(rootView: ScarecrowMacContentView.modelsSettingsCard(model: model))
            host.frame = NSRect(x: 0, y: 0, width: width, height: 592)
            host.appearance = NSAppearance(named: .darkAqua)
            host.layoutSubtreeIfNeeded()
            try export(host, name: "settings-card.\(width)")
            XCTAssertEqual(descendants(host).compactMap { $0 as? ScarecrowModelsAction.Button }.count, 6)
            for button in descendants(host).compactMap({ $0 as? ScarecrowModelsAction.Button }) {
                let rect = host.convert(button.bounds, from: button)
                XCTAssertGreaterThanOrEqual(rect.minX, 0)
                XCTAssertLessThanOrEqual(rect.maxX, CGFloat(width))
            }
        }
    }

    func testTextSizesKeepPrimaryControlsContained() throws {
        for width in [380, 660] {
            for size in ScarecrowMacTextSize.allCases {
                let model = model(service: ModelsRenderSelection())
                let host = NSHostingView(rootView: ScarecrowMacContentView.modelsSettingsCard(model: model).environment(\.scarecrowTextScale, size.scaleFactor))
                host.frame = NSRect(x: 0, y: 0, width: width, height: 560)
                host.appearance = NSAppearance(named: .darkAqua)
                host.layoutSubtreeIfNeeded()
                try export(host, name: "text-size.\(size).\(width)")
                for button in descendants(host).compactMap({ $0 as? ScarecrowModelsAction.Button }) {
                    let rect = host.convert(button.bounds, from: button)
                    XCTAssertGreaterThanOrEqual(rect.minX, 0)
                    XCTAssertLessThanOrEqual(rect.maxX, CGFloat(width))
                    XCTAssertGreaterThanOrEqual(rect.height, 30)
                }
            }
        }
    }

    func testMountedInspectImmediateProgressDuplicateGuardErrorAndUndoJourney() async throws {
        let service = ModelsRenderSelection(); let model = model(service: service)
        let candidate = ModelsRenderSelection.asset("candidate")
        let host = try render(model, width: 380, name: "journey.before")
        let field = try XCTUnwrap(descendants(host).compactMap { $0 as? NSTextField }
            .first { $0.accessibilityIdentifier() == "models.gguf.path" })
        field.stringValue = candidate.path
        field.delegate?.controlTextDidChange?(Notification(name: NSControl.textDidChangeNotification, object: field))
        XCTAssertEqual(model.ggufPath, candidate.path)
        host.layoutSubtreeIfNeeded()
        XCTAssertTrue(try button("inspect", in: host).accessibilityPerformPress())
        XCTAssertTrue(model.selectionBusy)
        XCTAssertEqual(model.selectionProgress, "Inspecting existing GGUF metadata")
        _ = try button("inspect", in: host).accessibilityPerformPress()
        XCTAssertEqual(service.inspections, 1)
        service.pending?(.failure(NSError(domain: "bad-path", code: 1,
            userInfo: [NSLocalizedDescriptionKey: "GGUF not found"])))
        XCTAssertEqual(model.ggufPath, candidate.path)
        XCTAssertEqual(model.selectionProgress, "GGUF not found")
        model.inspectGGUF(path: candidate.path); service.pending?(.success(candidate))
        try export(host, name: "journey.inspected")
        XCTAssertTrue(try button("save", in: host).accessibilityPerformPress())
        XCTAssertEqual(model.selectedGGUF?.asset, candidate)
        XCTAssertTrue(model.canUndoGGUF)
        try export(host, name: "journey.saved")
        XCTAssertTrue(try button("undo", in: host).accessibilityPerformPress())
        XCTAssertEqual(model.selectedGGUF?.asset, ModelsRenderSelection.asset("previous"))
        XCTAssertEqual(model.selectedGGUF?.revision, 2)
        XCTAssertEqual(service.saves, 2)
        XCTAssertFalse(model.canUndoGGUF)
        try export(host, name: "journey.restored")
        XCTAssertTrue(try button("verify", in: host).accessibilityPerformPress())
        XCTAssertFalse(model.selectedGGUF?.loadVerified ?? true)
        XCTAssertEqual(model.ggufPath, candidate.path)
        XCTAssertEqual(model.selectionProgress, "Processing owner verification unavailable")
        try export(host, name: "journey.unavailable")
    }
    func testDraftScrollAndReferenceSurviveNavigationRefreshAndRelaunch() throws {
        let name = "ScarecrowModelsRenderTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: name))
        defer { ScarecrowTestSuite.remove(defaults, suite: name) }
        let service = ModelsRenderSelection()
        let client = ScarecrowComponentClient { _, _ in {} }
        let model = ScarecrowModelsViewModel(client: client, selectionClient: service, draftStorage: defaults)
        model.ggufPath = "/synthetic/unsaved.gguf"
        model.visibleRole = .summarization
        model.reloadSelection()
        let selected = model.selectedGGUF
        let first = try render(model, width: 380, name: "navigation.before")
        first.rootView = AnyView(ScarecrowMacContentView.modelsSettingsCard(model: model))
        model.cancelSelection(); model.cancelRefresh(); model.refresh()
        XCTAssertEqual(model.ggufPath, "/synthetic/unsaved.gguf")
        XCTAssertEqual(model.selectedGGUF, selected)
        let relaunched = ScarecrowModelsViewModel(client: client, selectionClient: service, draftStorage: defaults)
        XCTAssertEqual(relaunched.ggufPath, model.ggufPath)
        XCTAssertEqual(relaunched.visibleRole, .summarization)
        relaunched.reloadSelection()
        XCTAssertEqual(relaunched.selectedGGUF, selected)
        _ = try render(relaunched, width: 660, name: "navigation.relaunch")
    }
    func testEveryReadinessRoleStateHasActualMountedStatusAndRuntimeTruth() async throws {
        let states: [ScarecrowComponentState] = [.unknown, .absentDaemon, .missingDependency,
            .stale, .error, .timeout, .loading, .loaded]
        for width in [380, 660] {
            for state in states {
                let model = model(state: state); model.refresh()
                let host = try render(model, width: width, name: "readiness.\(state.rawValue).\(width)")
                let fields = descendants(host).compactMap { $0 as? NSTextField }
                for role in ScarecrowComponentRole.allCases {
                    let row = try XCTUnwrap(model.rows.first { $0.role == role })
                    XCTAssertEqual(row.state, state)
                    XCTAssertEqual(row.loadedIdentity != nil, state == .loaded)
                    let status = try XCTUnwrap(fields.first { $0.accessibilityIdentifier() == "component-status-\(role.rawValue)" })
                    XCTAssertEqual(status.stringValue, "Status: \(state.title)")
                    let rect = host.convert(status.bounds, from: status)
                    XCTAssertGreaterThanOrEqual(rect.minX, 0)
                    XCTAssertLessThanOrEqual(rect.maxX, CGFloat(width))
                    XCTAssertGreaterThan(rect.height, 15)
                    model.visibleRole = role
                    for _ in 0..<4 { await Task.yield() }
                    host.layoutSubtreeIfNeeded()
                    _ = status.scrollToVisible(status.bounds)
                    host.layoutSubtreeIfNeeded()
                    XCTAssertGreaterThan(status.visibleRect.height, 15)
                    try export(host, name: "readiness.\(role.rawValue).\(state.rawValue).\(width)")
                }
            }
        }
    }

    func testFirstReferenceUndoClearsThroughCASAndFailedClearPreservesDraftAndReference() {
        let service = ModelsRenderSelection()
        service.selection = .init(revision: 0, asset: nil, receipt: nil, invalidated: false)
        let model = model(service: service)
        let candidate = ModelsRenderSelection.asset("first")
        model.ggufPath = candidate.path; model.reloadSelection()
        model.inspectGGUF(path: candidate.path); service.pending?(.success(candidate)); model.saveGGUF()
        XCTAssertTrue(model.canUndoGGUF)
        XCTAssertNil(model.undoAsset)
        service.clearFailure = true; model.undoGGUF()
        XCTAssertEqual(model.selectedGGUF?.asset, candidate)
        XCTAssertEqual(model.ggufPath, candidate.path)
        XCTAssertTrue(model.canUndoGGUF)
        service.clearFailure = false; model.undoGGUF()
        XCTAssertEqual(service.clears, 1)
        XCTAssertNil(model.selectedGGUF?.asset)
        XCTAssertNil(model.selectedGGUF?.receipt)
        XCTAssertEqual(model.selectedGGUF?.revision, 2)
        XCTAssertFalse(model.hasUndoGGUF)
        XCTAssertEqual(model.ggufPath, candidate.path)
    }

    func testInvalidPathIsLocalAndPreservesDraftAndSavedReference() {
        let service = ModelsRenderSelection(); let model = model(service: service)
        model.reloadSelection(); let selected = model.selectedGGUF
        model.ggufPath = "relative.gguf"; model.inspectGGUF(path: model.ggufPath)
        XCTAssertEqual(service.inspections, 0)
        XCTAssertEqual(model.selectedGGUF, selected)
        XCTAssertEqual(model.ggufPath, "relative.gguf")
        XCTAssertFalse(model.selectionBusy)
        XCTAssertEqual(model.selectionProgress, "Enter an absolute path to an existing GGUF")
    }
}
