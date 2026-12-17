import SwiftUI
import XCTest
@testable import ScarecrowMac

/// Quick-add: eligibility truth table, add-then-organization sequence, and toast outcomes.
@MainActor
final class ScarecrowQuickAddParticipantTests: XCTestCase {
    // MARK: Eligibility

    private static func snapshot(
        roster: [ScarecrowRosterMember] = ScarecrowAddPersonTestSupport.members,
        extra: [ScarecrowLiveSpeaker] = []
    ) -> ScarecrowLiveSpeakers {
        ScarecrowLiveSpeakers(
            sessionID: ScarecrowAddPersonTestSupport.sessionID,
            speakers: roster.map(\.asSpeaker) + extra, assignments: [:], roster: roster)
    }

    private static let casey = ScarecrowLiveSpeaker(id: "ls:5", name: "Casey Jones", isHuman: false, colorIndex: 4)

    private static func turn(
        _ name: String = "Casey Jones", id: String? = "ls:5", parent: String? = nil, source: String? = "sys"
    ) -> ScarecrowSpeakerTurn {
        ScarecrowSpeakerTurn(id: "line_1", elapsed: 3, source: source, text: "Hi", speakerID: id,
                             speakerName: name, parentEntryID: parent)
    }

    func testEligibilityTruthTable() {
        let live = Self.snapshot(extra: [Self.casey])
        func eligible(_ turn: ScarecrowSpeakerTurn, _ snapshot: ScarecrowLiveSpeakers? = live,
                      canAnnotate: Bool = true) -> Bool {
            ScarecrowQuickAddParticipant.isEligible(turn: turn, snapshot: snapshot, canAnnotate: canAnnotate)
        }
        XCTAssertTrue(eligible(Self.turn()))
        XCTAssertFalse(eligible(Self.turn(), canAnnotate: false), "not recording")
        XCTAssertFalse(eligible(Self.turn(), nil), "no snapshot")
        XCTAssertTrue(eligible(Self.turn(), Self.snapshot(roster: [], extra: [Self.casey])), "empty Participants list")
        XCTAssertFalse(eligible(Self.turn("Avery", id: "ls:1")), "member by id")
        XCTAssertFalse(eligible(Self.turn("  aVERY ", id: "ls:5")), "member by name, case and spacing")
        XCTAssertFalse(eligible(Self.turn("Voice 2", id: "ls:5")), "placeholder name")
        XCTAssertFalse(eligible(Self.turn("Speaker 3")), "placeholder name")
        XCTAssertFalse(eligible(Self.turn(parent: "line_0")), "split part")
        XCTAssertFalse(eligible(Self.turn(id: nil)), "no speaker id")
        XCTAssertFalse(eligible(Self.turn(id: "ls:unknown:ab")), "unknown voice")
        XCTAssertFalse(eligible(Self.turn(id: "ls:9")), "speaker missing from snapshot")
        let flagged: [ScarecrowLiveSpeaker] = [
            .init(id: "ls:5", name: "Casey Jones", isHuman: false, colorIndex: 4, isProvisional: true),
            .init(id: "ls:5", name: "Casey Jones", isHuman: false, colorIndex: 4, isPlaceholder: true),
            .init(id: "ls:5", name: "Casey Jones", isHuman: false, colorIndex: 4, isDefault: true),
            .init(id: "ls:5", name: "Casey Jones", isHuman: false, colorIndex: 4, isConfigured: true),
        ]
        for speaker in flagged {
            XCTAssertFalse(eligible(Self.turn(), Self.snapshot(extra: [speaker])), "\(speaker)")
        }
    }

    // MARK: Sequence

    private final class Wire {
        var recall: (@MainActor ([String: Any]) throws -> ScarecrowRecordingDocumentResponse)?
        var ops: [String] = []
        var metadataEnvelopes: [[String: Any]] = []
        var failMetadata = false
        var startsEmpty = false
        /// Avery already has an organization saved in this recording.
        var averyOrganization = false
    }

    private func makeModel(_ wire: Wire, bridge: FakeBridge) -> ScarecrowLocalRecorderViewModel {
        let model = ScarecrowAddPersonTestSupport.model(bridge, note: wire.startsEmpty ? nil : "mic:\"Avery\" sys:\"Blake\"")
        model.toasts.duration = .seconds(30)
        if wire.startsEmpty { model.liveSpeakers = Self.snapshot(roster: [], extra: [Self.casey]) }
        bridge.beforeCommandReturns = { command in
            guard command == "annotation_update" || command == "speaker" else { return }
            if wire.startsEmpty {
                let member = ScarecrowRosterMember(id: "ls:3", name: "Casey Jones", home: "sys", colorIndex: 3)
                model.applyLiveSpeakers(Self.snapshot(roster: [member], extra: [Self.casey]))
            } else {
                ScarecrowAddPersonTestSupport.updateRoster(model, adding: "Casey Jones")
            }
        }
        bridge.documentOperation = { name, payload, requestID in
            let op = payload["op"] as? String ?? ""
            wire.ops.append(op)
            func reply(_ result: [String: Any], ok: Bool = true) throws -> ScarecrowRecordingDocumentResponse {
                .init(requestID: requestID, command: name, ok: ok, state: "recording",
                      payloadData: try JSONSerialization.data(withJSONObject: result))
            }
            switch op {
            case "recall_organization":
                guard let recall = wire.recall else { throw ScarecrowBridgeClientError.unsupportedDocuments }
                return try recall(payload)
            case "snapshot":
                return try reply([
                    "participant_metadata_context": ["version": 1, "note_sha256": String(repeating: "a", count: 64),
                                                     "roster_revision": "r1"],
                    "roster": (wire.startsEmpty ? [] : [["id": "ls:1", "name": "Avery", "home": "mic"],
                               ["id": "ls:2", "name": "Blake", "home": "sys"]])
                        + [["id": "ls:3", "name": "Casey Jones", "home": "sys"]],
                    "participant_metadata": wire.averyOrganization ? [
                        "version": 1, "note_sha256": String(repeating: "a", count: 64), "roster_revision": "r1",
                        "participants": [["participant_id": "6f1c2c1e-0000-4000-8000-000000000001", "revision": 0,
                                          "member_id": "ls:1", "name": "Avery", "home": "mic",
                                          "organization": "Globex", "organizationRole": "internal"]]] as [String: Any]
                        : NSNull()])
            default:
                wire.metadataEnvelopes.append(payload["metadata"] as? [String: Any] ?? [:])
                if wire.failMetadata { throw ScarecrowBridgeClientError.commandFailed("refused") }
                return try reply([:])
            }
        }
        return model
    }

    private func found(_ org: String, _ role: String) -> @MainActor ([String: Any]) throws -> ScarecrowRecordingDocumentResponse {
        { _ in .init(requestID: "r", command: "live_speaker_op", ok: true, state: "recording",
                     payloadData: try JSONSerialization.data(withJSONObject: [
                        "found": true, "organization": org, "organizationRole": role,
                        "recording_key": "k", "complete": true] as [String: Any])) }
    }

    private func quickAdd(_ model: ScarecrowLocalRecorderViewModel) async {
        if !model.liveSpeakers!.roster.isEmpty { model.applyLiveSpeakers(Self.snapshot(extra: [Self.casey])) }
        await model.quickAddParticipant(from: Self.turn(), recallTimeout: .milliseconds(500))
    }

    func testFoundOrganizationIsSavedWithItsRole() async throws {
        let wire = Wire(); let bridge = FakeBridge()
        let model = makeModel(wire, bridge: bridge)
        wire.recall = found("Acme", "external")
        await quickAdd(model)
        XCTAssertEqual(wire.ops, ["snapshot", "recall_organization", "snapshot", "participant_metadata"])
        let envelope = try XCTUnwrap(ScarecrowParticipantMetadataEnvelope.decode(try XCTUnwrap(wire.metadataEnvelopes.first)))
        let casey = try XCTUnwrap(envelope.participants.first { $0.name == "Casey Jones" })
        XCTAssertEqual(casey.memberID, "ls:3")
        XCTAssertEqual(casey.organization, "Acme")
        XCTAssertEqual(casey.organizationRole, .external)
        XCTAssertEqual(model.toasts.current?.text, "Speaker added to participants")
        XCTAssertEqual(model.toasts.current?.style, .success)
        XCTAssertNil(model.errorMessage)
    }

    func testEmptyRosterQuickAddCreatesNoteThenSavesOrganization() async throws {
        let wire = Wire(); wire.startsEmpty = true
        let bridge = FakeBridge()
        let model = makeModel(wire, bridge: bridge)
        XCTAssertTrue(model.liveSpeakers?.roster.isEmpty == true)
        XCTAssertTrue(model.isQuickAddEligible(Self.turn()))
        wire.recall = found("Acme", "internal")
        await quickAdd(model)
        let create = try XCTUnwrap(bridge.commands.first { $0.name == "speaker" })
        XCTAssertEqual(create.payload["text"], "sys:\"Casey Jones\"")
        XCTAssertEqual(wire.ops, ["recall_organization", "snapshot", "participant_metadata"])
        let envelope = try XCTUnwrap(ScarecrowParticipantMetadataEnvelope.decode(try XCTUnwrap(wire.metadataEnvelopes.first)))
        XCTAssertEqual(envelope.participants.map(\.organization), ["Acme"])
        XCTAssertEqual(envelope.participants.map(\.organizationRole), [.internal])
        XCTAssertEqual(model.toasts.current?.text, "Speaker added to participants")
        XCTAssertEqual(model.toasts.current?.style, .success)
    }

    func testPopoverAddStillRequiresActiveRoster() async {
        let model = ScarecrowAddPersonTestSupport.model(FakeBridge())
        model.liveSpeakers = Self.snapshot(roster: [], extra: [Self.casey])
        do {
            _ = try await model.addParticipant(name: "Casey Jones", source: "sys", rosterTimeout: .milliseconds(50))
            XCTFail("An empty roster must keep the popover add refused")
        } catch let error as ScarecrowBridgeClientError {
            guard case .commandFailed(_, code: "roster_unavailable") = error else { return XCTFail("\(error)") }
        } catch { XCTFail("\(error)") }
    }

    func testNotFoundAddsWithoutOrganization() async {
        let wire = Wire(); let bridge = FakeBridge()
        let model = makeModel(wire, bridge: bridge)
        wire.recall = { _ in .init(requestID: "r", command: "live_speaker_op", ok: true, state: "recording",
                                   payloadData: Data(#"{"found":false}"#.utf8)) }
        await quickAdd(model)
        XCTAssertEqual(wire.ops, ["snapshot", "recall_organization"])
        XCTAssertEqual(model.toasts.current?.text, "Speaker added to participants")
        XCTAssertNil(model.errorMessage)
    }

    func testQuickAddKeepsOtherParticipantsOrganizations() async throws {
        let wire = Wire(); wire.averyOrganization = true
        let bridge = FakeBridge()
        let model = makeModel(wire, bridge: bridge)
        wire.recall = { _ in .init(requestID: "r", command: "live_speaker_op", ok: true, state: "recording",
                                   payloadData: try JSONSerialization.data(withJSONObject: ["found": false])) }
        await quickAdd(model)
        let envelope = try XCTUnwrap(ScarecrowParticipantMetadataEnvelope.decode(try XCTUnwrap(wire.metadataEnvelopes.first)))
        let avery = try XCTUnwrap(envelope.participants.first { $0.name == "Avery" })
        XCTAssertEqual(avery.organization, "Globex")
        XCTAssertEqual(avery.organizationRole, .internal)
        XCTAssertEqual(envelope.participants.first { $0.name == "Casey Jones" }?.organization, "")
        XCTAssertEqual(model.toasts.current?.text, "Speaker added to participants")
    }

    func testRenamedSpeakerIsNotEligibleUnderItsOldName() {
        let renamed = ScarecrowLiveSpeaker(id: "ls:5", name: "Dana Smith", isHuman: false, colorIndex: 4)
        XCTAssertFalse(ScarecrowQuickAddParticipant.isEligible(
            turn: Self.turn(), snapshot: Self.snapshot(extra: [renamed]), canAnnotate: true))
    }

    func testRecallFailureUnsupportedAndTimeoutStillSucceed() async {
        for mode in ["throws", "unsupported", "timeout"] {
            let wire = Wire(); let bridge = FakeBridge()
            let model = makeModel(wire, bridge: bridge)
            switch mode {
            case "throws": wire.recall = { _ in throw ScarecrowBridgeClientError.commandFailed("boom") }
            case "unsupported": wire.recall = nil
            default: bridge.holdRecallOrganization = true
            }
            await quickAdd(model)
            XCTAssertEqual(model.toasts.current?.text, "Speaker added to participants", mode)
            XCTAssertEqual(model.toasts.current?.style, .success, mode)
            XCTAssertNil(model.errorMessage, mode)
            XCTAssertFalse(wire.ops.contains("participant_metadata"), mode)
        }
    }

    func testOrganizationSaveFailureIsPartialSuccessWithoutBanner() async {
        let wire = Wire(); let bridge = FakeBridge()
        let model = makeModel(wire, bridge: bridge)
        wire.recall = found("Acme", "internal"); wire.failMetadata = true
        await quickAdd(model)
        XCTAssertEqual(model.toasts.current?.text, "Speaker added to participants. Organization not saved.")
        XCTAssertEqual(model.toasts.current?.style, .warning)
        XCTAssertNil(model.errorMessage)
    }

    func testAddFailureShowsErrorToast() async {
        let wire = Wire(); let bridge = FakeBridge()
        let model = makeModel(wire, bridge: bridge)
        bridge.commandErrors["annotation_update"] = ScarecrowBridgeClientError.commandFailed("refused")
        await quickAdd(model)
        XCTAssertEqual(model.toasts.current?.style, .error)
        XCTAssertFalse(wire.ops.contains("recall_organization"))
    }

    func testDoubleClickIssuesOneAdd() async {
        let wire = Wire(); let bridge = FakeBridge()
        let model = makeModel(wire, bridge: bridge)
        model.applyLiveSpeakers(Self.snapshot(extra: [Self.casey]))
        async let first: Void = model.quickAddParticipant(from: Self.turn(), recallTimeout: .milliseconds(200))
        async let second: Void = model.quickAddParticipant(from: Self.turn(), recallTimeout: .milliseconds(200))
        _ = await (first, second)
        XCTAssertEqual(bridge.commands.filter { $0.name == "annotation_update" }.count, 1)
    }

    func testToastDismissesItself() async {
        let center = ScarecrowToastCenter()
        center.duration = .milliseconds(30)
        center.show(.init("Hello"))
        XCTAssertEqual(center.current?.text, "Hello")
        let gone = await ScarecrowAddPersonTestSupport.waitUntil({ center.current == nil })
        XCTAssertTrue(gone)
    }

    func testDecodeToleratesMissingAndUnknownFields() {
        XCTAssertNil(ScarecrowRecalledOrganization.decode([:]))
        XCTAssertNil(ScarecrowRecalledOrganization.decode(["found": true, "organization": "  "]))
        XCTAssertEqual(ScarecrowRecalledOrganization.decode(["found": true, "organization": "Acme", "organizationRole": "weird"]),
                       .init(organization: "Acme", role: .absent))
        XCTAssertEqual(ScarecrowRecalledOrganization.decode(["found": true, "organization": "", "organizationRole": "internal"]),
                       .init(organization: "", role: .internal))
    }

    // MARK: Render

    func testToastRendersEveryStyleWithVisibleSize() {
        for style in [ScarecrowToastMessage.Style.success, .warning, .error] {
            let view = ScarecrowToastView(message: .init("Speaker added to participants", style: style))
                .frame(width: 360)
            let renderer = ImageRenderer(content: view)
            renderer.scale = 1
            guard let image = renderer.nsImage else { return XCTFail("\(style) toast must render") }
            XCTAssertGreaterThan(image.size.height, 20, "\(style)")
            XCTAssertEqual(Double(image.size.width), 360, accuracy: 0.5, "\(style)")
        }
    }
}
