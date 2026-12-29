#if DEBUG
import AppKit
import SwiftUI

@MainActor
func runTimelineBench(evidence: String) {
    do {
        let environment = ProcessInfo.processInfo.environment
        guard let count = Int(environment["GRAYCUT_BENCH_CLIPS"] ?? "400"), (300...1500).contains(count) else { throw AppError("GRAYCUT_BENCH_CLIPS must be between 300 and 1500") }
        let project = environment["GRAYCUT_BENCH_PROJECT"].map { URL(fileURLWithPath: $0) }
        let profileSeconds = try environment["GRAYCUT_BENCH_PROFILE_S"].map { text -> Double in
            guard let seconds = Double(text), seconds > 0 else { throw AppError("GRAYCUT_BENCH_PROFILE_S must be a positive number") }
            return seconds
        }
        let output = URL(fileURLWithPath: evidence)
        try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
        var rate = 30, frames = 660*rate
        var tracks = (1...6).map { TimelineTrack(id: "v\($0)", kind: "video", name: "V\($0)", muted: false, gainDb: 0, required: $0 == 1) }
            + (1...5).map { TimelineTrack(id: "a\($0)", kind: "audio", name: "A\($0)", muted: false, gainDb: 0) }
        let lanes = ["v1", "a1", "v2", "v3", "v4", "v5", "v6", "a2", "a3", "a4", "a5"]
        let groups = (count+10)/11
        var segments: [Segment] = []
        var clips = (0..<count).map { i -> TrackClip in
            let group = i/11, lane = lanes[i%11], head = i%11 < 2
            let start = group*frames/groups, end = (group+1)*frames/groups
            let gap = group == groups-1 ? 0 : min(30, max(1, (end-start)/10))
            let sourceIn = Rational(num: start, den: rate), sourceOut = Rational(num: end-gap, den: rate)
            let origin = head ? "s\(group)" : "p\(i)"
            if lane == "v1" {
                segments.append(Segment(segId: origin, spanId: nil, kind: "speech", assetId: "take", sourceIn: sourceIn, sourceOut: sourceOut,
                                        timelineStart: sourceIn, duration: Rational(num: end-start-gap, den: rate), confidence: 1,
                                        markers: [], reasons: [], boundarySource: "", alternates: []))
            }
            return TrackClip(id: "c\(i)", originId: origin, originKind: head ? "segment" : "placed", kind: lane.hasPrefix("v") ? "video" : "audio",
                             trackId: lane, assetId: !head && lane.hasPrefix("v") ? "screen" : "take", startFrame: start, durationFrames: end-start-gap, sourceIn: sourceIn, sourceOut: sourceOut,
                             speed: 1, visible: true, opacity: 1, policy: head ? "speech" : lane.hasPrefix("v") ? "screencast" : "source", talkingHead: lane == "v1",
                             linkId: head ? "L\(group)" : nil, suppressed: false)
        }
        var timeline = Timeline(timebase: rate, segments: segments,
                                assets: Dictionary(uniqueKeysWithValues: ["take", "screen"].map {
                                    ($0, AssetInfo(id: $0, path: "/nonexistent/\($0).mp4", filename: "\($0).mp4", width: 1920, height: 1080,
                                                  fps: Rational(num: rate, den: 1), isVfr: false, hasAudio: $0 == "take")) }),
                                sequenceFormat: SequenceFormat(width: 1920, height: 1080, fps: rate))
        timeline.trackLayout = TrackLayout(version: 1, tracks: tracks, clips: clips)
        let screen = MediaEntry(id: "screen", role: "screencast",
                                asset: BrollAsset(id: "screen", path: "/nonexistent/screen.mp4", filename: "screen.mp4", sha256: "", size: 0, mtime: 0,
                                                  durationS: 660, timebase: rate, width: 1920, height: 1080, rFrameRate: "30/1", avgFrameRate: "30/1",
                                                  isVfr: false, hasAudio: false, audioChannels: 0, audioSampleRate: 0, rotation: 0, wavPath: "", isExternal: false),
                                readiness: "ready", progress: 1, available: true, usageCount: 0)
        let waveform = Waveform(rate: 20, peaks: (0..<13200).map { 0.25+0.7*abs(sin(Double($0)*0.37)) }, regions: [])
        var media = [screen], waveforms = ["take": waveform]
        var size = NSSize(width: 1500, height: 265)
        if let project {
            func read<T: Decodable>(_ type: T.Type, _ url: URL) throws -> T { try EngineClient.decoder().decode(type, from: Data(contentsOf: url)) }
            timeline = try read(Timeline.self, project.appendingPathComponent("timeline.json"))
            media = try read(BrollMediaReply.self, project.appendingPathComponent("media.json")).media
            waveforms = Dictionary(uniqueKeysWithValues: try FileManager.default.contentsOfDirectory(at: project.appendingPathComponent("waveforms"), includingPropertiesForKeys: nil)
                .filter { $0.pathExtension == "json" }.map { ($0.deletingPathExtension().lastPathComponent, try read(Waveform.self, $0)) })
            guard let layout = timeline.trackLayout, !layout.clips.isEmpty else { throw AppError("The project has no clips") }
            (tracks, clips, rate) = (layout.tracks, layout.clips, timeline.timebase)
            frames = clips.map { $0.startFrame+$0.durationFrames }.max()!
            size = NSSize(width: 1700, height: 31+56*tracks.count)
        }
        let window = NSWindow(contentRect: NSRect(origin: NSPoint(x: -6000, y: -6000), size: size), styleMask: .borderless, backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.appearance = NSAppearance(named: .aqua)
        defer { window.orderOut(nil); window.contentView = nil }
        func evaluations() -> Int {
            let view = FlexibleTimelineView.self
            return view.benchBodyEvaluations+view.benchInputEvaluations+view.benchClipViewEvaluations+view.benchFilmstripEvaluations
        }
        func tick(_ host: NSView) {
            RunLoop.main.run(until: Date().addingTimeInterval(0.0001))
            host.layoutSubtreeIfNeeded()
        }
        func settle(_ host: NSView, source: BenchFilmstripSource, pictures: Bool = true) throws {
            let deadline = ProcessInfo.processInfo.systemUptime+(project == nil ? 5 : 300)
            var quiet = 0
            while quiet < 2 {
                let before = evaluations()
                tick(host)
                quiet = before == evaluations() && !host.needsLayout && model?.timelineZoom.anchor?.zoomWaiting != true && (!pictures || source.pending == 0) ? quiet+1 : 0
                if ProcessInfo.processInfo.systemUptime > deadline { throw AppError("Host layout did not settle") }
            }
        }
        func drain() { RunLoop.main.run(until: Date().addingTimeInterval(0.05)) }
        func median(_ values: [Double]) -> Double {
            let sorted = values.sorted()
            return (sorted[(sorted.count-1)/2]+sorted[sorted.count/2])/2
        }
        func scrollViews(_ view: NSView) -> [NSScrollView] { ((view as? NSScrollView).map { [$0] } ?? []) + view.subviews.flatMap(scrollViews) }
        func catcher(_ view: NSView) -> Bool { view is ScrollZoomCatcher.PassthroughView || view.subviews.contains(where: catcher) }
        let pictureClips = clips.filter { $0.kind == "video" && FilmstripLayout.showsPictures(width: max(4, Double($0.durationFrames)/Double(rate)*25-2)) }
        var samples: [String: [Double]] = [:]
        var model: AppModel!
        var host: NSView!
        let warm = BenchFilmstripSource(delay: 0.005, held: false, real: project != nil)
        func freshModel() -> AppModel {
            let model = AppModel()
            model.mediaEntries = media
            model.waveforms = waveforms
            model.phase = .review
            model.timelineZoom.pointsPerSecond = 25
            return model
        }
        func freshHost(_ model: AppModel, source: BenchFilmstripSource) -> NSView {
            let fresh = NSHostingView(rootView: FlexibleTimelineView().environmentObject(model).environment(\.colorScheme, .light)
                .environment(\.filmstripSource, source))
            fresh.frame = NSRect(origin: .zero, size: size)
            window.contentView = fresh
            window.orderFront(nil)
            return fresh
        }
        var pictureCounts: [String: Double] = [:]
        func pictures(_ name: String, _ action: () -> Void) throws {
            let before = warm.distinct
            let start = ProcessInfo.processInfo.systemUptime
            action()
            try settle(host, source: warm)
            samples["pictures_\(name)_ms"] = [(ProcessInfo.processInfo.systemUptime-start)*1000]
            let asked = warm.distinct
            drain()
            var decoded: Int?
            Task { decoded = await FilmstripLoader.shared.decodeCount }
            while decoded == nil { drain() }
            guard asked > before, warm.distinct == asked, warm.delivered == warm.requested, decoded == asked else {
                throw AppError("Pictures (\(name)): asked \(asked-before), later \(warm.distinct-asked), arrived \(warm.delivered) of \(warm.requested), decoded \(decoded!) of \(asked)")
            }
            pictureCounts["pictures_\(name)_count"] = Double(asked-before)
        }
        if project != nil || profileSeconds != nil {
            model = freshModel()
            let open = {
                model.timeline = timeline
                host = freshHost(model, source: warm)
            }
            if project == nil { open() } else { try pictures("open", open) }
            try settle(host, source: warm)
        }
        if let profileSeconds {
            guard let strip = scrollViews(host).last(where: catcher), let anchor = model.timelineZoom.anchor else { throw AppError("The profile host has no timeline strip") }
            func round() throws {
                for step in 0..<40 {
                    anchor.applyZoom(by: step < 20 ? 1.05 : 1/1.05, at: strip.contentView.bounds.width/2)
                    try settle(host, source: warm)
                }
            }
            try round()
            print("PROFILE start pid \(ProcessInfo.processInfo.processIdentifier)")
            fflush(stdout)
            let end = ProcessInfo.processInfo.systemUptime+profileSeconds
            var steps = 0
            while ProcessInfo.processInfo.systemUptime < end { try round(); steps += 40 }
            print("PROFILE steps: \(steps)")
            return
        }
        if project != nil { try pictures("fit") { model.timelineZoom.pointsPerSecond = model.timelineZoom.range.lowerBound } }
        for pass in 0..<23 {
            window.contentView = nil
            host = nil
            model = freshModel()
            let before = FlexibleTimelineView.benchBodyEvaluations
            let start = ProcessInfo.processInfo.systemUptime
            model.timeline = timeline
            let fresh = freshHost(model, source: warm)
            try settle(fresh, source: warm)
            let elapsed = (ProcessInfo.processInfo.systemUptime-start)*1000
            guard FlexibleTimelineView.benchBodyEvaluations > before else { throw AppError("Fresh host did not evaluate the timeline") }
            if pass >= 3 { samples["first_render_ms", default: []].append(elapsed) }
            host = fresh
        }
        guard pictureClips.isEmpty || warm.requested > 0 else { throw AppError("The filmstrip asked for no pictures") }
        guard let strip = scrollViews(host).last(where: catcher), strip.contentView.bounds.width > 0,
              (strip.documentView?.frame.width ?? 0) > strip.contentView.bounds.width*2,
              model.timelineZoom.pointsPerSecond == 25 else { throw AppError("Timeline strip or zoom is incorrect") }
        let index = clips.indices.min { abs(clips[$0].startFrame-frames/2) < abs(clips[$1].startFrame-frames/2) }!
        let actions: [(String, String?, (Int) -> Void)] = [
            ("clip_change_ms", "body_evals_per_clip_change", { _ in model.timeline?.trackLayout?.clips[index].startFrame += 1 }),
            ("unrelated_publish_ms", "body_evals_per_unrelated_publish", { model.stage = "bench \($0)" }),
            ("scroll_ms", nil, {
                strip.contentView.scroll(to: NSPoint(x: $0.isMultiple(of: 2) ? strip.contentView.bounds.width : 0, y: 0))
                strip.reflectScrolledClipView(strip.contentView)
            }),
        ]
        for (metric, evals, action) in actions {
            var requested = 0
            for pass in 0..<23 {
                if pass == 3 { drain(); requested = warm.requested }
                let before = FlexibleTimelineView.benchBodyEvaluations
                let beforeInputs = FlexibleTimelineView.benchInputEvaluations
                let start = ProcessInfo.processInfo.systemUptime
                action(pass)
                try settle(host, source: warm)
                if evals != nil, FlexibleTimelineView.benchInputEvaluations == beforeInputs { throw AppError("Publish did not reach the timeline inputs") }
                if metric == "clip_change_ms", FlexibleTimelineView.benchBodyEvaluations == before { throw AppError("Clip change did not evaluate the timeline") }
                guard pass >= 3 else { continue }
                samples[metric, default: []].append((ProcessInfo.processInfo.systemUptime-start)*1000)
                if let evals { samples[evals, default: []].append(Double(FlexibleTimelineView.benchBodyEvaluations-before)) }
            }
            drain()
            if metric == "scroll_ms" { samples["pictures_requested_per_scroll"] = [Double(warm.requested-requested)/20] }
        }
        guard model.timeline?.trackLayout?.clips.count == clips.count,
              model.timeline?.trackLayout?.clips[index].startFrame == clips[index].startFrame+23,
              abs(strip.contentView.bounds.origin.x-strip.contentView.bounds.width) < 1 else { throw AppError("Bench mutations did not land") }
        func zoomIn(_ host: NSView, metric: String?, from base: Double = 25) throws {
            guard let strip = scrollViews(host).last(where: catcher) else { throw AppError("The zoom host has no timeline strip") }
            if model.timelineZoom.pointsPerSecond != base { model.timelineZoom.pointsPerSecond = base }
            try settle(host, source: warm)
            strip.contentView.scroll(to: .zero)
            strip.reflectScrolledClipView(strip.contentView)
            try settle(host, source: warm)
            drain()
            for pass in 0..<23 {
                let before = FlexibleTimelineView.benchBodyEvaluations, width = strip.documentView?.frame.width ?? 0
                let level = base*pow(1.05, Double(pass+1))
                let start = ProcessInfo.processInfo.systemUptime
                model.timelineZoom.pointsPerSecond = level
                try settle(host, source: warm)
                let elapsed = (ProcessInfo.processInfo.systemUptime-start)*1000
                guard FlexibleTimelineView.benchBodyEvaluations > before, model.timelineZoom.pointsPerSecond == level,
                      strip.documentView?.frame.width ?? 0 > width else { throw AppError("Zooming did not redraw the timeline") }
                if let metric, pass >= 3 { samples[metric, default: []].append(elapsed) }
            }
            drain()
        }
        if project != nil { try zoomIn(host, metric: nil) }
        let requestedBeforeZoom = warm.requested
        try zoomIn(host, metric: "zoom_ms")
        samples["pictures_requested_per_zoom"] = [Double(warm.requested-requestedBeforeZoom)/23]
        model = freshModel()
        model.timeline = timeline
        let rezoomed = freshHost(model, source: warm)
        try settle(rezoomed, source: warm)
        try zoomIn(rezoomed, metric: "zoom_warm_ms")
        func cpuMs() -> Double { Double(clock_gettime_nsec_np(CLOCK_THREAD_CPUTIME_ID))/1e6 }
        func burst(from level: Double, suffix: String = "") throws {
            guard let strip = scrollViews(rezoomed).last(where: catcher), let anchor = model.timelineZoom.anchor else { throw AppError("The burst host has no timeline strip") }
            let zoom = model.timelineZoom, lane = strip.contentView.bounds.width
            zoom.pointsPerSecond = level
            try settle(rezoomed, source: warm)
            strip.contentView.scroll(to: NSPoint(x: max(0, (Double(frames)/Double(rate)*level-lane)/2), y: 0))
            strip.reflectScrolledClipView(strip.contentView)
            try settle(rezoomed, source: warm)
            let origin = strip.contentView.bounds.minX
            for pass in 0..<6 {
                for (name, factor) in [("in", 1.02), ("out", 1/1.02)] {
                    drain()
                    let target = zoom.pointsPerSecond*pow(factor, 60), before = FlexibleTimelineView.benchBodyEvaluations
                    let start = ProcessInfo.processInfo.systemUptime
                    var worst = 0.0, taken = start, cpu: [Double] = []
                    for event in 0..<60 {
                        let due = start+Double(event)/120
                        while ProcessInfo.processInfo.systemUptime < due { RunLoop.main.run(until: Date().addingTimeInterval(due-ProcessInfo.processInfo.systemUptime)) }
                        cpu.append(cpuMs())
                        anchor.queueZoom(by: factor, at: lane/2)
                        tick(rezoomed)
                        worst = max(worst, (ProcessInfo.processInfo.systemUptime-taken)*1000)
                        taken = ProcessInfo.processInfo.systemUptime
                    }
                    try settle(rezoomed, source: warm)
                    cpu.append(cpuMs())
                    let elapsed = (ProcessInfo.processInfo.systemUptime-start)*1000
                    guard abs(zoom.pointsPerSecond/target-1) < 0.005 else { throw AppError("The burst \(name) ended at zoom \(zoom.pointsPerSecond), not \(target)") }
                    let layouts = (FlexibleTimelineView.benchBodyEvaluations-before)/(tracks.count+1)
                    guard layouts <= 10 else { throw AppError("The burst \(name) laid the timeline out \(layouts) times for 60 events") }
                    guard pass > 0 else { continue }
                    samples["zoom_burst_\(name)_ms\(suffix)", default: []].append(elapsed)
                    samples["zoom_burst_\(name)_lag_ms\(suffix)", default: []].append(elapsed-59.0/120*1000)
                    samples["zoom_burst_layouts\(suffix)", default: []].append(Double(FlexibleTimelineView.benchBodyEvaluations-before))
                    samples["zoom_burst_worst_step_ms\(suffix)", default: []].append(worst)
                    samples["zoom_burst_cpu_ms\(suffix)", default: []].append(cpu[60]-cpu[0])
                    samples["zoom_burst_event_cpu_ms\(suffix)", default: []] += zip(cpu.dropFirst(), cpu).map(-)
                }
                let now = strip.contentView.bounds.minX
                guard abs(zoom.pointsPerSecond/level-1) < 0.005, abs(now-origin) < 0.005*lane else {
                    throw AppError("The burst pair ended at zoom \(zoom.pointsPerSecond) and scroll \(now), not \(level) and \(origin)")
                }
            }
            let events = samples["zoom_burst_event_cpu_ms\(suffix)"]!.sorted()
            samples["zoom_burst_event_cpu_p95_ms\(suffix)"] = [events[events.count*95/100]]
            samples["zoom_burst_events_over_16_ms\(suffix)"] = [Double(events.filter { $0 > 16 }.count)]
        }
        try burst(from: 25)
        if project != nil {
            model.timelineZoom.pointsPerSecond = model.timelineZoom.range.lowerBound
            try settle(rezoomed, source: warm)
            // Hiding the scroll bar widens the lane, so fit moves once.
            let fit = model.timelineZoom.pointsPerSecond
            try zoomIn(rezoomed, metric: nil, from: fit)
            try zoomIn(rezoomed, metric: "zoom_fit_ms", from: fit)
            try burst(from: fit, suffix: "_fit")
        }
        func moves() throws {
            guard let strip = scrollViews(rezoomed).last(where: catcher), let content = strip.documentView else { throw AppError("The move host has no timeline strip") }
            let lane = strip.contentView.bounds.width, end = Double(frames)/Double(rate)*25
            func scroll(_ x: Double) {
                strip.contentView.scroll(to: NSPoint(x: x, y: 0))
                strip.reflectScrolledClipView(strip.contentView)
            }
            func timed(_ metric: String?, _ action: () -> Void) throws {
                let start = clock_gettime_nsec_np(CLOCK_THREAD_CPUTIME_ID)
                action()
                try settle(rezoomed, source: warm)
                if let metric { samples[metric, default: []].append(Double(clock_gettime_nsec_np(CLOCK_THREAD_CPUTIME_ID)-start)/1_000_000) }
            }
            var requests: [[String: Any]] = []
            model.engine = EngineClient(requestHandler: { method, params in
                if method == "edits.apply", let op = params?["op"] as? [String: Any] { await MainActor.run { requests.append(op) } }
                throw AppError("The bench keeps no edits")
            })
            model.timelineZoom.pointsPerSecond = 25
            try settle(rezoomed, source: warm)
            for x in stride(from: 0, to: content.frame.width, by: lane) { try timed(nil) { scroll(x) } }
            try timed(nil) { scroll(0) }
            drain()
            let requested = warm.requested
            var built = 0
            for x in stride(from: 20, through: min(4*lane, content.frame.width-lane), by: 20) {
                let before = FlexibleTimelineView.benchClipViewEvaluations
                try timed("pan_step_cpu_ms") { scroll(x) }
                built = max(built, FlexibleTimelineView.benchClipViewEvaluations-before)
                guard abs(strip.contentView.bounds.minX-x) < 1 else { throw AppError("Panning to \(x) ended at \(strip.contentView.bounds.minX)") }
            }
            guard built > 0 else { throw AppError("Panning built no clip view") }
            samples["pan_worst_cpu_ms"] = [samples["pan_step_cpu_ms"]!.max()!]
            samples["pan_total_cpu_ms"] = [samples["pan_step_cpu_ms"]!.reduce(0, +)]
            samples["pan_worst_clips_built"] = [Double(built)]

            try timed(nil) { scroll(0); model.isPlaying = true }
            for _ in 0..<12 {
                if strip.contentView.bounds.maxX > end-lane { try timed(nil) { model.playheadS = 0 } }
                let before = strip.contentView.bounds.minX
                try timed("page_turn_cpu_ms") { model.playheadS = (strip.contentView.bounds.maxX+1)/25 }
                guard strip.contentView.bounds.minX > before+lane/2 else { throw AppError("Playback did not turn the page at \(before)") }
            }
            model.isPlaying = false
            guard warm.requested == requested else { throw AppError("Panning or playing asked for \(warm.requested-requested) pictures again") }

            try timed(nil) { scroll((end-lane)/2) }
            let shown = content.visibleRect
            func drag(_ metric: String, from start: NSPoint, by step: NSSize, holding flags: NSEvent.ModifierFlags = [], landed: () -> Bool) throws {
                model.clearSelection()
                requests = []
                try settle(rezoomed, source: warm)
                // The view reads the keyboard, which a synthetic event does not change.
                let getter = class_getClassMethod(NSEvent.self, NSSelectorFromString("modifierFlags"))!
                let held: @convention(block) (AnyObject) -> UInt = { _ in flags.rawValue }
                let original = method_setImplementation(getter, imp_implementationWithBlock(held))
                defer { method_setImplementation(getter, original) }
                func send(_ type: NSEvent.EventType, _ move: Int) {
                    let point = NSPoint(x: start.x+step.width*Double(move), y: start.y+step.height*Double(move))
                    window.sendEvent(NSEvent.mouseEvent(with: type, location: content.convert(point, to: nil), modifierFlags: flags, timestamp: ProcessInfo.processInfo.systemUptime,
                                                        windowNumber: window.windowNumber, context: nil, eventNumber: 0, clickCount: 1, pressure: type == .leftMouseUp ? 0 : 1)!)
                }
                let band = content.convert(NSRect(x: shown.minX, y: start.y-25, width: lane, height: 50), to: rezoomed)
                var drawn: Set<Data> = []
                send(.leftMouseDown, 0)
                for move in 1...30 {
                    try timed(move > 3 ? metric : nil) { send(.leftMouseDragged, move) }
                    guard move > 3, let bitmap = rezoomed.bitmapImageRepForCachingDisplay(in: band) else { continue }
                    rezoomed.cacheDisplay(in: band, to: bitmap)
                    drawn.insert(Data(bytes: bitmap.bitmapData!, count: bitmap.bytesPerRow*bitmap.pixelsHigh))
                }
                send(.leftMouseUp, 30)
                let deadline = ProcessInfo.processInfo.systemUptime+5
                while !landed() || !model.landingClips.isEmpty {
                    guard ProcessInfo.processInfo.systemUptime < deadline else { throw AppError("The \(metric) drop sent \(requests) and selected \(model.selectedClipIDs.count) clips") }
                    drain()
                }
                guard drawn.count > 13 else { throw AppError("27 sampled moves of \(metric) drew \(drawn.count) different pictures") }
            }
            let scale = 25/Double(rate)
            var top = 26.0
            let rows = tracks.filter { $0.kind == "video" }.reversed().map { track in
                let height = timelineRowHeight(kind: track.kind, code: model.trackCode(track.id))
                defer { top += height }
                return (id: track.id, rect: NSRect(x: shown.minX, y: top, width: lane, height: height))
            }.filter { shown.contains($0.rect) }.reversed()
            func inLane(_ id: String) -> [ClosedRange<Double>] {
                clips.filter { $0.trackId == id }.map { Double($0.startFrame)*scale...Double($0.startFrame+$0.durationFrames)*scale }.sorted { $0.lowerBound < $1.lowerBound }
            }
            guard let (row, clip) = rows.lazy.compactMap({ row in inLane(row.id).first { $0.lowerBound > shown.minX && $0.upperBound < shown.maxX && $0.upperBound-$0.lowerBound > 100 }.map { (row, $0) } }).first,
                  let free = rows.lazy.compactMap({ row in
                      let taken = inLane(row.id)
                      return stride(from: shown.minX+10, to: shown.midX, by: 5).first { x in !taken.contains { $0.overlaps(x-5...x+5) } }.map { NSPoint(x: $0, y: row.rect.midY) }
                  }).first else { throw AppError("The middle of the strip has no clip to drag or no free lane space") }
            let grip = NSPoint(x: (clip.lowerBound+clip.upperBound)/2, y: row.rect.midY+8)
            func sent(_ action: String, _ mode: String? = nil) -> Bool { requests.count == 1 && requests[0]["action"] as? String == action && requests[0]["mode"] as? String == mode }
            try drag("drag_move_cpu_ms", from: grip, by: NSSize(width: 7, height: 0)) { sent("move_clips", "overwrite") }
            try drag("drag_insert_cpu_ms", from: grip, by: NSSize(width: 7, height: 0), holding: .command) { sent("move_clips", "insert") }
            try drag("drag_trim_cpu_ms", from: NSPoint(x: clip.upperBound-4, y: grip.y), by: NSSize(width: -3, height: 0)) { sent("trim") }
            try drag("drag_box_cpu_ms", from: free, by: NSSize(width: 10, height: 1.5)) { requests.isEmpty && !model.selectedClipIDs.isEmpty }
            model.clearSelection()

            try timed(nil) { model.timelineZoom.pointsPerSecond = 60 }
            for pass in 0..<9 {
                drain()
                let width = content.frame.width, requested = warm.requested
                try timed(pass > 0 ? "ruler_zoom_cpu_ms" : nil) { model.timelineZoom.pointsPerSecond = 66 }
                guard content.frame.width > width, pass == 0 || warm.requested == requested else { throw AppError("The ruler zoom did not land or asked for pictures") }
                try timed(nil) { model.timelineZoom.pointsPerSecond = 60 }
            }
        }
        try moves()
        window.contentView = nil
        var arrivals: [String: Double] = [:]
        if project == nil, !pictureClips.isEmpty {
            let cold = BenchFilmstripSource(delay: 0.005, held: true)
            let coldModel = freshModel()
            coldModel.timeline = timeline
            let coldHost = freshHost(coldModel, source: cold)
            try settle(coldHost, source: cold, pictures: false)
            drain()
            guard cold.pending > 0 else { throw AppError("The cold filmstrips asked for no pictures") }
            let timelineBefore = FlexibleTimelineView.benchBodyEvaluations+FlexibleTimelineView.benchInputEvaluations
            let clipViewsBefore = FlexibleTimelineView.benchClipViewEvaluations
            let filmstripsBefore = FlexibleTimelineView.benchFilmstripEvaluations
            cold.release()
            try settle(coldHost, source: cold)
            let arrived = cold.delivered
            guard arrived > 0, arrived == cold.requested else { throw AppError("\(arrived) of \(cold.requested) pictures arrived") }
            arrivals.merge([
                "timeline_evals_per_picture_arrival": Double(FlexibleTimelineView.benchBodyEvaluations+FlexibleTimelineView.benchInputEvaluations-timelineBefore)/Double(arrived),
                "clip_view_evals_per_picture_arrival": Double(FlexibleTimelineView.benchClipViewEvaluations-clipViewsBefore)/Double(arrived),
                "filmstrip_evals_per_picture_arrival": Double(FlexibleTimelineView.benchFilmstripEvaluations-filmstripsBefore)/Double(arrived),
                "pictures_requested_cold": Double(cold.requested),
            ]) { first, _ in first }
            for (name, value) in arrivals.sorted(by: { $0.key < $1.key }) { print("\(name): \(String(format: "%.3f", value))") }
            guard arrivals["timeline_evals_per_picture_arrival"] == 0 else { throw AppError("A picture arrival evaluated the timeline: \(arrivals)") }
            guard arrivals["clip_view_evals_per_picture_arrival"] == 0 else { throw AppError("A picture arrival evaluated a clip view: \(arrivals)") }
            guard arrivals["filmstrip_evals_per_picture_arrival"]! <= 1 else { throw AppError("A picture arrival evaluated more than one filmstrip: \(arrivals)") }
            func zoomCold(_ level: Double) throws {
                coldModel.timelineZoom.pointsPerSecond = level
                try settle(coldHost, source: cold)
                drain()
            }
            for level in [20.0, 15, 10] {
                try zoomCold(level)
                let seen = pictureClips.filter { Double($0.startFrame)/Double(rate)*level < 2*size.width }.count
                guard cold.requested <= seen else { throw AppError("\(seen) clips asked for \(cold.requested) pictures at zoom \(level)") }
            }
            let seenRequests = cold.requested
            for level in [15.0, 25, 60, 100] { try zoomCold(level) }
            guard cold.requested == seenRequests else { throw AppError("Zooming in asked for \(cold.requested-seenRequests) pictures again") }
        }
        guard samples["pictures_requested_per_zoom"] == [0], samples["pictures_requested_per_scroll"] == [0] else { throw AppError("Zooming in or scrolling back asked for pictures again: \(samples["pictures_requested_per_zoom"]!) \(samples["pictures_requested_per_scroll"]!)") }
        let method = "Monotonic wall clock through 0.1 ms main-run-loop ticks and layoutSubtreeIfNeeded, ending after two ticks without input or body evaluation or pending host layout. Each publish must evaluate the inputs, and each clip change must evaluate the timeline. First render uses a fresh model and host per sample in a warm process. Zoom in by 5% per pass from the start of the strip; zoom_ms includes the stand-in source's 5 ms per new picture, and zoom_warm_ms repeats the same levels on a fresh host with every picture ready. A burst sends 60 zoom events 1/120 s apart into the scroll catcher's event queue, with one display pass each, and settles after the last waiting event is applied, which includes the 0.12 s rest before the sharp layout; its worst step is the longest time between taking in two events, its event CPU is the main thread's CPU time from one event to the next (the last one to the end of the settle), and one timeline layout counts once for the timeline and once per track. The pan, page turn, drag and ruler measures are main-thread CPU time per step at zoom 25 with every picture ready: 20 pt scroll steps over up to four lanes, page turns during playback, and 27 of 30 synthetic mouse moves per drag; the ruler measure zooms from 60 to 66. After each sampled mouse move the window is drawn outside the clock to prove that the drag changed it."
            + (project == nil ? "" : " Project mode uses the real picture loader and loads every picture before the zoom measures; the cold stand-in picture checks are skipped.")
        var report: [String: Any] = ["clips": clips.count, "tracks": tracks.count, "zoom": 25, "runs": 20, "warmup_runs": 3, "method": method, "samples": samples]
            .merging(arrivals.merging(pictureCounts) { first, _ in first }) { first, _ in first }
        if let project { report["project"] = project.path }
        for (name, value) in pictureCounts.sorted(by: { $0.key < $1.key }) { print("\(name): \(Int(value))") }
        let burstMetrics = ["zoom_burst_in_ms", "zoom_burst_out_ms", "zoom_burst_in_lag_ms", "zoom_burst_out_lag_ms", "zoom_burst_layouts", "zoom_burst_worst_step_ms",
                            "zoom_burst_cpu_ms", "zoom_burst_event_cpu_ms", "zoom_burst_event_cpu_p95_ms", "zoom_burst_events_over_16_ms"]
        let metrics = ["first_render_ms", "clip_change_ms", "unrelated_publish_ms", "scroll_ms", "zoom_ms", "zoom_warm_ms", "pictures_requested_per_zoom", "pictures_requested_per_scroll", "body_evals_per_clip_change", "body_evals_per_unrelated_publish"] + burstMetrics
            + ["pan_step_cpu_ms", "pan_worst_cpu_ms", "pan_total_cpu_ms", "pan_worst_clips_built", "page_turn_cpu_ms",
               "drag_move_cpu_ms", "drag_trim_cpu_ms", "drag_box_cpu_ms", "drag_insert_cpu_ms", "ruler_zoom_cpu_ms"]
            + (project == nil ? [] : ["pictures_open_ms", "pictures_fit_ms", "zoom_fit_ms"] + burstMetrics.map { $0+"_fit" })
        for name in metrics {
            let value = median(samples[name]!)
            report[name] = value
            print("\(name): \(String(format: "%.3f", value))")
        }
        try JSONSerialization.data(withJSONObject: report, options: [.prettyPrinted, .sortedKeys]).write(to: output.appendingPathComponent("timeline-bench.json"), options: .atomic)
        print("clips: \(clips.count), tracks: \(tracks.count), zoom: 25; \(method)")
        if let baseline = environment["GRAYCUT_BENCH_BASELINE"] {
            let before = try JSONSerialization.jsonObject(with: Data(contentsOf: URL(fileURLWithPath: baseline))) as? [String: Any] ?? [:]
            var worse: [String] = []
            for name in metrics {
                guard let old = before[name] as? Double, let new = report[name] as? Double else { throw AppError("The baseline has no \(name)") }
                let change = old == 0 ? (new == 0 ? 0 : 100) : (new-old)/old*100
                print("compare \(name): before \(String(format: "%.3f", old)) after \(String(format: "%.3f", new)) (\(String(format: "%+.1f", change))%)")
                if name.contains("_ms") ? new > old*1.2 && new-old > 0.5 : new > old { worse.append(name) }
            }
            guard worse.isEmpty else { throw AppError("Worse than the baseline: \(worse.joined(separator: ", "))") }
        }
        print("PASS  timeline bench with filmstrips")
    } catch {
        print("FAIL  timeline bench: \(error)")
        exit(1)
    }
}

private final class BenchFilmstripSource: FilmstripSource, @unchecked Sendable {
    private static let image = CGContext(data: nil, width: 128, height: 72, bitsPerComponent: 8, bytesPerRow: 0, space: CGColorSpaceCreateDeviceRGB(),
                                         bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)!.makeImage()!
    private let lock = NSLock()
    private let delay: Double
    private let real: Bool
    private var held: Bool
    private var waiting: [CheckedContinuation<Void, Never>] = []
    private var keys: Set<String> = []
    private var asked: Set<String> = []
    private var counts = (requested: 0, delivered: 0, pending: 0)

    init(delay: Double, held: Bool, real: Bool = false) {
        self.real = real
        self.delay = delay
        self.held = held
    }

    private func locked<T>(_ body: () -> T) -> T {
        lock.lock()
        defer { lock.unlock() }
        return body()
    }

    var requested: Int { locked { counts.requested } }
    var distinct: Int { locked { asked.count } }
    var delivered: Int { locked { counts.delivered } }
    var pending: Int { locked { counts.pending } }

    func release() {
        let resumed = locked { () -> [CheckedContinuation<Void, Never>] in
            held = false
            defer { waiting = [] }
            return waiting
        }
        resumed.forEach { $0.resume() }
    }

    func ready(path: String, second: Double) -> CGImage? {
        real ? FilmstripLoader.shared.ready(path: path, second: second) : locked { keys.contains("\(path) @\(second)") ? Self.image : nil }
    }

    func picture(path: String, second: Double) async -> CGImage? {
        if let hit = ready(path: path, second: second) { return hit }
        await withCheckedContinuation { continuation in
            let wait = locked { () -> Bool in
                asked.insert("\(path) @\(second)")
                counts.requested += 1
                counts.pending += 1
                if held { waiting.append(continuation) }
                return held
            }
            if !wait { continuation.resume() }
        }
        var image: CGImage? = Self.image
        if real { image = await FilmstripLoader.shared.picture(path: path, second: second) }
        else { try? await Task.sleep(nanoseconds: UInt64(delay*1_000_000_000)) }
        let arrived = image != nil
        locked {
            keys.insert("\(path) @\(second)")
            counts.delivered += arrived ? 1 : 0
            counts.pending -= 1
        }
        return image
    }
}
#endif
