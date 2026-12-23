import CryptoKit
import Darwin
import Foundation

/// Hash full file contents in parallel. Records include the relative name, mode and size.
/// Only regular files and directories are allowed in the app bundle.
private struct Input {
    let path: String
    let relative: String
    let mode: UInt16
    let size: Int64
}

private final class Results: @unchecked Sendable {
    private let lock = NSLock()
    private var rows: [Data?]

    init(count: Int) { rows = Array(repeating: nil, count: count) }

    func set(_ value: Data, at index: Int) {
        lock.lock()
        rows[index] = value
        lock.unlock()
    }

    func hex(_ index: Int) throws -> String {
        guard let data = rows[index] else { throw Miss() }
        return hexString(data)
    }

    func finish() throws -> String {
        var data = Data()
        data.reserveCapacity(rows.count * 32)
        for row in rows {
            guard let row else { throw Miss() }
            data.append(row)
        }
        return checksum(data)
    }
}

private func inputs(_ root: String, source: String? = nil) throws -> [Input] {
    var entries = [Input]()
    func visit(_ path: String, _ relative: String) throws {
        var st = stat()
        guard lstat(path, &st) == 0 else { throw Miss() }
        if st.st_mode & S_IFMT == S_IFREG {
            entries.append(Input(path: path, relative: relative, mode: st.st_mode, size: st.st_size))
        } else if st.st_mode & S_IFMT == S_IFDIR {
            guard let dir = opendir(path) else { throw Miss() }
            defer { closedir(dir) }
            while true {
                errno = 0
                guard let entry = readdir(dir) else {
                    if errno != 0 { throw Miss() }
                    break
                }
                let length = Int(entry.pointee.d_namlen)
                let name = withUnsafeBytes(of: &entry.pointee.d_name) {
                    String(bytes: $0.prefix(length), encoding: .utf8)
                }
                guard let name else { throw Miss() }
                if name != "." && name != ".." && (source == nil || source_ignored(name) == 0) {
                    try visit(path + "/" + name, relative + "/" + name)
                }
            }
        } else {
            throw Miss()
        }
    }
    try visit(root, source ?? "")
    return entries
}

private struct Block {
    let file: Input
    let offset: Int64
    let size: Int

    func hash() throws -> Data {
        let fd = open(file.path, O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { throw Miss() }
        defer { close(fd) }
        var st = stat()
        guard fstat(fd, &st) == 0, st.st_mode == file.mode, st.st_size == file.size else { throw Miss() }
        var data = Data(count: size)
        if size > 0 {
            let n = data.withUnsafeMutableBytes { pread(fd, $0.baseAddress, size, offset) }
            guard n == size else { throw Miss() }
        }
        return Data(SHA256.hash(data: data))
    }
}

/// Return one SHA-256 per source file. Bundle inventories use a different shape
/// and include all directory entries, even ones ignored by the source walk.
func sourceDigests(_ base: String, roots: [String]) throws -> Data {
    let files = try roots.flatMap { root in
        let path = base + "/" + root
        guard try resolved(path) == path else { throw Miss() }
        return try inputs(path, source: root)
    }
    let hashes = Results(count: files.count)
    // Limit simultaneous full-file allocations. The portable reader handles
    // large assets and paths that cannot be represented as UTF-8.
    guard files.allSatisfy({ (0...8388608).contains($0.size) }) else { throw Miss() }
    let width = min(8, files.count)
    DispatchQueue.concurrentPerform(iterations: width) { worker in
        for i in stride(from: worker, to: files.count, by: width) {
            let file = files[i]
            let block = Block(file: file, offset: 0, size: Int(file.size))
            if let hash = try? block.hash() { hashes.set(hash, at: i) }
        }
    }
    // Preserve pathname bytes, including line breaks and Unicode normalization.
    var result = Data("\(files.count)\0".utf8)
    for (i, file) in files.enumerated() {
        result.append(contentsOf: try hashes.hex(i).utf8)
        result.append(contentsOf: file.relative.utf8)
        result.append(0)
    }
    return result
}

/// Use the same receipt format as the portable verifier. Size binds the final block.
func productContents(_ root: String) throws -> Data {
    let files = try inputs(root)
    let width: Int64 = 1 << 20
    let blocks = files.flatMap { file in
        (0...max(0, file.size - 1) / width).map { index in
            let offset = index * width
            return Block(file: file, offset: offset, size: Int(min(width, file.size - offset)))
        }
    }
    let values = Results(count: blocks.count)
    DispatchQueue.concurrentPerform(iterations: blocks.count) { i in
        if let hash = try? blocks[i].hash() { values.set(hash, at: i) }
    }
    var position = 0
    var response = [String: [Any]](minimumCapacity: files.count)
    for file in files {
        let name = String(file.relative.dropFirst())
        guard response[name] == nil else { throw Miss() }
        var hashes: [String] = []
        while position < blocks.count && blocks[position].file.relative == file.relative {
            hashes.append(try values.hex(position))
            position += 1
        }
        guard !hashes.isEmpty else { throw Miss() }
        let mode = Int(file.mode & 0o7777)
        if hashes.count == 1 {
            response[name] = [mode, hashes[0]]
        } else {
            response[name] = [mode, ["size": file.size, "blocks": hashes] as [String: Any]]
        }
    }
    return try JSONSerialization.data(withJSONObject: response)
}

/// Include the selected offline trees, including ignored files and the selected
/// revision. A framework may link within itself but cannot import untracked bytes.
func mirrorFingerprint(_ root: String) throws -> String {
    guard try resolved(root) == root else { throw Miss() }
    var records = [Data]()
    var tasks = [Block]()
    let width: Int64 = 1 << 20

    func put(_ text: String) {
        records.append(Data("\(text.utf8.count):\(text)".utf8))
    }

    func add(_ path: String, _ rel: String, _ st: stat) {
        put("F \(st.st_mode) \(st.st_size) \(rel)")
        for offset in stride(from: Int64(0), to: st.st_size, by: Int(width)) {
            let item = Input(path: path, relative: rel, mode: st.st_mode, size: st.st_size)
            tasks.append(Block(file: item, offset: offset, size: Int(min(width, st.st_size - offset))))
        }
    }

    func visit(_ rel: String, _ boundary: String, checkout: Bool, depth: Int) throws {
        let path = root + "/" + rel
        var st = stat()
        guard lstat(path, &st) == 0 else { throw Miss() }
        switch st.st_mode & S_IFMT {
        case S_IFDIR:
            put("D \(st.st_mode) \(rel)")
            guard let dir = opendir(path) else { throw Miss() }
            defer { closedir(dir) }
            var names = [String]()
            while true {
                errno = 0
                guard let e = readdir(dir) else {
                    guard errno == 0 else { throw Miss() }
                    break
                }
                let n = Int(e.pointee.d_namlen)
                let raw = withUnsafeBytes(of: &e.pointee.d_name) { String(bytes: $0.prefix(n), encoding: .utf8) }
                guard let name = raw else { throw Miss() }
                if name != "." && name != ".." { names.append(name) }
            }
            for name in names.sorted(by: { $0.utf8.lexicographicallyPrecedes($1.utf8) }) {
                let child = rel + "/" + name
                if checkout && depth == 1 && name == ".git" {
                    // Ignore mutable locks, logs, object databases and indexes.
                    let repo = root + "/" + child
                    guard try resolved(repo) == repo else { throw Miss() }
                    for key in ["HEAD", "refs", "packed-refs"] where access(repo + "/" + key, F_OK) == 0 {
                        try visit(child + "/" + key, boundary, checkout: false, depth: 3)
                    }
                } else {
                    try visit(child, depth == 0 ? root + "/" + child : boundary,
                              checkout: checkout, depth: depth + 1)
                }
            }
        case S_IFREG:
            guard depth > 0 else { throw Miss() }
            add(path, rel, st)
        case S_IFLNK:
            guard depth >= 2, try resolved(path).hasPrefix(boundary + "/") else { throw Miss() }
            let target = try FileManager.default.destinationOfSymbolicLink(atPath: path)
            put("L \(rel.utf8.count) \(rel) \(target)")
        default:
            throw Miss()
        }
    }
    try visit("checkouts", root, checkout: true, depth: 0)
    if access(root + "/artifacts", F_OK) == 0 {
        try visit("artifacts", root, checkout: false, depth: 0)
    } else if errno != ENOENT {
        throw Miss()
    }
    let result = Results(count: tasks.count)
    let parts = tasks
    DispatchQueue.concurrentPerform(iterations: parts.count) { i in
        if let value = try? parts[i].hash() { result.set(value, at: i) }
    }
    var payload = Data()
    for record in records { payload.append(record) }
    payload.append(Data(try result.finish().utf8))
    return checksum(payload)
}


/// Never share the generation stamp across filesystems or use it as the content
/// identity sent to the compiler. It only validates a local, full mirror digest.
func mirrorGeneration(_ root: String) -> String? {
    var digest = [UInt8](repeating: 0, count: 32)
    guard package_generation(root, &digest) == 1 else { return nil }
    return hexString(digest)
}

func mirrorIdentity(_ root: String, hint: String?, previous: String?) throws -> (String, String?) {
    let before = mirrorGeneration(root)
    if let hint, let previous, before == hint { return (previous, hint) }
    let stamp = try mirrorFingerprint(root)
    if let before {
        guard before == mirrorGeneration(root) else { throw Miss() }
    }
    return (stamp, before)
}
