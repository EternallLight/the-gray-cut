import AVFoundation
import CoreGraphics
import Foundation
import ImageIO

private func rgb(_ image: CGImage, _ x: Int, _ y: Int) throws -> [Double] {
    var bytes = [UInt8](repeating: 0, count: 4)
    guard let context = CGContext(data: &bytes, width: 1, height: 1, bitsPerComponent: 8, bytesPerRow: 4,
                                  space: CGColorSpaceCreateDeviceRGB(), bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else {
        throw AppError("pixel context failed")
    }
    context.draw(image, in: CGRect(x: -x, y: -(image.height - 1 - y), width: image.width, height: image.height))
    return bytes.prefix(3).map { Double($0) / 255 }
}

private func isRed(_ c: [Double]) -> Bool { c[0] > 0.6 && c[1] < 0.35 && c[2] < 0.35 }
private func isGreen(_ c: [Double]) -> Bool { c[1] > 0.3 && c[0] < 0.25 && c[2] < 0.25 }
private func isBlue(_ c: [Double]) -> Bool { c[2] > 0.6 && c[0] < 0.3 && c[1] < 0.3 }
private func isYellow(_ c: [Double]) -> Bool { c[0] > 0.6 && c[1] > 0.6 && c[2] < 0.35 }
private func isBlack(_ c: [Double]) -> Bool { c.allSatisfy { $0 < 0.08 } }

private func frames(_ asset: AVAsset, _ video: AVVideoComposition?) -> AVAssetImageGenerator {
    let generator = AVAssetImageGenerator(asset: asset)
    generator.videoComposition = video
    generator.requestedTimeToleranceBefore = .zero
    generator.requestedTimeToleranceAfter = .zero
    return generator
}

private func save(_ image: CGImage, _ url: URL) throws {
    guard let destination = CGImageDestinationCreateWithURL(url as CFURL, "public.png" as CFString, 1, nil) else {
        throw AppError("Could not save \(url.lastPathComponent)")
    }
    CGImageDestinationAddImage(destination, image, nil)
    guard CGImageDestinationFinalize(destination) else { throw AppError("Could not finish \(url.lastPathComponent)") }
}

private func near(_ a: CGFloat, _ b: Double) -> Bool { abs(Double(a) - b) < 1e-3 }
private func isLight(_ c: [Double]) -> Bool { c.allSatisfy { $0 > 0.4 } }
private func close(_ a: [Double], _ b: [Double], _ tolerance: Double = 0.06) -> Bool { zip(a, b).allSatisfy { abs($0 - $1) < tolerance } }

let tallSelfCheckBackdrop = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
    .deletingLastPathComponent().deletingLastPathComponent().appendingPathComponent("assets/shorts-backdrop.png").path

@MainActor
func runTallLayoutSelfCheck(folder: String) async -> Bool {
    var ok = true
    func check(_ name: String, _ body: () throws -> Bool) {
        do {
            if try body() { print("PASS \(name)") } else { ok = false; print("FAIL \(name)") }
        } catch { ok = false; print("FAIL \(name): \(error)") }
    }
    let out = URL(fileURLWithPath: folder)
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-tall-\(UUID())")
    defer { try? FileManager.default.removeItem(at: root) }
    do {
        try FileManager.default.createDirectory(at: out, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let sources = [("take", "color=c=green:s=640x360:d=5,drawbox=x=144:y=0:w=32:h=360:color=red:t=fill", 640),
                       ("blue", "color=c=blue:s=640x360:d=5", 640), ("yellow", "color=c=yellow:s=480x360:d=5", 480),
                       ("narrow", "color=c=green:s=480x360:d=5", 480)]
        var assets: [String: AssetInfo] = [:]
        for (name, source, width) in sources {
            let url = root.appendingPathComponent("\(name).mp4")
            try generate(["-f", "lavfi", "-i", source, "-r", "30", "-c:v", "libx264", "-pix_fmt", "yuv420p", url.path], url)
            assets[name] = AssetInfo(id: name, path: url.path, filename: url.lastPathComponent, width: width, height: 360,
                                     fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: false)
        }
        func clip(_ id: String, _ track: String, _ start: Int, _ length: Int, origin: String = "placed") -> TrackClip {
            TrackClip(id: id, originId: id, originKind: origin, kind: "video", trackId: track, assetId: id,
                      startFrame: start, durationFrames: length, sourceIn: Rational(num: 0, den: 30),
                      sourceOut: Rational(num: length, den: 30), speed: 1, visible: true, opacity: 1,
                      policy: origin == "segment" ? "speech" : "screencast", talkingHead: false, suppressed: false)
        }
        let tracks = ["v1", "v2"].map { TimelineTrack(id: $0, kind: "video", name: $0, muted: false, gainDb: 0) }
        let bottomEdge = KeyframePlan(scale: [[0, 1], [1, 1]], position: [[0, 0, -960], [1, 0, -960]])
        func timeline(blueMotion: ClipMotion? = nil, blueKeys: KeyframePlan? = nil,
                      faces: [String: TallFace] = ["take": TallFace(x: 0.25, y: 0.5, found: true)],
                      copy: Bool = false, backdrop: String? = tallSelfCheckBackdrop) -> Timeline {
            var blue = clip("blue", "v2", 30, 30)
            blue.motion = blueMotion
            blue.keyframePlan = blueKeys
            var value = Timeline(timebase: 30, segments: [], assets: assets, sequenceFormat: SequenceFormat(width: 1080, height: 1920, fps: 30))
            value.trackLayout = TrackLayout(version: 1, tracks: tracks,
                                            clips: [clip("take", "v1", 0, 120, origin: "segment"), blue, clip("yellow", "v2", 75, 30)])
            value.tall = TallFacts(stacked: [[30, 60], [75, 105]], panelClips: ["blue", "yellow"], faces: faces, headTrack: "v1",
                                   backdrop: backdrop)
            if copy {
                var pasted = clip("take", "v3", 30, 30)
                pasted.id = "copy"
                pasted.sourceIn = Rational(num: 30, den: 30)
                pasted.sourceOut = Rational(num: 60, den: 30)
                pasted.provenance = ClipProvenance(kind: "segment", originId: "take", spanId: nil)
                pasted.keyframes = KeyframePlan(scale: [[1, 100], [2, 200]])
                pasted.keyframePlan = KeyframePlan(scale: [[1, 1], [2, 2]])
                value.trackLayout!.tracks.append(TimelineTrack(id: "v3", kind: "video", name: "v3", muted: false, gainDb: 0))
                value.trackLayout!.clips.append(pasted)
            }
            return value
        }
        func render(_ value: Timeline, _ frame: Int) throws -> CGImage {
            let built = try buildTrackComposition(value, layout: value.trackLayout!)
            return try frames(built.comp, built.video).copyCGImage(at: CMTime(value: Int64(frame), timescale: 30), actualTime: nil)
        }
        let size = CGSize(width: 1080, height: 1920)
        guard let backdrop = tallBackdrop(tallSelfCheckBackdrop, size: size) else {
            throw AppError("the backdrop picture \(tallSelfCheckBackdrop) cannot be read")
        }
        let card = tallRect(tallCard, size)
        let cardCentre = (Int(card.midX), Int(card.midY))
        let cardBorder = [(Int(card.midX), Int(card.minY) + 3), (Int(card.maxX) - 3, Int(card.midY)), (Int(card.minX) + 3, Int(card.midY))]
        let corner = (Int(card.minX) + 1, Int(card.minY) + 1)
        let attention = (Int(tallAttention.x), Int(tallAttention.y))
        let outside = (0..<9).flatMap { i in (0..<9).map { j in (20 + i * 130, 60 + j * 230) } }.filter { x, y in
            !CGRect(x: x, y: y, width: 1, height: 1).intersects(card.insetBy(dx: -4, dy: -4))
        }
        let probes: [Int: [(Int, Int)]] = [15: [(485, 960), (2, 960), (1077, 960), (2, 2), (1077, 1917)] + cardBorder,
                                           45: [cardCentre, (300, attention.1), corner] + cardBorder + outside,
                                           90: [cardCentre, (300, attention.1), corner] + cardBorder + outside]
        let zoomed = ClipMotion(offsetX: 0, offsetY: 0, scale: 1.5)

        check("placement table matches the engine") {
            let wide = CGSize(width: 1920, height: 1080), nest = CGRect(x: 0, y: 0, width: 360, height: 450)
            let face = CGPoint(x: 0.25, y: 0.4)
            let rows: [((scale: CGFloat, center: CGPoint), Double, Double, Double)] = [
                (tallFacePlacement(display: wide, face: CGPoint(x: 0.25, y: 0.5), size: size), 1.777778, 1338.333, 960),
                (tallFacePlacement(display: wide, face: CGPoint(x: 0.5, y: 0.5), size: size), 1.777778, 485, 960),
                (tallFacePlacement(display: wide, face: CGPoint(x: 0.05, y: 0.9), size: size), 1.777778, 1706.667, 960),
                (tallCardPlacement(display: wide, face: face, area: card), 0.416667, 1060, 595),
                (tallCardPlacement(display: CGSize(width: 1080, height: 1920), face: CGPoint(x: 0.5, y: 0.1), area: card), 0.333333, 860, 690),
                (tallScreencastPlacement(display: wide, size: size), 1.777778, 485, 960),
                (tallScreencastPlacement(display: CGSize(width: 3840, height: 2160), size: size), 0.888889, 485, 960),
                (tallScreencastPlacement(display: CGSize(width: 1080, height: 1920), size: size), 1, 540, 960),
                (tallScreencastPlacement(display: CGSize(width: 1080, height: 2400), size: size), 0.8, 485, 960),
                (tallCardPlacement(display: wide, face: face, area: nest), 0.416667, 380, 225)]
            let s1 = tallScreencastPlacement(display: wide, size: size)
            let motion = ClipMotion(offsetX: 30, offsetY: 0, scale: 1.2).transform(around: tallPoint(tallAttention, size))
            let moved = s1.center.applying(motion)
            return card == CGRect(x: 680, y: 370, width: 360, height: 450)
                && tallRect(tallCard, CGSize(width: 2160, height: 3840)) == CGRect(x: 1360, y: 740, width: 720, height: 900)
                && rows.allSatisfy { near($0.0.scale, $0.1) && near($0.0.center.x, $0.2) && near($0.0.center.y, $0.3) }
                && near(s1.scale * motion.a, 2.133333) && near(moved.x, 515) && near(moved.y, 950)
        }

        check("the layout wire values and screencast placements match the engine") {
            let wide = CGSize(width: 1920, height: 1080)
            let rows: [(String?, ShortsLayout, CGSize, CGFloat, CGPoint, CGPoint)] = [
                (nil, .faceCard, wide, 16.0 / 9, CGPoint(x: 485, y: 960), CGPoint(x: 485, y: 1010)),
                ("face_card", .faceCard, wide, 16.0 / 9, CGPoint(x: 485, y: 960), CGPoint(x: 485, y: 1010)),
                ("talking_head_below", .talkingHeadBelow, wide, 1280.0 / 1080, CGPoint(x: 540, y: 640), CGPoint(x: 540, y: 640)),
                ("talking_head_below", .talkingHeadBelow, CGSize(width: 1920, height: 1200), 1280.0 / 1200,
                 CGPoint(x: 540, y: 640), CGPoint(x: 540, y: 640)),
                ("wide_slice", .wideSlice, wide, 1, CGPoint(x: 485, y: 890), CGPoint(x: 540, y: 890)),
                ("headless", .headless, wide, 16.0 / 9, CGPoint(x: 485, y: 960), CGPoint(x: 485, y: 1010))]
            return try rows.allSatisfy { raw, layout, display, scale, centre, pivot in
                var wire: [String: Any] = ["stacked": [], "panel_clips": [], "faces": [:], "head_track": "v1"]
                wire["layout"] = raw
                let decoded = try EngineClient.decoder().decode(TallFacts.self, from: JSONSerialization.data(withJSONObject: wire))
                let placement = tallScreencastPlacement(display: display, size: size, layout: decoded.shortsLayout)
                return decoded.shortsLayout == layout && near(placement.scale, scale) && placement.center == centre
                    && decoded.shortsLayout.screencastPivot == pivot
            }
        }

        var reference: [Int: [[Double]]] = [:]
        check("a screencast moment shows the face in a bordered card over a full-frame screencast; a face moment fills the frame with no border") {
            let value = timeline()
            for (frame, points) in probes {
                let image = try render(value, frame)
                try save(image, out.appendingPathComponent("layout-\(frame).png"))
                reference[frame] = try points.map { try rgb(image, $0.0, $0.1) }
            }
            let f15 = reference[15]!, f45 = reference[45]!, f90 = reference[90]!
            let faceMoment = isRed(f15[0]) && f15[1...4].allSatisfy(isGreen) && f15.suffix(cardBorder.count).allSatisfy { isGreen($0) && !isLight($0) }
            let screen = try render(value, 45)
            let head = try rgb(screen, 485, 2), foot = try rgb(screen, 485, 1917)
            let blueMoment = isBlue(head) && isBlue(foot) && isRed(f45[0]) && isBlue(f45[1]) && isBlue(f45[2]) && f45[3..<(3 + cardBorder.count)].allSatisfy(isLight)
                && f45.suffix(outside.count).allSatisfy(isBlue)
            let yellowMoment = isRed(f90[0]) && isYellow(f90[1]) && isYellow(f90[2]) && f90[3..<(3 + cardBorder.count)].allSatisfy(isLight)
                && f90.suffix(outside.count).allSatisfy(isYellow)
            print("face moment \(f15.prefix(5)) border \(f45[3..<(3 + cardBorder.count)])")
            return faceMoment && blueMoment && yellowMoment
        }

        check("with the camera on the bottom edge of the screencast the backdrop shows below it, not black") {
            let image = try render(timeline(blueKeys: bottomEdge), 45)
            try save(image, out.appendingPathComponent("bottom-edge-45.png"))
            let above = try rgb(image, 300, 880), below = try rgb(image, 300, 1700), deep = try rgb(image, 1000, 1900)
            let want = try rgb(backdrop, 300, 1700), wantDeep = try rgb(backdrop, 1000, 1900)
            print("below the screencast \(below), backdrop \(want)")
            let face = try rgb(image, cardCentre.0, cardCentre.1)
            return isBlue(above) && !isBlack(below) && !isBlue(below) && close(below, want) && close(deep, wantDeep) && isRed(face)
        }

        check("without a backdrop picture the frame behind a small screencast stays black") {
            let image = try render(timeline(blueMotion: ClipMotion(offsetX: 0, offsetY: 0, scale: 0.2), backdrop: nil), 45)
            return try isBlue(rgb(image, attention.0, attention.1)) && isBlack(rgb(image, 485, 1700))
        }

        check("a screencast scaled down shows the backdrop around it") {
            let image = try render(timeline(blueMotion: ClipMotion(offsetX: 0, offsetY: 0, scale: 0.2)), 45)
            return try isBlue(rgb(image, attention.0, attention.1)) && close(rgb(image, 485, 1700), rgb(backdrop, 485, 1700))
                && close(rgb(image, 100, attention.1), rgb(backdrop, 100, attention.1))
        }

        check("the inset switch and inset appearances change nothing in a tall sequence") {
            var value = timeline()
            value.includeTalkingHead = false
            value.insets = [InsetAppearance(id: "a", startFrame: 0, endFrame: 120)]
            value.insetCrops = ["take": InsetCrop(x: 0.5, y: 0, width: 0.5, height: 1)]
            for (frame, points) in probes {
                let image = try render(value, frame)
                let colors = try points.map { try rgb(image, $0.0, $0.1) }
                guard zip(colors, reference[frame]!).allSatisfy({ close($0, $1, 0.02) }) else { return false }
            }
            return true
        }

        check("a talking head moved to another track still shows its face in the card") {
            var value = timeline()
            var moved = value.trackLayout!.clips[0]
            value.trackLayout!.clips[0].durationFrames = 60
            value.trackLayout!.clips[0].sourceOut = Rational(num: 60, den: 30)
            moved.id = "moved"
            moved.trackId = "v3"
            moved.startFrame = 60
            moved.durationFrames = 60
            moved.sourceOut = Rational(num: 60, den: 30)
            value.trackLayout!.tracks.append(TimelineTrack(id: "v3", kind: "video", name: "v3", muted: false, gainDb: 0))
            value.trackLayout!.clips.append(moved)
            let image = try render(value, 90)
            return try zip(probes[90]!.prefix(6), reference[90]!).allSatisfy { point, want in close(try rgb(image, point.0, point.1), want, 0.02) }
        }

        check("with no face record the take is centred on the attention line and still fills the frame") {
            let image = try render(timeline(faces: [:]), 15)
            let centre = try rgb(image, 485, 960), left = try rgb(image, 2, 960), right = try rgb(image, 1077, 960)
            return isGreen(centre) && !isBlack(left) && !isBlack(right)
        }

        check("a screencast at 150% stays under the face card") {
            let image = try render(timeline(blueMotion: zoomed), 45)
            return try isBlue(rgb(image, attention.0, attention.1)) && isRed(rgb(image, cardCentre.0, cardCentre.1))
                && isLight(rgb(image, cardBorder[0].0, cardBorder[0].1)) && isBlue(rgb(image, 485, 1700))
        }

        check("a pasted face copy with its scale animated is cut off at the card") {
            let image = try render(timeline(blueMotion: zoomed, copy: true), 45)
            return try isRed(rgb(image, cardCentre.0, cardCentre.1)) && isBlue(rgb(image, Int(card.minX) - 20, cardCentre.1))
                && isBlue(rgb(image, Int(card.maxX) + 20, cardCentre.1)) && isBlue(rgb(image, cardCentre.0, Int(card.maxY) + 20))
                && isBlue(rgb(image, corner.0, corner.1))
        }

        let movie = out.appendingPathComponent("tall.mp4")
        try? FileManager.default.removeItem(at: movie)
        let value = timeline()
        try await writeNativeMovie(value, to: movie)
        let written = AVURLAsset(url: movie)
        let movieSize = try await written.loadTracks(withMediaType: .video).first?.load(.naturalSize)
        check("the player and the MP4 agree at 1080x1920") {
            guard movieSize == CGSize(width: 1080, height: 1920) else { return false }
            let built = try buildTrackComposition(value, layout: value.trackLayout!)
            let player = frames(built.comp, built.video), file = frames(written, nil)
            for frame in [15, 45, 90] {
                let time = CMTime(value: Int64(frame), timescale: 30)
                let shown = try player.copyCGImage(at: time, actualTime: nil), saved = try file.copyCGImage(at: time, actualTime: nil)
                try save(shown, out.appendingPathComponent("player-\(frame).png"))
                try save(saved, out.appendingPathComponent("mp4-\(frame).png"))
                for (x, y) in probes[frame]!.prefix(6) {
                    let a = try rgb(shown, x, y), b = try rgb(saved, x, y)
                    guard close(a, b, 0.08) else { return false }
                }
            }
            return true
        }

        let zoomedValue = timeline(blueKeys: bottomEdge, copy: true)
        let zoomedMovie = out.appendingPathComponent("tall-zoomed.mp4")
        try? FileManager.default.removeItem(at: zoomedMovie)
        try await writeNativeMovie(zoomedValue, to: zoomedMovie)
        check("the player and the MP4 agree on the backdrop below a screencast and a zoomed face copy") {
            let built = try buildTrackComposition(zoomedValue, layout: zoomedValue.trackLayout!)
            let time = CMTime(value: 45, timescale: 30)
            let shown = try frames(built.comp, built.video).copyCGImage(at: time, actualTime: nil)
            let saved = try frames(AVURLAsset(url: zoomedMovie), nil).copyCGImage(at: time, actualTime: nil)
            try save(shown, out.appendingPathComponent("player-45-zoomed.png"))
            try save(saved, out.appendingPathComponent("mp4-45-zoomed.png"))
            return try [(300, 880), (300, 1700), (1000, 1900), cardCentre, cardBorder[0], corner].allSatisfy { x, y in
                close(try rgb(shown, x, y), try rgb(saved, x, y), 0.08)
            }
        }

        var wide = Timeline(timebase: 30, segments: [], assets: assets, sequenceFormat: SequenceFormat(width: 1920, height: 1080, fps: 30))
        wide.trackLayout = TrackLayout(version: 1, tracks: [tracks[0]], clips: [clip("narrow", "v1", 0, 60, origin: "segment")])
        let wideMovie = out.appendingPathComponent("wide.mp4")
        try? FileManager.default.removeItem(at: wideMovie)
        try await writeNativeMovie(wide, to: wideMovie)
        let wideSize = try await AVURLAsset(url: wideMovie).loadTracks(withMediaType: .video).first?.load(.naturalSize)
        check("a wide timeline still exports at 1920x1080") { wideSize == CGSize(width: 1920, height: 1080) }

        check("the coverage sheet blocks zooms and highlights in a tall sequence") {
            let model = AppModel()
            model.timeline = timeline()
            return Coverage.blocker(.zooms, model.coverageFacts(sectionIDs: [], clipIDs: []))
                == "Zooms and highlights are not used in tall sequences."
        }

        check("the Clip panel shows positions from where each tall clip rests, as the chat does") {
            let model = AppModel()
            let size = CGSize(width: 1080, height: 1920)
            model.timeline = timeline(blueMotion: ClipMotion(offsetX: 0, offsetY: 50, scale: 1))
            let clips = model.timeline!.trackLayout!.clips + [clip("take", "v1", 30, 30, origin: "segment")]
            let shown = clips.map { ClipMotionDraft(model: model, clip: $0, size: size, keys: false).texts }
            model.timeline = wide
            let flat = ClipMotionDraft(model: model, clip: clip("narrow", "v1", 0, 60, origin: "segment"),
                                       size: CGSize(width: 1920, height: 1080), keys: false).texts
            return shown == [["485", "960", "100"], ["485", "1060", "100"], ["485", "1010", "100"], ["860", "595", "100"]]
                && flat == ["960", "540", "100"]
        }

        check("the Clip panel shows a position key from the area under the playhead") {
            let model = AppModel()
            model.timeline = timeline()
            var take = model.timeline!.trackLayout!.clips[0]
            take.keyframes = KeyframePlan(position: [[0, 0, 0], [4, 0, 0]])
            model.timeline!.trackLayout!.clips[0] = take
            let expected: [(ShortsLayout, [String])] = [
                (.faceCard, ["860", "595", "100"]), (.wideSlice, ["860", "595", "100"]),
                (.talkingHeadBelow, ["540", "1600", "100"]), (.headless, ["485", "960", "100"])]
            return expected.allSatisfy { layout, stacked in
                model.timeline!.tall!.layout = layout
                return [0.5, 1.5].map { seconds in
                    model.playheadS = seconds
                    return ClipMotionDraft(model: model, clip: take, size: size).texts
                } == [["485", "960", "100"], stacked]
            }
        }

        var inspector = timeline()
        inspector.tall!.layout = .talkingHeadBelow
        if let blue = inspector.trackLayout?.clips.first(where: { $0.id == "blue" }), let asset = assets[blue.assetId] {
            try await checkTallMotionEntry(inspector, blue: blue, asset: asset, size: size)
            print("PASS typing the split screencast's resting centre saves a zero position key and reads it back")
        } else {
            throw AppError("Missing screencast for the motion entry check")
        }

        let unpin = pinShortsCaptionStyle()
        defer { unpin() }
        let narration = root.appendingPathComponent("speech.wav")
        try generate(["-f", "lavfi", "-i", "sine=frequency=440:duration=4:sample_rate=48000", narration.path], narration)
        let look = CaptionLook(id: "gallery", name: "Gallery", font: "Helvetica", weight: 700, size: 0.04,
                               fill: "#FFFFFF", box: CaptionBox(color: "#FF00FF", padding: 0.2, radius: 0),
                               spokenColor: "#FFFFFF", spokenScale: 1, capitals: false, lineLength: 20, lineCount: 1, lowerY: 0.8)
        let cue = CaptionCue(startMs: 0, endMs: 4000, words: [CaptionWord(text: "Layout test", startMs: 0, endMs: 4000, line: 0)])
        let top = (300, 2), bottom = (1077, 1917), faceCentre = (485, 960), bottomFace = (285, 1600)
        let aboveSlice = (300, 345), topOfSlice = (300, 355), bottomOfSlice = (300, 1425), belowSlice = (300, 1435)
        let aboveSeam = (300, 1275), belowSeam = (300, 1285)
        let checkPoints = [top, aboveSlice, topOfSlice, cardCentre, faceCentre, aboveSeam, belowSeam,
                           bottomOfSlice, belowSlice, bottomFace, bottom]
        func captionCentre(_ image: CGImage) throws -> CGPoint {
            func isCaption(_ x: Int, _ y: Int) throws -> Bool {
                let c = try rgb(image, x, y)
                return c[0] > 0.75 && c[1] < 0.3 && c[2] > 0.75
            }
            let rows = try (1240..<1340).filter { try isCaption(540, $0) }
            guard let top = rows.first, let bottom = rows.last else { throw AppError("Caption box is missing") }
            let columns = try (0..<image.width).filter { try isCaption($0, bottom - 2) }
            guard let left = columns.first, let right = columns.last else { throw AppError("Caption box has no width") }
            return CGPoint(x: Double(left + right + 1) / 2, y: Double(top + bottom + 1) / 2)
        }
        for layout in ShortsLayout.allCases {
            var value = timeline(blueKeys: KeyframePlan(scale: [[1, 1.2], [2, 1.2]]))
            value.tall!.layout = layout
            value.captions = CaptionsWire(style: look.id, look: look, cues: [cue])
            var audio = clip("take", "a1", 0, 120, origin: "segment")
            audio.id = "speech"
            audio.kind = "audio"
            value.trackLayout!.tracks.append(TimelineTrack(id: "a1", kind: "audio", name: "Narration", muted: false, gainDb: 0))
            value.trackLayout!.clips.append(audio)
            value.audioPaths = [audio.assetId: [audio.audioPolicy: narration.path]]
            let file = out.appendingPathComponent("\(layout.rawValue).mp4")
            try await writeNativeMovie(value, to: file)
            let written = AVURLAsset(url: file)
            let movieSize = try await written.loadTracks(withMediaType: .video).first?.load(.naturalSize)
            let audioDuration = try await written.loadTracks(withMediaType: .audio).first?.load(.timeRange).duration.seconds
            check("\(layout.rawValue) preview and MP4 agree in the gap and screencast, with centred captions and narration") {
                guard movieSize == size, let audioDuration, abs(audioDuration - 4) < 0.05 else { return false }
                let built = try buildTrackComposition(value, layout: value.trackLayout!)
                let player = frames(built.comp, built.video), movie = frames(written, nil)
                for frame in [15, 45] {
                    let covered = frame == 45
                    let time = CMTime(value: Int64(frame), timescale: 30)
                    let shown = try player.copyCGImage(at: time, actualTime: nil)
                    let saved = try movie.copyCGImage(at: time, actualTime: nil)
                    try save(shown, out.appendingPathComponent("\(layout.rawValue)-player-\(frame).png"))
                    try save(saved, out.appendingPathComponent("\(layout.rawValue)-mp4-\(frame).png"))
                    let centre = layout == .talkingHeadBelow && covered ? 1280.0 : 1300.0
                    let shownCaption = try captionCentre(shown), savedCaption = try captionCentre(saved)
                    let screen = try checkPoints.map { try rgb(shown, $0.0, $0.1) }
                    let encoded = try checkPoints.map { try rgb(saved, $0.0, $0.1) }
                    guard zip(screen, encoded).allSatisfy({ close($0, $1, 0.08) }),
                          abs(shownCaption.x - 540) <= 1, abs(savedCaption.x - 540) <= 2,
                          abs(shownCaption.y - centre) <= 1, abs(savedCaption.y - centre) <= 2 else { return false }
                    func colour(_ point: (Int, Int)) throws -> [Double] { try rgb(shown, point.0, point.1) }
                    func showsBackdrop(_ point: (Int, Int)) throws -> Bool {
                        try close(colour(point), rgb(backdrop, point.0, point.1))
                    }
                    if !covered {
                        if layout == .headless {
                            guard try checkPoints.allSatisfy(showsBackdrop) else { return false }
                        } else {
                            guard try isGreen(colour(top)) && isRed(colour(faceCentre)) && isGreen(colour(bottom)) else { return false }
                        }
                        continue
                    }
                    switch layout {
                    case .faceCard:
                        guard try isBlue(colour(top)) && isRed(colour(cardCentre)) && isBlue(colour(bottom)) else { return false }
                    case .wideSlice:
                        guard try showsBackdrop(aboveSlice) && isBlue(colour(topOfSlice)) && isRed(colour(cardCentre))
                            && isBlue(colour(bottomOfSlice)) && showsBackdrop(belowSlice) else { return false }
                    case .talkingHeadBelow:
                        guard try isBlue(colour(top)) && isBlue(colour(cardCentre)) && isBlue(colour(aboveSeam))
                            && isRed(colour(belowSeam)) && isRed(colour(bottomFace)) && isGreen(colour(bottom)) else { return false }
                    case .headless:
                        guard screen.allSatisfy(isBlue) else { return false }
                    }
                }
                return true
            }
        }
    } catch {
        print("FAIL tall layout self-check: \(error)")
        return false
    }
    return ok
}

@MainActor
private func checkTallMotionEntry(_ fixture: Timeline, blue: TrackClip, asset: AssetInfo, size: CGSize) async throws {
    let model = AppModel()
    defer { model.teardown() }
    var clip = blue
    clip.keyframes = KeyframePlan(position: [[0.5, 17, -22]])
    clip.keyframePlan = clip.keyframes.map { keyPlan($0, clip: clip, rate: 30) }
    var layout = fixture.trackLayout!
    layout.clips = [clip]
    model.timeline = fixture
    model.timeline!.trackLayout = layout
    model.playheadS = 1.5
    let expected = [[0.5, 0.0, 0.0]]
    let encoder = JSONEncoder()
    encoder.keyEncodingStrategy = .convertToSnakeCase
    var saved = clip
    saved.keyframes = KeyframePlan(position: expected)
    saved.keyframePlan = saved.keyframes.map { keyPlan($0, clip: saved, rate: 30) }
    layout.clips = [saved]
    let reply = try JSONSerialization.data(withJSONObject: ["revision": 1, "can_undo": true, "can_redo": false, "log": [],
        "timeline": ["timebase": 30, "segments": [], "track_layout": try JSONSerialization.jsonObject(with: encoder.encode(layout)),
                     "assets": [asset.id: ["id": asset.id, "path": asset.path, "filename": asset.filename, "width": asset.width, "height": asset.height,
                                          "fps": ["num": 30, "den": 1], "is_vfr": false, "has_audio": false]],
                     "sequence_format": try JSONSerialization.jsonObject(with: encoder.encode(fixture.sequenceFormat)),
                     "tall": try JSONSerialization.jsonObject(with: encoder.encode(fixture.tall!))]])
    model.engine = EngineClient(requestHandler: { method, params in
        guard method == "edits.apply", let op = params?["op"] as? [String: Any], op["action"] as? String == "clip_keyframes",
              op["setting"] as? String == "position", op["clip_id"] as? String == blue.id, op["keys"] as? [[Double]] == expected else {
            throw AppError("Unexpected position edit: \(method) \(String(describing: params))")
        }
        return reply
    })
    model.selectTrackClip(clip)
    let draft = ClipMotionDraft(model: model, clip: clip, size: size)
    guard draft.texts == ["557", "618", "100"] else { throw AppError("The inspector did not show the saved offset from (540, 640)") }
    draft.change("540", at: 0)
    draft.change("640", at: 1)
    draft.commit()
    let deadline = Date().addingTimeInterval(5)
    while model.editRevision < 1, model.errorMessage == nil, Date() < deadline { try await Task.sleep(nanoseconds: 10_000_000) }
    guard let updated = model.inspectedTrackClip, updated.keyframes?.position == expected,
          ClipMotionDraft(model: model, clip: updated, size: size).texts == ["540", "640", "100"] else {
        throw AppError(model.errorMessage ?? "The inspector did not round-trip a zero offset")
    }
}
