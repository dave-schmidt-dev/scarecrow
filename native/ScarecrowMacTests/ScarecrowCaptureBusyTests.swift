import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowCaptureBusyTests: XCTestCase {
    func testAwaiterPreservesTypedCodeAndRejectsDuplicateReply() async throws {
        let awaiter = ScarecrowBridgeResponseAwaiter()
        let sent = expectation(description: "registered")
        let task = Task {
            try await awaiter.wait(requestID: "inventory", timeout: 2) { sent.fulfill() }
        }
        await fulfillment(of: [sent], timeout: 2)
        let response = ScarecrowBridgeResponse(requestID: "inventory", succeeded: false,
                                               message: "slot occupied", errorCode: "busy")
        XCTAssertTrue(awaiter.resolve(response))
        XCTAssertFalse(awaiter.resolve(response))
        do { try await task.value; XCTFail("busy must throw") }
        catch { XCTAssertEqual(error as? ScarecrowBridgeClientError, .commandFailed("slot occupied", code: "busy")) }
    }

    func testAutomaticInventoryRetriesTypedAndLegacyBusyOnlyOnce() async {
        for error in [ScarecrowBridgeClientError.commandFailed("typed busy", code: "busy"),
                      .commandFailed("command operation is active")] {
            let bridge = CaptureFakeBridge()
            let model = CaptureFakeBridge.model(bridge)
            model.refreshAutomaticMetadata(annotations: false, inputDevices: true)
            let drain = model.automaticMetadataRefreshTask
            await bridge.dispatched(0)
            model.recordCommandFailure(error, command: "input_devices")
            bridge.finish(0, error: error)
            await bridge.dispatched(1)
            XCTAssertEqual(bridge.calls.map(\.name), ["input_devices", "input_devices"])
            bridge.finish(1)
            await drain?.value
            XCTAssertNil(model.errorMessage)
            XCTAssertNil(model.recorderCommandFailure)
        }
    }

    func testSameBusyTextWithDifferentCodeDoesNotRetry() async {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.refreshAutomaticMetadata(annotations: false, inputDevices: true)
        let drain = model.automaticMetadataRefreshTask
        await bridge.dispatched(0)
        let error = ScarecrowBridgeClientError.commandFailed("command operation is active", code: "validation")
        model.recordCommandFailure(error, command: "input_devices")
        bridge.finish(0, error: error)
        await drain?.value
        XCTAssertEqual(bridge.calls.count, 1)
        XCTAssertEqual(model.errorMessage, "command operation is active")
    }

    func testSuccessfulRetryRetainsUnrelatedAndUnknownFailures() async {
        for command: String? in ["pause", nil] {
            let bridge = CaptureFakeBridge()
            let model = CaptureFakeBridge.model(bridge)
            model.refreshAutomaticMetadata(annotations: false, inputDevices: true)
            let drain = model.automaticMetadataRefreshTask
            await bridge.dispatched(0)
            bridge.finish(0, error: ScarecrowBridgeClientError.commandFailed("slot occupied", code: "busy"))
            await bridge.dispatched(1)
            model.recordCommandFailure(ScarecrowBridgeClientError.commandFailed("Recorder response timed out."), command: command)
            bridge.finish(1)
            await drain?.value
            XCTAssertEqual(model.errorMessage, "Recorder response timed out.")
        }
    }

    func testSuccessfulEventClearsOnlyMatchingKnownTransientCommand() {
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        model.recordCommandFailure(ScarecrowBridgeClientError.commandFailed("Recorder response timed out."), command: "pause")
        for command: String? in ["input_devices", nil] {
            model.apply(event: .init(name: "command_response", state: nil, text: nil, source: nil,
                micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                success: true, responseCommand: command))
        }
        XCTAssertEqual(model.errorMessage, "Recorder response timed out.")
        model.apply(event: .init(name: "command_response", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            success: true, responseCommand: "pause"))
        XCTAssertNil(model.errorMessage)
        model.recordCommandFailure(ScarecrowBridgeClientError.commandFailed("invalid input", code: "validation"), command: "input_devices")
        model.clearTransientRecorderFailure(command: "input_devices")
        XCTAssertEqual(model.errorMessage, "invalid input")
    }

    func testSuccessfulCommandClearsUncorrelatedBusyWarningButNotValidationWarning() {
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        model.apply(event: .init(name: "warning", state: nil, text: "command operation is active",
            source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            success: nil, responseCommand: nil))
        XCTAssertEqual(model.errorMessage, "command operation is active")

        model.apply(event: .init(name: "command_response", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            success: true, responseCommand: "input_devices"))
        XCTAssertNil(model.errorMessage, "A later successful command proves the generic busy warning has cleared")

        model.apply(event: .init(name: "warning", state: nil, text: "command operation is active",
            source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            success: nil, errorCode: "validation", responseCommand: nil))
        model.apply(event: .init(name: "command_response", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            success: true, responseCommand: "input_devices"))
        XCTAssertEqual(model.errorMessage, "command operation is active",
                       "A validation-coded warning must not be cleared as transient busy state")
    }

    func testSecondBusyDoesNotLoopAndManualInventoryDoesNotRetry() async {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.refreshAutomaticMetadata(annotations: false, inputDevices: true)
        let drain = model.automaticMetadataRefreshTask
        let busy = ScarecrowBridgeClientError.commandFailed("busy", code: "busy")
        await bridge.dispatched(0); bridge.finish(0, error: busy)
        await bridge.dispatched(1); bridge.finish(1, error: busy)
        await drain?.value
        XCTAssertEqual(bridge.calls.count, 2)
        model.refreshInputDevices()
        await bridge.dispatched(2); bridge.finish(2, error: busy)
        await bridge.completed(2)
        XCTAssertEqual(bridge.calls.count, 3)
    }
}
