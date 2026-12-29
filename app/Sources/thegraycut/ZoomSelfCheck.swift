#if DEBUG
import AppKit
import SwiftUI

private final class ZoomTestWindow: NSWindow {
    override var isKeyWindow: Bool { true }
}

private final class ZoomTestEvent: NSEvent {
    var kind = NSEvent.EventType.scrollWheel, over: NSWindow?, point = NSPoint.zero, step = NSEvent.Phase.changed, spread = 0.0, move = CGVector.zero, flags = NSEvent.ModifierFlags()
    override var type: NSEvent.EventType { kind }
    override var window: NSWindow? { over }
    override var locationInWindow: NSPoint { point }
    override var modifierFlags: NSEvent.ModifierFlags { flags }
    override var phase: NSEvent.Phase { step }
    override var magnification: CGFloat { spread }
    override var scrollingDeltaX: CGFloat { move.dx }
    override var scrollingDeltaY: CGFloat { move.dy }
}

private struct ZoomPicture {
    static let scale = 2
    let context: CGContext

    @MainActor init(_ host: NSView) {
        context = CGContext(data: nil, width: Int(host.bounds.width)*Self.scale, height: Int(host.bounds.height)*Self.scale, bitsPerComponent: 8, bytesPerRow: 0,
                            space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
        context.translateBy(x: 0, y: Double(context.height))
        context.scaleBy(x: Double(Self.scale), y: -Double(Self.scale))
        host.layer!.render(in: context)
    }

    func color(_ x: Double, _ y: Double) -> [UInt8] {
        let bytes = context.data!.assumingMemoryBound(to: UInt8.self)+Int(y*Double(Self.scale))*context.bytesPerRow+Int(x*Double(Self.scale))*4
        return (0..<4).map { bytes[$0] }
    }

    func save(_ url: URL) { try? NSBitmapImageRep(cgImage: context.makeImage()!).representation(using: .png, properties: [:])?.write(to: url) }
}

@MainActor
func runZoomSelfCheck(evidence: String) -> Bool {
    typealias Catcher = ScrollZoomCatcher.Coordinator
    let output = URL(fileURLWithPath: evidence), restDelay = Catcher.restDelay
    try? FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
    defer { Catcher.restDelay = restDelay }
    var failures: [String] = []
    func check(_ ok: Bool, _ message: String) { if !ok { failures.append(message); print("FAIL  \(message)") } }

    let rate = 30, headers = 232.0, marks = [0, 80, 100, 160]
    func clip(_ index: Int, _ track: String, start: Double, length: Double) -> TrackClip {
        let from = Rational(num: Int(start*Double(rate)), den: rate), to = Rational(num: Int((start+length)*Double(rate)), den: rate)
        return TrackClip(id: "\(track)-\(index)", originId: "s\(index)", originKind: track == "v2" ? "placed" : "segment", kind: track.hasPrefix("v") ? "video" : "audio",
                         trackId: track, assetId: "take", startFrame: from.num, durationFrames: to.num-from.num, sourceIn: from, sourceOut: to, speed: 1,
                         visible: true, opacity: 1, policy: "speech", talkingHead: track == "v1", linkId: track == "v2" ? nil : "L\(index)", suppressed: false)
    }
    let clips = (0..<60).flatMap { [clip($0, "v1", start: Double($0)*4, length: 3.5), clip($0, "a1", start: Double($0)*4, length: 3.5)] }
        + (0..<34).map { clip($0, "v2", start: Double($0)*7+1, length: 5) }
    var timeline = Timeline(timebase: rate, segments: [], assets: ["take": AssetInfo(id: "take", path: "/nonexistent/take.mp4", filename: "take.mp4", width: 1920, height: 1080,
                                                                                    fps: Rational(num: rate, den: 1), isVfr: false, hasAudio: true)],
                            sequenceFormat: SequenceFormat(width: 1920, height: 1080, fps: rate))
    timeline.trackLayout = TrackLayout(version: 1, tracks: [("v1", "video"), ("v2", "video"), ("a1", "audio")].map { TimelineTrack(id: $0.0, kind: $0.1, name: $0.0.uppercased(), muted: false, gainDb: 0) },
                                       clips: clips)
    let model = AppModel()
    model.brollSections = marks.enumerated().map { ScriptSection(id: "part\($0)", title: "Part \($0)", headingIndex: $0, spanIds: [], spokenRanges: [SpokenRange(startFrame: $1*rate, endFrame: $1*rate+30)], slots: []) }
    model.waveforms["take"] = Waveform(rate: 20, peaks: (0..<4800).map { 0.25+0.7*abs(sin(Double($0)*0.37)) }, regions: [])
    model.phase = .review
    model.timeline = timeline

    let size = NSSize(width: 1500, height: 190)
    let window = ZoomTestWindow(contentRect: NSRect(origin: NSPoint(x: -6000, y: -6000), size: size), styleMask: .borderless, backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    window.appearance = NSAppearance(named: .aqua)
    defer { window.orderOut(nil) }
    func pump(_ time: Double = 0.005) { RunLoop.main.run(until: Date().addingTimeInterval(time)) }
    func settle() {
        var quiet = 0
        while quiet < 4 {
            let before = FlexibleTimelineView.benchBodyEvaluations
            pump()
            window.contentView?.layoutSubtreeIfNeeded()
            quiet = before == FlexibleTimelineView.benchBodyEvaluations ? quiet+1 : 0
        }
    }
    func scrollViews(_ view: NSView) -> [NSScrollView] { ((view as? NSScrollView).map { [$0] } ?? []) + view.subviews.flatMap(scrollViews) }
    func isCatcher(_ view: NSView) -> Bool { view is ScrollZoomCatcher.PassthroughView || view.subviews.contains(where: isCatcher) }
    let screen = AnyView(FlexibleTimelineView().environmentObject(model).environment(\.colorScheme, .light))
    let host = NSHostingView(rootView: screen), zoom = model.timelineZoom
    host.frame = NSRect(origin: .zero, size: size)
    window.contentView = host
    window.orderFront(nil)
    settle()
    guard let strip = scrollViews(host).last(where: isCatcher), let anchor = zoom.anchor, let document = strip.documentView, let layer = document.layer else { print("FAIL  no timeline strip"); return false }
    var lane: Double { strip.contentView.bounds.width }
    func scroll(to x: Double) {
        strip.contentView.scroll(to: NSPoint(x: x, y: 0))
        strip.reflectScrolledClipView(strip.contentView)
    }
    func place(_ level: Double, _ left: Double) {
        anchor.applyWaiting()
        zoom.pointsPerSecond = level
        settle()
        scroll(to: min(left, document.frame.width-lane))
        settle()
        while NSEvent.pressedMouseButtons & 1 != 0 { pump() }
    }
    func left() -> Double { strip.contentView.bounds.minX }
    func playheadX() -> Double { model.playheadS*zoom.pointsPerSecond-left() }
    func live(_ name: String) {
        check(anchor.zoomWaiting && !CATransform3DIsIdentity(layer.sublayerTransform), "\(name): the zoom did not stretch the strip")
    }
    func committed(_ name: String) {
        let width = zoom.stripWidth(totalSeconds: model.timeline!.totalSeconds, at: zoom.pointsPerSecond)
        check(!anchor.zoomWaiting && CATransform3DIsIdentity(layer.sublayerTransform), "\(name): the stretch is still live")
        check(abs(document.frame.width-width) <= 1, "\(name): the strip is \(document.frame.width) pt wide, not \(width)")
    }

    func deep(_ root: CALayer, without pruned: CALayer? = nil) -> [CALayer] { root === pruned ? [] : [root]+(root.sublayers ?? []).flatMap { deep($0, without: pruned) } }
    func pick(_ x: Double, _ widths: ClosedRange<Double>, _ rows: ClosedRange<Double>) -> CALayer? {
        deep(layer).dropFirst().filter { layer in
            let r = layer.convert(layer.bounds, to: document.layer!)
            return widths.contains(r.width) && rows.contains(r.midY)
        }.min { abs($0.convert($0.bounds, to: document.layer!).minX-x) < abs($1.convert($1.bounds, to: document.layer!).minX-x) }
    }
    func shownX(_ layer: CALayer) -> Double { layer.convert(layer.bounds, to: strip.layer!).minX }
    func headerRects() -> [CGRect] { deep(host.layer!, without: layer).map { $0.convert($0.bounds, to: host.layer!) }.filter { $0.maxX <= headers } }
    typealias Item = (name: String, time: Double, inset: Double, layer: () -> CALayer?)
    func items(_ first: Double, _ last: Double) -> [Item] {
        func seen(_ clip: TrackClip) -> Bool { Double(clip.startFrame)/Double(rate) > first && Double(clip.startFrame+clip.durationFrames)/Double(rate) < last }
        let rows = ["v2": 26.0...78, "v1": 78.0...134, "a1": 139.0...179]
        let shown = clips.filter(seen).map { clip -> Item in
            let start = Double(clip.startFrame)/Double(rate)
            return (clip.id, start, 1, { let w = Double(clip.durationFrames)/Double(rate)*zoom.pointsPerSecond-2; return pick(start*zoom.pointsPerSecond+1, (w-1)...(w+1), rows[clip.trackId]!) })
        }
        let labels = stride(from: max(10, (first/10).rounded(.up)*10), to: last-2, by: 10).map { time -> Item in
            ("label \(Int(time)) s", time, 3, { pick(time*zoom.pointsPerSecond+3, 15...40, 12...26) })
        }
        return shown+labels+[("playhead", model.playheadS, -1, { pick(model.playheadS*zoom.pointsPerSecond-1, 1.5...2.5, 26...179) })]
    }
    func looks(_ name: String, _ level: Double, _ left: Double) {
        let picture = ZoomPicture(host)
        picture.save(output.appendingPathComponent("\(name).png"))
        var wrong: [String: [Double]] = [:]
        for (track, y) in [("v2", 72.0), ("v1", 128), ("a1", 172)] {
            let spans = clips.filter { $0.trackId == track }.map { (Double($0.startFrame)/Double(rate)*level-left, Double($0.startFrame+$0.durationFrames)/Double(rate)*level-left) }.filter { $0.1 > -3 && $0.0 < lane+3 }
            let gap = track == "v1" ? [0xf6, 0xf6, 0xf7] : [0xf0, 0xf0, 0xf2]
            let lines = marks.dropFirst().map { Double($0)*level-left }+[model.playheadS*level-left]
            for x in stride(from: 0.25, to: lane, by: 0.5) where !lines.contains(where: { abs($0-x) < 3 }) && !spans.contains(where: { abs($0.0-x) < 3 || abs($0.1-x) < 3 }) {
                let color = picture.color(headers+x, y), empty = zip(color, gap).allSatisfy { abs(Int($0)-$1) <= 2 }
                if color[3] < 255 || empty == spans.contains(where: { $0.0 < x && x < $0.1 }) { wrong[track, default: []].append(x) }
            }
        }
        check(wrong.isEmpty, "\(name): the picture is wrong at \(wrong.mapValues { "\($0.count) columns from \($0.first!) to \($0.last!)" })")
    }

    Catcher.restDelay = 600
    let scenarios: [(name: String, level: Double, left: Double, playhead: Double, events: [(Double, Double)])] = [
        ("in", 25, 2000, 97, (0..<8).map { _ in (1.04, 400) }),
        ("out", 25, 2000, 110, (0..<10).map { _ in (0.965, 900) }),
        ("moving", 40, 3000, 90, (0..<12).map { (1.03, 300+Double($0)*40) }),
        ("moving-out", 40, 3000, 90, (0..<12).map { (0.97, 900-Double($0)*40) }),
        ("left-end", 25, 0, 6, (0..<8).map { _ in (0.96, 700) }),
        ("right-end", 25, .infinity, 215, (0..<8).map { _ in (1.04, 300) }),
    ]
    for (name, level, origin, playhead, events) in scenarios {
        model.playheadS = playhead
        place(level, origin)
        looks("\(name)-1-before", zoom.pointsPerSecond, left())
        let bodies = FlexibleTimelineView.benchBodyEvaluations, still = headerRects()
        let end = events.reduce(level) { $0*$1.0 }, first = left()/level, last = first+lane/max(end, level)
        let things = items(first, last).map { ($0, $0.layer()) }
        var held = 0.0
        for (factor, offset) in events {
            let time = (anchor.shown.left+offset)/anchor.shown.level
            anchor.queueZoom(by: factor, at: offset)
            held = max(held, abs(time*anchor.shown.level-anchor.shown.left-offset))
        }
        live(name)
        let shown = anchor.shown, factor = shown.level/level
        let mid = things.map { item, layer in layer.map { shownX($0)-item.inset*factor } }
        looks("\(name)-2-stretched", shown.level, shown.left)
        check(FlexibleTimelineView.benchBodyEvaluations == bodies, "\(name): the stretch ran \(FlexibleTimelineView.benchBodyEvaluations-bodies) timeline bodies")
        check(headerRects() == still && still.count > 10, "\(name): the track headers moved in the stretch")
        anchor.applyWaiting()
        committed("\(name) without a run loop turn")
        check(abs(left()-shown.left) <= 1 && zoom.pointsPerSecond == shown.level, "\(name): the commit landed at scale \(zoom.pointsPerSecond) and scroll \(left()), not \(shown)")
        looks("\(name)-3-committed", shown.level, shown.left)
        check(headerRects() == still, "\(name): the track headers moved in the commit")
        var worst = (mid: 0.0, after: 0.0, jump: 0.0), lost: [String] = []
        for ((item, _), before) in zip(things, mid) {
            guard let before, let now = item.layer().map({ shownX($0)-item.inset }) else { lost.append(item.name); continue }
            let due = item.time*shown.level-shown.left
            worst = (max(worst.mid, abs(before-due)), max(worst.after, abs(now-due)), max(worst.jump, abs(now-before)))
        }
        print("\(name): scale \(level) → \(shown.level), scroll \(shown.left), \(things.count) things, worst offset \(worst), pointer \(held)")
        check(lost.isEmpty && things.count > 8, "\(name): lost \(lost) of \(things.count) things")
        check(worst.mid <= 1 && worst.after <= 1 && worst.jump <= 1, "\(name): something jumped: \(worst)")
        check(held <= (name.hasSuffix("end") ? .infinity : 1), "\(name): the time under the pointer moved by \(held) pt")
        settle()
        check(abs(left()-shown.left) <= 1, "\(name): the strip scrolled after the commit")
        committed("\(name) settled")
        looks("\(name)-4-settled", shown.level, shown.left)
    }

    let limits: [(name: String, level: Double, left: Double, events: [(Double, Double)])] = [
        ("far in", 25, 2000, [(1.3, 300), (1.3, 300)]),
        ("far out", 25, 2000, [(0.8, 300), (0.8, 300)]),
        ("empty tail", 25, .infinity, [(0.9, 1200), (0.9, 1200)]),
        ("wandering pointer", 25, 2000, [(1.4, lane), (1/1.4, 0), (1.4, lane), (1/1.4, 0)]),
    ]
    for (name, level, origin, events) in limits {
        place(level, origin)
        for (step, (factor, offset)) in events.enumerated() {
            anchor.queueZoom(by: factor, at: offset)
            let drawn = layer.sublayerTransform, from = (left()-drawn.m41)/drawn.m11, to = from+lane/drawn.m11
            check(from >= left()-lane/2 && to <= min(left()+lane*1.5, document.frame.width)+0.5, "\(name): the stretch shows \(from)...\(to) of a view at \(left())")
            if !CATransform3DIsIdentity(drawn), abs(left()-drawn.m41-anchor.shown.left) < 0.01 { looks("\(name)-\(step)", anchor.shown.level, anchor.shown.left) }
        }
        let shown = anchor.shown
        settle()
        committed(name)
        check(zoom.pointsPerSecond == shown.level && abs(left()-shown.left) <= 1, "\(name): the commit landed at \(zoom.pointsPerSecond) and \(left()), not \(shown)")
        looks("\(name)-committed", shown.level, shown.left)
    }

    let mixed = [1.05, 1.08, 0.97, 1.1, 0.9, 1.04, 0.93, 1.07, 0.98, 1.12]
    let paths: [(String, Double, Double, [(Double, Double)])] = [
        ("left end", 25, 0, (0..<6).map { _ in (0.95, 900) }+(0..<6).map { _ in (1.05, 50) }),
        ("right end", 25, .infinity, (0..<12).map { ($0 < 6 ? 0.95 : 1.05, 100) }),
        ("upper limit", 100, 3000, (0..<14).map { _ in (1.05, 600) }+[(0.9, 200)]),
        ("down to Fit", 25, 2000, (0..<60).map { _ in (0.95, 600) }),
        ("middle", 25, 2000, mixed.enumerated().map { ($1, 100+Double($0)*100) }),
    ]
    for (name, level, origin, events) in paths {
        func end(_ zoomed: (Double, Double) -> Void) -> (scale: Double, left: Double) {
            place(level, origin)
            for (factor, offset) in events { zoomed(factor, offset) }
            anchor.applyWaiting()
            settle()
            committed(name)
            return (zoom.pointsPerSecond, left())
        }
        let single = end { anchor.applyZoom(by: $0, at: $1); host.layoutSubtreeIfNeeded() }, joined = end { anchor.queueZoom(by: $0, at: $1) }
        print("\(name): one by one \(single), together \(joined)")
        check(single.scale == joined.scale && abs(single.left-joined.left) <= 1, "\(name): together the events ended at \(joined), one by one at \(single)")
        if name == "down to Fit" { check(joined.scale == zoom.range.lowerBound && joined.left == 0, "Fit ended at \(joined), not at \(zoom.range.lowerBound)") }
    }

    func mouse(_ type: NSEvent.EventType, _ x: Double, _ y: Double) -> NSEvent {
        NSEvent.mouseEvent(with: type, location: NSPoint(x: headers+x, y: host.bounds.height-y), modifierFlags: [], timestamp: ProcessInfo.processInfo.systemUptime,
                           windowNumber: window.windowNumber, context: nil, eventNumber: 0, clickCount: 1, pressure: type == .leftMouseUp ? 0 : 1)!
    }
    func trackpad(_ kind: NSEvent.EventType, at x: Double = 300, spread: Double = 0, move: Double = 0, step: NSEvent.Phase = .changed) -> ZoomTestEvent {
        let event = ZoomTestEvent()
        (event.kind, event.over, event.point, event.spread, event.move, event.step) = (kind, window, NSPoint(x: headers+x, y: host.bounds.height-100), spread, CGVector(dx: move, dy: 0), step)
        return event
    }
    func command(_ text: String) -> NSEvent {
        NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .command, timestamp: 0, windowNumber: window.windowNumber, context: nil, characters: text,
                         charactersIgnoringModifiers: text, isARepeat: false, keyCode: 0)!
    }
    func start(_ name: String, by factor: Double = 1.3, at offset: Double = 300) {
        model.playheadS = 100
        place(25, 2000)
        check(anchor.handle(trackpad(.magnify, at: offset, spread: factor-1)) == nil, "\(name): the pinch was not taken")
        live(name)
    }
    let keys = ShortcutKeys.Coordinator(model: model), slider = zoom.sliderBinding(model.transport)

    start("mouse down")
    let clicked = clips.first { $0.trackId == "v1" && Double($0.startFrame+$0.durationFrames)/Double(rate) > (anchor.shown.left+900)/anchor.shown.level }!
    let press = mouse(.leftMouseDown, 900, 110)
    check(anchor.handle(press) === press, "mouse down: the click was swallowed")
    committed("mouse down")
    window.sendEvent(press)
    window.sendEvent(mouse(.leftMouseUp, 900, 110))
    settle()
    check(model.selectedTrackClipID == clicked.id, "mouse down: the click selected \(model.selectedTrackClipID ?? "nothing"), not \(clicked.id) under the pointer")
    model.clearSelection()

    start("scroll")
    let resting = trackpad(.scrollWheel)
    check(anchor.handle(resting) === resting, "scroll: the resting fingers were swallowed")
    live("a scroll that does not move")
    let panning = trackpad(.scrollWheel, move: 3)
    check(anchor.handle(panning) === panning, "scroll: the pan was swallowed")
    committed("scroll")

    start("pinch end")
    check(anchor.handle(trackpad(.magnify, step: .ended)) == nil, "pinch end: the event was not taken")
    committed("pinch end")

    place(25, 2000)
    let wheel = trackpad(.scrollWheel)
    (wheel.flags, wheel.move) = (.option, CGVector(dx: 0, dy: 20))
    check(anchor.handle(wheel) == nil, "Option + scroll was not taken")
    live("Option + scroll")
    check(abs(anchor.shown.level-25*exp(0.2)) < 1e-9 && abs(anchor.shown.left-(2300*exp(0.2)-300)) < 1e-6, "Option + scroll shows \(anchor.shown)")

    let direct: [(String, () -> Double, () -> Void)] = [
        ("slider", { 60 }, { slider.wrappedValue = log(60) }),
        ("Cmd-=", { 25*1.3*1.25 }, { check(keys.handle(command("="), in: window) == nil, "Cmd-= was not handled") }),
        ("Cmd-0", { zoom.range.lowerBound }, { check(keys.handle(command("0"), in: window) == nil, "Cmd-0 was not handled") }),
        ("show", { lane/10 }, { zoom.show(startS: 100, endS: 110, totalSeconds: timeline.totalSeconds) }),
        ("model edit", { 25*1.3 }, { model.timeline?.trackLayout?.clips[0].durationFrames -= 15 }),
        ("selection", { 25*1.3 }, { model.selectTrackClip(clips[60]) }),
        ("new length", { 25*1.3 }, { model.timeline?.trackLayout?.clips.append(clip(90, "v1", start: 245, length: 15)) }),
        ("resize", { 25*1.3 }, { window.setContentSize(NSSize(width: 1300, height: size.height)) }),
    ]
    for (name, level, action) in direct {
        start(name)
        action()
        settle()
        committed(name)
        check(abs(zoom.pointsPerSecond-level()) < 1e-6, "\(name): the zoom ended at \(zoom.pointsPerSecond), not \(level())")
        if name == "show" { check(abs(left()-(105*level()-lane/2)) <= 1, "show: the stretch is not centred: \(left())") }
        model.clearSelection()
        model.timeline = timeline
        window.setContentSize(size)
        settle()
    }

    start("playback off the shown view")
    model.isPlaying = true
    model.playheadS = 125
    settle()
    committed("playback off the shown view")
    check(abs(playheadX()-lane*0.1) <= 1, "playback off the shown view: the playhead is at \(playheadX())")
    model.isPlaying = false
    start("playback on the shown view", by: 0.75, at: 600)
    model.isPlaying = true
    model.playheadS = 135
    settle()
    live("playback on the shown view")
    check(left() == 2000, "playback on the shown view: the strip scrolled to \(left())")
    model.isPlaying = false
    for (name, back) in [("seek", 1.0), ("seek at the old scale", 1/1.25)] {
        start(name, by: 1.25)
        if back != 1 { anchor.queueZoom(by: back, at: 900) }
        live(name)
        model.seek(toSeconds: 200)
        settle()
        committed(name)
        check(abs(playheadX()-lane/2) <= 1, "\(name): the playhead is at \(playheadX())")
    }

    Catcher.restDelay = restDelay
    start("waiting")
    pump(restDelay+0.1)
    settle()
    committed("waiting")
    check(zoom.pointsPerSecond == 25*1.3, "waiting: the zoom ended at \(zoom.pointsPerSecond)")

    model.playheadS = 6
    func ends(_ zoomed: (Double) -> Void) -> [Double] {
        place(100, 400)
        zoomed(1.2)
        zoomed(1.25)
        zoom.zoom(by: 0.5, playheadS: model.playheadS)
        let level = zoom.pointsPerSecond
        settle()
        return [level, zoom.pointsPerSecond, left()]
    }
    let oneByOne = ends { anchor.applyZoom(by: $0, at: 100) }, joined = ends { anchor.queueZoom(by: $0, at: 100) }
    print("a key after two events: one by one \(oneByOne), joined \(joined)")
    check(oneByOne[0] == 70 && oneByOne[1] == 70 && oneByOne[2] > 0 && zip(oneByOne, joined).allSatisfy { abs($0-$1) <= 1 }, "a keyboard zoom did not apply the waiting trackpad zooms first")
    place(25, 2000)
    anchor.applyZoom(by: 1.2, at: 300)
    anchor.queueZoom(by: 1.1, at: 300)
    check(anchor.zoomWaiting && CATransform3DIsIdentity(layer.sublayerTransform), "an event stretched a strip that waits for its new layout")
    settle()
    committed("an event right after a key")
    check(abs(left()-(2300*1.32-300)) <= 1, "an event right after a key: the strip is at \(left())")

    for (name, playheadS) in [("playhead", 28.0), ("center", 0)] {
        model.playheadS = playheadS
        place(25, 400)
        let held = playheadS > 0 ? playheadS*25 : strip.contentView.bounds.midX, before = held-left()
        slider.wrappedValue = log(50)
        settle()
        print("slider \(name): scale \(zoom.pointsPerSecond), viewport x \(before) → \(held*2-left())")
        check(abs(zoom.pointsPerSecond-50) < 1e-6 && abs(before-held*2+left()) <= 1, "the zoom slider moved the \(name)")
    }
    let span = zoom.sliderRange, eighth = (span.upperBound-span.lowerBound)/8
    let scales = (0...4).map { slider.wrappedValue = span.lowerBound+Double($0+2)*eighth; return zoom.pointsPerSecond }
    let growth = zip(scales.dropFirst(), scales).map(/)
    slider.wrappedValue = span.lowerBound
    let low = zoom.pointsPerSecond
    slider.wrappedValue = span.upperBound
    let high = zoom.pointsPerSecond
    check(growth.allSatisfy { abs($0-pow(zoom.range.upperBound/zoom.range.lowerBound, 1.0/8)) < 1e-6 }, "equal slider steps did not multiply the scale equally: \(growth)")
    check(low == zoom.range.lowerBound && high == zoom.range.upperBound, "the slider ends missed the zoom range: \(low)...\(high)")

    let lone = Catcher(), limit = Catcher.joinLimit
    var applied: [Double] = []
    lone.onZoom = { applied.append($0) }
    for _ in 0..<limit*2+8 { lone.queueZoom(by: 1.01, at: 0) }
    check(applied.count == 2 && applied.allSatisfy { abs($0-pow(1.01, Double(limit))) < 1e-9 }, "a fast stream of zoom events waited for its end: \(applied)")
    lone.remove()
    pump(0.05)
    check(applied.count == 2, "a removed zoom catcher still applied a waiting zoom")

    start("view goes away")
    host.rootView = AnyView(EmptyView())
    settle()
    pump(restDelay+0.1)
    check(zoom.anchor == nil && left() == 2000, "view goes away: the removed strip scrolled to \(left())")
    check(zoom.pointsPerSecond == 25*1.3, "view goes away: the zoom ended at \(zoom.pointsPerSecond)")
    host.rootView = screen
    settle()
    check(zoom.anchor != nil && zoom.pointsPerSecond == 25*1.3, "view comes back: the zoom ended at \(zoom.pointsPerSecond)")

    if failures.isEmpty { print("PASS  trackpad zoom stretches the strip, lands once without a jump, and every other action sees the real zoom") }
    return failures.isEmpty
}
#endif
