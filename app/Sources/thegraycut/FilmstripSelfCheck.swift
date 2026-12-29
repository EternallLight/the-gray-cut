import AppKit
import SwiftUI

@MainActor
func runFilmstripSelfCheck() async -> Bool {
    do {
        try await checkFilmstripLoader()
        try checkFilmstripLayout()
        try await checkTimelineDecodes()
        print("PASS  filmstrip layout, loader and timeline decodes")
        return true
    } catch {
        print("FAIL  filmstrip: \(error)")
        return false
    }
}

private func check(_ condition: Bool, _ message: String) throws {
    guard condition else { throw AppError(message) }
}

private func checkFilmstripLayout() throws {
    let middles: [(in: Double, out: Double, second: Double)] = [
        (20, 30, 25), (22, 30, 26), (20, 28, 24), (20, 60, 40), (20, 20.6, 20.25), (0, 0.5, 0.25),
        (20.1, 20.2, 20.2-1.0/30), (20.3, 20.4, 20.3), (20.01, 20.02, 20.01),
    ]
    for clip in middles {
        let second = FilmstripLayout.second(sourceIn: clip.in, sourceOut: clip.out, rate: 30)
        try check(abs(second-clip.second) < 1e-9, "A clip from \(clip.in) to \(clip.out) s shows \(second) s, expected \(clip.second) s")
    }
    try check(!FilmstripLayout.showsPictures(width: 23.9) && FilmstripLayout.showsPictures(width: 24), "Pictures switch at the wrong width")
    try check(!FilmstripLayout.showsName(width: 40) && FilmstripLayout.showsName(width: 40.1), "The name switches at the wrong width")
    let rows = [timelineRowHeight(kind: "video", code: "V1"), timelineRowHeight(kind: "video", code: "V2"),
                timelineRowHeight(kind: "video", code: "V3"), timelineRowHeight(kind: "audio", code: "A1")]
    try check(rows == [56, 52, 52, 40], "Row heights are \(rows), expected [56, 52, 52, 40]")
    try check(FilmstripLayout.aspect(width: 1920, height: 1080, rotation: 90) == 1080.0/1920
              && FilmstripLayout.aspect(width: 1920, height: 1080, rotation: 180) == 1920.0/1080
              && FilmstripLayout.aspect(width: 0, height: 1080, rotation: 0) == 16/9, "A turned video gets the wrong tile shape")
    try check(FilmstripLayout.pictureHeight(blockHeight: 50) == 34 && FilmstripLayout.pictureHeight(blockHeight: 46) == 30, "Picture heights are wrong")
}

private func centre(_ image: CGImage?) -> NSColor? {
    guard let image else { return nil }
    return NSBitmapImageRep(cgImage: image).colorAt(x: image.width/2, y: image.height/2)?.usingColorSpace(.deviceRGB)
}

private func checkFilmstripLoader() async throws {
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-filmstrip-\(UUID())")
    try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: root) }
    let clip = root.appendingPathComponent("clip.mp4")
    try generate(["-f", "lavfi", "-i", "color=red:s=160x90:r=30:d=2", "-c:v", "libx264", "-pix_fmt", "yuv420p", clip.path], clip)

    let loader = FilmstripLoader()
    let red = centre(await loader.picture(path: clip.path, second: 1))
    try check(red.map { $0.redComponent > 0.8 && $0.greenComponent < 0.2 } == true, "Second 1 of the red clip is not red")
    let decoded = await loader.decodeCount
    try check(await loader.picture(path: clip.path, second: 1) != nil, "A cached picture was not returned")
    try check(await loader.decodeCount == decoded, "Asking again for a cached picture decoded it again")
    try check(loader.ready(path: clip.path, second: 1) != nil && loader.ready(path: clip.path, second: 1.5) == nil, "ready() should return only second 1")
    let link = root.appendingPathComponent("link.mp4")
    try FileManager.default.createSymbolicLink(at: link, withDestinationURL: clip)
    try check(await loader.picture(path: link.path, second: 1) != nil, "A linked file gave no picture")

    let written = try FileManager.default.attributesOfItem(atPath: clip.path)[.modificationDate] as? Date ?? Date()
    try generate(["-f", "lavfi", "-i", "color=blue:s=160x90:r=30:d=3", "-c:v", "libx264", "-pix_fmt", "yuv420p", clip.path], clip)
    try FileManager.default.setAttributes([.modificationDate: written.addingTimeInterval(10)], ofItemAtPath: clip.path)
    for path in [clip.path, link.path] {
        let blue = centre(await loader.picture(path: path, second: 1))
        try check(blue.map { $0.blueComponent > 0.8 && $0.redComponent < 0.2 } == true, "The rewritten file did not give a blue picture")
        try check(centre(loader.ready(path: path, second: 1)) == blue, "ready() still returns the old picture after a rewrite was seen")
    }

    let busy = FilmstripLoader()
    let count = await withTaskGroup(of: Bool.self) { group in
        for index in 0..<12 { group.addTask { await busy.picture(path: clip.path, second: Double(index)*0.25) != nil } }
        return await group.reduce(0) { $0 + ($1 ? 1 : 0) }
    }
    try check(count == 12, "Only \(count) of 12 concurrent pictures arrived")
    try check(await busy.mostRunningForOneFile == 1, "One file decoded \(await busy.mostRunningForOneFile) pictures at once")
    let (tails, running) = (await busy.tails, await busy.running)
    try check(tails.isEmpty && running.isEmpty, "The loader kept finished work for a file")

    try FileManager.default.removeItem(at: clip)
    try check(await loader.picture(path: clip.path, second: 1) == nil, "A deleted file still gives a picture")
    try check(loader.ready(path: clip.path, second: 1) == nil, "ready() still returns pictures of a deleted file")

    let empty = FilmstripLoader()
    let missing = root.appendingPathComponent("missing.mp4").path
    try check(await empty.picture(path: missing, second: 1) == nil, "A missing file returned a picture")
    try check(await empty.decodeCount == 0, "A missing file was decoded")
}

@MainActor
private func checkTimelineDecodes() async throws {
    let file = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-filmstrip-4k-\(UUID()).mp4")
    defer { try? FileManager.default.removeItem(at: file) }
    try generate(["-f", "lavfi", "-i", "testsrc2=s=3840x2160:r=30:d=20", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", file.path], file)
    let clips = (0..<2).map { index in
        TrackClip(id: "c\(index)", originId: "p\(index)", originKind: "placed", kind: "video", trackId: "v1", assetId: "4k", startFrame: index*300, durationFrames: 300,
                  sourceIn: Rational(num: index*10, den: 1), sourceOut: Rational(num: index*10+10, den: 1), speed: 1, visible: true, opacity: 1,
                  policy: "screencast", talkingHead: false, linkId: nil, suppressed: false)
    }
    var timeline = Timeline(timebase: 30, segments: [],
                            assets: ["4k": AssetInfo(id: "4k", path: file.path, filename: "4k.mp4", width: 3840, height: 2160, fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: false)],
                            sequenceFormat: SequenceFormat(width: 3840, height: 2160, fps: 30))
    timeline.trackLayout = TrackLayout(version: 1, tracks: [TimelineTrack(id: "v1", kind: "video", name: "V1", muted: false, gainDb: 0, required: true)], clips: clips)
    let model = AppModel(), loader = FilmstripLoader()
    model.phase = .review
    model.timeline = timeline
    let window = NSWindow(contentRect: NSRect(x: -6000, y: -6000, width: 800, height: 160), styleMask: .borderless, backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    window.contentView = NSHostingView(rootView: FlexibleTimelineView().environmentObject(model).environment(\.filmstripSource, loader))
    window.orderFront(nil)
    defer { window.orderOut(nil); window.contentView = nil }
    func decodes(_ expected: Int, _ message: String) async throws {
        let deadline = Date().addingTimeInterval(10)
        while await loader.decodeCount < expected, Date() < deadline { try await Task.sleep(for: .milliseconds(20)) }
        try await Task.sleep(for: .milliseconds(300))
        let count = await loader.decodeCount
        try check(count == expected, "\(message) decoded \(count) pictures in total, expected \(expected)")
    }
    try await decodes(2, "Opening two 4K clips")
    for level in stride(from: 40.0, through: 140, by: 5) {
        model.timelineZoom.pointsPerSecond = level
        try await Task.sleep(for: .milliseconds(30))
        try check(model.timelineZoom.pointsPerSecond == level, "The timeline refused zoom \(level)")
    }
    try await decodes(2, "Zooming through 21 levels")
    model.timeline?.trackLayout?.clips[0].sourceIn = Rational(num: 4, den: 1)
    model.timeline?.trackLayout?.clips[0].durationFrames = 180
    try await decodes(3, "Trimming one clip")
}
