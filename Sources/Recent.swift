import CryptoKit
import Darwin
import Foundation

/// A hit verifies the last invocation and both copies of the product. A miss runs the planner.
private struct Request: Decodable {
    let directory, project, root, data, developer, driver: String
    let config, packages: String?
    let args: [String]
}

struct FileStamp: Decodable {
    struct Chunks: Decodable {
        let size: Int64
        let blocks: [String]
        static let width: Int64 = 1 << 20
    }
    let mode: UInt16
    let digest: String?
    let chunks: Chunks?

    init(mode: UInt16, digest: String) {
        self.mode = mode
        self.digest = digest
        chunks = nil
    }

    init(from decoder: Decoder) throws {
        var parts = try decoder.unkeyedContainer()
        mode = try parts.decode(UInt16.self)
        if let value = try? parts.decode(String.self) {
            digest = value
            chunks = nil
        } else {
            digest = nil
            chunks = try parts.decode(Chunks.self)
        }
        guard parts.isAtEnd else { throw Miss() }
    }
}

private struct Report: Codable {
    let product, key, target, destination, configuration: String
    let source_count: Int
    let entries: [String: Int]
    var cache: String?
    var compiled_units: [String]?
    var cold: Bool?
    var build_service: String?
    var total: Double?
}

private struct Proof: Decodable {
    let request: Request
    let roots: [String]
    let files, driver, pinned: [String: String]
    let product, selected: String
    let mirror, generation: String?
    let tools: [String: [Int64]]
    let contents: [String: FileStamp]
    let report: Report
}

struct Miss: Error {}
private let fs = FileManager.default
private let digits = Array("0123456789abcdef".utf8)

func checksum(_ data: Data) -> String {
    hexString(SHA256.hash(data: data))
}

func hexString<Bytes: Sequence>(_ data: Bytes) -> String where Bytes.Element == UInt8 {
    var bytes = [UInt8]()
    bytes.reserveCapacity(64)
    for byte in data {
        bytes.append(digits[Int(byte >> 4)])
        bytes.append(digits[Int(byte & 15)])
    }
    return String(decoding: bytes, as: UTF8.self)
}

func digest(_ path: String) throws -> String {
    try checksum(Data(contentsOf: URL(fileURLWithPath: path)))
}

func resolved(_ path: String) throws -> String {
    guard let ptr = realpath(path, nil) else { throw Miss() }
    defer { free(ptr) }
    return String(cString: ptr)
}

func selectedDeveloper() throws -> String {
    if let path = ProcessInfo.processInfo.environment["DEVELOPER_DIR"], !path.isEmpty {
        return try resolved(path)
    }
    let tool = Process()
    let pipe = Pipe()
    let done = DispatchSemaphore(value: 0)
    tool.executableURL = URL(fileURLWithPath: "/usr/bin/xcode-select")
    tool.arguments = ["-p"]
    tool.standardOutput = pipe
    tool.terminationHandler = { _ in done.signal() }
    try tool.run()
    let data = pipe.fileHandleForReading.readDataToEndOfFile()
    done.wait()
    guard tool.terminationStatus == 0 else { throw Miss() }
    return String(decoding: data, as: UTF8.self).trimmingCharacters(in: .newlines)
}

private func verifyFiles(_ map: [String: String]) throws {
    for (path, expected) in map {
        guard try digest(path) == expected else { throw Miss() }
    }
}

private func verifyTools(_ tools: [String: [Int64]]) throws {
    guard !tools.isEmpty else { throw Miss() }
    for (path, expected) in tools {
        var info = stat()
        guard stat(path, &info) == 0 else {
            if errno == ENOENT && expected.isEmpty { continue }
            throw Miss()
        }
        let modified = Int64(info.st_mtimespec.tv_sec) * 1_000_000_000 + Int64(info.st_mtimespec.tv_nsec)
        let changed = Int64(info.st_ctimespec.tv_sec) * 1_000_000_000 + Int64(info.st_ctimespec.tv_nsec)
        guard expected == [Int64(info.st_dev), Int64(bitPattern: info.st_ino), Int64(info.st_mode),
                           info.st_size, modified, changed] else { throw Miss() }
    }
}

private struct Read {
    let path: String
    let size: Int64?
    let mode: UInt16?
    let start: Int64
    let length: Int?
    let expected: String

    func verify() throws {
        let fd = open(path, O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { throw Miss() }
        defer { close(fd) }
        var meta = stat()
        guard fstat(fd, &meta) == 0, meta.st_mode & S_IFMT == S_IFREG,
              meta.st_size >= 0, size == nil || meta.st_size == size,
              mode == nil || meta.st_mode & 0o7777 == mode else { throw Miss() }
        let length = length ?? Int(meta.st_size)
        let width = Int(FileStamp.Chunks.width)
        if length > width {
            var hash = SHA256()
            var buffer = Data(count: width)
            var offset = 0
            while offset < length {
                let n = min(buffer.count, length - offset)
                let actual = buffer.withUnsafeMutableBytes { pread(fd, $0.baseAddress, n, start + Int64(offset)) }
                guard actual == n else { throw Miss() }
                hash.update(data: buffer.prefix(n))
                offset += n
            }
            guard hexString(hash.finalize()) == expected else { throw Miss() }
            return
        }
        var data = Data(count: length)
        if length > 0 {
            let actual = data.withUnsafeMutableBytes { pread(fd, $0.baseAddress, length, start) }
            guard actual == length else { throw Miss() }
        }
        guard checksum(data) == expected else { throw Miss() }
    }
}

private final class Verdict: @unchecked Sendable {
    private var failed = false
    private let lock = NSLock()

    func reject() {
        lock.lock()
        failed = true
        lock.unlock()
    }

    func requireSuccess() throws {
        lock.lock()
        defer { lock.unlock() }
        if failed { throw Miss() }
    }
}

private func verifyAll(_ count: Int, _ check: @Sendable (Int) throws -> Void) throws {
    let result = Verdict()
    DispatchQueue.concurrentPerform(iterations: count) { i in
        do {
            try check(i)
        } catch {
            result.reject()
        }
    }
    try result.requireSuccess()
}

private func verifyContents(_ reads: [Read]) throws {
    try verifyAll(reads.count) { try reads[$0].verify() }
}

private func treeReads(_ base: String, roots: [String], input: [String: String]? = nil,
                       bundle: [String: FileStamp]? = nil) throws -> [Read] {
    var seen: Set<String> = []
    var reads: [Read] = []
    func visit(_ relative: String, _ kind: UInt8 = UInt8(DT_UNKNOWN)) throws {
        let path = relative.isEmpty ? base : base + "/" + relative
        // The open file descriptor supplies the exact size and mode. Avoid a second
        // path lookup when the directory entry already identifies the file type.
        let form: mode_t
        switch Int32(kind) {
        case DT_REG: form = S_IFREG
        case DT_DIR: form = S_IFDIR
        case DT_UNKNOWN:
            var metadata = stat()
            guard lstat(path, &metadata) == 0 else { throw Miss() }
            form = metadata.st_mode & S_IFMT
        default: throw Miss()
        }
        switch form {
        case S_IFDIR:
            let fd = open(path, O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW)
            guard fd >= 0 else { throw Miss() }
            guard let dir = fdopendir(fd) else { close(fd); throw Miss() }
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
                guard let child = name else { throw Miss() }
                if child == "." || child == ".." || (input != nil && source_ignored(child) != 0) { continue }
                try visit(relative.isEmpty ? child : relative + "/" + child, entry.pointee.d_type)
            }
        case S_IFREG:
            if let files = bundle {
                guard !relative.isEmpty, let index = files.index(forKey: relative),
                      files[index].key.utf8.elementsEqual(relative.utf8) else { throw Miss() }
            }
            let stamp = bundle?[relative]
            if let expected = input?[relative] ?? stamp?.digest {
                reads.append(Read(path: path, size: nil, mode: stamp?.mode, start: 0,
                                  length: nil, expected: expected))
            } else if let chunks = stamp?.chunks {
                let width = FileStamp.Chunks.width
                let size = chunks.size
                guard size > width,
                      chunks.blocks.count == (size - 1) / width + 1 else { throw Miss() }
                for (index, expected) in chunks.blocks.enumerated() {
                    let start = Int64(index) * width
                    reads.append(Read(path: path, size: size, mode: stamp?.mode, start: start,
                                      length: Int(min(width, size - start)), expected: expected))
                }
            } else {
                throw Miss()
            }
            seen.insert(relative)
        default:
            throw Miss()
        }
    }
    for root in roots {
        let path = root.isEmpty ? base : base + "/" + root
        guard try resolved(path) == path else { throw Miss() }
        try visit(root)
    }
    guard seen.count == (input?.count ?? bundle?.count) else { throw Miss() }
    return reads
}

private func verifyTree(_ base: String, roots: [String], input: [String: String]? = nil,
                        bundle: [String: FileStamp]? = nil) throws {
    try verifyContents(treeReads(base, roots: roots, input: input, bundle: bundle))
}

/// Check all module receipts in one pass. An added file, missing file, wrong mode,
/// symlink or changed byte in any directory rejects the entire batch.
private func verifyDirectories() throws {
    struct Tree: Decodable {
        let root: String
        let files: [String: FileStamp]
        let count: Int
    }
    let data = FileHandle.standardInput.readDataToEndOfFile()
    let trees = try JSONDecoder().decode([Tree].self, from: data)
    var pending = [Read]()
    for tree in trees {
        guard tree.count == tree.files.count, tree.files.values.allSatisfy({ $0.digest != nil }) else {
            throw Miss()
        }
        pending.append(contentsOf: try treeReads(tree.root, roots: [""], bundle: tree.files))
    }
    try verifyContents(pending)
}

private func sourceStamp(_ root: String, _ roots: [String], _ latest: inout timespec) throws -> Data? {
    var result = Data()
    for relative in roots {
        let path = root + "/" + relative
        guard try resolved(path) == path else { throw Miss() }
        var bytes = [UInt8](repeating: 0, count: 32)
        guard source_generation(path, &bytes, &latest) == 1 else { return nil }
        result.append(contentsOf: bytes)
    }
    return result
}

private func verifyDriver(_ driver: String, _ files: [String: String]) throws {
    let base = (driver as NSString).deletingLastPathComponent + "/Sources"
    for (dir, extensions) in [(driver, ["py"]), (base, ["swift", "h", "c"])] {
        for file in try fs.contentsOfDirectory(atPath: dir) where extensions.contains((file as NSString).pathExtension) {
            guard files[dir + "/" + file] != nil else { throw Miss() }
        }
    }
    try verifyFiles(files)
}

/// Match both the compilation inputs and a staged app before publication.
/// The driver has already parsed the receipt and, if requested, rebound the
/// single checkout path in the property list using the normal build writer.
struct Export: Decodable {
    struct Compiler: Decodable {
        let developer: String
        let tools: [String: [Int64]]
    }
    let tools: Compiler
    let roots: [String]
    let driver, pinned, inputs: [String: String]
    let packages, mirror, generation, config: String?
    let expected: [String: FileStamp]
    let files: [String: FileStamp]?
}

private func verifyExport(_ args: [String]) throws {
    guard args.count == 8 else { throw Miss() }
    let driver = args[2], kit = args[3], root = args[4], config = args[5], app = args[6], info = args[7]
    let path = kit + "/recipe.json"
    let data = try Data(contentsOf: URL(fileURLWithPath: path))
    guard checksum(data) == (kit as NSString).lastPathComponent else { throw Miss() }
    let p = try JSONDecoder().decode(Export.self, from: data)
    try verifyProof(p, driver: driver, kit: kit, root: root, config: config, app: app, info: info)
}

func verifyProof(_ p: Export, driver: String, kit: String, root: String, config: String,
                 app: String, info: String) throws {
    var developer = try selectedDeveloper()
    if developer.hasSuffix(".app") { developer += "/Contents/Developer" }
    let env = ProcessInfo.processInfo.environment
    guard p.tools.developer == developer, env["TOOLCHAINS", default: ""].isEmpty,
          env["XCODE_XCCONFIG_FILE", default: ""].isEmpty else { throw Miss() }

    func checkInputs() throws {
        try verifyTools(p.tools.tools)
        try verifyDriver(driver, p.driver)
        try verifyFiles(p.pinned)
        if let expected = p.config {
            guard try digest(config) == expected else { throw Miss() }
        } else if !config.isEmpty { throw Miss() }
        if let mirror = p.packages {
            if p.generation == nil || mirrorGeneration(mirror) != p.generation {
                guard try mirrorFingerprint(mirror) == p.mirror else { throw Miss() }
            }
        } else if p.mirror != nil || p.generation != nil { throw Miss() }
    }

    try checkInputs()
    var latest = timespec()
    let before = try sourceStamp(root, p.roots, &latest)
    let expected: [String: FileStamp]
    if app.isEmpty {
        guard let files = p.files else { throw Miss() }
        expected = files
    } else {
        var files = p.expected
        guard let stamp = files["Info.plist"] else { throw Miss() }
        files["Info.plist"] = FileStamp(mode: stamp.mode, digest: info)
        expected = files
    }
    try verifyAll(2) { task in
        if task == 0 {
            do { try verifyTree(root, roots: p.roots, input: p.inputs) }
            catch {
                fputs("Source inputs changed. Build from source.\n", stderr)
                throw error
            }
        } else {
            let folder = app.isEmpty ? kit + "/payload" : app
            do { try verifyTree(folder, roots: [""], bundle: expected) }
            catch {
                fputs(app.isEmpty ? "Object or resource inputs changed.\n" : "Saved build output differs.\n", stderr)
                throw error
            }
        }
    }
    try checkInputs()
    if let before {
        guard try sourceStamp(root, p.roots, &latest) == before else { throw Miss() }
    } else {
        try verifyTree(root, roots: p.roots, input: p.inputs)
    }
}

private func verify(_ args: [String], driver: String) throws -> Report {
    func value(_ keys: String...) throws -> String? {
        for i in args.indices.reversed() {
            let parts = args[i].split(separator: "=", maxSplits: 1, omittingEmptySubsequences: false)
            guard let key = parts.first, keys.contains(String(key)) else { continue }
            guard parts.count == 2 || i + 1 < args.count else { throw Miss() }
            let path = parts.count == 2 ? String(parts[1]) : args[i + 1]
            return try resolved((path as NSString).expandingTildeInPath)
        }
        return nil
    }
    let env = ProcessInfo.processInfo.environment
    guard !args.contains("--cold"), !args.contains("--repair"), !args.contains("plan"),
          env["TOOLCHAINS", default: ""].isEmpty, env["XCODE_XCCONFIG_FILE", default: ""].isEmpty else {
        throw Miss()
    }
    let project: String
    let cwd = fs.currentDirectoryPath
    if let path = try value("-project") {
        project = path
    } else {
        let choices = try fs.contentsOfDirectory(atPath: cwd).filter { $0.hasSuffix(".xcodeproj") }
        guard choices.count == 1 else { throw Miss() }
        project = try resolved(choices[0])
    }
    let root = (project as NSString).deletingLastPathComponent
    let data = try value("-derivedDataPath") ?? root + "/.build/rapid"
    let cache = data + "/Rapid.noindex"
    guard try resolved(cache) == cache else { throw Miss() }
    let fd = open(cache + "/build.lock", O_RDONLY | O_NONBLOCK | O_NOFOLLOW)
    guard fd >= 0 else { throw Miss() }
    defer { close(fd) }
    guard flock(fd, LOCK_SH) == 0 else { throw Miss() }
    let bytes = try Data(contentsOf: URL(fileURLWithPath: cache + "/recent.json"))
    let seal = try JSONDecoder().decode(String.self, from: Data(contentsOf: URL(fileURLWithPath: cache + "/recent.sha256")))
    guard checksum(bytes) == seal else { throw Miss() }
    let p = try JSONDecoder().decode(Proof.self, from: bytes)
    let req = p.request
    guard req.args == args, req.directory == cwd, req.project == project, req.root == root,
          req.data == data, req.driver == driver, req.developer == env["DEVELOPER_DIR", default: ""],
          try req.config == value("--config"), try req.packages == value("--packages", "-clonedSourcePackagesDirPath"),
          try p.selected == selectedDeveloper() else { throw Miss() }
    @Sendable func checkMirror() throws {
        if let mirror = req.packages {
            guard let stamp = p.mirror else { throw Miss() }
            if let hint = p.generation {
                guard mirrorGeneration(mirror) == hint else { throw Miss() }
            } else {
                guard try mirrorFingerprint(mirror) == stamp else { throw Miss() }
            }
        } else if p.mirror != nil { throw Miss() }
    }

    // This stamp lives only for one invocation. It brackets the full byte checks
    // on both the sources and products. Unsupported filesystems use two reads.
    var latest = timespec()
    let before = try sourceStamp(root, p.roots, &latest)
    // A more recent file makes an edit likely. Check source bytes first so a
    // miss can start planning without reading two app bundles. Timestamps can
    // change even for identical content, so they never decide a hit or a miss.
    var receipt = stat()
    guard lstat(cache + "/recent.json", &receipt) == 0 else { throw Miss() }
    let written = receipt.st_mtimespec
    let sourcesFirst = before != nil && (latest.tv_sec, latest.tv_nsec) > (written.tv_sec, written.tv_nsec)
    if sourcesFirst { try verifyTree(root, roots: p.roots, input: p.files) }

    @Sendable func checkMetadata() throws {
        try verifyTools(p.tools)
        try verifyDriver(driver, p.driver)
        try verifyFiles(p.pinned)
        if before == nil { try verifyTree(root, roots: p.roots, input: p.files) }
    }

    let inputs: [@Sendable () throws -> Void] = [checkMetadata, checkMirror]
    let products = [p.product, p.report.product]
    // A direct hit serves an existing app. No build action consumes package files.
    // Compare the recorded generation after checking both apps. When a mirror
    // needs a content walk, retain the checks on both sides of verification.
    if p.generation != nil {
        try checkMetadata()
    } else {
        try verifyAll(inputs.count) { try inputs[$0]() }
    }
    try verifyAll(products.count + (before != nil && !sourcesFirst ? 1 : 0)) { i in
        if i == products.count {
            try verifyTree(root, roots: p.roots, input: p.files)
        } else {
            try verifyTree(products[i], roots: [""], bundle: p.contents)
        }
    }
    let final = inputs + [{
        var last = timespec()
        if let before, try sourceStamp(root, p.roots, &last) != before { throw Miss() }
    }]
    try verifyAll(final.count) { try final[$0]() }
    return p.report
}

@main
private struct Recent {
    static func main() {
        do {
            if CommandLine.arguments.dropFirst().first == "--verify-export" {
                try verifyExport(CommandLine.arguments)
                return
            }
            if CommandLine.arguments.count >= 4 && CommandLine.arguments[1] == "--input-digests" {
                let roots = Array(CommandLine.arguments.dropFirst(3))
                FileHandle.standardOutput.write(try sourceDigests(CommandLine.arguments[2], roots: roots))
                return
            }
            if CommandLine.arguments.count == 3 && CommandLine.arguments[1] == "--mirror" {
                print(try mirrorFingerprint(CommandLine.arguments[2]))
                return
            }
            if CommandLine.arguments.count == 3 && CommandLine.arguments[1] == "--contents" {
                FileHandle.standardOutput.write(try productContents(CommandLine.arguments[2]))
                return
            }
            if CommandLine.arguments.count == 5 && CommandLine.arguments[1] == "--mirror-identity" {
                let args = CommandLine.arguments
                let (stamp, generation) = try mirrorIdentity(args[2], hint: args[3], previous: args[4])
                print(generation ?? "-", stamp)
                return
            }
            if CommandLine.arguments.count == 2 && CommandLine.arguments[1] == "--verify-trees" {
                try verifyDirectories()
                return
            }
            let start = DispatchTime.now()
            guard CommandLine.arguments.count >= 2 else { throw Miss() }
            let args = Array(CommandLine.arguments.dropFirst(2))
            let driver = try resolved(CommandLine.arguments[1])
            if args.first == "restore" {
                try restore(args, driver: driver, start: start)
                return
            }
            var report = try verify(args, driver: driver)
            report.total = Double(DispatchTime.now().uptimeNanoseconds - start.uptimeNanoseconds) / 1e9
            report.cache = "local"
            report.cold = false
            report.build_service = "unused"
            report.compiled_units = []
            if args.contains("--json") {
                let encoder = JSONEncoder()
                encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
                print(String(decoding: try encoder.encode(report), as: UTF8.self))
            } else {
                print(report.product)
                fputs(String(format: "%.3fs  0 units compiled  product cache local\n", report.total!), stderr)
            }
        } catch {
            exit(4)
        }
    }
}
