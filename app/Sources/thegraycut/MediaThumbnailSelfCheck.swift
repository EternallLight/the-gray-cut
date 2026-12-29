import AppKit
import SwiftUI

@MainActor
func runMediaThumbnailSelfCheck() async -> Bool {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-thumbnails-\(UUID())")
    do {
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("black-then-green.mp4")
        try generate(["-f", "lavfi", "-i", "color=black:s=160x90:r=30:d=0.3", "-f", "lavfi", "-i", "color=lime:s=160x90:r=30:d=1.7",
                      "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0", "-c:v", "libx264", "-pix_fmt", "yuv420p", source.path], source)
        guard let image = await SourceThumbnails.image(path: source.path),
              let cg = image.cgImage(forProposedRect: nil, context: nil, hints: nil),
              let color = NSBitmapImageRep(cgImage: cg).colorAt(x: 40, y: 40)?.usingColorSpace(.deviceRGB),
              color.greenComponent > 0.8, color.redComponent < 0.1 else {
            throw AppError("The media picture is missing or chose the black opening frame")
        }
        let timelineImage = await SourceThumbnails.image(path: source.path, midS: 0)
        guard let timelineCG = timelineImage?.cgImage(forProposedRect: nil, context: nil, hints: nil),
              let black = NSBitmapImageRep(cgImage: timelineCG).colorAt(x: 40, y: 40)?.usingColorSpace(.deviceRGB),
              black.greenComponent < 0.1 else { throw AppError("Timeline thumbnails no longer use the clip's source time") }
        let paths = try (0..<30).map { index in
            let url = root.appendingPathComponent("video-\(index).mp4")
            try FileManager.default.copyItem(at: source, to: url)
            return url.path
        }
        let images = await withTaskGroup(of: (Int, NSImage?).self) { group in
            for (index, path) in paths.enumerated() {
                group.addTask { (index, await SourceThumbnails.image(path: path)) }
            }
            var result: [Int: NSImage] = [:]
            for await (index, image) in group { result[index] = image }
            return result
        }
        guard images.count == 30 else { throw AppError("Not all 30 video files decoded") }
        for (index, path) in paths.enumerated() {
            try FileManager.default.removeItem(atPath: path)
            guard await SourceThumbnails.image(path: path) === images[index] else { throw AppError("Re-rendering decoded a file again") }
        }
        let missing = root.appendingPathComponent("missing.mp4")
        guard await SourceThumbnails.image(path: missing.path) == nil else { throw AppError("Unreadable media has a picture") }
        try FileManager.default.copyItem(at: source, to: missing)
        guard await SourceThumbnails.image(path: missing.path) == nil else { throw AppError("Failed media is decoded on every render") }
        let short = root.appendingPathComponent("short.mp4")
        try generate(["-f", "lavfi", "-i", "color=lime:s=160x90:r=30:d=0.1", "-c:v", "libx264", "-pix_fmt", "yuv420p", short.path], short)
        guard await SourceThumbnails.image(path: short.path) != nil else { throw AppError("A short video has no picture") }
        for index in 0..<600 {
            _ = await SourceThumbnails.image(path: root.appendingPathComponent("evicted-\(index).mp4").path)
        }
        guard await SourceThumbnails.image(path: paths[0]) == nil,
              await SourceThumbnails.image(path: missing.path) != nil else { throw AppError("The file cache keeps old pictures or failures beyond its limit") }
        guard await SourceThumbnails.image(path: source.path, midS: 0) === timelineImage else { throw AppError("Evicting media pictures cleared timeline thumbnails") }
        for type in [ClipType.talkingHead, .screencast, .graphics, .intro, .audio] {
            let item = BinItem(id: source.path, type: type, name: "fixture", subtitle: nil, duration: 2)
            guard item.thumbnailPath == (type == .audio ? nil : source.path) else { throw AppError("Wrong media picture for \(type)") }
        }
        let document = BinItem(id: "script", type: nil, name: "script.md", subtitle: nil, duration: nil)
        guard document.thumbnailPath == nil else { throw AppError("The script tries to decode video") }
        print("PASS  Media pictures skip black openings, keep clip times, decode 30 files off-main and bound cached pictures and failures")
        return true
    } catch {
        print("FAIL  \(error)")
        return false
    }
}

@MainActor
func runMediaThumbnailWindowSelfCheck() async -> Bool {
    _ = NSApplication.shared
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-bin-pictures-\(UUID())")
    let model = AppModel()
    defer { model.teardown(); try? FileManager.default.removeItem(at: root) }
    do {
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let source = root.appendingPathComponent("take.mp4")
        try generate(["-f", "lavfi", "-i", "color=lime:s=160x90:r=30:d=2", "-c:v", "libx264", "-pix_fmt", "yuv420p", source.path], source)
        model.inputURLs = [source]
        for role in ["screencast", "motion_graphics", "intro", "audio"] {
            let path = root.appendingPathComponent("\(role).mp4")
            try FileManager.default.copyItem(at: source, to: path)
            let asset = BrollAsset(id: role, path: path.path, filename: path.lastPathComponent, sha256: "", size: 0, mtime: 0,
                                   durationS: 2, timebase: 30, width: 160, height: 90, rFrameRate: "30/1", avgFrameRate: "30/1",
                                   isVfr: false, hasAudio: role == "audio", audioChannels: 0, audioSampleRate: 0, rotation: 0,
                                   wavPath: "", isExternal: true)
            model.mediaEntries.append(MediaEntry(id: role, role: role, asset: asset, readiness: "ready", progress: 1,
                                                 available: true, usageCount: 0))
        }
        let host = InspectorHost(MediaBinView().environmentObject(model), size: NSSize(width: 268, height: 900))
        defer { host.close() }
        guard host.press("Talking head") else { throw AppError("Could not expand Talking head") }
        let deadline = Date().addingTimeInterval(5)
        let names = ["take.mp4", "screencast.mp4", "motion_graphics.mp4", "intro.mp4"]
        while !names.allSatisfy({ host.has("Video preview: \($0)") }), Date() < deadline { try await Task.sleep(nanoseconds: 20_000_000) }
        for name in names {
            guard host.has("Video preview: \(name)") else { throw AppError("No visible video picture for \(name)") }
        }
        guard !host.has("Video preview: audio.mp4") else { throw AppError("Audio lost its icon") }
        let transport = Transport()
        transport.playheadS = 0.5
        let timelineHost = InspectorHost(TimelineThumbnailFixture(path: source.path, transport: transport), size: NSSize(width: 38, height: 22))
        defer { timelineHost.close() }
        let timelineDeadline = Date().addingTimeInterval(5)
        while !timelineHost.has("Video preview: take.mp4"), Date() < timelineDeadline { try await Task.sleep(nanoseconds: 20_000_000) }
        guard timelineHost.has("Video preview: take.mp4") else { throw AppError("The timeline picture fixture did not load") }
        transport.playheadS = 10
        guard await SourceThumbnails.image(path: source.path, midS: 10) == nil else { throw AppError("The failed trim fixture unexpectedly decoded a picture") }
        try await Task.sleep(nanoseconds: 100_000_000)
        timelineHost.settle()
        guard timelineHost.has("Video preview: take.mp4") else { throw AppError("A new trim cleared the previous timeline picture") }
        print("PASS  A new trim keeps the previous timeline picture until its replacement loads")
        print("PASS  Talking head, screencast, graphics and intro rows show pictures; audio keeps its icon")
        return true
    } catch {
        print("FAIL  \(error)")
        return false
    }
}

private struct TimelineThumbnailFixture: View {
    let path: String
    @ObservedObject var transport: Transport

    var body: some View {
        SegThumb(path: path, midS: transport.playheadS, width: 38, height: 22)
    }
}
