import Foundation

/// Incremental, bounded tail of one selected log. Incomplete UTF-8 lines remain bytes until newline.
class LogTailReader {
    let readBudget = 64 * 1024
    let lineLimit = 4096
    let entryLimit = 200
    let retainedBudget = 128 * 1024
    private(set) var bytesRead = 0
    private(set) var readOperations = 0
    private var path: URL?
    private var inode: UInt64 = 0
    private var stamp: Date?
    private var offset: UInt64 = 0
    private var anchor = Data()
    private var pending = Data()
    private var discarding = false
    private var entries: [LogEntry] = []
    private var retainedBytes = 0
    private var nextID = 0

    func reset() {
        path = nil; inode = 0; stamp = nil; offset = 0
        anchor.removeAll(); pending.removeAll(); entries.removeAll()
        retainedBytes = 0; discarding = false
    }

    func read(from url: URL) throws -> [LogEntry]? {
        let attributes = try FileManager.default.attributesOfItem(atPath: url.path)
        let size = (attributes[.size] as? NSNumber)?.uint64Value ?? 0
        let fileID = (attributes[.systemFileNumber] as? NSNumber)?.uint64Value ?? 0
        let modified = attributes[.modificationDate] as? Date
        var restart = path != url || fileID != inode || size < offset
        if !restart && size == offset && modified == stamp { return nil }
        let file = try FileHandle(forReadingFrom: url)
        defer { try? file.close() }
        readOperations += 1
        if !restart && !anchor.isEmpty {
            try file.seek(toOffset: offset - UInt64(anchor.count))
            let previous = try file.read(upToCount: anchor.count) ?? Data()
            bytesRead += previous.count
            restart = previous != anchor
        }
        if restart || size - min(size, offset) > UInt64(readBudget) {
            entries.removeAll(keepingCapacity: true); retainedBytes = 0
            pending.removeAll(keepingCapacity: true)
            offset = size > UInt64(readBudget) ? size - UInt64(readBudget) : 0
            discarding = offset > 0
            restart = true
        }
        path = url; inode = fileID; stamp = modified
        try file.seek(toOffset: offset)
        let data = try file.read(upToCount: min(readBudget, Int(size - offset))) ?? Data()
        bytesRead += data.count; offset += UInt64(data.count)
        var changed = restart
        for byte in data {
            if byte == 10 {
                if !discarding && !pending.isEmpty {
                    let line = String(decoding: pending, as: UTF8.self)
                    if !line.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                        entries.append(parse(line)); retainedBytes += pending.count; changed = true
                        while entries.count > entryLimit || retainedBytes > retainedBudget {
                            retainedBytes -= entries.removeFirst().rawLine.utf8.count
                        }
                    }
                }
                pending.removeAll(keepingCapacity: true); discarding = false
            } else if !discarding {
                if pending.count < lineLimit { pending.append(byte) }
                else { pending.removeAll(keepingCapacity: true); discarding = true }
            }
        }
        let anchorCount = min(64, Int(offset))
        try file.seek(toOffset: offset - UInt64(anchorCount))
        anchor = try file.read(upToCount: anchorCount) ?? Data()
        bytesRead += anchor.count
        return changed ? entries : nil
    }

    private func parse(_ line: String) -> LogEntry {
        defer { nextID += 1 }
        if line.hasPrefix("{"), let data = line.data(using: .utf8),
           let object = try? JSONDecoder().decode([String: JSONValue].self, from: data) {
            let timestamp = object["timestampUTC"]?.stringValue ?? object["ts"]?.stringValue ?? object["at"]?.stringValue
            let event = object["event"]?.stringValue ?? object["action"]?.stringValue ?? "event"
            let decision = object["decisionCode"]?.stringValue ?? object["decision"]?.stringValue
            let level = ["fail", "error", "denied", "circuit"].contains(where: event.contains) ? "WARN" : "INFO"
            return LogEntry(id: nextID, timestamp: timestamp, level: level, summary: decision.map { "\(event) (\($0))" } ?? event, rawLine: line)
        }
        let lower = line.lowercased()
        let level = ["error", "traceback", "exception"].contains(where: lower.contains) ? "ERROR" : (lower.contains("warn") ? "WARN" : "INFO")
        return LogEntry(id: nextID, timestamp: nil, level: level, summary: line, rawLine: line)
    }
}
