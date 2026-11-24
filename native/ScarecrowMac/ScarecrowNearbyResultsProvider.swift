import Darwin
import Foundation
import ScarecrowShared

/// Serves one immutable, versioned result snapshot for the authenticated pair.
/// Extraction is paged at one archive revision before nearby chunking.
@MainActor
public final class ScarecrowNearbyResultsProvider {
    private struct Ledger: Codable, Equatable {
        let version: Int
        let pairID: String
        let sessionID: String
        let manifestDigest: String
        let revision: Int
        let contentDigest: String

        enum CodingKeys: String, CodingKey {
            case version = "v"
            case pairID = "pair_id"
            case sessionID = "session_id"
            case manifestDigest = "manifest_digest"
            case revision
            case contentDigest = "content_digest"
        }
    }

    public let recordingsDirectory: URL
    public let pairID: String
    private let pages: any ScarecrowNearbyResultPageProviding
    private let fence: @MainActor () -> Bool
    private let pageBudget: Int
    private static let maximumPages = 64

    public init(
        recordingsDirectory: URL,
        pairID: String,
        pages: any ScarecrowNearbyResultPageProviding,
        pageBudget: Int = ScarecrowMacBridgeResultPageProvider.pageByteBudget,
        fence: @escaping @MainActor () -> Bool = { true }
    ) {
        self.recordingsDirectory = recordingsDirectory.standardizedFileURL
        self.pairID = pairID
        self.pages = pages
        self.pageBudget = max(4096, min(pageBudget, 120_000))
        self.fence = fence
    }

    public func payload(
        for source: ScarecrowNearbyResultSource
    ) async throws -> ScarecrowNearbyResultPayload {
        let delivery = try await beginDelivery(for: source)
        defer { delivery.release() }
        return delivery.payload
    }

    func beginDelivery(
        for source: ScarecrowNearbyResultSource
    ) async throws -> ScarecrowNearbyResultDelivery {
        guard source.pairID == pairID else {
            throw ScarecrowNearbyResultsProviderError.unavailable
        }
        guard fence() else { throw ScarecrowNearbyResultsProviderError.fenced }
        let ownership = try ScarecrowMacResultOwnership.verify(
            recordingsDirectory: recordingsDirectory, source: source)
        let permit = try ScarecrowNearbyResultReadPermit.acquire(
            recordingsRoot: recordingsDirectory,
            address: ownership.directory.lastPathComponent)
        var handedOff = false
        defer { if !handedOff { permit.release() } }
        guard fence(),
              (try? permit.checkCurrent()) != nil,
              (try? ScarecrowMacResultOwnership.verify(
                recordingsDirectory: recordingsDirectory, source: source)) != nil else {
            throw ScarecrowNearbyResultsProviderError.fenced
        }

        var cursor: Int? = 0
        var summaryCursor = 0
        var pagesRead = 0
        var identity: (
            revision: Int,
            sourceDigest: String,
            extractionDigest: String,
            labelTotal: Int?
        )?
        var summaryParts: [String] = []
        var currency: ScarecrowNearbyResultSummaryCurrency = .current
        var labels: [ScarecrowNearbyResultLabel] = []
        while let labelCursor = cursor {
            pagesRead += 1
            guard pagesRead <= Self.maximumPages else {
                throw ScarecrowNearbyResultsProviderError.archiveChanged
            }
            let page: ScarecrowNearbyResultPage
            do {
                page = try await pages.page(
                    sessionID: source.sessionID,
                    pairID: source.pairID,
                    manifestDigest: source.manifestDigest,
                    cursor: labelCursor,
                    summaryCursor: summaryCursor,
                    byteBudget: pageBudget,
                    expectedRevision: identity?.revision,
                    expectedSourceDigest: identity?.sourceDigest)
            } catch let error as ScarecrowNearbyResultsProviderError {
                throw error
            } catch {
                throw ScarecrowNearbyResultsProviderError.notReady
            }
            if let identity {
                guard page.revision == identity.revision,
                      page.sourceDigest == identity.sourceDigest,
                      page.extractionDigest == identity.extractionDigest,
                      page.labelTotal == identity.labelTotal,
                      page.summaryCurrency == currency else {
                    // The archive moved between pages; never publish a mixed view.
                    throw ScarecrowNearbyResultsProviderError.archiveChanged
                }
            } else {
                identity = (
                    page.revision,
                    page.sourceDigest,
                    page.extractionDigest,
                    page.labelTotal)
                currency = page.summaryCurrency
            }
            guard page.summaryCursor >= summaryCursor,
                  page.summaryCursor
                    == summaryCursor + page.summaryChunk.utf8.count else {
                throw ScarecrowNearbyResultsProviderError.archiveChanged
            }
            summaryParts.append(page.summaryChunk)
            summaryCursor = page.summaryCursor
            if let nextCursor = page.nextCursor, nextCursor <= labelCursor {
                throw ScarecrowNearbyResultsProviderError.archiveChanged
            }
            guard page.summaryComplete else {
                guard cursor == labelCursor, cursor == 0 else {
                    throw ScarecrowNearbyResultsProviderError.archiveChanged
                }
                continue
            }
            labels.append(contentsOf: page.labels)
            guard labels.count <= ScarecrowNearbyResultsVersion.maximumLabels else {
                throw ScarecrowNearbyResultsProviderError.archiveChanged
            }
            cursor = page.nextCursor
        }
        let summaryText = summaryParts.joined()

        var seen = Set<String>()
        for label in labels where !seen.insert(label.entryID).inserted {
            throw ScarecrowNearbyResultsProviderError.archiveChanged
        }
        guard identity?.labelTotal == nil || identity?.labelTotal == labels.count else {
            throw ScarecrowNearbyResultsProviderError.archiveChanged
        }
        let content: ScarecrowNearbyResultContent
        do {
            content = try ScarecrowNearbyResultContent(
                source: source,
                summary: summaryText.isEmpty ? nil : ScarecrowNearbyResultSummary(
                    text: summaryText, currency: currency),
                labels: labels.sorted { $0.entryID < $1.entryID })
        } catch {
            throw ScarecrowNearbyResultsProviderError.archiveChanged
        }
        let digest = try content.contentDigest()
        let revision: Int
        do {
            revision = try durableRevision(for: source, contentDigest: digest)
        } catch let error as ScarecrowNearbyResultsProviderError {
            throw error
        } catch {
            throw ScarecrowNearbyResultsProviderError.notReady
        }
        // Final release fence: pairing generation and archive ownership are
        // checked again before any derived byte leaves the Mac.
        guard fence(),
              (try? permit.checkCurrent()) != nil,
              (try? ScarecrowMacResultOwnership.verify(
                recordingsDirectory: recordingsDirectory, source: source)) != nil else {
            throw ScarecrowNearbyResultsProviderError.fenced
        }
        do {
            let payload = try ScarecrowNearbyResultPayload(content: content, revision: revision)
            handedOff = true
            return ScarecrowNearbyResultDelivery(
                payload: payload,
                permit: permit,
                source: source,
                recordingsDirectory: recordingsDirectory,
                validatePair: fence)
        } catch {
            throw ScarecrowNearbyResultsProviderError.archiveChanged
        }
    }

    private var ledgerDirectory: URL {
        recordingsDirectory.appendingPathComponent(".nearby-results", isDirectory: true)
    }

    private func ledgerURL(for source: ScarecrowNearbyResultSource) -> URL {
        ledgerDirectory.appendingPathComponent("\(source.sessionID).json")
    }

    private func readLedger(for source: ScarecrowNearbyResultSource) throws -> Ledger? {
        let url = ledgerURL(for: source)
        let fd = open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        if fd < 0, errno == ENOENT { return nil }
        guard fd >= 0 else { throw ScarecrowNearbyResultsProviderError.notReady }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        var info = stat()
        guard fstat(fd, &info) == 0,
              (info.st_mode & S_IFMT) == S_IFREG,
              info.st_uid == getuid(),
              (info.st_mode & 0o777) == 0o600,
              info.st_size <= 4096,
              let data = try handle.read(upToCount: 4097),
              data.count <= 4096,
              Int64(data.count) == info.st_size else {
            throw ScarecrowNearbyResultsProviderError.notReady
        }
        var finalInfo = stat()
        guard fstat(fd, &finalInfo) == 0,
              info.st_dev == finalInfo.st_dev,
              info.st_ino == finalInfo.st_ino,
              info.st_size == finalInfo.st_size,
              let ledger = try? JSONDecoder().decode(Ledger.self, from: data),
              ledger.version == 1,
              ledger.pairID == source.pairID,
              ledger.sessionID == source.sessionID,
              ledger.manifestDigest == source.manifestDigest,
              ledger.revision >= 1,
              ledger.revision <= ScarecrowNearbyResultsVersion.maximumRevision,
              ScarecrowHex.isLowercaseSHA256(ledger.contentDigest) else {
            throw ScarecrowNearbyResultsProviderError.notReady
        }
        return ledger
    }

    /// Serializes cross-process revision allocation and writes the ledger
    /// before any result bytes can be sent.
    private func durableRevision(
        for source: ScarecrowNearbyResultSource,
        contentDigest: String
    ) throws -> Int {
        try ScarecrowPrivateFiles.createDirectory(at: ledgerDirectory)
        let directoryFD = open(ledgerDirectory.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        guard directoryFD >= 0 else { throw ScarecrowNearbyResultsProviderError.notReady }
        defer { _ = close(directoryFD) }
        var directoryInfo = stat()
        var linkedDirectoryInfo = stat()
        guard fstat(directoryFD, &directoryInfo) == 0,
              lstat(ledgerDirectory.path, &linkedDirectoryInfo) == 0,
              (directoryInfo.st_mode & S_IFMT) == S_IFDIR,
              directoryInfo.st_uid == getuid(),
              (directoryInfo.st_mode & 0o777) == 0o700,
              directoryInfo.st_dev == linkedDirectoryInfo.st_dev,
              directoryInfo.st_ino == linkedDirectoryInfo.st_ino else {
            throw ScarecrowNearbyResultsProviderError.notReady
        }
        let lockName = source.sessionID + ".lock"
        let lockFD = lockName.withCString {
            openat(directoryFD, $0, O_CREAT | O_RDWR | O_NOFOLLOW | O_NONBLOCK, 0o600)
        }
        guard lockFD >= 0 else { throw ScarecrowNearbyResultsProviderError.notReady }
        defer { _ = close(lockFD) }
        var lockInfo = stat()
        var linkedLockInfo = stat()
        guard fstat(lockFD, &lockInfo) == 0,
              lockName.withCString({
                  fstatat(directoryFD, $0, &linkedLockInfo, AT_SYMLINK_NOFOLLOW)
              }) == 0,
              (lockInfo.st_mode & S_IFMT) == S_IFREG,
              lockInfo.st_uid == getuid(),
              (lockInfo.st_mode & 0o777) == 0o600,
              lockInfo.st_dev == linkedLockInfo.st_dev,
              lockInfo.st_ino == linkedLockInfo.st_ino else {
            throw ScarecrowNearbyResultsProviderError.notReady
        }
        guard flock(lockFD, LOCK_EX | LOCK_NB) == 0 else {
            throw ScarecrowNearbyResultsProviderError.busy
        }
        defer { _ = flock(lockFD, LOCK_UN) }

        let ledger = try readLedger(for: source)
        if let ledger, ledger.contentDigest == contentDigest {
            return ledger.revision
        }
        guard (ledger?.revision ?? 0) < ScarecrowNearbyResultsVersion.maximumRevision else {
            throw ScarecrowNearbyResultsProviderError.notReady
        }
        let revision = (ledger?.revision ?? 0) + 1
        try writeLedger(
            Ledger(
                version: 1,
                pairID: source.pairID,
                sessionID: source.sessionID,
                manifestDigest: source.manifestDigest,
                revision: revision,
                contentDigest: contentDigest),
            for: source)
        return revision
    }

    private func writeLedger(_ ledger: Ledger, for source: ScarecrowNearbyResultSource) throws {
        try ScarecrowPrivateFiles.createDirectory(at: ledgerDirectory)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        try encoder.encode(ledger).writeOwnerOnly(to: ledgerURL(for: source))
        let fileFD = open(ledgerURL(for: source).path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fileFD >= 0 else { throw ScarecrowNearbyResultsProviderError.notReady }
        defer { _ = close(fileFD) }
        var fileInfo = stat()
        guard fstat(fileFD, &fileInfo) == 0,
              (fileInfo.st_mode & S_IFMT) == S_IFREG,
              fileInfo.st_uid == getuid(),
              (fileInfo.st_mode & 0o777) == 0o600,
              fsync(fileFD) == 0 else {
            throw ScarecrowNearbyResultsProviderError.notReady
        }
        let directoryFD = open(ledgerDirectory.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        guard directoryFD >= 0 else { throw ScarecrowNearbyResultsProviderError.notReady }
        defer { _ = close(directoryFD) }
        guard fsync(directoryFD) == 0 else {
            throw ScarecrowNearbyResultsProviderError.notReady
        }
    }
}
