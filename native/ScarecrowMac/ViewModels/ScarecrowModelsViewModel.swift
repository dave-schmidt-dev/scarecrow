import Combine
import Foundation
import SwiftUI

/// Observation-only state independent of capture. Task 11.2 owns mounting/bridging.
@MainActor
final class ScarecrowModelsViewModel: ObservableObject {
    typealias Cancel = ScarecrowComponentServing.Cancel
    typealias Schedule = @MainActor (TimeInterval, @escaping @MainActor () -> Void) -> Cancel
    typealias FilePicker = @MainActor (@escaping @MainActor (URL?) -> Void) -> Void
    @Published var ggufPath: String {
        didSet { draftStorage?.set(ggufPath, forKey: "models.gguf.draft") }
    }
    @Published var visibleRole: ScarecrowComponentRole? {
        didSet { draftStorage?.set(visibleRole?.rawValue, forKey: "models.visibleRole") }
    }
    private let draftStorage: UserDefaults?
    @Published private(set) var undoAsset: ScarecrowGGUFAsset?
    private var undoRevision: Int?
    var hasUndoGGUF: Bool { undoRevision != nil }
    var canUndoGGUF: Bool { canSelectGGUF && hasUndoGGUF && undoRevision == selectedGGUF?.revision }
    @Published private(set) var rows: [ScarecrowComponentRow] = []
    @Published private(set) var isRefreshing = false
    private(set) var generation = 0
    @Published private(set) var selectedGGUF: ScarecrowGGUFSelection?
    @Published private(set) var inspectedGGUF: ScarecrowGGUFAsset?
    @Published private(set) var selectionProgress = "Selection service unavailable"
    @Published private(set) var selectionBusy = false
    private let selectionClient: (any ScarecrowGGUFSelectionServing)?
    /// Summary template editing; `nil` when the recorder has no template service.
    let summaryTemplate: ScarecrowSummaryTemplateViewModel?
    /// Optional local model service; `nil` when the recorder has no connection service.
    let connection: ScarecrowModelConnectionViewModel?
    /// Transcription model selector and Cohere install state; `nil` when unmounted.
    let transcription: ScarecrowTranscriptionModelViewModel?
    private var transcriptionCancellable: AnyCancellable?
    var activeTranscriptionTitle: String {
        transcription?.activeChoice.title ?? ScarecrowTranscriptionModelChoice.parakeet11B.title
    }
    private var selectionTicket: UUID?
    private var selectionCancel: Cancel?
    private var selectionTimer: Cancel?
    private var reconnectCancel: Cancel?
    private let selectionDeadline: TimeInterval
    var canSelectGGUF: Bool { selectionClient != nil && !selectionBusy && selectionTicket == nil }
    var canChooseGGUF: Bool { canSelectGGUF }
    var canQualifyGGUF: Bool { canSelectGGUF && inspectedGGUF != nil
        && inspectedGGUF?.path == ggufPath && selectedGGUF != nil }
    private let client: any ScarecrowComponentServing
    private var configured: [ScarecrowComponentRole: ScarecrowComponentIdentity]
    private let clock: () -> Date
    private let schedule: Schedule
    private let deadline: TimeInterval
    private let maxAge: TimeInterval
    private var observations: [ScarecrowComponentRole: ScarecrowComponentObservation] = [:]
    private var inFlight: [ScarecrowComponentRole: UUID] = [:]
    private var cancellations: [ScarecrowComponentRole: Cancel] = [:]
    private var timers: [ScarecrowComponentRole: Cancel] = [:]
    private var waiting: Set<ScarecrowComponentRole> = []
    var outstandingCount: Int { inFlight.count }

    init(client: any ScarecrowComponentServing,
         configured: [ScarecrowComponentRole: ScarecrowComponentIdentity] = [:],
         selectionClient: (any ScarecrowGGUFSelectionServing)? = nil,
         summaryTemplateClient: (any ScarecrowSummaryTemplateServing)? = nil,
         connectionClient: (any ScarecrowModelConnectionServing)? = nil,
         transcriptionClient: (any ScarecrowTranscriptionModelServing)? = nil,
         deadline: TimeInterval = 1, maxAge: TimeInterval = 30, selectionDeadline: TimeInterval? = nil,
         clock: @escaping () -> Date = Date.init, schedule: Schedule? = nil,
         draftStorage: UserDefaults? = .standard) {
        precondition(deadline.isFinite && deadline > 0 && deadline <= 30)
        precondition(maxAge.isFinite && maxAge > 0 && maxAge <= 3600)
        precondition(configured.values.allSatisfy(\.isValid))
        self.draftStorage = draftStorage
        self.ggufPath = draftStorage?.string(forKey: "models.gguf.draft") ?? ""
        self.visibleRole = draftStorage?.string(forKey: "models.visibleRole").flatMap(ScarecrowComponentRole.init(rawValue:))
        self.client = client
        self.selectionClient = selectionClient
        self.summaryTemplate = summaryTemplateClient.map(ScarecrowSummaryTemplateViewModel.init(client:))
        self.connection = connectionClient.map(ScarecrowModelConnectionViewModel.init(client:))
        let transcriptionModel = transcriptionClient.map { ScarecrowTranscriptionModelViewModel(client: $0) }
        self.transcription = transcriptionModel
        self.configured = configured
        self.deadline = deadline
        self.selectionDeadline = selectionDeadline ?? deadline
        precondition(self.selectionDeadline.isFinite && self.selectionDeadline > 0 && self.selectionDeadline <= 30)
        self.maxAge = maxAge
        self.clock = clock
        self.schedule = schedule ?? Self.scheduleDeadline
        rebuild()
        if let transcriptionModel {
            transcriptionCancellable = transcriptionModel.objectWillChange.sink { [weak self] _ in
                self?.objectWillChange.send()
            }
        }
        if let selectionClient {
            selectionProgress = "Choose an existing GGUF reference"
            reconnectCancel = selectionClient.observeReconnect { [weak self] in
                guard let self else { return }
                self.cancelSelection()
                self.reloadSelection()
                self.transcription?.load()
                self.refresh()
            }
        }
    }

    private static func scheduleDeadline(_ seconds: TimeInterval,
                                         _ action: @escaping @MainActor () -> Void) -> Cancel {
        let task = Task { @MainActor in
            do { try await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000)) }
            catch { return }
            if !Task.isCancelled { action() }
        }
        return { task.cancel() }
    }

    private func rebuild() {
        if let source = client as? any ScarecrowComponentConfigurationProviding,
           let observed = source.observedConfiguredComponents {
            configured = observed
        }
        rows = ScarecrowComponentRole.allCases.map {
            ScarecrowComponentRow(role: $0, configured: configured[$0],
                                  observation: observations[$0], now: clock(), maxAge: maxAge)
        }
    }

    /// Called by presentation's clock tick; expired evidence cannot stay labelled loaded.
    func expireEvidence() { rebuild() }

    private func terminal(_ role: ScarecrowComponentRole,
                          _ state: ScarecrowComponentState) -> ScarecrowComponentObservation {
        ScarecrowComponentObservation(role: role, state: state, observedAt: clock(),
                                      source: "readiness coordinator")
    }

    func refresh() {
        generation += 1
        let token = generation
        let oldTimers = Array(timers.values)
        let oldCancellations = Array(cancellations.values)
        timers.removeAll()
        cancellations.removeAll()
        waiting.removeAll()
        oldTimers.forEach { $0() }
        oldCancellations.forEach { $0() }
        observations.removeAll()
        for role in ScarecrowComponentRole.allCases {
            // A cancellation-resistant source can occupy at most one slot per role.
            guard inFlight[role] == nil else {
                observations[role] = terminal(role, .timeout)
                continue
            }
            let ticket = UUID()
            inFlight[role] = ticket
            waiting.insert(role)
            let beginDeadline: @MainActor () -> Void = { [weak self] in
                guard let self, self.generation == token, self.waiting.contains(role),
                      self.timers[role] == nil else { return }
                self.timers[role] = self.schedule(self.deadline) { [weak self] in
                    guard let self, self.generation == token, self.waiting.remove(role) != nil else { return }
                    self.observations[role] = self.terminal(role, .timeout)
                    self.timers.removeValue(forKey: role)?()
                    self.cancellations.removeValue(forKey: role)?()
                    self.rebuild()
                    self.isRefreshing = !self.waiting.isEmpty
                }
            }
            let completion: ScarecrowComponentServing.Completion = { [weak self] result in
                guard let self, self.inFlight[role] == ticket else { return }
                self.inFlight.removeValue(forKey: role)
                guard self.generation == token, self.waiting.remove(role) != nil else { return }
                self.timers.removeValue(forKey: role)?()
                self.cancellations.removeValue(forKey: role)
                switch result {
                case .success(let observation) where observation.role == role && observation.isValid:
                    self.observations[role] = observation
                default: self.observations[role] = self.terminal(role, .error)
                }
                self.rebuild()
                self.isRefreshing = !self.waiting.isEmpty
            }
            let cancel: Cancel
            if let dispatchAware = client as? any ScarecrowComponentDispatchNotifying {
                cancel = dispatchAware.observe(role, onDispatch: beginDeadline, completion: completion)
            } else {
                beginDeadline()
                cancel = client.observe(role, completion: completion)
            }
            if waiting.contains(role) { cancellations[role] = cancel }
        }
        isRefreshing = !waiting.isEmpty
        rebuild()
    }

    func cancelRefresh() {
        generation += 1
        let oldTimers = Array(timers.values)
        let oldCancellations = Array(cancellations.values)
        timers.removeAll()
        cancellations.removeAll()
        waiting.removeAll()
        oldTimers.forEach { $0() }
        oldCancellations.forEach { $0() }
        observations.removeAll()
        isRefreshing = false
        rebuild()
    }

    private func beginSelection() -> UUID? {
        guard canSelectGGUF else { return nil }
        let ticket = UUID()
        selectionTicket = ticket
        selectionBusy = true
        selectionTimer = schedule(selectionDeadline) { [weak self] in
            guard let self, self.selectionTicket == ticket else { return }
            self.selectionBusy = false
            self.selectionProgress = "Selection request timed out"
            self.invalidateSelectionEvidence()
            self.selectionCancel?()
            self.selectionCancel = nil
            // Keep the slot until the source acknowledges completion.
        }
        return ticket
    }

    private func finishSelection(_ ticket: UUID) -> Bool {
        guard selectionTicket == ticket else { return false }
        let publish = selectionBusy
        selectionTicket = nil
        selectionBusy = false
        selectionTimer?()
        selectionTimer = nil
        selectionCancel = nil
        return publish
    }

    private func retainSelectionCancel(_ cancel: @escaping Cancel, ticket: UUID) {
        if selectionTicket == ticket { selectionCancel = cancel }
    }

    func cancelSelection() {
        selectionTicket = nil
        selectionBusy = false
        selectionTimer?(); selectionTimer = nil
        selectionCancel?(); selectionCancel = nil
    }

    func inspectGGUF(path: String) {
        guard let service = selectionClient, let ticket = beginSelection() else { return }
        guard path.hasPrefix("/"), path.utf8.count <= 4096, !path.contains("\0") else {
            _ = finishSelection(ticket)
            selectionProgress = "Enter an absolute path to an existing GGUF"
            return
        }
        inspectedGGUF = nil
        selectionProgress = "Inspecting existing GGUF metadata"
        let cancel = service.inspect(path: path) { [weak self] result in
            guard let self, self.finishSelection(ticket) else { return }
            switch result {
            case .success(let asset) where asset.isValid:
                self.inspectedGGUF = asset
                self.selectionProgress = "Asset inspected. Load compatibility is unknown."
            case .failure(let error): self.selectionProgress = String(error.localizedDescription.prefix(512))
            default: self.selectionProgress = "Invalid GGUF inspection response"
            }
        }
        retainSelectionCancel(cancel, ticket: ticket)
    }

    func reloadSelection() {
        guard let service = selectionClient, let ticket = beginSelection() else { return }
        selectionProgress = "Reading saved selection"
        let cancel = service.snapshot { [weak self] result in
            guard let self else { return }
            let active = self.selectionTicket == ticket && self.selectionBusy
            self.acceptSelection(result, ticket: ticket)
            if active, self.ggufPath.isEmpty, let asset = self.selectedGGUF?.asset {
                self.ggufPath = asset.path
            }
        }
        retainSelectionCancel(cancel, ticket: ticket)
    }

    func saveGGUF() {
        guard let service = selectionClient, let asset = inspectedGGUF,
              let selection = selectedGGUF, let ticket = beginSelection() else { return }
        selectionProgress = "Saving GGUF reference"
        let cancel = service.save(asset: asset, expectedRevision: selection.revision) { [weak self] result in
            guard let self else { return }
            let active = self.selectionTicket == ticket && self.selectionBusy
            self.acceptSelection(result, ticket: ticket)
            if active, case .success(let saved) = result, self.selectedGGUF == saved, saved.asset == asset, selection.asset != asset {
                self.undoAsset = selection.asset
                self.undoRevision = saved.revision
            }
        }
        retainSelectionCancel(cancel, ticket: ticket)
    }

    /// Restore the preceding reference through the same revision-checked owner command.
    func undoGGUF() {
        guard canUndoGGUF, let service = selectionClient,
              let selection = selectedGGUF, let ticket = beginSelection() else { return }
        let asset = undoAsset
        selectionProgress = "Restoring previous reference"
        let completion: ScarecrowGGUFSelectionServing.Completion = { [weak self] result in
            guard let self else { return }
            let active = self.selectionTicket == ticket && self.selectionBusy
            self.acceptSelection(result, ticket: ticket)
            if active, case .success(let restored) = result, self.selectedGGUF == restored, restored.asset == asset {
                self.undoAsset = nil
                self.undoRevision = nil
            }
        }
        let cancel = asset.map { service.save(asset: $0, expectedRevision: selection.revision, completion: completion) }
            ?? service.clear(expectedRevision: selection.revision, completion: completion)
        retainSelectionCancel(cancel, ticket: ticket)
    }

    func verifyGGUF() {
        guard let service = selectionClient, let selection = selectedGGUF,
              selection.asset != nil, !selection.invalidated,
              let ticket = beginSelection() else { return }
        selectionProgress = "Waiting for processing owner receipt"
        let cancel = service.verify(selection: selection, progress: { [weak self] text in
            guard let self, self.selectionTicket == ticket, self.selectionBusy else { return }
            self.selectionProgress = String(text.prefix(512))
        }) { [weak self] result in
            self?.acceptSelection(result, ticket: ticket)
        }
        retainSelectionCancel(cancel, ticket: ticket)
    }

    private func invalidateSelectionEvidence() {
        guard let previous = selectedGGUF, previous.asset != nil else { return }
        selectedGGUF = .init(revision: previous.revision, asset: previous.asset,
                             receipt: nil, invalidated: true)
    }

    private func acceptSelection(_ result: Result<ScarecrowGGUFSelection, Error>, ticket: UUID) {
        guard finishSelection(ticket) else { return }
        switch result {
        case .success(let selection) where selection.isValid
            && selection.revision >= (selectedGGUF?.revision ?? 0):
            selectedGGUF = selection
            selectionProgress = selection.asset == nil ? "No saved reference. Inspect an existing GGUF."
                : selection.invalidated ? "Asset changed. Verification invalidated."
                : selection.loadVerified ? (selection.receipt?.synthetic == true
                    ? "Synthetic owner receipt" : "Processing owner receipt verified")
                : "Reference saved. Load compatibility is unknown."
        case .failure(let error):
            invalidateSelectionEvidence()
            selectionProgress = String(error.localizedDescription.prefix(512))
        default: selectionProgress = "Invalid or stale selection response. Reload before retrying."
        }
    }
}

extension ScarecrowModelsViewModel {
    /// Choose and inspect a local GGUF candidate.
    func chooseGGUF(using filePicker: FilePicker) {
        guard canChooseGGUF else { return }
        filePicker { [weak self] url in
            guard let self, let url else { return }
            self.ggufPath = url.path
            self.inspectGGUF(path: url.path)
        }
    }

    /// Verify a candidate before publishing it as the saved model reference.
    func qualifyAndSaveGGUF() {
        guard canQualifyGGUF, let service = selectionClient, let asset = inspectedGGUF,
              let selection = selectedGGUF, let ticket = beginSelection() else { return }
        selectionProgress = "Verifying candidate before saving"
        let cancel = service.qualifyAndSave(asset: asset, expectedRevision: selection.revision,
            progress: { [weak self] text in
                guard let self, self.selectionTicket == ticket, self.selectionBusy else { return }
                self.selectionProgress = String(text.prefix(512))
            }) { [weak self] result in
                guard let self, self.finishSelection(ticket) else { return }
                switch result {
                case .success(let saved) where saved.isValid && saved.loadVerified
                    && saved.asset == asset && saved.revision >= selection.revision:
                    self.selectedGGUF = saved
                    self.selectionProgress = saved.receipt?.synthetic == true
                        ? "Synthetic owner receipt" : "Processing owner receipt verified"
                    if selection.asset != asset {
                        self.undoAsset = selection.asset
                        self.undoRevision = saved.revision
                    }
                case .failure(let error):
                    self.selectionProgress = String(error.localizedDescription.prefix(512))
                default:
                    self.selectionProgress = "Candidate verification failed. The previous selection is unchanged."
                }
            }
        retainSelectionCancel(cancel, ticket: ticket)
    }
}
