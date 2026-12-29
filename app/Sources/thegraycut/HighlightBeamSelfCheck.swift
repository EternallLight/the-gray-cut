import AVFoundation
import CoreImage

func runHighlightBeamSelfCheck(flag: String) -> Bool {
    let size = CGSize(width: 1920, height: 1080)
    let bounds = CGRect(origin: .zero, size: size)
    let range = CMTimeRange(start: .zero, duration: CMTime(seconds: 6, preferredTimescale: 30))
    let transform = EffectTransform(scale: 1, centerX: 960, centerY: 540)
    let highlight = HighlightPlan(effectId: "h", status: "shown", startS: 0, endS: 6, fadeInS: 0.2,
        fadeOutS: 0.2, zoomId: nil, transform: transform, frameRect: [400, 300, 600, 200], glow: [[0, 1], [6, 1]])
    let plan = EffectPlan(conform: transform, zooms: [], highlights: [highlight])
    let screen = CIImage(color: CIColor(red: 0.5, green: 0.6, blue: 0.7)).cropped(to: bounds)
    let card = CIImage(color: CIColor(red: 0.8, green: 0.3, blue: 0.2))
        .cropped(to: CGRect(x: 1564, y: 54, width: 260, height: 346))
    let layers = [(screen, InsetRenderWindow(range: range, transform: .identity, crop: nil, effects: plan)),
                  (card, InsetRenderWindow(range: range, transform: .identity, crop: InsetCrop(x: 0, y: 0, width: 1, height: 1)))]
    let compositor = InsetVideoCompositor()
    let context = CIContext(options: [.cacheIntermediates: false])
    let space = CGColorSpace(name: CGColorSpace.sRGB)!
    let clean = card.composited(over: screen)
    func pixel(_ image: CIImage, _ x: Int, _ y: Int) -> [UInt8] {
        var bytes = [UInt8](repeating: 0, count: 4)
        context.render(image, toBitmap: &bytes, rowBytes: 4, bounds: CGRect(x: x, y: y, width: 1, height: 1), format: .RGBA8, colorSpace: space)
        return bytes
    }
    func near(_ a: [UInt8], _ b: [UInt8]) -> Bool {
        zip(a, b).allSatisfy { abs(Int($0)-Int($1)) <= 1 }
    }
    var failures: [String] = []
    func check(_ ok: Bool, _ message: String) {
        print("\(ok ? "PASS" : "FAIL")  \(message)")
        if !ok { failures.append(message) }
    }
    let passes = compositor.focusPasses(layers, at: 1, size: size)
    let shown = passes.1.composited(over: passes.0.applyingFilter("CIMultiplyBlendMode", parameters: [kCIInputBackgroundImageKey: clean]))
    if flag == "--highlight-inset-selfcheck" {
        check(near(pixel(shown, 1700, 200), pixel(clean, 1700, 200)), "preview inset pixels stay unchanged")
        check(pixel(passes.0, 1700, 200) == [255, 255, 255, 255] && pixel(passes.1, 1700, 200)[3] == 0,
              "XML focus overlays leave inset pixels unchanged")
    }
    if flag == "--highlight-brightness-selfcheck" {
        check(near(pixel(shown, 700, 680), pixel(clean, 700, 680)), "inside-box pixels stay at full brightness")
        check(pixel(passes.0, 700, 680) == [255, 255, 255, 255], "XML focus matte keeps the box interior white")
        check(pixel(shown, 100, 100)[0] < pixel(clean, 100, 100)[0], "only the outside dims")
    }
    if flag == "--highlight-beam-selfcheck" {
        let edge = pixel(passes.1, 700, 790)
        check(edge[0] > edge[1] && edge[1] > edge[2] && edge[3] > 240, "thin gold border covers the box edge")
        let points = (405...995).flatMap { [( $0, 790), ($0, 570)] }
            + (595...765).flatMap { [(380, $0), (1020, $0)] }
        func tip(_ time: Double) -> (Int, Int) {
            let border = compositor.focusPasses(layers, at: time, size: size).1
            return points.max { a, b in
                pixel(border, a.0, a.1).prefix(3).map(Int.init).reduce(0, +)
                    < pixel(border, b.0, b.1).prefix(3).map(Int.init).reduce(0, +)
            }!
        }
        let first = tip(1), second = tip(1.5)
        check(abs(first.0-second.0)+abs(first.1-second.1) > 100,
              "moving light changes border position: \(first), \(second)")
        check(near(edge, [234, 175, 72, 255]), "border away from the light uses the motion graphics gold")
        check(pixel(compositor.focusPasses(layers, at: 0, size: size).1, 700, 790)[3] == 0,
              "border fades with the highlight")
    }
    var buffer: CVPixelBuffer?
    CVPixelBufferCreate(nil, 1920, 1080, kCVPixelFormatType_32BGRA,
                        [kCVPixelBufferIOSurfacePropertiesKey: [:]] as CFDictionary, &buffer)
    guard let buffer else { print("FAIL  cannot allocate benchmark frame"); return false }
    var samples: [Double] = []
    for run in 0..<6 {
        let start = CFAbsoluteTimeGetCurrent()
        for frame in 0..<30 {
            let passes = compositor.focusPasses(layers, at: 1+Double(frame)/30, size: size)
            let output = passes.1.composited(over: passes.0.applyingFilter("CIMultiplyBlendMode", parameters: [kCIInputBackgroundImageKey: clean]))
            context.render(output, to: buffer, bounds: bounds, colorSpace: space)
        }
        if run > 0 { samples.append((CFAbsoluteTimeGetCurrent()-start)*1000/30) }
    }
    let ordered = samples.sorted()
    print("Highlight frame 1920x1080, debug, five batches of 30 after 30 warmup: median \(ordered[2]) ms, range \(ordered.first!)...\(ordered.last!) ms; samples \(samples)")
    return failures.isEmpty
}
