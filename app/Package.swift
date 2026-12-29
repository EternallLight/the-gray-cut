// swift-tools-version:5.9
import PackageDescription

// Builds with Command Line Tools only — no Xcode/.xcodeproj.
// SwiftUI/AVFoundation come from the macOS SDK; the player uses AVPlayerLayer,
// NOT AVKit's VideoPlayer, so it runs from a bundle-less SwiftPM executable
// (AVKit view classes fail to demangle without a .app bundle — spike finding).
let package = Package(
    name: "thegraycut",
    platforms: [.macOS(.v13)],
    targets: [
        .executableTarget(name: "thegraycut", path: "Sources/thegraycut",
                          resources: [.copy("Resources/icon.png")])
    ]
)
