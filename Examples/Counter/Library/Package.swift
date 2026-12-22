// swift-tools-version: 6.2
import PackageDescription

let package = Package(
    name: "Library",
    platforms: [.iOS(.v26)],
    products: [.library(name: "Components", targets: ["Components"])],
    targets: [
        .target(name: "Model"),
        .target(name: "Components", dependencies: ["Model"], swiftSettings: [.defaultIsolation(MainActor.self)])
    ]
)
