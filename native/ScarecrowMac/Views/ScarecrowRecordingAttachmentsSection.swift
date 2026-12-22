import AppKit
import ScarecrowShared
import SwiftUI
import UniformTypeIdentifiers

/// Owns the attachment model for one recording and reloads it when the recording, the
/// connection or the negotiated capabilities change. Nothing is sent without the capability.
struct ScarecrowRecordingAttachmentsContainer: View {
    let address: String
    @ObservedObject private var bridge: ScarecrowBridgeClient
    @StateObject private var model: ScarecrowRecordingAttachmentsModel

    init(address: String, bridge: ScarecrowBridgeClient, libraryRoot: URL) {
        self.address = address
        _bridge = ObservedObject(wrappedValue: bridge)
        let service = ScarecrowBridgeRecordingAttachmentsService(bridge: bridge)
        _model = StateObject(wrappedValue: ScarecrowRecordingAttachmentsModel(
            address: address, service: service, libraryRoot: libraryRoot, isSupported: false))
    }

    private var supported: Bool {
        bridge.connectionState == .connected
            && bridge.negotiatedCapabilities.contains(ScarecrowBridgeRecordingAttachmentsService.capability)
    }

    var body: some View {
        ScarecrowRecordingAttachmentsLoader(
            model: model, address: address, isSupported: supported,
            context: "\(address)|\(bridge.connectionRevision)|\(supported)")
    }
}

/// Loads the model even though the section draws nothing until it is supported.
struct ScarecrowRecordingAttachmentsLoader: View {
    let model: ScarecrowRecordingAttachmentsModel
    let address: String
    let isSupported: Bool
    let context: String

    var body: some View {
        ScarecrowLoadingSection(context: context) {
            model.configure(address: address, isSupported: isSupported, context: context)
            await model.load()
        } content: {
            ScarecrowRecordingAttachmentsSection(model: model)
        }
    }
}

/// Attachments on a saved recording: header with the add control, rows, notices and a drop target.
struct ScarecrowRecordingAttachmentsSection: View {
    @ObservedObject var model: ScarecrowRecordingAttachmentsModel
    @State private var trashCandidate: ScarecrowRecordingAttachment?
    @State private var isDropTargeted = false
    @State private var isChoosing = false

    private static let prefix = "scarecrow.recording.attachments"

    var body: some View {
        if model.isSupported {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                titleRow
                if let name = model.addingName { progress(name) }
                ForEach(model.items) { item in row(item) }
                notices
                failures
            }
            .padding(ScarecrowDesign.Spacing.xs)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(dropHighlight)
            // The drop highlight reaches past the text, so the text keeps the page's left edge.
            .padding(.horizontal, -ScarecrowDesign.Spacing.xs)
            .contentShape(Rectangle())
            .dropDestination(for: URL.self) { urls, _ in
                let files = ScarecrowRecordingAttachmentTypes.droppedFiles(urls)
                guard !model.isAdding, !files.isEmpty else { return false }
                Task { await model.addFiles(files) }
                return true
            } isTargeted: { isDropTargeted = $0 }
            .confirmationDialog(
                trashCandidate.map { "Move \"\($0.name)\" to the Trash?" } ?? "",
                isPresented: Binding(
                    get: { trashCandidate != nil },
                    set: { if !$0 { trashCandidate = nil } }),
                titleVisibility: .visible,
                presenting: trashCandidate
            ) { item in
                Button("Move to Trash", role: .destructive) { Task { await model.moveToTrash(item) } }
                    .accessibilityIdentifier("\(Self.prefix).trash.confirm")
                Button("Cancel", role: .cancel) {}
                    .accessibilityIdentifier("\(Self.prefix).trash.cancel")
            } message: { _ in
                Text("You can restore it from the Trash in Finder.")
            }
            .accessibilityElement(children: .contain)
            .accessibilityIdentifier(Self.prefix)
        }
    }

    private var dropHighlight: some View {
        let shape = RoundedRectangle(
            cornerRadius: CGFloat(ScarecrowDesign.Metrics.cardCornerRadius), style: .continuous)
        return shape
            .fill(isDropTargeted ? Color.scarecrowAccent.opacity(0.12) : Color.clear)
            .overlay(shape.strokeBorder(isDropTargeted ? Color.scarecrowAccent : Color.clear, lineWidth: 2))
    }

    private var titleRow: some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            Text("Attachments")
                .scarecrowFont(.section)
                .accessibilityAddTraits(.isHeader)
            Spacer(minLength: 0)
            Button { chooseFiles() } label: { Image(systemName: "plus") }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .disabled(model.isAdding || isChoosing)
                .help("Attach files")
                .accessibilityLabel("Attach files")
                .accessibilityIdentifier("\(Self.prefix).add")
        }
    }

    private func progress(_ name: String) -> some View {
        HStack(spacing: ScarecrowDesign.Spacing.xs) {
            ScarecrowMotifView(motif: .waitCompact, isDecorative: true)
            Text("Adding \(name)…")
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)
                .lineLimit(1)
                .truncationMode(.middle)
        }
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("\(Self.prefix).adding")
    }

    @ViewBuilder private var notices: some View {
        if !model.notices.isEmpty {
            HStack(alignment: .top, spacing: ScarecrowDesign.Spacing.s) {
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                    ForEach(Array(model.notices.enumerated()), id: \.offset) { index, notice in
                        message(notice.text, isFailure: notice.isFailure, identifier: "notice.\(index)")
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                Button { model.dismissNotices() } label: { Image(systemName: "xmark").foregroundStyle(Color.scarecrowTextSecondary) }
                    .buttonStyle(.plain)
                    .help("Dismiss")
                    .accessibilityLabel("Dismiss attachment messages")
                    .accessibilityIdentifier("\(Self.prefix).notices.dismiss")
            }
        }
    }

    @ViewBuilder private var failures: some View {
        if let error = model.actionError {
            message(error, isFailure: true, identifier: "error")
        }
        if let error = model.loadError {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                message(error, isFailure: true, identifier: "loadError")
                Button("Retry") { Task { await model.load() } }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier("\(Self.prefix).retry")
            }
        }
    }

    private func message(_ text: String, isFailure: Bool, identifier: String) -> some View {
        Text(text)
            .scarecrowFont(.caption)
            .foregroundStyle(isFailure ? Color.scarecrowError : Color.scarecrowTextSecondary)
            .fixedSize(horizontal: false, vertical: true)
            .textSelection(.enabled)
            .accessibilityIdentifier("\(Self.prefix).\(identifier)")
    }

    private func row(_ item: ScarecrowRecordingAttachment) -> some View {
        let rowPrefix = "\(Self.prefix).row.\(item.id)"
        let size = ByteCountFormatter.string(fromByteCount: Int64(item.bytes), countStyle: .file)
        return HStack(spacing: ScarecrowDesign.Spacing.s) {
            if item.available {
                Button { openOnce(item) } label: { rowSummary(item, size: size) }
                    .buttonStyle(.plain)
                    .help("Open")
                    .accessibilityLabel("Open \(item.name), \(size)")
                    .accessibilityIdentifier("\(rowPrefix).open")
                Button { trashCandidate = item } label: {
                    Image(systemName: "trash")
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .frame(width: 32, height: 32)
                        .contentShape(Rectangle())
                }
                    .buttonStyle(.plain)
                    .disabled(!model.canRemove(item))
                    .help("Move to Trash")
                    .accessibilityLabel("Move \(item.name) to Trash")
                    .accessibilityIdentifier("\(rowPrefix).trash")
            } else {
                // Not a disabled button: that would dim the text below readable contrast.
                rowSummary(item, size: size)
                    .accessibilityElement(children: .ignore)
                    .accessibilityLabel("\(item.name), file missing")
                Button("Remove from list") { Task { await model.removeFromList(item) } }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .disabled(!model.canRemove(item))
                    .accessibilityLabel("Remove \(item.name) from list")
                    .accessibilityIdentifier("\(rowPrefix).remove")
            }
        }
        .contentShape(Rectangle())
        .contextMenu { rowMenu(item) }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier(rowPrefix)
    }

    private func rowSummary(_ item: ScarecrowRecordingAttachment, size: String) -> some View {
        let type = UTType(filenameExtension: (item.name as NSString).pathExtension) ?? .data
        return HStack(spacing: ScarecrowDesign.Spacing.s) {
            Image(nsImage: NSWorkspace.shared.icon(for: type))
                .resizable()
                .frame(width: 20, height: 20)
                .opacity(item.available ? 1 : 0.5)
            Text(item.name)
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(item.available ? Color.scarecrowTextPrimary : Color.scarecrowTextSecondary)
                .lineLimit(1)
                .truncationMode(.middle)
            Spacer(minLength: 0)
            Text(item.available ? size : "File missing")
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)
                .lineLimit(1)
                .fixedSize()
        }
        .contentShape(Rectangle())
    }

    @ViewBuilder private func rowMenu(_ item: ScarecrowRecordingAttachment) -> some View {
        if item.available {
            Button("Open") { Task { await model.open(item) } }
            Button("Show in Finder") { Task { await model.reveal(item) } }
            Divider()
            Button("Move to Trash…") { trashCandidate = item }
                .disabled(!model.canRemove(item))
        } else {
            Button("Remove from list") { Task { await model.removeFromList(item) } }
                .disabled(!model.canRemove(item))
        }
    }

    /// A double-click delivers two button actions; only the first one opens.
    private func openOnce(_ item: ScarecrowRecordingAttachment) {
        // `clickCount` may only be read from a mouse event.
        if let event = NSApp.currentEvent, event.type == .leftMouseUp, event.clickCount > 1 { return }
        Task { await model.open(item) }
    }

    private func chooseFiles() {
        guard !model.isAdding, !isChoosing else { return }
        isChoosing = true
        let panel = NSOpenPanel()
        panel.title = "Attach Files"
        panel.prompt = "Attach"
        panel.canChooseDirectories = false
        panel.canChooseFiles = true
        panel.allowsMultipleSelection = true
        panel.allowedContentTypes = ScarecrowRecordingAttachmentTypes.allowedContentTypes
        let finish: (NSApplication.ModalResponse) -> Void = { result in
            let urls = result == .OK ? panel.urls : []
            Task { @MainActor in
                isChoosing = false
                await model.addFiles(urls)
            }
        }
        // A sheet keeps this recording on screen, so the files cannot land in another one.
        if let window = NSApp.keyWindow {
            panel.beginSheetModal(for: window, completionHandler: finish)
        } else {
            finish(panel.runModal())
        }
    }
}
