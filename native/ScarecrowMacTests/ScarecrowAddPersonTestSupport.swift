import AppKit
import XCTest
@testable import ScarecrowMac

@MainActor
enum ScarecrowAddPersonTestSupport {
    static let sessionID = "synthetic-add-person-session"
    static let members = [
        ScarecrowRosterMember(id: "ls:1", name: "Avery", home: "mic", colorIndex: 1),
        ScarecrowRosterMember(id: "ls:2", name: "Blake", home: "sys", colorIndex: 2),
    ]
    static let placeholder = ScarecrowLiveSpeaker(
        id: "ls:voice:mic:3", name: "Speaker 3", isHuman: false, colorIndex: 7, isPlaceholder: true)

    static func snapshot(
        sessionID: String = "synthetic-add-person-session",
        roster: [ScarecrowRosterMember] = members,
        includePlaceholder: Bool = true
    ) -> ScarecrowLiveSpeakers {
        let memberSpeakers = roster.map(\.asSpeaker)
        let speakers = memberSpeakers + (includePlaceholder ? [placeholder] : [])
        return ScarecrowLiveSpeakers(
            sessionID: sessionID,
            speakers: speakers,
            assignments: ["line_0": includePlaceholder ? placeholder.id : (roster.first?.id ?? "")],
            roster: roster)
    }

    static func decodedSnapshot() throws -> ScarecrowLiveSpeakers {
        let rawMembers: [[String: Any]] = members.map {
            ["id": $0.id, "name": $0.name, "home": $0.home, "color_index": $0.colorIndex]
        }
        let rawSpeakers: [[String: Any]] = members.map {
            ["id": $0.id, "name": $0.name, "human": false, "color_index": $0.colorIndex, "roster": true]
        } + [["id": placeholder.id, "name": placeholder.name, "human": false,
             "color_index": placeholder.colorIndex, "placeholder": true, "roster": false]]
        return try ScarecrowLiveSpeakers.decode([
            "session_id": sessionID,
            "speakers": rawSpeakers,
            "assignments": ["line_0": placeholder.id],
            "roster": rawMembers,
        ])
    }

    static func model(_ bridge: FakeBridge, note: String? = nil) -> ScarecrowLocalRecorderViewModel {
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: FakeMicrophonePermission(granted: true))
        model.connectionState = .connected
        model.runtimeState = .recording
        model.annotationSessionID = sessionID
        model.liveSpeakers = snapshot()
        if let note {
            model.savedAnnotations = [.init(command: "speaker", text: note, elapsed: 1)]
        }
        return model
    }

    static func updateRoster(_ model: ScarecrowLocalRecorderViewModel, adding name: String) {
        let row = ScarecrowRosterMember(id: "ls:new", name: name, home: "sys", colorIndex: 3)
        model.applyLiveSpeakers(snapshot(roster: members + [row], includePlaceholder: true))
    }

    static func waitUntil(
        _ condition: @MainActor () -> Bool, timeout: Duration = .seconds(2)
    ) async -> Bool {
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: timeout)
        while clock.now < deadline {
            if condition() { return true }
            try? await Task.sleep(for: .milliseconds(10))
        }
        return condition()
    }
}

