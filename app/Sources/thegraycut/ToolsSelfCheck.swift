import AppKit
import SwiftUI

func runTrackSnapSelfCheck() -> Bool {
    let candidateSets = [[100, 99], [99, 100], [99, 101], [101, 99], [100, 100, 103], [], [-3, 0, 7, 2]]
    let offsetSets = [[0], [0, 30], [0, 2], [2, 0], [3, -3, 3], []]
    var checked = 0
    for candidates in candidateSets {
        for offsets in offsetSets {
            let index = TrackSnapIndex(offsets: offsets, candidates: candidates)
            for frame in [-10, -2, 0, 1, 3, 7, 90, 98, 100, 102] {
                for tolerance in [-1.0, 0, 2, 3.5, 6] {
                    let best = candidates.flatMap { target in offsets.map { (target: target, adjustment: target-frame-$0) } }
                        .filter { Double(abs($0.adjustment)) <= tolerance }.min { abs($0.adjustment) < abs($1.adjustment) }
                    let expected = (frame+(best?.adjustment ?? 0), best?.target)
                    let actual = index.snap(frame, tolerance: tolerance)
                    let trimmed = snapTrackFrame(frame, offsets: offsets, candidates: candidates, tolerance: tolerance)
                    guard actual.frame == expected.0 && actual.candidate == expected.1,
                          trimmed.frame == expected.0 && trimmed.candidate == expected.1 else {
                        print("FAIL snap equivalence frame=\(frame) offsets=\(offsets) candidates=\(candidates)"); return false
                    }
                    checked += 1
                }
            }
        }
    }
    let large = TrackSnapIndex(offsets: (0..<2000).flatMap { [$0*3, $0*3] },
                               candidates: (0..<2000).flatMap { [$0*3+10000, $0*3+10000] })
    let result = large.snap(9999, tolerance: 2)
    guard large.offsets.count == 2000, large.candidates.count == 2000, result.frame == 10000, result.candidate == 10000 else {
        print("FAIL large group snap result or deduplication"); return false
    }
    print("PASS snap equivalence for \(checked) cases including ties and empty inputs, plus 2000 deduplicated moving and fixed edges")
    return true
}

@MainActor
func runToolsSelfCheck(evidence: String) -> Bool {
    guard runTrackSnapSelfCheck() else { return false }
    let output = URL(fileURLWithPath: evidence)
    try? FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
    var failures: [String] = []
    func check(_ condition: Bool, _ message: String) { if !condition { failures.append(message) } }
    func clip(_ id: String, _ track: String, _ start: Int, _ duration: Int, link: String? = nil) -> TrackClip {
        TrackClip(id: id, originId: id, originKind: "placed", kind: track.hasPrefix("v") ? "video" : "audio", trackId: track,
                  assetId: "take", startFrame: start, durationFrames: duration, sourceIn: Rational(num: 0, den: 30),
                  sourceOut: Rational(num: duration, den: 30), speed: 1, visible: true, opacity: 1, policy: "source",
                  talkingHead: false, linkId: link, suppressed: false)
    }
    let first = clip("first", "v1", 30, 60, link: "pair")
    let audio = clip("audio", "a1", 30, 60, link: "pair")
    let second = clip("second", "v1", 180, 60)
    let sound = clip("sound", "a2", 120, 30)
    let tracks = [("v1", "video"), ("v2", "video"), ("a1", "audio"), ("a2", "audio")].map {
        TimelineTrack(id: $0.0, kind: $0.1, name: $0.0, muted: false, gainDb: 0)
    }
    var timeline = Timeline(timebase: 30, segments: [], assets: [:], sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
    timeline.trackLayout = TrackLayout(version: 1, tracks: tracks, clips: [first, audio, second, sound])
    let model = AppModel()
    model.timeline = timeline
    model.phase = .review
    let app = NSApplication.shared
    app.setActivationPolicy(.regular)
    app.finishLaunching()
    app.activate(ignoringOtherApps: true)
    let window = ToolsTestWindow(contentRect: NSRect(x: 20, y: 20, width: 1100, height: 268), styleMask: .borderless, backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    window.acceptsMouseMovedEvents = true
    defer { window.orderOut(nil); window.close() }
    let host = NSHostingView(rootView: VStack(spacing: 0) { TimelineToolbox(); FlexibleTimelineView() }.background(ShortcutKeys()).environmentObject(model))
    host.frame = NSRect(x: 0, y: 0, width: 1100, height: 268)
    window.contentView = host
    window.makeKeyAndOrderFront(nil)
    let deadline = Date().addingTimeInterval(75)
    func settle() {
        guard Date() < deadline else { failures.append("Native fixture exceeded its deadline"); return }
        RunLoop.main.run(until: Date().addingTimeInterval(0.12))
        host.layoutSubtreeIfNeeded()
    }
    func snapshot(_ name: String) {
        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { return }
        host.cacheDisplay(in: host.bounds, to: bitmap)
        try? bitmap.representation(using: .png, properties: [:])?.write(to: output.appendingPathComponent(name+".png"))
    }
    func mouse(_ type: NSEvent.EventType, x: Double, y: Double, flags: NSEvent.ModifierFlags = [], clicks: Int = 1) {
        window.sendTestMouse(type, x: x, y: y, flags: flags, clicks: clicks)
        settle()
    }
    func click(_ x: Double, _ y: Double, flags: NSEvent.ModifierFlags = [], clicks: Int = 1) {
        mouse(.leftMouseDown, x: x, y: y, flags: flags, clicks: clicks)
        mouse(.leftMouseUp, x: x, y: y, flags: flags, clicks: clicks)
    }
    func nativeKey(_ code: CGKeyCode, flags: NSEvent.ModifierFlags = []) {
        window.sendTestKey(code, flags: flags)
        settle()
    }
    let shortcuts = ShortcutKeys.Coordinator(model: model)
    @discardableResult
    func key(_ text: String, flags: NSEvent.ModifierFlags = [], code: UInt16 = 0) -> NSEvent? {
        let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: flags, timestamp: 0, windowNumber: window.windowNumber,
                                    context: nil, characters: text, charactersIgnoringModifiers: text, isARepeat: false, keyCode: code)!
        return shortcuts.handle(event, in: window)
    }
    let toolKeys: [(String, UInt16, TimelineTool)] = [("v", 9, .selection), ("a", 0, .trackSelect(.forward)),
        ("r", 15, .rateStretch), ("c", 8, .razor), ("м", 9, .selection), ("ф", 0, .trackSelect(.forward)),
        ("к", 15, .rateStretch), ("с", 8, .razor)]
    var requests: [[String: Any]] = []
    model.engine = EngineClient(requestHandler: { method, params in
        if method == "edits.apply", let params { requests.append(params) }
        throw AppError("Tools check captured the edit")
    })
    settle()
    model.timelineZoom.pointsPerSecond = 60
    settle()
    click(230, 10)
    check(app.isActive && window.isKeyWindow && app.keyWindow === window && window.isVisible, "Real native focus was not established")
    try? "active=\(app.isActive) key=\(window.isKeyWindow) keyWindowMatches=\(app.keyWindow === window) visible=\(window.isVisible)\n".write(to: output.appendingPathComponent("focus.txt"), atomically: true, encoding: .utf8)
    nativeKey(0)
    check(model.timelineTool == .trackSelect(.forward), "A did not choose Track Select Forward")
    click(332, 127)
    check(model.selectedClipIDs == ["first", "second", "audio", "sound"], "Forward pointer selection did not reach every unlocked track")
    check(requests.isEmpty, "Track Select click created an edit")
    nativeKey(0, flags: .shift)
    click(332, 127)
    check(model.timelineTool == .trackSelect(.backward) && model.selectedClipIDs == ["first", "audio"], "Shift-A did not keep backward direction across unlocked tracks")
    key("a")
    click(332, 127, flags: .shift)
    check(model.selectedClipIDs == ["first", "second"] && Set(model.selectedTrackClips.map(\.id)) == ["first", "second", "audio"],
          "Pointer Shift did not narrow to the clicked track and keep linked closure")
    key("a", flags: .shift)
    click(632, 127, flags: .shift)
    check(model.selectedClipIDs == ["first", "second"], "Backward pointer Shift did not narrow to the clicked track")
    click(632, 127)
    check(model.selectedClipIDs == ["first", "second", "audio", "sound"], "Backward clip click did not reach every unlocked track")
    snapshot("backward-all-tracks")
    key("a")
    click(332, 70)
    check(model.selectedClipIDs == ["first", "second", "audio", "sound"], "Empty-track click did not select across unlocked tracks")
    click(332, 70, flags: .shift)
    check(model.selectedClipIDs.isEmpty, "Pointer Shift on an empty track selected another track")
    click(452, 127)
    check(model.selectedClipIDs == ["second", "sound"], "Forward gap click lost all-track scope")
    click(452, 127, flags: .shift)
    check(model.selectedClipIDs == ["second"], "Forward gap Shift-click did not narrow to its track")
    key("a", flags: .shift)
    click(452, 127)
    check(model.selectedClipIDs == ["first", "audio"], "Backward gap click lost all-track scope")
    click(452, 127, flags: .shift)
    check(model.selectedClipIDs == ["first"], "Backward gap Shift-click did not narrow to its track")
    key("a")
    mouse(.leftMouseDown, x: 332, y: 127)
    mouse(.leftMouseDragged, x: 272, y: 127)
    snapshot("track-slide")
    mouse(.leftMouseUp, x: 272, y: 127)
    var op = requests.last?["op"] as? [String: Any]
    check(requests.count == 1 && op?["action"] as? String == "move_clips" && op?["mode"] as? String == "slide" && op?["delta_frames"] as? Int == -30
          && op?["clip_ids"] as? [String] == ["audio", "first", "second", "sound"],
          "Track Select drag did not send one clamped group slide")
    requests = []
    model.errorMessage = nil
    mouse(.leftMouseDown, x: 332, y: 127, flags: .shift)
    mouse(.leftMouseDragged, x: 362, y: 127, flags: .shift)
    mouse(.leftMouseUp, x: 362, y: 127, flags: .shift)
    op = requests.last?["op"] as? [String: Any]
    check(requests.count == 1 && op?["clip_ids"] as? [String] == ["first", "second"],
          "Track Select body Shift-drag did not narrow its frozen selection")
    requests = []
    model.errorMessage = nil
    mouse(.leftMouseDown, x: 452, y: 127)
    mouse(.leftMouseDragged, x: 482, y: 127)
    mouse(.leftMouseUp, x: 482, y: 127)
    op = requests.last?["op"] as? [String: Any]
    check(requests.count == 1 && op?["clip_ids"] as? [String] == ["second", "sound"],
          "Track Select background drag did not retain all-track scope")
    requests = []
    model.errorMessage = nil
    key("r")
    check(model.timelineTool == .rateStretch, "R did not choose Rate Stretch")
    settle()
    mouse(.mouseMoved, x: 409, y: 127)
    check(NSCursor.current == NSCursor.resizeLeftRight, "Rate Stretch right-edge hover did not show the resize cursor")
    mouse(.leftMouseDown, x: 409, y: 127)
    mouse(.leftMouseDragged, x: 469, y: 127)
    snapshot("rate-stretch")
    mouse(.leftMouseUp, x: 469, y: 127)
    op = requests.last?["op"] as? [String: Any]
    check(requests.count == 1 && op?["action"] as? String == "rate_stretch" && op?["duration_frames"] as? Int == 90,
          "Right-edge drag did not send one whole-frame rate stretch")
    requests = []
    model.errorMessage = nil
    key("c")
    check(model.timelineTool == .razor && requests.isEmpty, "C cut immediately instead of selecting Razor")
    click(332, 127, flags: .shift)
    op = requests.last?["op"] as? [String: Any]
    check(requests.count == 1 && op?["action"] as? String == "split_clips" && op?["at_frame"] as? Int == 50
          && op?["clip_ids"] as? [String] == ["audio", "first"], "Shift-Razor pointer click did not send one deduplicated parent edit")
    requests = []
    model.errorMessage = nil
    key("v")
    check(model.timelineTool == .selection, "V did not restore Selection")
    model.selectTrackClip(first)
    model.playheadS = 2
    key("k", flags: .command)
    settle()
    op = requests.last?["op"] as? [String: Any]
    check(requests.count == 1 && op?["action"] as? String == "split_clips" && op?["at_frame"] as? Int == 60, "Command-K did not use the canonical split action")
    let field = NSTextField(string: "Position X")
    field.frame = NSRect(x: 850, y: 240, width: 120, height: 22)
    host.addSubview(field)
    window.makeFirstResponder(field)
    settle()
    check(window.firstResponder is NSTextView && window.isKeyWindow, "Text focus guard did not receive a real field editor")
    for text in ["v", "a", "r", "c"] {
        check(key(text) != nil && model.timelineTool == .selection, "Text input selected the \(text) tool")
    }
    for (text, code, _) in toolKeys {
        for flags: NSEvent.ModifierFlags in [[], .shift, .command, .control, .option] {
            check(key(text, flags: flags, code: code) != nil && model.timelineTool == .selection, "Text focus selected the \(text)/\(flags.rawValue) tool")
        }
    }
    check(key("a", flags: .shift) != nil && key("k", flags: .command) != nil, "Modified tool keys escaped the text focus guard")
    window.makeFirstResponder(nil)
    field.removeFromSuperview()
    key("r")
    mouse(.leftMouseDown, x: 409, y: 127)
    mouse(.leftMouseDragged, x: 439, y: 127)
    key("v")
    requests = []
    mouse(.leftMouseUp, x: 469, y: 127)
    check(requests.isEmpty, "Changing tools during a held drag committed an edit")
    func revise() {
        do {
            let encoder = JSONEncoder()
            encoder.keyEncodingStrategy = .convertToSnakeCase
            let layout = try JSONSerialization.jsonObject(with: encoder.encode(model.timeline!.trackLayout!))
            let payload: [String: Any] = ["revision": model.editRevision+1, "can_undo": true, "can_redo": false, "log": [],
                "timeline": ["timebase": 30, "segments": [], "assets": [:], "sequence_format": ["width": 160, "height": 90, "fps": 30],
                             "track_layout": layout]]
            let result = try EngineClient.decoder().decode(EditResult.self, from: JSONSerialization.data(withJSONObject: payload))
            Task { await model.applyEditResult(result) }
            settle()
        } catch { failures.append("Revision fixture failed: \(error)") }
    }
    let owner = model.engine
    for reason in ["escape", "revision", "project", "tool", "engine"] {
        key("a")
        requests = []
        mouse(.leftMouseDown, x: 452, y: 127)
        mouse(.leftMouseDragged, x: 482, y: 127)
        switch reason {
        case "escape": key("\u{1b}")
        case "revision": revise()
        case "project": model.adopt(ProjectBundle(dir: output.appendingPathComponent("other.thegraycut")),
                                   ProjectMeta(name: "Other", inputs: [], script: nil, lastRun: nil))
        case "engine": model.engine = EngineClient(requestHandler: { _, params in
            if let params { requests.append(params) }; throw AppError("Replacement engine")
        })
        default: key("v"); key("a")
        }
        settle()
        mouse(.leftMouseDragged, x: 512, y: 127)
        mouse(.leftMouseUp, x: 532, y: 127)
        check(requests.isEmpty, "Gap Track Select restarted after "+reason)
        model.engine = owner
        model.errorMessage = nil
    }
    for reason in ["escape", "revision", "project", "tool"] {
        key("c")
        requests = []
        mouse(.leftMouseDown, x: 332, y: 70, flags: .shift)
        if reason == "escape" { key("\u{1b}") }
        else if reason == "revision" { revise() }
        else if reason == "project" {
            model.adopt(ProjectBundle(dir: output.appendingPathComponent("razor-other.thegraycut")),
                        ProjectMeta(name: "Other", inputs: [], script: nil, lastRun: nil))
        } else { key("v"); key("c") }
        settle()
        mouse(.leftMouseDragged, x: 342, y: 70, flags: .shift)
        mouse(.leftMouseUp, x: 352, y: 70, flags: .shift)
        check(requests.isEmpty, "Background Shift-Razor cut after "+reason)
        model.errorMessage = nil
    }
    requests = []
    key("c")
    mouse(.leftMouseDown, x: 332, y: 70, flags: .shift)
    mouse(.leftMouseDragged, x: 342, y: 70)
    mouse(.leftMouseUp, x: 352, y: 70)
    op = requests.last?["op"] as? [String: Any]
    check(requests.count == 1 && op?["at_frame"] as? Int == 60, "Background Razor lost its initial Shift modifier: count=\(requests.count) op=\(String(describing: op))")
    requests = []
    model.timelineZoom.pointsPerSecond = 25
    settle()
    click(282, 127)
    op = requests.last?["op"] as? [String: Any]
    check(requests.count == 1 && op?["at_frame"] as? Int == 60, "Low-zoom strip X50 cut the wrong frame: \(String(describing: op))")
    requests = []
    model.errorMessage = nil
    let boundary = clip("boundary", "v2", 0, 60)
    model.timeline?.trackLayout?.clips.append(boundary)
    key("a")
    settle()
    click(282, 127)
    check(model.selectedClipIDs == ["first", "second", "audio", "sound"],
          "Low-zoom Track Select included a clip ending exactly at strip X50")
    model.timeline?.trackLayout?.clips.removeAll { $0.id == boundary.id }
    model.timelineZoom.pointsPerSecond = 60
    key("v")
    model.setClipSelection([first.id, second.id])
    settle()
    mouse(.leftMouseDown, x: 332, y: 127, flags: .option)
    mouse(.leftMouseDragged, x: 362, y: 127, flags: .option)
    snapshot("overlapping-copy-preview")
    mouse(.leftMouseUp, x: 362, y: 127, flags: .option)
    op = requests.last?["op"] as? [String: Any]
    check(requests.count == 1 && op?["action"] as? String == "clone_clips" && op?["delta_frames"] as? Int == 15
          && op?["clip_ids"] as? [String] == ["first", "second"], "Overlapping Option-drag refused a selected linked group")
    requests = []
    model.errorMessage = nil
    model.setClipSelection([first.id])
    mouse(.leftMouseDown, x: 332, y: 127, flags: .option)
    mouse(.leftMouseDragged, x: 272, y: 127, flags: .option)
    snapshot("overlapping-copy-at-zero")
    mouse(.leftMouseUp, x: 272, y: 127, flags: .option)
    op = requests.last?["op"] as? [String: Any]
    check(requests.count == 1 && op?["action"] as? String == "clone_clips" && op?["delta_frames"] as? Int == -30,
          "Overlapping Option-drag to zero did not clone once")
    requests = []
    model.errorMessage = nil
    key("a")
    model.timeline?.trackLayout?.tracks[2].locked = true
    model.setClipSelection([second.id])
    settle()
    click(332, 127)
    check(model.selectedClipIDs == [second.id] && model.toast?.title == "Can't slide a locked linked component",
          "All-track selection changed a locked linked group")
    model.timeline?.trackLayout?.tracks[2].locked = false
    model.timeline?.trackLayout?.tracks[3].locked = true
    settle()
    click(332, 127)
    check(model.selectedClipIDs == ["first", "second", "audio"], "All-track selection included an independent locked track")
    model.timeline?.trackLayout?.tracks[3].locked = false
    key("v")
    var fixed = first
    fixed.id = "destination"; fixed.trackId = "v2"; fixed.linkId = "destination-pair"
    var fixedAudio = audio
    fixedAudio.id = "destination-audio"; fixedAudio.trackId = "a2"; fixedAudio.linkId = "destination-pair"
    model.timeline?.trackLayout?.clips += [fixed, fixedAudio]
    model.timeline?.trackLayout?.tracks[3].locked = true
    model.setClipSelection([first.id])
    settle()
    mouse(.leftMouseDown, x: 332, y: 127, flags: .option)
    mouse(.leftMouseDragged, x: 332, y: 70, flags: .option)
    snapshot("locked-destination-copy")
    mouse(.leftMouseUp, x: 332, y: 70, flags: .option)
    check(requests.isEmpty && model.toast?.detail?.contains("locked") == true,
          "Vertical component copy accepted a locked destination partner")
    for (text, code, tool) in toolKeys {
        check(key(text, code: code) == nil && model.timelineTool == tool, "Layout tool key \(text)/\(code) did not choose \(tool.name)")
        for flags: NSEvent.ModifierFlags in [.shift, .command, .control, .option, [.command, .shift], [.control, .shift], [.option, .shift]] {
            model.chooseTimelineTool(.selection)
            let result = key(text, flags: flags, code: code)
            if flags == .shift && tool == .trackSelect(.forward) {
                check(result == nil && model.timelineTool == .trackSelect(.backward), "Shift-\(text) did not choose backward selection")
            } else {
                check(model.timelineTool == .selection, "Modified layout key \(text)/\(flags.rawValue) changed tools")
                if !flags.contains(.command) { check(result != nil, "Modified layout key \(text)/\(flags.rawValue) was consumed") }
            }
        }
    }
    for (text, code, expected): (String, UInt16, TimelineTool) in [("v", 15, .selection), ("a", 8, .trackSelect(.forward)),
        ("r", 9, .rateStretch), ("c", 0, .razor)] {
        check(key(text, code: code) == nil && model.timelineTool == expected, "Physical fallback replaced Latin \(text)")
    }
    model.chooseTimelineTool(.selection)
    for (text, code): (String, UInt16) in [("1", 0), ("q", 9), ("ы", 1), ("\u{f702}", 123), ("\u{f702}", 0), ("１", 0)] {
        _ = key(text, code: code)
        check(model.timelineTool == .selection, "Unrelated key \(text)/\(code) changed tools")
    }
    let savedTimeline = model.timeline
    model.timeline = nil
    check(key("ф", code: 0) != nil && model.timelineTool == .selection, "Layout shortcut ran without a timeline")
    model.timeline = savedTimeline
    let foreignEvent = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0, windowNumber: 0,
        context: nil, characters: "ф", charactersIgnoringModifiers: "ф", isARepeat: false, keyCode: 0)!
    check(shortcuts.handle(foreignEvent, in: window) === foreignEvent && model.timelineTool == .selection, "Layout shortcut ran for another event window")
    let sheet = ToolsTestWindow(contentRect: NSRect(x: 0, y: 0, width: 200, height: 100), styleMask: .titled, backing: .buffered, defer: false)
    sheet.isReleasedWhenClosed = false
    check(shortcuts.handle(foreignEvent, in: sheet) === foreignEvent && model.timelineTool == .selection, "Layout shortcut ran without the owner key window")
    window.beginSheet(sheet)
    check(key("ф", code: 0) != nil && model.timelineTool == .selection, "Layout shortcut ran behind a sheet")
    window.endSheet(sheet)
    sheet.orderOut(nil)
    sheet.close()
    window.makeKeyAndOrderFront(nil)
    settle()
    check(window.isKeyWindow && app.keyWindow === window, "Layout guard checks lost the real key window")
    model.timeline = timeline
    model.timelineZoom.pointsPerSecond = 60
    model.sidePanel = .chat
    model.setClipSelection([])
    settle()
    click(332, 127)
    check(model.sidePanel == .chat && model.selectedClipIDs == [first.id], "A native clip click did not keep Chat open")
    click(332, 127)
    click(332, 127, clicks: 2)
    check(model.sidePanel == .clip && model.selectedTrackClipID == first.id, "A native clip double-click did not open Clip from Chat")
    snapshot("tools-final")
    let result = failures.isEmpty ? "Native tool keys, Latin and Cyrillic layout keys, modifiers and real focus guards, both track directions and all-track scope, pointer slide, rate edge hover and stretch, one-op Razor, Command-K and held-drag cancellation passed.\n" : failures.joined(separator: "\n")+"\n"
    try? result.write(to: output.appendingPathComponent("result.txt"), atomically: true, encoding: .utf8)
    print(result)
    return failures.isEmpty
}

private final class ToolsTestWindow: NSWindow {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { true }
}
