import AVFoundation
import Combine
import CryptoKit
import Foundation
import ScarecrowShared
import SwiftUI
import UIKit

extension ScarecrowiOSViewModel {
    func scheduleElapsedTicker() {
        elapsedTickerTask?.cancel()
        elapsedTickerTask = Task { [weak self] in
            do {
                while !Task.isCancelled {
                    try await Task.sleep(for: .milliseconds(100))
                    guard !Task.isCancelled else { return }
                    await self?.updateElapsedTime()
                }
            } catch {
                return
            }
        }
    }

    private func updateElapsedTime() {
        guard captureState == .recording else { return }
        elapsedSeconds = activeElapsedSeconds(at: dateProvider())
    }

    func activeElapsedSeconds(at date: Date) -> TimeInterval {
        guard let activeSegmentStartedAt else { return accumulatedActiveSeconds }
        return accumulatedActiveSeconds + max(0, date.timeIntervalSince(activeSegmentStartedAt))
    }

    func enqueueDelivery(_ pending: PendingUpload) {
        if case .uploading(let activeSessionID) = deliveryState, activeSessionID == pending.sessionID { return }
        let operationGeneration = beginDeliveryOperation(sessionID: pending.sessionID)
        pendingUploads[pending.sessionID] = pending
        pendingUploadOperationGenerations[pending.sessionID] = operationGeneration
        errorMessage = nil
        canRetry = false
        Task { [weak self] in
            await self?.upload(pending, operationGeneration: operationGeneration)
        }
    }

    func beginDeliveryOperation(sessionID: String) -> Int {
        deliveryOperationGeneration += 1
        deliveryState = .uploading(sessionID: sessionID)
        return deliveryOperationGeneration
    }

    func invalidateDeliveryPresentation() {
        deliveryOperationGeneration += 1
        if case .uploading = deliveryState {
            deliveryState = .idle
            progress = nil
            errorMessage = nil
            canRetry = false
        }
    }

    func isCurrentDeliveryOperation(_ generation: Int) -> Bool {
        generation == deliveryOperationGeneration
    }

    private func upload(_ pending: PendingUpload, operationGeneration: Int) async {
        let progressStream = AsyncStream.makeStream(of: ScarecrowProgress.self)
        let progressConsumer = Task { @MainActor [weak self] in
            for await update in progressStream.stream {
                guard self?.isCurrentDeliveryOperation(operationGeneration) == true else { continue }
                self?.progress = update
            }
        }
        do {
            let result = try await backgroundTasks.runDelivery(named: "Scarecrow delivery") { [uploader] in
                try await uploader.upload(
                    sessionID: pending.sessionID,
                    createdAt: pending.createdAt,
                    audioURL: pending.audioURL,
                    manifestURL: pending.manifestURL,
                    byteCount: pending.byteCount,
                    audioSHA256: pending.audioSHA256,
                    onProgress: { update in
                        progressStream.continuation.yield(update)
                    })
            }
            progressStream.continuation.finish()
            await progressConsumer.value
            if pendingUploadOperationGenerations[pending.sessionID] == operationGeneration {
                pendingUploads[pending.sessionID] = nil
                pendingUploadOperationGenerations[pending.sessionID] = nil
            }
            guard isCurrentDeliveryOperation(operationGeneration) else {
                await refreshRecordings()
                return
            }
            if progress?.phase != .complete {
                progress = .init(phase: .complete, message: "Delivery complete", fraction: 1)
            }
            deliveryState = .success(sessionID: result.sessionID)
            if annotationDraftSessionID == pending.sessionID {
                clearAnnotationDrafts()
            }
            await refreshRecordings()
        } catch ScarecrowOutboxError.duplicatePublication(_) {
            progressStream.continuation.finish()
            await progressConsumer.value
            guard isCurrentDeliveryOperation(operationGeneration) else { return }
            invalidateDeliveryPresentation()
            canRetry = true
            await refreshRecordings()
        } catch {
            progressStream.continuation.finish()
            await progressConsumer.value
            let retryable = Self.isRetryable(error)
            if !retryable, pendingUploadOperationGenerations[pending.sessionID] == operationGeneration {
                // A Mac rejection is terminal; "Try again" must not resend it.
                pendingUploads[pending.sessionID] = nil
                pendingUploadOperationGenerations[pending.sessionID] = nil
            }
            guard isCurrentDeliveryOperation(operationGeneration) else {
                await refreshRecordings()
                return
            }
            showDeliveryFailure(
                "Upload failed: \(error.localizedDescription)",
                sessionID: pending.sessionID,
                retry: retryable)
            await refreshRecordings()
        }
    }

    func makeEventsAsset(
        startedAt: Date,
        stoppedAt: Date,
        closeOutcome: ScarecrowSpeechCloseOutcome,
        journal: ScarecrowCaptureJournal? = nil,
        acceptedEvents: [ScarecrowSessionEvent]? = nil
    ) throws -> ScarecrowEventsAsset {
        let sourceEvents = acceptedEvents ?? journal?.state.events ?? acceptedCaptureEvents
        let preservesLegacyEvents = journal?.state.isLegacyProvenance == true
        let hasStartEvent = sourceEvents.contains { $0.kind == .lifecycle && $0.lifecycleEvent == "recording_started" }
        let hasStopEvent = sourceEvents.contains { $0.kind == .lifecycle && $0.lifecycleEvent == "recording_stopped" }
        var events = preservesLegacyEvents && hasStartEvent
            ? sourceEvents.filter { $0.kind == .lifecycle && $0.lifecycleEvent == "recording_started" }
            : [.lifecycle(event: "recording_started", timestamp: startedAt)]
        var transcriptEvents = preservesLegacyEvents
            ? sourceEvents.filter { $0.kind == .transcriptSegment }
            : materializedTranscriptEvents(from: sourceEvents)
        try journal?.appendCatchUpTranscriptEvents(into: &transcriptEvents)
        if !preservesLegacyEvents {
            transcriptEvents.sort { left, right in
                let leftStart = transcriptRange(of: left)?.lowerBound ?? 0
                let rightStart = transcriptRange(of: right)?.lowerBound ?? 0
                if leftStart != rightStart { return leftStart < rightStart }
                return commitSequence(of: left) < commitSequence(of: right)
            }
        }
        events.append(contentsOf: transcriptEvents)
        events.append(contentsOf: sourceEvents.filter { event in
            guard event.kind != .transcriptSegment else { return false }
            if event.kind == .lifecycle {
                if event.lifecycleEvent == "recording_started" { return false }
                if event.lifecycleEvent == "recording_stopped" { return preservesLegacyEvents }
                if event.lifecycleEvent == "transcript_coverage_gap" {
                    return preservesLegacyEvents
                }
            }
            return true
        })
        events.append(contentsOf: transcriptCoverageGapEvents(closeOutcome, timestamp: stoppedAt))
        if !preservesLegacyEvents || !hasStopEvent {
            events.append(.lifecycle(event: "recording_stopped", timestamp: stoppedAt))
        }
        return ScarecrowEventsAsset(events: events)
    }

    private func materializedTranscriptEvents(from sourceEvents: [ScarecrowSessionEvent]) -> [ScarecrowSessionEvent] {
        sourceEvents
            .filter { $0.kind == .transcriptSegment }
            .sorted { commitSequence(of: $0) < commitSequence(of: $1) }
            .reduce(into: [ScarecrowSessionEvent]()) { materialized, event in
                guard let range = transcriptRange(of: event) else { return }
                materialized.removeAll { prior in
                    guard let priorRange = transcriptRange(of: prior) else { return false }
                    return priorRange.lowerBound < range.upperBound && range.lowerBound < priorRange.upperBound
                }
                materialized.append(event)
            }
            .sorted {
                let left = transcriptRange(of: $0)?.lowerBound ?? 0
                let right = transcriptRange(of: $1)?.lowerBound ?? 0
                return left == right ? commitSequence(of: $0) < commitSequence(of: $1) : left < right
            }
    }

    private func transcriptRange(of event: ScarecrowSessionEvent) -> Range<Int64>? {
        guard let metadata = event.metadata,
              let start = metadata[ScarecrowEventMetadataKey.rangeStartMilliseconds].flatMap(Int64.init),
              let end = metadata[ScarecrowEventMetadataKey.rangeEndMilliseconds].flatMap(Int64.init),
              end >= start else { return nil }
        return start..<end
    }

    func commitSequence(of event: ScarecrowSessionEvent) -> Int64 {
        event.metadata?[ScarecrowEventMetadataKey.commitSequence].flatMap(Int64.init) ?? 0
    }

    private func transcriptCoverageGapEvents(
        _ outcome: ScarecrowSpeechCloseOutcome,
        timestamp: Date
    ) -> [ScarecrowSessionEvent] {
        guard let coverage = outcome.audioCoverage else { return [] }
        let base = max(0, outcome.preResumeCaptureOffsetSeconds ?? 0)
        let covered = coverage.coveredAudioRange
        let totalEnd = max(base, covered?.endSeconds ?? 0, coverage.uncoveredAudioRange?.endSeconds ?? 0)
        guard totalEnd > 0 else { return [] }
        let coveredStart = max(0, covered?.startSeconds ?? totalEnd)
        let coveredEnd = min(totalEnd, max(coveredStart, covered?.endSeconds ?? coveredStart))
        let gaps: [ScarecrowSpeechAudioRange]
        if covered != nil {
            gaps = [
                coveredStart > 0 ? .init(startSeconds: 0, endSeconds: coveredStart) : nil,
                coveredEnd < totalEnd ? .init(startSeconds: coveredEnd, endSeconds: totalEnd) : nil,
            ].compactMap { $0 }
        } else {
            gaps = [.init(startSeconds: 0, endSeconds: totalEnd)]
        }
        return gaps.filter { $0.endSeconds > $0.startSeconds }.map { gap in
            .lifecycle(
                event: "transcript_coverage_gap",
                metadata: [
                    ScarecrowEventMetadataKey.rangeStartMilliseconds: String(Int64((gap.startSeconds * 1_000).rounded())),
                    ScarecrowEventMetadataKey.rangeEndMilliseconds: String(Int64((gap.endSeconds * 1_000).rounded())),
                ],
                timestamp: timestamp)
        }
    }

    private func clearAnnotationDrafts() {
        annotationNotes = ""
        annotationContext = ""
        annotationTasks = ""
        annotationSpeakerHints = ""
        recordingName = ""
        lastSpokenCommandConfirmation = nil
        appliedSpokenCommandTranscriptIDs = []
        annotationDraftSessionID = nil
    }

    func nonemptyLines(_ value: String) -> [String] {
        value.split(whereSeparator: \.isNewline)
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
    }

    func showCaptureFailure(_ message: String, retry: Bool) {
        errorMessage = message
        canRetry = retry
        captureState = .failure(message: message)
    }

    func showDeliveryFailure(_ message: String, sessionID: String?, retry: Bool) {
        errorMessage = message
        canRetry = retry
        deliveryState = .failure(sessionID: sessionID, message: message)
    }

    func clearFailure() {
        errorMessage = nil
        canRetry = false
        captureState = .idle
    }
}
