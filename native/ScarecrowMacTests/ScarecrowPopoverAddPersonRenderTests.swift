import AppKit
import ObjectiveC.runtime
import SwiftUI
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

@MainActor
final class ScarecrowPopoverAddPersonRenderTests: XCTestCase {
    func testPlaceholderRosterPopoverShowsNameUnselectedMemberAndAddField() async throws {
        enableAccessibility()
        let member = ScarecrowAddPersonTestSupport.members[0].asSpeaker
        let turn = ScarecrowSpeakerTurn(
            id: "line_0", elapsed: 1, source: "mic", text: "Synthetic transcript",
            speakerID: ScarecrowAddPersonTestSupport.placeholder.id,
            speakerName: "Speaker 3", colorIndex: 7)
        let host = makeHost(turn: turn, members: [member])
        await drain(host)

        let elements = accessibilityElements(in: host)
        let headerID = "scarecrow.speakerPopover.currentSpeaker"
        let headerNodes = elements.filter { axValue($0, "accessibilityIdentifier") as? String == headerID }
        XCTAssertFalse(headerNodes.isEmpty, "The placeholder header has a stable AX identifier")
        let headerSubtree = headerNodes.flatMap(accessibilitySubtree)
        let headerText = headerSubtree.compactMap(accessibleText).first { $0 == "Speaker 3" }
        XCTAssertEqual(headerText, "Speaker 3", axSummary(headerSubtree))

        let rowID = "scarecrow.speakerPopover.member.ls:1"
        let rowNodes = elements.filter { axValue($0, "accessibilityIdentifier") as? String == rowID }
        XCTAssertFalse(rowNodes.isEmpty, "The roster row has a stable AX identifier")
        let rowSubtree = rowNodes.flatMap(accessibilitySubtree)
        let memberText = rowSubtree.compactMap(accessibleText).first { $0 == "Avery" }
        XCTAssertEqual(memberText, "Avery")
        let isUnselected = rowNodes.contains { axValue($0, "accessibilityValue") as? String == "" }
        XCTAssertTrue(isUnselected, "The placeholder is not a selected roster member")
        let addField = try XCTUnwrap(element("scarecrow.speakerPopover.addPerson", in: elements))
        XCTAssertEqual(accessibilityEnabled(addField), true, "Add-person field is enabled below the roster limit")

        let fullRoster = (0..<ScarecrowParticipantRows.maximumRows).map { index in
            ScarecrowLiveSpeaker(
                id: "ls:\(index)", name: "Person \(index)", isHuman: false,
                colorIndex: index, isRoster: true)
        }
        let fullHost = makeHost(turn: turn, members: fullRoster)
        await drain(fullHost)
        let fullElements = accessibilityElements(in: fullHost)
        let field = try XCTUnwrap(element("scarecrow.speakerPopover.addPerson", in: fullElements))
        XCTAssertEqual(accessibilityEnabled(field), false, "The field is disabled when all 12 participants are used")
        if headerText == "Speaker 3", memberText == "Avery", isUnselected,
           accessibilityEnabled(addField) == true, accessibilityEnabled(field) == false {
            try retainPNG(host)
        }
    }

    func testRosterSplitPopoverPressesRejoinAndSendsParentUnsplit() async throws {
        enableAccessibility()
        let member = ScarecrowAddPersonTestSupport.members[0].asSpeaker
        let turn = ScarecrowSpeakerTurn(
            id: "line_0~2", elapsed: 1, source: "mic", text: "Synthetic split",
            speakerID: member.id, speakerName: member.name, parentEntryID: "line_0")
        var operations: [ScarecrowLiveSpeakerOp] = []
        let host = makeHost(turn: turn, members: [member], onOp: { operations.append($0) })
        await drain(host)

        let elements = accessibilityElements(in: host)
        let rejoinID = "scarecrow.speakerPopover.joinLine"
        let rejoinNodes = elements.filter { axValue($0, "accessibilityIdentifier") as? String == rejoinID }
        XCTAssertFalse(rejoinNodes.isEmpty, "Roster split popover exposes the Rejoin control")
        guard let rejoin = rejoinNodes.first,
              let didPress = verifiedAccessibilityPress(rejoin) else {
            return
        }
        XCTAssertTrue(didPress, "The identified SwiftUI Rejoin control should accept an accessibility press")
        let completed = await ScarecrowAddPersonTestSupport.waitUntil { operations.count == 1 }
        XCTAssertTrue(completed, "The rendered Rejoin button should dispatch its operation")
        await drain(host)
        XCTAssertEqual(operations, [.unsplit(entryID: "line_0")])
    }

    private typealias AccessibilityPressIMP = @convention(c) (AnyObject, Selector) -> Bool

    private func verifiedAccessibilityPress(_ object: NSObject) -> Bool? {
        let selector = NSSelectorFromString("accessibilityPerformPress")
        guard object.responds(to: selector),
              let objectClass = object_getClass(object),
              let method = class_getInstanceMethod(objectClass, selector) else {
            XCTFail("The identified Rejoin element must implement accessibilityPerformPress")
            return nil
        }
        let argumentCount = method_getNumberOfArguments(method)
        guard argumentCount == 2 else {
            XCTFail("Expected only implicit self and selector arguments; observed \(argumentCount)")
            return nil
        }
        guard let typeEncoding = method_getTypeEncoding(method) else {
            XCTFail("The accessibility press method must expose a runtime type encoding")
            return nil
        }
        let encoding = String(cString: typeEncoding)
        let returnType = copiedMethodType(method_copyReturnType(method))
        let selfType = copiedMethodType(method_copyArgumentType(method, 0))
        let selectorType = copiedMethodType(method_copyArgumentType(method, 1))
        guard returnType == "B", selfType == "@", selectorType == ":" else {
            XCTFail(
                "Expected Bool return and implicit self/selector types B, @, :; " +
                    "observed \(returnType ?? "nil"), \(selfType ?? "nil"), \(selectorType ?? "nil") " +
                    "with full encoding \(encoding)"
            )
            return nil
        }
        let implementation = method_getImplementation(method)
        let press = unsafeBitCast(implementation, to: AccessibilityPressIMP.self)
        return press(object, selector)
    }

    private func copiedMethodType(_ pointer: UnsafeMutablePointer<CChar>?) -> String? {
        guard let pointer else { return nil }
        defer { free(pointer) }
        return String(cString: pointer)
    }

    private func makeHost(
        turn: ScarecrowSpeakerTurn,
        members: [ScarecrowLiveSpeaker],
        onOp: ScarecrowSpeakerOpHandler? = nil
    ) -> NSHostingView<ScarecrowSpeakerPopover> {
        let host = NSHostingView(rootView: ScarecrowSpeakerPopover(
            turn: turn, otherSpeakers: members, onOp: onOp ?? { _ in }))
        host.frame = NSRect(x: 0, y: 0, width: 400, height: 1)
        host.appearance = NSAppearance(named: .darkAqua)
        host.wantsLayer = true
        host.layer?.backgroundColor = NSColor(
            calibratedRed: ScarecrowDesign.Colors.backgroundRGB.r,
            green: ScarecrowDesign.Colors.backgroundRGB.g,
            blue: ScarecrowDesign.Colors.backgroundRGB.b,
            alpha: 1).cgColor
        host.setFrameSize(NSSize(width: 400, height: host.fittingSize.height))
        host.layoutSubtreeIfNeeded()
        return host
    }

    private func enableAccessibility() {
        let attribute = "AXEnhancedUserInterface" as NSString
        let set = NSSelectorFromString("accessibilitySetValue:forAttribute:")
        let get = NSSelectorFromString("accessibilityAttributeValue:")
        let prior = NSApp.perform(get, with: attribute)?.takeUnretainedValue() ?? NSNumber(value: false)
        _ = NSApp.perform(set, with: NSNumber(value: true), with: attribute)
        addTeardownBlock { @MainActor in _ = NSApp.perform(set, with: prior, with: attribute) }
    }

    private func element(_ identifier: String, in elements: [NSObject]) -> NSObject? {
        elements.first { axValue($0, "accessibilityIdentifier") as? String == identifier }
    }

    private func accessibilityEnabled(_ object: NSObject) -> Bool? {
        if let control = object as? NSControl { return control.isEnabled }
        if let accessibility = object as? NSAccessibilityProtocol {
            return accessibility.isAccessibilityEnabled()
        }
        return (axAttribute(object, "AXEnabled") as? NSNumber)?.boolValue
    }

    private func axValue(_ object: NSObject, _ name: String) -> AnyObject? {
        if name == "isAccessibilityEnabled" { return axAttribute(object, "AXEnabled") }
        let selector = NSSelectorFromString(name)
        if object.responds(to: selector), let value = object.perform(selector)?.takeUnretainedValue() {
            return value
        }
        let attribute = [
            "accessibilityLabel": "AXLabel",
            "accessibilityValue": "AXValue",
            "accessibilityIdentifier": "AXIdentifier",
            "isAccessibilityEnabled": "AXEnabled",
        ][name]
        guard let attribute else { return nil }
        let valueSelector = NSSelectorFromString("accessibilityAttributeValue:")
        guard object.responds(to: valueSelector) else { return nil }
        return object.perform(valueSelector, with: attribute as NSString)?.takeUnretainedValue()
    }

    private func accessibleText(_ object: NSObject) -> String? {
        (axValue(object, "accessibilityLabel") as? String)
            ?? (axValue(object, "accessibilityValue") as? String)
            ?? (axValue(object, "accessibilityTitle") as? String)
            ?? (axAttribute(object, "AXLabel") as? String)
            ?? (axAttribute(object, "AXValue") as? String)
            ?? (axAttribute(object, "AXTitle") as? String)
    }

    private func axAttribute(_ object: NSObject, _ name: String) -> AnyObject? {
        let selector = NSSelectorFromString("accessibilityAttributeValue:")
        guard object.responds(to: selector) else { return nil }
        return object.perform(selector, with: name as NSString)?.takeUnretainedValue()
    }

    private func axSummary(_ objects: [NSObject]) -> String {
        objects.prefix(20).map { object in
            let attributes = ["AXLabel", "AXValue", "AXTitle", "AXDescription", "AXRole", "AXIdentifier"]
                .map { "\($0)=\(String(describing: axAttribute(object, $0)))" }.joined(separator: ", ")
            let selectors = ["accessibilityLabel", "accessibilityValue", "accessibilityTitle",
                             "accessibilityIdentifier", "accessibilityAttributeNames"]
            let values = selectors.map { name -> String in
                let selector = NSSelectorFromString(name)
                guard object.responds(to: selector) else { return "\(name)=unavailable" }
                return "\(name)=\(String(describing: object.perform(selector)?.takeUnretainedValue()))"
            }.joined(separator: ", ")
            return "\(String(reflecting: type(of: object))): \(attributes); \(values)"
        }.joined(separator: " | ")
    }

    private func accessibilityElements(in root: NSView) -> [NSObject] {
        var seen = Set<ObjectIdentifier>()
        var result: [NSObject] = []
        func walk(_ object: NSObject, depth: Int) {
            guard depth < 36, result.count < 2_000,
                  seen.insert(ObjectIdentifier(object)).inserted else { return }
            result.append(object)
            if let view = object as? NSView {
                for child in view.subviews { walk(child, depth: depth + 1) }
                for child in NSAccessibility.unignoredChildren(from: view.subviews) as? [NSObject] ?? [] {
                    walk(child, depth: depth + 1)
                }
            }
            for key in ["accessibilityChildren", "accessibilityVisibleChildren",
                        "accessibilityChildrenInNavigationOrder"] {
                for child in axValue(object, key) as? [NSObject] ?? [] { walk(child, depth: depth + 1) }
            }
            if let child = NSAccessibility.unignoredDescendant(of: object) as? NSObject, child !== object {
                walk(child, depth: depth + 1)
            }
        }
        if let window = root.window { walk(window, depth: 0) }
        walk(root, depth: 0)
        return result
    }

    private func accessibilitySubtree(_ root: NSObject) -> [NSObject] {
        var seen = Set<ObjectIdentifier>()
        var result: [NSObject] = []
        func walk(_ object: NSObject, depth: Int) {
            guard depth < 36, result.count < 500,
                  seen.insert(ObjectIdentifier(object)).inserted else { return }
            result.append(object)
            if let view = object as? NSView {
                for child in view.subviews { walk(child, depth: depth + 1) }
                for child in NSAccessibility.unignoredChildren(from: view.subviews) as? [NSObject] ?? [] {
                    walk(child, depth: depth + 1)
                }
            }
            for key in ["accessibilityChildren", "accessibilityVisibleChildren",
                        "accessibilityChildrenInNavigationOrder"] {
                for child in axValue(object, key) as? [NSObject] ?? [] { walk(child, depth: depth + 1) }
            }
            if let child = NSAccessibility.unignoredDescendant(of: object) as? NSObject, child !== object {
                walk(child, depth: depth + 1)
            }
        }
        walk(root, depth: 0)
        return result
    }

    private func drain(_ host: NSView) async {
        let deadline = Date().addingTimeInterval(0.3)
        repeat {
            turn(host)
            try? await Task.sleep(for: .milliseconds(5))
        } while Date() < deadline
        host.layoutSubtreeIfNeeded()
    }

    private func turn(_ host: NSView) {
        host.layoutSubtreeIfNeeded()
        host.window?.displayIfNeeded()
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
    }

    private func retainPNG(_ host: NSView) throws {
        guard let path = ProcessInfo.processInfo.environment["SCARECROW_POPUP_ADD_PERSON_RENDER_DIR"] else { return }
        XCTAssertTrue((path as NSString).isAbsolutePath, "Render output must use an explicit absolute directory")
        guard (path as NSString).isAbsolutePath else { return }
        let directory = URL(fileURLWithPath: path, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.effectiveAppearance.performAsCurrentDrawingAppearance {
            host.cacheDisplay(in: host.bounds, to: bitmap)
        }
        try XCTUnwrap(bitmap.representation(using: .png, properties: [:])).write(
            to: directory.appendingPathComponent("r3a-add-person.png"), options: .atomic)
    }
}

