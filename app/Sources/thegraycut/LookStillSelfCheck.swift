import AVFoundation
import Foundation
import ImageIO
import UniformTypeIdentifiers

private func lookFrame(_ generator: AVAssetImageGenerator, _ seconds: Double) throws -> CGImage {
    generator.requestedTimeToleranceBefore = .zero
    generator.requestedTimeToleranceAfter = .zero
    return try generator.copyCGImage(at: pictureTime(seconds), actualTime: nil)
}

private func lookPixel(_ image: CGImage, _ x: Int, _ y: Int) -> [Int] {
    var bytes = [UInt8](repeating: 0, count: 4)
    let context = CGContext(data: &bytes, width: 1, height: 1, bitsPerComponent: 8, bytesPerRow: 4,
        space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    context.draw(image, in: CGRect(x: -x, y: -y, width: image.width, height: image.height))
    return bytes.prefix(3).map(Int.init)
}

private func saveLookFrame(_ image: CGImage, to url: URL) throws {
    guard let destination = CGImageDestinationCreateWithURL(url as CFURL, UTType.png.identifier as CFString, 1, nil)
    else { throw AppError("Could not write \(url.lastPathComponent)") }
    CGImageDestinationAddImage(destination, image, nil)
    guard CGImageDestinationFinalize(destination) else { throw AppError("Could not finish \(url.lastPathComponent)") }
}

@MainActor
private final class LookReplies {
    var entries: [String: [String: String]] = [:]
}

@MainActor
func runLookStillSelfCheck(folder: String) async -> Bool {
    do {
        func check(_ ok: Bool, _ words: String) throws {
            guard ok else { throw AppError(words) }
            print("PASS  \(words)")
        }
        let root = URL(fileURLWithPath: folder)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let take = root.appendingPathComponent("take.mp4")
        let screen = root.appendingPathComponent("screen.mp4")
        try generate(["-f", "lavfi", "-i", "color=c=red:s=640x360:r=30:d=3", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                      "-c:v", "libx264", "-c:a", "aac", "-pix_fmt", "yuv420p", "-shortest", take.path], take)
        try generate(["-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=3", "-c:v", "libx264", "-pix_fmt", "yuv420p", screen.path], screen)
        let conform = EffectTransform(scale: 1, centerX: 320, centerY: 180)
        let held = EffectTransform(scale: 1.6, centerX: 320, centerY: 180)
        let zoom = ZoomPlan(effectId: "z", status: "applied", rect: [0.1875, 0.1875, 0.625, 0.625],
            amount: 1.6, hold: held, startS: 0.2, inEndS: 0.7, outStartS: 1.9, endS: 2.4)
        let highlight = HighlightPlan(effectId: "h", status: "shown", startS: 1.0, endS: 1.6, fadeInS: 0.1, fadeOutS: 0.1,
            zoomId: "z", transform: held, frameRect: [120, 100, 200, 96], glow: [[1.0, 0], [1.1, 1], [1.5, 1], [1.6, 0]])
        let head = TrackClip(id: "head", originId: "head", originKind: "segment", kind: "video", trackId: "v1", assetId: "take",
            startFrame: 0, durationFrames: 90, sourceIn: Rational(num: 0, den: 30), sourceOut: Rational(num: 90, den: 30), speed: 1,
            visible: true, opacity: 1, policy: "speech", talkingHead: false, suppressed: false)
        var overlay = head
        overlay.id = "screen"; overlay.originKind = "overlay"; overlay.trackId = "v2"; overlay.assetId = "screen"
        overlay.policy = "screencast"; overlay.talkingHead = true
        overlay.effectPlan = EffectPlan(conform: conform, zooms: [zoom], highlights: [highlight])
        var sound = head
        sound.id = "sound"; sound.kind = "audio"; sound.trackId = "a1"; sound.policy = "source"
        let format = SequenceFormat(width: 640, height: 360, fps: 30)
        let assets = [
            "take": AssetInfo(id: "take", path: take.path, filename: take.lastPathComponent, width: 640, height: 360,
                              fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: true),
            "screen": AssetInfo(id: "screen", path: screen.path, filename: screen.lastPathComponent, width: 640, height: 360,
                                fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: false)]
        let layout = TrackLayout(version: 1, tracks: [
            TimelineTrack(id: "v1", kind: "video", name: "Head", muted: false, gainDb: 0),
            TimelineTrack(id: "v2", kind: "video", name: "Screen", muted: false, gainDb: 0),
            TimelineTrack(id: "a1", kind: "audio", name: "Sound", muted: false, gainDb: 0)], clips: [head, overlay, sound])
        let prepared = ["take": ["source": take.path]]
        var timeline = Timeline(timebase: 30, segments: [], assets: assets, sequenceFormat: format)
        timeline.trackLayout = layout
        timeline.insets = [InsetAppearance(id: "head", startFrame: 0, endFrame: 90)]
        timeline.insetCrops = ["take": InsetCrop(x: 0, y: 0, width: 1, height: 1)]
        var preparedTimeline = timeline
        preparedTimeline.audioPaths = prepared
        let movie = root.appendingPathComponent("look.mp4")
        try await writeNativeMovie(preparedTimeline, to: movie)
        let exported = AVAssetImageGenerator(asset: AVURLAsset(url: movie))
        let points = [(390, 180, "zoomed screen"), (220, 208, "highlight interior"), (220, 263, "gold border"),
                      (570, 70, "talking-head card"), (35, 180, "outside highlight")]
        for seconds in [1.2, 0.5] {
            let still = try await renderTimelineStill(timeline, at: seconds, crop: nil, width: 640)
            let frame = try lookFrame(exported, seconds)
            for (x, y, name) in points {
                let actual = lookPixel(still, x, y), expected = lookPixel(frame, x, y)
                try check(zip(actual, expected).allSatisfy { abs($0 - $1) <= 8 },
                          "still and MP4 match at \(seconds) s, \(name): \(actual) and \(expected)")
            }
            if seconds == 1.2 {
                try saveLookFrame(still, to: root.appendingPathComponent("still-1.2.png"))
                try saveLookFrame(frame, to: root.appendingPathComponent("movie-1.2.png"))
                try check(true, "saved both 1.2-second frames")
            }
        }
        var clean = timeline
        clean.trackLayout?.clips[1].effectPlan = nil
        let unedited = try await renderTimelineStill(clean, at: 1.2, crop: nil, width: 640)
        let zoomed = try await renderTimelineStill(timeline, at: 1.2, crop: nil, width: 640)
        try check(lookPixel(unedited, 390, 180) != lookPixel(zoomed, 390, 180), "the still draws the effects")
        let withoutZoom = try await renderTimelineStill(clean, at: 0.5, crop: nil, width: 640)
        let withZoom = try await renderTimelineStill(timeline, at: 0.5, crop: nil, width: 640)
        try check(lookPixel(withoutZoom, 35, 180) != lookPixel(withZoom, 35, 180), "the zoom changes the still before the highlight starts")

        let model = AppModel()
        defer { model.teardown() }
        model.soloTrackIDs = ["v1"]
        model.timeline = timeline
        let originalPreview = try await buildPreviewOffMain(preparedTimeline)
        let otherItem = AVPlayerItem(asset: originalPreview.comp)
        let playback = AVPlayer(playerItem: otherItem)
        model.playerFactory = { _ in playback }
        let replies = LookReplies()
        let engine = EngineClient(requestHandler: { method, params in
            switch method {
            case "audio.prepare":
                return try JSONSerialization.data(withJSONObject: ["paths": prepared])
            case "chat.reply":
                guard let params, let id = params["id"] as? String else { throw AppError("Missing reply id") }
                let fields = params.compactMapValues { $0 as? String }
                await MainActor.run { replies.entries[id] = fields }
                return Data(#"{"accepted":true}"#.utf8)
            default: throw AppError("Unexpected look request: \(method)")
            }
        })
        model.engine = engine
        let summary = AlignSummary(takes: 1, sentences: 0, segments: 0, spansCovered: 0, spansUncovered: 0,
                                   flaggedSegments: 0, seconds: 3)
        try await model.buildReview(timeline: preparedTimeline, spans: [], summary: summary, using: engine)
        model.timeline = timeline
        model.chat.turn = ChatTurn(token: "look", id: "look")

        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        func push(_ revision: Int, layout: TrackLayout) throws {
            let wireAssets = assets.mapValues { asset in
                ["id": asset.id, "path": asset.path, "filename": asset.filename, "width": asset.width,
                 "height": asset.height, "fps": ["num": 30, "den": 1], "is_vfr": false, "has_audio": asset.hasAudio] as [String: Any]
            }
            let payload: [String: Any] = [
                "timebase": 30, "segments": [], "assets": wireAssets, "sequence_format": ["width": 640, "height": 360, "fps": 30],
                "track_layout": try JSONSerialization.jsonObject(with: encoder.encode(layout)),
                "insets": [["id": "head", "start_frame": 0, "end_frame": 90]],
                "inset_crops": ["take": ["x": 0, "y": 0, "width": 1, "height": 1]]]
            let result: [String: Any] = ["revision": revision, "can_undo": false, "can_redo": false, "log": [], "timeline": payload]
            let line = try JSONSerialization.data(withJSONObject: ["jsonrpc": "2.0", "method": "timeline.changed", "params": ["result": result]])
            engine.handleLine(line)
        }
        func request(_ id: String, revision: Int, crop: [Double]? = nil) throws -> URL {
            let path = root.appendingPathComponent("\(id).jpg")
            try? FileManager.default.removeItem(at: path)
            var event: [String: Any] = ["kind": "still", "id": id, "revision": revision, "time_s": 1.2, "path": path.path, "width": 640]
            if let crop { event["crop"] = crop; event["width"] = 1280 }
            event["type"] = "request"
            event["turn_id"] = "look"
            let line = try JSONSerialization.data(withJSONObject: ["jsonrpc": "2.0", "method": "chat.event", "params": event])
            engine.handleLine(line)
            return path
        }
        let clock = ContinuousClock()
        func reply(_ id: String, within duration: Duration) async throws -> [String: Any] {
            let deadline = clock.now.advanced(by: duration)
            while replies.entries[id] == nil && clock.now < deadline {
                try await Task.sleep(nanoseconds: 20_000_000)
            }
            guard let reply = replies.entries[id] else { throw AppError("No reply for \(id)") }
            return reply
        }
        func jpeg(_ path: URL) throws -> CGImage {
            let data = try Data(contentsOf: path)
            guard data.starts(with: [0xff, 0xd8]), let source = CGImageSourceCreateWithData(data as CFData, nil),
                  let image = CGImageSourceCreateImageAtIndex(source, 0, nil)
            else { throw AppError("Missing JPEG at \(path.lastPathComponent)") }
            return image
        }

        try check(model.player === playback && model.soloTrackIDs == ["v1"] && playback.currentItem?.videoComposition == nil,
                  "the model has solo enabled and a separate player composition")
        let current = try request("current", revision: model.editRevision)
        let currentReply = try await reply("current", within: .seconds(5))
        let live = try jpeg(current)
        try check(currentReply["path"] as? String == current.path, "the current revision writes a JPEG and replies with its path")
        try check(zip(lookPixel(live, 570, 70), lookPixel(zoomed, 570, 70)).allSatisfy { abs($0 - $1) <= 8 },
                  "the request renders the timeline independently of solo and the player's composition")

        let cropped = try request("crop", revision: model.editRevision, crop: [0.5, 0, 0.5, 0.5])
        _ = try await reply("crop", within: .seconds(5))
        let crop = try jpeg(cropped)
        try check(crop.width == 1280 && crop.height == 720, "the request crops before scaling and preserves aspect ratio")

        let narrow = try request("narrow", revision: model.editRevision, crop: [0.5, 0, 0.125, 1])
        _ = try await reply("narrow", within: .seconds(5))
        let tall = try jpeg(narrow)
        try check(tall.width == 284 && tall.height == 1280, "a narrow crop fits inside the still size limit")

        var audioTail = timeline
        audioTail.trackLayout?.clips[2].startFrame = 90
        let stillInTail = try await renderTimelineStill(audioTail, at: 4, crop: nil, width: 640)
        try check(lookPixel(stillInTail, 320, 180) == [0, 0, 0], "an audio-only tail shows a black picture")

        let revision = model.editRevision
        let beforeKey = TimelineStills.key(model: model, seconds: 1.2)
        let beforeInset = await TimelineStills.shared.image(model: model, seconds: 1.2, width: 640)
        var withoutInset = timeline
        withoutInset.insets = []
        await model.applyInsetTimeline(withoutInset)
        let afterKey = TimelineStills.key(model: model, seconds: 1.2)
        let afterInset = await TimelineStills.shared.image(model: model, seconds: 1.2, width: 640)
        guard let beforeInset, let afterInset,
              let beforeImage = beforeInset.cgImage(forProposedRect: nil, context: nil, hints: nil),
              let afterImage = afterInset.cgImage(forProposedRect: nil, context: nil, hints: nil)
        else { throw AppError("Missing cached timeline tile") }
        try check(model.editRevision == revision && beforeKey != afterKey
                  && lookPixel(beforeImage, 570, 70) != lookPixel(afterImage, 570, 70),
                  "timeline tiles refresh after an inset update at the same edit revision")

        let future = try request("future", revision: model.editRevision + 1)
        try await Task.sleep(nanoseconds: 250_000_000)
        try check(replies.entries["future"] == nil && !FileManager.default.fileExists(atPath: future.path), "the request waits for its timeline revision")
        var newLayout = layout
        newLayout.tracks[1].visible = false
        try push(model.editRevision + 1, layout: newLayout)
        let futureReply = try await reply("future", within: .seconds(5))
        let pushed = try jpeg(future)
        var changed = timeline
        changed.trackLayout = newLayout
        let expected = try await renderTimelineStill(changed, at: 1.2, crop: nil, width: 640)
        let pushedPixel = lookPixel(pushed, 220, 208), changedPixel = lookPixel(expected, 220, 208)
        try check(futureReply["path"] as? String == future.path && pushedPixel != lookPixel(live, 220, 208)
                  && zip(pushedPixel, changedPixel).allSatisfy { abs($0 - $1) <= 8 },
                  "the waiting still shows the pushed revision: \(pushedPixel) and \(changedPixel)")

        var deleted = layout, soundOnly = layout, hidden = layout
        deleted.clips = []
        soundOnly.clips = [sound]
        for index in 0...1 { hidden.tracks[index].visible = false }
        for (name, bare) in [("no clips", deleted), ("only sound", soundOnly), ("hidden video tracks", hidden)] {
            try push(model.editRevision + 1, layout: bare)
            _ = try request(name, revision: model.editRevision + 1)
            let refused = try await reply(name, within: .seconds(5))
            try check(refused["error"] as? String == "There is no picture on the timeline.", "\(name): the chat hears that there is no picture")
            let empty = await TimelineStills.shared.image(model: model, seconds: 1.2, width: 640)
            try check(empty == nil, "\(name): the small picture is empty")
            try push(model.editRevision + 1, layout: layout)
            let back = try request("\(name) undone", revision: model.editRevision + 1)
            let returned = try await reply("\(name) undone", within: .seconds(5))
            let tile = await TimelineStills.shared.image(model: model, seconds: 1.2, width: 640)
            try check(returned["path"] as? String == back.path && tile != nil, "\(name): the picture is back after the edit is undone")
        }

        _ = try request("old", revision: model.editRevision - 1)
        let old = try await reply("old", within: .seconds(1))
        let moved = "The timeline changed again before the picture was made."
        try check(old["error"] as? String == moved, "a request for an older revision fails immediately")
        _ = try request("missing", revision: model.editRevision + 1)
        let start = clock.now
        let missing = try await reply("missing", within: .seconds(17))
        try check(missing["error"] as? String == moved && clock.now - start >= .seconds(14),
                  "a revision that never arrives times out after fifteen seconds")
        print("PASS look still self-check")
        return true
    } catch {
        print("FAIL look still self-check: \(error)")
        return false
    }
}
