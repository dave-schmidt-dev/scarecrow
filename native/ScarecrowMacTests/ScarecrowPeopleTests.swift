import ScarecrowShared
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowPeopleTests: XCTestCase {
    func testPeopleUIRequiresItsOwnRuntimeCapability() {
        XCTAssertTrue(ScarecrowPeopleCapability.isAvailable(in: ["saved_speaker_people_v1"]))
        XCTAssertFalse(ScarecrowPeopleCapability.isAvailable(in: ["voice_inference_v1"]))
        XCTAssertFalse(ScarecrowPeopleCapability.isAvailable(in: []))
    }

    private func makeBridge() -> PeopleTestBridge {
        PeopleTestBridge()
    }

    func testDuplicateNamesHaveDistinctLabelsIndependentOfMenuOrder() {
        let a = ScarecrowPerson(personID: "a", preferredName: "Taylor", aliases: [], memberIdentities: [])
        let b = ScarecrowPerson(personID: "b", preferredName: "Taylor", aliases: ["TJ"], memberIdentities: [])
        XCTAssertEqual(a.selectionLabel(in: [b, a]), "Taylor (profile 1 of 2)")
        XCTAssertEqual(b.selectionLabel(in: [a, b]), "Taylor (TJ, profile 2 of 2)")
        XCTAssertEqual(b.selectionLabel(in: [b]), "Taylor")
    }

    func testPeopleListAndSearchJourney() async throws {
        let bridge = makeBridge()
        let client = ScarecrowVoiceClient(transport: bridge)
        let model = ScarecrowPeopleViewModel(client: client)

        await model.refresh()
        XCTAssertEqual(model.people.count, 2)
        XCTAssertEqual(model.filteredPeople.count, 2)

        // Search by preferred name
        model.searchQuery = "ada"
        XCTAssertEqual(model.filteredPeople.count, 1)
        XCTAssertEqual(model.filteredPeople.first?.preferredName, "Ada Lovelace")

        // Search by alias
        model.searchQuery = "countess"
        XCTAssertEqual(model.filteredPeople.count, 1)
        XCTAssertEqual(model.filteredPeople.first?.preferredName, "Ada Lovelace")

        // Search by ID
        model.searchQuery = "P2"
        XCTAssertEqual(model.filteredPeople.count, 1)
        XCTAssertEqual(model.filteredPeople.first?.preferredName, "Bob Babbage")

        // Search non-existent
        model.searchQuery = "NonExistent"
        XCTAssertEqual(model.filteredPeople.count, 0)
    }

    func testEditPreferredNameAliasesAndSuggestions() async throws {
        let bridge = makeBridge()
        let client = ScarecrowVoiceClient(transport: bridge)
        let model = ScarecrowPeopleViewModel(client: client)
        await model.refresh()

        // Edit P1
        model.nameDrafts["P1"] = "Countess Ada"
        model.aliasDrafts["P1"] = "Ada, Byron, Mathematician"
        let saved = await model.savePersonEdit(personID: "P1", suggestionsEnabled: false)
        XCTAssertTrue(saved)

        let p1 = model.people.first(where: { $0.personID == "P1" })
        XCTAssertEqual(p1?.preferredName, "Countess Ada")
        XCTAssertEqual(p1?.aliases, ["Ada", "Byron", "Mathematician"])
        XCTAssertEqual(p1?.suggestionsEnabled, false)
        if let p1 { XCTAssertFalse(model.hasDraft(for: p1)) }

        // The catalog revision is global, so a later edit to another person uses the latest revision.
        model.nameDrafts["P2"] = "Charles Babbage"
        let savedOtherPerson = await model.savePersonEdit(personID: "P2")
        XCTAssertTrue(savedOtherPerson)
        XCTAssertEqual(
            model.people.first(where: { $0.personID == "P2" })?.preferredName,
            "Charles Babbage"
        )

        // Toggle suggestions re-enables
        await model.toggleSuggestions(for: "P1")
        let p1Updated = model.people.first(where: { $0.personID == "P1" })
        XCTAssertEqual(p1Updated?.suggestionsEnabled, true)
    }

    func testSuggestionToggleKeepsUnsubmittedNameAndAliasDrafts() async throws {
        let bridge = makeBridge()
        let client = ScarecrowVoiceClient(transport: bridge)
        let model = ScarecrowPeopleViewModel(client: client)
        await model.refresh()

        model.nameDrafts["P1"] = "Ada Draft"
        model.aliasDrafts["P1"] = "Draft Alias"
        await model.toggleSuggestions(for: "P1")

        let saved = model.people.first(where: { $0.personID == "P1" })
        XCTAssertEqual(saved?.preferredName, "Ada Lovelace")
        XCTAssertEqual(saved?.aliases, ["Ada", "Countess"])
        XCTAssertFalse(saved?.suggestionsEnabled ?? true)
        XCTAssertEqual(model.nameDrafts["P1"], "Ada Draft")
        XCTAssertEqual(model.aliasDrafts["P1"], "Draft Alias")

        bridge.people["P2"] = ScarecrowPerson(
            personID: "P2", preferredName: "Charles Babbage", aliases: ["Charles"],
            memberIdentities: ["M2"], referenceCount: 3, suggestionsEnabled: false
        )
        await model.refresh()
        XCTAssertEqual(model.people.first(where: { $0.personID == "P2" })?.preferredName, "Charles Babbage")
        XCTAssertEqual(model.nameDrafts["P1"], "Ada Draft")
        XCTAssertEqual(model.aliasDrafts["P1"], "Draft Alias")
    }

    func testMergePreviewConfirmationAndUndoJourney() async throws {
        let bridge = makeBridge()
        let client = ScarecrowVoiceClient(transport: bridge)
        let model = ScarecrowPeopleViewModel(client: client)
        await model.refresh()

        // Choose "Merge into Ada" from Bob's row: source P2 into target P1.
        model.chooseMergeDestination(sourcePersonID: "P2", targetPersonID: "P1")
        XCTAssertEqual(model.selectedSourcePersonID, "P2")
        XCTAssertEqual(model.selectedTargetPersonID, "P1")

        await model.requestMergePreview()
        XCTAssertEqual(bridge.lastPreviewSourcePersonID, "P2")
        XCTAssertEqual(bridge.lastPreviewTargetPersonID, "P1")
        guard let preview = model.mergePreview else {
            return XCTFail("expected merge preview")
        }
        XCTAssertEqual(preview.sourcePersonID, "P2")
        XCTAssertEqual(preview.targetPersonID, "P1")
        XCTAssertEqual(preview.proposedPreferredName, "Ada Lovelace")
        XCTAssertTrue(preview.proposedAliases.contains("Bob Babbage"))
        XCTAssertEqual(preview.proposedReferenceCount, 5)
        // Opt-out preserved: P2 had suggestions disabled, so proposed must be disabled
        XCTAssertFalse(preview.proposedSuggestionsEnabled)

        // Confirm merge
        let merged = await model.confirmMerge()
        XCTAssertTrue(merged)
        XCTAssertEqual(bridge.lastMergeSourcePersonID, "P2")
        XCTAssertEqual(bridge.lastMergeTargetPersonID, "P1")
        XCTAssertNil(model.mergePreview)
        XCTAssertEqual(model.people.count, 1)

        let mergedP1 = model.people.first(where: { $0.personID == "P1" })
        XCTAssertEqual(mergedP1?.canUndo, true)
        XCTAssertEqual(mergedP1?.suggestionsEnabled, false) // preserved opt-out

        // Undo merge restores both
        let undone = await model.undoMerge(for: "P1")
        XCTAssertTrue(undone)
        XCTAssertEqual(model.people.count, 2)

        let restoredP1 = model.people.first(where: { $0.personID == "P1" })
        let restoredP2 = model.people.first(where: { $0.personID == "P2" })
        XCTAssertEqual(restoredP1?.preferredName, "Ada Lovelace")
        XCTAssertEqual(restoredP1?.suggestionsEnabled, true)
        XCTAssertEqual(restoredP2?.preferredName, "Bob Babbage")
        XCTAssertEqual(restoredP2?.suggestionsEnabled, false)
    }

    func testMergeSuccessRemainsSuccessWhenFollowUpRefreshFails() async throws {
        let bridge = makeBridge()
        let model = ScarecrowPeopleViewModel(client: ScarecrowVoiceClient(transport: bridge))
        await model.refresh()
        model.selectedSourcePersonID = "P2"
        model.selectedTargetPersonID = "P1"
        await model.requestMergePreview()
        XCTAssertNotNil(model.mergePreview)

        bridge.failNextPeopleList = true
        let merged = await model.confirmMerge()

        XCTAssertTrue(merged)
        XCTAssertEqual(model.people.count, 1)
        XCTAssertEqual(model.people.first?.personID, "P1")
        XCTAssertTrue(model.people.first?.canUndo ?? false)
        XCTAssertTrue(model.lastAppliedNotice?.contains("Merged into Ada Lovelace") ?? false)
        XCTAssertTrue(model.notice?.contains("Use Refresh people") ?? false)
    }

    func testUndoSuccessRemainsSuccessWhenFollowUpRefreshFails() async throws {
        let bridge = makeBridge()
        let model = ScarecrowPeopleViewModel(client: ScarecrowVoiceClient(transport: bridge))
        await model.refresh()
        model.selectedSourcePersonID = "P2"
        model.selectedTargetPersonID = "P1"
        await model.requestMergePreview()
        let merged = await model.confirmMerge()
        XCTAssertTrue(merged)

        bridge.failNextPeopleList = true
        let undone = await model.undoMerge(for: "P1")

        XCTAssertTrue(undone)
        XCTAssertEqual(model.people.count, 1)
        XCTAssertFalse(model.people.first?.canUndo ?? true)
        XCTAssertTrue(model.lastAppliedNotice?.contains("Merge undone") ?? false)
        XCTAssertTrue(model.notice?.contains("Use Refresh people") ?? false)
    }

    func testStaleAndConcurrentMergeRejections() async throws {
        let bridge = makeBridge()
        let client = ScarecrowVoiceClient(transport: bridge)
        let model = ScarecrowPeopleViewModel(client: client)
        await model.refresh()

        model.selectedSourcePersonID = "P2"
        model.selectedTargetPersonID = "P1"
        await model.requestMergePreview()
        XCTAssertNotNil(model.mergePreview)

        // Simulate intervening edit modifying bridge revision
        bridge.revision += 5

        // Confirm merge should fail gracefully with notice
        let merged = await model.confirmMerge()
        XCTAssertFalse(merged)
        XCTAssertNotNil(model.notice)
        XCTAssertTrue(model.notice?.contains("preview") == true)
    }

    func testUndoIsRejectedAfterTheMergedPersonChanges() async throws {
        let bridge = makeBridge()
        let client = ScarecrowVoiceClient(transport: bridge)
        let model = ScarecrowPeopleViewModel(client: client)
        await model.refresh()
        model.selectedSourcePersonID = "P2"
        model.selectedTargetPersonID = "P1"
        await model.requestMergePreview()
        XCTAssertNotNil(model.mergePreview)
        let merged = await model.confirmMerge()
        XCTAssertTrue(merged)

        model.nameDrafts["P1"] = "Updated after merge"
        let saved = await model.savePersonEdit(personID: "P1")
        XCTAssertTrue(saved)
        XCTAssertFalse(model.people.first(where: { $0.personID == "P1" })?.canUndo ?? true)
        let undone = await model.undoMerge(for: "P1")
        XCTAssertFalse(undone)
    }

    func testEmptyOrInvalidNameRejected() async throws {
        let bridge = makeBridge()
        let client = ScarecrowVoiceClient(transport: bridge)
        let model = ScarecrowPeopleViewModel(client: client)
        await model.refresh()

        model.nameDrafts["P1"] = "   "
        let saved = await model.savePersonEdit(personID: "P1")
        XCTAssertFalse(saved)
        XCTAssertNotNil(model.notice)

        model.nameDrafts["P1"] = "Retry Ada"
        bridge.failNextPeopleEdit = true
        let failedRequest = await model.savePersonEdit(personID: "P1")
        XCTAssertFalse(failedRequest)
        XCTAssertEqual(model.nameDrafts["P1"], "Retry Ada")
        let person = model.people.first(where: { $0.personID == "P1" })
        XCTAssertNotNil(person)
        if let person { XCTAssertTrue(model.hasDraft(for: person)) }
    }
}

// MARK: - Test Bridge Double
@MainActor
final class PeopleTestBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var revision: Int = 1
    var failNextPeopleList = false
    var failNextPeopleEdit = false
    var lastPreviewSourcePersonID: String?
    var lastPreviewTargetPersonID: String?
    var lastMergeSourcePersonID: String?
    var lastMergeTargetPersonID: String?
    var people: [String: ScarecrowPerson] = [
        "P1": ScarecrowPerson(
            personID: "P1",
            preferredName: "Ada Lovelace",
            aliases: ["Ada", "Countess"],
            memberIdentities: ["M1"],
            referenceCount: 2,
            suggestionsEnabled: true,
            color: "#ff0000",
            canUndo: false,
            undoRevision: nil,
            revision: 1
        ),
        "P2": ScarecrowPerson(
            personID: "P2",
            preferredName: "Bob Babbage",
            aliases: ["Bob"],
            memberIdentities: ["M2"],
            referenceCount: 3,
            suggestionsEnabled: false,
            color: "#00ff00",
            canUndo: false,
            undoRevision: nil,
            revision: 1
        ),
    ]

    var undoStore: [String: (source: ScarecrowPerson, target: ScarecrowPerson, undoRev: Int)] = [:]

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}

    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        guard name == ScarecrowVoiceWire.referenceCommand else {
            return .init(requestID: requestID, command: name, ok: false, state: "idle", errorCode: "unavailable", error: "unsupported")
        }
        let action = payload["action"] as? String ?? ""

        switch action {
        case "people_list":
            if failNextPeopleList {
                failNextPeopleList = false
                return fail(name, requestID, "simulated list failure")
            }
            let list = people.values.sorted(by: { $0.personID < $1.personID })
            let body: [String: Any] = [
                "schema": ScarecrowPeopleListResponse.schemaName,
                "revision": revision,
                "people": list.map { personDict($0) },
            ]
            return ok(name, requestID, body)

        case "people_edit":
            let pid = payload["person_id"] as? String ?? ""
            if failNextPeopleEdit {
                failNextPeopleEdit = false
                return fail(name, requestID, "simulated edit failure")
            }
            guard let person = people[pid] else {
                return fail(name, requestID, "person not found")
            }
            let nameVal = payload["preferred_name"] as? String ?? ""
            let aliasesVal = payload["aliases"] as? [String] ?? []
            let suggVal = payload["suggestions_enabled"] as? Bool ?? true
            let expectedRevision = payload["expected_revision"] as? Int ?? 0
            guard expectedRevision == revision else {
                return fail(name, requestID, "stale revision")
            }
            if person.canUndo {
                undoStore.removeValue(forKey: pid)
            }
            revision += 1
            let updated = ScarecrowPerson(
                personID: pid,
                preferredName: nameVal,
                aliases: aliasesVal,
                memberIdentities: person.memberIdentities,
                referenceCount: person.referencesCount,
                suggestionsEnabled: suggVal,
                color: person.color,
                canUndo: false,
                undoRevision: nil,
                revision: revision
            )
            people[pid] = updated
            return ok(name, requestID, [
                "schema": ScarecrowPeopleEditResponse.schemaName,
                "revision": revision,
                "person": personDict(updated),
            ])

        case "people_preview":
            let sid = payload["source_person_id"] as? String ?? ""
            let tid = payload["target_person_id"] as? String ?? ""
            lastPreviewSourcePersonID = sid
            lastPreviewTargetPersonID = tid
            guard let s = people[sid], let t = people[tid], sid != tid else {
                return fail(name, requestID, "invalid source or target")
            }
            var mergedAliases = t.aliases
            if !mergedAliases.contains(s.preferredName) { mergedAliases.append(s.preferredName) }
            for a in s.aliases where !mergedAliases.contains(a) { mergedAliases.append(a) }

            let body: [String: Any] = [
                "schema": ScarecrowPeoplePreviewResponse.schemaName,
                "source_person_id": sid,
                "target_person_id": tid,
                "proposed_preferred_name": t.preferredName,
                "proposed_aliases": mergedAliases,
                "proposed_member_identities": Array(Set(t.memberIdentities + s.memberIdentities)),
                "proposed_reference_count": t.referencesCount + s.referencesCount,
                "proposed_suggestions_enabled": t.suggestionsEnabled && s.suggestionsEnabled,
                "source_summary": [
                    "preferred_name": s.preferredName,
                    "member_identities": s.memberIdentities,
                    "reference_count": s.referencesCount,
                    "suggestions_enabled": s.suggestionsEnabled,
                ],
                "target_summary": [
                    "preferred_name": t.preferredName,
                    "member_identities": t.memberIdentities,
                    "reference_count": t.referencesCount,
                    "suggestions_enabled": t.suggestionsEnabled,
                ],
                "preview_digest": String(format: "%064d", revision),
            ]
            return ok(name, requestID, body)

        case "people_merge":
            let sid = payload["source_person_id"] as? String ?? ""
            let tid = payload["target_person_id"] as? String ?? ""
            lastMergeSourcePersonID = sid
            lastMergeTargetPersonID = tid
            let previewDigest = payload["preview_digest"] as? String ?? ""
            let confirmed = payload["confirmed"] as? Bool ?? false
            guard confirmed else { return fail(name, requestID, "confirmation required") }
            guard previewDigest == String(format: "%064d", revision) else {
                return fail(name, requestID, "stale preview")
            }
            guard let s = people[sid], let t = people[tid] else { return fail(name, requestID, "missing person") }

            revision += 1
            var mergedAliases = t.aliases
            if !mergedAliases.contains(s.preferredName) { mergedAliases.append(s.preferredName) }
            for a in s.aliases where !mergedAliases.contains(a) { mergedAliases.append(a) }

            let merged = ScarecrowPerson(
                personID: tid,
                preferredName: t.preferredName,
                aliases: mergedAliases,
                memberIdentities: Array(Set(t.memberIdentities + s.memberIdentities)),
                referenceCount: t.referencesCount + s.referencesCount,
                suggestionsEnabled: t.suggestionsEnabled && s.suggestionsEnabled,
                color: t.color,
                canUndo: true,
                undoRevision: revision,
                revision: revision
            )
            undoStore[tid] = (source: s, target: t, undoRev: revision)
            people[tid] = merged
            people.removeValue(forKey: sid)

            return ok(name, requestID, [
                "schema": ScarecrowPeopleMergeResponse.schemaName,
                "revision": revision,
                "applied": true,
                "person": personDict(merged),
            ])

        case "people_undo":
            let pid = payload["person_id"] as? String ?? ""
            let undoRev = payload["undo_revision"] as? Int ?? 0
            let confirmed = payload["confirmed"] as? Bool ?? false
            guard confirmed else { return fail(name, requestID, "confirmation required") }
            guard let record = undoStore[pid], record.undoRev == undoRev else {
                return fail(name, requestID, "stale or missing undo record")
            }
            revision += 1
            people[record.target.personID] = record.target
            people[record.source.personID] = record.source
            undoStore.removeValue(forKey: pid)

            return ok(name, requestID, [
                "schema": ScarecrowPeopleUndoResponse.schemaName,
                "revision": revision,
                "restored_person_ids": [record.target.personID, record.source.personID],
            ])

        default:
            return fail(name, requestID, "unknown action")
        }
    }

    private func personDict(_ p: ScarecrowPerson) -> [String: Any] {
        var d: [String: Any] = [
            "person_id": p.personID,
            "preferred_name": p.preferredName,
            "aliases": p.aliases,
            "member_identities": p.memberIdentities,
            "reference_count": p.referencesCount,
            "suggestions_enabled": p.suggestionsEnabled,
            "can_undo": p.canUndo,
            "revision": p.revision,
        ]
        if let c = p.color { d["color"] = c }
        if let u = p.undoRevision { d["undo_revision"] = u }
        return d
    }

    private func ok(_ name: String, _ id: String, _ body: [String: Any]) -> ScarecrowRecordingDocumentResponse {
        guard let data = try? JSONSerialization.data(withJSONObject: body) else {
            return fail(name, id, "serialization error")
        }
        return .init(requestID: id, command: name, ok: true, state: "idle", payloadData: data)
    }

    private func fail(_ name: String, _ id: String, _ message: String) -> ScarecrowRecordingDocumentResponse {
        .init(requestID: id, command: name, ok: false, state: "idle", errorCode: "document_validation", error: message)
    }
}
