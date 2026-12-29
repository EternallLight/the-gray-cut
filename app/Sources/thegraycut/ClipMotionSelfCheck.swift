import AppKit
import AVFoundation
import CoreImage
import SwiftUI

@MainActor
private final class ClipMotionRequests {
    var values: [[String: Any]] = []
    var clip: TrackClip!
    var source = ""
    var real: EngineClient?
    var delay: UInt64 = 0
    var holdEditReply = false
    private var revision = 0
    private var history: [ClipMotion?] = [nil]
    private var cursor = 0

    func capture(_ method: String, _ params: [String: Any]?) async throws -> Data {
        if method == "edits.apply", let op = params?["op"] as? [String: Any] {
            values.append(op)
            while holdEditReply { try await Task.sleep(nanoseconds: 10_000_000) }
            if delay > 0 { try await Task.sleep(nanoseconds: delay) }
        }
        if let real { return try await real.call(method, params) }
        let replies = ["feedback.list": "{\"notes\":[]}", "ai.constraints": "{\"constraints\":[]}",
                       "ai.runs": "{\"runs\":[]}", "script.get": "{\"spans\":[],\"source\":\"fixture\"}",
                       "review.get": "{\"items\":[],\"counts\":{}}"]
        if let reply = replies[method] { return Data(reply.utf8) }
        if method == "edits.apply", let op = params?["op"] as? [String: Any] {
            guard params?["expected_revision"] as? Int == revision else { throw AppError("Stale motion revision") }
            if let motion = op["motion"] as? [String: Double] {
                clip.motion = ClipMotion(offsetX: motion["offset_x"]!, offsetY: motion["offset_y"]!, scale: motion["scale"]!)
            } else { clip.motion = nil }
            history = Array(history.prefix(cursor+1))+[clip.motion]
            cursor += 1
        } else if method == "edits.undo", cursor > 0 { cursor -= 1; clip.motion = history[cursor] }
        else if method == "edits.redo", cursor+1 < history.count { cursor += 1; clip.motion = history[cursor] }
        else { throw AppError("Unexpected motion request: \(method)") }
        revision += 1
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        let layout = TrackLayout(version: 1, tracks: [TimelineTrack(id: "v1", kind: "video", name: "Video", muted: false, gainDb: 0)], clips: [clip])
        let object: [String: Any] = ["revision": revision, "can_undo": cursor > 0, "can_redo": cursor+1 < history.count, "log": [],
            "timeline": ["timebase": 30, "segments": [], "track_layout": try JSONSerialization.jsonObject(with: encoder.encode(layout)),
                         "assets": ["white": ["id": "white", "path": source, "filename": "white.mp4", "width": 160, "height": 90,
                                               "fps": ["num": 60, "den": 1], "is_vfr": false, "has_audio": false]],
                         "sequence_format": ["width": 160, "height": 90, "fps": 30]]]
        print("ACCEPT motion \(String(describing: clip.motion))")
        return try JSONSerialization.data(withJSONObject: object)
    }
}

private struct ClipMotionCheckSurface: View {
    @ObservedObject var model: AppModel
    var body: some View {
        HStack(spacing: 0) {
            if let player = model.player { PlayerSurface(player: player).frame(width: 320, height: 180) }
            ClipInspector().environmentObject(model)
        }
    }
}

@MainActor
func runClipMotionSelfCheck(evidence: String, inspector: Bool = true) async -> Bool {
    setbuf(stdout, nil)
    let timeout = DispatchWorkItem {
        print("FAIL clip motion selfcheck timed out")
        fflush(stdout)
        exit(1)
    }
    DispatchQueue.global().asyncAfter(deadline: .now()+60, execute: timeout)
    defer { timeout.cancel() }
    let model = AppModel()
    var window: NSWindow?
    defer { model.teardown(); window?.orderOut(nil) }
    do {
        func check(_ value: Bool, _ message: String) throws {
            if !value { throw AppError(message) }
        }
        let directory = URL(fileURLWithPath: evidence)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let source = directory.appendingPathComponent("white.mp4")
        try generate(["-f", "lavfi", "-i", "color=c=white:s=160x90:r=60:d=4", "-c:v", "libx264", "-pix_fmt", "yuv420p", source.path], source)
        var clip = TrackClip(id: "picture", originId: "picture", originKind: "placed", kind: "video", trackId: "v1", assetId: "white",
                             startFrame: 0, durationFrames: 30, sourceIn: Rational(num: 60, den: 60), sourceOut: Rational(num: 180, den: 60),
                             speed: 2, visible: true, opacity: 1, policy: "source", talkingHead: false, suppressed: false)
        var timeline = Timeline(timebase: 30, segments: [],
            assets: ["white": AssetInfo(id: "white", path: source.path, filename: "white.mp4", width: 160, height: 90,
                                        fps: Rational(num: 60, den: 1), isVfr: false, hasAudio: false)],
            sequenceFormat: SequenceFormat(width: 160, height: 90, fps: 30))
        timeline.trackLayout = TrackLayout(version: 1, tracks: [TimelineTrack(id: "v1", kind: "video", name: "Video", muted: false, gainDb: 0)], clips: [clip])
        func frame(_ value: Timeline, pass: String? = nil) throws -> NSBitmapImageRep {
            let built = try buildTrackComposition(value, layout: value.trackLayout!)
            if let pass, let instruction = built.video.instructions.first as? InsetVideoInstruction {
                var configuration = instruction.configuration
                configuration.effectPass = pass
                built.video.instructions = [InsetVideoInstruction(configuration: configuration, range: instruction.timeRange)]
            }
            let generator = AVAssetImageGenerator(asset: built.comp)
            generator.videoComposition = built.video
            generator.requestedTimeToleranceBefore = .zero
            generator.requestedTimeToleranceAfter = .zero
            return NSBitmapImageRep(cgImage: try generator.copyCGImage(at: CMTime(value: 15, timescale: 30), actualTime: nil))
        }
        func green(_ image: NSBitmapImageRep, _ x: Int, _ y: Int) -> Double {
            Double(image.colorAt(x: x, y: y)?.usingColorSpace(.deviceRGB)?.greenComponent ?? -1)
        }
        let original = try frame(timeline)
        clip.motion = ClipMotion(offsetX: -20, offsetY: 10, scale: 0.5)
        timeline.trackLayout?.clips = [clip]
        let moved = try frame(timeline)
        try moved.representation(using: .png, properties: [:])?.write(to: directory.appendingPathComponent("moved.png"))
        try check(green(original, 5, 45) > 0.95 && green(moved, 5, 45) < 0.02
                  && green(moved, 30, 45) > 0.95 && green(moved, 110, 45) < 0.02,
                  "Native picture did not apply centered scale and negative X offset")
        try check(green(moved, 50, 70) > 0.95 && green(moved, 50, 20) < 0.02,
                  "Positive motion Y did not move the picture down")
        let transform = EffectTransform(scale: 1, centerX: 80, centerY: 45)
        clip.effectPlan = EffectPlan(conform: transform,
            zooms: [ZoomPlan(effectId: "zoom", status: "applied", rect: [0.25, 0.25, 0.5, 0.5], amount: 2,
                             hold: EffectTransform(scale: 2, centerX: 80, centerY: 45), startS: 0, inEndS: 0.25, outStartS: 0.75, endS: 1)],
            highlights: [HighlightPlan(effectId: "highlight", status: "shown", startS: 0, endS: 1, fadeInS: 0, fadeOutS: 0,
                                       zoomId: "zoom", transform: EffectTransform(scale: 2, centerX: 80, centerY: 45),
                                       frameRect: [0, 5, 20, 20], glow: [[0, 1], [1, 1]])])
        clip.motion = ClipMotion(offsetX: 40, offsetY: 20, scale: 1)
        timeline.trackLayout?.clips = [clip]
        var zoomed = timeline
        zoomed.trackLayout?.clips[0].effectPlan = clip.effectPlan.map { EffectPlan(conform: $0.conform, zooms: $0.zooms, highlights: []) }
        zoomed.trackLayout?.clips[0].motion = ClipMotion(offsetX: -20, offsetY: 10, scale: 0.25)
        let combined = try frame(zoomed)
        try check(combined.representation(using: .png, properties: [:]) == moved.representation(using: .png, properties: [:]),
                  "Zoom and static motion did not share the picture transform")
        let highlighted = try frame(timeline, pass: "multiply")
        var layered = timeline
        var hidden = TimelineTrack(id: "hidden", kind: "video", name: "Hidden", muted: false, gainDb: 0)
        hidden.visible = false
        layered.trackLayout?.tracks.insert(hidden, at: 0)
        layered.trackLayout?.tracks.insert(TimelineTrack(id: "empty", kind: "video", name: "Empty", muted: false, gainDb: 0), at: 0)
        let built = try buildTrackComposition(layered, layout: layered.trackLayout!)
        guard let instruction = built.video.instructions.first as? InsetVideoInstruction,
              let firstLayer = instruction.configuration.layers?.first else { throw AppError("Missing layered motion instructions") }
        var configuration = instruction.configuration
        configuration.layers?.append(TrackRenderLayer(trackID: firstLayer.trackID, windows: [InsetRenderWindow(
            range: instruction.timeRange, transform: .identity, crop: InsetCrop(x: 0, y: 0, width: 1, height: 1))]))
        built.video.instructions = [InsetVideoInstruction(configuration: configuration, range: instruction.timeRange)]
        let previewMotion = ClipMotion(offsetX: -10, offsetY: 15, scale: 0.75)
        guard let patched = replacingClipMotion(in: built.video, clip: clip, layout: layered.trackLayout!, timebase: 30, motion: previewMotion),
              let patchedInstruction = patched.instructions.first as? InsetVideoInstruction else { throw AppError("Motion-only preview refused an exact retimed clip") }
        try check(patchedInstruction.configuration.layers?.first?.windows.first?.motion == previewMotion
                  && patchedInstruction.configuration.layers?.first?.windows.first?.effects == clip.effectPlan
                  && patchedInstruction.configuration.layers?.last?.windows.first?.crop == InsetCrop(x: 0, y: 0, width: 1, height: 1)
                  && firstLayer.windows.first?.motion == clip.motion, "Instruction preview changed effect/inset data or its original composition")
        try highlighted.representation(using: .png, properties: [:])?.write(to: directory.appendingPathComponent("focus-multiply.png"))
        try check(green(highlighted, 50, 35) > 0.8 && green(highlighted, 10, 15) < 0.65,
                  "Focus geometry did not follow zoom then clip motion")
        let media = try writeFocusMedia(timeline, folder: directory.appendingPathComponent("support"))
        try check(media.count == 1 && media[0].startFrame == 0 && media[0].endFrame == 30,
                  "Focus media did not retain the retimed clip interval")
        guard let path = media[0].multiply else { throw AppError("No exported focus multiply media") }
        let support = AVAssetImageGenerator(asset: AVURLAsset(url: URL(fileURLWithPath: path)))
        let exported = NSBitmapImageRep(cgImage: try support.copyCGImage(at: CMTime(value: 15, timescale: 30), actualTime: nil))
        try check(green(exported, 50, 35) > 0.8 && green(exported, 10, 15) < 0.65,
                  "Exported focus media disagrees with transformed preview geometry")
        clip.motion?.offsetX = 20
        timeline.trackLayout?.clips = [clip]
        let updatedMedia = try writeFocusMedia(timeline, folder: directory.appendingPathComponent("support"))
        try check(updatedMedia.first?.multiply != path, "Motion changes reused stale focus media")
        clip.motion = nil
        clip.effectPlan = nil
        timeline.trackLayout?.clips = [clip]
        let reset = try frame(timeline)
        try check(green(reset, 5, 45) > 0.95, "Reset did not preserve original fit")
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        try check(try decoder.decode(TrackClip.self, from: encoder.encode(clip)).motion == nil, "Old clips no longer decode with identity motion")
        clip.motion = ClipMotion(offsetX: -20, offsetY: 10, scale: 0.5)
        try check(try decoder.decode(TrackClip.self, from: encoder.encode(clip)).motion == clip.motion, "Motion wire values did not round trip")
        if !inspector {
            print("PASS motion wire identity, retimed native picture pixels, positive Y, centered scale, transformed focus media and cache invalidation")
            return true
        }
        try check(model.sidePanel == .clip, "Clip panel is not visible by default")
        model.timeline = timeline
        model.phase = .review
        model.selectTrackClip(clip)
        let requests = ClipMotionRequests()
        defer { requests.holdEditReply = false }
        defer { requests.real?.terminate() }
        requests.clip = timeline.trackLayout!.clips[0]
        requests.source = source.path
        model.engine = EngineClient(requestHandler: { method, params in
            try await requests.capture(method, params)
        })
        let native = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 700, height: 750), styleMask: [.titled, .closable], backing: .buffered, defer: false)
        native.isReleasedWhenClosed = false
        window = native
        let host = NSHostingView(rootView: ClipMotionCheckSurface(model: model))
        native.contentView = host
        NSApp.setActivationPolicy(.regular)
        NSApp.finishLaunching()
        native.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        try await Task.sleep(nanoseconds: 300_000_000)
        host.layoutSubtreeIfNeeded()
        NSApp.accessibilitySetValue(true, forAttribute: NSAccessibility.Attribute(rawValue: "AXEnhancedUserInterface"))
        func elements() -> [AnyObject] {
            var queue = host.accessibilityChildren().map { $0 as [AnyObject] } ?? []
            var result: [AnyObject] = []
            var visited: Set<ObjectIdentifier> = []
            while !queue.isEmpty && visited.count < 2000 {
                let element = queue.removeFirst()
                guard visited.insert(ObjectIdentifier(element)).inserted else { continue }
                result.append(element)
                queue += (element.accessibilityChildren?() ?? []).map { $0 as AnyObject }
            }
            return result
        }
        func field(_ id: String) -> AnyObject? { elements().first { $0.accessibilityIdentifier?() == id } }
        func text(_ element: AnyObject?) -> String? {
            guard let element = element as? NSObject, element.responds(to: NSSelectorFromString("accessibilityValue")) else { return nil }
            return element.value(forKey: "accessibilityValue") as? String
        }
        let ids = ["clip.motion.x", "clip.motion.y", "clip.motion.scale"]
        if !ids.allSatisfy({ field($0) != nil }) {
            let dump = elements().map { "\(type(of: $0)) id=\(String(describing: $0.accessibilityIdentifier?())) label=\(String(describing: $0.accessibilityLabel?())) value=\(String(describing: text($0)))" }.joined(separator: "\n")
            try dump.write(to: directory.appendingPathComponent("accessibility.txt"), atomically: true, encoding: .utf8)
        }
        try check(ids.allSatisfy { field($0) != nil }, "The single-video inspector does not expose X, Y and scale fields")
        try check(ids.map { text(field($0)) } == ["80", "45", "100"], "Identity fields do not use the sequence center and fit")
        var audio = timeline.trackLayout!.clips[0]
        audio.id = "audio"
        audio.kind = "audio"
        audio.trackId = "a1"
        audio.linkId = "pair"
        model.timeline?.trackLayout?.clips[0].linkId = "pair"
        model.timeline?.trackLayout?.tracks.append(TimelineTrack(id: "a1", kind: "audio", name: "Audio", muted: false, gainDb: 0))
        model.timeline?.trackLayout?.clips.append(audio)
        model.selectTrackClip(audio)
        try await Task.sleep(nanoseconds: 100_000_000)
        try check(ids.allSatisfy { field($0) == nil } && elements().contains { $0.accessibilityLabel?() == "Source audio" },
                  "Selecting linked audio hid its Source audio control or exposed video motion")
        var overlay = timeline.trackLayout!.clips[0]
        overlay.id = "overlay"
        overlay.originKind = "overlay"
        overlay.originId = "screen"
        overlay.startFrame = 30
        model.timeline?.trackLayout?.clips.append(overlay)
        model.timeline?.overlays = [OverlayClip(clipId: "screen", assetId: "white", sourceIn: overlay.sourceIn, sourceOut: overlay.sourceOut,
            timelineStart: Rational(num: 30, den: 30), duration: Rational(num: 30, den: 30), speed: 2, ownerSectionId: nil, runId: nil)]
        model.selectTrackClip(overlay)
        try await Task.sleep(nanoseconds: 100_000_000)
        try check(ids.allSatisfy { field($0) != nil } && elements().contains { $0.accessibilityLabel?() == "Visible" },
                  "The overlay inspector lost motion or its existing visibility control")
        model.selectTrackClip(audio, extending: true)
        try await Task.sleep(nanoseconds: 100_000_000)
        try check(model.inspectedTrackClip == nil && ids.allSatisfy { field($0) == nil }, "Mixed groups exposed one video's motion controls")
        model.sidePanel = .ai
        model.playheadS = 0.5
        try check(model.sidePanel == .ai, "Playback position forced the Clip panel")
        model.selectTrackClip(model.timeline!.trackLayout!.clips[0])
        try check(model.sidePanel == .clip, "Direct selection did not reveal the Clip panel")
        try await Task.sleep(nanoseconds: 100_000_000)
        let shortcuts = ShortcutKeys.Coordinator(model: model)
        func wait(_ label: String, settle: Bool = true, _ predicate: () -> Bool) async throws {
            let deadline = Date().addingTimeInterval(5)
            while !predicate() {
                if let error = model.errorMessage { throw AppError(error) }
                guard Date() < deadline else { throw AppError("Timed out: \(label)") }
                try await Task.sleep(nanoseconds: 10_000_000)
            }
            if settle { try await Task.sleep(nanoseconds: 40_000_000) }
        }
        func mouseEvent(_ type: NSEvent.EventType, at position: CGPoint) throws -> NSEvent {
            guard let event = NSEvent.mouseEvent(with: type, location: position, modifierFlags: [],
                timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: native.windowNumber,
                context: nil, eventNumber: 0, clickCount: 1, pressure: type == .leftMouseUp ? 0 : 1) else {
                throw AppError("Could not create a motion mouse event")
            }
            return event
        }
        func sendMouseEvent(_ event: NSEvent) -> Bool {
            let mask = NSEvent.EventTypeMask(rawValue: 1 << event.type.rawValue)
            guard let next = NSApp.nextEvent(matching: mask, until: .distantPast, inMode: .default, dequeue: false),
                  next.windowNumber == event.windowNumber, next.locationInWindow == event.locationInWindow,
                  next.eventNumber == event.eventNumber,
                  let queued = NSApp.nextEvent(matching: mask, until: .distantPast, inMode: .default, dequeue: true) else {
                return false
            }
            native.sendEvent(queued)
            return true
        }
        func enter(_ id: String, _ text: String) async throws {
            guard let target = field(id) as? NSTextField else { throw AppError("No number field for \(id)") }
            let rect = target.accessibilityFrame()
            let position = native.convertPoint(fromScreen: CGPoint(x: rect.midX, y: rect.midY))
            let down = try mouseEvent(.leftMouseDown, at: position)
            let up = try mouseEvent(.leftMouseUp, at: position)
            NSApp.postEvent(up, atStart: true)
            NSApp.postEvent(down, atStart: true)
            try check(sendMouseEvent(down), "Queued mouse-down did not reach \(id)")
            _ = sendMouseEvent(up)
            try await wait("keyboard focus on \(id)", settle: false) {
                native.firstResponder is NSTextView && target.currentEditor() === native.firstResponder
            }
            guard let editor = native.firstResponder as? NSTextView else { throw AppError("\(id) cannot receive text input") }
            try check(native.isKeyWindow && NSApp.keyWindow === native,
                "Numeric text shortcuts did not have a real key window: active=\(NSApp.isActive), native=\(native.windowNumber), key=\(String(describing: NSApp.keyWindow?.windowNumber)), canBecomeKey=\(native.canBecomeKey)")
            for (characters, code): (String, UInt16) in [("a", 0), ("c", 8), ("v", 9), ("x", 7)] {
                let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: .command,
                    timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: native.windowNumber, context: nil,
                    characters: characters, charactersIgnoringModifiers: characters, isARepeat: false, keyCode: code)!
                try check(shortcuts.handle(event, in: native) === event, "Numeric text focus intercepted Command-\(characters)")
            }
            editor.selectAll(nil)
            editor.insertText(text, replacementRange: editor.selectedRange())
            try check(editor.string == text, "\(id) did not receive the typed value")
        }
        var live = timeline
        if let project = ProcessInfo.processInfo.environment["GRAYCUT_MOTION_PROJECT"] {
            let real = EngineClient()
            try real.start()
            requests.real = real
            let _: Data = try await real.call("initialize", ["engine": "local"])
            let (bundle, metadata) = try ProjectBundle.open(URL(fileURLWithPath: project))
            let _: Data = try await real.call("project.open", ["project": project, "inputs": metadata.inputs])
            let _: AlignSummary = try await real.call("align", as: AlignSummary.self)
            live = try await real.call("timeline.get", as: Timeline.self)
            var initial = try JSONSerialization.jsonObject(with: await real.call("edits.list")) as! [String: Any]
            initial["timeline"] = try JSONSerialization.jsonObject(with: await real.call("timeline.get"))
            await model.applyEditResult(try EngineClient.decoder().decode(EditResult.self, from: JSONSerialization.data(withJSONObject: initial)))
            try check(bundle.dir.path == project, "Motion check opened the wrong project")
        }
        guard let owner = model.engine else { throw AppError("Motion check lost its engine") }
        try await model.buildReview(timeline: live, spans: [],
            summary: AlignSummary(takes: 1, sentences: 0, segments: 0, spansCovered: 0, spansUncovered: 0, flaggedSegments: 0, seconds: live.totalSeconds), using: owner)
        guard let picture = live.trackLayout?.clips.first(where: { $0.kind == "video" }) else { throw AppError("No native picture") }
        model.selectTrackClip(picture)
        model.seek(toSeconds: 0.5)
        try await Task.sleep(nanoseconds: 150_000_000)
        func accepted(_ revision: Int) async throws {
            try await wait("accepted motion reply", settle: false) {
                model.editRevision > revision && !model.previewRebuilding && model.brollMutationCount == 0
            }
            host.layoutSubtreeIfNeeded()
            print("ACCEPT revision=\(model.editRevision) fields=\(ids.map { text(field($0)) }) motion=\(String(describing: model.inspectedTrackClip?.motion))")
        }
        func submit() { (native.firstResponder as? NSTextView)?.insertNewline(nil) }
        func escape() throws {
            guard let event = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [],
                timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: native.windowNumber, context: nil,
                characters: "\u{1b}", charactersIgnoringModifiers: "\u{1b}", isARepeat: false, keyCode: 53) else { throw AppError("No Escape key event") }
            NSApp.postEvent(event, atStart: false)
            guard let queued = NSApp.nextEvent(matching: .keyDown, until: Date().addingTimeInterval(0.03), inMode: .default, dequeue: true) else {
                throw AppError("No queued Escape event")
            }
            NSApp.sendEvent(queued)
        }
        func captured(_ label: String) async throws -> Data {
            guard let player = model.player, let item = player.currentItem else { throw AppError("No displayed preview item") }
            let output = AVPlayerItemVideoOutput(pixelBufferAttributes: [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA])
            item.add(output)
            defer { item.remove(output) }
            let time = CMTime(seconds: model.playheadS, preferredTimescale: 600)
            await player.seek(to: time, toleranceBefore: .zero, toleranceAfter: .zero)
            try await wait("paused rendered frame \(label)") { output.hasNewPixelBuffer(forItemTime: time) }
            guard let buffer = output.copyPixelBuffer(forItemTime: time, itemTimeForDisplay: nil) else { throw AppError("No paused preview pixels") }
            let image = CIImage(cvPixelBuffer: buffer)
            guard let cg = CIContext().createCGImage(image, from: image.extent),
                  let png = NSBitmapImageRep(cgImage: cg).representation(using: .png, properties: [:]) else { throw AppError("Could not save preview pixels") }
            try png.write(to: directory.appendingPathComponent(label+".png"))
            print("FRAME \(label) bytes=\(png.count) item=\(ObjectIdentifier(item))")
            return png
        }
        try check(field("clip.motion.apply") == nil, "Motion still requires Apply")
        let revision = model.editRevision
        try await enter("clip.motion.scale", "120")
        if let editor = native.firstResponder as? NSTextView {
            editor.selectAll(nil)
            editor.copy(nil)
            editor.cut(nil)
            editor.paste(nil)
            try check(editor.string == "120", "Numeric copy/cut/paste did not preserve editable text")
        }
        try await Task.sleep(nanoseconds: 30_000_000)
        try check(model.editRevision == revision && requests.values.isEmpty, "Typing persisted motion")
        submit()
        try await accepted(revision)
        try check(text(field("clip.motion.scale")) == "120" && model.inspectedTrackClip?.motion?.scale == 1.2, "Successful accepted scale120 rolled back")
        if ProcessInfo.processInfo.environment["GRAYCUT_MOTION_REPRO"] == "1" { return true }
        let reviewCase = ProcessInfo.processInfo.environment["GRAYCUT_MOTION_REVIEW_CASE"]
        if reviewCase == nil || reviewCase == "units" {
            let fractional = ClipMotion(offsetX: 0.49, offsetY: -0.49, scale: 1.204)
            guard await model.sendEdit(["kind": "timeline_edit", "action": "clip_motion", "clip_id": picture.id,
                                        "motion": ["offset_x": fractional.offsetX, "offset_y": fractional.offsetY, "scale": fractional.scale]],
                                       on: owner, expectedRevision: model.editRevision) != nil,
                  let current = model.inspectedTrackClip else { throw AppError("Could not create saved fractional motion") }
            let untouched = ClipMotionDraft(model: model, clip: current, size: CGSize(width: 160, height: 90))
            try check(untouched.texts == ["80", "45", "120"], "Saved motion fields still show fractional units: \(untouched.texts)")
            let count = requests.values.count
            let before = model.editRevision
            untouched.begin()
            untouched.commit()
            await Task.yield()
            try await wait("untouched rounded fields settle") { model.brollMutationCount == 0 }
            try check(requests.values.count == count && model.editRevision == before && model.inspectedTrackClip?.motion == fractional,
                      "Focusing unchanged rounded fields rewrote saved fractional motion")
            untouched.cancel()
            for (id, input, motion) in [
                ("clip.motion.x", "100", ClipMotion(offsetX: 20, offsetY: -0.49, scale: 1.204)),
                ("clip.motion.scale", "130", ClipMotion(offsetX: 0.49, offsetY: -0.49, scale: 1.3))
            ] {
                let before = model.editRevision
                try await enter(id, input)
                submit()
                try await accepted(before)
                try check(model.inspectedTrackClip?.motion == motion,
                          "Editing \(id) changed untouched fractional motion: \(String(describing: model.inspectedTrackClip?.motion))")
                let committed = model.editRevision
                model.undo()
                try await accepted(committed)
                try check(model.inspectedTrackClip?.motion == fractional, "Undo lost exact fractional motion")
            }
            let beforeFractionalUndo = model.editRevision
            model.undo()
            try await accepted(beforeFractionalUndo)
            let small = ClipMotion(offsetX: 0.49, offsetY: -0.49, scale: 0.004)
            let beforeSmall = model.editRevision
            guard await model.sendEdit(["kind": "timeline_edit", "action": "clip_motion", "clip_id": picture.id,
                                        "motion": ["offset_x": small.offsetX, "offset_y": small.offsetY, "scale": small.scale]],
                                       on: owner, expectedRevision: beforeSmall) != nil else { throw AppError("Could not save sub-percent motion") }
            try await enter("clip.motion.x", "100")
            let beforeSmallMove = model.editRevision
            submit()
            try await accepted(beforeSmallMove)
            try check(model.inspectedTrackClip?.motion == ClipMotion(offsetX: 20, offsetY: small.offsetY, scale: small.scale),
                      "A coordinate edit changed or rejected untouched sub-percent scale")
            let movedSmall = model.editRevision
            model.undo()
            try await accepted(movedSmall)
            let savedSmall = model.editRevision
            model.undo()
            try await accepted(savedSmall)
            for (id, input, shown, motion) in [
                ("clip.motion.x", "55.6", "56", ClipMotion(offsetX: -24, offsetY: 0, scale: 1.2)),
                ("clip.motion.y", "55.6", "56", ClipMotion(offsetX: 0, offsetY: 11, scale: 1.2)),
                ("clip.motion.scale", "130.6", "131", ClipMotion(offsetX: 0, offsetY: 0, scale: 1.31))
            ] {
                let before = model.editRevision
                try await enter(id, input)
                submit()
                try await accepted(before)
                try check(text(field(id)) == shown && model.inspectedTrackClip?.motion == motion, "Accepted numeric motion did not use whole units")
                let committed = model.editRevision
                model.undo()
                try await accepted(committed)
            }
            print("PASS whole-unit fields, accepted typing, exact untouched fractional components and sub-percent scale")
            if reviewCase == "units" { return true }
        }
        if let project = ProcessInfo.processInfo.environment["GRAYCUT_MOTION_PROJECT"], reviewCase == nil || reviewCase == "revision" {
            for trigger in ["Enter", "mouse-up"] {
                guard let current = model.inspectedTrackClip else { throw AppError("No external revision clip") }
                let beforeMute = model.editRevision
                guard await model.sendEdit(["kind": "timeline_edit", "action": "track_settings", "track_id": current.trackId, "muted": true],
                                           on: owner, expectedRevision: beforeMute) != nil else { throw AppError("Could not create unrelated track edit") }
                try await accepted(beforeMute)
                let delayed = ClipMotionDraft(model: model, clip: current, size: CGSize(width: 160, height: 90))
                let basePixels = try await captured("revision-\(trigger)-base")
                delayed.begin()
                delayed.change("40", at: 0)
                let draftPixels = try await captured("revision-\(trigger)-draft")
                let beforeUndo = model.editRevision
                let generation = model.timelineGestureGeneration
                model.undo()
                try await accepted(beforeUndo)
                let undoneRevision = model.editRevision
                let historyURL = URL(fileURLWithPath: project).appendingPathComponent("edits.json")
                let undoneHistory = try Data(contentsOf: historyURL)
                try undoneHistory.write(to: directory.appendingPathComponent("revision-\(trigger)-before.json"))
                try check(model.inspectedTrackClip?.motion == current.motion && model.timelineGestureGeneration == generation,
                          "Unrelated Undo changed motion or cancelled the gesture before the delayed callback")
                delayed.change("55", at: 0)
                delayed.accept(model.inspectedTrackClip?.motion, revision: undoneRevision)
                let deliveredTexts = delayed.texts
                let restoredPixels = try await captured("revision-\(trigger)-restored")
                let count = requests.values.count
                delayed.commit()
                delayed.commit()
                await Task.yield()
                try await wait("late \(trigger) settles") { model.brollMutationCount == 0 && !model.previewRebuilding }
                let savedHistory = try Data(contentsOf: historyURL)
                try savedHistory.write(to: directory.appendingPathComponent("revision-\(trigger)-after.json"))
                print("REVISION \(trigger) undo=\(undoneRevision) final=\(model.editRevision) fields=\(deliveredTexts) extraRequests=\(requests.values.count-count) savedHistoryUnchanged=\(savedHistory == undoneHistory) pixelsRestored=\(restoredPixels == basePixels)")
                try check(model.editRevision == undoneRevision && requests.values.count == count && savedHistory == undoneHistory,
                          "Late \(trigger) saved stale motion after unrelated Undo and continued input")
                try check(deliveredTexts == ["80", "45", "120"] && draftPixels != basePixels && restoredPixels == basePixels,
                          "Delayed unrelated Undo callback did not reset draft text and pixels")
                delayed.begin()
                delayed.change("60", at: 0)
                try check(try await captured("revision-\(trigger)-fresh") != basePixels && delayed.texts[0] == "60",
                          "A fresh gesture after external cancellation could not preview")
                delayed.cancel()
            }
            print("PASS unrelated Undo with unchanged motion cancels continued input, late Enter and mouse-up, and saved history")
            if reviewCase == "revision" { return true }
        }
        if reviewCase == nil || reviewCase == "late" {
            guard let current = model.inspectedTrackClip else { throw AppError("No delayed acceptance clip") }
            let delayed = ClipMotionDraft(model: model, clip: current, size: CGSize(width: 160, height: 90))
            let beforeDelayed = model.editRevision
            delayed.begin()
            delayed.change("130", at: 2)
            delayed.commit()
            try await accepted(beforeDelayed)
            delayed.begin()
            delayed.change("60", at: 0)
            delayed.accept(model.inspectedTrackClip?.motion, revision: model.editRevision)
            try check(delayed.texts == ["60", "45", "130"], "A delayed accepted callback discarded newer uncommitted text")
            let acceptedRevision = model.editRevision
            model.undo()
            try await accepted(acceptedRevision)
            delayed.accept(model.inspectedTrackClip?.motion, revision: model.editRevision)
            try check(delayed.texts == ["80", "45", "120"], "An external Undo did not cancel newer uncommitted text")
            print("PASS delayed accepted callback retains newer text and external Undo cancels it")
            if reviewCase == "late" { return true }
        }
        if reviewCase == nil || reviewCase == "reset" {
            let beforeReset = model.editRevision
            let resetCount = requests.values.count
            model.chooseTimelineTool(.razor)
            try await Task.sleep(nanoseconds: 60_000_000)
            try check(model.inspectedTrackClip?.id == picture.id, "Tool change cleared the motion selection")
            try check(field("clip.motion.reset")?.accessibilityPerformPress?() == true, "Reset after tool change is unavailable")
            try await accepted(beforeReset)
            try check(ids.map { text(field($0)) } == ["80", "45", "100"] && requests.values.count == resetCount+1
                      && requests.values.last?["motion"] is NSNull, "Reset after tool change did not create one identity edit")
            let resetRevision = model.editRevision
            model.undo()
            try await accepted(resetRevision)
            try check(ids.map { text(field($0)) } == ["80", "45", "120"], "One Undo did not restore scale120 after tool-change Reset")
            model.chooseTimelineTool(.selection)
            print("PASS Reset after tool cancellation and one Undo")
            if reviewCase == "reset" { return true }
        }
        func rebuildInset(_ label: String) async throws -> AVPlayerItem {
            guard var updated = model.timeline, let old = model.player?.currentItem else { throw AppError("No inset rebuild context") }
            let revision = model.editRevision
            let generation = model.timelineGestureGeneration
            let count = requests.values.count
            let previous = updated.insetCrops[picture.assetId]?.x ?? 0
            updated.insetCrops[picture.assetId] = InsetCrop(x: previous+0.01, y: 0.1, width: 0.5, height: 0.5)
            updated.insets = [InsetAppearance(id: "motion-rebuild", startFrame: picture.startFrame, endFrame: picture.startFrame+picture.durationFrames)]
            await model.applyInsetTimeline(updated)
            guard let current = model.player?.currentItem else { throw AppError("Inset rebuild lost the player item") }
            try check(current !== old && !model.previewRebuilding && model.editRevision == revision
                      && model.timelineGestureGeneration == generation && requests.values.count == count,
                      "Inset rebuild did not replace the item at the same revision and generation")
            print("REBUILD \(label) old=\(ObjectIdentifier(old)) new=\(ObjectIdentifier(current)) revision=\(revision) generation=\(generation)")
            return old
        }
        if reviewCase == nil || reviewCase == "typing" {
            let beforeTyping = model.editRevision
            let typingCount = requests.values.count
            try await enter("clip.motion.x", "40")
            let draftPixels = try await captured("rebuild-typing-old-draft")
            let oldItem = try await rebuildInset("typing")
            let oldComposition = oldItem.videoComposition
            let rebuiltPixels = try await captured("rebuild-typing-accepted")
            guard let editor = native.firstResponder as? NSTextView else { throw AppError("Inset rebuild ended active typing") }
            editor.selectAll(nil)
            editor.insertText("55", replacementRange: editor.selectedRange())
            let continuedPixels = try await captured("rebuild-typing-continued")
            try check(continuedPixels != rebuiltPixels && continuedPixels != draftPixels && model.editRevision == beforeTyping
                      && requests.values.count == typingCount && oldItem.videoComposition === oldComposition,
                      "Continued typing did not update new-item pixels without history after inset rebuild")
            submit()
            try await accepted(beforeTyping)
            try check(requests.values.count == typingCount+1 && text(field("clip.motion.x")) == "55", "Rebuilt typing did not commit once")
            let committedRevision = model.editRevision
            model.undo()
            try await accepted(committedRevision)
            try check(ids.map { text(field($0)) } == ["80", "45", "120"], "One Undo did not restore motion after rebuilt typing")
            try await enter("clip.motion.x", "40")
            let cancelledItem = try await rebuildInset("typing-cancel")
            let cancelledComposition = cancelledItem.videoComposition
            let cancelBase = try await captured("rebuild-typing-cancel-base")
            guard let cancelEditor = native.firstResponder as? NSTextView else { throw AppError("No rebuilt text editor") }
            cancelEditor.selectAll(nil)
            cancelEditor.insertText("60", replacementRange: cancelEditor.selectedRange())
            try check(try await captured("rebuild-typing-cancel-draft") != cancelBase, "Rebuilt cancel draft did not render")
            try escape()
            try check(try await captured("rebuild-typing-cancel-restored") == cancelBase && cancelledItem.videoComposition === cancelledComposition
                      && requests.values.count == typingCount+1, "Escape restored the wrong renderer after inset rebuild")
            for projectChange in [false, true] {
                let label = projectChange ? "project" : "selection"
                try await enter("clip.motion.x", "40")
                let old = try await rebuildInset(label)
                let oldComposition = old.videoComposition
                let base = try await captured("rebuild-\(label)-base")
                guard let editor = native.firstResponder as? NSTextView else { throw AppError("No active rebuilt editor") }
                editor.selectAll(nil)
                editor.insertText("60", replacementRange: editor.selectedRange())
                try check(try await captured("rebuild-\(label)-draft") != base, "Rebuilt cancellation draft did not render")
                if projectChange { model.engine = EngineClient(requestHandler: { _, _ in throw AppError("Stale rebuilt draft reached another project") }) }
                model.clearSelection()
                native.makeFirstResponder(nil)
                try await Task.sleep(nanoseconds: 60_000_000)
                try check(try await captured("rebuild-\(label)-restored") == base && old.videoComposition === oldComposition
                          && requests.values.count == typingCount+1, "Selection or project change restored the wrong inset renderer")
                model.engine = owner
                model.selectTrackClip(model.timeline!.trackLayout!.clips.first { $0.id == picture.id }!)
                try await Task.sleep(nanoseconds: 60_000_000)
            }
            print("PASS inset replacement during typing, commit, one Undo, Escape, selection and project ownership")
            if reviewCase == "typing" { return true }
        }
        var count = requests.values.count
        var before = model.editRevision
        try await enter("clip.motion.x", "40")
        let item = model.player?.currentItem
        let left = try await captured("typed-x")
        try check(model.editRevision == before && requests.values.count == count && model.player?.currentItem === item, "Live X typing persisted or replaced the player item")
        submit()
        try await accepted(before)
        before = model.editRevision
        try await enter("clip.motion.y", "65")
        native.makeFirstResponder(nil)
        try await accepted(before)
        try check(ids.map { text(field($0)) } == ["40", "65", "120"], "Second edit or blur lost accepted values")
        before = model.editRevision
        count = requests.values.count
        try check(field("clip.motion.reset")?.accessibilityPerformPress?() == true, "Reset is unavailable")
        try await accepted(before)
        try check(ids.map { text(field($0)) } == ["80", "45", "100"] && requests.values.last?["motion"] is NSNull
                  && requests.values.count == count+1, "Reset did not create one identity edit")
        before = model.editRevision
        try await enter("clip.motion.scale", "50")
        submit()
        try await accepted(before)
        native.makeFirstResponder(nil)
        count = requests.values.count
        before = model.editRevision
        guard let rect = field("clip.motion.x")?.accessibilityFrame?() else { throw AppError("No scrub target") }
        var start = native.convertPoint(fromScreen: CGPoint(x: rect.midX, y: rect.midY))
        func mouse(_ type: NSEvent.EventType, dx: CGFloat = 0) throws {
            let event = try mouseEvent(type, at: CGPoint(x: start.x+dx, y: start.y))
            NSApp.postEvent(event, atStart: true)
            try check(sendMouseEvent(event), "No queued native scrub event")
        }
        if reviewCase == nil || reviewCase == "scrub" {
            try mouse(.leftMouseDown)
            try mouse(.leftMouseDragged, dx: 10)
            let oldItem = try await rebuildInset("scrub")
            let oldComposition = oldItem.videoComposition
            let rebuiltPixels = try await captured("rebuild-scrub-accepted")
            try mouse(.leftMouseDragged, dx: 25)
            let continuedPixels = try await captured("rebuild-scrub-continued")
            try check(continuedPixels != rebuiltPixels && model.editRevision == before && requests.values.count == count
                      && oldItem.videoComposition === oldComposition, "Continued scrub did not update new-item pixels without history after inset rebuild")
            try mouse(.leftMouseUp, dx: 25)
            try await accepted(before)
            try check(requests.values.count == count+1 && text(field("clip.motion.x")) == "105", "Rebuilt scrub did not commit once")
            before = model.editRevision
            model.undo()
            try await accepted(before)
            try check(ids.map { text(field($0)) } == ["80", "45", "50"], "One Undo did not restore motion after rebuilt scrub")
            count = requests.values.count
            before = model.editRevision
            print("PASS inset replacement during held scrub, commit and one Undo")
            if reviewCase == "scrub" { return true }
        }
        let initial = try await captured("scrub-before")
        try mouse(.leftMouseDown)
        try mouse(.leftMouseDragged, dx: 10.4)
        let middle = try await captured("scrub-middle")
        try mouse(.leftMouseDragged, dx: 25.4)
        let final = try await captured("scrub-final")
        try check(initial != middle && middle != final && left != final, "Scrub did not render changing paused preview frames before mouse-up")
        try check(model.editRevision == before && requests.values.count == count, "Scrub flooded edit history")
        try mouse(.leftMouseUp, dx: 25.4)
        try await accepted(before)
        try check(requests.values.count == count+1 && text(field("clip.motion.x")) == "105", "Scrub did not save exactly one edit")
        before = model.editRevision
        model.undo()
        try await accepted(before)
        try check(ids.map { text(field($0)) } == ["80", "45", "50"], "One Undo did not restore the prior motion")
        before = model.editRevision
        model.redo()
        try await accepted(before)
        try check(ids.map { text(field($0)) } == ["105", "45", "50"], "Redo did not retain accurate motion fields")
        for (id, value, label) in [("clip.motion.y", "55", "scrub-y"), ("clip.motion.scale", "60", "scrub-scale")] {
            guard let target = field(id)?.accessibilityFrame?() else { throw AppError("Missing numeric scrub target") }
            start = native.convertPoint(fromScreen: CGPoint(x: target.midX, y: target.midY))
            count = requests.values.count
            before = model.editRevision
            try mouse(.leftMouseDown)
            try mouse(.leftMouseDragged, dx: 10.4)
            let pixels = try await captured(label)
            try check(pixels != final && model.editRevision == before && requests.values.count == count, "Numeric scrub did not preview without history")
            try mouse(.leftMouseUp, dx: 10.4)
            try await accepted(before)
            try check(text(field(id)) == value && requests.values.count == count+1, "Numeric scrub did not save exactly once")
            before = model.editRevision
            model.undo()
            try await accepted(before)
            try check(ids.map { text(field($0)) } == ["105", "45", "50"], "Numeric scrub Undo did not restore prior motion")
        }
        guard let cancelTarget = field("clip.motion.x")?.accessibilityFrame?() else { throw AppError("Missing cancelled scrub target") }
        start = native.convertPoint(fromScreen: CGPoint(x: cancelTarget.midX, y: cancelTarget.midY))
        count = requests.values.count
        before = model.editRevision
        try mouse(.leftMouseDown)
        try mouse(.leftMouseDragged, dx: 10)
        let cancelledPixels = try await captured("scrub-cancel-draft")
        try escape()
        try await Task.sleep(nanoseconds: 60_000_000)
        try mouse(.leftMouseUp, dx: 10)
        let restoredPixels = try await captured("scrub-cancel-restored")
        try check(cancelledPixels != restoredPixels && model.editRevision == before && requests.values.count == count
                  && ids.map { text(field($0)) } == ["105", "45", "50"], "Escape did not discard a scrub")
        try mouse(.leftMouseDown)
        try mouse(.leftMouseDragged, dx: 15)
        model.undo()
        try await accepted(before)
        try mouse(.leftMouseUp, dx: 15)
        try check(requests.values.count == count && ids.map { text(field($0)) } == ["80", "45", "50"], "Undo during a scrub allowed a stale mouse-up commit")
        before = model.editRevision
        model.redo()
        try await accepted(before)
        count = requests.values.count
        for invalid in ["-", "", "NaN", "0", "0.4", "1e308", "1000.4", "1001"] {
            let composition = model.player?.currentItem?.videoComposition
            try await enter("clip.motion.scale", invalid)
            try check(model.player?.currentItem?.videoComposition === composition, "Invalid scale changed the preview")
            submit()
            try await Task.sleep(nanoseconds: 40_000_000)
        }
        try check(requests.values.count == count && text(field("clip.motion.scale")) == "50", "Bad or incomplete text persisted")
        for invalid in ["1000080.4", "1000081", "-1e308"] {
            let composition = model.player?.currentItem?.videoComposition
            try await enter("clip.motion.x", invalid)
            try check(model.player?.currentItem?.videoComposition === composition, "Invalid offset changed the preview")
            submit()
        }
        try await enter("clip.motion.x", "200")
        try escape()
        try await Task.sleep(nanoseconds: 60_000_000)
        try check(requests.values.count == count && text(field("clip.motion.x")) == "105", "Escape committed or retained a cancelled text draft")
        before = model.editRevision
        requests.holdEditReply = true
        try await enter("clip.motion.scale", "120")
        submit()
        try await wait("first rapid edit reaches the engine", settle: false) { requests.values.count == count+1 }
        try await enter("clip.motion.scale", "130")
        submit()
        requests.holdEditReply = false
        try await wait("two rapid accepted Enter edits") { requests.values.count == count+2 && model.inspectedTrackClip?.motion?.scale == 1.3 && model.brollMutationCount == 0 }
        try check(text(field("clip.motion.scale")) == "130" && model.editRevision == before+2, "Earlier accepted reply rolled back a newer edit")
        count = requests.values.count
        try await enter("clip.motion.x", "250")
        model.clearSelection()
        native.makeFirstResponder(nil)
        try await Task.sleep(nanoseconds: 100_000_000)
        try check(requests.values.count == count, "Selection change committed a stale draft")
        model.selectTrackClip(model.timeline!.trackLayout!.clips.first { $0.id == picture.id }!)
        try await Task.sleep(nanoseconds: 80_000_000)
        try check(text(field("clip.motion.x")) == "105" && text(field("clip.motion.scale")) == "130", "Selection restore retained temporary motion")
        before = model.editRevision
        try await enter("clip.motion.x", "300")
        model.undo()
        try await accepted(before)
        native.makeFirstResponder(nil)
        try await Task.sleep(nanoseconds: 60_000_000)
        try check(requests.values.count == count && text(field("clip.motion.x")) == "105" && text(field("clip.motion.scale")) == "120", "Undo during draft committed stale motion")
        requests.holdEditReply = true
        try check(field("clip.motion.reset")?.accessibilityPerformPress?() == true, "Rapid Reset is unavailable")
        try await wait("Reset reaches the engine and updates the field", settle: false) {
            requests.values.count == count+1 && text(field("clip.motion.scale")) == "100"
        }
        try await enter("clip.motion.scale", "120")
        submit()
        requests.holdEditReply = false
        try await wait("Reset followed by a second accepted edit") { requests.values.count == count+2 && model.brollMutationCount == 0 && model.inspectedTrackClip?.motion?.scale == 1.2 }
        try check(ids.map { text(field($0)) } == ["80", "45", "120"], "An in-flight Reset swallowed the following edit")
        count = requests.values.count
        for (value, discard) in [("130", false), ("140", true)] {
            requests.holdEditReply = true
            try await enter("clip.motion.scale", value)
            submit()
            try await wait("earlier Enter reaches the engine", settle: false) { requests.values.count == count+1 }
            if discard {
                try await enter("clip.motion.scale", "-")
                submit()
            } else {
                try await enter("clip.motion.x", "500")
                try escape()
            }
            requests.holdEditReply = false
            try await wait("earlier Enter survives a discarded draft") { requests.values.count == count+1 && model.brollMutationCount == 0 }
            try check(text(field("clip.motion.scale")) == value && text(field("clip.motion.x")) == "80", "Discarded text revived or erased a committed edit")
            count = requests.values.count
        }
        before = model.editRevision
        try await enter("clip.motion.scale", "120")
        submit()
        try await accepted(before)
        count = requests.values.count
        if let real = requests.real, let project = ProcessInfo.processInfo.environment["GRAYCUT_MOTION_PROJECT"] {
            let metadata = try ProjectBundle.open(URL(fileURLWithPath: project)).1
            let _: Data = try await real.call("project.open", ["project": project, "inputs": metadata.inputs])
            let _: AlignSummary = try await real.call("align", as: AlignSummary.self)
            let reopened: Timeline = try await real.call("timeline.get", as: Timeline.self)
            try check(reopened.trackLayout?.clips.first { $0.id == picture.id }?.motion == model.inspectedTrackClip?.motion, "Reopen lost accepted motion")
        }
        let replacement = EngineClient(requestHandler: { _, _ in throw AppError("Stale motion touched a replacement project") })
        let acceptedPixels = try await captured("project-before")
        try await enter("clip.motion.x", "400")
        let projectDraftPixels = try await captured("project-draft")
        model.engine = replacement
        model.clearSelection()
        native.makeFirstResponder(nil)
        try await Task.sleep(nanoseconds: 80_000_000)
        let projectRestoredPixels = try await captured("project-restored")
        try check(requests.values.count == count && projectDraftPixels != acceptedPixels && projectRestoredPixels == acceptedPixels,
                  "Project change committed a stale draft or retained temporary preview motion")
        model.engine = owner
        model.selectTrackClip(model.timeline!.trackLayout!.clips.first { $0.id == picture.id }!)
        try await Task.sleep(nanoseconds: 80_000_000)
        if requests.real == nil {
            var animated = model.inspectedTrackClip!
            animated.keyframePlan = KeyframePlan(scale: [[0, 1], [1, 1.5]])
            animated.keyframes = KeyframePlan(scale: [[0, 100], [1, 150]])
            model.timeline?.trackLayout?.clips = [animated]
            requests.clip = animated
            requests.delay = 150_000_000
            let resets = requests.values.count
            let draft = ClipMotionDraft(model: model, clip: animated, size: CGSize(width: 160, height: 90))
            draft.reset()
            draft.reset()
            try await wait("keyed Reset settles") { requests.values.count > resets && model.brollMutationCount == 0 }
            try await Task.sleep(nanoseconds: 350_000_000)
            try check(requests.values.count == resets+1, "Double Reset on keyed motion created more than one history entry")
            print("PASS double Reset on keyed motion submits one edit")
        }
        if let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) {
            host.cacheDisplay(in: host.bounds, to: bitmap)
            try bitmap.representation(using: .png, properties: [:])?.write(to: directory.appendingPathComponent("inspector.png"))
        }
        print("PASS motion wire identity, native picture pixels, zoom/focus geometry, single/mixed/audio/overlay inspectors, native successful Enter/blur, live paused pixels, scrub, Reset, Undo/Redo, rapid edits and cancellation")
        return true
    } catch {
        print("FAIL clip motion selfcheck: \(error)")
        return false
    }
}
