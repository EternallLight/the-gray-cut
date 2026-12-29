import AppKit
import SwiftUI

@MainActor
func runClipboardSelectionSelfCheck() -> Bool {
    let model = AppModel()
    let video = TrackClip(id: "segment:story", originId: "story", originKind: "segment", kind: "video", trackId: "v1", assetId: "take",
                          startFrame: 60, durationFrames: 60, sourceIn: Rational(num: 30, den: 30), sourceOut: Rational(num: 90, den: 30),
                          speed: 1, visible: true, opacity: 1, policy: "speech", talkingHead: false, linkId: "right", suppressed: false)
    var left = video
    left.id = "audio:segment:story"; left.kind = "audio"; left.trackId = "a1"; left.startFrame = 0; left.durationFrames = 15; left.linkId = "left"
    var right = left
    right.id = "audio:segment:story~7:insert"; right.originId = "story~7:insert"; right.startFrame = 45; right.durationFrames = 105; right.linkId = "right"
    var copiedVideo = video
    copiedVideo.id = "copy:9:1"; copiedVideo.originId = copiedVideo.id; copiedVideo.originKind = "placed"; copiedVideo.linkId = "copy-pair"
    var copiedAudio = copiedVideo
    copiedAudio.id = "audio:copy:9:1"; copiedAudio.originId = copiedAudio.id; copiedAudio.kind = "audio"; copiedAudio.trackId = "a1"
    var timeline = Timeline(timebase: 30, segments: [], assets: [:], sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
    timeline.trackLayout = TrackLayout(version: 1, tracks: [], clips: [video, left, right, copiedVideo, copiedAudio])
    model.timeline = timeline
    model.selectTranscriptClip("story")
    guard model.selectedClipIDs == [left.id], model.selectedTrackClips.map(\.id) == [left.id] else { print("FAIL: left narration selected the shifted video"); return false }
    model.selectTranscriptClip("story~7:insert")
    guard model.selectedClipIDs == [right.id], Set(model.selectedTrackClips.map(\.id)) == [video.id, right.id] else { print("FAIL: right narration selected the left audio"); return false }
    model.selectTranscriptClip(copiedAudio.originId)
    guard model.selectedClipIDs == [copiedAudio.id], Set(model.selectedTrackClips.map(\.id)) == [copiedVideo.id, copiedAudio.id] else { print("FAIL: copied narration selected the original"); return false }
    var rightVideo = copiedVideo
    rightVideo.id += "~7:right"; rightVideo.originId = rightVideo.id; rightVideo.startFrame = 90; rightVideo.durationFrames = 30
    rightVideo.linkId = "copied-right"
    var rightAudio = copiedAudio
    rightAudio.id += "~7:right"; rightAudio.originId = rightAudio.id; rightAudio.startFrame = 90; rightAudio.durationFrames = 30
    rightAudio.linkId = "copied-right"
    model.timeline?.trackLayout?.clips += [rightVideo, rightAudio]
    model.selectTranscriptClip(rightAudio.originId)
    guard model.selectedClipIDs == [rightAudio.id], Set(model.selectedTrackClips.map(\.id)) == [rightVideo.id, rightAudio.id] else {
        print("FAIL: copied right narration selected its left piece"); return false
    }
    model.playheadS = 222.64
    let pasteboard = NSPasteboard(name: .init("thegraycut-selfcheck"))
    model.copyPlayheadTime(to: pasteboard)
    guard pasteboard.string(forType: .string) == "3:42.633", model.toast?.title == "Copied 3:42.633" else {
        print("FAIL: copied playhead time was \(pasteboard.string(forType: .string) ?? "nil"), not 3:42.633"); return false
    }
    let examples: [(Double, Double, String)] = [
        (222.6, 30, "3:42.600"), (222.64, 30, "3:42.633"), (222.9, 30, "3:42.900"),
        (59.0 / 60, 60, "0:00.983"), (59.999, 60, "1:00.000"), (3599.99, 30, "1:00:00.000"),
        (3723.5, 30, "1:02:03.500"), (107999.0 * 1001 / 30000, 30000.0 / 1001, "1:00:03.567"),
        (0, 30, "0:00.000"), (-3, 30, "0:00.000")
    ]
    for (seconds, rate, expected) in examples {
        let text = AppModel.frameClock(seconds, rate: rate)
        guard text == expected else { print("FAIL: frameClock(\(seconds), rate: \(rate)) was \(text), not \(expected)"); return false }
    }
    for rate in [60.0, 30.0, 30000.0 / 1001] {
        let last = Int(2 * 3600 * rate)
        for frame in Array(stride(from: 0, through: last, by: 997)) + [Int(rate.rounded(.up)) - 1, last] {
            for nudge in [-0.49, 0, 0.49] {
                let text = AppModel.frameClock((Double(frame) + nudge) / rate, rate: rate)
                guard let typed = AppModel.chatTypedTime(in: "@\(text) ", cursor: text.utf16.count + 2),
                      Int((typed.seconds * rate).rounded()) == frame else {
                    print("FAIL: frame \(frame) at \(rate) fps copied as \(text)"); return false
                }
            }
        }
    }
    _ = NSApplication.shared
    let window = CopyTimeTestWindow(contentRect: NSRect(x: 0, y: 0, width: 300, height: 100),
                                    styleMask: .borderless, backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    defer { window.close() }
    let box = ChatTextView(frame: window.contentView!.bounds)
    box.string = "Split the clip at "
    box.setSelectedRange(NSRange(location: 6, length: 3))
    window.contentView = box
    guard window.makeFirstResponder(box) else { print("FAIL: chat text did not take focus"); return false }
    func key(_ code: UInt16, _ text: String, _ flags: NSEvent.ModifierFlags) -> NSEvent {
        NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: flags, timestamp: 0,
                        windowNumber: window.windowNumber, context: nil, characters: text,
                        charactersIgnoringModifiers: text, isARepeat: false, keyCode: code)!
    }
    let shortcuts = ShortcutKeys.Coordinator(model: model)
    let copyTime = key(8, "C", [.command, .shift])
    pasteboard.setString("unchanged", forType: .string)
    guard shortcuts.handle(copyTime, in: window, pasteboard: pasteboard) == nil,
          pasteboard.string(forType: .string) == "3:42.633", model.toast?.title == "Copied 3:42.633",
          box.string == "Split the clip at ", box.selectedRange() == NSRange(location: 6, length: 3),
          window.firstResponder === box else {
        print("FAIL: copying the playhead from chat lost the time, draft, selection, or focus"); return false
    }
    for (code, text, flags) in [(UInt16(8), "c", NSEvent.ModifierFlags.command), (7, "x", .command),
                                (9, "v", .command), (6, "z", .command), (8, "c", []),
                                (8, "C", [.command, .shift, .option])] {
        let event = key(code, text, flags)
        guard shortcuts.handle(event, in: window, pasteboard: pasteboard) === event else {
            print("FAIL: copying the playhead intercepted another chat key"); return false
        }
    }
    let other = NSTextView(frame: box.frame)
    other.string = "Other text"
    window.contentView = other
    pasteboard.setString("unchanged", forType: .string)
    guard window.makeFirstResponder(other), shortcuts.handle(copyTime, in: window, pasteboard: pasteboard) === copyTime,
          pasteboard.string(forType: .string) == "unchanged", other.string == "Other text" else {
        print("FAIL: copying the playhead intercepted another text box"); return false
    }
    print("Clipboard narration selection follows the actual audio instance.")
    return true
}

private final class CopyTimeTestWindow: NSWindow {
    override var isKeyWindow: Bool { true }
}

@MainActor
func runClipboardSelfCheck(evidence: String) -> Bool {
    let output = URL(fileURLWithPath: evidence)
    try? FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
    DispatchQueue.global().asyncAfter(deadline: .now()+45) { fputs("Clipboard fixture timed out\n", stderr); exit(1) }
    var failures: [String] = []
    func check(_ value: Bool, _ message: String) { if !value { failures.append(message) } }
    func clip(_ id: String, _ track: String, _ start: Int, link: String? = nil) -> TrackClip {
        TrackClip(id: id, originId: id, originKind: "placed", kind: track.hasPrefix("v") ? "video" : "audio", trackId: track,
                  assetId: "take", startFrame: start, durationFrames: 60, sourceIn: Rational(num: 0, den: 30),
                  sourceOut: Rational(num: 60, den: 30), speed: 1, visible: true, opacity: 1, policy: "source",
                  talkingHead: false, linkId: link, suppressed: false)
    }
    let first = clip("first", "v1", 30, link: "pair")
    let audio = clip("audio:first", "a1", 30, link: "pair")
    let fixed = clip("fixed", "v2", 0)
    let tracks = [("v1", "video"), ("v2", "video"), ("a1", "audio"), ("a2", "audio")].map {
        TimelineTrack(id: $0.0, kind: $0.1, name: $0.0, muted: false, gainDb: 0)
    }
    let model = AppModel()
    model.phase = .review
    var timeline = Timeline(timebase: 30, segments: [], assets: [:], sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
    timeline.trackLayout = TrackLayout(version: 1, tracks: tracks, clips: [first, audio, fixed])
    model.timeline = timeline
    model.setClipSelection([first.id])
    let rpc = ClipboardFixtureRPC()
    let owner = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
    model.engine = owner
    let app = NSApplication.shared
    app.setActivationPolicy(.regular)
    app.finishLaunching()
    app.activate(ignoringOtherApps: true)
    let window = ClipboardFixtureWindow(contentRect: NSRect(x: 20, y: 20, width: 1100, height: 230), styleMask: .borderless, backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    let host = NSHostingView(rootView: FlexibleTimelineView().background(ShortcutKeys()).environmentObject(model))
    host.frame = NSRect(x: 0, y: 0, width: 1100, height: 230)
    window.contentView = host
    window.makeKeyAndOrderFront(nil)
    let menuOwner = AppDelegate()
    menuOwner.model = model
    menuOwner.window = window
    let oldMenu = app.mainMenu
    app.mainMenu = makeMainMenu(delegate: menuOwner)
    let pasteboard = NSPasteboard.general
    defer {
        window.orderOut(nil)
        window.close()
        app.mainMenu = oldMenu
    }
    func settle(_ interval: Double = 0.12) { RunLoop.main.run(until: Date().addingTimeInterval(interval)); host.layoutSubtreeIfNeeded() }
    func mouse(_ type: NSEvent.EventType, _ x: Double, _ y: Double, _ flags: NSEvent.ModifierFlags = []) {
        window.sendTestMouse(type, x: x, y: y, flags: flags)
        settle()
    }
    func key(_ code: CGKeyCode, _ flags: NSEvent.ModifierFlags) {
        window.sendTestKey(code, flags: flags)
        settle()
    }
    func snapshot(_ name: String) {
        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { return }
        host.cacheDisplay(in: host.bounds, to: bitmap)
        try? bitmap.representation(using: .png, properties: [:])?.write(to: output.appendingPathComponent(name+".png"))
    }
    func fixedPictureGreen() -> Double? {
        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { return nil }
        host.cacheDisplay(in: host.bounds, to: bitmap)
        let factor = Double(bitmap.pixelsWide)/host.bounds.width
        return bitmap.colorAt(x: Int(300*factor), y: Int(40*factor))?.usingColorSpace(.deviceRGB)
            .map { $0.greenComponent-max($0.redComponent, $0.blueComponent) }
    }
    func menu(_ title: String) {
        guard let edit = app.mainMenu?.items.compactMap(\.submenu).first(where: { $0.title == "Edit" }),
              let index = edit.items.firstIndex(where: { $0.title == title }) else { failures.append("Missing Edit menu "+title); return }
        edit.performActionForItem(at: index)
        settle()
    }
    settle()
    model.timelineZoom.pointsPerSecond = 60
    settle()
    mouse(.leftMouseDown, 30, 10)
    mouse(.leftMouseUp, 30, 10)
    check(app.isActive && app.keyWindow === window && window.isKeyWindow && window.isVisible, "Native key-window preconditions failed")
    model.setClipSelection([first.id])
    key(8, .command)
    check(pasteboard.data(forType: AppModel.clipPasteboardType) != nil && rpc.copies == 1 && rpc.edits.isEmpty, "Command-C did not publish a read-only snapshot")
    key(7, .command)
    check(rpc.edits.count == 1 && rpc.edits.last?["action"] as? String == "delete_clips", "Command-X did not send one group deletion")
    check(rpc.edits.last?["clip_ids"] as? [String] == ["first", "audio:first"], "Cut omitted its captured linked companion")
    rpc.edits = []
    key(9, .command)
    check(rpc.edits.count == 1 && rpc.edits.last?["action"] as? String == "paste_clips" && rpc.edits.last?["mode"] as? String == "overwrite", "Command-V did not paste once")
    rpc.edits = []
    key(9, [.command, .shift])
    settle(0.8)
    check(rpc.edits.count == 1 && rpc.edits.last?["mode"] as? String == "insert", "Command-Shift-V added a track or failed to insert")
    for title in ["Copy", "Cut", "Paste", "Paste Insert"] {
        rpc.edits = []
        let count = rpc.copies
        menu(title)
        check(title == "Copy" ? rpc.copies == count+1 && rpc.edits.isEmpty : rpc.edits.count == 1, "Native Edit menu failed for "+title)
    }
    rpc.edits = []
    model.setClipSelection([first.id])
    mouse(.leftMouseDown, 332, 89, .option)
    mouse(.leftMouseDragged, 482, 89, .option)
    snapshot("option-horizontal")
    mouse(.leftMouseUp, 482, 89, .option)
    check(rpc.edits.count == 1 && rpc.edits.last?["action"] as? String == "clone_clips", "Horizontal Option-drag did not clone once")
    rpc.edits = []
    mouse(.leftMouseDown, 332, 89, .option)
    mouse(.leftMouseDragged, 482, 32, .option)
    snapshot("option-vertical")
    mouse(.leftMouseUp, 482, 32, .option)
    check(rpc.edits.count == 1 && (rpc.edits.last?["track_targets"] as? [String: String])?["first"] == "v2", "Vertical Option-drag lost explicit track placement")
    rpc.edits = []
    mouse(.leftMouseDown, 332, 89, .option)
    mouse(.leftMouseDragged, 332, 32, .option)
    snapshot("option-video-component")
    mouse(.leftMouseUp, 332, 32, .option)
    check(rpc.edits.count == 1 && rpc.edits.last?["delta_frames"] as? Int == 0
          && rpc.edits.last?["components_only"] as? Bool == true
          && rpc.edits.last?["clip_ids"] as? [String] == [first.id], "Straight vertical video copy did not retain only explicit components")
    rpc.edits = []
    model.setClipSelection([audio.id])
    mouse(.leftMouseDown, 332, 151, .option)
    mouse(.leftMouseDragged, 332, 191, .option)
    snapshot("option-audio-component")
    mouse(.leftMouseUp, 332, 191, .option)
    check(rpc.edits.count == 1 && rpc.edits.last?["components_only"] as? Bool == true
          && rpc.edits.last?["clip_ids"] as? [String] == [audio.id]
          && (rpc.edits.last?["track_targets"] as? [String: String])?[audio.id] == "a2", "Straight vertical audio copy did not retain only explicit audio")
    rpc.edits = []
    model.setClipSelection([first.id])
    mouse(.leftMouseDown, 332, 89, .command)
    mouse(.leftMouseDragged, 302, 89, .command)
    snapshot("command-insert")
    let hiddenFixed = fixedPictureGreen()
    mouse(.leftMouseDragged, 482, 89, .command)
    snapshot("command-insert-beyond-fixed")
    let restoredFixed = fixedPictureGreen()
    check(hiddenFixed != nil && restoredFixed != nil && restoredFixed! > hiddenFixed!+0.1,
          "Insert source visibility did not update across a fixed clip boundary")
    mouse(.leftMouseDragged, 302, 89, .command)
    mouse(.leftMouseUp, 302, 89, .command)
    check(rpc.edits.count == 1 && rpc.edits.last?["action"] as? String == "move_clips" && rpc.edits.last?["mode"] as? String == "insert", "Command-drag did not insert once")
    rpc.edits = []
    mouse(.leftMouseDown, 332, 89, [.command, .option])
    mouse(.leftMouseDragged, 482, 89, [.command, .option])
    mouse(.leftMouseUp, 482, 89, [.command, .option])
    check(rpc.edits.isEmpty, "Combined Option-Command drag created an edit")
    mouse(.leftMouseDown, 332, 89, .option)
    mouse(.leftMouseDragged, 482, 89, .option)
    model.cancelTimelineGesture()
    mouse(.leftMouseUp, 482, 89, .option)
    check(rpc.edits.isEmpty, "Canceled Option drag created an edit")
    mouse(.leftMouseDown, 332, 89, .option)
    mouse(.leftMouseUp, 332, 89, .option)
    check(rpc.edits.isEmpty, "Zero-distance Option gesture created an edit")
    let privateBoard = NSPasteboard(name: .init("graycut-clipboard-fixture-"+UUID().uuidString))
    defer { privateBoard.releaseGlobally() }
    model.setClipSelection([first.id])
    rpc.delay = 0.3
    model.copyClips(cutting: false, pasteboard: privateBoard)
    settle(0.03)
    model.setClipSelection([fixed.id])
    model.playheadS = 8
    settle(0.4)
    check(privateBoard.data(forType: AppModel.clipPasteboardType) != nil, "Changing destination selection discarded the frozen Copy")
    rpc.edits = []
    model.pasteClips(inserting: false, pasteboard: privateBoard)
    settle()
    check(rpc.edits.count == 1 && rpc.edits.last?["start_frame"] as? Int == 240, "Delayed Copy did not paste at the new destination")
    rpc.edits = []
    model.setClipSelection([first.id])
    model.copyClips(cutting: true, pasteboard: privateBoard)
    settle(0.03)
    model.copyClips(cutting: false, pasteboard: privateBoard)
    settle(0.4)
    check(rpc.edits.isEmpty && privateBoard.data(forType: AppModel.clipPasteboardType) != nil, "Stale Cut reply deleted clips or blocked the newer copy")
    let latestData = privateBoard.data(forType: AppModel.clipPasteboardType) ?? Data()
    let latestSnapshot = (try? JSONSerialization.jsonObject(with: latestData)) as? [String: Any]
    check(latestSnapshot?["copy_tag"] as? Int == rpc.copies, "An older Copy reply replaced the latest clipboard snapshot")
    privateBoard.clearContents()
    model.copyClips(cutting: true, pasteboard: privateBoard)
    settle(0.03)
    model.engine = EngineClient(requestHandler: { _, _ in throw AppError("Replacement engine") })
    settle(0.4)
    check(rpc.edits.isEmpty && privateBoard.data(forType: AppModel.clipPasteboardType) == nil, "Old engine reply changed the clipboard or project")
    model.engine = owner
    rpc.delay = 0
    let field = NSTextField(frame: NSRect(x: 20, y: 5, width: 180, height: 24))
    field.stringValue = "clipboard text"
    host.addSubview(field)
    window.makeFirstResponder(field)
    field.selectText(nil)
    settle()
    check(window.firstResponder is NSTextView && window.isKeyWindow, "Text focus was not established")
    let copyCount = rpc.copies
    key(8, .command)
    check(rpc.copies == copyCount && pasteboard.string(forType: .string) == "clipboard text", "Text Command-C was stolen by clip commands")
    menu("Cut")
    check(rpc.edits.isEmpty && field.stringValue.isEmpty, "Text Cut menu was stolen by clip commands")
    menu("Paste")
    check(field.stringValue == "clipboard text" && rpc.edits.isEmpty, "Text Paste menu was stolen by clip commands")
    let other = ClipboardFixtureWindow(contentRect: NSRect(x: 30, y: 30, width: 200, height: 100), styleMask: .borderless, backing: .buffered, defer: false)
    other.isReleasedWhenClosed = false
    window.makeFirstResponder(nil)
    other.makeKeyAndOrderFront(nil)
    settle()
    menu("Copy")
    check(rpc.copies == copyCount, "A different key window copied timeline clips")
    other.close()
    window.makeKeyAndOrderFront(nil)
    let preview = insertPreview([fixed], at: 15, span: 60, timebase: 30)
    check(preview.map(\.startFrame) == [0, 75] && preview.map(\.durationFrames) == [15, 45], "Insert preview did not show split and shifted fixed pieces")
    for failure in failures { print("FAIL: "+failure) }
    let result = failures.isEmpty ? "Clipboard keyboard/menu, text focus, async guards, horizontal/vertical cloning, insertion, cancellation and preview passed.\n" : failures.joined(separator: "\n")+"\n"
    try? result.write(to: output.appendingPathComponent("result.txt"), atomically: true, encoding: .utf8)
    print(result)
    return failures.isEmpty
}

@MainActor
private final class ClipboardFixtureRPC {
    var copies = 0
    var edits: [[String: Any]] = []
    var delay = 0.0

    func call(_ method: String, _ params: [String: Any]?) async throws -> Data {
        if method == "clipboard.copy" {
            copies += 1
            let tag = copies
            if delay > 0 { try await Task.sleep(nanoseconds: UInt64(delay*1_000_000_000)) }
            return try JSONSerialization.data(withJSONObject: ["version": 1, "project": "/fixture", "source_generation": NSNull(),
                "revision": 0, "copy_tag": tag, "clips": [["id": "first"], ["id": "audio:first"]], "raw_effects": ["preserved": true]])
        }
        if method == "edits.apply", let op = params?["op"] as? [String: Any] { edits.append(op) }
        throw AppError("Clipboard check captured the request")
    }
}

private final class ClipboardFixtureWindow: NSWindow {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { true }
}

@MainActor
func runClipboardSequenceSelfCheck() async -> Bool {
    DispatchQueue.global().asyncAfter(deadline: .now()+15) { fputs("Clipboard sequence check timed out\n", stderr); exit(1) }
    var failures: [String] = []
    for scenario in ["copy", "cut", "newer-copy", "external", "external-after-cut", "engine-switch", "project-switch", "rejected-cut"] {
        let board = NSPasteboard(name: .init("graycut-sequence-"+UUID().uuidString))
        defer { board.releaseGlobally() }
        guard board.setData(Data("{\"old\":true}".utf8), forType: AppModel.clipPasteboardType) else {
            print("FAIL: Named pasteboard is unavailable")
            return false
        }
        let rpc = ClipboardSequenceRPC()
        rpc.rejectCut = scenario == "rejected-cut"
        rpc.delayCut = scenario == "external-after-cut"
        let model = AppModel()
        model.phase = .review
        var timeline = Timeline(timebase: 30, segments: [], assets: [:], sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
        timeline.trackLayout = TrackLayout(version: 1, tracks: [], clips: [])
        model.timeline = timeline
        model.engine = EngineClient(requestHandler: { method, params in try await rpc.call(method, params) })
        model.setClipSelection(["first"])
        model.playheadS = 2
        let cutting = ["cut", "external-after-cut", "engine-switch", "rejected-cut"].contains(scenario)
        model.copyClips(cutting: cutting, pasteboard: board)
        model.pasteClips(inserting: false, pasteboard: board)
        model.playheadS = 9
        try? await Task.sleep(nanoseconds: 30_000_000)
        if scenario == "newer-copy" { model.copyClips(cutting: false, pasteboard: board) }
        if scenario == "external" { board.clearContents(); board.setString("external", forType: .string) }
        if scenario == "engine-switch" { model.engine = EngineClient(requestHandler: { _, _ in throw AppError("Replacement engine") }) }
        if scenario == "project-switch" {
            model.adopt(ProjectBundle(dir: URL(fileURLWithPath: "/private/tmp/clipboard-other.thegraycut")),
                        ProjectMeta(name: "Other fixture", inputs: [], script: nil, lastRun: nil))
        }
        if scenario == "external-after-cut" {
            try? await Task.sleep(nanoseconds: 150_000_000)
            board.clearContents()
            board.setString("external", forType: .string)
        }
        try? await Task.sleep(nanoseconds: 500_000_000)
        let actions = rpc.requests.compactMap { ($0["op"] as? [String: Any])?["action"] as? String }
        if scenario == "copy" || scenario == "cut" {
            let expected = scenario == "cut" ? ["delete_clips", "paste_clips"] : ["paste_clips"]
            let paste = rpc.requests.last?["op"] as? [String: Any]
            let snapshot = paste?["snapshot"] as? [String: Any]
            if actions != expected || paste?["start_frame"] as? Int != 60 || snapshot?["current"] as? Bool != true
                || rpc.requests.last?["expected_revision"] as? Int != (scenario == "cut" ? 1 : 0) {
                failures.append("Immediate Paste did not wait for \(scenario) at its captured destination: \(rpc.requests)")
            }
        } else if scenario == "rejected-cut" || scenario == "external-after-cut" {
            if actions != ["delete_clips"] { failures.append("Paste continued after a rejected Cut") }
        } else if !actions.isEmpty { failures.append("Queued Paste survived \(scenario)") }
        if scenario.hasPrefix("external"), board.string(forType: .string) != "external" { failures.append("Old Copy replaced an external clipboard") }
    }
    for failure in failures { print("FAIL: "+failure) }
    if failures.isEmpty { print("Immediate Paste waits for captured Copy or Cut and preserves newer clipboard, external clipboard, owner, and rejection guards.") }
    return failures.isEmpty
}

@MainActor
private final class ClipboardSequenceRPC {
    var requests: [[String: Any]] = []
    var revision = 0
    var rejectCut = false
    var delayCut = false

    func call(_ method: String, _ params: [String: Any]?) async throws -> Data {
        if method == "clipboard.copy" {
            try await Task.sleep(nanoseconds: 150_000_000)
            return Data("{\"version\":1,\"project\":\"/fixture\",\"source_generation\":null,\"clips\":[{\"id\":\"first\"}],\"current\":true}".utf8)
        }
        guard method == "edits.apply", let params else { throw AppError("Unexpected clipboard sequence request") }
        requests.append(params)
        if delayCut, (params["op"] as? [String: Any])?["action"] as? String == "delete_clips" { try await Task.sleep(nanoseconds: 150_000_000) }
        if rejectCut, (params["op"] as? [String: Any])?["action"] as? String == "delete_clips" { throw AppError("Cut rejected") }
        guard params["expected_revision"] as? Int == revision else { throw AppError("Stale clipboard sequence revision") }
        revision += 1
        return try JSONSerialization.data(withJSONObject: ["revision": revision, "can_undo": true, "can_redo": false, "log": [],
            "timeline": ["timebase": 30, "segments": [], "assets": [:], "sequence_format": ["width": 160, "height": 90, "fps": 30],
                         "track_layout": ["version": 1, "tracks": [], "clips": []]]])
    }
}
