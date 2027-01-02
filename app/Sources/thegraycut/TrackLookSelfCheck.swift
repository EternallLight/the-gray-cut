import AppKit
import SwiftUI

@MainActor
func runTrackLookSelfCheck(evidence: String) -> Bool {
    let output = URL(fileURLWithPath: evidence)
    try? FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
    let rate = 30
    let spans: [(String, Int, Int, String?)] = [("s1", 0, 20, "L1"), ("s2", 20, 45, "L2"), ("s3", 45, 60, nil), ("s4", 60, 120, "L4")]
    let segments = spans.map { id, start, end, _ in
        Segment(segId: id, spanId: nil, kind: "speech", assetId: "take",
                sourceIn: Rational(num: start*rate, den: rate), sourceOut: Rational(num: end*rate, den: rate),
                timelineStart: Rational(num: start*rate, den: rate), duration: Rational(num: (end-start)*rate, den: rate),
                confidence: 1, markers: [], reasons: [], boundarySource: "", alternates: [])
    }
    func clip(_ id: String, kind: String, start: Int, end: Int, link: String?) -> TrackClip {
        TrackClip(id: "\(kind)-\(id)", originId: id, originKind: "segment", kind: kind, trackId: kind == "video" ? "v1" : "a1", assetId: "take",
                  startFrame: start*rate, durationFrames: (end-start)*rate, sourceIn: Rational(num: start*rate, den: rate),
                  sourceOut: Rational(num: end*rate, den: rate), speed: 1, visible: true, opacity: 1, policy: "speech",
                  talkingHead: kind == "video", linkId: link, suppressed: false)
    }
    var timeline = Timeline(timebase: rate, segments: segments,
                            assets: ["take": AssetInfo(id: "take", path: "/tmp/1.mp4", filename: "1.mp4", width: 1920, height: 1080,
                                                       fps: Rational(num: 60000, den: 1001), isVfr: false, hasAudio: true),
                                     "sound": AssetInfo(id: "sound", path: "/fixture/voice.wav", filename: "voice.wav", width: 0, height: 0,
                                                        fps: Rational(num: rate, den: 1), isVfr: false, hasAudio: true)],
                            sequenceFormat: SequenceFormat(width: 1920, height: 1080, fps: rate))
    timeline.trackLayout = TrackLayout(version: 1,
                                       tracks: [TimelineTrack(id: "v1", kind: "video", name: "V1", muted: false, gainDb: 0),
                                                TimelineTrack(id: "a1", kind: "audio", name: "A1", muted: false, gainDb: 0)],
                                       clips: spans.flatMap { id, start, end, link in
                                           [clip(id, kind: "video", start: start, end: end, link: link), clip(id, kind: "audio", start: start, end: end, link: link)]
                                       })
    let model = AppModel()
    model.timeline = timeline
    model.waveforms["take"] = Waveform(rate: 20, peaks: (0..<2400).map { 0.25+0.7*abs(sin(Double($0)*0.37)) }, regions: [])
    model.phase = .review

    let size = NSSize(width: 1500, height: 150)
    let window = TrackLookTestWindow(contentRect: NSRect(origin: NSPoint(x: -6000, y: -6000), size: size), styleMask: .borderless, backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    defer { window.orderOut(nil) }
    var failures: [String] = []
    func check(_ ok: Bool, _ message: String) { if !ok { failures.append(message) } }

    let near = snapTrackFrame(98, offsets: [0, 30], candidates: [100], tolerance: 6)
    let far = snapTrackFrame(90, offsets: [0, 30], candidates: [100], tolerance: 6)
    let trailing = snapTrackFrame(98, offsets: [0, 30], candidates: [100, 129], tolerance: 6)
    let playhead = snapTrackFrame(98, offsets: [0, 30], candidates: [100, 99], tolerance: 6)
    let zero = snapTrackFrame(-2, offsets: [0], candidates: [0], tolerance: 6)
    check(near.frame == 100 && near.candidate == 100, "start edge did not snap two frames to another clip's end")
    check(far.frame == 90 && far.candidate == nil, "start edge snapped ten frames away")
    check(trailing.frame == 99 && trailing.candidate == 129, "closer trailing edge did not win")
    check(playhead.frame == 99 && playhead.candidate == 99, "closer playhead did not win over a clip edge")
    check(zero.frame == 0 && zero.candidate == 0, "start edge did not snap to frame zero")

    func scrollViews(_ view: NSView) -> [NSScrollView] { ((view as? NSScrollView).map { [$0] } ?? []) + view.subviews.flatMap(scrollViews) }
    func buttons(_ view: NSView) -> [NSButton] { ((view as? NSButton).map { [$0] } ?? []) + view.subviews.flatMap(buttons) }
    func catcher(_ view: NSView) -> ScrollZoomCatcher.PassthroughView? {
        view as? ScrollZoomCatcher.PassthroughView ?? view.subviews.lazy.compactMap(catcher).first
    }
    func snapshot(_ host: NSView, _ name: String) -> NSBitmapImageRep? {
        RunLoop.main.run(until: Date().addingTimeInterval(0.3))
        host.layoutSubtreeIfNeeded()
        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { return nil }
        host.cacheDisplay(in: host.bounds, to: bitmap)
        try? bitmap.representation(using: .png, properties: [:])?.write(to: output.appendingPathComponent("\(name).png"))
        return bitmap
    }
    func color(_ bitmap: NSBitmapImageRep, _ x: Double, _ y: Double) -> NSColor? {
        let k = Double(bitmap.pixelsWide)/size.width
        return bitmap.colorAt(x: Int(x*k), y: Int(y*k))?.usingColorSpace(.deviceRGB)
    }
    func inkStart(_ bitmap: NSBitmapImageRep, from x: Double, y: Double) -> Double? {
        stride(from: x, to: x+160, by: 0.5).first { x in
            guard let c = color(bitmap, x, y) else { return false }
            return c.redComponent < 0.35 && c.greenComponent < 0.45 && c.blueComponent < 0.35
        }
    }
    func isAccent(_ c: NSColor?) -> Bool { c.map { $0.redComponent > 0.75 && (0.45...0.72).contains($0.greenComponent) && $0.blueComponent < 0.35 } ?? false }
    func mouse(_ type: NSEvent.EventType, x: Double, y: Double) {
        let event = NSEvent.mouseEvent(with: type, location: NSPoint(x: x, y: window.contentView!.bounds.height-y), modifierFlags: [],
                                      timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: window.windowNumber,
                                      context: nil, eventNumber: 0, clickCount: 1, pressure: type == .leftMouseUp ? 0 : 1)!
        window.sendEvent(event)
        RunLoop.main.run(until: Date().addingTimeInterval(0.1))
    }

    do {
        defer { model.timeline = timeline; model.clearSelection(); model.engine = nil; model.errorMessage = nil }
        for index in model.timeline!.trackLayout!.clips.indices where model.timeline!.trackLayout!.clips[index].originId == "s1" {
            model.timeline!.trackLayout!.clips[index].durationFrames = 15*rate
            model.timeline!.trackLayout!.clips[index].sourceOut = Rational(num: 15*rate, den: rate)
        }
        let host = NSHostingView(rootView: FlexibleTimelineView().environmentObject(model))
        host.frame = NSRect(origin: .zero, size: size)
        window.contentView = host
        window.orderFront(nil)
        model.timelineZoom.pointsPerSecond = 25
        _ = snapshot(host, "gap-before")
        let keys = ShortcutKeys.Coordinator(model: model)
        for (lane, y, key) in [("v1", 42.0, "\u{7f}"), ("a1", 103.0, "\u{f728}")] {
            model.selectTrackClip(timeline.trackLayout!.clips[0])
            mouse(.leftMouseDown, x: 232+17*25, y: y)
            mouse(.leftMouseUp, x: 232+17*25, y: y)
            check(model.selectedTrackGap == TrackGap(trackId: lane, startFrame: 15*rate, endFrame: 20*rate), "\(lane): mouse click did not select the whole gap")
            check(model.selection.isEmpty && model.brollOverlaySelection.isEmpty && model.selectedTrackClipID == nil, "\(lane): gap click retained clip selection")
            if let bitmap = snapshot(host, "gap-selected-\(lane)") {
                check(isAccent(color(bitmap, 232+15*25+0.5, y)), "\(lane): selected gap has no visible border")
            } else { failures.append("\(lane): no gap selection bitmap") }
            let request = output.appendingPathComponent("gap-delete-\(lane).json")
            try? FileManager.default.removeItem(at: request)
            model.engine = EngineClient(requestHandler: { method, params in
                guard method == "edits.apply", let params else { throw AppError("Unexpected gap check request") }
                try JSONSerialization.data(withJSONObject: params).write(to: request)
                throw AppError("Gap edit captured")
            })
            model.nudgeSelectedEdge(frames: 1)
            model.splitAtPlayhead()
            model.mergeActiveWithNext()
            _ = snapshot(host, "gap-clip-shortcuts-\(lane)")
            check(!FileManager.default.fileExists(atPath: request.path), "\(lane): clip shortcuts edited a clip while a gap was selected")
            model.errorMessage = nil
            let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
                                        windowNumber: window.windowNumber, context: nil, characters: key,
                                        charactersIgnoringModifiers: key, isARepeat: false, keyCode: key == "\u{7f}" ? 51 : 117)!
            check(keys.handle(event, in: window) == nil, "\(lane): Delete key was not handled")
            _ = snapshot(host, "gap-key-\(lane)")
            let sent = (try? Data(contentsOf: request)).flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
            let op = sent?["op"] as? [String: Any] ?? [:]
            check(NSDictionary(dictionary: op).isEqual(to: ["kind": "timeline_edit", "action": "close_gap", "track_id": lane, "start_frame": 450, "end_frame": 600]), "\(lane): Delete sent the wrong gap edit")
            model.engine = nil
            model.errorMessage = nil
        }
        model.selectTrackGap(on: "v1", at: 450)
        model.selectOnly(segments[0])
        check(model.selectedTrackGap == nil, "selecting a sentence retained gap selection")
        model.selectTrackGap(on: "v1", at: 450)
        model.selectTrackClip(timeline.trackLayout!.clips[0])
        check(model.selectedTrackGap == nil, "selecting a clip retained gap selection")
        check(model.trackGap(on: "v1", at: 600) == nil && model.trackGap(on: "v1", at: 3600) == nil, "clip contents or trailing space became a selectable gap")
        print("Gap clicks on video and audio selected 450–600; Backspace and Forward Delete sent the exact close-gap operation")
    }

    for theme in ["light", "dark"] {
        window.appearance = NSAppearance(named: theme == "dark" ? .darkAqua : .aqua)
        let host = NSHostingView(rootView: FlexibleTimelineView().environmentObject(model).environment(\.colorScheme, theme == "dark" ? .dark : .light))
        host.frame = NSRect(origin: .zero, size: size)
        window.contentView = host
        window.orderFront(nil)
        model.clearSelection()
        model.timelineZoom.pointsPerSecond = 25
        guard let plain = snapshot(host, "clips-\(theme)") else { failures.append("no bitmap"); break }
        let labels = buttons(host).compactMap { $0.accessibilityLabel() }
        for label in ["V1 track options", "A1 track options", "Add track"] {
            check(labels.contains(label), "\(theme): missing menu button: \(label)")
        }
        let videoX = 232+20*25+1.0, videoY = 26+3.0, audioY = 26+56+5+3.0
        let plainInk = inkStart(plain, from: videoX, y: videoY+9)
        model.selectTrackClip(timeline.trackLayout!.clips.first { $0.id == "video-s2" }!)
        guard let lit = snapshot(host, "selected-\(theme)") else { failures.append("no bitmap"); break }
        let litInk = inkStart(lit, from: videoX, y: videoY+9)
        check(plainInk != nil && plainInk == litInk, "\(theme): clip name moved on selection: \(plainInk ?? -1) -> \(litInk ?? -1)")
        check(isAccent(color(lit, videoX+2, videoY+16)), "\(theme): selected video clip shows no selection bar")
        check(isAccent(color(lit, videoX+2, audioY+16)), "\(theme): linked audio partner shows no selection bar")
        check(color(lit, 232+45*25+3, audioY+16).map { !isAccent($0) } ?? false, "\(theme): unlinked neighbour lit up")
        model.playheadS = 44.7
        _ = snapshot(host, "before-snap-\(theme)")
        let edgeX = 232+45*25-3.0, snapX = 232+model.playheadS*25
        mouse(.leftMouseDown, x: edgeX, y: videoY+16)
        mouse(.leftMouseDragged, x: edgeX-12, y: videoY+16)
        mouse(.leftMouseDragged, x: edgeX-5, y: videoY+16)
        if let snapped = snapshot(host, "trim-snap-\(theme)") {
            for y in [12.0, 26+56+2.0, audioY+30] {
                check(isAccent(color(snapped, snapX-0.25, y)), "\(theme): trim shows no snap line at playhead x=\(snapX), y=\(y)")
            }
        } else { failures.append("\(theme): no trim snap bitmap") }
        mouse(.leftMouseDragged, x: edgeX-25, y: videoY+16)
        if let unsnapped = snapshot(host, "trim-unsnapped-\(theme)") {
            check(!isAccent(color(unsnapped, snapX-0.25, 26+56+2)), "\(theme): snap line remained outside tolerance")
        } else { failures.append("\(theme): no unsnapped bitmap") }
        mouse(.leftMouseDragged, x: edgeX-5, y: videoY+16)
        if let resnapped = snapshot(host, "trim-resnapped-\(theme)") {
            check(isAccent(color(resnapped, snapX-0.25, 26+56+2)), "\(theme): snap line did not return within tolerance")
        } else { failures.append("\(theme): no resnapped trim bitmap") }
        mouse(.leftMouseUp, x: edgeX-5, y: videoY+16)
        if let ended = snapshot(host, "trim-ended-\(theme)") {
            check(!isAccent(color(ended, snapX-0.25, 26+56+2)), "\(theme): snap line remained after release")
        } else { failures.append("\(theme): no ended trim bitmap") }
        guard let strip = scrollViews(host).last(where: { catcher($0) != nil }), let passthrough = catcher(strip) else { failures.append("\(theme): no strip scroll view"); break }
        let visible = strip.contentView.bounds.width
        let full = model.timelineZoom.pointsPerSecond
        model.timelineZoom.pointsPerSecond = model.timelineZoom.clamped(full/2)
        let applied = model.timelineZoom.pointsPerSecond/full
        passthrough.pendingOrigin = NSPoint(x: strip.contentView.bounds.origin.x+500*(applied-1), y: 0)
        passthrough.needsLayout = true
        _ = snapshot(host, "zoomed-out-\(theme)")
        let origin = strip.contentView.bounds.origin.x
        print("\(theme): after a pinch out at x=500 the strip origin is \(origin)")
        check(origin >= 0, "\(theme): pinch out left \(-origin) pt of empty space on the left")
        let document = strip.documentView?.frame.width ?? 0
        strip.contentView.scroll(to: NSPoint(x: document-visible, y: 0))
        strip.reflectScrolledClipView(strip.contentView)
        model.timelineZoom.pointsPerSecond = model.timelineZoom.range.lowerBound
        _ = snapshot(host, "fit-\(theme)")
        let fitOrigin = strip.contentView.bounds.origin.x, fitDocument = strip.documentView?.frame.width ?? 0
        print("\(theme): after shrinking to fit the strip origin is \(fitOrigin) with document \(fitDocument) in \(visible)")
        check(fitOrigin <= max(0, fitDocument-visible)+0.5, "\(theme): shrinking the strip left the scroll past its end")
    }
    if let host = window.contentView, let strip = scrollViews(host).last(where: { catcher($0) != nil }) {
        model.timelineZoom.pointsPerSecond = 50
        _ = snapshot(host, "follow-start")
        let visible = strip.contentView.bounds.width, scale = model.timelineZoom.pointsPerSecond
        check((strip.documentView?.frame.width ?? 0) > visible, "follow: strip does not exceed the viewport")
        model.isPlaying = true
        model.transport.playheadS = 35
        _ = snapshot(host, "follow-page")
        let paged = strip.contentView.bounds.minX
        check(abs(35*scale-paged-visible*0.1) < 1, "follow: playback did not page to the left: origin \(paged)")
        model.transport.playheadS = 36
        _ = snapshot(host, "follow-still")
        check(strip.contentView.bounds.minX == paged, "follow: an onscreen playback tick moved the strip")
        model.isPlaying = false
        model.seek(toSeconds: 90)
        _ = snapshot(host, "follow-seek")
        let centered = strip.contentView.bounds.minX
        check(abs(90*scale-centered-visible*0.5) < 1, "follow: paused seek was not centered: origin \(centered)")
        model.seek(toSeconds: 91)
        _ = snapshot(host, "follow-seek-visible")
        check(strip.contentView.bounds.minX == centered, "follow: an onscreen seek moved the strip")
        model.brollDragMediaID = "take"
        model.isPlaying = true
        model.transport.playheadS = 20
        _ = snapshot(host, "follow-drag")
        check(strip.contentView.bounds.minX == centered, "follow: playback scrolled during a media drag")
        model.brollDragMediaID = nil
        strip.contentView.scroll(to: .zero)
        strip.reflectScrolledClipView(strip.contentView)
        NotificationCenter.default.post(name: NSScrollView.didLiveScrollNotification, object: strip)
        model.transport.playheadS = 80
        _ = snapshot(host, "follow-hand-scroll")
        check(strip.contentView.bounds.minX == 0, "follow: playback fought a hand scroll")
        model.isPlaying = false
        model.seek(toSeconds: 85)
        _ = snapshot(host, "follow-hand-seek")
        check(strip.contentView.bounds.minX == 0, "follow: a seek fought a recent hand scroll")
        RunLoop.main.run(until: Date().addingTimeInterval(1.05))
        model.objectWillChange.send()
        _ = snapshot(host, "follow-unrelated")
        check(strip.contentView.bounds.minX == 0, "follow: an unrelated re-render snapped back to the paused playhead")
        model.isPlaying = true
        model.transport.playheadS = 86
        _ = snapshot(host, "follow-resumed")
        check(abs(86*scale-strip.contentView.bounds.minX-visible*0.1) < 1, "follow: playback did not resume after the hand-scroll hold")
        model.isPlaying = false
        model.seek(toSeconds: 0)
        _ = snapshot(host, "follow-left-edge")
        check(strip.contentView.bounds.minX == 0, "follow: a seek to zero left a gap")
        print("Follow: playback origin \(paged), paused seek origin \(centered), viewport \(visible); drag and hand-scroll holds checked")
    } else { failures.append("follow: no strip scroll view") }
    do {
        NSApp.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
        defer { NSApp.accessibilitySetValue(false, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface")) }
        let reply = """
        {"revision":1,"can_undo":false,"can_redo":false,"log":[],"timeline":{
        "timebase":30,"segments":[{"seg_id":"s4","span_id":4,"kind":"speech","asset_id":"take",
        "source_in":{"num":1800,"den":30},"source_out":{"num":3600,"den":30},
        "timeline_start":{"num":1800,"den":30},"duration":{"num":1800,"den":30},"confidence":1,
        "markers":[],"reasons":[],"boundary_source":"","alternates":[]}],"assets":{},
        "sequence_format":{"width":1920,"height":1080,"fps":30}}}
        """
        let result = try EngineClient.decoder().decode(EditResult.self, from: Data(reply.utf8))
        var prepared = false
        Task { await model.applyEditResult(result); prepared = true }
        let deadline = Date().addingTimeInterval(3)
        while !prepared && Date() < deadline { RunLoop.main.run(until: Date().addingTimeInterval(0.01)) }
        check(prepared, "viewport: navigation fixture did not prepare")
        model.timeline = timeline
        model.timelineZoom.pointsPerSecond = 140
        let host = NSHostingView(rootView: FlexibleTimelineView().environmentObject(model))
        host.frame = NSRect(origin: .zero, size: size)
        window.contentView = host
        _ = snapshot(host, "viewport-start")
        func elements() -> [AnyObject] {
            var queue = host.accessibilityChildren().map { $0 as [AnyObject] } ?? []
            var result: [AnyObject] = []
            while !queue.isEmpty {
                let element = queue.removeFirst()
                result.append(element)
                queue += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
            }
            return result
        }
        model.renamingTrackID = "v1"
        _ = snapshot(host, "track-renaming")
        check(elements().contains { $0.accessibilityLabel?() == "V1 track name" && $0.accessibilityRole?() == .textField }, "header: renaming did not show the track name field")
        model.renamingTrackID = nil
        _ = snapshot(host, "track-name")
        check(!elements().contains { $0.accessibilityLabel?() == "V1 track name" && $0.accessibilityRole?() == .textField }, "header: track name field stayed after renaming ended")
        check(elements().first { $0.accessibilityLabel?() == "Solo A1" }?.isAccessibilitySelected?() == false, "header: solo pill started selected or is missing")
        model.toggleSolo(timeline.trackLayout!.tracks.first { $0.id == "a1" }!)
        _ = snapshot(host, "track-solo")
        check(elements().first { $0.accessibilityLabel?() == "Solo A1" }?.isAccessibilitySelected?() == true, "header: solo pill did not become selected")
        model.toggleSolo(timeline.trackLayout!.tracks.first { $0.id == "a1" }!)
        _ = snapshot(host, "track-unsolo")
        check(elements().first { $0.accessibilityLabel?() == "Solo A1" }?.isAccessibilitySelected?() == false, "header: solo pill stayed selected")
        #if DEBUG
        model.transcriptCues = [TranscriptCue(id: "cue1", segId: "s1", assetId: "take", startMs: 0, endMs: 20000, sourceStart: 0, sourceEnd: 20, text: "First"),
                                TranscriptCue(id: "cue2", segId: "s2", assetId: "take", startMs: 20000, endMs: 45000, sourceStart: 20, sourceEnd: 45, text: "Second")]
        model.timelineZoom.pointsPerSecond = 25
        model.seek(toSeconds: 1)
        _ = snapshot(host, "publish-start")
        let beforePublish = FlexibleTimelineView.benchBodyEvaluations
        model.stage = "Unrelated progress"
        model.toast = Toast(kind: .success, title: "Unrelated toast")
        model.aiSummary = "Unrelated AI state"
        model.exportProgress = 0.5
        model.exportPhaseText = "Unrelated export progress"
        model.seek(toSeconds: 21)
        _ = snapshot(host, "unrelated-publishes")
        check(model.activeSegId == "s2" && model.activeTranscriptCueId == "cue2", "publish: playback did not cross a segment and transcript cue")
        check(FlexibleTimelineView.benchBodyEvaluations == beforePublish, "publish: unrelated state rebuilt the timeline")
        model.seek(toSeconds: 1)
        model.timelineZoom.pointsPerSecond = 140
        #endif
        model.isExporting = true
        _ = snapshot(host, "track-disabled")
        check(elements().first { $0.accessibilityLabel?() == "Solo A1" }?.isAccessibilityEnabled?() == false, "header: export did not disable track controls")
        model.isExporting = false
        _ = snapshot(host, "track-enabled")
        check(elements().first { $0.accessibilityLabel?() == "Solo A1" }?.isAccessibilityEnabled?() == true, "header: export left track controls disabled")
        func hasFarClip() -> Bool { elements().contains { $0.accessibilityIdentifier?() == "timeline.clip.video-s4" } }
        if let strip = scrollViews(host).last(where: { catcher($0) != nil }) {
            let visible = strip.contentView.bounds.width
            check((strip.documentView?.frame.width ?? 0) >= visible*6, "viewport: strip is shorter than six viewports")
            check(!hasFarClip(), "viewport: far clip has an accessibility element before scrolling")
            #if DEBUG
            strip.contentView.scroll(to: NSPoint(x: visible*0.55, y: 0))
            strip.reflectScrolledClipView(strip.contentView)
            _ = snapshot(host, "viewport-half")
            let before = FlexibleTimelineView.benchBodyEvaluations
            strip.contentView.scroll(to: NSPoint(x: visible*0.7, y: 0))
            strip.reflectScrolledClipView(strip.contentView)
            _ = snapshot(host, "viewport-same-quarter")
            check(FlexibleTimelineView.benchBodyEvaluations == before, "viewport: scrolling within a quarter lane rebuilt clip groups")
            strip.contentView.scroll(to: NSPoint(x: visible*0.8, y: 0))
            strip.reflectScrolledClipView(strip.contentView)
            _ = snapshot(host, "viewport-next-quarter")
            check(FlexibleTimelineView.benchBodyEvaluations > before, "viewport: scrolling across a quarter lane did not refresh clip groups")
            #endif
            strip.contentView.scroll(to: NSPoint(x: 60*140, y: 0))
            strip.reflectScrolledClipView(strip.contentView)
            _ = snapshot(host, "viewport-near")
            check(hasFarClip(), "viewport: far clip has no accessibility element after scrolling near it")
            strip.contentView.scroll(to: .zero)
            strip.reflectScrolledClipView(strip.contentView)
            _ = snapshot(host, "viewport-return")
            check(!hasFarClip(), "viewport: far clip stayed instantiated after scrolling away")
            let generation = model.revealGen
            model.seek(toSpanId: 4)
            _ = snapshot(host, "viewport-reveal")
            let origin = strip.contentView.bounds.origin.x
            check(model.revealGen == generation+1 && model.activeSegId == "s4", "viewport: navigation did not request reveal")
            check(abs(origin-(60*140-visible/2)) < 2 && hasFarClip(), "viewport: reveal did not show the far clip: origin \(origin)")
            print("viewport: reveal moved strip origin to \(origin); viewport \(visible), document \(strip.documentView?.frame.width ?? 0)")
        } else { failures.append("viewport: no strip scroll view") }
    } catch { failures.append("viewport: \(error)") }
    #if DEBUG
    clipFrames: do {
        let zoom = model.timelineZoom, saved = model.timeline, seconds = 480, head = 100..<148
        defer { model.timeline = saved; model.clearSelection(); model.isPlaying = false; model.transport.playheadS = 0; window.setContentSize(size) }
        let starts = stride(from: 0, to: seconds, by: 2).filter { !head.contains($0) && $0%34 != 32 }
        model.timeline?.trackLayout?.tracks[0].required = true
        model.timeline?.trackLayout?.clips = (starts.map { $0..<$0+2 }+[head]).flatMap { span in
            ["video", "audio"].map { clip("f\(span.lowerBound)", kind: $0, start: span.lowerBound, end: span.upperBound, link: "F\(span.lowerBound)") }
        }
        model.playheadS = 0
        zoom.pointsPerSecond = 25
        let host = TrackLookTestHost(rootView: FlexibleTimelineView().environmentObject(model))
        host.frame = NSRect(origin: .zero, size: size)
        window.contentView = host
        _ = snapshot(host, "frames-start")
        guard let strip = scrollViews(host).last(where: { catcher($0) != nil }), let anchor = zoom.anchor else { failures.append("frames: no strip scroll view"); break clipFrames }
        let lane = Double(strip.contentView.bounds.width), end = Double(seconds)*25-lane
        var frames = 0, late = 0, mislabelled = 0, labels = 0, total = 0
        let look = { (clips: FlexibleTimelineView.benchBuiltClips, labels: FlexibleTimelineView.benchBuiltLabels, slide: FlexibleTimelineView.benchSlide, scale: zoom.pointsPerSecond,
                      width: zoom.stripWidth(totalSeconds: model.timeline!.totalSeconds, at: zoom.pointsPerSecond)) }
        var drawn = look()
        host.laidOut = { drawn = look() }
        func shows(clipOutside built: [String: Set<String>]) -> Bool {
            let bounds = strip.contentView.bounds
            return model.timeline!.trackLayout!.clips.contains { clip in
                let start = Double(clip.startFrame)/Double(rate), left = start*drawn.scale+(start < Double(head.upperBound) ? 0 : drawn.slide)
                return left < bounds.maxX && left+Double(clip.durationFrames)/Double(rate)*drawn.scale > bounds.minX && built[clip.trackId]?.contains(clip.id) != true
            }
        }
        let probe = CFRunLoopObserverCreateWithHandler(nil, CFRunLoopActivity([.beforeWaiting, .exit]).rawValue, true, CFIndex.max) { _, _ in
            let bounds = strip.contentView.bounds
            frames += 1
            if shows(clipOutside: drawn.clips) { late += 1 }
            let step = [1, 5, 10, 30, 60, 300, 600].first { Double($0)*drawn.scale >= 64 } ?? 600
            let shown = stride(from: step, through: Int((drawn.width-40)/drawn.scale), by: step).filter {
                let x = Double($0)*drawn.scale+3
                return x < bounds.maxX && x+24 > bounds.minX
            }
            if !drawn.labels.isSuperset(of: shown) || drawn.labels.contains(where: { $0%step != 0 || Double($0)*drawn.scale+40 > drawn.width }) { mislabelled += 1 }
            labels = max(labels, drawn.labels.count)
        }
        CFRunLoopAddObserver(CFRunLoopGetMain(), probe, .commonModes)
        defer { CFRunLoopRemoveObserver(CFRunLoopGetMain(), probe, .commonModes) }
        func settle(quiet needed: Int = 3) {
            let deadline = Date().addingTimeInterval(5)
            var quiet = 0
            while quiet < needed && Date() < deadline {
                let before = FlexibleTimelineView.benchBodyEvaluations
                RunLoop.main.run(until: Date().addingTimeInterval(0.01))
                let still = drawn.slide != 0 || !host.needsLayout && anchor.view?.pendingOrigin == nil
                quiet = still && FlexibleTimelineView.benchBodyEvaluations == before ? quiet+1 : 0
            }
            check(quiet == needed, "frames: the timeline did not settle")
        }
        @discardableResult
        func watch(_ name: String, quiet: Int = 3, moves: Bool = true, _ steps: [() -> Void]) -> Int {
            settle()
            (frames, late, mislabelled, labels) = (0, 0, 0, 0)
            var built = 0
            for (index, step) in steps.enumerated() {
                let state: () -> KeyValuePairs<String, Double> = { ["origin": strip.contentView.bounds.minX, "viewport": strip.contentView.bounds.width, "scale": zoom.pointsPerSecond, "document": strip.documentView!.frame.width, "slide": drawn.slide] }
                let before = (frames: frames, views: FlexibleTimelineView.benchClipViewEvaluations, state: state())
                step()
                settle(quiet: quiet)
                built = max(built, FlexibleTimelineView.benchClipViewEvaluations-before.views)
                let after = state(), moved = zip(before.state, after).contains { abs($0.value-$1.value) > 0.01 }
                check(frames > before.frames && moved == moves, "frames: step \(index) of \(name) \(moves ? "moved nothing" : "moved the strip") or drew no frame: \(before.state) -> \(after), \(frames-before.frames) frames")
            }
            settle()
            check(late == 0, "frames: \(name) drew \(late) of \(frames) frames with a missing clip")
            check(mislabelled == 0, "frames: \(name) drew \(mislabelled) of \(frames) frames with a missing or wrong time label")
            total += frames
            return built
        }
        func scroll(_ x: Double) -> () -> Void {
            { strip.contentView.scroll(to: NSPoint(x: x, y: 0)); strip.reflectScrolledClipView(strip.contentView) }
        }
        func resize(_ width: Double) -> () -> Void { { window.setContentSize(NSSize(width: width, height: size.height)) } }
        func press(_ factor: Double) -> () -> Void { { zoom.zoom(by: factor, playheadS: 0) } }

        let slow = Array(stride(from: 20, through: 3*lane, by: 20)), fast = Array(stride(from: 3*lane, to: end, by: 0.45*lane))
        let built = watch("a slow scroll", quiet: 1, slow.map(scroll))
        check(built <= 2*(Int(lane/4/50)+2), "frames: a 20 pt scroll step built \(built) clips, more than a quarter lane")
        watch("a fast scroll", (fast+fast.reversed().dropFirst()+[0]).map(scroll))
        let turn = { model.transport.playheadS = (strip.contentView.bounds.maxX+1)/zoom.pointsPerSecond }
        watch("the first page turn", [{ model.isPlaying = true; turn() }])
        for number in 2...6 {
            let ready = drawn.clips
            watch("page turn \(number)", [turn])
            check(!shows(clipOutside: ready), "frames: page turn \(number) showed a clip that was not built before it")
        }
        watch("a zoom during playback", [scroll(0), { model.transport.playheadS = 40; anchor.applyZoom(by: 2, at: 1000); model.transport.playheadS += 0.01 }])
        check(abs(strip.contentView.bounds.minX-1000) < 1, "frames: a playhead tick overruled a zoom: origin \(strip.contentView.bounds.minX)")
        model.isPlaying = false
        zoom.pointsPerSecond = 25
        watch("a far seek", [{ model.seek(toSeconds: 400) }, { model.seek(toSeconds: 0) }])
        watch("showing a range", [{ zoom.show(startS: 300, endS: 310, totalSeconds: Double(seconds)) }, { zoom.show(startS: 20, endS: 120, totalSeconds: Double(seconds)) }])
        watch("Cmd-minus", Array(repeating: press(0.8), count: 4))
        let fitted = watch("Fit", [{ zoom.pointsPerSecond = zoom.range.lowerBound }]), all = model.timeline!.trackLayout!.clips.count
        check(fitted < 3*all, "frames: Fit built \(fitted) clip views for \(all) clips")
        model.isPlaying = true
        watch("a click near the end at Fit during playback", moves: false, [{ model.transport.playheadS = (strip.contentView.bounds.maxX-10)/zoom.pointsPerSecond; model.setClipSelection(["video-f0"]) }])
        watch("a seek to the end at Fit during playback", moves: false, [{ model.seek(toSeconds: Double(seconds), reveal: true) }])
        model.isPlaying = false
        watch("showing a range past the end at Fit", moves: false, [{ zoom.show(startS: 450, endS: 930, totalSeconds: Double(seconds)) }])
        model.clearSelection()
        model.transport.playheadS = 0
        watch("Cmd-plus", Array(repeating: press(1.25), count: 12))
        watch("the zoom slider", [60, 10, 100, 3, 25].map { level in { zoom.zoom(to: level, playheadS: 0) } })
        zoom.pointsPerSecond = 60
        watch("the ruler", [{ zoom.pointsPerSecond = 70 }, scroll(12000), { scroll(strip.documentView!.frame.width-lane)() }, scroll(0)])
        check(labels <= Int(2.25*lane/60)+2, "frames: the ruler built \(labels) time labels, more than the mounted range holds")
        zoom.pointsPerSecond = 25
        for (x, offset) in [(20, 5), (end, lane-5)] {
            watch("a trackpad zoom at \(x)", [scroll(x)]+[0.8, 0.8, 0.5, 2, 1.25, 1.25].map { factor in { anchor.applyZoom(by: factor, at: offset) } })
        }
        watch("a zoom out at the end", [{ anchor.applyZoom(by: 0.32, at: lane-5) }])
        let mounted = drawn.clips.values.reduce(0) { $0+$1.count }, zoomed = watch("a zoom in at the end", [{ anchor.applyZoom(by: 2, at: lane-5) }])
        check(zoomed <= mounted, "frames: a zoom step built \(zoomed) clip views for \(mounted) mounted clips")
        watch("a zoom out to Fit", [{ anchor.applyZoom(by: 0.01, at: 0) }])
        zoom.pointsPerSecond = 25
        watch("a window resize", [scroll(5000)]+[900, 1700, 900, size.width].map(resize))
        zoom.pointsPerSecond = 60
        watch("a jump to the long clip", [scroll(Double(head.upperBound)*60-lane+60)])
        let grip = 232+Double(head.upperBound)*60-strip.contentView.bounds.minX-4
        mouse(.leftMouseDown, x: grip, y: 50)
        watch("a ripple trim", (stride(from: 25, through: 2*lane, by: lane/6)+[25, 2*lane, 25]).map { dx in { mouse(.leftMouseDragged, x: grip-dx, y: 50) } })
        mouse(.leftMouseUp, x: grip-25, y: 50)
        check(drawn.slide == 0, "frames: the clips stayed \(drawn.slide) pt off after the trim")
        zoom.pointsPerSecond = 25
        watch("a shorter timeline", [scroll(end)]+[200, 1].map { seconds in { model.timeline?.trackLayout?.clips.removeAll { $0.startFrame >= seconds*rate } } })
        model.isPlaying = true
        watch("a playhead past the end of a shorter timeline", moves: false, [{ model.transport.playheadS = 400; model.clearSelection() }])
        print("frames: scrolls, page turns, seeks, zooms, resizes and a ripple trim drew \(total) frames; a 20 pt scroll step built at most \(built) clips")
    }
    #endif
    model.timeline?.trackLayout?.tracks += (2...4).flatMap { i in
        [TimelineTrack(id: "v\(i)", kind: "video", name: "V\(i)", muted: false, gainDb: 0),
         TimelineTrack(id: "a\(i)", kind: "audio", name: "A\(i)", muted: false, gainDb: 0)]
    }
    let host = NSHostingView(rootView: FlexibleTimelineView().frame(maxHeight: .infinity, alignment: .top).environmentObject(model))
    window.contentView = host
    var heights: [Double] = []
    for height in [265.0, 600.0] {
        window.setContentSize(NSSize(width: size.width, height: height))
        _ = snapshot(host, "height-\(Int(height))")
        check(abs(host.bounds.height-height) <= 1, "the timeline host did not reach \(height) pt")
        if let strip = scrollViews(host).first(where: { catcher($0) != nil }) { heights.append(strip.contentView.bounds.height) }
    }
    print("eight tracks: visible strip heights at 265 and 600 pt: \(heights)")
    check(heights.count == 2 && heights[1] > heights[0]+50, "the timeline did not use the taller host")

    let delegate = AppDelegate()
    delegate.model = model
    delegate.window = window
    NSApp.mainMenu = makeMainMenu(delegate: delegate)
    let viewMenu = NSApp.mainMenu?.items.compactMap(\.submenu).first { $0.title == "View" }
    for (title, key) in [("Zoom In", "="), ("Zoom Out", "-"), ("Zoom to Fit", "0")] {
        let item = viewMenu?.item(withTitle: title)
        check(item?.keyEquivalent == key && item?.keyEquivalentModifierMask == .command
              && item?.action == #selector(AppDelegate.zoomTimeline(_:)) && item?.target === delegate,
              "missing View menu shortcut for \(title)")
    }
    if let strip = scrollViews(host).last(where: { catcher($0) != nil }) {
        let zoom = model.timelineZoom
        let keys = ShortcutKeys.Coordinator(model: model)
        func key(_ text: String, _ flags: NSEvent.ModifierFlags = .command) -> NSEvent {
            NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: flags, timestamp: 0,
                             windowNumber: window.windowNumber, context: nil, characters: text,
                             charactersIgnoringModifiers: text, isARepeat: false, keyCode: 0)!
        }
        zoom.pointsPerSecond = 25
        _ = snapshot(host, "keyboard-before")
        strip.contentView.scroll(to: NSPoint(x: 400, y: 0))
        strip.reflectScrolledClipView(strip.contentView)
        model.playheadS = 28
        for (text, flags, expected) in [("=", NSEvent.ModifierFlags.command, 31.25),
                                        ("+", [.command, .shift], 39.0625), ("-", .command, 31.25)] {
            let before = model.playheadS*zoom.pointsPerSecond-strip.contentView.bounds.minX
            check(keys.handle(key(text, flags), in: window) == nil, "Cmd-\(text) was not handled")
            _ = snapshot(host, "keyboard-\(text == "=" ? "equals" : text == "+" ? "plus" : "minus")")
            let after = model.playheadS*zoom.pointsPerSecond-strip.contentView.bounds.minX
            print("Cmd-\(text): scale \(zoom.pointsPerSecond), playhead viewport x \(before) -> \(after)")
            check(abs(zoom.pointsPerSecond-expected) < 1e-6 && abs(before-after) <= 1, "Cmd-\(text) moved the visible playhead")
        }
        let playheadX = model.playheadS*zoom.pointsPerSecond-strip.contentView.bounds.minX
        for _ in 0..<2 { _ = keys.handle(key("="), in: window) }
        _ = snapshot(host, "keyboard-repeat")
        check(abs(model.playheadS*zoom.pointsPerSecond-strip.contentView.bounds.minX-playheadX) <= 1,
              "quick zoom steps moved the visible playhead")
        let place = strip.contentView.bounds.origin
        model.playheadS = 0
        _ = snapshot(host, "keyboard-revealed")
        strip.contentView.scroll(to: place)
        strip.reflectScrolledClipView(strip.contentView)
        let center = strip.contentView.bounds.midX
        let before = zoom.pointsPerSecond
        zoom.zoom(by: 1.25, playheadS: model.playheadS)
        _ = snapshot(host, "keyboard-center")
        check(abs(center*zoom.pointsPerSecond/before-strip.contentView.bounds.midX) <= 1, "offscreen playhead zoom did not keep the viewport center fixed")
        check(keys.handle(key("0"), in: window) == nil && zoom.pointsPerSecond == zoom.range.lowerBound, "Cmd-0 did not fit the timeline")
        _ = snapshot(host, "keyboard-fit")
        zoom.pointsPerSecond = 25
        _ = snapshot(host, "menu-before")
        for (title, factor) in [("Zoom In", 1.25), ("Zoom Out", 0.8), ("Zoom to Fit", 0.0)] {
            let before = zoom.pointsPerSecond
            if let item = viewMenu?.item(withTitle: title), let action = item.action {
                check(NSApp.sendAction(action, to: item.target, from: item), "\(title) menu action failed")
            }
            check(abs(zoom.pointsPerSecond-min(max(before*factor, zoom.range.lowerBound), zoom.range.upperBound)) < 1e-6,
                  "\(title) menu action did not change the zoom")
            _ = snapshot(host, "menu-\(title.replacingOccurrences(of: " ", with: "-"))")
        }
        let editor = NSTextView(frame: .zero)
        host.addSubview(editor)
        check(window.makeFirstResponder(editor), "could not focus the text editor")
        for text in ["=", "+", "-", "0"] {
            let event = key(text)
            check(keys.handle(event, in: window) === event, "Cmd-\(text) consumed text input")
        }
        editor.removeFromSuperview()
    } else { failures.append("no strip for keyboard zoom checks") }

    do {
        let savedTimeline = model.timeline
        defer { model.timeline = savedTimeline; model.soloTrackIDs = []; model.renamingTrackID = nil; model.isExporting = false }
        model.timeline?.trackLayout?.tracks.removeAll { !["v1", "a1"].contains($0.id) }
        model.timeline?.trackLayout?.tracks[0].required = true
        model.timeline?.trackLayout?.tracks[1].required = true
        model.timeline?.trackLayout?.tracks += [TimelineTrack(id: "a2", kind: "audio", name: "Music", muted: false, gainDb: 0),
                                              TimelineTrack(id: "a3", kind: "audio", name: "Effects", muted: false, gainDb: 0)]
        var renameMilliseconds = 0.0
        for active in [false, true] {
            model.timeline?.trackLayout?.tracks[2] = TimelineTrack(id: "a2", kind: "audio", name: "Music", muted: active, gainDb: 0)
            model.soloTrackIDs = active ? [] : ["a2"]
            for track in model.timeline!.trackLayout!.tracks.filter({ $0.id == "v1" || $0.id == "a2" }) {
                let menu = trackMenu(track, model: model)
                let video = track.kind == "video"
                let expected = ["\(model.trackCode(track.id)) · \(track.name)", video ? "Add video track above" : "Add video track",
                                video ? "Add audio track" : "Add audio track below", "", "Rename…", video ? "Visible" : "Mute",
                                video ? "Lock" : "Solo", "", "Move up", "Move down", "", "Delete track"]
                    + (track.required ? ["The talking-head track is required."] : [])
                check(menu.items.map(\.title) == expected, "\(track.id): native menu titles are out of order")
                check(!menu.autoenablesItems, "\(track.id): native menu can override disabled items")
                check(menu.item(withTitle: "Delete track")?.isEnabled == !track.required, "\(track.id): Delete ignores required track")
                for (title, direction) in [("Move up", "up"), ("Move down", "down")] {
                    check(menu.item(withTitle: title)?.isEnabled == (model.moveRefusal(track, direction) == nil), "\(track.id): \(title) ignores moveRefusal")
                }
                for (title, on) in video ? [("Visible", track.visible), ("Lock", track.locked)] : [("Mute", track.muted), ("Solo", model.soloTrackIDs.contains(track.id))] {
                    check(menu.item(withTitle: title)?.state == (on ? .on : .off), "\(track.id): \(title) state differs from model")
                }
                for (title, command) in [("Add video track\(video ? " above" : "")", TrackCommand.addVideo),
                                         ("Add audio track\(video ? "" : " below")", .addAudio), ("Rename…", .rename),
                                         ("Move up", .moveUp), ("Move down", .moveDown), ("Delete track", .delete)] {
                    let item = menu.item(withTitle: title)
                    check(item?.keyEquivalent == (command == .addVideo ? "" : String(command.key.character)) && item?.keyEquivalentModifierMask == command.modifiers,
                          "\(track.id): \(title) shortcut differs from TrackCommand")
                }
                model.renamingTrackID = nil
                let started = ProcessInfo.processInfo.systemUptime
                menu.performActionForItem(at: menu.indexOfItem(withTitle: "Rename…"))
                renameMilliseconds = max(renameMilliseconds, (ProcessInfo.processInfo.systemUptime-started)*1000)
                check(model.renamingTrackID == track.id, "\(track.id): Rename did not run synchronously")
            }
        }
        let addMenu = trackMenu(nil, model: model)
        check(addMenu.items.map(\.title) == ["Add video track", "Add audio track"], "corner menu titles differ")
        model.isExporting = true
        for track in [nil, model.timeline?.trackLayout?.tracks.first] {
            check(trackMenu(track, model: model).items.filter { $0.action != nil }.allSatisfy { !$0.isEnabled }, "native menu allows edits while busy")
        }
        if let host = window.contentView {
            let menuButtons = { buttons(host).filter { $0.accessibilityLabel() == "Add track" || $0.accessibilityLabel()?.hasSuffix(" track options") == true } }
            _ = snapshot(host, "menus-busy")
            check(menuButtons().count >= 3 && menuButtons().allSatisfy { !$0.isEnabled }, "native menu buttons stay enabled while busy")
            model.isExporting = false
            _ = snapshot(host, "menus-ready")
            check(menuButtons().count >= 3 && menuButtons().allSatisfy(\.isEnabled), "native menu buttons stay disabled after editing resumes")
        }
        print("Native track menus: Rename dispatched synchronously in at most \(String(format: "%.3f", renameMilliseconds)) ms without a run loop turn")
    }
    let review = NSHostingView(rootView: ReviewView().environmentObject(model))
    window.contentView = review
    window.setContentSize(NSSize(width: 1500, height: 1000))
    _ = snapshot(review, "split-panes")
    var views: [NSView] = [review], splits: [NSSplitView] = []
    while let view = views.popLast() {
        if let split = view as? NSSplitView, !split.isVertical { splits.append(split) }
        views += view.subviews.reversed()
    }
    if splits.count == 2 {
        let editor = splits[1]
        for position in [0.0, editor.bounds.height] {
            editor.setPosition(position, ofDividerAt: 0)
            _ = snapshot(review, "split-\(Int(position))")
            let heights = editor.arrangedSubviews.map { $0.frame.height }
            print("editor pane heights at divider \(position): \(heights)")
            check(heights.count == 2 && heights[0] >= 250 && heights[1] >= 120, "the divider squeezed an editor pane below its minimum")
        }
    } else { failures.append("missing editor split panes") }

    var placed = clip("placed", kind: "video", start: 130, end: 140, link: "placed-pair")
    placed.originKind = "placed"
    var audio = clip("component", kind: "audio", start: 150, end: 160, link: nil)
    audio.assetId = "sound"
    audio.originKind = "placed"
    audio.suppressed = true
    audio.audioFadeInFrames = 6
    audio.audioFadeOutFrames = 12
    model.timeline?.trackLayout?.clips += [placed, audio]
    model.timeline?.trackLayout?.tracks[0] = TimelineTrack(id: "v1", kind: "video", name: "Picture", muted: false, gainDb: 0)
    model.timeline?.trackLayout?.tracks[1] = TimelineTrack(id: "a1", kind: "audio", name: "Voice", muted: false, gainDb: 0)
    window.setContentSize(NSSize(width: 380, height: 800))
    NSApp.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
    func elements(_ name: String) -> [AnyObject] {
        var queue: [AnyObject] = window.contentView?.accessibilityChildren().map { $0 as [AnyObject] } ?? []
        var found: [AnyObject] = []
        while !queue.isEmpty {
            let element = queue.removeFirst()
            let texts = [element.accessibilityLabel?(), element.accessibilityTitle?(),
                         (element as? NSObject)?.value(forKey: "accessibilityValue") as? String]
            if texts.contains(name) { found.append(element) }
            queue += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
        }
        return found
    }
    let inspector = NSHostingView(rootView: ClipInspector().environmentObject(model))
    window.contentView = inspector
    for theme in ["light", "dark"] {
        window.appearance = NSAppearance(named: theme == "dark" ? .darkAqua : .aqua)
        for selected in [placed, audio] {
            model.sidePanel = nil
            model.openClipPanel(selected)
            check(model.sidePanel == .clip && model.selectedTrackClipID == selected.id, "\(selected.id): double-click route did not select and open Clip")
            check(snapshot(inspector, "clip-panel-\(selected.kind)-\(theme)") != nil, "\(selected.id): no Clip panel bitmap")
            let labels = [selected.kind == "audio" ? "voice.wav" : "1.mp4", model.trackCode(selected.trackId),
                          selected.kind == "audio" ? "Voice" : "Picture", "Timeline", "Duration", "Source",
                          "Speed 0.5×", "Speed 1×", "Speed 1.5×", "Speed 2×",
                          selected.linkId == nil ? "Link audio and video" : "Unlink audio and video", "Show in Finder"]
            for label in labels { check(!elements(label).isEmpty, "\(theme) \(selected.id): Clip panel missing \(label)") }
            for label in ["Speed 0.5×", "Speed 1×", "Speed 1.5×", "Speed 2×",
                          selected.linkId == nil ? "Link audio and video" : "Unlink audio and video"] {
                check(elements(label).contains { $0.accessibilityRole?() == .button }, "\(selected.id): \(label) is not a button")
            }
            for label in ["Size", "1920 × 1080", "Frame rate", "59.94 fps", "0 × 0", "30 fps"] {
                let shown = selected.kind == "video" && !["0 × 0", "30 fps"].contains(label)
                check(elements(label).isEmpty != shown, "\(theme) \(selected.id): Clip panel \(shown ? "misses" : "shows") \(label)")
            }
            if selected.kind == "audio" {
                for label in ["Source audio", "Suppressed", "Fade in", "6 frames", "Fade out", "12 frames"] {
                    check(!elements(label).isEmpty, "\(theme) audio: Clip panel missing \(label)")
                }
                check(elements("Source audio").contains { $0.accessibilityRole?() == .checkBox }, "audio: Source audio is not a toggle")
            } else {
                check(elements("Source audio").isEmpty, "placed video shows an audio-component toggle")
            }
            let payload = AppModel.trackClipSpeedPayload(selected, speed: 2.0)
            check(NSDictionary(dictionary: payload).isEqual(to: ["action": "speed", "clip_id": selected.id, "speed": 2.0]),
                  "\(selected.id): 2× preset builds the wrong track edit: \(payload)")
        }
    }
    var linked = clip("s1", kind: "audio", start: 170, end: 175, link: "segment:s1")
    linked.id = "audio:segment:s1"
    var piece = clip("piece", kind: "audio", start: 175, end: 180, link: nil)
    piece.id = "audio:segment:s1~9:right"
    piece.originKind = "placed"
    model.timeline?.trackLayout?.clips += [linked, piece]
    for narration in [linked, piece] {
        model.openClipPanel(narration)
        RunLoop.main.run(until: Date().addingTimeInterval(0.3))
        check(!elements("Source audio").isEmpty && elements("Speed 1×").isEmpty, "\(narration.id): narration offers speed presets the transcript cannot follow")
    }
    func queuedTrims(_ name: String, speeds: [Double], durations: [Int], steps: [(Int, Int)], expected: [Int], refused: [Int] = []) {
        let initial = speeds.indices.map { i in
            var c = clip("s5", kind: i == 0 ? "video" : "audio", start: 100, end: 110, link: speeds.count > 1 ? "L5" : nil)
            c.speed = speeds[i]
            c.durationFrames = durations[i]
            c.sourceOut = Rational(num: 3000+Int((Double(durations[i])*speeds[i]).rounded()), den: rate)
            return c
        }
        model.timeline?.trackLayout?.clips = initial
        model.landingClips.removeAll()
        var saved = initial.map { (sourceIn: $0.sourceIn.seconds, sourceOut: $0.sourceOut.seconds, duration: $0.durationFrames) }
        var refusals: [Int] = []
        for (step, (clicked, frames)) in steps.enumerated() {
            model.trimTrackClip(initial[clicked], edge: "out", deltaSeconds: Double(frames)/Double(rate))
            guard let sent = model.landingClips.first(where: { $0.id == initial[clicked].id }) else { check(false, "\(name): missing landed trim"); return }
            let shiftIn = sent.sourceIn.seconds-saved[clicked].sourceIn, shiftOut = sent.sourceOut.seconds-saved[clicked].sourceOut
            let candidate = saved.enumerated().map { i, c in
                let lo = c.sourceIn+shiftIn, hi = c.sourceOut+shiftOut
                return (sourceIn: lo, sourceOut: hi, duration: Int(((hi-lo)*Double(rate)/speeds[i]).rounded(.toNearestOrEven)))
            }
            if candidate.enumerated().allSatisfy({ i, c in abs((c.sourceOut-c.sourceIn)*Double(rate)-Double(c.duration)*speeds[i]) <= 1e-6 }) {
                saved = candidate
            } else { refusals.append(step) }
            check(model.landingClips.allSatisfy { $0.durationFrames == Int((($0.sourceOut.seconds-$0.sourceIn.seconds)*Double(rate)/$0.speed).rounded()) },
                  "\(name): landed duration does not match its rounded source range")
        }
        let clips = initial.compactMap { original in model.landingClips.first { $0.id == original.id } }
        let lengths = saved.map(\.duration), landed = clips.map(\.durationFrames)
        print("\(name): saved \(lengths), landed \(landed), refused \(refusals)")
        check(lengths == expected && landed == expected && refusals == refused,
              "\(name): saved \(lengths), landed \(landed), refused \(refusals); expected \(expected), refused \(refused)")
        check(zip(saved, clips).allSatisfy { abs($0.sourceIn-$1.sourceIn.seconds) < 1e-6/Double(rate) && abs($0.sourceOut-$1.sourceOut.seconds) < 1e-6/Double(rate) },
              "\(name): landed source ranges differ from the saved ranges")
    }
    model.engine = EngineClient(requestHandler: { _, _ in throw AppError("Queued trim captured") })
    queuedTrims("three queued trims on relinked fractional speeds", speeds: [1/3, 2/3], durations: [120, 60],
                steps: [(0, 1), (0, 1), (1, 1)], expected: [124, 62], refused: [0])
    queuedTrims("queued trims switching between speeds one and two", speeds: [1, 2], durations: [120, 60],
                steps: [(0, 2), (1, 2)], expected: [126, 63])
    queuedTrims("queued trims alternating after refused half frames", speeds: [1, 2], durations: [120, 60],
                steps: [(0, 1), (1, 1), (0, 1), (1, 1)], expected: [124, 62], refused: [0, 2])
    queuedTrims("twenty quick trims on a slowed linked clip", speeds: [1/3, 2/3], durations: [900, 450],
                steps: Array(repeating: (0, 2), count: 20), expected: [940, 470])
    queuedTrims("eighty quick trims on a slowed solo clip", speeds: [1/3], durations: [900],
                steps: Array(repeating: (0, 1), count: 80), expected: [980])
    model.engine = nil
    model.landingClips.removeAll()
    var marked = clip("marked", kind: "video", start: 0, end: 4, link: nil)
    marked.originKind = "overlay"
    model.timeline = timeline
    model.timeline?.trackLayout?.clips = [marked]
    model.timelineZoom.pointsPerSecond = 25
    model.clearSelection()
    window.setContentSize(size)
    for theme in ["light", "dark"] {
        window.appearance = NSAppearance(named: theme == "dark" ? .darkAqua : .aqua)
        let host = NSHostingView(rootView: FlexibleTimelineView().environmentObject(model).environment(\.colorScheme, theme == "dark" ? .dark : .light))
        host.frame = NSRect(origin: .zero, size: size)
        window.contentView = host
        for enabled in [true, false] {
            model.timeline?.overlays = [OverlayClip(clipId: "marked", assetId: "take", sourceIn: marked.sourceIn, sourceOut: marked.sourceOut,
                timelineStart: Rational(num: 0, den: rate), duration: Rational(num: 120, den: rate), speed: 1, ownerSectionId: nil, runId: nil,
                effects: ["zoom", "highlight"].map { OverlayEffect(id: $0, kind: $0, inS: 0, outS: 4, rect: [0, 0, 0.5, 0.5], enabled: enabled, staysIn: nil) })]
            guard let bitmap = snapshot(host, "effect-dots-\(theme)-\(enabled)") else { failures.append("no effect dots bitmap"); continue }
            for (kind, x) in [("zoom", 309.0), ("highlight", 322.0)] {
                let actual = color(bitmap, x, 70)
                let filled = actual.map { kind == "zoom" ? $0.blueComponent > 0.75 && $0.redComponent > 0.55 && $0.greenComponent < 0.8 : $0.redComponent > 0.7 && $0.greenComponent > 0.3 && $0.blueComponent < 0.45 } ?? false
                check(filled == enabled, "\(theme): \(kind) dot did not become \(enabled ? "filled" : "hollow")")
            }
        }
    }
    for failure in failures { print("FAIL  \(failure)") }
    if failures.isEmpty {
        print("PASS  track clips, linked selection, trim snapping, pinch zoom, keyboard and menu zoom, timeline height, quick trims, playhead follow with drag and hand-scroll holds, and native track menus")
        print("PASS  Clip panel shows placed video and audio properties, speed presets, links, source audio, fades, and builds the 2× edit; segment narration has no speed presets")
    }
    return failures.isEmpty
}

private final class TrackLookTestHost<Content: View>: NSHostingView<Content> {
    var laidOut = {}
    override func layout() { super.layout(); laidOut() }
}

private final class TrackLookTestWindow: NSWindow {
    override var isKeyWindow: Bool { true }
}
