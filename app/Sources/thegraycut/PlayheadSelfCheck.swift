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
        check(abs(player.currentTime().seconds-s) <= 1.0/600 && abs(model.playheadS-s) <= 1.0/600 && player.sent.last == [CMTime(seconds: s, preferredTimescale: 600).seconds, 0, 0],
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
            if abs(player.currentTime().seconds-s) <= 1.0/600, frame(shown) == frame(CMTime(seconds: s, preferredTimescale: 600).seconds) { return now()-start }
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
    } catch { failures.append("\(error)") }
    failures.forEach { print("FAIL  playhead: \($0)") }
    if failures.isEmpty { print("PASS  the playhead line moves smoothly, its slow followers do not, and a drag ends on the exact frame") }
    return failures.isEmpty
}
#endif
