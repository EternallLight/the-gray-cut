import AVFoundation
import CoreGraphics
import CoreText
import Foundation
import QuartzCore

private struct Bitmap {
    let width: Int
    let height: Int
    let bytes: [UInt8]

    init(_ image: CGImage) {
        width = image.width
        height = image.height
        var bytes = [UInt8](repeating: 0, count: image.width * image.height * 4)
        let context = CGContext(data: &bytes, width: image.width, height: image.height, bitsPerComponent: 8, bytesPerRow: image.width * 4,
                                space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
        context.draw(image, in: CGRect(x: 0, y: 0, width: image.width, height: image.height))
        self.bytes = bytes
    }

    func alpha(_ x: Int, _ y: Int) -> Double { Double(bytes[(y * width + x) * 4 + 3]) }

    func colour(_ x: Int, _ y: Int) -> [Double] {
        let i = (y * width + x) * 4, a = max(Double(bytes[i + 3]), 1)
        return (0..<3).map { Double(bytes[i + $0]) * 255 / a }
    }
}

private func channels(_ hex: String) -> [Double] { captionColor(hex).components!.prefix(3).map { Double($0) * 255 } }

private func close(_ a: [Double], _ b: [Double], _ limit: Double) -> Bool { zip(a, b).allSatisfy { abs($0 - $1) <= limit } }

private func isCaptionWhite(_ c: [Double]) -> Bool { c.allSatisfy { $0 > 215 } }
private func isCaptionYellow(_ c: [Double]) -> Bool { c[0] > 180 && c[1] > 160 && c[2] < 90 }

private func band(_ image: CGImage, _ centre: Int) -> (white: Int, yellow: Int, points: [(Int, Int)]) {
    let map = Bitmap(image)
    var white = 0, yellow = 0, points: [(Int, Int)] = []
    for y in stride(from: max(centre - 60, 2), to: min(centre + 60, map.height - 2), by: 2) {
        for x in stride(from: 2, to: map.width - 2, by: 2) {
            let c = map.colour(x, y)
            let kind = isCaptionWhite(c) ? 1 : isCaptionYellow(c) ? 2 : 0
            if kind == 1 { white += 1 } else if kind == 2 { yellow += 1 }
            if kind > 0, points.count < 5, x % 40 == 0,
               [(-2, 0), (2, 0), (0, -2), (0, 2)].allSatisfy({ isCaptionWhite(map.colour(x + $0.0, y + $0.1)) == (kind == 1)
                   && isCaptionYellow(map.colour(x + $0.0, y + $0.1)) == (kind == 2) }) {
                points.append((x, y))
            }
        }
    }
    return (white, yellow, points)
}

private func captionCentre(_ image: CGImage) -> Double? { captionMiddle(image)?.y }

private func captionMiddle(_ image: CGImage) -> (x: Double, y: Double)? {
    let map = Bitmap(image)
    var minX = Int.max, maxX = Int.min, sum = 0.0, count = 0
    for y in stride(from: 0, to: map.height, by: 2) {
        for x in stride(from: 0, to: map.width, by: 2) where isCaptionWhite(map.colour(x, y)) || isCaptionYellow(map.colour(x, y)) {
            sum += Double(y)
            count += 1
            minX = min(minX, x)
            maxX = max(maxX, x)
        }
    }
    return count == 0 ? nil : (Double(minX + maxX) / 2, sum / Double(count))
}

private func yellowMean(_ image: CGImage, _ centre: Int) -> [Double] {
    let map = Bitmap(image)
    var sum = [0.0, 0, 0], count = 0.0
    for y in max(centre - 60, 0)..<min(centre + 60, map.height) {
        for x in 0..<map.width {
            let c = map.colour(x, y)
            guard isCaptionYellow(c) else { continue }
            sum = zip(sum, c).map(+)
            count += 1
        }
    }
    return sum.map { $0 / max(count, 1) }
}

func pinShortsCaptionStyle() -> () -> Void {
    let defaults = UserDefaults.standard, arguments = defaults.volatileDomain(forName: UserDefaults.argumentDomain)
    defaults.setVolatileDomain(arguments.merging([AppSettings.shortsCaptionFontKey: "DM Sans", AppSettings.shortsSpokenColorKey: "#FFBE4B"]) { $1 },
                               forName: UserDefaults.argumentDomain)
    return { defaults.setVolatileDomain(arguments, forName: UserDefaults.argumentDomain) }
}

private func generator(_ asset: AVAsset, _ video: AVVideoComposition?) -> AVAssetImageGenerator {
    let value = AVAssetImageGenerator(asset: asset)
    value.videoComposition = video
    value.requestedTimeToleranceBefore = .zero
    value.requestedTimeToleranceAfter = .zero
    return value
}

private func savePNG(_ image: CGImage, _ url: URL) throws {
    guard let destination = CGImageDestinationCreateWithURL(url as CFURL, "public.png" as CFString, 1, nil) else {
        throw AppError("Could not save \(url.lastPathComponent)")
    }
    CGImageDestinationAddImage(destination, image, nil)
    guard CGImageDestinationFinalize(destination) else { throw AppError("Could not finish \(url.lastPathComponent)") }
}

private let fixtureCue = CaptionCue(startMs: 0, endMs: 3000, words: [
    CaptionWord(text: "ONE", startMs: 0, endMs: 500, line: 0), CaptionWord(text: "TWO", startMs: 500, endMs: 1000, line: 0),
    CaptionWord(text: "THREE", startMs: 1000, endMs: 1500, line: 1), CaptionWord(text: "FOUR", startMs: 1500, endMs: 3000, line: 1)])

private func captionCue(_ lines: [[String]]) -> CaptionCue {
    CaptionCue(startMs: 0, endMs: 3000, words: lines.enumerated().flatMap { row, texts in
        texts.map { CaptionWord(text: $0, startMs: 0, endMs: 3000, line: row) } })
}

private func gaps(_ cue: CaptionCue, _ layout: CaptionLayout) -> [(String, CGFloat)] {
    cue.words.indices.dropLast().filter { cue.words[$0].line == cue.words[$0 + 1].line }.map {
        ("\(layout.texts[$0])|\(layout.texts[$0 + 1])", layout.rects[$0 + 1].minX - layout.rects[$0].maxX)
    }
}

@MainActor
func runCaptionSelfCheck(folder: String, looksPath: String) async -> Bool {
    var ok = true
    let unpin = pinShortsCaptionStyle()
    defer { unpin() }
    func check(_ name: String, _ body: () throws -> Bool) {
        do {
            if try body() { print("PASS \(name)") } else { ok = false; print("FAIL \(name)") }
        } catch { ok = false; print("FAIL \(name): \(error)") }
    }
    let out = URL(fileURLWithPath: folder)
    let root = FileManager.default.temporaryDirectory.appendingPathComponent("graycut-captions-\(UUID())")
    defer { try? FileManager.default.removeItem(at: root) }
    do {
        try FileManager.default.createDirectory(at: out, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let looksData = try Data(contentsOf: URL(fileURLWithPath: looksPath))
        let looks = try EngineClient.decoder().decode([CaptionLook].self, from: looksData)
        guard looks.count == 3 else { throw AppError("expected three looks, found \(looks.count)") }
        let punch = looks[0], tall = CGSize(width: 1080, height: 1920), wide = CGSize(width: 1920, height: 1080)

        check("a timeline reply with captions decodes every look, and one without has none") {
            let raw = try JSONSerialization.jsonObject(with: looksData) as! [[String: Any]]
            let base: [String: Any] = ["timebase": 30, "segments": [Any](), "assets": [String: Any](), "sequence_format": ["width": 1080, "height": 1920, "fps": 30]]
            let cue: [String: Any] = ["start_ms": 0, "end_ms": 3000, "words": fixtureCue.words.map {
                ["text": $0.text, "start_ms": $0.startMs, "end_ms": $0.endMs, "line": $0.line] }]
            let plain = try EngineClient.decoder().decode(Timeline.self, from: JSONSerialization.data(withJSONObject: base))
            return try plain.captions == nil && zip(raw, looks).allSatisfy { json, look in
                var reply = base
                reply["captions"] = ["style": "default", "look": json, "cues": [cue]]
                let decoded = try EngineClient.decoder().decode(Timeline.self, from: JSONSerialization.data(withJSONObject: reply)).captions
                return decoded == CaptionsWire(style: "default", look: look, cues: [fixtureCue])
            }
        }

        check("Punch, Boxed and Clean resolve to their faces and an unknown font falls back to Helvetica Neue Bold") {
            var missing = punch
            missing.font = "No Such Font"
            let names = (looks + [missing]).map { CTFontCopyPostScriptName(captionFont($0, size: 40)) as String }
            print("fonts \(names)")
            return names == ["AvenirNext-Heavy", "HelveticaNeue-Bold", "AvenirNext-DemiBold", "HelveticaNeue-Bold"]
        }

        func picture(_ time: Double, look: CaptionLook = punch, isTall: Bool = true, size: CGSize = tall, cues: [CaptionCue] = [fixtureCue]) -> CaptionPicture? {
            captionFrame(CaptionTrack(cues: cues, look: look, tall: isTall), time: time, size: size)
        }

        check("the cue and the spoken word follow the time") {
            guard let first = picture(0.25), let second = picture(0.75), let later = picture(0.99) else { return false }
            return picture(3.1) == nil && picture(-0.01) == nil && Bitmap(first.image).bytes != Bitmap(second.image).bytes
                && second.image === later.image
                && picture(0.25, cues: [CaptionCue(startMs: 0, endMs: 3000, words: [])]) == nil
        }

        func coloursHold(_ look: CaptionLook) -> Bool {
            let layout = captionLayout(fixtureCue, look: look, size: tall)
            let map = Bitmap(drawCaption(fixtureCue, spoken: 1, look: look, size: tall))
            let outline = look.outline.map { channels($0.color) }
            func share(_ word: Int, _ hex: String) -> Double {
                let rect = layout.rects[word], target = channels(hex)
                var total = 0, hits = 0
                for y in Int(rect.minY)..<Int(rect.maxY) {
                    for x in Int(rect.minX)..<Int(rect.maxX) where map.alpha(x, y) > 200 {
                        let c = map.colour(x, y)
                        if let outline, close(c, outline, 40) { continue }
                        total += 1
                        if close(c, target, 40) { hits += 1 }
                    }
                }
                return total == 0 ? 0 : Double(hits) / Double(total)
            }
            let spoken = share(1, look.spokenColor), fill = share(0, look.fill)
            print("\(look.id): spoken \(String(format: "%.2f", spoken)) fill \(String(format: "%.2f", fill))")
            return spoken > 0.6 && fill > 0.6
        }

        check("the spoken word takes the spoken colour and the others keep the fill") { looks.allSatisfy(coloursHold) }

        check("tall sequences take the Shorts font and spoken colour, wide ones keep the look") {
            let installed = captionFontInstalled("DM Sans")
            print("DM Sans installed: \(installed)")
            func captioned(tall: Bool) -> Timeline {
                var value = Timeline(timebase: 30, segments: [], assets: [:],
                                     sequenceFormat: SequenceFormat(width: tall ? 1080 : 1920, height: tall ? 1920 : 1080, fps: 30))
                value.tall = tall ? TallFacts(stacked: [], panelClips: [], faces: [:], headTrack: "v1") : nil
                value.captions = CaptionsWire(style: "default", look: punch, cues: [fixtureCue])
                return value
            }
            var expected = punch, fallback = punch
            expected.spokenColor = "#FFBE4B"
            expected.font = installed ? "DM Sans" : "Avenir Next"
            fallback.spokenColor = "#FFBE4B"
            guard let tallLook = captionTrack(captioned(tall: true), style: .standard)?.look,
                  let wideLook = captionTrack(captioned(tall: false), style: .standard)?.look,
                  let missing = captionTrack(captioned(tall: true), style: ShortsCaptionStyle(font: "No Such Font", spokenColor: "#FFBE4B"))?.look
            else { return false }
            return tallLook == expected && wideLook == punch && missing == fallback
                && (!installed || CTFontCopyFamilyName(captionFont(tallLook, size: 40)) as String == "DM Sans")
        }

        check("the spoken word is drawn in the Shorts colour") { coloursHold(shortsLook(punch, style: .standard)) }

        check("tall captions centre on (540, 1300) in face and screencast moments with lines at most 800 px, wide ones stay low") {
            let centre = { (frame: Int, isTall: Bool, size: CGSize) -> CGPoint? in
                picture(Double(frame) / 30, isTall: isTall, size: size)
                    .map { CGPoint(x: $0.origin.x + CGFloat($0.image.width) / 2, y: $0.origin.y + CGFloat($0.image.height) / 2) }
            }
            guard let face = centre(29, true, tall), let screen = centre(30, true, tall), let later = centre(60, true, tall),
                  let flat = centre(15, false, wide) else { return false }
            let long = CaptionCue(startMs: 0, endMs: 3000, words: [CaptionWord(text: String(repeating: "W", count: 40), startMs: 0, endMs: 3000, line: 0)])
            guard let wideLong = picture(0.25, isTall: false, size: wide, cues: [long]), let tallLong = picture(0.25, cues: [long]) else { return false }
            let line = captionLayout(long, look: punch, size: tall, tall: true).rects[0].width
            let plain = captionLayout(fixtureCue, look: punch, size: tall, tall: true).fontSize
            print("centres \(face) \(screen) \(later) \(flat), long line \(line) px")
            return [face, screen, later].allSatisfy { abs($0.x - 540) <= 1 && abs($0.y - 1300) <= 1 }
                && abs(flat.x - 960) <= 1 && abs(flat.y - 756) <= 1
                && abs(captionLayout(fixtureCue, look: punch, size: wide).fontSize - 0.068 * 1080) < 1e-6
                && abs(plain - 0.068 * 1080) < 1e-6 && line <= 800.5 && line > 700
                && wideLong.image.width <= 1920 && tallLong.origin.x >= 0
                && abs(tallLong.origin.x + CGFloat(tallLong.image.width) / 2 - 540) <= 1
        }

        check("no look has its own drawing path") {
            var renamed = punch
            renamed.id = "renamed"
            renamed.name = "Renamed"
            var recoloured = punch
            recoloured.spokenColor = "#FF00FF"
            let base = Bitmap(drawCaption(fixtureCue, spoken: 1, look: punch, size: tall))
            let same = Bitmap(drawCaption(fixtureCue, spoken: 1, look: renamed, size: tall))
            let other = Bitmap(drawCaption(fixtureCue, spoken: 1, look: recoloured, size: tall))
            let layout = captionLayout(fixtureCue, look: punch, size: tall)
            let grown = layout.rects[1].insetBy(dx: -0.5 * layout.fontSize, dy: -0.5 * layout.fontSize)
            var changed = 0, outside = 0
            for y in 0..<base.height {
                for x in 0..<base.width {
                    let i = (y * base.width + x) * 4
                    guard base.bytes[i..<i + 4] != other.bytes[i..<i + 4] else { continue }
                    changed += 1
                    if !grown.contains(CGPoint(x: x, y: y)) { outside += 1 }
                }
            }
            return base.bytes == same.bytes && changed > 0 && outside == 0
        }

        check("short words sit one space plus one outline apart and long words get only the room they need") {
            let cue = captionCue([["IT", "IS", "SO", "W"], ["PLANNOTATOR", "VS"]])
            let layout = captionLayout(cue, look: punch, size: tall)
            let base = captionWidth(" ", layout.font) + CGFloat(punch.outline!.width) * layout.fontSize
            let found = gaps(cue, layout)
            print("space plus outline \(base), gaps \(found)")
            try savePNG(drawCaption(cue, spoken: 4, look: punch, size: tall), out.appendingPathComponent("gaps-punch.png"))
            return abs(found[0].1 - base) <= 0.01 && abs(found[2].1 - base) <= 0.01 && found[3].1 > base + 10
        }

        check("the spoken word never touches its neighbours in any look") {
            let cues = [captionCue([["I", "COMPARED"], ["RELEASES,", "SO", "W"]]), captionCue([["OF", "YOU"], ["ALSO", "ASKED"]]),
                        captionCue([["PLANNOTATOR", "VS"], ["A", "WAY", "AVOW"]]), captionCue([["IT", "IS"], ["Y", "V", "A"]])]
            var dmSans = punch
            dmSans.id = "punch in DM Sans"
            dmSans.font = "DM Sans"
            return (looks + (captionFontInstalled("DM Sans") ? [dmSans] : [])).allSatisfy { look in cues.allSatisfy { cue in
                let layout = captionLayout(cue, look: look, size: tall)
                return cue.words.indices.allSatisfy { spoken in
                    let map = Bitmap(drawCaption(cue, spoken: spoken, look: look, size: tall))
                    let edges = (0..<map.height).allSatisfy { map.alpha(0, $0) == 0 && map.alpha(map.width - 1, $0) == 0 }
                    if !edges { print("\(look.id): \(layout.texts) is cut off at an edge when word \(spoken) is spoken") }
                    return edges && cue.words.indices.dropLast().filter { cue.words[$0].line == cue.words[$0 + 1].line }.allSatisfy { left in
                        let from = layout.rects[left], to = layout.rects[left + 1]
                        let clear = (Int(from.maxX)...Int(to.minX)).contains { x in
                            (Int(from.minY)..<Int(from.maxY)).allSatisfy { map.alpha(x, $0) <= 200 }
                        }
                        if !clear { print("\(look.id): \(cue.words[left].text) touches \(cue.words[left + 1].text) when word \(spoken) is spoken") }
                        return clear
                    }
                }
            } }
        }

        check("real caption words sit close, never touch and are not cut off, in Avenir Next and in the Shorts font") {
            let cues = [(captionCue([["PLANNOTATOR", "VS"], ["CRIT,", "WHICH", "ONE"]]), 0), (captionCue([["OF", "YOU"], ["ALSO", "ASKED"]]), 3)]
            let font = captionFont(punch, size: 0.068 * 1080), o = CGFloat(punch.outline!.width) * 0.068 * 1080
            let old = captionWidth(" ", font) + 2 * o + 0.12 * (captionWidth("OF", font) + 2 * o) / 2 + 0.12 * (captionWidth("YOU", font) + 2 * o) / 2
            print("OF|YOU in Avenir Next before this change: \(old)")
            return try [("real-avenir.png", punch), ("real-dmsans.png", shortsLook(punch, style: .standard))].allSatisfy { file, look in
                let pictures = cues.map { drawCaption($0.0, spoken: $0.1, look: look, size: tall) }
                let width = pictures.map(\.width).max()!, height = pictures.map(\.height).reduce(0, +)
                let context = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: 0,
                                        space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
                var top = height
                for picture in pictures {
                    top -= picture.height
                    context.draw(picture, in: CGRect(x: (width - picture.width) / 2, y: top, width: picture.width, height: picture.height))
                }
                try savePNG(context.makeImage()!, out.appendingPathComponent(file))
                return cues.indices.allSatisfy { index in
                    let (cue, spoken) = cues[index], layout = captionLayout(cue, look: look, size: tall), map = Bitmap(pictures[index])
                    let base = captionWidth(" ", layout.font) + CGFloat(look.outline!.width) * layout.fontSize, found = gaps(cue, layout)
                    print("\(file) spoken \(layout.texts[spoken]): space plus outline \(base), gaps \(found)")
                    return found.allSatisfy { $0.1 >= base - 0.01 } && (0..<map.height).allSatisfy { map.alpha(0, $0) == 0 && map.alpha(map.width - 1, $0) == 0 }
                }
            }
        }

        check("word positions do not change as speech moves on") {
            let cue = captionCue([["OF", "YOU", "ALSO", "ASKED"]])
            let layout = captionLayout(cue, look: punch, size: tall), rect = layout.rects[3]
            let first = Bitmap(drawCaption(cue, spoken: 0, look: punch, size: tall)), second = Bitmap(drawCaption(cue, spoken: 1, look: punch, size: tall))
            let same = (Int(rect.minY)..<Int(rect.maxY)).allSatisfy { y in
                (Int(rect.minX)..<Int(rect.maxX)).allSatisfy { x in
                    let i = (y * first.width + x) * 4
                    return first.bytes[i..<i + 4] == second.bytes[i..<i + 4]
                }
            }
            return same && captionLayout(cue, look: punch, size: tall).rects == layout.rects
        }

        check("Boxed and Clean keep today's layout") {
            looks.dropFirst().allSatisfy { look in
                let layout = captionLayout(fixtureCue, look: look, size: tall), space = captionWidth(" ", layout.font)
                let widestLine = Set(fixtureCue.words.map(\.line)).map { line in
                    let rects = fixtureCue.words.indices.filter { fixtureCue.words[$0].line == line }.map { layout.rects[$0] }
                    return rects.last!.maxX - rects.first!.minX
                }.max()!
                let found = gaps(fixtureCue, layout)
                print("\(look.id): space \(space), gaps \(found), width \(layout.size.width)")
                return found.allSatisfy { abs($0.1 - space) <= 0.01 } && layout.size.width == (widestLine + layout.fontSize).rounded(.up)
            }
        }

        check("the cache draws a picture once and never holds more than 512") {
            let cache = CaptionImageCache.shared, small = CGSize(width: 320, height: 180)
            let before = cache.draws
            _ = cache.image(CaptionImageKey(look: punch, width: 320, height: 180, cue: fixtureCue, spoken: 2))
            _ = cache.image(CaptionImageKey(look: punch, width: 320, height: 180, cue: fixtureCue, spoken: 2))
            let once = cache.draws - before == 1
            for spoken in 0..<600 {
                _ = cache.image(CaptionImageKey(look: punch, width: Int(small.width), height: Int(small.height), cue: fixtureCue, spoken: 1000 + spoken))
                guard cache.count <= 512 else { return false }
            }
            return once
        }

        check("the cache keeps at most 64 MB of 4K pictures and still holds the newest") {
            let cache = CaptionImageCache.shared
            var newest = CaptionImageKey(look: punch, width: 3840, height: 2160, cue: fixtureCue, spoken: 2000), bytes = 0
            for spoken in 2000..<2040 {
                newest = CaptionImageKey(look: punch, width: 3840, height: 2160, cue: fixtureCue, spoken: spoken)
                let image = cache.image(newest)
                bytes = image.bytesPerRow * image.height
            }
            let before = cache.draws
            _ = cache.image(newest)
            print("caption cache: \(cache.count) pictures of \(bytes) bytes")
            return cache.count * bytes <= 64 << 20 && cache.draws == before
        }

        let sources = [("take", "color=c=green:s=640x360:d=5,drawbox=x=144:y=0:w=32:h=360:color=red:t=fill", 640),
                       ("blue", "color=c=blue:s=640x360:d=5", 640)]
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
        var stretched = fixtureCue.words
        stretched[3] = CaptionWord(text: "FOUR", startMs: 1500, endMs: 4000, line: 1)
        func timeline(captions: Bool) throws -> Timeline {
            var value = Timeline(timebase: 30, segments: [], assets: assets, sequenceFormat: SequenceFormat(width: 1080, height: 1920, fps: 30))
            value.trackLayout = TrackLayout(version: 1, tracks: ["v1", "v2"].map { TimelineTrack(id: $0, kind: "video", name: $0, muted: false, gainDb: 0) },
                                            clips: [clip("take", "v1", 0, 120, origin: "segment"), clip("blue", "v2", 30, 30)])
            value.tall = TallFacts(stacked: [[30, 60]], panelClips: ["blue"], faces: ["take": TallFace(x: 0.25, y: 0.5, found: true)], headTrack: "v1")
            if captions { value.captions = CaptionsWire(style: "default", look: punch, cues: [CaptionCue(startMs: 0, endMs: 4000, words: stretched)]) }
            return value
        }
        func render(_ value: Timeline, _ frame: Int, pass: String? = nil) throws -> CGImage {
            let built = try buildTrackComposition(value, layout: value.trackLayout!)
            if let pass, let instruction = built.video.instructions.first as? InsetVideoInstruction {
                var configuration = instruction.configuration
                configuration.effectPass = pass
                built.video.instructions = [InsetVideoInstruction(configuration: configuration, range: instruction.timeRange)]
            }
            return try generator(built.comp, built.video).copyCGImage(at: CMTime(value: Int64(frame), timescale: 30), actualTime: nil)
        }

        let captioned = try timeline(captions: true)
        let movie = out.appendingPathComponent("captions.mp4")
        try? FileManager.default.removeItem(at: movie)
        try await writeNativeMovie(captioned, to: movie)
        let written = AVURLAsset(url: movie)
        check("captions are the top layer at (540, 1300) in face and screencast moments, the same in the player and the MP4") {
            let file = generator(written, nil)
            var agree = true, shapes = true
            for frame in [15, 45] {
                let time = CMTime(value: Int64(frame), timescale: 30)
                let shown = try render(captioned, frame), saved = try file.copyCGImage(at: time, actualTime: nil)
                try savePNG(shown, out.appendingPathComponent("player-\(frame).png"))
                try savePNG(saved, out.appendingPathComponent("mp4-\(frame).png"))
                let lit = band(shown, 1300)
                guard let centre = captionMiddle(shown), let savedCentre = captionMiddle(saved) else { return false }
                print("frame \(frame): centre \(centre) mp4 centre \(savedCentre) lit \(lit.white)/\(lit.yellow)")
                shapes = shapes && lit.white > 50 && lit.yellow > 20 && abs(centre.y - 1300) <= 8 && abs(centre.x - 540) <= 8
                    && abs(centre.y - savedCentre.y) <= 4 && abs(centre.x - savedCentre.x) <= 4
                if frame == 45 {
                    let a = Bitmap(shown), b = Bitmap(saved)
                    let player = yellowMean(shown, 1300), mp4 = yellowMean(saved, 1300)
                    print("spoken colour in a screencast moment: player \(player) mp4 \(mp4)")
                    agree = lit.points.count == 5 && lit.points.allSatisfy { close(a.colour($0.0, $0.1), b.colour($0.0, $0.1), 0.08 * 255) }
                        && close(player, [255, 190, 75], 25) && close(mp4, [255, 190, 75], 25)
                }
            }
            let plain = try timeline(captions: false)
            let clean = try [15, 45].allSatisfy { frame in
                return captionCentre(try render(plain, frame)) == nil
            }
            return shapes && agree && clean
        }

        check("effect passes draw no captions") {
            let with = Bitmap(try render(captioned, 15, pass: "multiply")), without = Bitmap(try render(try timeline(captions: false), 15, pass: "multiply"))
            return with.bytes == without.bytes
        }
    } catch {
        print("FAIL caption self-check: \(error)")
        return false
    }
    return ok
}

@MainActor
func runCaptionPlaybackSelfCheck(timelinePath: String, folder: String, seconds: Double) async -> Bool {
    do {
        let out = URL(fileURLWithPath: folder)
        try FileManager.default.createDirectory(at: out, withIntermediateDirectories: true)
        var value = try EngineClient.decoder().decode(Timeline.self, from: Data(contentsOf: URL(fileURLWithPath: timelinePath)))
        guard let layout = value.trackLayout, value.captions != nil else { throw AppError("the timeline has no track layout or no captions") }
        let tracks = layout.tracks.filter { $0.kind == "video" && $0.visible }
        let ids = Set(tracks.map(\.id))
        let videoLayout = TrackLayout(version: layout.version, tracks: tracks, clips: layout.clips.filter { $0.kind == "video" && ids.contains($0.trackId) })
        value.trackLayout = videoLayout
        var plain = value
        plain.captions = nil
        let frames = Int(seconds * 30)
        var dropped: [Int] = []
        for (label, timeline) in [("captions", value), ("plain", plain)] {
            let built = try buildTrackComposition(timeline, layout: videoLayout)
            let item = AVPlayerItem(asset: built.comp)
            item.videoComposition = built.video
            let output = AVPlayerItemVideoOutput(pixelBufferAttributes: [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA])
            item.add(output)
            let player = AVPlayer(playerItem: item)
            player.isMuted = true
            var seen = Set<Int>()
            let timer = Timer(timeInterval: 1.0 / 120, repeats: true) { _ in
                let time = output.itemTime(forHostTime: CACurrentMediaTime())
                guard output.hasNewPixelBuffer(forItemTime: time) else { return }
                var shown = CMTime.zero
                if output.copyPixelBuffer(forItemTime: time, itemTimeForDisplay: &shown) != nil {
                    seen.insert(Int((shown.seconds * 30).rounded()))
                }
            }
            RunLoop.main.add(timer, forMode: .common)
            for _ in 0..<200 where item.status != .readyToPlay { try await Task.sleep(nanoseconds: 50_000_000) }
            player.play()
            try await Task.sleep(nanoseconds: UInt64(seconds * 1_000_000_000))
            player.pause()
            timer.invalidate()
            let lost = seen.isEmpty ? frames : (seen.min()!...seen.max()!).filter { !seen.contains($0) }.count
            let logged = item.accessLog()?.events.last.map { "\($0.numberOfDroppedVideoFrames)" } ?? "none"
            print("\(label): delivered \(seen.count) dropped \(lost) (access log \(logged))")
            dropped.append(lost)
        }
        let built = try buildTrackComposition(value, layout: videoLayout)
        let stills = generator(built.comp, built.video)
        try savePNG(try stills.copyCGImage(at: CMTime(value: 60, timescale: 30), actualTime: nil), out.appendingPathComponent("still-face.png"))
        if let first = value.tall?.stacked.first {
            try savePNG(try stills.copyCGImage(at: CMTime(value: Int64((first[0] + first[1]) / 2), timescale: 30), actualTime: nil),
                        out.appendingPathComponent("still-stacked.png"))
        }
        let pass = dropped[0] <= dropped[1] + max(3, frames / 200)
        print(pass ? "PASS captions drop no more frames than plain playback" : "FAIL captions drop more frames than plain playback")
        return pass
    } catch {
        print("FAIL caption playback self-check: \(error)")
        return false
    }
}
