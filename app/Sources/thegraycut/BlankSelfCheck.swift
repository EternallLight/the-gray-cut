import AppKit
import AVFoundation
import Combine
import SwiftUI

private let tutorialOnly = ["Build cut", "Plan Coverage", "Find shorts", "Output QA", "Lexicon", "Edited", "Original", "Script target",
                            "Script", "Talking head", "Video folder", "Screencasts", "Motion graphics", "Intro"]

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
        try await checkBothKinds(in: root, video: clips.beach)
        try await checkTutorial(in: root, screencast: clips.silent)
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
    let (bundle, _) = try ProjectBundle.create(at: dir, scriptSource: nil, inputs: [])
    try FileManager.default.copyItem(at: URL(fileURLWithPath: "src/graycut/templates/blank.json"), to: bundle.templatePath)
    let model = makeModel()
    try await open(dir, in: model)

    var host = window(model)
    func checkHidden(_ when: String) throws {
        for name in tutorialOnly + ["Captions"] { try check(!host.has(name), "Blank shows “\(name)” \(when)") }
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
    print("hidden: \(tutorialOnly.count + 1) names, 4 menu items")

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
