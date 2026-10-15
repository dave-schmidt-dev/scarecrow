import Combine
import Foundation

/// A navigation-scoped owner of one correlated audio export request.
@MainActor
public final class ScarecrowRecordingExportViewModel: ObservableObject {
    public typealias Payload = ScarecrowMacShareExporter.AudioExport
    public typealias Export = @Sendable (ScarecrowMacRecordingRow, String, UUID) async throws -> Payload
    @Published public private(set) var pendingRecordingID: String?
    @Published public private(set) var errorMessage: String?
    @Published public var payload: Payload?
    private var requestID: UUID?
    private var inFlightID: UUID?
    private var task: Task<Void, Never>?
    private let export: Export
    private let discard: @Sendable (Payload) async -> Void

    public init(exporter: ScarecrowMacShareExporter) {
        export = { row, channel, id in
            let copy = Task.detached(priority: .userInitiated) {
                try exporter.exportAudio(row, channelName: channel, requestID: id)
            }
            return try await withTaskCancellationHandler { try await copy.value } onCancel: { copy.cancel() }
        }
        discard = { result in await Task.detached { exporter.discardUnpresented(result) }.value }
    }

    init(export: @escaping Export, discard: @escaping @Sendable (Payload) async -> Void) {
        self.export = export; self.discard = discard
    }

    public var isPending: Bool { pendingRecordingID != nil }

    /// Repeated submissions are consumed while pending or while a payload is presented.
    public func share(_ row: ScarecrowMacRecordingRow, channelName: String) {
        guard !isPending, payload == nil else { return }
        let id = UUID()
        requestID = id; inFlightID = id; pendingRecordingID = row.id; errorMessage = nil
        let operation = export; let discard = discard
        task = Task { [weak self] in
            do {
                let result = try await operation(row, channelName, id)
                guard let self, self.requestID == id, !Task.isCancelled,
                      result.id == id, result.recordingID == row.id, result.channelName == channelName else {
                    await discard(result)
                    self?.drained(id)
                    return
                }
                pendingRecordingID = nil; requestID = nil; inFlightID = nil; task = nil
                payload = result
            } catch {
                guard let self else { return }
                guard self.requestID == id else { self.drained(id); return }
                pendingRecordingID = nil; requestID = nil; inFlightID = nil; task = nil
                errorMessage = error is CancellationError
                    ? "Audio sharing was cancelled. Try again."
                    : "Audio could not be shared. \(error.localizedDescription) Try again."
            }
        }
    }

    public func cancel() {
        guard isPending else { return }
        requestID = nil; task?.cancel()
        errorMessage = "Audio sharing was cancelled. Try again."
    }

    private func drained(_ id: UUID) {
        guard inFlightID == id else { return }
        pendingRecordingID = nil; inFlightID = nil; task = nil
    }

    deinit { task?.cancel() }

    public func navigationChanged() {
        cancel(); payload = nil; errorMessage = nil
    }
}
