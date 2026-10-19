import Foundation

extension ScarecrowSpeakerBlock {
    /// Groups turns, with annotations between them, into capture timeline items; one append per turn.
    struct Runs {
        private var items: [ScarecrowMacContentView.CaptureTimelineItem] = []
        private var open: ScarecrowSpeakerBlock?

        /// Appends to the open run unless `breaking` or the speaker changed.
        mutating func add(_ turn: ScarecrowSpeakerTurn, breaking: Bool = false) {
            if !breaking, open.map({ $0.canAppend(turn) }) == true {
                open?.append(turn)
            } else {
                close()
                open = ScarecrowSpeakerBlock(turn)
            }
        }

        /// An annotation ends the open run.
        mutating func add(_ annotation: ScarecrowMacSavedAnnotation) {
            close()
            items.append(.annotation(annotation))
        }

        mutating func finish() -> [ScarecrowMacContentView.CaptureTimelineItem] {
            close()
            return items
        }

        private mutating func close() {
            guard let block = open else { return }
            items.append(.block(block))
            open = nil
        }
    }
}
