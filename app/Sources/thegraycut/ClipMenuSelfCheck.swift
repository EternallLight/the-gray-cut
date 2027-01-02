import AppKit
import SwiftUI

private final class SentEdits: @unchecked Sendable { var edits: [String] = [] }

@MainActor
func runClipMenuSelfCheck() -> Bool {
    var failures: [String] = []
    func check(_ condition: Bool, _ message: String) { if !condition { failures.append(message) } }
    func clip(_ id: String, _ kind: String, _ track: String, _ start: Int, _ duration: Int, link: String? = nil) -> TrackClip {
        TrackClip(id: id, originId: id.components(separatedBy: ":").last!, originKind: kind, kind: track.hasPrefix("v") ? "video" : "audio",
                  trackId: track, assetId: "take", startFrame: start, durationFrames: duration, sourceIn: Rational(num: 30, den: 30),
                  sourceOut: Rational(num: 30+duration, den: 30), speed: 1, visible: true, opacity: 1, policy: "source",
                  talkingHead: true, linkId: link, suppressed: false)
    }
    let words = clip("segment:1", "segment", "v1", 30, 60, link: "pair"), sound = clip("audio:segment:1", "segment", "a1", 30, 60, link: "pair")
    let later = clip("segment:2", "segment", "v1", 150, 60)
    let screen = clip("overlay:s1", "overlay", "v2", 240, 60), music = clip("music", "placed", "a2", 300, 60)
    let model = AppModel()
    defer { model.teardown() }
    let segments = [words, later].map { clip in
        Segment(segId: clip.originId, spanId: nil, kind: "speech", assetId: "take", sourceIn: clip.sourceIn, sourceOut: clip.sourceOut,
                timelineStart: Rational(num: clip.startFrame, den: 30), duration: Rational(num: clip.durationFrames, den: 30), confidence: 1,
                markers: [], reasons: [], boundarySource: "", alternates: [])
    }
    model.timeline = Timeline(timebase: 30, segments: segments, assets: ["take": AssetInfo(id: "take", path: "/take.mp4", filename: "take.mp4", width: 160, height: 90, fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: true, durationS: 60)],
                              sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
    model.timeline?.trackLayout = TrackLayout(version: 1, tracks: ["v1", "v2", "a1", "a2"].map {
        TimelineTrack(id: $0, kind: $0.hasPrefix("v") ? "video" : "audio", name: $0, muted: false, gainDb: 0)
    }, clips: [words, sound, later, screen, music])
    model.timeline?.overlays = [screen.overlayValue(timebase: 30)].map { value in
        OverlayClip(clipId: "s1", assetId: "take", sourceIn: value.sourceIn, sourceOut: value.sourceOut, timelineStart: value.timelineStart,
                    duration: value.duration, speed: 1, ownerSectionId: nil, runId: nil)
    }
    model.phase = .review
    model.sidePanel = nil
    let sent = SentEdits()
    model.engine = EngineClient(requestHandler: { method, params in
        if method == "edits.apply", let op = params?["op"] as? [String: Any] { sent.edits.append(op["action"] as? String ?? op["kind"] as? String ?? "") }
        throw AppError("Clip menu check captured the edit")
    })
    var shown: [String] = []
    let finder = class_getInstanceMethod(NSWorkspace.self, #selector(NSWorkspace.activateFileViewerSelecting(_:)))!
    method_setImplementation(finder, imp_implementationWithBlock({ _, urls in shown += urls.compactMap { ($0 as? URL)?.path } }
        as @convention(block) (NSWorkspace, NSArray) -> Void))

    let app = NSApplication.shared
    app.setActivationPolicy(.regular)
    app.finishLaunching()
    app.activate(ignoringOtherApps: true)
    let window = NSWindow(contentRect: NSRect(x: 20, y: 20, width: 1100, height: 400), styleMask: .titled, backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    defer { window.close() }
    let host = NSHostingView(rootView: FlexibleTimelineView().background(ShortcutKeys()).environmentObject(model))
    window.contentView = host
    window.makeKeyAndOrderFront(nil)
    let delegate = AppDelegate()
    delegate.model = model
    delegate.window = window
    app.mainMenu = makeMainMenu(delegate: delegate)
    guard let menu = app.mainMenu?.items.compactMap(\.submenu).first(where: { $0.title == "Clip" }) else {
        print("FAIL  there is no Clip menu")
        return false
    }
    func settle() {
        let deadline = Date().addingTimeInterval(2)
        repeat { RunLoop.main.run(until: Date().addingTimeInterval(0.03)) } while (model.brollMutationCount > 0 || !model.landingClips.isEmpty) && Date() < deadline
        model.errorMessage = nil
    }
    func pick(_ clip: TrackClip?, at seconds: Double = 2) {
        model.setClipSelection(clip.map { [$0.id] } ?? [])
        model.playheadS = seconds
        settle()
        sent.edits = []
        shown = []
    }
    settle()
    check(app.keyWindow === window, "The editor window is not key")

    let left = "\u{f702}", right = "\u{f703}", up = "\u{f700}", down = "\u{f701}", backspace = "\u{7f}"
    let edit: [(title: String, key: String, flags: NSEvent.ModifierFlags, code: CGKeyCode, clip: TrackClip, sent: String)] = [
        ("Split at Playhead", "k", .command, 40, words, "split_clips"),
        ("Merge with Next Clip", "", [], 0, words, "group"),
        ("Delete", backspace, [], 51, words, "delete_clips"),
        ("Nudge Edge Back One Frame", left, [], 123, screen, "trim"),
        ("Nudge Edge Forward One Frame", right, [], 124, screen, "trim"),
        ("Slower by 0.25×", "[", [], 33, screen, "overlay_speed"),
        ("Faster by 0.25×", "]", [], 30, screen, "overlay_speed"),
        ("Unlink Audio and Video", "l", .command, 37, words, "unlink"),
        ("Link Audio and Video", "l", .command, 37, screen, "link"),
        ("Add Default Fades", "d", .command, 2, words, "default_fades"),
        ("Disable Source Audio", "", [], 0, music, "audio_enabled"),
        ("Talking Head", "t", [], 17, screen, "overlay_props")]
    let look: [(title: String, key: String, flags: NSEvent.ModifierFlags, code: CGKeyCode, clip: TrackClip?, selects: String?)] = [
        ("Select Clip at Playhead", "d", [], 2, nil, words.id),
        ("Select Previous Clip", up, .option, 126, later, words.id),
        ("Select Next Clip", down, .option, 125, words, later.id),
        ("Properties", "", [], 0, words, words.id),
        ("Show in Finder", "r", [.command, .shift], 15, words, words.id)]
    func items() -> [NSMenuItem] { menu.update(); return menu.items.filter { !$0.isSeparatorItem } }
    func item(_ title: String) -> NSMenuItem? { items().first { $0.title == title } }
    func on() -> Set<String> { Set(items().filter { $0.isEnabled && !$0.isHidden }.map(\.title)) }

    pick(words)
    check(items().map(\.title) == (edit.map(\.title)+look.map(\.title)).filter { $0 != "Link Audio and Video" }, "Wrong commands: \(items().map(\.title))")
    check(items().allSatisfy { $0.keyEquivalent.isEmpty }, "A closed Clip menu holds keys")
    menu.delegate?.menuWillOpen?(menu)
    for (title, key, flags) in edit.map({ ($0.title, $0.key, $0.flags) })+look.map({ ($0.title, $0.key, $0.flags) }) {
        guard let item = item(title) else { continue }
        check(item.keyEquivalent == key && (key.isEmpty || item.keyEquivalentModifierMask == flags), "The open menu shows a wrong key for \(title)")
    }
    menu.delegate?.menuDidClose?(menu)
    check(items().allSatisfy { $0.keyEquivalent.isEmpty }, "The Clip menu keeps its keys after it closes")

    let always: Set = ["Properties", "Show in Finder"]
    let changes: Set = ["Delete", "Nudge Edge Back One Frame", "Nudge Edge Forward One Frame"]
    let screencast: Set = ["Slower by 0.25×", "Faster by 0.25×", "Talking Head", "Add Default Fades", "Link Audio and Video"]
    let states: [(String, TrackClip?, Double, Set<String>)] = [
        ("nothing under the playhead", nil, 0, []),
        ("only the playhead on a clip", nil, 2, ["Split at Playhead", "Select Clip at Playhead", "Select Previous Clip", "Select Next Clip"]),
        ("the first talking-head clip", words, 2, always.union(changes).union(["Split at Playhead", "Merge with Next Clip", "Unlink Audio and Video",
            "Add Default Fades", "Select Clip at Playhead", "Select Next Clip"])),
        ("the playhead off the selected clip", later, 0, always.union(changes).union(["Link Audio and Video", "Add Default Fades", "Select Previous Clip"])),
        ("a screencast", screen, 0, always.union(changes).union(screencast)),
        ("music", music, 0, always.union(changes).union(["Link Audio and Video", "Disable Source Audio"]))]
    for (name, clip, seconds, expected) in states {
        pick(clip, at: seconds)
        check(on() == expected, "\(name): on \(on().symmetricDifference(expected).sorted()) differ")
    }
    pick(screen, at: 0)
    check(item("Talking Head")?.state == .on, "Talking Head has no check mark")
    model.isExporting = true
    check(on() == always, "A busy editor leaves \(on().subtracting(always)) on")
    model.isExporting = false
    model.timelineSelection = .gap(TrackGap(trackId: "v1", startFrame: 90, endFrame: 150))
    check(on() == ["Delete"], "A selected gap turns on \(on())")
    pick(screen, at: 0)
    model.setClipSelection([words.id, screen.id])
    check(on().isDisjoint(with: ["Merge with Next Clip", "Nudge Edge Back One Frame"]) && on().contains("Delete"), "Two clips: wrong commands")
    pick(screen, at: 0)
    model.template = ProjectTemplate(files: ["video"])
    check(Set(items().filter(\.isHidden).map(\.title)) == ["Merge with Next Clip", "Slower by 0.25×", "Faster by 0.25×", "Talking Head"], "A Blank project shows commands it cannot use")
    model.template = nil
    let sheet = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 200, height: 100), styleMask: .titled, backing: .buffered, defer: false)
    sheet.isReleasedWhenClosed = false
    window.beginSheet(sheet)
    settle()
    check(on().isEmpty, "The menu works behind a sheet")
    window.endSheet(sheet)
    sheet.close()
    window.makeKeyAndOrderFront(nil)
    settle()

    for panel in [nil, .chat] as [AppModel.SidePanel?] {
        for command in edit {
            pick(command.clip)
            model.sidePanel = panel
            guard let item = item(command.title), item.isEnabled else { failures.append("\(command.title) is off"); continue }
            menu.performActionForItem(at: menu.index(of: item))
            settle()
            check(sent.edits == [command.sent], "Menu \(command.title) sent \(sent.edits)")
        }
        for command in look {
            pick(command.clip)
            model.sidePanel = panel
            guard let item = item(command.title), item.isEnabled else { failures.append("\(command.title) is off"); continue }
            menu.performActionForItem(at: menu.index(of: item))
            settle()
            check(model.selectedTrackClipID == command.selects && sent.edits.isEmpty && shown == (command.title == "Show in Finder" ? ["/take.mp4"] : [])
                  && (command.title != "Properties" || model.sidePanel == .clip), "Menu \(command.title) did something else")
        }
    }
    for command in edit where !command.key.isEmpty {
        pick(command.clip)
        model.sidePanel = .clip
        window.sendTestKey(command.code, flags: command.flags, text: command.key)
        settle()
        check(sent.edits == [command.sent], "Key for \(command.title) sent \(sent.edits)")
    }
    for command in look where !command.key.isEmpty {
        pick(command.clip)
        model.sidePanel = .clip
        window.sendTestKey(command.code, flags: command.flags, text: command.key)
        settle()
        check(model.selectedTrackClipID == command.selects && sent.edits.isEmpty && shown == (command.title == "Show in Finder" ? ["/take.mp4"] : []), "Key for \(command.title) did something else")
    }
    pick(screen)
    model.sidePanel = nil
    for (key, code) in [("t", 17), ("[", 33), ("]", 30)] { window.sendTestKey(CGKeyCode(code), text: key); settle() }
    check(sent.edits.isEmpty, "T, [ and ] changed a clip with the Clip panel closed")

    let chat = ChatTextView(frame: NSRect(x: 0, y: 0, width: 300, height: 60)), field = NSTextField(frame: NSRect(x: 320, y: 0, width: 300, height: 24))
    for box in [chat, field] as [NSView] {
        host.addSubview(box)
        for clip in [nil, screen] {
            pick(clip)
            window.makeFirstResponder(box)
            guard let text = window.firstResponder as? NSTextView else { failures.append("No text focus"); continue }
            text.string = ""
            var typed = 0
            for (key, code) in [("c", 8), ("t", 17), ("[", 33), ("]", 30), ("d", 2), ("с", 8), ("е", 17), ("х", 33), ("ъ", 30), ("в", 2)] {
                window.sendTestKey(CGKeyCode(code), text: key)
                typed += 1
                check(text.string.count == typed, "\(type(of: box)): typing \(key) gave “\(text.string)”")
            }
            let full = text.string
            window.sendTestKey(51, text: backspace)
            check(text.string == String(full.dropLast()), "\(type(of: box)): the delete key gave “\(text.string)”")
            window.sendTestKey(123, text: left)
            check(text.selectedRange().location == typed-2, "\(type(of: box)): the left arrow did not move the cursor")
            window.sendTestKey(126, flags: .option, text: up)
            check(text.selectedRange().location == 0, "\(type(of: box)): Option-up did not move the cursor")
            settle()
            check(sent.edits.isEmpty && model.selectedTrackClipID == clip?.id && model.timelineTool == .selection, "\(type(of: box)): typing changed the timeline")
            check((clip == nil) != on().contains("Delete"), "\(type(of: box)): text focus changed what the menu offers")
            print("typed in \(type(of: box)) with \(clip?.id ?? "no clip"): \(full)")
        }
        window.makeFirstResponder(nil)
        box.removeFromSuperview()
    }
    for failure in failures { print("FAIL  "+failure) }
    if failures.isEmpty { print("PASS  Clip menu: \(items().count) commands, on and off, one action per click and per key, and typing in the chat and a text field") }
    return failures.isEmpty
}
