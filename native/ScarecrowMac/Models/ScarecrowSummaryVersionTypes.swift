import Foundation
import ScarecrowShared

public struct ScarecrowSummaryVersionParent: Equatable, Sendable {
    public let origin: String
    public let versionID: String?
    public let manifestDigest: String?
    public let summaryDigest: String?

    static func decode(_ value: Any?) -> ScarecrowSummaryVersionParent?? {
        guard let value else { return .some(nil) }
        if value is NSNull { return .some(nil) }
        guard let object = value as? [String: Any],
              let origin = object["origin"] as? String, !origin.isEmpty, origin.count <= 64 else {
            return nil
        }
        let versionID = object["version_id"] as? String
        let manifestDigest = object["manifest_digest"] as? String
        let summaryDigest = object["summary_digest"] as? String
        if let versionID, !isSafeSummaryVersionID(versionID) { return nil }
        if let manifestDigest, !ScarecrowHex.isLowercaseSHA256(manifestDigest) { return nil }
        if let summaryDigest, !ScarecrowHex.isLowercaseSHA256(summaryDigest) { return nil }
        if origin == "version" {
            guard versionID != nil, manifestDigest != nil, summaryDigest != nil else { return nil }
        } else if origin == "unknown-legacy" {
            guard versionID == nil, manifestDigest == nil, summaryDigest != nil else { return nil }
        } else {
            return nil
        }
        return .some(.init(origin: origin, versionID: versionID,
                           manifestDigest: manifestDigest, summaryDigest: summaryDigest))
    }
}

public struct ScarecrowSummaryDerivativeStatus: Equatable, Sendable {
    public let name: String
    public let available: Bool
    public let failureCode: String?
}

public struct ScarecrowSummaryVersionQualification: Equatable, Sendable {
    /// `nil` means the stored receipt did not record synthetic evidence.
    public let synthetic: Bool?
    public let loaded: Bool
}

public struct ScarecrowSummaryVersion: Identifiable, Equatable, Sendable {
    public let versionID: String
    public let manifestDigest: String
    public let summaryDigest: String
    public let inputDigest: String
    public let origin: String
    public let parent: ScarecrowSummaryVersionParent?
    public let selected: Bool
    public let stale: Bool
    public let derivatives: [ScarecrowSummaryDerivativeStatus]
    public let qualification: ScarecrowSummaryVersionQualification

    public var id: String { versionID }
    public var isCurrentInput: Bool { !stale }

    static func decode(_ value: [String: Any], currentInputDigest: String) -> ScarecrowSummaryVersion? {
        guard let versionID = value["version_id"] as? String, isSafeSummaryVersionID(versionID),
              let manifestDigest = value["manifest_digest"] as? String, ScarecrowHex.isLowercaseSHA256(manifestDigest),
              let summaryDigest = value["summary_digest"] as? String, ScarecrowHex.isLowercaseSHA256(summaryDigest),
              let inputDigest = value["input_digest"] as? String, ScarecrowHex.isLowercaseSHA256(inputDigest),
              let origin = value["origin"] as? String,
              ["model", "targeted", "human", "export", "unknown"].contains(origin),
              let selected = recordingWireBoolean(value["selected"]),
              let stale = recordingWireBoolean(value["stale"]), stale == (inputDigest != currentInputDigest),
              let parent = ScarecrowSummaryVersionParent.decode(value["parent"]),
              let derivativesObject = value["derivatives"] as? [String: Any],
              let derivatives = decodeDerivatives(derivativesObject),
              let qualificationObject = value["qualification"] as? [String: Any],
              let loaded = recordingWireBoolean(qualificationObject["loaded"]) else { return nil }
        let synthetic: Bool?
        if let raw = qualificationObject["synthetic"], !(raw is NSNull) {
            guard let flag = recordingWireBoolean(raw) else { return nil }
            synthetic = flag
        } else {
            synthetic = nil
        }
        if !loaded && synthetic != nil { return nil }
        return .init(versionID: versionID, manifestDigest: manifestDigest,
                     summaryDigest: summaryDigest, inputDigest: inputDigest,
                     origin: origin, parent: parent, selected: selected, stale: stale,
                     derivatives: derivatives,
                     qualification: .init(synthetic: synthetic, loaded: loaded))
    }

    private static func decodeDerivatives(_ value: [String: Any]) -> [ScarecrowSummaryDerivativeStatus]? {
        let allowed = Set(["summary.md", "summary.html", "summary.print.html", "summary.pdf"])
        guard Set(value.keys).isSubset(of: allowed) else { return nil }
        var result: [ScarecrowSummaryDerivativeStatus] = []
        for name in value.keys.sorted() {
            guard let receipt = value[name] as? [String: Any],
                  let available = recordingWireBoolean(receipt["available"]) else { return nil }
            if available {
                guard let digest = receipt["sha256"] as? String, ScarecrowHex.isLowercaseSHA256(digest) else { return nil }
            } else if let code = receipt["code"] as? String, !code.isEmpty {
                result.append(.init(name: name, available: false, failureCode: code))
                continue
            } else {
                return nil
            }
            result.append(.init(name: name, available: available, failureCode: nil))
        }
        return result
    }
}

public struct ScarecrowSummaryVersionList: Equatable, Sendable {
    public let recordingID: String
    public let revision: Int
    public let inputDigest: String
    public let selectedVersionID: String?
    public let listDigest: String
    public let versions: [ScarecrowSummaryVersion]
    public let legacyProvenanceUnknown: Bool

    init(recordingID: String, revision: Int, inputDigest: String,
         selectedVersionID: String?, listDigest: String,
         versions: [ScarecrowSummaryVersion], legacyProvenanceUnknown: Bool) {
        self.recordingID = recordingID
        self.revision = revision
        self.inputDigest = inputDigest
        self.selectedVersionID = selectedVersionID
        self.listDigest = listDigest
        self.versions = versions
        self.legacyProvenanceUnknown = legacyProvenanceUnknown
    }
}

public struct ScarecrowSummaryVersionPreview: Equatable, Sendable {
    public let recordingID: String
    public let revision: Int
    public let inputDigest: String
    public let version: ScarecrowSummaryVersion
    public let text: String
}

func isSafeSummaryVersionID(_ value: String) -> Bool {
    !value.isEmpty && value.utf8.count <= 128
        && value.unicodeScalars.allSatisfy { scalar in
            scalar.isASCII && (CharacterSet.alphanumerics.contains(scalar) || scalar == "_" || scalar == "-")
        }
}

/// One stored model request, exactly as the owner received it (paged text).
public struct ScarecrowSummaryRequestEntry: Identifiable, Equatable, Sendable {
    public let index: Int
    public let phase: String
    public let requestDigest: String
    public let text: String

    public var id: Int { index }
}

/// Exact request inspection for one retained version; empty for versions with
/// no model call evidence (for example human revisions).
public struct ScarecrowSummaryRequestInspection: Equatable, Sendable {
    public let recordingID: String
    public let versionID: String
    public let entries: [ScarecrowSummaryRequestEntry]
}
