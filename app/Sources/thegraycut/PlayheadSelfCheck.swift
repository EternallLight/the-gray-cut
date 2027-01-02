#if DEBUG
import AppKit
import AVFoundation
import Combine
import SwiftUI

private final class ScrubPlayer: AVPlayer {
    var sent: [[Double]] = []
    var held: [(Bool) -> Void] = []

    override func seek(to time: CMTime, toleranceBefore: CMTime, toleranceAfter: CMTime,
                       completionHandler: @escaping @Sendable (Bool) -> Void) {
        sent.append([time.seconds, toleranceBefore.seconds, toleranceAfter.seconds])
        guard currentItem != nil else { held.append(completionHandler); return }
        super.seek(to: time, toleranceBefore: toleranceBefore, toleranceAfter: toleranceAfter, completionHandler: completionHandler)
    }
}

private func playheadTimeline(_ file: URL, size: CGSize, fps: Rational, trackIDs: [String], clips: Int, frames: Int) -> Timeline {
    let rate = Int(fps.seconds.rounded())
    let tracks = trackIDs.map { TimelineTrack(id: $0, kind: "video", name: $0, muted: false, gainDb: 0) }
    var timeline = Timeline(timebase: rate, segments: [],
                            assets: ["source": AssetInfo(id: "source", path: file.path, filename: file.lastPathComponent, width: Int(size.width),
                                                         height: Int(size.height), fps: fps, isVfr: false, hasAudio: false)],
                            sequenceFormat: SequenceFormat(width: Int(size.width), height: Int(size.height), fps: rate))
    timeline.trackLayout = TrackLayout(version: 1, tracks: tracks, clips: tracks.flatMap { track in
        (0..<clips).map { i in
            TrackClip(id: "\(track.id)-\(i)", originId: "\(track.id)-\(i)", originKind: "placed", kind: "video", trackId: track.id,
                      assetId: "source", startFrame: i*frames, durationFrames: frames, sourceIn: Rational(num: 0, den: rate),
                      sourceOut: Rational(num: frames, den: rate), speed: 1, visible: true, opacity: 1, policy: "source",
                      talkingHead: false, suppressed: false)
        }
    })
    return timeline
}

@MainActor
private func openPlayhead(_ timeline: Timeline, player: @escaping (AVPlayerItem) -> AVPlayer = { AVPlayer(playerItem: $0) }) async throws -> AppModel {
    let model = AppModel()
    model.playerFactory = player
    let owner = EngineClient(requestHandler: { method, _ in throw AppError("Stubbed request: \(method)") })
    model.engine = owner
    try await model.buildReview(timeline: timeline, spans: [],
        summary: AlignSummary(takes: 1, sentences: 0, segments: 0, spansCovered: 0, spansUncovered: 0, flaggedSegments: 0, seconds: 60),
        using: owner)
    model.player?.isMuted = true
    return model
}

@MainActor
private func checkScrubRules(_ timeline: Timeline, check: (Bool, String) -> Void) async throws {
    let player = ScrubPlayer()
    let model = try await openPlayhead(timeline) { _ in player }
    defer { model.teardown() }
    func move(_ s: Double, scrubbing: Bool = true) {
        model.seek(toSeconds: s, scrubbing: scrubbing)
        check(model.playheadS == s, "The playhead is at \(model.playheadS) and the pointer at \(s)")
    }
    func land() async throws {
        check(player.held.count == 1, "\(player.held.count) seeks ran at the same time")
        player.held.removeFirst()(true)
        try await Task.sleep(nanoseconds: 20_000_000)
    }
    func settle(_ name: String, _ expected: [[Double]]) async throws {
        while !player.held.isEmpty { try await land() }
        check(player.sent == expected, "\(name): sent \(player.sent) instead of \(expected)")
        player.sent = []
    }
    try await settle("open", [[0, 0, 0]])

    move(10); move(10)
    try await settle("click", [[10, 0, 0]])
    move(10)
    try await settle("late mouse up", [])

    move(20, scrubbing: false)
    try await settle("one jump", [[20, 0, 0]])

    for s in [30.0, 31, 32] { move(s, scrubbing: false) }
    try await land()
    for s in [33.0, 34, 35] { move(s, scrubbing: false) }
    try await settle("held arrow key", [[30, 0, 0], [32, 0, 0], [35, 0, 0]])

    move(50); move(49.75); move(49.5)
    try await land()
    move(49.25)
    try await land()
    move(45); move(40)
    try await land()
    move(42)
    try await settle("drag", [[50, 0, 0], [49.5, 0.5, 0.5], [49.25, 0.25, 0.25], [40, 2, 2], [42, 2, 2], [42, 0, 0]])

    move(30); move(29)
    try await land()
    move(10, scrubbing: false)
    try await settle("jump during a drag", [[30, 0, 0], [29, 1, 1], [10, 0, 0]])

    move(50); move(49)
    try await land()
    move(48)
    model.showSequence(model.captureSequence())
    player.held.removeFirst()(false)
    try await Task.sleep(nanoseconds: 20_000_000)
    move(40)
    try await settle("shown again during a drag", [[50, 0, 0], [49, 1, 1], [48, 0, 0], [40, 2, 2], [40, 0, 0]])
}

@MainActor
private func checkScrubPlayer(_ timeline: Timeline, check: (Bool, String) -> Void) async throws {
    let model = try await openPlayhead(timeline) { ScrubPlayer(playerItem: $0) }
    defer { model.teardown() }
    guard let player = model.player as? ScrubPlayer else { throw AppError("The scrub check has no player") }
    func quiet() async throws {
        var sent = -1
        while sent != player.sent.count || player.currentItem?.status != .readyToPlay {
            sent = player.sent.count
            try await Task.sleep(nanoseconds: 300_000_000)
        }
    }
    func arrived(_ name: String, at s: Double) {
        check(abs(player.currentTime().seconds-s) <= 1.0/600 && abs(model.playheadS-s) <= 1.0/600 && player.sent.last == [pictureTime(s).seconds, 0, 0],
              "\(name): player \(player.currentTime().seconds), playhead \(model.playheadS), last seek \(player.sent.last ?? []), pointer \(s)")
    }
    try await quiet()

    player.sent = []
    model.seek(toSeconds: 33.3337, scrubbing: true)
    try await quiet()
    model.seek(toSeconds: 33.3337, scrubbing: true)
    try await quiet()
    arrived("click", at: 33.3337)
    check(player.sent.count == 1, "One slow click made \(player.sent.count) seeks")

    player.sent = []
    var pointer = 50.0, strays: [Double] = []
    let echo = model.line.$playheadS.dropFirst().sink { if abs($0-pointer) > 1.0/600 { strays.append($0) } }
    defer { echo.cancel() }
    for _ in 0..<60 {
        for _ in 0..<2 {
            pointer -= 0.2371
            model.seek(toSeconds: pointer, scrubbing: true)
        }
        try await Task.sleep(nanoseconds: 4_000_000)
    }
    try await quiet()
    arrived("drag", at: pointer)
    check(player.sent.contains { $0[1] > 0 }, "The drag never used a nearby key frame")
    check(strays.isEmpty, "The playhead left the pointer: \(strays)")
}

private func numberedMovie(_ file: URL, fps: String) throws {
    try generate(["-f", "lavfi", "-i", "color=s=160x90:r=\(fps):d=6", "-vf", "geq=lum='if(mod(floor(N/pow(2,floor(X/16))),2),235,16)':cb=128:cr=128",
                  "-c:v", "libx264", "-g", "250", "-pix_fmt", "yuv420p", file.path], file)
}

private func pictureNumber(_ image: CGImage) -> Int {
    let bitmap = NSBitmapImageRep(cgImage: image)
    return (0..<10).reduce(0) { number, bit in
        let bright = bitmap.colorAt(x: (bit*16+8)*image.width/160, y: image.height/2)?.usingColorSpace(.deviceRGB)?.greenComponent ?? 0
        return number + (bright > 0.5 ? 1 << bit : 0)
    }
}

@MainActor
private func checkPausedPictures(_ root: URL, check: (Bool, String) -> Void) async throws {
    for (rate, length) in [(24_000, 1001), (24, 1), (25, 1), (30_000, 1001), (30, 1), (50, 1), (60_000, 1001), (60, 1)] {
        let off = (0..<18_000).filter { pictureTime(Double($0*length)/Double(rate)) != CMTime(value: Int64($0*length), timescale: Int32(rate)) }
        check(off.isEmpty, "At \(rate)/\(length), \(off.count) of 18000 pictures are asked for at the wrong time: \(off.prefix(8))")
    }

    let file = root.appendingPathComponent("numbers.mp4"), ntsc = root.appendingPathComponent("numbers-ntsc.mp4")
    try numberedMovie(file, fps: "30")
    try numberedMovie(ntsc, fps: "30000/1001")
    let cut = 11, jump = 100
    var timeline = playheadTimeline(file, size: CGSize(width: 160, height: 90), fps: Rational(num: 30, den: 1), trackIDs: ["v1"], clips: 2, frames: 60)
    timeline.trackLayout!.clips[0].durationFrames = cut
    timeline.trackLayout!.clips[0].sourceOut = Rational(num: cut, den: 30)
    timeline.trackLayout!.clips[1].startFrame = cut
    timeline.trackLayout!.clips[1].sourceIn = Rational(num: cut+jump, den: 30)
    timeline.trackLayout!.clips[1].sourceOut = Rational(num: cut+jump+60, den: 30)
    func expected(_ frame: Int) -> Int { frame < cut ? frame : frame+jump }

    let model = try await openPlayhead(timeline)
    defer { model.teardown() }
    guard let player = model.player else { throw AppError("The picture check has no player") }
    let context = CIContext()
    func watch(_ player: AVPlayer) -> (Int) async throws -> Int {
        let output = AVPlayerItemVideoOutput(pixelBufferAttributes: [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA])
        player.currentItem?.add(output)
        return { wanted in
            var number = -1
            for _ in 0..<100 {
                try await Task.sleep(nanoseconds: 5_000_000)
                if let buffer = output.copyPixelBuffer(forItemTime: player.currentTime(), itemTimeForDisplay: nil) {
                    let image = CIImage(cvPixelBuffer: buffer)
                    number = context.createCGImage(image, from: image.extent).map(pictureNumber) ?? -1
                }
                if number == wanted { break }
            }
            return number
        }
    }
    let shown = watch(player)
    for (name, offset) in [("start", 0.0), ("end", 0.98)] {
        var wrong: [String] = []
        for frame in 0..<60 {
            model.seek(toSeconds: (Double(frame)+offset)/30)
            let number = try await shown(expected(frame))
            if number != expected(frame) { wrong.append("\(number) instead of \(expected(frame))") }
        }
        print("PAUSED  the \(name) of a picture: \(60-wrong.count) of 60 right")
        check(wrong.isEmpty, "Paused at the \(name) of a picture: \(wrong)")
    }
    for (key, from, step) in [("Down", 0.0, 1), ("Up", 40.0/30, -1)] {
        model.seek(toSeconds: from)
        model.jumpToCut(step)
        let number = try await shown(expected(cut))
        check(number == expected(cut), "\(key) shows picture \(number), and the clip after the cut starts with \(expected(cut))")
    }

    model.seek(toSeconds: Double(cut)/30)
    _ = try await shown(expected(cut))
    let clip = timeline.trackLayout!.clips[1]
    model.selectTrackClip(clip)
    guard let draft = ClipMotionPreview(model: model, clip: clip) else { throw AppError("The picture check has no clip preview") }
    for (name, change) in [("moved", { draft.update(ClipMotion(offsetY: 1)) }), ("put back", { draft.cancel() })] {
        change()
        check(draft.drafts(clip.id) == (name == "moved"), "The clip was not \(name)")
        try await Task.sleep(nanoseconds: 300_000_000)
        let number = try await shown(expected(cut))
        check(number == expected(cut), "The \(name) clip shows picture \(number) instead of \(expected(cut))")
    }

    let window = NSWindow(contentRect: NSRect(x: -6000, y: -6000, width: 740, height: 560), styleMask: .borderless, backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    defer { window.orderOut(nil); window.contentView = nil }
    let sheet = NSHostingView(rootView: SourcePreviewSheet(preview: SourcePreview(url: ntsc, at: 44*1001.0/30_000, text: "line")))
    window.contentView = sheet
    window.orderFront(nil)
    func playing(_ layer: CALayer?) -> AVPlayer? { (layer as? AVPlayerLayer)?.player ?? layer?.sublayers?.lazy.compactMap(playing).first }
    var original: AVPlayer?
    for _ in 0..<100 where original == nil {
        try await Task.sleep(nanoseconds: 20_000_000)
        original = playing(sheet.layer)
    }
    guard let original else { throw AppError("The original preview has no player") }
    let number = try await watch(original)(44)
    check(number == 44, "The original preview shows picture \(number) instead of 44")

    for frame in [11, 22, 44] {
        let still = pictureNumber(try await renderTimelineStill(timeline, at: Double(frame)/30, crop: nil, width: 160))
        check(still == expected(frame), "The timeline still at \(frame) shows \(still) instead of \(expected(frame))")
        let thumbnail = await SourceThumbnails.image(path: ntsc.path, midS: Double(frame)*1001/30_000)?.cgImage(forProposedRect: nil, context: nil, hints: nil)
        check(thumbnail.map(pictureNumber) == frame, "The thumbnail at \(frame) shows \(thumbnail.map(pictureNumber) ?? -1)")
    }
}

@MainActor
private func checkTimelineEnds(_ timeline: Timeline, check: (Bool, String) -> Void) async throws {
    let app = NSApplication.shared
    app.setActivationPolicy(.regular)
    app.finishLaunching()
    app.activate(ignoringOtherApps: true)
    let window = NSWindow(contentRect: NSRect(x: -6000, y: -6000, width: 1000, height: 60), styleMask: .titled, backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    defer { window.orderOut(nil); window.contentView = nil }
    app.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
    let bar = InspectorHost(window: window)
    func open(_ timeline: Timeline) async throws -> AppModel {
        let model = try await openPlayhead(timeline)
        window.contentView = NSHostingView(rootView: TransportBar().background(ShortcutKeys()).environmentObject(model))
        window.makeKeyAndOrderFront(nil)
        bar.settle()
        return model
    }
    func holds(_ condition: () -> Bool) async throws -> Bool {
        for _ in 0..<300 {
            if condition() { return true }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
        return false
    }

    let model = try await open(timeline)
    defer { model.teardown() }
    guard let player = model.player else { throw AppError("The end check has no player") }
    var seen: [Double] = []
    let moves = model.line.$playheadS.dropFirst().sink { seen.append($0) }
    defer { moves.cancel() }
    func state() -> String {
        "rate \(player.rate), playing \(model.isPlaying), playhead \(model.playheadS), player \(player.currentTime().seconds), button \(bar.has("Play") ? "Play" : "Pause")"
    }
    func space() { window.sendTestKey(49) }
    func button() { _ = bar.press(model.isPlaying ? "Pause" : "Play") }
    func stops(_ name: String, at end: Double) async throws {
        let stopped = try await holds { player.rate == 0 && !model.isPlaying && abs(model.playheadS-end) < 0.01 }
        bar.settle()
        check(stopped && bar.has("Play"), "\(name): playing did not stop at \(end): \(state())")
    }
    func plays(_ name: String, from start: Double) async throws {
        let moved = try await holds { player.rate > 0 && model.isPlaying && (start+0.05..<start+1).contains(model.playheadS) }
        check(moved && seen.allSatisfy { $0 >= start }, "\(name): playing did not go on from \(start): \(state()), lowest \(seen.min() ?? -1)")
    }
    func runOut(_ end: Double = 3) async throws {
        model.pausePlayback()
        model.playStretch(from: end-0.3, to: nil)
        try await stops("run out", at: end)
        seen = []
    }

    model.seek(toSeconds: 2.6)
    space()
    try await stops("Space", at: 3)
    for (name, press) in [("Space", space), ("the button", button), ("L", { window.sendTestKey(37) })] {
        try await runOut()
        press()
        try await plays("\(name) at the end", from: 0)
    }

    model.pausePlayback()
    try await Task.sleep(nanoseconds: 100_000_000)
    let middle = model.playheadS
    seen = []
    space()
    try await plays("Space in the middle", from: middle)

    for back in [0.3, 1.0/30] {
        try await runOut()
        model.seek(toSeconds: 3-back)
        space()
        try await stops("\(back) s before the end", at: 3)
        check(seen.allSatisfy { $0 >= 3-back }, "\(back) s before the end: playing started over: \(seen.min() ?? -1)")
    }

    model.playStretch(from: 2.6, to: 3)
    try await stops("a part that ends with the timeline", at: 3)
    seen = []
    model.playStretch(from: 1, to: 1.3)
    try await plays("a part after the end", from: 1)
    try await stops("a part after the end", at: 1.3)

    try await runOut()
    space()
    let hidden = model.captureSequence()
    try await Task.sleep(nanoseconds: 500_000_000)
    check(player.rate == 0, "A hidden sequence started playing")
    model.showSequence(hidden)
    try await runOut()
    space()
    try await plays("Space at the end of a sequence shown again", from: 0)

    model.seek(toSeconds: 0.3)
    window.sendTestKey(38)
    try await stops("J", at: 0)
    window.sendTestKey(38)
    try await stops("J at the start", at: 0)

    var shorter = timeline
    shorter.trackLayout!.clips.removeAll { $0.startFrame >= 60 }
    func edit(_ timeline: Timeline) async throws {
        let old = player.currentItem
        model.timeline = timeline
        model.prepareShownAudio()
        guard try await holds({ player.currentItem !== old && !model.previewRebuilding }) else { throw AppError("The edit never reached the player") }
    }
    model.seek(toSeconds: 2.1)
    space()
    try await edit(shorter)
    try await stops("an edit that cuts the end off", at: 2)
    seen = []
    space()
    try await plays("Space after that edit", from: 0)
    try await runOut(2)
    try await edit(timeline)
    space()
    try await plays("Space after an edit that adds to the end", from: 2)
    try await runOut()
    try await edit(shorter)
    seen = []
    space()
    try await plays("Space right after an edit at the end", from: 0)

    try await runOut(2)
    space()
    model.teardown()
    try await Task.sleep(nanoseconds: 500_000_000)
    check(player.rate == 0, "A closed project started playing")

    var empty = timeline
    empty.trackLayout!.clips = []
    let blank = try await open(empty)
    defer { blank.teardown() }
    space()
    try await Task.sleep(nanoseconds: 300_000_000)
    bar.settle()
    check(!blank.isPlaying && bar.has("Play"), "An empty timeline: playing \(blank.isPlaying), rate \(blank.player?.rate ?? -1), duration \(blank.player?.currentItem?.duration.seconds ?? -1)")
}

@MainActor
private func measureScrub(_ take: URL) async throws {
    guard let video = try await AVURLAsset(url: take).loadTracks(withMediaType: .video).first else { throw AppError("The take has no picture") }
    let (size, range, rate) = try await video.load(.naturalSize, .timeRange, .nominalFrameRate)
    let fps = Rational(num: Int((rate*1001).rounded()), den: 1001)
    let model = try await openPlayhead(playheadTimeline(take, size: size, fps: fps, trackIDs: ["v1"], clips: 1,
                                                        frames: Int(range.duration.seconds*fps.seconds.rounded())))
    defer { model.teardown() }
    guard let player = model.player, let item = player.currentItem else { throw AppError("The measurement has no player") }
    let output = AVPlayerItemVideoOutput(pixelBufferAttributes: [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange])
    item.add(output)
    func frame(_ s: Double) -> Int { Int((s*fps.seconds+0.01).rounded(.down)) }
    func now() -> Double { ProcessInfo.processInfo.systemUptime }
    var shown = -1.0
    func look() {
        var time = CMTime.invalid
        if output.copyPixelBuffer(forItemTime: player.currentTime(), itemTimeForDisplay: &time) != nil, time.isValid { shown = time.seconds }
    }
    func exact(_ s: Double) async throws -> Double {
        let start = now()
        while true {
            look()
            if abs(player.currentTime().seconds-s) <= 1.0/600, frame(shown) == frame(pictureTime(s).seconds) { return now()-start }
            guard now()-start < 5 else { throw AppError("The exact frame at \(s) never came: \(shown) is shown") }
            try await Task.sleep(nanoseconds: 1_000_000)
        }
    }
    struct Run { let pictures: Double, behind: Double, exactMs: Double }
    func median(_ values: [Double]) -> Double { values.sorted()[values.count/2] }
    let motions = [("left", -1.0), ("right", 1.0)].flatMap { name, sign in [2.0, 6, 20, 40].map { (name: "\(name) \(Int($0))x", speed: sign*$0) } }
    var runs: [String: [Run]] = [:]
    for round in 0..<3 {
        for motion in motions {
            for scrubbing in round.isMultiple(of: 2) ? [false, true] : [true, false] {
                let start = motion.speed > 0 ? 1.0 : motion.speed == -40 ? 70 : 50
                model.seek(toSeconds: start)
                _ = try await exact(start)
                try await Task.sleep(nanoseconds: 100_000_000)
                var seen: Set<Int> = [frame(shown)], behind: [Double] = [], pointer = start, moves = 0
                let begin = now()
                while now()-begin < 1 {
                    let due = Int((now()-begin)*60)+1
                    if due > moves { moves = due; pointer = start+motion.speed*Double(moves)/60; model.seek(toSeconds: pointer, scrubbing: scrubbing) }
                    look()
                    seen.insert(frame(shown))
                    behind.append(abs(shown-pointer))
                    try await Task.sleep(nanoseconds: 2_000_000)
                }
                let seconds = now()-begin, late = try await exact(pointer)
                runs["\(motion.name) \(scrubbing ? "scrub" : "exact")", default: []].append(
                    Run(pictures: Double(seen.count-1)/seconds, behind: median(behind), exactMs: late*1000))
            }
        }
    }
    for motion in motions {
        for side in ["exact", "scrub"] {
            let name = "\(motion.name) \(side)", results = runs[name] ?? [], pictures = results.map(\.pictures)
            print(String(format: "SCRUB  %@: %.0f [%.0f...%.0f] pictures/s, %.2f s behind, exact after %.0f ms", name,
                         median(pictures), pictures.min() ?? 0, pictures.max() ?? 0, median(results.map(\.behind)), median(results.map(\.exactMs))))
        }
    }
}

@MainActor
func runPlayheadSelfCheck(evidence: String) async -> Bool {
    var failures: [String] = []
    func check(_ ok: Bool, _ message: String) { if !ok { failures.append(message) } }
    func until(_ message: String, _ condition: () -> Bool) async throws {
        let deadline = Date().addingTimeInterval(5)
        while !condition() {
            guard Date() < deadline else { throw AppError(message) }
            try await Task.sleep(nanoseconds: 10_000_000)
        }
    }
    do {
        let root = URL(fileURLWithPath: evidence)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let file = root.appendingPathComponent("source.mp4")
        try generate(["-f", "lavfi", "-i", "testsrc=s=160x90:r=30:d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", file.path], file)
        let timeline = playheadTimeline(file, size: CGSize(width: 160, height: 90), fps: Rational(num: 30, den: 1), trackIDs: ["v1", "v2"], clips: 60, frames: 30)
        let model = try await openPlayhead(timeline)
        defer { model.teardown() }
        model.adopt(words: (0..<240).map {
            OutputWord(startMs: $0*250, endMs: $0*250+200, text: "word", spanId: nil, scriptIdx: $0, charLo: 0, charHi: 0, segId: "")
        })
        model.phase = .review
        model.timelineZoom.pointsPerSecond = 25
        guard let player = model.player else { throw AppError("The check has no player") }
        try await until("The player did not become ready") { player.currentItem?.status == .readyToPlay }

        let size = NSSize(width: 1500, height: 265)
        let window = NSWindow(contentRect: NSRect(origin: NSPoint(x: -6000, y: -6000), size: size), styleMask: .borderless, backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        defer { window.orderOut(nil); window.contentView = nil }
        window.contentView = NSHostingView(rootView: FlexibleTimelineView().environmentObject(model))
        window.orderFront(nil)
        func bodies() -> Int {
            FlexibleTimelineView.benchBodyEvaluations+FlexibleTimelineView.benchInputEvaluations+FlexibleTimelineView.benchClipViewEvaluations
        }
        var drawn = -1
        while drawn != bodies() {
            drawn = bodies()
            try await Task.sleep(nanoseconds: 500_000_000)
        }
        check(drawn > 0, "The timeline was never drawn")

        var line = 0, slow = 0, highlight = 0, published = 0, last = 0.0, backwards = 0
        let sinks = [
            model.line.$playheadS.dropFirst().sink { line += 1; backwards += $0 < last ? 1 : 0; last = $0 },
            model.transport.$playheadS.dropFirst().sink { _ in slow += 1 },
            model.highlight.objectWillChange.sink { highlight += 1 },
            model.objectWillChange.sink { published += 1 }
        ]
        defer { sinks.forEach { $0.cancel() } }
        func measure(_ name: String, seconds: Double) async throws -> (media: Double, bodies: Int) {
            (line, slow, highlight, published) = (0, 0, 0, 0)
            let drawn = bodies(), media = player.currentTime().seconds
            let start = ProcessInfo.processInfo.systemUptime, busy = clock_gettime_nsec_np(CLOCK_THREAD_CPUTIME_ID)
            try await Task.sleep(nanoseconds: UInt64(seconds*1e9))
            let work = Double(clock_gettime_nsec_np(CLOCK_THREAD_CPUTIME_ID)-busy)/1e6
            let wall = ProcessInfo.processInfo.systemUptime-start, played = player.currentTime().seconds-media, redrawn = bodies()-drawn
            print(String(format: "%@  line %.1f/s, slow followers %.1f/s, highlight %d, model %d, timeline bodies %d, main thread %.0f ms/s, played %.2f s in %.2f s",
                         name, Double(line)/wall, Double(slow)/wall, highlight, published, redrawn, work/wall, played, wall))
            return (played, redrawn)
        }

        player.rate = 1
        try await until("Playback did not start") { model.isPlaying && model.line.playheadS > 0.2 }
        let normal = try await measure("PLAYHEAD", seconds: 3)
        check(normal.media > 1, "Only \(normal.media) s played")
        check(line >= 2*slow && slow > 0, "The line moved \(line) times and its slow followers \(slow) times")
        check(Double(slow) <= 10*normal.media+2, "The slow followers moved \(slow) times in \(normal.media) s")
        check(highlight > 0, "The word highlight did not move")
        check(normal.bodies == 0, "Playback redrew the timeline \(normal.bodies) times")
        player.rate = 8
        _ = try await measure("PLAYHEAD 8x", seconds: 1)
        check(backwards == 0, "The line went backwards \(backwards) times")

        model.pausePlayback()
        try await Task.sleep(nanoseconds: 500_000_000)
        func agree(_ name: String) {
            check(model.line.playheadS == model.transport.playheadS && model.playheadS == model.line.playheadS
                      && abs(model.line.playheadS-player.currentTime().seconds) <= 1.0/30,
                  "\(name): line \(model.line.playheadS), followers \(model.transport.playheadS), model \(model.playheadS), player \(player.currentTime().seconds)")
        }
        agree("paused")
        line = 0
        model.playheadS = model.line.playheadS
        check(line == 0, "Setting the same position moved the line again")

        try await checkScrubRules(timeline, check: check)
        try await checkScrubPlayer(timeline, check: check)
        try await checkPausedPictures(root, check: check)
        if let take = ProcessInfo.processInfo.environment["GRAYCUT_SCRUB_TAKE"] { try await measureScrub(URL(fileURLWithPath: take)) }

        model.playStretch(from: 20, to: 20.5)
        try await until("The stretch did not play") { (20.1..<20.5).contains(model.line.playheadS) }
        try await until("The stretch did not stop") { player.rate == 0 && !model.isPlaying }
        try await Task.sleep(nanoseconds: 300_000_000)
        check(model.line.playheadS == 20.5, "The stretch stopped at \(model.line.playheadS)")
        agree("stretch end")

        model.playStretch(from: 59.45, to: nil)
        try await until("Playback did not reach the timeline end") { model.line.playheadS > 59.5 && player.rate == 0 }
        try await Task.sleep(nanoseconds: 300_000_000)
        agree("timeline end")
        model.seek(toSeconds: 0.45)
        model.playReverse()
        try await until("Playback did not reach the timeline start") { model.line.playheadS < 0.4 && player.rate == 0 }
        try await Task.sleep(nanoseconds: 300_000_000)
        agree("timeline start")
        try await checkTimelineEnds(playheadTimeline(file, size: CGSize(width: 160, height: 90), fps: Rational(num: 30, den: 1), trackIDs: ["v1"], clips: 3, frames: 30),
                                    check: check)
    } catch { failures.append("\(error)") }
    failures.forEach { print("FAIL  playhead: \($0)") }
    if failures.isEmpty { print("PASS  the playhead line moves smoothly, its slow followers do not, a drag ends on the exact frame, a paused player shows the picture under the playhead, and playing stops at the end and starts over") }
    return failures.isEmpty
}
#endif
