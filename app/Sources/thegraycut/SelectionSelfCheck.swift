import AppKit
import SwiftUI

@MainActor
func runSelectionSelfCheck(evidence: String) -> Bool {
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
    let independent = clip("sound", "a2", 120, 30)
    let tracks = [("v1", "video"), ("v2", "video"), ("a1", "audio"), ("a2", "audio")].map {
        TimelineTrack(id: $0.0, kind: $0.1, name: $0.0, muted: false, gainDb: 0)
    }
    var timeline = Timeline(timebase: 30, segments: [], assets: [:], sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
    timeline.trackLayout = TrackLayout(version: 1, tracks: tracks, clips: [first, audio, second, independent])
    let model = AppModel()
    model.timeline = timeline
    model.phase = .review
    for (from, step, to) in [(0.0, 1, 1.0), (3, 1, 4), (4, -1, 3), (8, 1, 8)] {
        model.playheadS = from
        model.jumpToCut(step)
        check(model.playheadS == to, "jump \(step) from \(from) s landed at \(model.playheadS) s")
    }
    let cutModel = AppModel()
    var cutTimeline = timeline
    cutTimeline.trackLayout?.clips = [clip("before", "v1", 0, 123), clip("after", "v1", 123, 60)]
    cutModel.timeline = cutTimeline
    cutModel.jumpToCut(1)
    check(cutModel.playingTrackClip?.id == "after", "jump to frame 123 resolved \(cutModel.playingTrackClip?.id ?? "no clip")")
    model.playheadS = 222.9
    let pasteboard = NSPasteboard(name: .init("thegraycut-selfcheck"))
    model.copyPlayheadTime(to: pasteboard)
    check(pasteboard.string(forType: .string) == "3:42.900", "copied playhead time was not 3:42.900")
    model.selectTrackClip(first)
    check(model.selectedClipIDs == ["first"] && Set(model.selectedTrackClips.map(\.id)) == ["first", "audio"], "single selection did not expand one linked group")
    check(model.inspectedTrackClip?.id == "first" && model.selectedClipCount == 1, "linked pair was shown as multiple independent clips")
    model.selectTrackClip(audio)
    check(model.inspectedTrackClip?.id == "audio" && model.selectedClipCount == 1, "linked audio did not retain its component inspector")
    model.selectTrackClip(first)
    model.selectTrackClip(second, extending: true)
    model.selectTrackClip(independent, extending: true)
    check(model.selectedClipIDs == ["first", "second", "sound"] && model.selectedClipCount == 3, "Shift-add lost a mixed component")
    check(model.inspectedTrackClip == nil, "mixed selection exposed one clip's properties")
    model.selectTrackClip(audio, extending: true)
    check(model.selectedClipIDs == ["second", "sound"], "Shift-toggle of a linked companion did not remove its group")
    model.setClipSelection(["first", "second"], primary: "absent")
    check(model.selectedTrackClipID == "first", "primary identity escaped the selected set")
    model.prepareClipDrag(first)
    check(model.selectedClipIDs == ["first", "second"], "dragging a selected member collapsed its group")
    model.selectAdjacentClip(1)
    check(model.selectedClipIDs == ["second"], "navigation did not use canonical track order")
    model.setClipSelection(["gone", "first"], primary: "gone")
    model.pruneClipSelection()
    check(model.selectedClipIDs == ["first"] && model.selectedTrackClipID == "first", "selection pruning kept a stale ID or primary")
    model.selectTrackGap(on: "v1", at: 120)
    check(model.selectedClipIDs.isEmpty && model.selectedTrackGap?.startFrame == 90, "gap and clips were selected together")
    model.selectTrackClip(independent)
    check(model.selectedTrackGap == nil, "clip selection kept a gap")
    let rows = ["v1": CGRect(x: 0, y: 130, width: 2000, height: 38), "a2": CGRect(x: 0, y: 230, width: 2000, height: 40)]
    check(marqueeClipIDs(in: CGRect(x: 300, y: 120, width: 450, height: 160), clips: [first, second, independent], rows: rows, pointsPerFrame: 3) == ["second", "sound"], "strip-space rectangle missed scrolled or mixed-track clips")
    check(marqueeClipIDs(in: CGRect(x: 0, y: 100, width: 900, height: 20), clips: [first, second], rows: rows, pointsPerFrame: 3).isEmpty, "rectangle selected a clip outside row bounds")

    let app = NSApplication.shared
    app.setActivationPolicy(.regular)
    app.finishLaunching()
    app.activate(ignoringOtherApps: true)
    let window = SelectionTestWindow(contentRect: NSRect(x: 20, y: 20, width: 1100, height: 230), styleMask: .borderless, backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    defer { window.orderOut(nil); window.close() }
    let host = NSHostingView(rootView: FlexibleTimelineView().environmentObject(model))
    host.frame = NSRect(x: 0, y: 0, width: 1100, height: 230)
    window.contentView = host
    window.makeKeyAndOrderFront(nil)
    func settle() { RunLoop.main.run(until: Date().addingTimeInterval(0.12)); host.layoutSubtreeIfNeeded() }
    func snapshot(_ name: String) {
        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { return }
        host.cacheDisplay(in: host.bounds, to: bitmap)
        try? bitmap.representation(using: .png, properties: [:])?.write(to: output.appendingPathComponent(name+".png"))
    }
    func differs(_ x: Double, from other: Double, y: Double) -> Bool {
        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { return false }
        host.cacheDisplay(in: host.bounds, to: bitmap)
        let k = Double(bitmap.pixelsWide)/host.bounds.width
        return bitmap.colorAt(x: Int(x*k), y: Int(y*k)) != bitmap.colorAt(x: Int(other*k), y: Int(y*k))
    }
    var pointerSequence = 0
    var receivedPointers: Set<Int> = []
    var pointerLog: [String] = []
    let pointerMonitor = NSEvent.addLocalMonitorForEvents(matching: [.leftMouseDown, .leftMouseDragged, .leftMouseUp]) { event in
        let marker = event.eventNumber
        if event.window === window { receivedPointers.insert(marker) }
        let actor = NSWorkspace.shared.frontmostApplication
        pointerLog.append("received marker=\(marker) type=\(event.type.rawValue) window=\(event.windowNumber) expected=\(window.windowNumber) location=\(event.locationInWindow) key=\(window.isKeyWindow) active=\(app.isActive) actor=\(actor?.bundleIdentifier ?? actor?.localizedName ?? "none") pid=\(actor?.processIdentifier ?? -1) modifiers=\(event.modifierFlags.rawValue)")
        return event
    }
    defer {
        if let pointerMonitor { NSEvent.removeMonitor(pointerMonitor) }
        try? pointerLog.joined(separator: "\n").write(to: output.appendingPathComponent("pointer-events.txt"), atomically: true, encoding: .utf8)
    }
    func mouse(_ type: NSEvent.EventType, x: Double, y: Double, flags: NSEvent.ModifierFlags = []) {
        defer { try? pointerLog.joined(separator: "\n").write(to: output.appendingPathComponent("pointer-events.txt"), atomically: true, encoding: .utf8) }
        pointerSequence += 1
        pointerLog.append("sent marker=\(pointerSequence) x=\(x) y=\(y) host=\(host.frame) scale=\(model.timelineZoom.pointsPerSecond)")
        window.sendTestMouse(type, x: x, y: y, flags: flags, number: pointerSequence)
        check(receivedPointers.contains(pointerSequence), "Native pointer event was not delivered: \(pointerSequence)")
        settle()
    }
    var requests: [[String: Any]] = []
    model.engine = EngineClient(requestHandler: { method, params in
        if method == "edits.apply", let params { requests.append(params) }
        throw AppError("Selection check captured the edit")
    })
    settle()
    model.timelineZoom.pointsPerSecond = 60
    settle()
    model.setClipSelection(["first", "second"], primary: "first")
    model.sidePanel = nil
    settle()
    mouse(.leftMouseDown, x: 30, y: 10)
    mouse(.leftMouseUp, x: 30, y: 10)
    let focus = "active=\(app.isActive) keyWindowMatches=\(app.keyWindow === window) key=\(window.isKeyWindow) visible=\(window.isVisible) host=\(host.frame) window=\(window.frame)"
    try? focus.write(to: output.appendingPathComponent("focus.txt"), atomically: true, encoding: .utf8)
    check(app.isActive && app.keyWindow === window && window.isKeyWindow && window.isVisible, "native input preconditions were not established")
    model.clearSelection()
    mouse(.leftMouseDown, x: 332, y: 89)
    mouse(.leftMouseUp, x: 332, y: 89)
    mouse(.leftMouseDown, x: 632, y: 89, flags: .shift)
    mouse(.leftMouseUp, x: 632, y: 89, flags: .shift)
    check(model.selectedClipIDs == ["first", "second"], "native Shift-click did not add a second video")
    mouse(.leftMouseDown, x: 332, y: 151, flags: .shift)
    mouse(.leftMouseUp, x: 332, y: 151, flags: .shift)
    check(model.selectedClipIDs == ["second"], "native Shift-click on linked audio did not toggle its group")
    model.setClipSelection(["first", "second"], primary: "first")
    model.sidePanel = nil
    settle()
    snapshot("selected")
    mouse(.leftMouseDown, x: 332, y: 89)
    mouse(.leftMouseDragged, x: 362, y: 89)
    check(model.selectedClipIDs == ["first", "second"], "native group drag collapsed selection")
    check(model.sidePanel == nil, "native drag opened the inspector before release")
    snapshot("group-ghost")
    #if DEBUG
    for x in stride(from: 365.0, through: 380, by: 3) {
        let before = (FlexibleTimelineView.benchBodyEvaluations, FlexibleTimelineView.benchVisibilityEvaluations)
        mouse(.leftMouseDragged, x: x, y: 89)
        let bodies = FlexibleTimelineView.benchBodyEvaluations-before.0, wrappers = FlexibleTimelineView.benchVisibilityEvaluations-before.1
        check(bodies == 0 && wrappers == 0, "a clip drag to \(x) updated \(bodies) timeline bodies and \(wrappers) clip wrappers")
        check(differs(x+376, from: x+384, y: 120), "the drag ghost did not follow the pointer to \(x)")
    }
    #endif
    mouse(.leftMouseDragged, x: 392, y: 89)
    mouse(.leftMouseUp, x: 392, y: 89)
    let move = requests.last?["op"] as? [String: Any]
    check(requests.count == 1 && move?["action"] as? String == "move_clips", "native group drag did not send exactly one move_clips")
    check(move?["clip_ids"] as? [String] == ["first", "second"] && move?["delta_frames"] as? Int == 30, "native group drag sent the wrong frozen group or delta")
    check(requests.last?["expected_revision"] as? Int == 0, "native group drag omitted its revision")
    check(model.sidePanel == .clip, "native drag did not reveal properties after release")
    model.errorMessage = nil
    requests = []
    model.setClipSelection(["first", "second"])
    settle()
    mouse(.leftMouseDown, x: 332, y: 89)
    mouse(.leftMouseDragged, x: 362, y: 89)
    model.cancelTimelineGesture()
    settle()
    mouse(.leftMouseDragged, x: 382, y: 89)
    mouse(.leftMouseUp, x: 392, y: 89)
    check(requests.isEmpty, "cancelled native drag committed an edit")
    #if DEBUG
    model.setClipSelection(["first"])
    settle()
    mouse(.leftMouseDown, x: 332, y: 89, flags: .command)
    var hidden: Set<String> = []
    for (x, expected) in [(352.0, ["sound", "second"] as Set), (372, ["sound", "second"]), (392, ["sound", "second"]), (412, ["sound", "second"]), (582, ["second"])] {
        let before = FlexibleTimelineView.benchVisibilityEvaluations
        mouse(.leftMouseDragged, x: x, y: 89, flags: .command)
        let wrappers = FlexibleTimelineView.benchVisibilityEvaluations-before
        check((wrappers > 0) == (hidden != expected), "a Command-drag to \(x) updated \(wrappers) clip wrappers when the hidden clips went from \(hidden.sorted()) to \(expected.sorted())")
        check(differs(500, from: 440, y: 214) != expected.contains("sound"), "a Command-drag to \(x) showed or hid the wrong clip")
        hidden = expected
    }
    snapshot("insert-ghost")
    model.cancelTimelineGesture()
    settle()
    check(differs(640, from: 750, y: 120) && differs(500, from: 440, y: 214), "a cancelled Command-drag kept clips hidden")
    mouse(.leftMouseUp, x: 582, y: 89)
    check(requests.isEmpty, "a cancelled Command-drag committed an edit")
    #endif
    requests = []
    model.clearSelection()
    model.sidePanel = .ai
    settle()
    mouse(.leftMouseDown, x: 277, y: 36)
    #if DEBUG
    for step in 1...6 {
        let x = 277+20*Double(step), before = FlexibleTimelineView.benchBodyEvaluations
        mouse(.leftMouseDragged, x: x, y: 40+5*Double(step))
        let bodies = FlexibleTimelineView.benchBodyEvaluations-before
        check(bodies == 0, "a selection box that selects nothing new ran \(bodies) timeline bodies")
        check(differs(x-4, from: x+4, y: 40), "the selection box did not follow the pointer to \(x)")
    }
    #endif
    check(!differs(296, from: 340, y: 120), "a clip outside the selection box is highlighted")
    mouse(.leftMouseDragged, x: 427, y: 172)
    check(model.sidePanel == .ai, "Rectangle opened the Clip panel before release")
    snapshot("marquee")
    check(differs(296, from: 340, y: 120), "a clip inside the selection box is not highlighted")
    mouse(.leftMouseDragged, x: 279, y: 37)
    snapshot("marquee-shrunk")
    check(!differs(278, from: 500, y: 36) && differs(296, from: 340, y: 120), "a selection box under 4 pt stayed visible or changed the highlight")
    mouse(.leftMouseDragged, x: 427, y: 172)
    mouse(.leftMouseUp, x: 427, y: 172)
    check(model.selectedClipIDs == ["first", "audio"], "native rectangle selected the wrong rows or intervals")
    check(requests.isEmpty, "native rectangle mutated history")
    check(model.sidePanel == .clip, "Rectangle completion did not reveal the Clip panel")
    for cancelled in [true, false] {
        model.setClipSelection(["second"])
        settle()
        mouse(.leftMouseDown, x: 277, y: 36, flags: .shift)
        mouse(.leftMouseDragged, x: 427, y: 172, flags: .shift)
        check(differs(296, from: 340, y: 120) && differs(596, from: 640, y: 120), "a Shift box did not highlight the old and the new clips")
        if cancelled {
            snapshot("marquee-shift")
            model.cancelTimelineGesture()
            settle()
            mouse(.leftMouseDragged, x: 437, y: 172, flags: .shift)
            check(!differs(278, from: 500, y: 36) && !differs(296, from: 340, y: 120) && differs(596, from: 640, y: 120), "a cancelled selection box left something behind")
        }
        mouse(.leftMouseUp, x: 427, y: 172, flags: .shift)
        check(model.selectedClipIDs == (cancelled ? ["second"] : ["first", "audio", "second"]), "a Shift box selected \(model.selectedClipIDs.sorted())")
    }
    model.setClipSelection(["first", "sound"])
    model.deleteSelected()
    settle()
    let deleted = requests.last?["op"] as? [String: Any]
    check(requests.count == 1 && deleted?["action"] as? String == "delete_clips" && deleted?["clip_ids"] as? [String] == ["first", "sound"], "mixed selection delete was not atomic")
    model.setClipSelection(["first", "second"])
    requests = []
    model.addDefaultClipFades()
    settle()
    let faded = requests.last?["op"] as? [String: Any]
    check(faded?["action"] as? String == "default_fades" && faded?["clip_ids"] as? [String] == ["first", "second"], "default fades did not use selected canonical videos")
    requests = []
    model.setClipSelection(["first", "second"])
    mouse(.leftMouseDown, x: 332, y: 89)
    mouse(.leftMouseDragged, x: 362, y: 32)
    snapshot("vertical-group")
    mouse(.leftMouseUp, x: 392, y: 32)
    let vertical = requests.last?["op"] as? [String: Any]
    check(requests.count == 1 && vertical?["track_targets"] as? [String: String] == ["first": "v2", "second": "v2"],
          "Vertical group move lost an explicit selected clip")
    requests = []
    model.errorMessage = nil
    model.timeline?.trackLayout?.tracks[2].locked = true
    settle()
    mouse(.leftMouseDown, x: 332, y: 89)
    mouse(.leftMouseDragged, x: 392, y: 32)
    mouse(.leftMouseUp, x: 392, y: 32)
    check(requests.isEmpty, "Locked linked audio allowed a physical group drop")
    model.timeline?.trackLayout?.tracks[2].locked = false
    settle()
    let owner = model.engine
    for replacement in ["engine", "project", "tool"] {
        requests = []
        model.setClipSelection(["first", "second"])
        mouse(.leftMouseDown, x: 332, y: 89)
        mouse(.leftMouseDragged, x: 362, y: 89)
        switch replacement {
        case "engine": model.engine = EngineClient(requestHandler: { _, _ in throw AppError("Replacement engine") })
        case "project": model.adopt(ProjectBundle(dir: output.appendingPathComponent("replacement.thegraycut")),
                                   ProjectMeta(name: "Replacement", inputs: [], script: nil, lastRun: nil))
        default: model.chooseTimelineTool(.razor)
        }
        settle()
        mouse(.leftMouseDragged, x: 382, y: 89)
        mouse(.leftMouseUp, x: 392, y: 89)
        check(requests.isEmpty, "Held drag committed after "+replacement+" replacement")
        model.engine = owner
        model.chooseTimelineTool(.selection)
        model.errorMessage = nil
        settle()
    }
    model.timeline?.trackLayout?.tracks = (1...8).map {
        TimelineTrack(id: "v\($0)", kind: "video", name: "Video \($0)", muted: false, gainDb: 0)
    } + tracks.filter { $0.kind == "audio" }
    let scrolled = clip("scrolled", "v4", 300, 60)
    model.timeline?.trackLayout?.clips = [scrolled, clip("distant", "v2", 900, 60)]
    model.clearSelection()
    model.sidePanel = .ai
    settle()
    model.timelineZoom.pointsPerSecond = 60
    settle()
    var scrolls: [NSScrollView] = []
    func visit(_ view: NSView) {
        if let scroll = view as? NSScrollView { scrolls.append(scroll) }
        view.subviews.forEach(visit)
    }
    visit(host)
    let horizontal = scrolls.first { ($0.documentView?.frame.width ?? 0) > $0.contentSize.width+300 }
    let verticalScroll = scrolls.first { ($0.documentView?.frame.height ?? 0) > $0.contentSize.height+100 }
    if let horizontal, let verticalScroll {
        horizontal.contentView.scroll(to: NSPoint(x: 480, y: horizontal.contentView.bounds.minY))
        horizontal.reflectScrolledClipView(horizontal.contentView)
        verticalScroll.contentView.scroll(to: NSPoint(x: verticalScroll.contentView.bounds.minX, y: 120))
        verticalScroll.reflectScrolledClipView(verticalScroll.contentView)
        settle()
        let geometry = "horizontal=\(horizontal.contentView.bounds) vertical=\(verticalScroll.contentView.bounds)"
        try? geometry.write(to: output.appendingPathComponent("scroll.txt"), atomically: true, encoding: .utf8)
        check(horizontal.contentView.bounds.minX == 480 && verticalScroll.contentView.bounds.minY == 120,
              "Timeline did not actually scroll in both axes")
        snapshot("scrolled-before-marquee")
        mouse(.leftMouseDown, x: 337, y: 110)
        mouse(.leftMouseDragged, x: 482, y: 164)
        check(model.sidePanel == .ai, "Scrolled rectangle revealed the inspector during the drag")
        snapshot("scrolled-marquee")
        mouse(.leftMouseUp, x: 482, y: 164)
        check(model.selectedClipIDs == [scrolled.id], "Rectangle after real horizontal and vertical scrolling selected the wrong clips")
        check(model.sidePanel == .clip && requests.isEmpty, "Scrolled rectangle did not reveal Clip without editing")
    } else { failures.append("Timeline did not expose both actual scroll views") }
    for failure in failures { print("FAIL: "+failure) }
    let result = failures.isEmpty ? "Selection state, strip-space marquee geometry, native group drag/cancel, rectangle drag, delete and fades passed.\n" : failures.joined(separator: "\n")+"\n"
    try? result.write(to: output.appendingPathComponent("result.txt"), atomically: true, encoding: .utf8)
    print(result)
    return failures.isEmpty
}

private final class SelectionTestWindow: NSWindow {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { true }
}
