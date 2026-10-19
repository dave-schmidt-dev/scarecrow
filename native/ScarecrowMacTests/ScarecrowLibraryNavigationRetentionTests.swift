import AppKit
import Foundation
import ObjectiveC
@_spi(Testing) import ScarecrowShared
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowLibraryNavigationRetentionTests: XCTestCase {
    private final class TestNavigationModel: ObservableObject {
        @Published var destination: ScarecrowDesign.Destination = .recordings
    }

    private struct TestLibraryHostView: View {
        @ObservedObject var nav: TestNavigationModel
        let library: ScarecrowMacRecordingsViewModel
        let client: ScarecrowRecordingDocumentClient
        let detail: ScarecrowRecordingDetailViewModel

        var body: some View {
            switch nav.destination {
            case .recordings:
                ScarecrowRecordingLibraryView(
                    library: library,
                    client: client,
                    autoRefresh: false,
                    detail: detail
                )
            default:
                Text("Elsewhere")
            }
        }
    }

    func testSettingsRoundTripKeepsSelectionSearchAnchorsTabAndDraft() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let row1 = ScarecrowRecordingDetailTests.row("2026-10-01_09-00-00")
        let row2 = ScarecrowRecordingDetailTests.row("2026-10-01_10-00-00")
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: directory) }

        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: directory, initialRows: [row1, row2])
        let bridge = CaptureFakeBridge()
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: directory)

        let doc = ScarecrowRecordingDetailTests.document(row1)
        var loadCount = 0
        let detail = ScarecrowRecordingDetailViewModel(
            load: { _ in
                loadCount += 1
                return doc
            },
            edit: { _, _, _, _, _ in throw ScarecrowBridgeClientError.unavailable("synthetic") },
            undo: { _, _, _ in throw ScarecrowBridgeClientError.unavailable("synthetic") }
        )

        await detail.select(row1)
        detail.setText("Corrected", entry: doc.entries[0])

        library.search("Alpha")
        library.selectRecording(row1.canonicalDirectoryName)
        library.setLibraryAnchor(row1.canonicalDirectoryName)
        library.setDetailAnchor("line_1", address: row1.canonicalDirectoryName)

        let nav = TestNavigationModel()
        let host = NSHostingView(rootView: AnyView(TestLibraryHostView(nav: nav, library: library, client: client, detail: detail)))
        host.frame = NSRect(x: 0, y: 0, width: 1280, height: 800)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        addTeardownBlock { @MainActor in
            window.contentView = nil
            window.close()
        }

        await ScarecrowHostingAccessibility.drain(host)

        nav.destination = .settings
        await ScarecrowHostingAccessibility.drain(host)

        nav.destination = .recordings
        await ScarecrowHostingAccessibility.drain(host)
        await ScarecrowHostingAccessibility.drain(host)

        XCTAssertEqual(library.selectedRecording, row1.canonicalDirectoryName)
        XCTAssertEqual(library.query, "Alpha")
        XCTAssertEqual(library.readingState.libraryAnchor, row1.canonicalDirectoryName)
        XCTAssertEqual(library.readingState.detailAnchors[row1.canonicalDirectoryName], "line_1")
        XCTAssertEqual(detail.row?.canonicalDirectoryName, row1.canonicalDirectoryName)
        XCTAssertEqual(detail.selectedTab, "Transcript")
        XCTAssertEqual(detail.draft.texts["line_1"], "Corrected")
        XCTAssertEqual(loadCount, 1)
    }

    func testCaptureRoundTripDoesNotOverwriteNewerTab() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let row1 = ScarecrowRecordingDetailTests.row("2026-10-01_09-00-00")
        let row2 = ScarecrowRecordingDetailTests.row("2026-10-01_10-00-00")
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: directory) }

        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: directory, initialRows: [row1, row2])
        let bridge = CaptureFakeBridge()
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: directory)

        let doc = ScarecrowRecordingDetailTests.document(row1)
        let detail = ScarecrowRecordingDetailTests.model(doc)

        await detail.select(row1)
        library.selectRecording(row1.canonicalDirectoryName)

        let nav = TestNavigationModel()
        let host = NSHostingView(rootView: AnyView(TestLibraryHostView(nav: nav, library: library, client: client, detail: detail)))
        host.frame = NSRect(x: 0, y: 0, width: 1280, height: 800)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        addTeardownBlock { @MainActor in
            window.contentView = nil
            window.close()
        }

        await ScarecrowHostingAccessibility.drain(host)

        detail.selectedTab = "Summary"
        await ScarecrowHostingAccessibility.drain(host)

        nav.destination = .capture
        await ScarecrowHostingAccessibility.drain(host)

        nav.destination = .recordings
        await ScarecrowHostingAccessibility.drain(host)
        await ScarecrowHostingAccessibility.drain(host)

        XCTAssertEqual(detail.selectedTab, "Summary")
        XCTAssertEqual(library.readingState.detailTabs[row1.canonicalDirectoryName], "Summary")
    }

    func testContentViewInitializesRetainedLibraryDetail() throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        let contentView = ScarecrowMacContentView(model: model, recordingsDirectory: directory)
        XCTAssertNotNil(contentView.libraryDetail)
        XCTAssertEqual(contentView.libraryDetail.namespace, directory.standardizedFileURL.path)
    }
}
