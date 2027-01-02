import AppKit
import AVFoundation
import Combine
import SwiftUI

private let tutorialOnly = ["Build cut", "Plan Coverage", "Find shorts", "Output QA", "Lexicon", "Edited", "Original", "Script target",
                            "Script", "Talking head", "Video folder", "Screencasts", "Motion graphics", "Intro",
                            "No Remotion project yet", "Set Up Motion Graphics"]

@MainActor
func runBlankSelfCheck(evidence: String) async -> Bool {
    let recents = ["recentProjects", "recentProjectDates"].map { ($0, UserDefaults.standard.object(forKey: $0)) }
    defer { for (key, value) in recents { UserDefaults.standard.set(value, forKey: key) } }
    do {
        let root = URL(fileURLWithPath: evidence).appendingPathComponent("blank")
        try? FileManager.default.removeItem(at: root)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let clips = try makeClips(in: root)
        try await checkBlank(in: root, clips: clips)
        try await checkSizes(in: root, main: clips.holiday, corner: clips.beach)
        try await checkLostFiles(in: root, clips: clips)
        try await checkNewMac(in: root, video: clips.holiday)
        try await checkBothKinds(in: root, video: clips.beach)
        try await checkTutorial(in: root, screencast: clips.silent)
        try await checkPicker(in: root, clip: clips.holiday)
        print("blank selfcheck OK")
        return true
    } catch {
        print("blank selfcheck FAILED: \(error)")
        return false
    }
}

private func check(_ condition: Bool, _ message: String) throws {
    guard condition else { throw AppError(message) }
}

@MainActor
private func wait(_ what: String, _ model: AppModel, until ready: () -> Bool) async throws {
    for _ in 0..<1200 {
        if ready() { return }
        try await Task.sleep(nanoseconds: 50_000_000)
    }
    throw AppError("Timed out: \(what). Error: \(model.errorMessage ?? "none")")
}

private func makeClips(in root: URL) throws -> (holiday: URL, beach: URL, music: URL, silent: URL) {
    let files = ["holiday.mp4", "beach.mp4", "music.caf", "silent.mp4"].map { root.appendingPathComponent($0) }
    let encode = ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
    for (file, color, tone) in [(files[0], "red", 440), (files[1], "blue", 660)] {
        try generate(["-f", "lavfi", "-i", "color=\(color):size=640x360:rate=30:duration=3",
                      "-f", "lavfi", "-i", "sine=frequency=\(tone):sample_rate=48000:duration=3"] + encode + ["-c:a", "aac", "-shortest", file.path], file)
    }
    try generate(["-f", "lavfi", "-i", "sine=frequency=220:sample_rate=48000:duration=4", files[2].path], files[2])
    try generate(["-f", "lavfi", "-i", "testsrc=size=640x360:rate=30:duration=3"] + encode + [files[3].path], files[3])
    return (files[0], files[1], files[2], files[3])
}

@MainActor
private func makeModel() -> AppModel {
    let model = AppModel()
    model.readTranscriptionKey = { nil }
    model.playerFactory = {
        let player = AVPlayer(playerItem: $0)
        player.isMuted = true
        return player
    }
    return model
}

@MainActor
private func open(_ dir: URL, in model: AppModel) async throws {
    model.openProject(at: dir)
    try await wait("opening \(dir.lastPathComponent)", model) { model.phase == .review && model.runTask == nil && model.canEditTimeline && model.timeline != nil }
}

private func makeBlank(at dir: URL) throws -> ProjectBundle {
    let (bundle, _) = try ProjectBundle.create(at: dir, scriptSource: nil, inputs: [])
    try FileManager.default.copyItem(at: URL(fileURLWithPath: "src/graycut/templates/blank.json"), to: bundle.templatePath)
    return bundle
}

@MainActor
private func window(_ model: AppModel) -> InspectorHost {
    InspectorHost(RootView().environmentObject(model), size: NSSize(width: 1440, height: 900))
}

@MainActor
private func graphicsMenu(_ model: AppModel) -> [Bool] {
    let delegate = AppDelegate()
    delegate.model = model
    return [#selector(AppDelegate.importMotionGraphicsCommand), #selector(AppDelegate.alignGraphicsCommand),
            #selector(AppDelegate.renderAllGraphicsCommand), #selector(AppDelegate.renderGraphicsDraftsCommand)].map {
        let item = NSMenuItem(title: "", action: $0, keyEquivalent: "")
        _ = delegate.validateMenuItem(item)
        return item.isHidden
    }
}

@MainActor
private func placed(_ model: AppModel) -> [String] {
    (model.timeline?.trackLayout?.clips ?? []).map { "\($0.assetId)@\($0.trackId)+\($0.startFrame)x\($0.durationFrames)" }.sorted()
}

@MainActor
private func checkBlank(in root: URL, clips: (holiday: URL, beach: URL, music: URL, silent: URL)) async throws {
    let dir = root.appendingPathComponent("Holiday.thegraycut")
    let bundle = try makeBlank(at: dir)
    let model = makeModel()
    try await open(dir, in: model)

    var host = window(model)
    func checkHidden(_ when: String) throws {
        for name in tutorialOnly + ["Captions", "Look"] { try check(!host.has(name), "Blank shows “\(name)” \(when)") }
        for word in ["take", "screencast", "Screencast", "alking head"] { try check(!host.mentions(word), "Blank mentions “\(word)” \(when)") }
        for name in ["Sequences", "Videos", "Audio", "Chat", "Clip", "Export"] { try check(host.has(name), "Blank lacks “\(name)” \(when)") }
    }
    try checkHidden("when empty")
    try check(!host.has("Review") && host.mentions("0 files"), "An empty Blank project shows a Review tab or a wrong count")
    model.sidePanel = .chat
    try await wait("the chat questions for Blank", model) { AppModel.plainChatExamples.allSatisfy(host.mentions) }
    try checkHidden("with the chat open")
    try host.snapshot(root.appendingPathComponent("blank-empty.png"))
    try check(graphicsMenu(model) == [true, true, true, true], "The File menu shows motion graphics in Blank")
    print("hidden: \(tutorialOnly.count + 2) names, 4 menu items")

    for kind in [ExportKind.xml, .resolve, .mp4] {
        try check(model.exportRefusal(kind) == "Add a clip first", "An empty \(kind.rawValue) export says “\(model.exportRefusal(kind) ?? "nothing")”")
    }

    guard let drop = NSItemProvider(contentsOf: clips.holiday) else { throw AppError("No drop item") }
    await model.inspectProjectMediaDrop([drop])
    try await wait("the dropped video", model) { model.mediaEntries.count == 1 && model.canEditTimeline }
    model.addProjectMedia([clips.beach], role: "video")
    try await wait("the added video", model) { model.mediaEntries.count == 2 && model.canEditTimeline }
    model.addProjectMedia([clips.music], role: "audio")
    try await wait("the added music", model) { model.mediaEntries.count == 3 && model.canEditTimeline }
    func entry(_ url: URL) throws -> MediaEntry {
        guard let found = model.mediaEntries.first(where: { $0.asset.path.hasSuffix(url.lastPathComponent) }) else { throw AppError("\(url.lastPathComponent) is missing") }
        return found
    }
    let (holiday, beach, music) = (try entry(clips.holiday), try entry(clips.beach), try entry(clips.music))
    try check([holiday.role, beach.role, music.role] == ["video", "video", "audio"], "Wrong roles: \(model.mediaEntries.map(\.role))")

    func track(_ id: String) throws -> TimelineTrack {
        guard let found = model.timeline?.trackLayout?.tracks.first(where: { $0.id == id }) else { throw AppError("No track \(id)") }
        return found
    }
    for (item, id, start, count) in [(holiday, "v1", 0, 2), (beach, "v1", 90, 4), (music, "a2", 0, 5)] {
        try check(model.placeMedia(item, on: track(id), at: start), "\(item.asset.path) cannot go on \(id)")
        try await wait("a clip on \(id)", model) { placed(model).count == count && model.canEditTimeline }
    }
    guard let clip = model.timeline?.trackLayout?.clips.first(where: { $0.trackId == "v1" && $0.startFrame == 0 }) else { throw AppError("No clip on v1") }
    try check(ClipType(clip, segment: nil, mediaRole: holiday.role) == .video && ClipType.video.color != ClipType.talkingHead.color,
              "A placed video has the talking head's look")
    try check(ClipType(clip, segment: nil, mediaRole: nil) == .video, "A clip of a hidden video has the talking head's look")
    let zoom: [String: Any] = ["id": "z", "kind": "zoom", "in_s": 0.5, "out_s": 2, "rect": [0.25, 0.25, 0.5, 0.5], "enabled": true, "stays_in": false]
    _ = await model.sendEdit(["kind": "timeline_edit", "action": "clip_effect_set", "clip_id": clip.id, "effect": zoom])
    model.selectTrackClip(clip)
    model.sidePanel = .clip
    try await wait("the inspector of a placed clip", model) { host.has("Placed clip") }
    try checkHidden("with a clip selected")
    try check(host.mentions("0:06.0 · 3 files"), "The title line is wrong with clips")
    try host.snapshot(root.appendingPathComponent("blank-clips.png"))

    var phases: [String] = []
    let watch = model.$exportPhaseText.sink { phases.append($0) }
    defer { watch.cancel() }
    model.exportResult = .selection
    let sheet = InspectorHost(ExportModal().environmentObject(model), size: NSSize(width: 560, height: 520))
    try check(sheet.has("Premiere Pro timeline (XML)") && sheet.has("Rendered video (MP4)") && !sheet.has("Chapter times (TXT)") && !sheet.mentions("talking head"),
              "The export window offers the wrong files")
    try sheet.snapshot(root.appendingPathComponent("blank-export.png"))
    sheet.close()
    for _ in 1...2 {
        model.exportResult = .selection
        model.exportSelected([.xml, .resolve, .mp4])
        try await wait("the export", model) { !model.isExporting && model.exportResult != .selection }
        try check(model.exportWarnings.isEmpty && model.exportNote == "No private text found in the frames checked.",
                  "The private text check says \(model.exportWarnings), \(model.exportNote ?? "nothing")")
    }
    guard case .finished(let written, let missing) = model.exportResult, missing.isEmpty, written.count == 3, let movie = written.first(where: { $0.pathExtension == "mp4" }) else {
        throw AppError("The export ended with \(String(describing: model.exportResult))")
    }
    try check(phases.contains { $0.hasPrefix("Checking videos for private text…") } && !phases.contains { $0.contains("talking head") || $0.contains("screencast") },
              "Wrong export phases: \(phases)")
    let xml = try String(contentsOf: written.first { $0.pathExtension == "xml" }!, encoding: .utf8)
    try check([clips.holiday, clips.beach, clips.music].allSatisfy { xml.contains($0.lastPathComponent) }, "The Premiere file lacks a clip")
    let asset = AVURLAsset(url: movie)
    let (length, pictures, sounds) = try await (asset.load(.duration).seconds, asset.loadTracks(withMediaType: .video), asset.loadTracks(withMediaType: .audio))
    try check(pictures.count == 1 && sounds.count == 1 && abs(length - 6) < 0.1, "The MP4 has \(pictures.count) pictures, \(sounds.count) sounds, \(length) s")
    print("exports: \(written.map(\.lastPathComponent)), MP4 \(length) s with picture and sound")
    model.showExportModal = false

    model.reviewItems = [ReviewItem(key: "private", kind: "private-text", spanId: nil, atS: 1, text: "A key is visible", detail: "", reviewed: false)]
    host.settle()
    try check(host.has("Review") && host.listHeight("A key is visible") > 0, "Blank hides a private text finding")
    for name in ["Left out: not in the script", "Put back"] { try check(host.listHeight(name) == 0, "The Blank review shows “\(name)”") }
    try checkHidden("with a finding")
    try host.snapshot(root.appendingPathComponent("blank-review.png"))

    let before = placed(model)
    await model.createSequence(tall: true)
    try await wait("the tall sequence", model) { model.activeSequenceID != MainSequence.id && model.canEditTimeline && model.timeline?.sequenceFormat.height == 1920 }
    try check(model.timeline?.tall == nil && model.captionSetting?.on != true, "A tall Blank sequence is treated as a Short")
    try check(model.placeMedia(holiday, on: track("v1"), at: 0), "The tall sequence refuses a clip")
    try await wait("a clip in the tall sequence", model) { placed(model).count == 2 && model.canEditTimeline }
    host.settle()
    try checkHidden("in a tall sequence")
    try host.snapshot(root.appendingPathComponent("blank-tall.png"))
    try await wait("the tall sequence to settle", model) { model.sequenceBlocker == nil }
    try check(await model.switchSequence(to: MainSequence.id) && placed(model) == before, "The main sequence changed")
    host.close()
    model.resetToSetup()

    let again = makeModel()
    try await open(dir, in: again)
    let reopened = placed(again)
    try check(reopened == before && again.mediaEntries.count == 3, "Opened again with \(reopened), expected \(before)")
    print("opened again: the same \(reopened.count) clips")

    let good = try Data(contentsOf: bundle.templatePath)
    try Data("{".utf8).write(to: bundle.templatePath)
    again.resetToSetup()
    again.openProject(at: dir)
    try await wait("the broken template", again) { again.phase == .setup && again.errorMessage != nil }
    host = window(again)
    try check(again.errorMessage!.contains("Cannot read") && again.errorMessage!.contains("template.json"), "The error is “\(again.errorMessage!)”")
    try check(host.has("Retry") && host.mentions("template.json") && !host.mentions("Drop your takes here"), "A broken template does not offer Retry")
    try host.snapshot(root.appendingPathComponent("blank-broken.png"))
    try good.write(to: bundle.templatePath)
    try check(host.press("Retry"), "Retry cannot be pressed")
    try await wait("Retry", again) { again.phase == .review && again.canEditTimeline && host.has("Videos") }
    print("broken template: error and Retry, then opened")

    again.resetToSetup()
    let real = again.engineFactory
    again.engineFactory = { EngineClient(requestHandler: { _, _ in throw RpcError(code: -32004, message: "cancelled") }) }
    again.openProject(at: dir)
    try await wait("the cancelled open", again) { again.phase == .setup && again.runTask == nil }
    host.settle()
    try check(host.has("Retry") && !host.mentions("Drop your takes here"), "A cancelled open does not offer Retry")
    again.engineFactory = real
    host.close()
    again.closeProject()
}

@MainActor
private func checkSizes(in root: URL, main: URL, corner: URL) async throws {
    let dir = root.appendingPathComponent("Sizes.thegraycut")
    _ = try makeBlank(at: dir)
    let model = makeModel()
    try await open(dir, in: model)
    model.addProjectMedia([main, corner], role: "video")
    try await wait("two videos", model) { model.mediaEntries.count == 2 && model.canEditTimeline }
    func place(_ url: URL, on track: String) async throws -> TrackClip {
        guard let entry = model.mediaEntries.first(where: { $0.asset.filename == url.lastPathComponent }),
              let lane = model.timeline?.trackLayout?.tracks.first(where: { $0.id == track }) else { throw AppError("No place for \(url.lastPathComponent)") }
        try check(model.placeMedia(entry, on: lane, at: 0), "\(url.lastPathComponent) cannot be placed")
        var clip: TrackClip?
        try await wait("a clip on \(track)", model) {
            clip = model.timeline?.trackLayout?.clips.first { $0.trackId == track }
            return clip != nil && model.canEditTimeline
        }
        return clip!
    }
    func size() -> [Int] { [model.timeline!.sequenceFormat.width, model.timeline!.sequenceFormat.height] }
    func resize(_ size: [Int]) async throws {
        guard await model.sendEdit(["kind": "resize", "width": size[0], "height": size[1]]) != nil else { throw AppError("No new size: \(model.errorMessage ?? "")") }
    }
    func checkPicture(_ image: CGImage, _ place: String) throws {
        func color(_ x: Double, _ y: Double) -> [UInt8] {
            var pixel = [UInt8](repeating: 0, count: 4)
            CGContext(data: &pixel, width: 1, height: 1, bitsPerComponent: 8, bytesPerRow: 4, space: CGColorSpaceCreateDeviceRGB(),
                      bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
                .draw(image, in: CGRect(x: -x * Double(image.width), y: -(1 - y) * Double(image.height), width: Double(image.width), height: Double(image.height)))
            return pixel
        }
        let inside = [color(0.55, 0.75), color(0.75, 0.75), color(0.97, 0.75)], outside = [color(0.45, 0.5), color(0.45, 0.75)]
        try check(inside.allSatisfy { $0[2] > 150 && $0[0] < 80 } && outside.allSatisfy { $0[2] < 80 } && outside[0][0] > 150,
                  "\(place) has the corner clip in the wrong place: inside \(inside), outside \(outside)")
    }
    _ = try await place(main, on: "v1")
    try check(size() == [640, 360], "The first clip gave \(size())")
    try await resize([1920, 1080])
    let moved = try await place(corner, on: "v2")
    _ = await model.sendEdit(["kind": "timeline_edit", "action": "clip_motion", "clip_id": moved.id,
                              "motion": ["offset_x": 480.0, "offset_y": 270.0, "scale": 0.5]])
    for (index, wanted) in [[1920, 1080], [3840, 2160], [1080, 1080], [1080, 1350], [1920, 1080]].enumerated() {
        if size() != wanted { try await resize(wanted) }
        try await wait("the player at \(wanted)", model) { !model.previewRebuilding && model.player?.currentItem?.videoComposition != nil }
        let player = model.player!.currentItem!.videoComposition!.renderSize
        try checkPicture(await renderTimelineStill(model.timeline!, at: 1, crop: nil, width: 640), "The player at \(wanted)")
        let movie = root.appendingPathComponent("size \(index).mp4")
        let xml = [ExportKind.xml, .resolve].map { ($0, root.appendingPathComponent("size \(index) \($0.rawValue).xml")) }
        if let refused = model.runExports([(.mp4, movie)] + xml) { throw AppError("No export at \(wanted): \(refused)") }
        try await wait("the export at \(wanted)", model) { !model.isExporting }
        guard case .finished(let written, _) = model.exportResult, written.count == 3 else { throw AppError("The export at \(wanted) ended with \(String(describing: model.exportResult))") }
        let asset = AVURLAsset(url: movie)
        let picture = try await asset.loadTracks(withMediaType: .video)[0].load(.naturalSize)
        try checkPicture(AVAssetImageGenerator(asset: asset).copyCGImage(at: CMTime(seconds: 1, preferredTimescale: 600), actualTime: nil), "The MP4 at \(wanted)")
        let sizes = try xml.map { _, file -> [Int] in
            let format = try XMLDocument(contentsOf: file).nodes(forXPath: "//sequence[1]/media/video/format/samplecharacteristics").first
            return try ["width", "height"].compactMap { try format?.nodes(forXPath: $0).first?.stringValue.flatMap { Int($0) } }
        }
        try check([[Int(player.width), Int(player.height)], [Int(picture.width), Int(picture.height)]] + sizes == Array(repeating: wanted, count: 4),
                  "At \(wanted) the player has \(player), the MP4 \(picture), the XML files \(sizes)")
    }
    model.undo()
    try await wait("one undo to 4:5", model) { size() == [1080, 1350] && model.canEditTimeline }

    let board = NSPasteboard.withUniqueName()
    defer { board.releaseGlobally() }
    model.selectTrackClip(model.timeline!.trackLayout!.clips.first { $0.trackId == "v2" }!)
    model.copyClips(cutting: false, pasteboard: board)
    try await wait("the copied clip", model) { board.data(forType: AppModel.clipPasteboardType) != nil && model.sequenceBlocker == nil }
    guard let other = await model.createSequence("Square", ["width": 1080, "height": 1080]) else { throw AppError("No square sequence: \(model.errorMessage ?? "")") }
    try await wait("the square sequence", model) { model.activeSequenceID == other && model.canEditTimeline && size() == [1080, 1080] }
    _ = try await place(main, on: "v1")
    model.playheadS = 0
    model.pasteClips(inserting: false, pasteboard: board)
    try await wait("the pasted clip", model) { model.timeline?.trackLayout?.clips.contains { $0.trackId == "v2" } == true && model.canEditTimeline }
    try checkPicture(await renderTimelineStill(model.timeline!, at: 1, crop: nil, width: 640), "The pasted clip")
    model.closeProject()
    print("sizes: player, MP4, Premiere and Resolve agree at HD, 4K, square and 4:5; the corner clip stays, also when pasted")
}

private let lostClipStarts = ["holiday.mp4": 0.0, "beach.mp4": 3, "silent.mp4": 6, "music.caf": 9]

@MainActor
private func played(_ model: AppModel) throws -> [String: (picture: Bool, sound: Bool)] {
    guard let item = model.player?.currentItem else { throw AppError("No player item") }
    let pictures = AVAssetImageGenerator(asset: item.asset)
    pictures.videoComposition = item.videoComposition
    pictures.requestedTimeToleranceBefore = .zero
    pictures.requestedTimeToleranceAfter = .zero
    return try lostClipStarts.mapValues { start in
        let image = try pictures.copyCGImage(at: CMTime(seconds: start + 1.5, preferredTimescale: 600), actualTime: nil)
        return (lit(image), try loudness(item.asset, mix: item.audioMix, at: start + 1) > 0.001)
    }
}

private func lit(_ image: CGImage) -> Bool {
    var pixel = [UInt8](repeating: 0, count: 4)
    CGContext(data: &pixel, width: 1, height: 1, bitsPerComponent: 8, bytesPerRow: 4, space: CGColorSpaceCreateDeviceRGB(),
              bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!.draw(image, in: CGRect(x: 0, y: 0, width: 1, height: 1))
    return pixel.prefix(3).contains { $0 > 40 }
}

private func loudness(_ asset: AVAsset, mix: AVAudioMix?, at second: Double) throws -> Float {
    let reader = try AVAssetReader(asset: asset)
    let output = AVAssetReaderAudioMixOutput(audioTracks: asset.tracks(withMediaType: .audio), audioSettings: [
        AVFormatIDKey: kAudioFormatLinearPCM, AVLinearPCMIsFloatKey: true, AVLinearPCMBitDepthKey: 32, AVLinearPCMIsNonInterleaved: false])
    output.audioMix = mix
    reader.timeRange = CMTimeRange(start: CMTime(seconds: second, preferredTimescale: 600), duration: CMTime(seconds: 1, preferredTimescale: 600))
    reader.add(output)
    guard reader.startReading() else { throw reader.error ?? AppError("The sound cannot be read") }
    var peak: Float = 0
    while let sample = output.copyNextSampleBuffer(), let block = CMSampleBufferGetDataBuffer(sample) {
        var values = [Float](repeating: 0, count: CMBlockBufferGetDataLength(block) / 4)
        _ = values.withUnsafeMutableBytes { CMBlockBufferCopyDataBytes(block, atOffset: 0, dataLength: $0.count, destination: $0.baseAddress!) }
        peak = max(peak, values.map(abs).max() ?? 0)
    }
    guard reader.status == .completed else { throw reader.error ?? AppError("The sound stopped early") }
    return peak
}

@MainActor
private func checkLostFiles(in root: URL, clips: (holiday: URL, beach: URL, music: URL, silent: URL)) async throws {
    let files = FileManager.default, away = root.appendingPathComponent("away")
    let dir = root.appendingPathComponent("Lost.thegraycut")
    _ = try makeBlank(at: dir)
    let sources = [clips.holiday, clips.beach, clips.silent, clips.music]
    var model = makeModel()
    try await open(dir, in: model)
    for (role, urls) in [("video", Array(sources.prefix(3))), ("audio", [clips.music])] {
        model.addProjectMedia(urls, role: role)
        try await wait("the \(role) files", model) { model.mediaEntries.count >= urls.count && model.mediaEntries.contains { $0.role == role } && model.canEditTimeline }
    }
    func placeAll() async throws {
        for url in sources {
            guard let entry = model.mediaEntries.first(where: { $0.asset.filename == url.lastPathComponent }),
                  let track = model.timeline?.trackLayout?.tracks.first(where: { $0.id == (url == clips.music ? "a2" : "v1") }) else { throw AppError("No place for \(url.lastPathComponent)") }
            let before = placed(model).count
            try check(model.placeMedia(entry, on: track, at: Int(lostClipStarts[url.lastPathComponent]! * 30)), "\(url.lastPathComponent) cannot be placed")
            try await wait("\(url.lastPathComponent) on the timeline", model) { placed(model).count > before && model.canEditTimeline && !model.previewRebuilding }
        }
    }
    func heard(without lost: String? = nil) throws {
        for (name, seen) in try played(model) {
            try check(seen.picture == (name != lost && name != "music.caf") && seen.sound == (name != lost && name != "silent.mp4"),
                      "With \(lost ?? "nothing") lost, \(name) has picture \(seen.picture) and sound \(seen.sound)")
        }
    }
    func comeBack(_ problem: String?) async throws {
        NotificationCenter.default.post(name: NSApplication.didBecomeActiveNotification, object: nil)
        try await wait("the files to be checked again", model) { model.timeline?.assets.values.compactMap(\.problem) == (problem.map { [$0] } ?? []) && !model.previewRebuilding }
    }
    func export() async throws -> AppModel.ExportResult? {
        model.runExports([(.xml, root.appendingPathComponent("lost.xml")), (.resolve, root.appendingPathComponent("lost resolve.xml")), (.mp4, root.appendingPathComponent("lost.mp4"))])
        try await wait("the export with a lost file", model) { !model.isExporting }
        return model.exportResult
    }
    func refusal(_ name: String, _ problem: String) -> String {
        problem == "missing" ? "Cannot export. These files are missing: \(name). Put them back, or delete their clips."
            : "Cannot export. These files have changed: \(name). Put the old files back, or delete their clips."
    }
    func checkExportButton() async throws {
        let button = "Export selected formats", refused = refusal(clips.silent.lastPathComponent, "missing")
        model.dismissExportModal()
        model.showExportOptions()
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 460, height: 700), styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = NSHostingView(rootView: ExportModal().environmentObject(model))
        NSApp.activate(ignoringOtherApps: true)
        window.makeKeyAndOrderFront(nil)
        NSApp.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
        let sheet = InspectorHost(window: window)
        sheet.settle()
        for kind in [ExportKind.resolve, .mp4] { try check(sheet.press(kind.label), "\(kind.label) cannot be picked") }
        try check(sheet.has(button, enabled: true), "Export is off with every file in place")
        try files.moveItem(at: clips.silent, to: away)
        try await comeBack("missing")
        sheet.settle()
        try sheet.snapshot(root.appendingPathComponent("blank-export-off.png"))
        try check(sheet.has(button, enabled: false) && sheet.mentions(refused), "Export is on, or has no reason, with a lost file")
        window.sendTestKey(36)
        sheet.settle()
        try check(!model.isExporting && model.exportResult == .selection, "Return starts an export with a lost file")
        try files.moveItem(at: away, to: clips.silent)
        try await comeBack(nil)
        sheet.settle()
        try sheet.snapshot(root.appendingPathComponent("blank-export-on.png"))
        try check(sheet.has(button, enabled: true) && !sheet.mentions(refused), "Export stays off when the file is back")
        window.sendTestKey(36)
        sheet.settle()
        try await wait("the export with the file back", model) { !model.isExporting && model.exportResult != .selection }
        guard case .finished(let written, let left) = model.exportResult, written.count == 3, left.isEmpty else { throw AppError("With the file back the export ended with \(String(describing: model.exportResult))") }
        sheet.close()
        model.dismissExportModal()
    }
    try await placeAll()
    try heard()
    try await wait("the first sequence to settle", model) { model.sequenceBlocker == nil }
    await model.createSequence(tall: true)
    try await wait("the tall sequence", model) { model.activeSequenceID != MainSequence.id && model.canEditTimeline && model.timeline?.sequenceFormat.height == 1920 }
    try await placeAll()
    let (tall, tallCut) = (model.activeSequenceID, placed(model))
    try await wait("the tall sequence to settle", model) { model.sequenceBlocker == nil }
    try check(await model.switchSequence(to: MainSequence.id), "Main does not open")
    let cut = placed(model)
    model.closeProject()

    for (url, problem) in [(clips.holiday, "missing"), (clips.holiday, "changed"), (clips.silent, "missing"), (clips.music, "missing")] {
        let name = url.lastPathComponent
        try files.moveItem(at: url, to: away)
        if problem == "changed" { try files.copyItem(at: clips.beach, to: url) }
        model = makeModel()
        try await open(dir, in: model)
        let line = problem == "missing" ? "\(name) is missing" : "\(name) has changed"
        try check(placed(model) == cut && model.playerWarnings == [line] && model.errorMessage == nil,
                  "With \(name) \(problem) the cut is \(placed(model)), the warnings are \(model.playerWarnings), the error is \(model.errorMessage ?? "none")")
        try heard(without: name)
        let refused = refusal(name, problem)
        try check([ExportKind.xml, .resolve, .otio, .mp4].allSatisfy { model.exportRefusal($0) == refused } && model.exportRefusal(.srt) == nil,
                  "The export window says “\(model.exportRefusal(.mp4) ?? "nothing")”")
        let prepared = try await model.engine!.prepareAudio(model.timeline!)
        try check((try? buildComposition(prepared)) == nil, "An export can be built without \(name)")
        let movie = root.appendingPathComponent("refused.mp4")
        try check(model.runExports([(.xml, root.appendingPathComponent("refused.xml")), (.mp4, movie)]) == refused && !model.isExporting, "An export without \(name) starts")
        var phases: [String] = []
        let watch = model.$exportPhaseText.sink { phases.append($0) }
        model.runExports([(.srt, root.appendingPathComponent("lost.srt")), (.mp4, movie)])
        try await wait("the words without the movie", model) { !model.isExporting }
        watch.cancel()
        guard case .finished(let words, let left) = model.exportResult, words.map(\.lastPathComponent) == ["lost.srt"], left == [.mp4: refused] else { throw AppError("The words and the movie ended with \(String(describing: model.exportResult))") }
        try check(!phases.contains { $0.contains("private text") } && !files.fileExists(atPath: movie.path), "A refused movie still went through \(phases)")

        if url == clips.holiday, problem == "missing" {
            try check(await model.switchSequence(to: tall), "The tall sequence does not open: \(model.errorMessage ?? "")")
            try await wait("the tall sound", model) { !model.previewRebuilding && (try? played(model))?["beach.mp4"]?.sound == true }
            try check(placed(model) == tallCut && model.playerWarnings == [line], "The tall sequence shows \(model.playerWarnings)")
            try heard(without: name)
            try check(await model.switchSequence(to: MainSequence.id), "Main does not open again")
            let lost = model.timeline!.trackLayout!.clips.filter { model.timeline!.assets[$0.assetId]?.filename == name }.map(\.id)
            _ = await model.sendEdit(["kind": "timeline_edit", "action": "delete_clips", "clip_ids": lost])
            try check(model.exportRefusal(.mp4) == nil && model.playerWarnings == [line], "After the delete the export window says “\(model.exportRefusal(.mp4) ?? "nothing")”, the warnings are \(model.playerWarnings)")
            guard case .finished(let written, let left) = try await export(), written.count == 3, left.isEmpty else { throw AppError("No export after the delete: \(String(describing: model.exportResult))") }
            model.undo()
            try await wait("the undo", model) { placed(model) == cut && model.canEditTimeline && !model.previewRebuilding }
            try heard(without: name)
        }
        if problem == "changed" { try files.removeItem(at: url) }
        try files.moveItem(at: away, to: url)
        try await comeBack(nil)
        try check(placed(model) == cut && model.exportRefusal(.mp4) == nil, "The cut changed when \(name) came back")
        try heard()
        try await wait("the warning to go away", model) { model.playerWarnings.isEmpty }
        if url == clips.silent {
            try files.moveItem(at: url, to: away)
            try check(model.exportRefusal(.mp4) == nil, "The app knows too early")
            let late = try await export()
            guard case .finished(let written, let left) = late, written.isEmpty, left.count == 3, left.values.allSatisfy({ $0.contains(name) }) else { throw AppError("A file lost a moment ago gives \(String(describing: late))") }
            try await comeBack("missing")
            try heard(without: name)
            try files.moveItem(at: away, to: url)
            try await comeBack(nil)
            try heard()
            try await checkExportButton()
        }
        model.closeProject()
        print("lost file: \(name) \(problem)")
    }

    let single = root.appendingPathComponent("Single.thegraycut")
    _ = try makeBlank(at: single)
    model = makeModel()
    try await open(single, in: model)
    model.addProjectMedia([clips.silent], role: "video")
    try await wait("the only file", model) { model.mediaEntries.count == 1 && model.canEditTimeline }
    try check(model.placeMedia(model.mediaEntries[0], on: model.timeline!.trackLayout!.tracks[0], at: 0), "The only file cannot be placed")
    try await wait("the only clip", model) { placed(model).count == 1 && model.canEditTimeline && !model.previewRebuilding }
    model.closeProject()
    try files.moveItem(at: clips.silent, to: away)
    model = makeModel()
    try await open(single, in: model)
    try await wait("the player of a project without any file", model) { model.player?.currentItem?.status == .readyToPlay }
    try check(placed(model).count == 1 && model.errorMessage == nil, "A project without any file shows “\(model.errorMessage ?? "no clip")”")
    try check(try await !lit(renderTimelineStill(model.timeline!, at: 1, crop: nil, width: 320)), "A still without any file is not black")
    try files.moveItem(at: away, to: clips.silent)
    try await comeBack(nil)
    model.closeProject()
    print("lost file: the only one")
}

@MainActor
private func checkNewMac(in root: URL, video: URL) async throws {
    let mac = try FakeMac(root.appendingPathComponent("new-mac")), settings = AppSettings.shared
    AppSettings.shared = AppSettings(defaults: mac.defaults)
    setenv("GRAYCUT_ENGINE_CMD", mac.engine.joined(separator: " "), 1)
    defer { unsetenv("GRAYCUT_ENGINE_CMD"); AppSettings.shared = settings }
    let dir = root.appendingPathComponent("New Mac.thegraycut")
    _ = try makeBlank(at: dir)
    let model = makeModel()
    model.openProject(at: dir)
    let host = window(model)
    try await wait("the missing tools", model) { model.runTask == nil }
    host.settle()
    try check(model.phase == .setup && host.has("The app needs ffmpeg and ffprobe") && host.has("Help ▸ Setup Checklist shows what to do.")
              && host.has("Retry") && !host.mentions("Drop your takes here"),
              "A Mac without ffmpeg shows “\(model.errorMessage ?? "nothing")”")
    try host.snapshot(root.appendingPathComponent("blank-new-mac.png"))

    for tool in ["ffmpeg", "ffprobe"] {
        try mac.write(".local/bin/\(tool)", "PATH='\(EngineClient.processEnvironment()["PATH"]!)' exec \(tool) \"$@\"")
    }
    try check(host.press("Retry"), "Retry cannot be pressed with the tools in place")
    try await wait("Retry with the tools", model) { model.runTask == nil }
    try check(model.phase == .review, "Retry did not open the project: \(model.errorMessage ?? "no error")")
    model.addProjectMedia([video], role: "video")
    try await wait("the video on a new Mac", model) { model.mediaEntries.count == 1 && model.canEditTimeline }
    try check(model.errorMessage == nil, "Adding a video on a new Mac says “\(model.errorMessage ?? "")”")
    host.close()
    model.closeProject()
    print("new Mac: no ffmpeg, Retry, then a video without the speech model")
}

@MainActor
private func checkBothKinds(in root: URL, video: URL) async throws {
    let dir = root.appendingPathComponent("Both.thegraycut")
    let (bundle, _) = try ProjectBundle.create(at: dir, scriptSource: nil, inputs: [])
    let blank = try String(contentsOfFile: "src/graycut/templates/blank.json", encoding: .utf8)
    try blank.replacingOccurrences(of: "[\"video\",", with: "[\"screencast\", \"video\",").write(to: bundle.templatePath, atomically: true, encoding: .utf8)
    let model = makeModel()
    try await open(dir, in: model)
    try check(model.has("screencast") && model.has("video"), "The template with both kinds was not read")
    model.addProjectMedia([video], role: "video")
    try await wait("the video beside screencasts", model) { model.mediaEntries.count == 1 && model.canEditTimeline }
    try check(model.mediaEntries[0].role == "video", "“Add video” made a \(model.mediaEntries[0].role) in a template with both kinds")
    model.closeProject()
    print("both kinds: a video stays a video")
}

@MainActor
private func checkTutorial(in root: URL, screencast: URL) async throws {
    let script = root.appendingPathComponent("script.md")
    try "### Opening\nHello there.\n".write(to: script, atomically: true, encoding: .utf8)
    let dir = root.appendingPathComponent("Tutorial.thegraycut")
    let (bundle, _) = try ProjectBundle.create(at: dir, scriptSource: script, inputs: [])
    let model = makeModel()
    try await open(dir, in: model)
    model.addProjectMedia([screencast], role: nil)
    try await wait("the screencast", model) { model.mediaEntries.map(\.role) == ["screencast"] && model.canEditTimeline }
    let host = window(model)
    for name in tutorialOnly.dropFirst() + ["Review", "Captions", "Sequences", "Audio", "Chat", "Clip", "Export"] {
        try check(host.has(name), "The tutorial lacks “\(name)”")
    }
    try check(!host.has("Videos") && host.mentions("0 takes · 1 screencasts"), "The tutorial shows Videos or a wrong count")
    model.addTakes([root.appendingPathComponent("holiday.mp4")])
    host.settle()
    try check(host.has("Build cut"), "The tutorial lacks “Build cut”")
    try check(graphicsMenu(model) == [false, false, false, false], "The File menu hides motion graphics in a tutorial")
    try check(!FileManager.default.fileExists(atPath: bundle.templatePath.path), "A tutorial project got a template.json")
    try host.snapshot(root.appendingPathComponent("tutorial.png"))
    model.template = ProjectTemplate(files: ["talking_head", "video"])
    host.settle()
    try check(host.has("Videos") && !host.has("Intro") && host.has("Add screencasts"), "A template without screencasts hides one that is there")
    model.template = nil

    model.closeProject()
    let empty = root.appendingPathComponent("Empty.thegraycut")
    _ = try ProjectBundle.create(at: empty, scriptSource: nil, inputs: [])
    model.openProject(at: empty)
    try await wait("the empty tutorial", model) { model.phase == .setup && model.hasProject && model.runTask == nil }
    host.settle()
    try check(host.mentions("Drop your takes here") && !host.has("Retry"), "An empty tutorial project does not ask for takes")
    host.close()
    model.closeProject()
    print("tutorial: today's buttons, tabs and groups")
}

@MainActor
private func checkPicker(in root: URL, clip: URL) async throws {
    let folder = root.appendingPathComponent("templates")
    try FileManager.default.copyItem(at: URL(fileURLWithPath: "src/graycut/templates"), to: folder)
    try Data("{".utf8).write(to: folder.appendingPathComponent("broken.json"))
    try Data(#"{"version": 1, "name": "Archive", "files": ["video"], "tracks": []}"#.utf8).write(to: folder.appendingPathComponent("z.json"))
    let titles = ProjectTemplate.all(in: [root.appendingPathComponent("none"), folder]).map(\.title)
    try check(titles == ["Screencast tutorial", "Archive", "Blank"], "The switch lists \(titles)")
    try check(ProjectTemplate.all(in: [root]).isEmpty, "A folder without templates gives a switch")

    let model = makeModel(), delegate = AppDelegate()
    delegate.model = model
    let script = root.appendingPathComponent("script.md")
    await model.inspectNewProjectFiles([clip, script], destination: nil)?.value
    model.vocabularyText = "Kubernetes"
    model.videoFolder = root
    let host = window(model)
    let setup = ["Drop an intro", "Video folder", "Script-free setup", "⌘O  Add files", "Ready · 2 files"]
    func openTitle() -> String {
        let item = NSMenuItem(title: "", action: #selector(AppDelegate.openFileCommand), keyEquivalent: "o")
        _ = delegate.validateMenuItem(item)
        return item.title
    }
    try await wait("the switch", model) { host.has("Screencast tutorial") && host.has("Blank") }
    try check(model.template == nil && host.mentions("A talking head read from a script") && openTitle() == "Add Files…", "The switch does not start on the tutorial")
    for name in setup { try check(host.has(name), "The tutorial setup lacks “\(name)”") }
    try host.snapshot(root.appendingPathComponent("picker-tutorial.png"))

    try check(host.press("Blank"), "Blank cannot be picked")
    try check(host.has("Create project  ⌘↩", enabled: true) && host.has("Name") && host.mentions("An empty timeline") && openTitle() == "Open Project…",
              "Blank lacks the name, Create or its description")
    for name in setup { try check(!host.has(name), "The Blank setup shows “\(name)”") }
    try check(model.inspectNewProjectFiles([clip], destination: nil) == nil, "Blank takes a dropped file")
    try host.snapshot(root.appendingPathComponent("picker-blank.png"))
    model.newProject(at: root)
    try check(model.errorMessage?.contains("already exists") == true, "Blank takes the place of a folder that is there")
    try check(host.press("Screencast tutorial") && model.newProjectMedia.allURLs.count == 2 && host.has("Ready · 2 files")
              && model.vocabularyText == "Kubernetes" && model.videoFolder == root, "A Blank project that was not made lost the tutorial setup")
    model.errorMessage = nil

    func contents(_ dir: URL) throws -> [String] { try FileManager.default.contentsOfDirectory(atPath: dir.path).sorted() }
    try check(host.press("Blank"), "Blank cannot be picked again")
    let blank = root.appendingPathComponent("Picked blank.thegraycut")
    model.newProject(at: blank)
    let (bundle, meta) = try ProjectBundle.open(blank)
    try check(contents(blank) == ["exports", "project.json", "template.json"]
              && Data(contentsOf: bundle.templatePath) == Data(contentsOf: URL(fileURLWithPath: "src/graycut/templates/blank.json")), "Blank made \(try contents(blank))")
    try check(meta.inputs.isEmpty && meta.initialScreencastPaths == [] && meta.script == nil && meta.vocabulary == nil && meta.videoFolder == nil, "Dropped files went into the Blank project")
    try check(model.run(), "The new Blank project does not open: \(model.errorMessage ?? "")")
    try await wait("the new Blank project", model) { model.phase == .review && model.canEditTimeline && host.has("Videos") }

    model.resetToSetup()
    try await wait("the switch on the tutorial", model) { model.template == nil && host.has("Drop talking-head clips") }
    await model.inspectNewProjectFiles([clip, script], destination: nil)?.value
    let tutorial = root.appendingPathComponent("Picked tutorial.thegraycut")
    model.newProject(at: tutorial)
    try check(contents(tutorial) == ["exports", "project.json", "script.md"] && ProjectBundle.open(tutorial).1.initialScreencastPaths?.count == 1, "The tutorial made \(try contents(tutorial))")
    host.close()
    model.closeProject()
    print("picker: \(titles), both kinds made")
}
