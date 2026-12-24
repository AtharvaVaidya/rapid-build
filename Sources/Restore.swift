import Darwin
import Foundation

/// Only accelerate an explicit restore into a new directory. The regular driver
/// handles other argument forms, existing destinations and non-cloning volumes.
private struct Destination {
    let kit, project, root, output, config: String
    let scheme, mirror: String?

    init(_ args: [String]) throws {
        guard args.count >= 2, !args[1].hasPrefix("-") else { throw Miss() }
        var options: [String: String] = [:]
        let keys = ["-scheme", "-project", "-configuration", "-derivedDataPath", "--config", "--packages"]
        var rest = args.dropFirst(2).makeIterator()
        while let flag = rest.next() {
            if flag == "--json" { continue }
            let pair = flag.split(separator: "=", maxSplits: 1, omittingEmptySubsequences: false)
            guard let option = pair.first else { throw Miss() }
            let key = option == "-clonedSourcePackagesDirPath" ? "--packages" : String(option)
            guard keys.contains(key), options[key] == nil,
                  let value = pair.count == 2 ? String(pair[1]) : rest.next(),
                  !value.isEmpty, !value.hasPrefix("-") else { throw Miss() }
            options[key] = value
        }
        func existing(_ name: String) throws -> String {
            try resolved((name as NSString).expandingTildeInPath)
        }
        guard options["-configuration", default: "Debug"] == "Debug",
              let input = options["-project"], let path = options["-derivedDataPath"] else { throw Miss() }
        kit = try existing(args[1])
        project = try existing(input)
        root = (project as NSString).deletingLastPathComponent
        scheme = options["-scheme"]
        mirror = try options["--packages"].map(existing)
        config = try options["--config"].map(existing) ?? ""
        let expanded = (path as NSString).expandingTildeInPath as NSString
        let name = expanded.lastPathComponent
        let parent = expanded.deletingLastPathComponent
        guard !name.isEmpty, name != ".", name != "/", !expanded.pathComponents.contains("..") else { throw Miss() }
        let dir = try resolved(parent.isEmpty ? "." : parent)
        let dest = (dir as NSString).appendingPathComponent(name)
        var st = stat()
        guard project.hasSuffix(".xcodeproj"), stat(project + "/project.pbxproj", &st) == 0,
              st.st_mode & S_IFMT == S_IFREG, lstat(dest, &st) != 0, errno == ENOENT,
              !dest.contains(where: { "\"\\\r\n".contains($0) }),
              Set((dest as NSString).pathComponents).isDisjoint(with: [".git", "Vendor", "Snapshots"]),
              !dest.hasPrefix(root + "/") || dest.hasPrefix(root + "/.build/"),
              !dest.hasPrefix(kit + "/"), mirror.map({ !dest.hasPrefix($0 + "/") }) ?? true,
              dest != NSHomeDirectory() else { throw Miss() }
        output = dest
    }
}

private struct SavedApp: Decodable {
    let version: Int
    let project, target, key, checkout, kind, bundle: String
    let settings: Settings
    struct Settings: Decodable {
        struct Target: Decodable { let scheme, product: String }
        let canonicalSources: Bool?
        let sourceKey: String?
        let targets: [String: Target]
    }
}

private struct Result: Encodable {
    let product, key, target: String
    let total: Double
    let verifier = "native"
    let compiled_units: [String] = []
    let relinked: [String] = []
    let cache = "product"
    let destination = "simulator"
    let configuration = "Debug"
    let cold = false
    let build_service = "denied"
}

private let files = FileManager.default

private func isolate(_ path: String) throws {
    let profile = """
        (version 1)(allow default)
        (deny network-outbound)(deny file-write*)
        (allow file-write* (subpath "\(path)") (literal "/dev/null"))
        (deny process-exec (regex #"/(xcodebuild|XCBBuildService|SWBBuildService)$")
                           (literal "/usr/bin/false"))
        """
    guard confine_restore(profile) == 1, mkdir(path, 0o700) == 0, try resolved(path) == path else { throw Miss() }
}

private func prepareMetadata(_ d: Destination, driver: String, developer: String, stage: String,
                             done: DispatchSemaphore) throws -> Process {
    let task = Process()
    task.executableURL = URL(fileURLWithPath: developer + "/usr/bin/python3")
    task.currentDirectoryURL = URL(fileURLWithPath: stage)
    task.arguments = ["-ISB", driver + "/records.py", d.kit, d.root, stage, d.config]
    task.environment = ["HOME": stage, "TMPDIR": stage + "/", "CFFIXED_USER_HOME": stage,
                        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "DEVELOPER_DIR": developer]
    task.terminationHandler = { _ in done.signal() }
    try task.run()
    return task
}

/// The serialized property list must match a regular build byte for byte.
/// Independently verify that the new value is the only semantic change.
private func relocate(_ key: String?, root: String, stage: String, mode: UInt16) throws {
    let replacement = stage + "/info"
    let info = stage + "/app/Info.plist"
    func dictionary(_ path: String) throws -> [String: Any] {
        let data = try Data(contentsOf: URL(fileURLWithPath: path))
        guard let dict = try PropertyListSerialization.propertyList(from: data, format: nil)
                as? [String: Any] else { throw Miss() }
        return dict
    }
    if let key {
        var expected = try dictionary(info)
        if let old = expected[key] as? String, old != root {
            expected[key] = root
            guard try resolved(replacement) == replacement,
                  try dictionary(replacement) as NSDictionary == expected as NSDictionary,
                  chmod(replacement, mode) == 0, rename(replacement, info) == 0 else { throw Miss() }
        }
    }
    guard !files.fileExists(atPath: replacement) else { throw Miss() }
}

func restore(_ args: [String], driver: String, start: DispatchTime) throws {
    let d = try Destination(args)
    let receipt = d.kit + "/recipe.json"
    guard try resolved(receipt) == receipt else { throw Miss() }
    let data = try Data(contentsOf: URL(fileURLWithPath: receipt))
    guard checksum(data) == (d.kit as NSString).lastPathComponent else { throw Miss() }
    let saved = try JSONDecoder().decode(SavedApp.self, from: data)
    let proof = try JSONDecoder().decode(Export.self, from: data)
    var developer = try selectedDeveloper()
    if developer.hasSuffix(".app") { developer += "/Contents/Developer" }
    guard saved.version == 1, saved.kind == "restore", proof.files == nil,
          saved.project == (d.project as NSString).lastPathComponent,
          saved.checkout == (saved.settings.canonicalSources == true ? "virtual-v1" : d.root),
          let target = saved.settings.targets[saved.target],
          !target.product.isEmpty, !target.product.contains("/"), !target.product.utf8.contains(0),
          target.product + ".app" == saved.bundle, d.scheme == nil || d.scheme == target.scheme,
          proof.packages == d.mirror, developer == proof.tools.developer,
          let metadata = proof.expected["Info.plist"], let hash = metadata.digest else { throw Miss() }
    let source = d.kit + "/payload/" + saved.bundle
    guard try resolved(source) == source else { throw Miss() }
    try isolate(d.output)
    let cache = d.output + "/Rapid.noindex"
    guard mkdir(cache, 0o700) == 0 else { throw Miss() }
    let lock = open(cache + "/build.lock", O_CREAT | O_EXCL | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0o600)
    guard lock >= 0 else { throw Miss() }
    defer { close(lock) }
    let stage = cache + "/reuse-" + UUID().uuidString
    guard flock(lock, LOCK_EX) == 0, mkdir(stage, 0o700) == 0 else { throw Miss() }
    defer { try? files.removeItem(atPath: stage) }
    let app = stage + "/app"
    let info = app + "/Info.plist"
    guard clonefile(source, app, UInt32(CLONE_NOFOLLOW)) == 0, try resolved(info) == info,
          try digest(info) == hash else { throw Miss() }
    let done = DispatchSemaphore(value: 0)
    let task = try prepareMetadata(d, driver: driver, developer: developer, stage: stage, done: done)
    do {
        defer { done.wait() }
        try verifyProof(proof, driver: driver, kit: d.kit, root: d.root, config: d.config, app: app, info: hash)
    }
    guard task.terminationReason == .exit, task.terminationStatus == 0 else { throw Miss() }
    try relocate(saved.settings.sourceKey, root: d.root, stage: stage, mode: metadata.mode)
    let folder = "Debug-iphonesimulator"
    let path = d.output + "/Build/Products/" + folder
    let product = path + "/" + saved.bundle
    let marker = cache + "/" + folder + "-" + saved.bundle + ".json"
    try files.createDirectory(atPath: path, withIntermediateDirectories: true)
    let total = Double(DispatchTime.now().uptimeNanoseconds - start.uptimeNanoseconds) / 1e9
    let result = Result(product: product, key: saved.key, target: saved.target, total: total)
    let output = try args.contains("--json") ? String(decoding: JSONEncoder().encode(result), as: UTF8.self) : product
    guard try resolved(path) == path, renamex_np(stage + "/marker", marker, UInt32(RENAME_EXCL)) == 0,
          renamex_np(app, product, UInt32(RENAME_EXCL)) == 0 else { throw Miss() }
    print(output)
    if !args.contains("--json") {
        fputs(String(format: "%.3fs  0 units compiled  product cache product\n", total), stderr)
    }
}
