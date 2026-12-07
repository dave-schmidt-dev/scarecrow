import Darwin
import Foundation
import ScarecrowShared

extension ScarecrowLocalRecorderViewModel {
    public static let stagedAgendaFilename = "staged-agenda.json"
    public static let agendaFileUnreadableCopy = "Agenda file unreadable"
    public static let agendaFlushFailedCopy = "Agenda could not be sent to this recording. It stays staged for the next one."
    public static let agendaStaleConflictCopy = "Agenda changed elsewhere and could not be saved. Try again."

    /// Application Support `Scarecrow` directory (the parent of `ScarecrowLog.defaultLogDirectory()`).
    public static func applicationSupportScarecrowDirectory() -> URL? {
        ScarecrowLog.defaultLogDirectory()?.deletingLastPathComponent()
    }

    /// Default staging directory: disabled under XCTest unless explicitly injected.
    public static func defaultAgendaStagingDirectory(
        environment: [String: String] = ProcessInfo.processInfo.environment
    ) -> URL? {
        let underTest = environment["XCTestConfigurationFilePath"] != nil || NSClassFromString("XCTestCase") != nil
        return underTest ? nil : applicationSupportScarecrowDirectory()
    }

    public var stagedAgendaFileURL: URL? {
        agendaStagingDirectory?.appendingPathComponent(Self.stagedAgendaFilename, isDirectory: false)
    }
    public var supportsAgenda: Bool { capabilities.contains(ScarecrowBridgeFrameParser.agendaCapability) }
    public var isRecordingForAgenda: Bool { runtimeState == .recording || runtimeState == .paused }
    public var canStageAgenda: Bool { [.idle, .stopped, .discarded].contains(runtimeState) && !isStarting }
    public var canEditAgenda: Bool { isRecordingForAgenda || canStageAgenda }
    public var hasPendingAgendaMutation: Bool { !pendingAgendaMutations.isEmpty || stagedAgendaFlushInFlight }
    public var canUndoAgendaRemoval: Bool { removedAgendaItem != nil }

    // MARK: - Mutations

    @discardableResult
    public func addAgendaItem(_ text: String, priority: Bool = false, id: String? = nil) -> ScarecrowAgendaItem? {
        guard canEditAgenda else { return nil }
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, !trimmed.contains("\0"),
              trimmed.unicodeScalars.count <= ScarecrowAgendaDocument.maxTextCharacters else { return nil }
        let currentItems = agenda?.items ?? []
        guard currentItems.count < ScarecrowAgendaDocument.maxItems else { return nil }
        let resolvedID = (id ?? UUID().uuidString).trimmingCharacters(in: .whitespacesAndNewlines)
        guard !resolvedID.isEmpty, !resolvedID.contains("\0"),
              resolvedID.unicodeScalars.count <= ScarecrowAgendaDocument.maxIDCharacters,
              !currentItems.contains(where: { $0.id == resolvedID }) else { return nil }
        let item = ScarecrowAgendaItem(id: resolvedID, text: trimmed, priority: priority, manual: nil)
        applyAgendaMutation(.add(item))
        return item
    }

    @discardableResult
    public func editAgendaItem(id: String, text: String) -> Bool {
        guard canEditAgenda else { return false }
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, !trimmed.contains("\0"),
              trimmed.unicodeScalars.count <= ScarecrowAgendaDocument.maxTextCharacters,
              let current = agenda?.items.first(where: { $0.id == id }), current.text != trimmed else { return false }
        applyAgendaMutation(.edit(id: id, text: trimmed))
        return true
    }

    @discardableResult
    public func removeAgendaItem(id: String) -> Bool {
        guard canEditAgenda, let items = agenda?.items,
              let index = items.firstIndex(where: { $0.id == id }) else { return false }
        removedAgendaItem = ScarecrowRemovedAgendaItem(item: items[index], index: index)
        applyAgendaMutation(.remove(id: id))
        return true
    }

    @discardableResult
    public func undoRemoveAgendaItem() -> Bool {
        guard canEditAgenda, let removed = removedAgendaItem else { return false }
        let currentItems = agenda?.items ?? []
        guard currentItems.count < ScarecrowAgendaDocument.maxItems,
              !currentItems.contains(where: { $0.id == removed.item.id }) else { return false }
        removedAgendaItem = nil
        applyAgendaMutation(.insert(removed.item, at: removed.index))
        return true
    }

    @discardableResult
    public func moveAgendaItem(id: String, to destinationIndex: Int) -> Bool {
        guard canEditAgenda, let items = agenda?.items,
              let currentIndex = items.firstIndex(where: { $0.id == id }) else { return false }
        let clamped = min(max(0, destinationIndex), items.count - 1)
        guard currentIndex != clamped else { return false }
        applyAgendaMutation(.move(id: id, toIndex: clamped))
        return true
    }

    @discardableResult
    public func moveAgendaItem(from sourceIndex: Int, to destinationIndex: Int) -> Bool {
        guard let items = agenda?.items, items.indices.contains(sourceIndex) else { return false }
        return moveAgendaItem(id: items[sourceIndex].id, to: destinationIndex)
    }

    public func moveAgendaItems(fromOffsets source: IndexSet, toOffset destination: Int) {
        guard let first = source.first, let items = agenda?.items, items.indices.contains(first) else { return }
        _ = moveAgendaItem(from: first, to: destination > first ? destination - 1 : destination)
    }

    @discardableResult
    public func toggleAgendaItemPriority(id: String) -> Bool {
        guard canEditAgenda, agenda?.items.contains(where: { $0.id == id }) == true else { return false }
        applyAgendaMutation(.togglePriority(id: id))
        return true
    }

    @discardableResult
    public func setAgendaItemManualMark(id: String, manual: ScarecrowAgendaManualMark?) -> Bool {
        guard canEditAgenda, let existing = agenda?.items.first(where: { $0.id == id }),
              existing.manual != manual else { return false }
        applyAgendaMutation(.setManual(id: id, manual: manual))
        return true
    }

    @discardableResult
    public func setAgendaPlannedEnd(_ plannedEnd: Double?) -> Bool {
        guard canEditAgenda else { return false }
        if let plannedEnd, (!plannedEnd.isFinite || plannedEnd < 0) { return false }
        if agenda?.plannedEnd == plannedEnd { return false }
        applyAgendaMutation(.setPlannedEnd(plannedEnd))
        return true
    }

    public func clearAgenda() {
        guard canEditAgenda else { return }
        removedAgendaItem = nil
        agendaNotice = nil
        clearAgendaWrapUpPresentation()
        if isRecordingForAgenda {
            applyAgendaMutation(.clear)
        } else {
            agenda = nil
            stagedAgenda = nil
            deleteStagedAgendaFile()
        }
    }

    /// Appends parsed Markdown agenda items as one batch and one undo step.
    @discardableResult
    public func importAgenda(
        _ parsed: (items: [ScarecrowAgendaItem], skipped: Int),
        undoManager: UndoManager? = nil
    ) -> ScarecrowAgendaImportResult? {
        guard canEditAgenda else { return nil }
        let result = ScarecrowAgendaMarkdown.prepareImport(parsed, existingItems: agenda?.items ?? [])
        if result.skipped < 0 {
            agendaNotice = ScarecrowAgendaMarkdown.fileTooLargeCopy
            return result
        }
        agendaNotice = nil
        if !result.addedItems.isEmpty {
            applyImportedItems(result.addedItems, undoManager: undoManager)
        }
        return result
    }

    @discardableResult
    public func importAgendaMarkdown(_ text: String, undoManager: UndoManager? = nil) -> ScarecrowAgendaImportResult? {
        importAgenda(ScarecrowAgendaMarkdown.parse(text), undoManager: undoManager)
    }

    @discardableResult
    public func undoAgendaImport(ids: [String]) -> Bool {
        guard canEditAgenda, let current = agenda?.items else { return false }
        let idSet = Set(ids)
        let matching = current.filter { idSet.contains($0.id) }.map(\.id)
        guard !matching.isEmpty else { return false }
        applyAgendaMutations(matching.map(ScarecrowAgendaMutation.remove))
        return true
    }

    private func applyImportedItems(_ items: [ScarecrowAgendaItem], undoManager: UndoManager?) {
        applyAgendaMutations(items.map(ScarecrowAgendaMutation.add))
        guard let undoManager else { return }
        let ids = items.map(\.id)
        undoManager.registerUndo(withTarget: self) { target in
            MainActor.assumeIsolated {
                guard target.undoAgendaImport(ids: ids) else { return }
                undoManager.registerUndo(withTarget: target) { redoTarget in
                    MainActor.assumeIsolated {
                        guard redoTarget.canEditAgenda else { return }
                        redoTarget.applyImportedItems(items, undoManager: undoManager)
                    }
                }
                undoManager.setActionName("Import Agenda")
            }
        }
        undoManager.setActionName("Import Agenda")
    }

    private func applyingDocument(_ doc: ScarecrowAgendaDocument, to base: ScarecrowAgendaState) -> ScarecrowAgendaState {
        var next = base
        next.items = doc.items
        next.plannedEnd = doc.plannedEnd
        next.wrapUp = ScarecrowAgendaWrapUp(
            reasonsFired: base.wrapUp.reasonsFired,
            uncovered: doc.uncoveredPriorityIDs(itemCoverage: base.itemCoverage),
            horizonLagSeconds: base.wrapUp.horizonLagSeconds
        )
        return next
    }

    private func applyAgendaMutation(_ mutation: ScarecrowAgendaMutation) {
        applyAgendaMutations([mutation])
    }

    private func applyAgendaMutations(_ mutations: [ScarecrowAgendaMutation]) {
        guard !mutations.isEmpty else { return }
        agendaNotice = nil
        let currentState = agenda ?? ScarecrowAgendaState(sessionID: annotationSessionID ?? "")
        let updatedDoc = mutations.reduce(currentState.document) { doc, op in op.apply(to: doc) }
        let nextState = applyingDocument(updatedDoc, to: currentState)

        if isRecordingForAgenda {
            agenda = nextState
            reconcileAgendaWrapUpAfterLocalMutation()
            guard supportsAgenda else { return }
            // Queue even while disconnected: the drain's own connection guard defers
            // sending, and reconnect restarts it, so the edit is not lost to a snapshot.
            pendingAgendaMutations.append(contentsOf: mutations)
            startAgendaDrainIfNeeded()
        } else if updatedDoc.isEmpty {
            stagedAgenda = nil
            agenda = nil
            deleteStagedAgendaFile()
        } else {
            stagedAgenda = updatedDoc
            stagedAgendaFlushFailed = false
            agenda = nextState
            writeStagedAgendaToDisk(updatedDoc)
        }
    }

    // MARK: - Incoming Events & Session Lifecycle

    public func applyAgenda(_ incoming: ScarecrowAgendaState) {
        if let current = annotationSessionID, !current.isEmpty, incoming.sessionID != current { return }
        if isAwaitingStaleAgendaSnapshot { staleAgendaSnapshotCandidate = incoming }

        let sameSession = agenda?.sessionID == incoming.sessionID
        let currentRevision = max(
            sameSession ? (agenda?.revision ?? 0) : 0,
            agendaServerState?.sessionID == incoming.sessionID ? (agendaServerState?.revision ?? 0) : 0
        )
        if sameSession && incoming.revision < currentRevision { return }

        if hasPendingAgendaMutation, let existing = agenda,
           existing.sessionID.isEmpty || existing.sessionID == incoming.sessionID {
            if !isAwaitingStaleAgendaSnapshot { agendaServerState = incoming }
            agenda = existing.updatingCoverageAndWrapUp(from: incoming)
            evaluateAgendaWrapUp()
            return
        }
        agendaServerState = incoming
        agenda = incoming
        evaluateAgendaWrapUp()
    }

    private func resetAgendaCoordinatorState() {
        agendaEpoch += 1
        agendaMutationTask?.cancel()
        agendaMutationTask = nil
        pendingAgendaMutations.removeAll()
        agendaServerState = nil
        agendaSnapshotRequestedSession = nil
        isAwaitingStaleAgendaSnapshot = false
        staleAgendaSnapshotCandidate = nil
    }

    func prepareAgendaForStart() {
        resetAgendaCoordinatorState()
        resetAgendaWrapUpSessionState()
        removedAgendaItem = nil
        agendaNotice = nil
        stagedAgendaFlushInFlight = false
        stagedAgendaFlushFailed = false
        agenda = stagedAgenda.map(ScarecrowAgendaState.init(staged:))
        recordingStartedForAgendaNotice()
    }

    func resetSessionAgendaTelemetry() {
        resetAgendaCoordinatorState()
        resetAgendaWrapUpSessionState()
        removedAgendaItem = nil
        agendaNotice = nil
        stagedAgendaFlushInFlight = false
        stagedAgendaFlushFailed = false
        if let staged = stagedAgenda, !Self.activeRuntimeStates.contains(runtimeState) {
            agenda = ScarecrowAgendaState(staged: staged)
        } else if !Self.activeRuntimeStates.contains(runtimeState) || stagedAgenda == nil {
            agenda = nil
        }
    }

    func agendaSessionChanged(to newSessionID: String) {
        guard agenda?.sessionID != newSessionID else { return }
        resetAgendaCoordinatorState()
        clearAgendaWrapUpPresentation()
        agenda = stagedAgenda.map(ScarecrowAgendaState.init(staged:))
    }

    func agendaConnectionLost() {
        agendaMutationTask?.cancel()
        agendaMutationTask = nil
        stagedAgendaFlushInFlight = false
        isAwaitingStaleAgendaSnapshot = false
        staleAgendaSnapshotCandidate = nil
        agendaSnapshotRequestedSession = nil
    }

    func reconcileActiveAgendaSession() {
        guard isRecordingForAgenda, connectionState == .connected,
              supportsAgenda, !startLifecycleLeaseActive else { return }
        if stagedAgenda != nil {
            flushStagedAgenda()
        } else if !requestAgendaSnapshot() {
            startAgendaDrainIfNeeded()
        }
    }

    /// Starts the mutation drain when edits are queued and nothing blocks sending.
    /// A staged agenda that is still unflushed defers the drain: the server has no
    /// document yet, so a send based on server state would overwrite the staged items.
    func startAgendaDrainIfNeeded() {
        guard agendaMutationTask == nil, !pendingAgendaMutations.isEmpty, stagedAgenda == nil,
              !stagedAgendaFlushInFlight, supportsAgenda, isRecordingForAgenda,
              connectionState == .connected else { return }
        agendaMutationTask = Task { @MainActor [weak self] in await self?.drainAgendaMutations() }
    }

    // MARK: - Bridge Transport

    /// Returns true when a snapshot request was started. Queued edits start draining
    /// once the reply lands, so they are based on the freshest server state.
    @discardableResult
    func requestAgendaSnapshot(force: Bool = false) -> Bool {
        guard supportsAgenda, isRecordingForAgenda, !startLifecycleLeaseActive,
              stagedAgenda == nil, let session = annotationSessionID, !session.isEmpty else { return false }
        guard force || agendaSnapshotRequestedSession != session else { return false }
        agendaSnapshotRequestedSession = session
        let epoch = agendaEpoch
        Task { @MainActor [weak self] in
            _ = try? await self?.sendAgendaSnapshot(sessionID: session)
            guard let self, epoch == self.agendaEpoch else { return }
            self.startAgendaDrainIfNeeded()
        }
        return true
    }

    @discardableResult
    func sendAgendaSnapshot(sessionID: String?) async throws -> ScarecrowRecordingDocumentResponse {
        let payload: [String: Any] = sessionID.flatMap { $0.isEmpty ? nil : ["session_id": $0] } ?? [:]
        return try await bridge.sendDocumentCommand(
            name: "agenda_snapshot", payload: payload, requestID: UUID().uuidString
        )
    }

    func flushStagedAgenda() {
        guard let staged = stagedAgenda, !stagedAgendaFlushInFlight, !stagedAgendaFlushFailed,
              !startLifecycleLeaseActive, isRecordingForAgenda,
              connectionState == .connected, supportsAgenda else { return }
        stagedAgendaFlushInFlight = true
        let epoch = agendaEpoch
        // `agenda` already includes queued edits, so this document captures them; they
        // are consumed on ack and must not be re-applied (togglePriority is not idempotent).
        let doc = agenda?.document ?? staged
        let capturedMutationCount = pendingAgendaMutations.count
        Task { @MainActor [weak self] in
            guard let self else { return }
            defer { self.stagedAgendaFlushInFlight = false }
            var retriesRemaining = 3
            while epoch == self.agendaEpoch, self.isRecordingForAgenda, self.connectionState == .connected {
                do {
                    let response = try await self.bridge.sendDocumentCommand(
                        name: "agenda_set", payload: ["document": doc.wireDictionary, "expected_revision": 0],
                        requestID: UUID().uuidString
                    )
                    guard epoch == self.agendaEpoch else { return }
                    if response.ok {
                        self.agendaNotice = nil
                        self.deleteStagedAgendaFile()
                        self.agendaSnapshotRequestedSession = self.annotationSessionID
                        self.adoptAgendaSetResponse(
                            response, sentDocument: doc, expectedRevision: 0,
                            consumedMutationCount: capturedMutationCount)
                        self.stagedAgendaFlushInFlight = false
                        self.startAgendaDrainIfNeeded()
                        return
                    }
                    if response.errorCode == "stale" { self.adoptServerAgendaAfterStaleFlush(); return }
                    if response.errorCode == "busy", retriesRemaining > 0 {
                        retriesRemaining -= 1; try? await Task.sleep(for: self.agendaBusyRetryDelay); continue
                    }
                    self.failStagedFlush(validation: response.errorCode == "document_validation")
                    return
                } catch {
                    guard epoch == self.agendaEpoch else { return }
                    let bridgeError = error as? ScarecrowBridgeClientError
                    if bridgeError?.isRecorderBusy == true, retriesRemaining > 0 {
                        retriesRemaining -= 1; try? await Task.sleep(for: self.agendaBusyRetryDelay); continue
                    }
                    if case .commandFailed(_, code: "stale") = bridgeError { self.adoptServerAgendaAfterStaleFlush(); return }
                    self.failStagedFlush(validation: bridgeError?.recorderErrorCode == .documentValidation)
                    return
                }
            }
        }
    }

    /// A flush that hit `stale` means the session already has an agenda (for example
    /// after a relaunch mid-recording). The server copy is authoritative: drop the
    /// staged copy so it cannot ride into the next recording, then fetch the server state.
    private func adoptServerAgendaAfterStaleFlush() {
        deleteStagedAgendaFile()
        stagedAgendaFlushInFlight = false
        stagedAgendaFlushFailed = false
        pendingAgendaMutations.removeAll()
        agendaNotice = nil
        agendaServerState = nil
        if let current = agenda { agenda = ScarecrowAgendaState(sessionID: current.sessionID) }
        requestAgendaSnapshot(force: true)
    }

    /// Terminal flush failure: latch it and tell the owner. The staged file stays, and
    /// the pane keeps showing those items, so a later Start never carries it unseen.
    private func failStagedFlush(validation: Bool) {
        stagedAgendaFlushFailed = true
        agendaNotice = validation ? Self.agendaFileUnreadableCopy : Self.agendaFlushFailedCopy
    }

    private func drainAgendaMutations() async {
        defer { agendaMutationTask = nil }
        let epoch = agendaEpoch
        while epoch == agendaEpoch, !pendingAgendaMutations.isEmpty, stagedAgenda == nil,
              isRecordingForAgenda, connectionState == .connected, supportsAgenda {
            let batch = pendingAgendaMutations
            let baseDoc = agendaServerState?.document ?? .empty
            let expectedRevision = agendaServerState?.revision ?? 0
            let targetDoc = batch.reduce(baseDoc) { doc, op in op.apply(to: doc) }
            do {
                let response = try await bridge.sendDocumentCommand(
                    name: "agenda_set",
                    payload: ["document": targetDoc.wireDictionary, "expected_revision": expectedRevision],
                    requestID: UUID().uuidString
                )
                guard epoch == agendaEpoch else { return }
                if response.ok {
                    agendaNotice = nil
                    adoptAgendaSetResponse(response, sentDocument: targetDoc,
                                           expectedRevision: expectedRevision, consumedMutationCount: batch.count)
                    continue
                }
                if response.errorCode == "stale" {
                    await recoverStaleAgendaMutations(epoch: epoch)
                    continue
                }
                handleAgendaSetError(code: response.errorCode, message: response.error)
                return
            } catch {
                guard epoch == agendaEpoch else { return }
                let bridgeError = error as? ScarecrowBridgeClientError
                if case .commandFailed(_, code: "stale") = bridgeError {
                    await recoverStaleAgendaMutations(epoch: epoch)
                    continue
                }
                handleAgendaSetError(code: bridgeError?.recorderErrorCode?.rawValue, message: error.localizedDescription)
                return
            }
        }
    }

    private func recoverStaleAgendaMutations(epoch: Int) async {
        isAwaitingStaleAgendaSnapshot = true
        staleAgendaSnapshotCandidate = nil
        let snapshotResponse: ScarecrowRecordingDocumentResponse
        do {
            snapshotResponse = try await sendAgendaSnapshot(sessionID: annotationSessionID)
        } catch {
            isAwaitingStaleAgendaSnapshot = false
            guard epoch == agendaEpoch else { return }
            failStaleRecovery(errorCode: (error as? ScarecrowBridgeClientError)?.recorderErrorCode?.rawValue)
            return
        }
        isAwaitingStaleAgendaSnapshot = false
        guard epoch == agendaEpoch, isRecordingForAgenda, connectionState == .connected else { return }

        let baseDoc: ScarecrowAgendaDocument
        let expectedRevision: Int
        if let candidate = staleAgendaSnapshotCandidate {
            staleAgendaSnapshotCandidate = nil
            agendaServerState = candidate
            baseDoc = candidate.document
            expectedRevision = candidate.revision
        } else if snapshotResponse.ok {
            let rev = recordingWireInteger(snapshotResponse.payloadDictionary["revision"]) ?? 0
            baseDoc = rev == 0 ? .empty : (agendaServerState?.document ?? .empty)
            expectedRevision = rev
        } else {
            failStaleRecovery(errorCode: snapshotResponse.errorCode)
            return
        }

        let batch = pendingAgendaMutations
        let reappliedDoc = batch.reduce(baseDoc) { doc, op in op.apply(to: doc) }
        if let existing = agenda { agenda = applyingDocument(reappliedDoc, to: existing) }

        do {
            let retryResponse = try await bridge.sendDocumentCommand(
                name: "agenda_set",
                payload: ["document": reappliedDoc.wireDictionary, "expected_revision": expectedRevision],
                requestID: UUID().uuidString
            )
            guard epoch == agendaEpoch else { return }
            if retryResponse.ok {
                agendaNotice = nil
                adoptAgendaSetResponse(retryResponse, sentDocument: reappliedDoc,
                                       expectedRevision: expectedRevision, consumedMutationCount: batch.count)
            } else {
                failStaleRecovery(errorCode: retryResponse.errorCode)
            }
        } catch {
            guard epoch == agendaEpoch else { return }
            failStaleRecovery(errorCode: (error as? ScarecrowBridgeClientError)?.recorderErrorCode?.rawValue)
        }
    }

    private func failStaleRecovery(errorCode: String?) {
        pendingAgendaMutations.removeAll()
        agendaNotice = errorCode == "document_validation" ? Self.agendaFileUnreadableCopy : Self.agendaStaleConflictCopy
    }

    private func adoptAgendaSetResponse(
        _ response: ScarecrowRecordingDocumentResponse,
        sentDocument: ScarecrowAgendaDocument,
        expectedRevision: Int,
        consumedMutationCount: Int
    ) {
        if consumedMutationCount > 0 {
            pendingAgendaMutations.removeFirst(min(consumedMutationCount, pendingAgendaMutations.count))
        }
        let acknowledged = ScarecrowAgendaState.decode(response.payloadDictionary) ?? ScarecrowAgendaState(
            sessionID: annotationSessionID ?? agenda?.sessionID ?? "",
            schema: ScarecrowAgendaState.schemaVersion,
            revision: expectedRevision + 1,
            plannedEnd: sentDocument.plannedEnd,
            coverage: agenda?.coverage ?? .off,
            horizonElapsed: agenda?.horizonElapsed ?? 0,
            currentItemID: agenda?.currentItemID,
            items: sentDocument.items,
            itemCoverage: agenda?.itemCoverage ?? [:],
            wrapUp: agenda?.wrapUp ?? .empty
        )
        agendaServerState = acknowledged
        if pendingAgendaMutations.isEmpty {
            agenda = acknowledged
        } else if let existing = agenda {
            agenda = existing.updatingCoverageAndWrapUp(from: acknowledged)
        }
        evaluateAgendaWrapUp()
    }

    private func handleAgendaSetError(code: String?, message: String?) {
        pendingAgendaMutations.removeAll()
        if code == "document_validation" {
            agendaNotice = Self.agendaFileUnreadableCopy
        } else {
            agendaNotice = (message?.isEmpty == false ? message : nil) ?? "Couldn't save agenda changes."
        }
    }
}
