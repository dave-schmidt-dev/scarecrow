import Darwin
import Foundation
import ScarecrowShared

extension ScarecrowLocalRecorderViewModel {
    // MARK: - Staged File Persistence (0600, atomic, never UserDefaults)

    func loadStagedAgendaFromDisk() {
        guard let fileURL = stagedAgendaFileURL else { return }
        let fd = Darwin.open(fileURL.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        if fd < 0 {
            var statBuf = Darwin.stat()
            if errno == ENOENT, Darwin.lstat(fileURL.path, &statBuf) != 0 { return }
            agendaNotice = Self.agendaFileUnreadableCopy
            return
        }
        defer { Darwin.close(fd) }
        var info = Darwin.stat()
        guard Darwin.fstat(fd, &info) == 0,
              (info.st_mode & S_IFMT) == S_IFREG,
              info.st_size >= 0, info.st_size <= Int64(ScarecrowAgendaState.maxAgendaBytes) else {
            agendaNotice = Self.agendaFileUnreadableCopy
            return
        }
        let data = FileHandle(fileDescriptor: fd, closeOnDealloc: false).readDataToEndOfFile()
        guard let decoded = ScarecrowAgendaDocument.decode(data) else {
            agendaNotice = Self.agendaFileUnreadableCopy
            return
        }
        if !decoded.isEmpty {
            stagedAgenda = decoded
            agenda = ScarecrowAgendaState(staged: decoded)
        }
    }

    func writeStagedAgendaToDisk(_ document: ScarecrowAgendaDocument) {
        guard let directory = agendaStagingDirectory, let targetURL = stagedAgendaFileURL else { return }
        do {
            try ScarecrowPrivateFiles.createDirectory(at: directory, withIntermediateDirectories: true)
            var data = try JSONSerialization.data(withJSONObject: document.wireDictionary, options: [.prettyPrinted, .sortedKeys])
            data.append(0x0A)
            guard data.count <= ScarecrowAgendaState.maxAgendaBytes else { return }
            let tempURL = directory.appendingPathComponent(".staged-agenda.\(UUID().uuidString).tmp")
            let fd = Darwin.open(tempURL.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0o600)
            guard fd >= 0 else { agendaNotice = Self.agendaFileUnreadableCopy; return }
            var moved = false
            defer { Darwin.close(fd); if !moved { Darwin.unlink(tempURL.path) } }
            let wroteAll = data.withUnsafeBytes { rawBuffer -> Bool in
                guard let base = rawBuffer.baseAddress else { return true }
                var offset = 0
                while offset < rawBuffer.count {
                    let written = Darwin.write(fd, base.advanced(by: offset), rawBuffer.count - offset)
                    if written <= 0 { if errno == EINTR { continue }; return false }
                    offset += written
                }
                return true
            }
            guard Darwin.fchmod(fd, mode_t(0o600)) == 0, wroteAll,
                  Darwin.fsync(fd) == 0, Darwin.rename(tempURL.path, targetURL.path) == 0 else {
                agendaNotice = Self.agendaFileUnreadableCopy; return
            }
            moved = true
        } catch {
            agendaNotice = Self.agendaFileUnreadableCopy
        }
    }

    func deleteStagedAgendaFile() {
        stagedAgenda = nil
        guard let targetURL = stagedAgendaFileURL else { return }
        _ = Darwin.unlink(targetURL.path)
    }
}
