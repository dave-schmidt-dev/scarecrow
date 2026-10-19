import Foundation
import XCTest
@testable import ScarecrowMac

@MainActor
private final class FakeConnectionService: ScarecrowModelConnectionServing {
    var loadResult: Result<ScarecrowModelConnectionState, Error> =
        .success(.init(status: .unchanged, revision: 0, saved: nil, probe: nil))
    var saveResults: [Result<ScarecrowModelConnectionState, Error>] = []
    var probeResults: [Result<ScarecrowModelConnectionState, Error>] = []
    var saves: [(ScarecrowModelConnection?, Int)] = []
    var probes: [ScarecrowModelConnection] = []

    func load(completion: @escaping Completion) { completion(loadResult) }
    func save(_ connection: ScarecrowModelConnection?, expectedRevision: Int, completion: @escaping Completion) {
        saves.append((connection, expectedRevision))
        completion(saveResults.removeFirst())
    }
    func probe(_ connection: ScarecrowModelConnection, completion: @escaping Completion) {
        probes.append(connection)
        completion(probeResults.removeFirst())
    }
}

private func state(_ status: ScarecrowModelConnectionState.Status, revision: Int = 0,
                   saved: ScarecrowModelConnection? = nil,
                   probe: ScarecrowServiceProbe? = nil) -> ScarecrowModelConnectionState {
    .init(status: status, revision: revision, saved: saved, probe: probe)
}

@MainActor
final class ScarecrowModelConnectionTests: XCTestCase {
    func testDefaultIsEmbeddedAndNothingCanBeSavedWithoutAModel() {
        let service = FakeConnectionService()
        let model = ScarecrowModelConnectionViewModel(client: service)
        XCTAssertFalse(model.canProbe)
        model.load()
        XCTAssertNil(model.saved)
        XCTAssertFalse(model.canSave)
        XCTAssertFalse(model.canUseEmbedded)
        model.model = "example-model:latest"
        XCTAssertTrue(model.canSave)
        XCTAssertTrue(service.saves.isEmpty && service.probes.isEmpty)
    }

    func testLoopbackPolicyMirrorRejectsNamesCredentialsAndRemote() {
        for bad in ["http://localhost:11434", "http://user:pw@127.0.0.1:1", "https://127.0.0.1:1",
                    "http://example.com", "http://127.0.0.1:1/api", "http://10.0.0.2:1"] {
            XCTAssertNotNil(ScarecrowModelConnectionViewModel.endpointProblem(bad), bad)
        }
        for good in ["", "http://127.0.0.1", "http://127.0.0.1:1234/", "http://[::1]:11434"] {
            XCTAssertNil(ScarecrowModelConnectionViewModel.endpointProblem(good), good)
        }
        let model = ScarecrowModelConnectionViewModel(client: FakeConnectionService())
        model.load()
        model.endpoint = "http://example.com"
        model.edited()
        XCTAssertFalse(model.canProbe)
        XCTAssertNotNil(model.endpointMessage)
    }

    func testProbeReportsModelsAndSaveSendsRevision() {
        let service = FakeConnectionService()
        let model = ScarecrowModelConnectionViewModel(client: service)
        model.load()
        model.adapter = .lmstudio
        model.model = "example-pub/example-model"
        let listed = ScarecrowServiceProbe(
            origin: "http://127.0.0.1:1234", version: nil,
            models: [.init(name: "example-pub/example-model", loaded: true, contextLength: 8192,
                           maxContextLength: 32768)],
            truncated: false, unsupported: ["credentials"])
        service.probeResults = [.success(state(.probed, probe: listed))]
        model.runProbe()
        XCTAssertEqual(service.probes.first?.adapter, .lmstudio)
        XCTAssertEqual(model.probe?.models.first?.contextLength, 8192)
        XCTAssertTrue(model.statusMessage.contains("1 model listed"))
        let draft = model.draft
        service.saveResults = [.success(state(.saved, revision: 1, saved: draft))]
        model.save()
        XCTAssertEqual(service.saves.first?.1, 0)
        XCTAssertEqual(model.revision, 1)
        XCTAssertFalse(model.canSave)
        XCTAssertTrue(model.canUseEmbedded)
        XCTAssertTrue(model.statusMessage.contains("embedded model stays the default"))
    }

    func testFailureCodesAreExplicitAndKeepTheDraft() {
        let service = FakeConnectionService()
        let model = ScarecrowModelConnectionViewModel(client: service)
        model.load()
        model.model = "m"
        for (code, fragment) in [("service_unavailable", "Nothing is listening"),
                                 ("authentication_required", "Credentials are not supported"),
                                 ("service_untrusted", "nothing was sent"),
                                 ("contract_unavailable", "unavailable"),
                                 ("timeout", "did not answer")] {
            service.probeResults = [.success(state(.failed(code)))]
            model.runProbe()
            XCTAssertTrue(model.statusMessage.contains(fragment), code)
            XCTAssertNil(model.probe)
            XCTAssertEqual(model.model, "m")
        }
    }

    func testStaleKeepsDraftAdoptsRevisionAndTransportFailureIsReported() {
        let service = FakeConnectionService()
        let model = ScarecrowModelConnectionViewModel(client: service)
        model.load()
        model.model = "mine"
        let theirs = ScarecrowModelConnection(adapter: .ollama, endpoint: "", model: "theirs")
        service.saveResults = [.success(state(.stale, revision: 3, saved: theirs))]
        model.save()
        XCTAssertEqual(model.model, "mine")
        XCTAssertEqual(model.revision, 3)
        XCTAssertEqual(model.saved, theirs)
        service.saveResults = [.failure(ScarecrowBridgeClientError.commandFailed("down"))]
        model.save()
        XCTAssertTrue(model.statusMessage.contains("could not be loaded or saved"))
        XCTAssertFalse(model.isBusy)
    }

    func testUseEmbeddedClearsTheConnectionUnderRevisionGuard() {
        let service = FakeConnectionService()
        let saved = ScarecrowModelConnection(adapter: .ollama, endpoint: "http://127.0.0.1:11434", model: "m")
        service.loadResult = .success(state(.unchanged, revision: 2, saved: saved))
        let model = ScarecrowModelConnectionViewModel(client: service)
        model.load()
        XCTAssertEqual(model.model, "m")
        service.saveResults = [.success(state(.saved, revision: 3))]
        model.useEmbedded()
        XCTAssertNil(service.saves.last?.0)
        XCTAssertEqual(service.saves.last?.1, 2)
        XCTAssertNil(model.saved)
        XCTAssertEqual(model.model, "")
        XCTAssertFalse(model.canUseEmbedded)
    }

    func testWireEncodingCarriesNoCredentialsAndDecodeValidatesFrames() throws {
        let wire = ScarecrowBridgeModelConnectionClient.wire(
            .init(adapter: .lmstudio, endpoint: "", model: "m"))
        XCTAssertEqual(Set(wire.keys), ["adapter", "model"])
        let body: [String: Any] = ["service_connection": [
            "status": "probed", "code": NSNull(), "revision": 1,
            "connection": ["adapter": "ollama", "endpoint": "http://127.0.0.1:11434", "model": "m"],
            "probe": ["origin": "http://127.0.0.1:11434", "version": "0.0.0-fixture", "truncated": false,
                      "contract_sha256": String(repeating: "0", count: 64),
                      "unsupported": ["credentials"],
                      "models": [["name": "m", "loaded": NSNull(), "context_length": NSNull()]]]]]
        let decoded = try ScarecrowBridgeModelConnectionClient.decode(body)
        XCTAssertEqual(decoded.status, .probed)
        XCTAssertEqual(decoded.probe?.models.first?.name, "m")
        XCTAssertNil(decoded.probe?.models.first?.contextLength)
        for bad: [String: Any] in [
            [:], ["service_connection": ["status": "weird", "revision": 0]],
            ["service_connection": ["status": "failed", "revision": 0]],
            ["service_connection": ["status": "saved", "revision": -1]],
            ["service_connection": ["status": "saved", "revision": 0,
                                    "connection": ["adapter": "openai", "endpoint": "", "model": ""]]],
        ] {
            XCTAssertThrowsError(try ScarecrowBridgeModelConnectionClient.decode(bad))
        }
    }
}
