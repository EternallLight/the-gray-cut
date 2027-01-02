import AVFoundation
import Foundation

@MainActor
func runHDRColorSelfCheck(evidence: String) async -> Bool {
    do {
        func check(_ value: Bool, _ message: String) throws {
            if !value { throw AppError(message) }
        }
        let root = URL(fileURLWithPath: evidence)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let patches = [[0, 0, 0], [226, 138, 52], [48, 112, 192], [128, 128, 128], [255, 255, 255], [255, 255, 255]]
        let normalShown = [[0, 0, 0], [229, 149, 58], [55, 123, 200], [139, 139, 139], [255, 255, 255], [255, 255, 255]]
        let hdrShown = [[0, 0, 0], [220, 134, 50], [48, 112, 192], [128, 128, 128], [231, 231, 231], [255, 255, 255]]
        let hlgBrightShown = [[241, 241, 241], [252, 252, 252], [255, 255, 255], [155, 195, 249], [251, 190, 118], [227, 182, 150]]
        let pqBrightShown = [[240, 240, 240], [251, 251, 251], [254, 254, 254], [154, 194, 247], [249, 188, 117], [227, 182, 150]]
        func planes(_ names: [String], _ codes: [[Int]]) -> String {
            zip(names, codes).map { name, values in
                let width = name == "cb" || name == "cr" ? 80 : 160
                return name+"='"+values.enumerated().reversed().reduce("0") { "if(lt(X,\(($1.offset+1)*width)),\($1.element),\($0))" }+"'"
            }.joined(separator: ":")
        }
        func movie(_ name: String, _ filter: String, _ color: (String, String, String), _ codec: [String]) throws -> URL {
            let file = root.appendingPathComponent(name)
            try generate(["-f", "lavfi", "-i", "color=c=black:s=960x160:r=30:d=1,\(filter)"] + codec
                         + ["-color_primaries", color.0, "-color_trc", color.1, "-colorspace", color.2, file.path], file)
            return file
        }
        let hevc = ["-c:v", "libx265", "-crf", "5", "-tag:v", "hvc1", "-x265-params"]
        let rgb = "format=gbrp,geq="+planes(["r", "g", "b"], (0..<3).map { c in patches.map { $0[c] } })+",scale=out_color_matrix=bt709:out_range=tv"
        let normal = ("bt709", "bt709", "bt709")
        let hlg = [[64, 512, 512], [540, 372, 589], [417, 638, 462], [476, 512, 512], [721, 512, 512], [940, 512, 512]]
        let pq = [[64, 512, 512], [471, 445, 547], [408, 566, 488], [439, 512, 512], [573, 512, 512], [940, 512, 512]]
        let hlgBright = [[776, 512, 512], [892, 512, 512], [940, 512, 512], [771, 561, 489], [808, 425, 549], [642, 466, 541]]
        let pqBright = [[609, 512, 512], [723, 512, 512], [855, 512, 512], [606, 540, 499], [631, 465, 533], [525, 491, 526]]
        func hdr(_ name: String, _ codes: [[Int]], _ curve: String) throws -> URL {
            try movie(name, "format=yuv420p10le,geq="+planes(["lum", "cb", "cr"], (0..<3).map { c in codes.map { $0[c] } })
                          + ",setparams=color_primaries=bt2020:color_trc=\(curve):colorspace=bt2020nc",
                      ("bt2020", curve, "bt2020nc"), hevc + ["log-level=error:colorprim=bt2020:transfer=\(curve):colormatrix=bt2020nc"])
        }
        func timeline(_ source: URL, opacity: Double = 1) -> Timeline {
            let end = Rational(num: 30, den: 30), zero = Rational(num: 0, den: 30)
            var value = Timeline(timebase: 30, segments: [
                Segment(segId: "s", spanId: nil, kind: "speech", assetId: "take", sourceIn: zero, sourceOut: end, timelineStart: zero, duration: end,
                        confidence: 1, markers: [], reasons: [], boundarySource: "", alternates: [])],
                assets: ["take": AssetInfo(id: "take", path: source.path, filename: source.lastPathComponent, width: 960, height: 160,
                                           fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: false)],
                sequenceFormat: SequenceFormat(width: 960, height: 160, fps: 30))
            value.trackLayout = TrackLayout(version: 1, tracks: [TimelineTrack(id: "v1", kind: "video", name: "V1", muted: false, gainDb: 0)], clips: [
                TrackClip(id: "s", originId: "s", originKind: "segment", kind: "video", trackId: "v1", assetId: "take", startFrame: 0, durationFrames: 30,
                          sourceIn: zero, sourceOut: end, speed: 1, visible: true, opacity: opacity, policy: "speech", talkingHead: true, suppressed: false)])
            return value
        }
        func colors(_ asset: AVAsset, _ video: AVVideoComposition? = nil) throws -> [[Int]] {
            let generator = AVAssetImageGenerator(asset: asset)
            generator.videoComposition = video
            generator.requestedTimeToleranceBefore = .zero
            generator.requestedTimeToleranceAfter = .zero
            let image = try generator.copyCGImage(at: CMTime(value: 15, timescale: 30), actualTime: nil)
            var bytes = [UInt8](repeating: 0, count: 960*160*4)
            guard let context = CGContext(data: &bytes, width: 960, height: 160, bitsPerComponent: 8, bytesPerRow: 960*4,
                                          space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else {
                throw AppError("Could not read a frame")
            }
            context.draw(image, in: CGRect(x: 0, y: 0, width: 960, height: 160))
            return patches.indices.map { patch in (0..<3).map { Int(bytes[(80*960+patch*160+80)*4+$0]) } }
        }
        func player(_ value: Timeline) throws -> [[Int]] {
            let built = try buildTrackComposition(value, layout: value.trackLayout!)
            return try colors(built.comp, built.video)
        }
        func half(_ shown: Int) -> Int {
            let value = Double(shown)/255, light = (value <= 0.04045 ? value/12.92 : pow((value+0.055)/1.055, 2.4))/2
            return Int((255*(light <= 0.0031308 ? light*12.92 : 1.055*pow(light, 1/2.4)-0.055)).rounded())
        }
        func near(_ actual: [[Int]], _ expected: [[Int]]) -> Bool {
            zip(actual.joined(), expected.joined()).allSatisfy { abs($0-$1) <= 3 }
        }
        var failures: [String] = []
        for (name, source, expected) in [
            ("normal 8-bit", try movie("normal8.mp4", rgb+",format=yuv420p", normal, ["-c:v", "libx264", "-crf", "5"]), normalShown),
            ("normal 10-bit", try movie("normal10.mp4", rgb+",format=yuv420p10le", normal, hevc+["log-level=error"]), normalShown),
            ("HLG", try hdr("hlg.mp4", hlg, "arib-std-b67"), hdrShown),
            ("PQ", try hdr("pq.mp4", pq, "smpte2084"), hdrShown),
            ("bright HLG", try hdr("bright-hlg.mp4", hlgBright, "arib-std-b67"), hlgBrightShown),
            ("bright PQ", try hdr("bright-pq.mp4", pqBright, "smpte2084"), pqBrightShown)] {
            let value = timeline(source)
            let output = root.appendingPathComponent("export-\(source.lastPathComponent)")
            try await writeNativeMovie(value, to: output)
            let movie = AVURLAsset(url: output)
            let exported = try colors(movie), shown = try player(value), faded = try player(timeline(source, opacity: 0.5))
            var plain = value
            plain.trackLayout = nil
            let draft = try buildComposition(plain), compared = try colors(draft.comp, draft.video)
            print("\(name): player \(shown), before and after preview \(compared), MP4 \(exported), half opacity \(faded)")
            if !near(shown, expected) { failures.append("\(name) has the wrong colors in the player") }
            if !near(compared, expected) { failures.append("\(name) has the wrong colors in the before and after preview") }
            if !near(exported, expected) { failures.append("\(name) has the wrong colors in the MP4") }
            if !near(faded, expected.map { $0.map(half) }) { failures.append("\(name) has the wrong colors at half opacity") }
            if name.hasPrefix("bright"), [shown, exported].contains(where: { $0[0][0] >= $0[1][0] || $0[1][0] >= $0[2][0] }) {
                failures.append("\(name) loses a bright step")
            }
            if value.usesNativeMP4 != (expected != normalShown) { failures.append("\(name) talking head goes to the wrong MP4 path") }
            let track = (movie as SyncTrackAccess).tracks(withMediaType: .video)[0]
            if track.hasMediaCharacteristic(.containsHDRVideo) { failures.append("The \(name) MP4 is marked as HDR") }
        }
        try check(failures.isEmpty, failures.joined(separator: "; "))
        print("PASS  HDR clips have normal colors and keep their bright steps in the player and the MP4, and normal clips keep theirs")
        return true
    } catch {
        print("FAIL  HDR color selfcheck: \(error)")
        return false
    }
}
