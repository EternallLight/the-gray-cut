import AVFoundation
import CoreImage
import ImageIO

private let check709 = CGColorSpace(name: "kCGColorSpaceCoreMedia709" as CFString) ?? CGColorSpace(name: CGColorSpace.itur_709)!
private let checkSRGB = CGColorSpace(name: CGColorSpace.sRGB)!

private func checkFrame(_ asset: AVAsset, composition: AVVideoComposition? = nil, frame: Int64 = 5) throws -> CGImage {
    let generator = AVAssetImageGenerator(asset: asset)
    generator.videoComposition = composition
    generator.requestedTimeToleranceBefore = .zero
    generator.requestedTimeToleranceAfter = .zero
    return try generator.copyCGImage(at: CMTime(value: frame, timescale: 30), actualTime: nil)
}

private func writeCheckPNG(_ image: CGImage, to url: URL) throws {
    guard let destination = CGImageDestinationCreateWithURL(url as CFURL, "public.png" as CFString, 1, nil) else {
        throw AppError("Could not write \(url.lastPathComponent)")
    }
    CGImageDestinationAddImage(destination, image, nil)
    guard CGImageDestinationFinalize(destination) else { throw AppError("Could not finish \(url.lastPathComponent)") }
}

private struct CheckPixels {
    let width: Int
    let bytes: [UInt8]

    init(_ image: CGImage, space: CGColorSpace = check709) throws {
        let width = image.width, height = image.height
        self.width = width
        var bytes = [UInt8](repeating: 0, count: width * height * 4)
        try bytes.withUnsafeMutableBytes { storage in
            guard let canvas = CGContext(data: storage.baseAddress, width: width, height: height,
                                         bitsPerComponent: 8, bytesPerRow: width * 4,
                                         space: space, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else {
                throw AppError("Could not read check pixels")
            }
            canvas.draw(image, in: CGRect(x: 0, y: 0, width: width, height: height))
        }
        self.bytes = bytes
    }

    subscript(_ point: (Int, Int)) -> [Int] {
        let offset = (point.1 * width + point.0) * 4
        return bytes[offset..<(offset + 3)].map(Int.init)
    }

    var hasGreen: Bool {
        stride(from: 0, to: bytes.count, by: 4).contains { offset in
            Int(bytes[offset + 1]) > max(Int(bytes[offset]), Int(bytes[offset + 2])) + 3
        }
    }
}

private func checkClose(_ actual: [Int], _ expected: [Int], tolerance: Int, label: String) throws {
    guard zip(actual, expected).allSatisfy({ abs($0 - $1) <= tolerance }) else {
        throw AppError("\(label) got \(actual), expected \(expected) ± \(tolerance)")
    }
}

private func checkCost(_ source: CGImage, look: GreenScreenLook) throws -> Double {
    let bounds = CGRect(x: 0, y: 0, width: 3840, height: 2160)
    let context = CIContext(options: [.cacheIntermediates: false])
    func buffer() throws -> CVPixelBuffer {
        var result: CVPixelBuffer?
        let status = CVPixelBufferCreate(nil, 3840, 2160, kCVPixelFormatType_32BGRA,
                                        [kCVPixelBufferIOSurfacePropertiesKey: [:]] as CFDictionary, &result)
        guard status == kCVReturnSuccess, let result else { throw AppError("Could not allocate 4K timing frame") }
        return result
    }
    let input = try buffer(), output = try buffer()
    let scaled = CIImage(cgImage: source).transformed(by: CGAffineTransform(scaleX: 3840 / Double(source.width),
                                                                            y: 2160 / Double(source.height)))
    context.render(scaled, to: input, bounds: bounds, colorSpace: checkSRGB)
    let clock = ContinuousClock()
    func render(enabled: Bool) {
        let image = CIImage(cvPixelBuffer: input, options: [.colorSpace: checkSRGB])
        let frame = enabled ? look.apply(to: image) : image
        context.render(frame, to: output, bounds: bounds, colorSpace: checkSRGB)
    }
    for _ in 0..<6 {
        render(enabled: false)
        render(enabled: true)
    }
    var extra = Duration.zero
    let pairs = 40
    for index in 0..<pairs {
        let first = index.isMultiple(of: 2)
        let a = clock.measure { render(enabled: first) }
        let b = clock.measure { render(enabled: !first) }
        extra += first ? a - b : b - a
    }
    let elapsed = extra.components
    return (Double(elapsed.seconds) * 1000 + Double(elapsed.attoseconds) / 1e15) / Double(pairs)
}

@MainActor
func runGreenScreenSelfCheck(folder: String, settings: GreenScreenSettings) async -> Bool {
    do {
        let root = URL(fileURLWithPath: folder, isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let take = root.appendingPathComponent("take.mp4"), panel = root.appendingPathComponent("panel.mp4")
        let background = root.appendingPathComponent("background.png")
        let lut = root.appendingPathComponent("swap.cube")
        let skin: [UInt8] = [213, 144, 126], green: [UInt8] = [51, 102, 44]
        let white: [UInt8] = [255, 255, 255], purple: [UInt8] = [166, 49, 104]
        let backgroundRGB: [Int] = [48, 72, 200]
        let sourcePoints = [(220, 180), (320, 180), (600, 180)]
        for (url, isTake) in [(take, true), (panel, false)] {
            let raw = root.appendingPathComponent("\(url.deletingPathExtension().lastPathComponent).rgb")
            var bytes = Data()
            bytes.reserveCapacity(640 * 360 * 3)
            for y in 0..<360 {
                for x in 0..<640 {
                    let color = x >= 576 ? white : ((272..<368).contains(x) && (132..<228).contains(y) ? skin : green)
                    bytes.append(contentsOf: isTake ? color : purple)
                }
            }
            try bytes.write(to: raw)
            try generate(["-f", "rawvideo", "-pixel_format", "rgb24", "-video_size", "640x360", "-framerate", "30", "-i", raw.path,
                          "-vf", "loop=loop=14:size=1:start=0,scale=out_color_matrix=bt709:out_range=tv",
                          "-r", "30", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-color_range", "tv",
                          "-x264-params", "colorprim=bt709:transfer=bt709:colormatrix=bt709",
                          "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", url.path], url)
        }

        let rgb = backgroundRGB.map { CGFloat($0) / 255 }
        guard let canvas = CGContext(data: nil, width: 384, height: 217, bitsPerComponent: 8, bytesPerRow: 0,
                                     space: check709, bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue),
              let color = CGColor(colorSpace: check709, components: rgb + [1]) else {
            throw AppError("Could not make check background")
        }
        canvas.setFillColor(color)
        canvas.fill(CGRect(x: 0, y: 0, width: 384, height: 217))
        guard let picture = canvas.makeImage() else { throw AppError("Could not make check background") }
        try writeCheckPNG(picture, to: background)
        let dimension = 32
        var cube = "TITLE \"Red/blue swap\"\nLUT_3D_SIZE \(dimension)\nDOMAIN_MIN 0 0 0\nDOMAIN_MAX 1 1 1\n"
        let axis = (0..<dimension).map { Double($0) / Double(dimension - 1) }
        for blue in axis {
            for green in axis {
                for red in axis { cube += "\(blue) \(green) \(red)\n" }
            }
        }
        try cube.write(to: lut, atomically: false, encoding: .utf8)
        let parsedLUT = try CubeLUT(url: lut)
        guard parsedLUT.size == dimension else { throw AppError("Synthetic LUT dimension was not preserved") }
        print("PASS synthetic Rec.709 clips, still and 32³ LUT")

        let assets = Dictionary(uniqueKeysWithValues: [take, panel].map { url in
            let id = url.deletingPathExtension().lastPathComponent
            return (id, AssetInfo(id: id, path: url.path, filename: url.lastPathComponent, width: 640, height: 360,
                                  fps: Rational(num: 30, den: 1), isVfr: false, hasAudio: false))
        })
        func track(_ id: String) -> TimelineTrack {
            TimelineTrack(id: id, kind: "video", name: id, muted: false, gainDb: 0)
        }
        func clip(_ asset: String, track: String, head: Bool) -> TrackClip {
            TrackClip(id: asset, originId: asset, originKind: head ? "segment" : "placed", kind: "video",
                      trackId: track, assetId: asset, startFrame: 0, durationFrames: 12,
                      sourceIn: Rational(num: 0, den: 30), sourceOut: Rational(num: 12, den: 30),
                      speed: 1, visible: true, opacity: 1, policy: head ? "speech" : "screencast",
                      talkingHead: false, suppressed: false)
        }
        func configuration(_ intensity: Double) -> GreenScreenConfiguration {
            var settings = settings
            settings.lut = lut.path
            settings.intensity = intensity
            return GreenScreenConfiguration(background: background.path, settings: settings)
        }
        func timeline(_ layout: String, intensity: Double?) -> Timeline {
            let tall = layout == "tall"
            var value = Timeline(timebase: 30, segments: [], assets: assets,
                                 sequenceFormat: SequenceFormat(width: tall ? 1080 : 640, height: tall ? 1920 : 360, fps: 30))
            value.trackLayout = TrackLayout(version: 1, tracks: [track("v1")], clips: [clip("take", track: "v1", head: true)])
            if layout != "main" {
                value.trackLayout!.tracks.append(track("v2"))
                value.trackLayout!.clips.append(clip("panel", track: "v2", head: false))
            }
            if tall {
                value.tall = TallFacts(stacked: [[0, 12]], panelClips: ["panel"], faces: [:], headTrack: "v1")
            } else if layout == "inset" {
                value.insets = [InsetAppearance(id: "inset", startFrame: 0, endFrame: 12)]
                value.insetCrops = ["take": InsetCrop(x: 0, y: 0, width: 1, height: 1)]
            }
            value.greenScreen = intensity.map(configuration)
            return value
        }
        let value = timeline("main", intensity: 70)
        guard value.usesNativeMP4, !timeline("main", intensity: nil).usesNativeMP4 else {
            throw AppError("Green screen did not select native MP4")
        }
        print("PASS green screen selects native MP4")

        var missing = GreenScreenPreparation(GreenScreenConfiguration(background: root.appendingPathComponent("missing.png").path,
                                                                      settings: configuration(70).settings))
        guard missing.look(for: CGSize(width: 640, height: 360)) == nil else { throw AppError("A missing background still made a look") }
        print("PASS missing background turns the look off")

        let rawFrame = try checkFrame(AVURLAsset(url: take))
        let rawPixels = try CheckPixels(rawFrame)
        for (point, expected) in zip(sourcePoints, [green, skin, white]) {
            try checkClose(rawPixels[point], expected.map(Int.init), tolerance: 7, label: "Raw fixture")
        }
        let rawSkin = rawPixels[sourcePoints[1]]
        let layouts: [(String, [(Int, Int)], (Int, Int)?)] = [
            ("main", sourcePoints, nil), ("tall", [(735, 595), (860, 595)], (540, 640)),
            ("inset", [(551, 284), (564, 284), (603, 284)], (320, 180))
        ]
        for (layout, points, screencast) in layouts {
            let off = timeline(layout, intensity: nil)
            let base = try buildComposition(off)
            let pixels = try CheckPixels(checkFrame(base.comp, composition: base.video))
            for (point, sourcePoint) in zip(points, sourcePoints) {
                try checkClose(pixels[point], rawPixels[sourcePoint], tolerance: 4, label: "\(layout) off")
            }
            for intensity in [0.0, 70.0, 100.0, 200.0] {
                let value = timeline(layout, intensity: intensity)
                let built = try buildComposition(value)
                let on = try CheckPixels(checkFrame(built.comp, composition: built.video))
                let swapped = Array(rawSkin.reversed())
                let expected = zip(rawSkin, swapped).map { a, b in
                    Int(min(255, max(0, Double(a) + Double(b - a) * intensity / 100)).rounded())
                }
                try checkClose(on[points[0]], backgroundRGB, tolerance: 6, label: "\(layout) keyed screen")
                try checkClose(on[points[1]], expected, tolerance: 7, label: "\(layout) grade at \(intensity)%")
                if points.count > 2 {
                    try checkClose(on[points[2]], backgroundRGB, tolerance: 6, label: "\(layout) right crop")
                }
                if let screencast {
                    try checkClose(on[screencast], pixels[screencast], tolerance: 0, label: "\(layout) unchanged screencast")
                }
                guard !on.hasGreen else { throw AppError("\(layout) still has green pixels at \(intensity)%") }
            }
            print("PASS \(layout) preview on/off, matte\(points.count > 2 ? ", crop" : "") and LUT at 0%, 70%, 100% and 200%")
        }
        let movie = root.appendingPathComponent("keyed.mp4")
        try await writeNativeMovie(value, to: movie)
        let decoded = try checkFrame(AVURLAsset(url: movie))
        try writeCheckPNG(decoded, to: root.appendingPathComponent("decoded-keyed.png"))
        let pixels = try CheckPixels(decoded)
        try checkClose(pixels[sourcePoints[0]], backgroundRGB, tolerance: 10, label: "MP4 keyed screen")
        try checkClose(pixels[sourcePoints[2]], backgroundRGB, tolerance: 10, label: "MP4 right crop")
        try checkClose(pixels[sourcePoints[1]], [152, 144, 187], tolerance: 12, label: "MP4 graded skin")
        print("PASS native MP4 routing and decoded frame")

        let cut: [(id: String, origin: String, policy: String)] = [
            ("take", "segment", "speech"), ("pasted take", "placed", "speech"),
            ("intro", "segment", "external"), ("pasted intro", "placed", "external")
        ]
        for (layout, points) in [("main", sourcePoints), ("tall", [(58, 960), (485, 960)])] {
            var value = timeline(layout, intensity: 70)
            if layout == "tall" { value.tall = TallFacts(stacked: [], panelClips: [], faces: [:], headTrack: "v1") }
            value.trackLayout!.clips = cut.enumerated().map { index, piece in
                var clip = clip("take", track: "v1", head: true)
                clip.id = piece.id
                clip.originKind = piece.origin
                clip.policy = piece.policy
                clip.startFrame = index * 12
                if piece.origin == "placed" { clip.provenance = ClipProvenance(kind: "segment", originId: "take", spanId: nil) }
                return clip
            }
            let built = try buildComposition(value)
            let movie = root.appendingPathComponent("intro-\(layout).mp4")
            try await writeNativeMovie(value, to: movie)
            for (index, piece) in cut.enumerated() {
                let frame = Int64(index * 12 + 5)
                let shown = try CheckPixels(checkFrame(built.comp, composition: built.video, frame: frame))
                let saved = try CheckPixels(checkFrame(AVURLAsset(url: movie), frame: frame))
                let keyed = [backgroundRGB, [152, 144, 187], backgroundRGB]
                for (number, point) in points.enumerated() {
                    let expected = piece.policy == "external" ? rawPixels[sourcePoints[number]] : keyed[number]
                    try checkClose(shown[point], expected, tolerance: 7, label: "\(layout) player \(piece.id) at \(point)")
                    try checkClose(saved[point], expected, tolerance: 12, label: "\(layout) MP4 \(piece.id) at \(point)")
                }
            }
            print("PASS \(layout) player and MP4 key only the takes, not an intro")
        }

        let look = try GreenScreenLook(configuration(70), sourceSize: CGSize(width: 3840, height: 2160), lut: parsedLUT)
        let cost = try checkCost(rawFrame, look: look)
        print(String(format: "Average extra milliseconds per 3840×2160 frame: %.2f", cost))
        guard cost < 10 else { throw AppError("4K green screen exceeded the 10 ms budget") }
        return true
    } catch {
        print("FAIL green screen self-check: \(error)")
        return false
    }
}
