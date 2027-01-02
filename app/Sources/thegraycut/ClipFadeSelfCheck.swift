import AppKit
import AVFoundation
import SwiftUI

private final class ClipFadeCheckWindow: NSWindow {
    override var isKeyWindow: Bool { true }
}

@MainActor
func runClipFadeSelfCheck(evidence: String) async -> Bool {
    let model = AppModel()
    var window: NSWindow?
    defer { model.teardown(); window?.orderOut(nil) }
    do {
        func check(_ value: Bool, _ message: String) throws {
            if !value { throw AppError(message) }
        }
        let root = URL(fileURLWithPath: evidence)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let source = root.appendingPathComponent("white.mp4")
        try generate(["-f", "lavfi", "-i", "color=c=white:s=160x90:r=60:d=10", "-c:v", "libx264", "-pix_fmt", "yuv420p", source.path], source)
        var clip = TrackClip(id: "video", originId: "video", originKind: "placed", kind: "video", trackId: "v1", assetId: "white",
                             startFrame: 0, durationFrames: 120, sourceIn: Rational(num: 60, den: 60), sourceOut: Rational(num: 540, den: 60),
                             speed: 2, visible: true, opacity: 0.6, policy: "source", talkingHead: false, suppressed: false,
                             videoFadeInFrames: 30, videoFadeOutFrames: 30)
        var timeline = Timeline(timebase: 30, segments: [],
            assets: ["white": AssetInfo(id: "white", path: source.path, filename: "white.mp4", width: 160, height: 90,
                                        fps: Rational(num: 60, den: 1), isVfr: false, hasAudio: false)],
            sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
        timeline.trackLayout = TrackLayout(version: 1, tracks: [TimelineTrack(id: "v1", kind: "video", name: "Video", muted: false, gainDb: 0)], clips: [clip])
        func pixels(_ value: Timeline, frames: [Int], point: CGPoint? = nil, effectPass: String? = nil) throws -> [Int] {
            let built = try buildTrackComposition(value, layout: value.trackLayout!)
            if let effectPass, let instruction = built.video.instructions.first as? InsetVideoInstruction {
                var configuration = instruction.configuration
                configuration.effectPass = effectPass
                built.video.instructions = [InsetVideoInstruction(configuration: configuration, range: instruction.timeRange)]
            }
            let generator = AVAssetImageGenerator(asset: built.comp)
            generator.videoComposition = built.video
            generator.requestedTimeToleranceBefore = .zero
            generator.requestedTimeToleranceAfter = .zero
            return try frames.map { frame in
                let image = try generator.copyCGImage(at: CMTime(value: Int64(frame), timescale: 30), actualTime: nil)
                var pixel = [UInt8](repeating: 0, count: 4)
                guard let context = CGContext(data: &pixel, width: 1, height: 1, bitsPerComponent: 8, bytesPerRow: 4,
                                              space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else {
                    throw AppError("Could not sample a faded preview frame")
                }
                let rect = point.map { CGRect(x: -$0.x, y: -$0.y, width: CGFloat(image.width), height: CGFloat(image.height)) }
                    ?? CGRect(x: 0, y: 0, width: 1, height: 1)
                context.draw(image, in: rect)
                return Int(pixel[1])
            }
        }
        let samples = try pixels(timeline, frames: [0, 15, 30, 60, 90, 105, 119])
        for (actual, alpha) in zip(samples, [0.0, 0.3, 0.6, 0.6, 0.6, 0.3, 0.02]) {
            let expected = Int(((alpha <= 0.0031308 ? 12.92*alpha : 1.055*pow(alpha, 1/2.4)-0.055)*255).rounded())
            try check(abs(actual-expected) <= 4, "Preview fade pixels differ: \(samples)")
        }
        func smoothSteps(pictureRate: Int, speed: Double) async throws {
            let name = "\(pictureRate)-pictures-speed-\(speed)"
            let box = root.appendingPathComponent("box-\(pictureRate).mp4")
            try generate(["-f", "lavfi", "-i", "color=c=black:s=160x90:r=\(pictureRate):d=2,drawbox=x=60:y=20:w=40:h=50:color=white:t=fill",
                          "-c:v", "libx264", "-pix_fmt", "yuv420p", box.path], box)
            var moving = clip
            moving.durationFrames = 60
            moving.sourceIn = Rational(num: 0, den: 60)
            moving.sourceOut = Rational(num: Int(120*speed), den: 60)
            moving.speed = speed
            moving.opacity = 1
            moving.videoFadeOutFrames = 0
            moving.keyframePlan = KeyframePlan(scale: [[1, 1], [2, 3]])
            var project = Timeline(timebase: 30, segments: [],
                assets: ["white": AssetInfo(id: "white", path: box.path, filename: "box.mp4", width: 160, height: 90,
                                            fps: Rational(num: pictureRate, den: 1), isVfr: false, hasAudio: false)],
                sequenceFormat: timeline.sequenceFormat)
            project.trackLayout = TrackLayout(version: 1, tracks: timeline.trackLayout!.tracks, clips: [moving])
            let movie = root.appendingPathComponent("steps-\(name).mp4")
            try await writeNativeMovie(project, to: movie)
            let read = try readClipFrames(movie, Set(0...60))
            let frames = read.keys.sorted().map { read[$0]! }
            let levels = frames.map { $0.rgb(80, 45)[1] }
            let widths = frames.map { frame in (0..<160).filter { frame.rgb($0, 45)[1] > 127 }.count }
            let fade = Array(levels.prefix(30)), zoom = Array(widths.dropFirst(30))
            print("steps \(name): fade \(Set(fade).count) \(fade), zoom \(Set(zoom).count) \(zoom)")
            try check(levels.count == 60 && zip(fade, fade.dropFirst()).allSatisfy(<) && zip(zoom, zoom.dropFirst()).allSatisfy(<),
                      "A fade or zoom stands still in the exported \(name) MP4")
        }
        for (pictureRate, speed) in [(30, 1.0), (30, 0.5), (2, 1.0)] { try await smoothSteps(pictureRate: pictureRate, speed: speed) }
        let transform = EffectTransform(scale: 1, centerX: 80, centerY: 45)
        clip.effectPlan = EffectPlan(conform: transform,
            zooms: [ZoomPlan(effectId: "zoom", status: "applied", rect: [0.25, 0.25, 0.5, 0.5], amount: 2,
                             hold: EffectTransform(scale: 2, centerX: 80, centerY: 45), startS: 0, inEndS: 0.5, outStartS: 3.5, endS: 4)],
            highlights: [HighlightPlan(effectId: "mark", status: "shown", startS: 0, endS: 4, fadeInS: 0, fadeOutS: 0,
                                       zoomId: "zoom", transform: transform, frameRect: [40, 22, 80, 45], glow: [[0, 0], [4, 0]])])
        timeline.trackLayout?.clips = [clip]
        let withEffects = try pixels(timeline, frames: [0, 15, 60, 105])
        try check(withEffects[0] <= 2 && withEffects[1] > 20 && withEffects[1] < withEffects[2]
                  && abs(withEffects[1]-withEffects[3]) <= 4, "Zoom/highlight bypassed clip fades: \(withEffects)")
        var background = clip
        background.id = "background"
        background.durationFrames = 150
        background.sourceIn = Rational(num: 0, den: 60)
        background.sourceOut = Rational(num: 300, den: 60)
        background.speed = 1
        background.opacity = 1
        background.videoFadeInFrames = 0
        background.videoFadeOutFrames = 0
        background.effectPlan = nil
        var highlighted = clip
        highlighted.trackId = "v2"
        highlighted.effectPlan = EffectPlan(conform: transform, zooms: [],
            highlights: [HighlightPlan(effectId: "mark", status: "shown", startS: 0, endS: 5, fadeInS: 0, fadeOutS: 0,
                                       zoomId: nil, transform: transform, frameRect: [40, 22, 80, 45], glow: [])])
        var covered = background
        covered.id = "cover"
        covered.trackId = "v3"
        let frames = Array(0...120)
        let probes = [0, 1, 15, 30, 60, 90, 105, 119, 120]
        for (label, opacity, coverOpacity) in [("opaque", 1.0, 0.0), ("static", 0.6, 0.0),
                                                ("veiled", 1.0, 0.5), ("covered", 1.0, 1.0), ("transparent", 0.0, 0.0)] {
            highlighted.opacity = opacity
            covered.opacity = coverOpacity
            var layered = timeline
            layered.trackLayout = TrackLayout(version: 1, tracks: ["v1", "v2", "v3"].map {
                TimelineTrack(id: $0, kind: "video", name: $0, muted: false, gainDb: 0)
            }, clips: [background, highlighted] + (coverOpacity > 0 ? [covered] : []))
            let preview = try pixels(layered, frames: frames, point: CGPoint(x: 10, y: 10))
            let multiply = try pixels(layered, frames: frames, point: CGPoint(x: 10, y: 10), effectPass: "multiply")
            let expected = frames.map { frame in
                let alpha = opacity*(1-coverOpacity)*max(0, min(1, Double(frame)/30, Double(120-frame)/30))
                return Int(((1-0.5*alpha)*255).rounded())
            }
            try JSONSerialization.data(withJSONObject: ["frames": frames, "preview": preview, "multiply": multiply, "expected": expected],
                                       options: [.prettyPrinted, .sortedKeys]).write(to: root.appendingPathComponent("highlight-\(label).json"))
            print("highlight \(label) frames \(probes): preview \(probes.map { preview[$0] }), multiply \(probes.map { multiply[$0] }), expected \(probes.map { expected[$0] })")
            for (pass, values) in [("preview", preview), ("multiply", multiply)] {
                try check(zip(values, expected).allSatisfy { abs($0-$1) <= 4 },
                          "Highlight \(label) \(pass) dimming does not follow visible clip opacity")
                try check(zip(values.prefix(31), values.dropFirst().prefix(30)).allSatisfy { $0 >= $1 }
                          && zip(values.dropFirst(90), values.dropFirst(91)).allSatisfy { $0 <= $1 }
                          && values[30...90].allSatisfy { abs($0-values[60]) <= 1 },
                          "Highlight \(label) \(pass) did not fade smoothly around its plateau")
                try check(values[0] >= 254 && values[120] >= 254,
                          "A transparent highlight changed the \(pass) background")
            }
        }
        clip.effectPlan = nil
        timeline.trackLayout?.clips = [clip]
        model.timeline = timeline
        model.phase = .review
        model.timelineZoom.pointsPerSecond = 100
        let request = root.appendingPathComponent("edit.json")
        model.engine = EngineClient(requestHandler: { method, params in
            guard method == "edits.apply", let params else { throw AppError("Unexpected fade check request: \(method)") }
            try JSONSerialization.data(withJSONObject: params).write(to: request)
            throw AppError("Fade edit captured")
        })
        let native = ClipFadeCheckWindow(contentRect: NSRect(x: 0, y: 0, width: 1000, height: 220), styleMask: .borderless, backing: .buffered, defer: false)
        native.isReleasedWhenClosed = false
        window = native
        let host = NSHostingView(rootView: FlexibleTimelineView().environmentObject(model))
        native.contentView = host
        NSApp.setActivationPolicy(.regular)
        native.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        try await Task.sleep(nanoseconds: 300_000_000)
        host.layoutSubtreeIfNeeded()
        NSApp.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
        var elements = host.accessibilityChildren().map { $0 as [AnyObject] } ?? []
        var clipFrame: CGRect?
        while !elements.isEmpty {
            let element = elements.removeFirst()
            if element.accessibilityIdentifier?() == "timeline.clip.video" { clipFrame = element.accessibilityFrame?(); break }
            elements += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
        }
        guard let screen = clipFrame else { throw AppError("The timeline clip has no accessible frame") }
        let lane = native.convertFromScreen(screen)
        let height = timelineRowHeight(kind: "video", code: "V1")-6
        let target = CGRect(x: lane.minX+1, y: lane.maxY-height-3,
                            width: Double(clip.durationFrames)/30*model.timelineZoom.pointsPerSecond-2, height: height)
        let width = target.width
        let envelope = ClipOpacityEnvelope(clip: clip, width: width, height: target.height, rate: 30)
        func mouse(_ type: NSEvent.EventType, point: CGPoint) async throws {
            let position = CGPoint(x: target.minX+point.x, y: target.maxY-point.y)
            let event = NSEvent.mouseEvent(with: type, location: position, modifierFlags: [],
                timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: native.windowNumber,
                context: nil, eventNumber: 0, clickCount: 1, pressure: type == .leftMouseUp ? 0 : 1)!
            native.sendEvent(event)
            try await Task.sleep(nanoseconds: 50_000_000)
        }
        func captured() async throws -> [String: Any] {
            for _ in 0..<100 where !FileManager.default.fileExists(atPath: request.path) { try await Task.sleep(nanoseconds: 10_000_000) }
            let object = try JSONSerialization.jsonObject(with: Data(contentsOf: request)) as? [String: Any]
            try FileManager.default.removeItem(at: request)
            try await Task.sleep(nanoseconds: 20_000_000)
            model.errorMessage = nil
            return object?["op"] as? [String: Any] ?? [:]
        }
        let y = envelope.level
        var asymmetric = clip
        asymmetric.videoFadeInFrames = 90
        asymmetric.videoFadeOutFrames = 0
        let long = ClipOpacityEnvelope(clip: asymmetric, width: width, height: target.height, rate: 30)
        try check(long.part(at: CGPoint(x: width*0.75, y: y)) == "opacity-in"
                  && long.part(at: CGPoint(x: width/2, y: y)) == nil,
                  "A long asymmetric fade handle does not match its frame duration")
        for (part, startX, endX, endY, key, expected) in [
            ("opacity-in", width/4, width/4+width/8, y, "video_fade_in_frames", 45.0),
            ("opacity-out", width*3/4, width*3/4-width/8, y, "video_fade_out_frames", 45.0),
            ("opacity-level", width/2, width/2, envelope.bottom+4, "opacity", 0.0)
        ] {
            let start = CGPoint(x: startX, y: y)
            try check(envelope.part(at: start) == part, "Wrong opacity hit region for \(part)")
            try await mouse(.leftMouseDown, point: start)
            try await mouse(.leftMouseDragged, point: CGPoint(x: endX, y: endY))
            try await mouse(.leftMouseUp, point: CGPoint(x: endX, y: endY))
            let op = try await captured()
            try check(op["action"] as? String == "clip_opacity" && abs((op[key] as? Double ?? -1)-expected) < 0.001,
                      "Opacity \(part) drag sent the wrong edit: \(op)")
        }
        let keys = ShortcutKeys.Coordinator(model: model)
        let command = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .command, timestamp: 0,
            windowNumber: native.windowNumber, context: nil, characters: "d", charactersIgnoringModifiers: "d", isARepeat: false, keyCode: 2)!
        model.selectTrackClip(clip)
        try check(keys.handle(command, in: native) == nil, "Command-D was not routed")
        let op = try await captured()
        try check(op["action"] as? String == "default_fades" && op["clip_ids"] as? [String] == [clip.id], "Command-D sent the wrong clips")
        let editor = NSTextView(frame: CGRect(x: 0, y: 0, width: 100, height: 20))
        host.addSubview(editor)
        native.makeFirstResponder(editor)
        try check(keys.handle(command, in: native) === command, "Command-D consumed text input")
        native.makeFirstResponder(nil)
        model.timeline?.trackLayout?.tracks[0].locked = true
        try await Task.sleep(nanoseconds: 100_000_000)
        try await mouse(.leftMouseDown, point: CGPoint(x: width/2, y: y))
        try await mouse(.leftMouseDragged, point: CGPoint(x: width/2, y: y+10))
        try await mouse(.leftMouseUp, point: CGPoint(x: width/2, y: y+10))
        try await Task.sleep(nanoseconds: 100_000_000)
        try check(!FileManager.default.fileExists(atPath: request.path), "Locked opacity control still sends edits")
        if let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) {
            host.cacheDisplay(in: host.bounds, to: bitmap)
            try bitmap.representation(using: .png, properties: [:])?.write(to: root.appendingPathComponent("timeline.png"))
        }
        print("PASS  opacity handle and level mouse routing, Command-D, text focus, locks, retimed 60-fps preview pixels \(samples), and zoom/highlight pixels \(withEffects)")
        return true
    } catch {
        print("FAIL  clip fade selfcheck: \(error)")
        return false
    }
}
