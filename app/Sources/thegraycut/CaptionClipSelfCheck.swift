import AVFoundation
import CoreGraphics
import CryptoKit
import Foundation

private struct ClipFrame {
    let width: Int
    let height: Int
    let bytes: [UInt8]

    func alpha(_ x: Int, _ y: Int) -> Int { Int(bytes[(y * width + x) * 4 + 3]) }
    func rgb(_ x: Int, _ y: Int) -> [Int] { let i = (y * width + x) * 4; return [Int(bytes[i + 2]), Int(bytes[i + 1]), Int(bytes[i])] }

    var box: (minX: Int, minY: Int, maxX: Int, maxY: Int)? {
        var minX = width, minY = height, maxX = -1, maxY = -1
        for y in 0..<height {
            for x in 0..<width where alpha(x, y) > 0 {
                minX = min(minX, x); maxX = max(maxX, x); minY = min(minY, y); maxY = max(maxY, y)
            }
        }
        return maxX < 0 ? nil : (minX, minY, maxX, maxY)
    }
}

private func readClipFrames(_ url: URL, _ wanted: Set<Int>) throws -> [Int: ClipFrame] {
    let asset = AVURLAsset(url: url)
    guard let track = (asset as SyncTrackAccess).tracks(withMediaType: .video).first else { throw AppError("no video track") }
    let reader = try AVAssetReader(asset: asset)
    let output = AVAssetReaderTrackOutput(track: track, outputSettings: [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA])
    reader.add(output)
    guard reader.startReading() else { throw reader.error ?? AppError("cannot read the clip") }
    var frames: [Int: ClipFrame] = [:]
    while let sample = output.copyNextSampleBuffer() {
        let n = Int((CMSampleBufferGetPresentationTimeStamp(sample).seconds * 30).rounded())
        guard wanted.contains(n), let buffer = CMSampleBufferGetImageBuffer(sample) else { continue }
        CVPixelBufferLockBaseAddress(buffer, .readOnly)
        let width = CVPixelBufferGetWidth(buffer), height = CVPixelBufferGetHeight(buffer), row = CVPixelBufferGetBytesPerRow(buffer)
        let base = CVPixelBufferGetBaseAddress(buffer)!.assumingMemoryBound(to: UInt8.self)
        var bytes = [UInt8](repeating: 0, count: width * height * 4)
        for y in 0..<height { for i in 0..<(width * 4) { bytes[y * width * 4 + i] = base[y * row + i] } }
        CVPixelBufferUnlockBaseAddress(buffer, .readOnly)
        frames[n] = ClipFrame(width: width, height: height, bytes: bytes)
    }
    return frames
}

private let clipCue = CaptionCue(startMs: 0, endMs: 2000, words: [
    CaptionWord(text: "ONE", startMs: 0, endMs: 500, line: 0), CaptionWord(text: "TWO", startMs: 500, endMs: 1000, line: 0),
    CaptionWord(text: "THREE", startMs: 1000, endMs: 1500, line: 1), CaptionWord(text: "FOUR", startMs: 1500, endMs: 2000, line: 1)])

private func clipTimeline(look: CaptionLook?, cues: [CaptionCue] = [clipCue], width: Int = 1080, height: Int = 1920,
                          end: Int = 90, stacked: [[Int]]? = [[30, 60]]) throws -> Timeline {
    let base: [String: Any] = ["timebase": 30, "segments": [Any](), "assets": [String: Any](),
                               "sequence_format": ["width": width, "height": height, "fps": 30]]
    var timeline = try EngineClient.decoder().decode(Timeline.self, from: JSONSerialization.data(withJSONObject: base))
    timeline.trackLayout = TrackLayout(version: 1, tracks: [], clips: [TrackClip(
        id: "head", originId: "head", originKind: "segment", kind: "video", trackId: "v1", assetId: "take", startFrame: 0,
        durationFrames: end, sourceIn: Rational(num: 0, den: 1), sourceOut: Rational(num: end, den: 30), speed: 1, visible: true,
        opacity: 1, policy: "speech", talkingHead: true, suppressed: false)])
    timeline.tall = stacked.map { TallFacts(stacked: $0, panelClips: [], faces: [:], headTrack: "v1") }
    timeline.captions = look.map { CaptionsWire(style: "default", look: $0, cues: cues) }
    return timeline
}

private struct KeyBeforeFullFrame: Encodable {
    let version = 2
    let cues: [CaptionCue]
    let look: CaptionLook
    let width: Int
    let height: Int
    let frames: Int
    let stacked: [[Int]]
    let panelHeight: Int
}

private func modified(_ url: URL) -> Date? { try? url.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate }

@MainActor
func runExportFolderSelfCheck() async -> Bool {
    let files = FileManager.default
    let root = files.temporaryDirectory.appendingPathComponent("graycut-export-folder-\(UUID())")
    let model = AppModel()
    defer {
        model.teardown()
        try? files.removeItem(at: root)
    }
    do {
        let (bundle, meta) = try ProjectBundle.create(at: root, scriptSource: nil, inputs: [])
        model.adopt(bundle, meta)
        try files.removeItem(at: bundle.exportsDir)
        let look = CaptionLook(id: "test", name: "Test", font: "Helvetica", weight: 600, size: 60,
                               fill: "#FFFFFF", spokenColor: "#FFBE4B", spokenScale: 1,
                               capitals: false, lineLength: 16, lineCount: 2, lowerY: 0.8)
        model.timeline = try clipTimeline(look: look, width: 360, height: 640, end: 30)
        model.engine = EngineClient(requestHandler: { method, params in
            let path: String
            let content: String
            let outputs = (params?["out_xml"] as? String, params?["out_srt"] as? String, params?["out"] as? String)
            switch (method, outputs) {
            case ("export", (let output?, _, _)):
                guard let captions = params?["captions_clip"] as? String,
                      validCaptionClip(URL(fileURLWithPath: captions), width: 360, height: 640, frames: 30) else {
                    throw AppError("XML writer did not receive a valid caption clip")
                }
                path = output
                content = "<xmeml/>"
            case ("export", (_, let output?, _)):
                path = output
                content = "1\n00:00:00,000 --> 00:00:01,000\nTest\n"
            case ("render", (_, _, let output?)):
                path = output
                content = "MP4 fixture"
            default:
                throw AppError("Unexpected export request: \(method)")
            }
            try Data(content.utf8).write(to: URL(fileURLWithPath: path))
            return Data("{}".utf8)
        })
        let xml = bundle.exportsDir.appendingPathComponent("Short.xml")
        let blocked = xml.appendingPathComponent("Short.otio")
        let srt = root.appendingPathComponent("subtitles/deep/words.srt")
        let mp4 = root.appendingPathComponent("movies/deep/Short.mp4")
        let refusal = model.runExports([(.xml, xml), (.otio, blocked), (.srt, srt), (.mp4, mp4)])
        guard refusal == nil else { throw AppError(refusal ?? "") }
        let deadline = Date().addingTimeInterval(15)
        while model.isExporting, Date() < deadline { try await Task.sleep(nanoseconds: 10_000_000) }
        guard case .finished(let written, let notExported) = model.exportResult,
              written == [xml, srt, mp4], Set(notExported.keys) == [.otio],
              notExported[.otio]?.contains("Unexpected export request") == false,
              [xml, srt, mp4].allSatisfy({ files.fileExists(atPath: $0.path) }) else {
            throw AppError("Export with missing and blocked folders returned \(String(describing: model.exportResult))")
        }
        print("PASS export creates missing folders before writing and continues after a blocked destination")
        return true
    } catch {
        print("FAIL export into missing folders: \(error)")
        return false
    }
}

func runCaptionClipSelfCheck(folder: String, looksPath: String) async -> Int32 {
    var ok = true
    let unpin = pinShortsCaptionStyle()
    defer { unpin() }
    func check(_ name: String, _ body: () throws -> Bool) {
        do {
            if try body() { print("PASS \(name)") } else { ok = false; print("FAIL \(name)") }
        } catch { ok = false; print("FAIL \(name): \(error)") }
    }
    let out = URL(fileURLWithPath: folder)
    let files = FileManager.default
    do {
        try files.createDirectory(at: out, withIntermediateDirectories: true)
        for name in try files.contentsOfDirectory(atPath: out.path) where name.hasSuffix(".mov") {
            try files.removeItem(at: out.appendingPathComponent(name))
        }
        let looks = try EngineClient.decoder().decode([CaptionLook].self, from: Data(contentsOf: URL(fileURLWithPath: looksPath)))
        guard let punch = looks.first(where: { $0.id == "punch" }), let clean = looks.first(where: { $0.id == "clean" }) else {
            throw AppError("the looks file has no Punch or Clean")
        }
        let xml = out.appendingPathComponent("Short one.xml")
        let fixture = try clipTimeline(look: punch)
        let name = try captionClipURL(fixture, track: captionTrack(fixture)!, xml: xml)

        check("the clip is named after the XML and a hash of everything it draws") {
            func url(_ timeline: Timeline) throws -> URL { try captionClipURL(timeline, track: captionTrack(timeline)!, xml: xml) }
            let stem = name.lastPathComponent.replacingOccurrences(of: "Short one captions ", with: "").replacingOccurrences(of: ".mov", with: "")
            var words = clipCue.words
            words[0] = CaptionWord(text: "UNO", startMs: 0, endMs: 500, line: 0)
            var spoken = punch
            spoken.fill = "#00FF00"
            let others = try [clipTimeline(look: punch, cues: [CaptionCue(startMs: 0, endMs: 2000, words: words)]),
                              clipTimeline(look: spoken), clipTimeline(look: punch, width: 1920, height: 1080),
                              clipTimeline(look: punch, end: 91), clipTimeline(look: punch, stacked: nil)].map(url)
            let same = try url(clipTimeline(look: punch))
            return name.deletingLastPathComponent().path == out.path
                && stem.count == 16 && stem.allSatisfy { "0123456789abcdef".contains($0) }
                && name.lastPathComponent == "Short one captions \(stem).mov"
                && same == name
                && Set(others + [name]).count == 6
        }

        check("centred Shorts captions share a cache key unless a caption crosses the seam") {
            struct FullFrameKey: Encodable {
                let version = 4
                let cues: [CaptionCue]
                let look: CaptionLook
                let width = 1080
                let height = 1920
                let frames = 90
                let tall = true
            }
            let track = captionTrack(fixture)!
            let encoder = JSONEncoder()
            encoder.outputFormatting = [.sortedKeys]
            let oldBytes = try encoder.encode(FullFrameKey(cues: track.cues, look: track.look))
            let hash = SHA256.hash(data: oldBytes).prefix(8).map { String(format: "%02x", $0) }.joined()
            guard name.lastPathComponent == "Short one captions \(hash).mov" else { return false }
            var value = fixture
            for layout in ShortsLayout.allCases {
                value.tall!.layout = layout
                value.tall!.stacked = layout == .talkingHeadBelow ? [] : [[30, 60]]
                let current = captionTrack(value)!
                let key = CaptionClipKey(version: 4, cues: current.cues, look: current.look, width: 1080, height: 1920,
                                         frames: 90, tall: current.tall, seam: current.seam)
                guard try encoder.encode(key) == oldBytes, try captionClipURL(value, track: current, xml: xml) == name else { return false }
            }
            value.tall!.layout = .talkingHeadBelow
            value.tall!.stacked = [[60, 90]]
            guard try captionClipURL(value, track: captionTrack(value)!, xml: xml) == name else { return false }
            value.tall!.stacked = [[30, 60]]
            let split = captionTrack(value)!
            let key = CaptionClipKey(version: 4, cues: split.cues, look: split.look, width: 1080, height: 1920,
                                     frames: 90, tall: split.tall, seam: split.seam)
            var changed = try JSONSerialization.jsonObject(with: encoder.encode(key)) as! [String: Any]
            let added = changed.removeValue(forKey: "seam") as? [String: Any]
            let splitName = try captionClipURL(value, track: split, xml: xml)
            value.tall!.stacked = [[31, 60]]
            let moved = try captionClipURL(value, track: captionTrack(value)!, xml: xml)
            let original = try JSONSerialization.jsonObject(with: oldBytes) as! [String: Any]
            return added?["y"] as? Int == 1280 && added?["ranges"] as? [[Double]] == [[1, 2]]
                && NSDictionary(dictionary: changed).isEqual(to: original)
                && Set([name, splitName, moved]).count == 3
        }

        check("the split caption clip moves up 20 pixels only on covered frames") {
            let cue = CaptionCue(startMs: 0, endMs: 3000, words: [CaptionWord(text: "SEAM", startMs: 0, endMs: 3000, line: 0)])
            let plain = try clipTimeline(look: punch, cues: [cue])
            var split = plain
            split.tall!.layout = .talkingHeadBelow
            guard let plainClip = try writeCaptionClip(plain, xml: out.appendingPathComponent("Seam.xml")),
                  let splitClip = try writeCaptionClip(split, xml: out.appendingPathComponent("Seam.xml")),
                  plainClip.url != splitClip.url else { return false }
            let normal = try readClipFrames(plainClip.url, [29])
            let shifted = try readClipFrames(splitClip.url, [29, 30, 59, 60])
            guard let baseline = normal[29]?.box else { return false }
            return [29, 30, 59, 60].allSatisfy { n in
                guard let box = shifted[n]?.box else { return false }
                let dy = (30..<60).contains(n) ? -20 : 0
                return box.minX == baseline.minX && box.maxX == baseline.maxX
                    && box.minY == baseline.minY + dy && box.maxY == baseline.maxY + dy
            }
        }

        var first: CaptionClip?
        check("the clip is ProRes 4444 at the sequence size with one frame per timeline frame") {
            first = try writeCaptionClip(fixture, xml: xml)
            guard let first, first.rendered, first.url == name else { return false }
            return validCaptionClip(first.url, width: 1080, height: 1920, frames: 90)
        }

        check("the caption centre sits at (540, 1300) in a face moment and a screencast moment, then is gone, and matches the player's picture") {
            guard let url = first?.url else { return false }
            let frames = try readClipFrames(url, [15, 45, 75])
            guard let face = frames[15], let screen = frames[45], let after = frames[75], after.box == nil else { return false }
            var faceCanvas: [UInt8] = []
            for (frame, time) in [(face, 0.5), (screen, 1.5)] {
                guard let picture = captionFrame(captionTrack(fixture)!, time: time, size: CGSize(width: 1080, height: 1920)) else { return false }
                var canvas = [UInt8](repeating: 0, count: 1080 * 1920 * 4)
                let context = CGContext(data: &canvas, width: 1080, height: 1920, bitsPerComponent: 8, bytesPerRow: 1080 * 4,
                                        space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
                context.draw(picture.image, in: CGRect(x: picture.origin.x, y: 1920 - picture.origin.y - CGFloat(picture.image.height),
                                                       width: CGFloat(picture.image.width), height: CGFloat(picture.image.height)))
                let centre = (picture.origin.x + CGFloat(picture.image.width) / 2, picture.origin.y + CGFloat(picture.image.height) / 2)
                let drawn = ClipFrame(width: 1080, height: 1920, bytes: canvas).box, clip = frame.box
                print("time \(time): picture centre \(centre), player box \(String(describing: drawn)), clip box \(String(describing: clip))")
                guard let drawn, let clip, abs(centre.0 - 540) <= 1, abs(centre.1 - 1300) <= 1, abs(Double(clip.minX + clip.maxX) / 2 - 540) <= 6,
                      abs(drawn.minX - clip.minX) <= 1, abs(drawn.maxX - clip.maxX) <= 1,
                      abs(drawn.minY - clip.minY) <= 1, abs(drawn.maxY - clip.maxY) <= 1 else { return false }
                if time == 0.5 { faceCanvas = canvas }
            }
            guard let a = face.box else { return false }
            var worst = 0
            for i in 0..<5 {
                for j in 0..<4 {
                    let x = a.minX + (a.maxX - a.minX) * (2 * i + 1) / 10, y = a.minY + (a.maxY - a.minY) * (2 * j + 1) / 8
                    worst = max(worst, abs(face.alpha(x, y) - Int(faceCanvas[(y * 1080 + x) * 4 + 3])))
                }
            }
            print("largest alpha difference at 20 points \(worst)")
            return worst <= 8
        }

        check("a see-through white keeps its colour, so the alpha is straight") {
            var soft = clean
            soft.shadow = nil
            guard let clip = try writeCaptionClip(clipTimeline(look: soft), xml: out.appendingPathComponent("Clean.xml")),
                  let frame = try readClipFrames(clip.url, [15])[15] else { return false }
            var translucent = 0, white = 0
            for y in 0..<frame.height {
                for x in 0..<frame.width where (150...220).contains(frame.alpha(x, y)) {
                    translucent += 1
                    if frame.rgb(x, y).allSatisfy({ $0 >= 240 }) { white += 1 }
                }
            }
            print("translucent pixels \(translucent), white among them \(white)")
            return translucent > 0 && Double(white) >= 0.8 * Double(translucent)
        }

        check("an unchanged export finds the clip and draws nothing") {
            guard let url = first?.url, let before = modified(url), let again = try writeCaptionClip(fixture, xml: xml),
                  let numbered = try writeCaptionClip(fixture, xml: out.appendingPathComponent("Short one (1).xml")) else { return false }
            return !again.rendered && again.url == url && !numbered.rendered && numbered.url == url && modified(url) == before
        }

        check("a longer timeline or another size draws a new clip and keeps the old ones") {
            guard let url = first?.url,
                  let longer = try writeCaptionClip(clipTimeline(look: punch, end: 120), xml: xml),
                  let wide = try writeCaptionClip(clipTimeline(look: punch, width: 1920, height: 1080, stacked: nil), xml: xml) else { return false }
            return longer.rendered && wide.rendered && Set([url, longer.url, wide.url]).count == 3
                && validCaptionClip(wide.url, width: 1920, height: 1080, frames: 90)
                && validCaptionClip(longer.url, width: 1080, height: 1920, frames: 120)
                && files.fileExists(atPath: url.path)
        }

        check("a broken clip is drawn again at the same name") {
            guard let url = first?.url else { return false }
            let handle = try FileHandle(forWritingTo: url)
            try handle.truncate(atOffset: 100)
            try handle.close()
            guard let again = try writeCaptionClip(fixture, xml: xml) else { return false }
            return again.rendered && again.url == url && validCaptionClip(url, width: 1080, height: 1920, frames: 90)
        }

        check("a clip drawn for the old two-panel layout is drawn again") {
            guard let url = first?.url, let track = captionTrack(fixture) else { return false }
            let encoder = JSONEncoder()
            encoder.outputFormatting = [.sortedKeys]
            func named(_ key: some Encodable) throws -> String {
                "Short one captions \(SHA256.hash(data: try encoder.encode(key)).prefix(8).map { String(format: "%02x", $0) }.joined()).mov"
            }
            let old = out.appendingPathComponent(try named(KeyBeforeFullFrame(cues: track.cues, look: track.look, width: 1080, height: 1920,
                                                                              frames: 90, stacked: [[30, 60]], panelHeight: 1280)))
            let current = try named(CaptionClipKey(version: 4, cues: track.cues, look: track.look, width: 1080, height: 1920, frames: 90, tall: track.tall, seam: nil))
            try files.moveItem(at: url, to: old)
            guard let again = try writeCaptionClip(fixture, xml: xml) else { return false }
            return current == url.lastPathComponent && again.rendered && again.url == url && files.fileExists(atPath: old.path)
        }

        check("captions off or without cues draw no clip") {
            let before = try files.contentsOfDirectory(atPath: out.path).sorted()
            let off = try writeCaptionClip(clipTimeline(look: nil), xml: out.appendingPathComponent("Off.xml"))
            let empty = try writeCaptionClip(clipTimeline(look: punch, cues: []), xml: out.appendingPathComponent("Empty.xml"))
            let after = try files.contentsOfDirectory(atPath: out.path).sorted()
            return off == nil && empty == nil && after == before
        }

        let long = try clipTimeline(look: punch, end: 900)
        let longURL = try captionClipURL(long, track: captionTrack(long)!, xml: xml)
        let task = Task.detached { try writeCaptionClip(long, xml: xml) { _ in withUnsafeCurrentTask { $0?.cancel() } } }
        let cancelled: Bool
        do { _ = try await task.value; cancelled = false } catch is CancellationError { cancelled = true } catch { cancelled = false }
        check("a cancelled render leaves no clip and no partial file") {
            let left = try files.contentsOfDirectory(atPath: out.path)
            return cancelled && !files.fileExists(atPath: longURL.path) && left.allSatisfy { !$0.hasSuffix(".partial.mov") }
        }

        check("the clip follows the Shorts settings") {
            guard let frame = try readClipFrames(name, [15])[15] else { return false }
            var sum = [0, 0, 0], count = 0
            for y in 0..<frame.height {
                for x in 0..<frame.width where frame.alpha(x, y) > 200 {
                    let c = frame.rgb(x, y)
                    guard c[0] > 180, c[1] > 160, c[2] < 90 else { continue }
                    sum = zip(sum, c).map(+)
                    count += 1
                }
            }
            let mean = sum.map { Double($0) / Double(max(count, 1)) }
            let other = try captionClipURL(fixture, track: captionTrack(fixture, style: ShortsCaptionStyle(font: "Helvetica Neue", spokenColor: "#00FF00"))!, xml: xml)
            print("spoken colour in the clip \(mean) over \(count) pixels")
            return count > 0 && zip(mean, [255.0, 190, 75]).allSatisfy { abs($0 - $1) <= 25 } && other != name
        }

        check("a clip from before this change is rendered again") {
            let encoder = JSONEncoder()
            encoder.outputFormatting = [.sortedKeys]
            let key = CaptionClipKey(version: 4, cues: [clipCue], look: captionTrack(fixture)!.look, width: 1080, height: 1920, frames: 90, tall: true, seam: nil)
            let current = String(decoding: try encoder.encode(key), as: UTF8.self)
            guard current.contains("\"version\":4"),
                  SHA256.hash(data: Data(current.utf8)).prefix(8).map({ String(format: "%02x", $0) }).joined() == name.lastPathComponent
                      .replacingOccurrences(of: "Short one captions ", with: "").replacingOccurrences(of: ".mov", with: "") else { return false }
            let before = current.replacingOccurrences(of: "\"version\":4", with: "\"version\":3")
            let hash = SHA256.hash(data: Data(before.utf8)).prefix(8).map { String(format: "%02x", $0) }.joined()
            let old = out.appendingPathComponent("Short one captions \(hash).mov")
            try? files.removeItem(at: old)
            try files.copyItem(at: name, to: old)
            try files.removeItem(at: name)
            guard let again = try writeCaptionClip(fixture, xml: xml) else { return false }
            return again.rendered && again.url == name && files.fileExists(atPath: old.path)
        }
    } catch {
        ok = false
        print("FAIL caption clip self-check setup: \(error)")
    }
    return ok ? 0 : 1
}

func runCaptionClipRender(timeline: String, xml: String) -> Int32 {
    do {
        let value = try EngineClient.decoder().decode(Timeline.self, from: Data(contentsOf: URL(fileURLWithPath: timeline)))
        let started = Date()
        let clip = try writeCaptionClip(value, xml: URL(fileURLWithPath: xml))
        let seconds = Date().timeIntervalSince(started)
        let bytes = clip.flatMap { try? $0.url.resourceValues(forKeys: [.fileSizeKey]).fileSize } ?? 0
        print("clip: \(clip?.url.path ?? "none")")
        print("rendered: \(clip?.rendered == true ? "yes" : "no")")
        print("frames: \(captionClipFrames(value))")
        print("size: \(value.sequenceFormat.width)x\(value.sequenceFormat.height)")
        print("bytes: \(bytes)")
        print(String(format: "seconds: %.2f", seconds))
        return 0
    } catch {
        print("error: \(error)")
        return 1
    }
}
