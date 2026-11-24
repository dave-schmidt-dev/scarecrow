import CryptoKit
import Foundation
import ScarecrowShared

private struct ScarecrowJournalAnnotationOperation {
    let frame: Int64
    let sequence: Int64
    let manual: ScarecrowManualCommitAnchor?
    let command: ScarecrowSpokenCommandEffect?
}

extension ScarecrowCaptureJournal {
    /// Replaces catch-up transcript and command output in one durable commit.
    func applyCatchUp(
        generation: ScarecrowTranscriptReplayGeneration,
        isLegacy: Bool
    ) throws -> ScarecrowCaptureJournalState {
        let frameCount = generation.capturedSampleFrameCount
        let generationURL = generation.transcriptURL.standardizedFileURL
        let parentURL = audioURL.deletingLastPathComponent().standardizedFileURL
        guard state.isAudioClosed, frameCount >= 0,
              state.capturedSampleFrameCount == nil || frameCount == state.capturedSampleFrameCount,
              generation.audioURL.standardizedFileURL == audioURL.standardizedFileURL,
              generationURL.deletingLastPathComponent() == parentURL,
              generationURL.lastPathComponent.hasPrefix(".\(audioURL.lastPathComponent).catch-up."),
              generationURL.pathExtension == "jsonl" else {
            throw ScarecrowRecordingLibraryError.storage("catch-up audio identity or frame count changed")
        }

        let priorURL = state.replayTranscriptURL
        var next = state
        let priorCatchUpEffects = next.executedCommands.filter { $0.isCatchUp == true }
        let previousCatchUpIDs = Set(next.executedCommands.filter { $0.isCatchUp == true }.map(\.replayID))
        next.executedCommands.removeAll { $0.isCatchUp == true }
        next.executedCommandReplayIDs.subtract(previousCatchUpIDs)
        next.executedCommandReplayIDs = Set(next.executedCommandReplayIDs.filter {
            !$0.hasPrefix("catchup-command-")
        })
        next.acceptedEvents.removeAll {
            $0.metadata?[ScarecrowEventMetadataKey.annotationSourceID]?.hasPrefix("catchup-command-") == true
        }
        rebuildAnnotationValues(&next)

        var transcriptCount = 0
        try generation.forEachTranscript { transcript in
            guard let range = sampleRange(for: transcript, capturedFrames: frameCount) else { return }
            transcriptCount += 1
            guard !isLegacy,
                  let command = ScarecrowSpokenAnnotationCommand.parse(transcript.text) else { return }
            let commandIdentity = "\(range.startFrame):\(range.endFrame):\(command.name.rawValue):\(normalizedCommand(command.value))"
            let replayID = priorCatchUpEffects.first(where: {
                sameCommand($0, command) && rangesDescribeSameUtterance(
                    range.startFrame..<max(range.startFrame + 1, range.endFrame),
                    $0.startFrame..<max($0.startFrame + 1, $0.endFrame))
            })?.replayID ?? "catchup-command-\(Self.stableDigest(commandIdentity))"
            next.executedCommandReplayIDs.insert(replayID)
            let action = manualActionName(for: command.name)
            guard !next.manualAnchors.contains(where: { $0.action == action && $0.audioFrame >= range.startFrame }),
                  !next.executedCommands.contains(where: {
                      sameCommand($0, command) && rangesDescribeSameUtterance(
                          range.startFrame..<max(range.startFrame + 1, range.endFrame),
                          $0.startFrame..<max($0.startFrame + 1, $0.endFrame))
                  }) else { return }

            next.nextCommitSequence += 1
            next.executedCommands.append(.init(
                replayID: replayID,
                name: command.name.rawValue,
                value: command.value,
                startFrame: range.startFrame,
                endFrame: range.endFrame,
                commitSequence: next.nextCommitSequence,
                timestamp: state.createdAt.addingTimeInterval(transcript.startSeconds),
                isCatchUp: true))
        }
        guard transcriptCount == generation.transcriptCount else {
            throw ScarecrowRecordingLibraryError.storage("catch-up transcript generation changed")
        }

        rebuildAnnotationValues(&next)
        for effect in next.executedCommands.filter({ $0.isCatchUp == true }).sorted(by: commandOrder) {
            guard let name = ScarecrowSpokenAnnotationName(rawValue: effect.name) else { continue }
            let command = ScarecrowSpokenAnnotationCommand(name: name, value: effect.value)
            apply(command, timestamp: effect.timestamp,
                  sourceID: "catchup-command-\(Self.stableDigest(effect.replayID))",
                  sequence: effect.commitSequence, updateValues: false, to: &next)
        }

        next.replayTranscriptURL = generationURL
        next.replayTranscriptSessionID = sessionID
        next.replayTranscriptDigest = try digest(of: generationURL)
        next.replayTranscriptCount = transcriptCount
        next.capturedSampleFrameCount = frameCount
        next.uncoveredSampleRanges = []
        try commit(next)
        if let priorURL, priorURL != generationURL,
           FileManager.default.fileExists(atPath: priorURL.path) {
            try durability.remove(priorURL)
        }
        return state
    }

    /// Streams one validated transcript generation into the final sidecar list.
    func appendCatchUpTranscriptEvents(into events: inout [ScarecrowSessionEvent]) throws {
        guard let transcriptURL = state.replayTranscriptURL,
              let expectedDigest = state.replayTranscriptDigest,
              let expectedCount = state.replayTranscriptCount,
              state.replayTranscriptSessionID == sessionID,
              let frameCount = state.capturedSampleFrameCount else { return }
        guard transcriptURL.standardizedFileURL.deletingLastPathComponent()
                == audioURL.deletingLastPathComponent().standardizedFileURL,
              transcriptURL.lastPathComponent.hasPrefix(".\(audioURL.lastPathComponent).catch-up."),
              transcriptURL.pathExtension == "jsonl",
              try digest(of: transcriptURL) == expectedDigest else {
            throw ScarecrowRecordingLibraryError.storage("saved catch-up generation failed integrity checks")
        }
        let generation = ScarecrowTranscriptReplayGeneration(
            audioURL: audioURL,
            transcriptURL: transcriptURL,
            capturedSampleFrameCount: frameCount,
            transcriptCount: expectedCount,
            maximumBufferedTranscriptCount: 1,
            sha256: expectedDigest)
        let liveRanges = events.compactMap { $0.kind == .transcriptSegment ? sampleRange(for: $0) : nil }
        var sequence = events.compactMap {
            $0.metadata?[ScarecrowEventMetadataKey.commitSequence].flatMap(Int64.init)
        }.max() ?? 0
        try generation.forEachTranscript { transcript in
            guard let range = sampleRange(for: transcript, capturedFrames: frameCount),
                  !liveRanges.contains(where: { rangesDescribeSameUtterance($0, range) }) else { return }
            sequence += 1
            let startMS = range.startFrame / 16
            let endMS = range.endFrame / 16
            events.append(.transcriptSegment(
                text: transcript.text,
                rangeStartMilliseconds: startMS,
                rangeEndMilliseconds: endMS,
                captureOffsetMilliseconds: startMS,
                commitSequence: sequence,
                sourceID: "file-catch-up",
                wavFrameTimelineVersion: 1,
                timestamp: state.createdAt.addingTimeInterval(transcript.startSeconds),
                id: "catchup-\(Self.stableDigest("\(range.startFrame):\(range.endFrame):\(transcript.text)"))"))
        }
    }

    private func rebuildAnnotationValues(_ candidate: inout ScarecrowCaptureJournalState) {
        candidate.acceptedAnnotationValues = candidate.legacyBaseAnnotationValues ?? [:]
        candidate.acceptedTitle = candidate.legacyBaseTitle
        candidate.acceptedDetails = candidate.legacyBaseDetails
        let operations = candidate.manualAnchors.map {
            ScarecrowJournalAnnotationOperation(frame: $0.audioFrame, sequence: $0.commitSequence,
                                                manual: $0, command: nil)
        } + candidate.executedCommands.map {
            ScarecrowJournalAnnotationOperation(frame: $0.startFrame, sequence: $0.commitSequence,
                                                manual: nil, command: $0)
        }
        for operation in operations.sorted(by: operationOrder) {
            if let manual = operation.manual {
                if manual.action == "title" {
                    candidate.acceptedTitle = manual.value
                } else {
                    candidate.acceptedAnnotationValues[manual.action] = manual.value
                    if manual.action == ScarecrowAnnotationAction.note.rawValue {
                        candidate.acceptedDetails = manual.value
                    }
                }
            } else if let effect = operation.command,
                      let name = ScarecrowSpokenAnnotationName(rawValue: effect.name) {
                apply(.init(name: name, value: effect.value), timestamp: effect.timestamp,
                      appendEvents: false, to: &candidate)
            }
        }
    }

    private func sameCommand(_ effect: ScarecrowSpokenCommandEffect,
                             _ command: ScarecrowSpokenAnnotationCommand) -> Bool {
        effect.name == command.name.rawValue && normalizedCommand(effect.value) == normalizedCommand(command.value)
    }

    private func manualActionName(for name: ScarecrowSpokenAnnotationName) -> String {
        switch name {
        case .speakers: ScarecrowAnnotationAction.speaker.rawValue
        case .context: ScarecrowAnnotationAction.context.rawValue
        case .task: ScarecrowAnnotationAction.task.rawValue
        case .note: ScarecrowAnnotationAction.note.rawValue
        case .title: "title"
        }
    }

    private func operationOrder(_ left: ScarecrowJournalAnnotationOperation,
                                _ right: ScarecrowJournalAnnotationOperation) -> Bool {
        left.frame == right.frame ? left.sequence < right.sequence : left.frame < right.frame
    }

    private func commandOrder(_ left: ScarecrowSpokenCommandEffect,
                              _ right: ScarecrowSpokenCommandEffect) -> Bool {
        left.startFrame == right.startFrame
            ? left.commitSequence < right.commitSequence
            : left.startFrame < right.startFrame
    }

    private func sampleRange(for event: ScarecrowSessionEvent) -> ScarecrowCaptureSampleRange? {
        guard let metadata = event.metadata,
              let start = metadata[ScarecrowEventMetadataKey.rangeStartMilliseconds].flatMap(Int64.init),
              let end = metadata[ScarecrowEventMetadataKey.rangeEndMilliseconds].flatMap(Int64.init),
              start >= 0, end >= start else { return nil }
        return .init(startFrame: start * 16, endFrame: end * 16)
    }

    private func sampleRange(for transcript: ScarecrowSpeechTranscript,
                             capturedFrames: Int64) -> ScarecrowCaptureSampleRange? {
        guard transcript.startSeconds.isFinite, transcript.endSeconds.isFinite,
              transcript.startSeconds >= 0, transcript.endSeconds >= transcript.startSeconds else { return nil }
        let start = Int64((transcript.startSeconds * 16_000).rounded())
        let end = Int64((transcript.endSeconds * 16_000).rounded())
        guard start >= 0, end <= capturedFrames, end >= start else { return nil }
        return .init(startFrame: start, endFrame: end)
    }

    private func rangesDescribeSameUtterance(_ left: ScarecrowCaptureSampleRange,
                                             _ right: ScarecrowCaptureSampleRange) -> Bool {
        let overlap = max(0, min(left.endFrame, right.endFrame) - max(left.startFrame, right.startFrame))
        let shorter = max(1, min(left.endFrame - left.startFrame, right.endFrame - right.startFrame))
        return Double(overlap) / Double(shorter) >= 0.5
    }

    private func rangesDescribeSameUtterance(_ left: Range<Int64>, _ right: Range<Int64>) -> Bool {
        let overlap = max(0, min(left.upperBound, right.upperBound) - max(left.lowerBound, right.lowerBound))
        let shorter = max(1, min(left.upperBound - left.lowerBound, right.upperBound - right.lowerBound))
        return Double(overlap) / Double(shorter) >= 0.5
    }

    private func digest(of url: URL) throws -> String {
        let handle = try FileHandle(forReadingFrom: url)
        defer { try? handle.close() }
        var hasher = SHA256()
        while let chunk = try handle.read(upToCount: 32_768), !chunk.isEmpty { hasher.update(data: chunk) }
        return hasher.finalize().map { String(format: "%02x", $0) }.joined()
    }
}
