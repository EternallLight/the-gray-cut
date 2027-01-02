import AVFoundation
import CoreImage
import CoreImage.CIFilterBuiltins
import CoreVideo

struct InsetRenderWindow {
    let range: CMTimeRange
    let transform: CGAffineTransform
    let crop: InsetCrop?
    var opacity: CGFloat = 1
    var effects: EffectPlan? = nil
    var fadeRange: CMTimeRange? = nil
    var fadeInS: Double = 0
    var fadeOutS: Double = 0
    var motion: ClipMotion? = nil
    var keyframes: KeyframePlan? = nil
    var clipId: String? = nil
    var area: CGRect? = nil
    var pivot: CGPoint? = nil
    var card = false
    var greenScreen: GreenScreenLook? = nil

    func motion(at time: CMTime) -> ClipMotion? {
        guard keyframes?.scale != nil || keyframes?.position != nil else { return motion }
        var value = motion ?? ClipMotion()
        if let points = keyframes?.scale { value.scale = keyed(points, at: time.seconds)[0] }
        if let points = keyframes?.position {
            let position = keyed(points, at: time.seconds)
            value.offsetX = position[0]
            value.offsetY = position[1]
        }
        return value
    }

    func opacity(at time: CMTime) -> CGFloat {
        let envelope = fadeRange ?? range
        let elapsed = (time-envelope.start).seconds
        let remaining = (envelope.end-time).seconds
        let level = keyframes?.opacity.map { CGFloat(keyed($0, at: time.seconds)[0]) } ?? opacity
        return level*CGFloat(max(0, min(1, fadeInS > 0 ? elapsed/fadeInS : 1, fadeOutS > 0 ? remaining/fadeOutS : 1)))
    }
}

struct InsetVideoConfiguration {
    let v1TrackID: CMPersistentTrackID
    let overlayTrackID: CMPersistentTrackID?
    let v1Windows: [InsetRenderWindow]
    let overlayWindows: [InsetRenderWindow]
    let insetWindows: [InsetRenderWindow]
    let renderSize: CGSize
    let cardSize: CGSize
    var graphicsTrackID: CMPersistentTrackID? = nil
    var graphicsWindows: [InsetRenderWindow] = []
    var layers: [TrackRenderLayer]? = nil
    var effectPass: String? = nil
    var live: LivePictureGate? = nil
    var captions: CaptionTrack? = nil
    var backdrop: CGImage? = nil
}

final class InsetVideoInstruction: NSObject, AVVideoCompositionInstructionProtocol {
    let configuration: InsetVideoConfiguration
    let timeRange: CMTimeRange
    let enablePostProcessing = false
    let containsTweening = true
    let passthroughTrackID = kCMPersistentTrackID_Invalid
    let requiredSourceTrackIDs: [NSValue]?

    init(configuration: InsetVideoConfiguration, range: CMTimeRange) {
        self.configuration = configuration
        timeRange = range
        requiredSourceTrackIDs = Array(Set(configuration.layers?.map { $0.trackID } ?? ([configuration.v1TrackID] + [configuration.overlayTrackID, configuration.graphicsTrackID].compactMap { $0 })))
            .map { NSNumber(value: $0) }
        super.init()
    }
}

class InsetVideoCompositor: NSObject, AVVideoCompositing {
    private let context = CIContext(options: [.cacheIntermediates: false])
    private let colorSpace = CGColorSpace(name: CGColorSpace.sRGB)!

    var canConformColorOfSourceFrames: Bool { true }
    var sourcePixelFormats: [OSType] {
        [kCVPixelFormatType_32BGRA, kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange, kCVPixelFormatType_420YpCbCr8BiPlanarFullRange]
    }

    var sourcePixelBufferAttributes: [String: any Sendable]? {
        [kCVPixelBufferPixelFormatTypeKey as String: sourcePixelFormats,
         kCVPixelBufferIOSurfacePropertiesKey as String: [:]]
    }

    var requiredPixelBufferAttributesForRenderContext: [String: any Sendable] {
        [kCVPixelBufferPixelFormatTypeKey as String: [kCVPixelFormatType_32BGRA],
         kCVPixelBufferIOSurfacePropertiesKey as String: [:]]
    }

    func renderContextChanged(_ newRenderContext: AVVideoCompositionRenderContext) {
    }

    func startRequest(_ request: AVAsynchronousVideoCompositionRequest) {
        guard let instruction = request.videoCompositionInstruction as? InsetVideoInstruction else {
            request.finish(with: AppError("inset compositor has no configuration"))
            return
        }
        let configuration = instruction.configuration
        let size = configuration.renderSize
        let bounds = CGRect(origin: .zero, size: size)
        let time = request.compositionTime
        var output = CIImage(color: .black).cropped(to: bounds)
        if let backdrop = configuration.backdrop { output = CIImage(cgImage: backdrop).composited(over: output) }
        if let layers = configuration.layers {
            let active = layers.compactMap { layer -> (CIImage, InsetRenderWindow)? in
                guard var window = window(layer.windows, at: time) else { return nil }
                if let id = window.clipId, configuration.live?.hides(id) == true { return nil }
                window.opacity = window.opacity(at: time)
                window.motion = window.motion(at: time)
                if let crop = window.crop, let buffer = request.sourceFrame(byTrackID: layer.trackID) {
                    let source = sourceImage(buffer, window: window)
                    let raster = CGAffineTransform(a: 1, b: 0, c: 0, d: -1, tx: 0, ty: source.extent.height)
                    let display = source.transformed(by: raster.concatenating(window.transform))
                    let oriented = display.transformed(by: CGAffineTransform(a: 1, b: 0, c: 0, d: -1, tx: 0, ty: display.extent.minY+display.extent.maxY))
                    let card = CGRect(x: size.width*0.95-configuration.cardSize.width, y: size.height*0.05,
                                      width: configuration.cardSize.width, height: configuration.cardSize.height)
                    return (inset(oriented, crop: crop, cardRect: card, output: CIImage(color: .clear).cropped(to: bounds))
                        .applyingFilter("CIColorMatrix", parameters: ["inputAVector": CIVector(x: 0, y: 0, z: 0, w: window.opacity)]), window)
                }
                guard
                      let frame = image(request.sourceFrame(byTrackID: layer.trackID), window: window, renderSize: size,
                                        zoom: window.effects.map { effectZoom($0, at: time.seconds) } ?? .identity) else { return nil }
                return (frame.cropped(to: bounds), window)
            }
            for (frame, window) in active where window.crop == nil { output = frame.composited(over: output) }
            let passes = focusPasses(active, at: time.seconds, size: size)
            if configuration.effectPass == "multiply" { output = passes.0 }
            else if configuration.effectPass == "glow" { output = passes.1 }
            else {
                output = passes.0.applyingFilter("CIMultiplyBlendMode", parameters: [kCIInputBackgroundImageKey: output])
                output = passes.1.composited(over: output)
                for (frame, window) in active where window.crop != nil { output = frame.composited(over: output) }
            }
        } else {
        let v1 = image(request.sourceFrame(byTrackID: configuration.v1TrackID),
                       window: window(configuration.v1Windows, at: time), renderSize: size)
        if let v1 { output = v1 }
        if let overlayID = configuration.overlayTrackID,
           let window = window(configuration.overlayWindows, at: time),
           let overlay = image(request.sourceFrame(byTrackID: overlayID), window: window, renderSize: size,
                               zoom: window.effects.map { effectZoom($0, at: time.seconds) } ?? .identity) {
            output = overlay.composited(over: output)
            if let plan = window.effects { output = highlights(plan, at: time.seconds, renderSize: size, over: output) }
        }
        if window(configuration.graphicsWindows, at: time) == nil,
           let buffer = request.sourceFrame(byTrackID: configuration.v1TrackID),
           let window = window(configuration.insetWindows, at: request.compositionTime),
           let crop = window.crop {
            let source = sourceImage(buffer, window: window)
            let sourceRaster = CGAffineTransform(a: 1, b: 0, c: 0, d: -1, tx: 0, ty: source.extent.height)
            let display = source.transformed(by: sourceRaster.concatenating(window.transform))
            let displayRaster = CGAffineTransform(a: 1, b: 0, c: 0, d: -1, tx: 0,
                                                  ty: display.extent.minY + display.extent.maxY)
            let oriented = display.transformed(by: displayRaster)
            let cardRect = CGRect(x: size.width * 0.95 - configuration.cardSize.width,
                                  y: size.height * 0.05,
                                  width: configuration.cardSize.width,
                                  height: configuration.cardSize.height)
            output = inset(oriented, crop: crop, cardRect: cardRect, output: output)
        }
        if let graphicsID = configuration.graphicsTrackID,
           let graphic = image(request.sourceFrame(byTrackID: graphicsID),
                               window: window(configuration.graphicsWindows, at: time), renderSize: size) {
            output = graphic.composited(over: output)
        }
        }
        if configuration.effectPass == nil, let captions = configuration.captions,
           let picture = captionFrame(captions, time: time.seconds, size: size) {
            output = CIImage(cgImage: picture.image)
                .transformed(by: CGAffineTransform(translationX: picture.origin.x, y: size.height - picture.origin.y - CGFloat(picture.image.height)))
                .composited(over: output)
        }
        guard let destination = request.renderContext.newPixelBuffer() else {
            request.finish(with: AppError("inset compositor could not allocate a frame"))
            return
        }
        context.render(output, to: destination, bounds: bounds, colorSpace: colorSpace)
        request.finish(withComposedVideoFrame: destination)
    }

    private func window(_ windows: [InsetRenderWindow], at time: CMTime) -> InsetRenderWindow? {
        windows.first { $0.range.containsTime(time) }
    }

    private func alpha(_ image: CIImage, bounds: CGRect) -> CIImage {
        let grayscale = image.applyingFilter("CIColorMatrix", parameters: [
            "inputRVector": CIVector(x: 0, y: 0, z: 0, w: 1),
            "inputGVector": CIVector(x: 0, y: 0, z: 0, w: 1),
            "inputBVector": CIVector(x: 0, y: 0, z: 0, w: 1),
            "inputAVector": CIVector(x: 0, y: 0, z: 0, w: 0),
            "inputBiasVector": CIVector(x: 0, y: 0, z: 0, w: 1)])
        return grayscale.composited(over: CIImage(color: .black).cropped(to: bounds)).cropped(to: bounds)
    }

    func focusPasses(_ layers: [(CIImage, InsetRenderWindow)], at seconds: Double, size: CGSize) -> (CIImage, CIImage) {
        let bounds = CGRect(origin: .zero, size: size)
        let black = CIImage(color: .black).cropped(to: bounds)
        let white = CIImage(color: .white).cropped(to: bounds)
        let clear = CIImage(color: .clear).cropped(to: bounds)
        var fillMask = black, glowMask = black
        var borders = clear
        var strength = 0.0
        for (index, layer) in layers.enumerated() {
            guard let plan = layer.1.effects else { continue }
            let unit = size.height / 2160 * (layer.1.motion?.scale ?? 1)
            var foreground = clear
            for above in layers.dropFirst(index + 1) { foreground = above.0.composited(over: foreground) }
            let visibility = alpha(layer.0, bounds: bounds).applyingFilter("CIMultiplyBlendMode", parameters: [
                kCIInputBackgroundImageKey: alpha(foreground, bounds: bounds).applyingFilter("CIColorInvert")])
            let zoom = effectZoom(plan, at: seconds)
            for highlight in plan.highlights {
                let opacity = highlightOpacity(highlight, at: seconds)
                guard opacity > 0 else { continue }
                let r = highlight.frameRect
                let placed = CGRect(x: r[0], y: r[1], width: r[2], height: r[3])
                    .applying(retarget(highlight.transform, to: plan.conform).concatenating(zoom)
                        .concatenating(layer.1.motion?.transform(in: size) ?? .identity))
                let content = CGRect(x: placed.minX, y: size.height-placed.maxY, width: placed.width, height: placed.height)
                let pad = highlight.pad ?? highlightPad
                let box = content.insetBy(dx: -pad[0]*unit, dy: -pad[1]*unit)
                let radius = min(44*unit, box.width/2, box.height/2)
                let shape = roundedBox(box, radius: radius, color: .white, opacity: 1)
                let mask = alpha(shape, bounds: bounds).applyingFilter("CIMultiplyBlendMode", parameters: [kCIInputBackgroundImageKey: visibility])
                let maximum = visibility.cropped(to: content).applyingFilter("CIAreaMaximum", parameters: [kCIInputExtentKey: CIVector(cgRect: bounds)])
                var pixel = [Float](repeating: 0, count: 4)
                context.render(maximum, toBitmap: &pixel, rowBytes: 16, bounds: CGRect(x: 0, y: 0, width: 1, height: 1), format: .RGBAf, colorSpace: nil)
                guard pixel[0] > 0 else { continue }
                strength = max(strength, opacity*Double(pixel[0]))
                let faded = mask.applyingFilter("CIColorMatrix", parameters: ["inputRVector": CIVector(x: opacity, y: 0, z: 0, w: 0), "inputGVector": CIVector(x: 0, y: opacity, z: 0, w: 0), "inputBVector": CIVector(x: 0, y: 0, z: opacity, w: 0)])
                fillMask = faded.applyingFilter("CIMaximumCompositing", parameters: [kCIInputBackgroundImageKey: fillMask])
                let glow = shape.applyingGaussianBlur(sigma: 12*unit)
                    .applyingFilter("CISourceOutCompositing", parameters: [kCIInputBackgroundImageKey: shape])
                let visibleGlow = alpha(glow, bounds: bounds).applyingFilter("CIMultiplyBlendMode", parameters: [kCIInputBackgroundImageKey: visibility])
                let amount = 0.55 * glowOpacity(highlight, at: seconds)
                let fadedGlow = visibleGlow.applyingFilter("CIColorMatrix", parameters: ["inputRVector": CIVector(x: amount, y: 0, z: 0, w: 0), "inputGVector": CIVector(x: 0, y: amount, z: 0, w: 0), "inputBVector": CIVector(x: 0, y: 0, z: amount, w: 0)])
                glowMask = fadedGlow.applyingFilter("CIMaximumCompositing", parameters: [kCIInputBackgroundImageKey: glowMask])
                let border = highlightBeamKernel.apply(extent: bounds, arguments: [CIVector(cgRect: box), radius, 5*unit,
                    (seconds-highlight.startS)/2, opacity, highlightGlow, highlightStrong])!
                    .applyingFilter("CIBlendWithMask", parameters: [kCIInputBackgroundImageKey: clear, kCIInputMaskImageKey: visibility])
                borders = border.composited(over: borders)
            }
        }
        let inverse = strength > 0 ? 1/strength : 0
        let holes = fillMask.applyingFilter("CIColorMatrix", parameters: [
            "inputRVector": CIVector(x: inverse, y: 0, z: 0, w: 0),
            "inputGVector": CIVector(x: 0, y: inverse, z: 0, w: 0),
            "inputBVector": CIVector(x: 0, y: 0, z: inverse, w: 0)])
        let dim = CIImage(color: CIColor(red: 1-0.5*strength, green: 1-0.5*strength, blue: 1-0.5*strength)).cropped(to: bounds)
        let dimMatte = white.applyingFilter("CIBlendWithMask", parameters: [kCIInputBackgroundImageKey: dim, kCIInputMaskImageKey: holes])
        let glow = borders.composited(over: CIImage(color: highlightGlow).cropped(to: bounds)
            .applyingFilter("CIBlendWithMask", parameters: [kCIInputBackgroundImageKey: clear, kCIInputMaskImageKey: glowMask]))
        let insets = layers.filter { $0.1.crop != nil }.reduce(clear) { $1.0.composited(over: $0) }
        let protected = alpha(insets, bounds: bounds)
        return (white.applyingFilter("CIBlendWithMask", parameters: [kCIInputBackgroundImageKey: dimMatte, kCIInputMaskImageKey: protected]),
                clear.applyingFilter("CIBlendWithMask", parameters: [kCIInputBackgroundImageKey: glow, kCIInputMaskImageKey: protected]))
    }

    private func sourceImage(_ buffer: CVPixelBuffer, window: InsetRenderWindow) -> CIImage {
        let source = standardRange(buffer)
        return window.greenScreen?.apply(to: source) ?? source
    }

    private func image(_ buffer: CVPixelBuffer?, window: InsetRenderWindow?, renderSize: CGSize,
                       zoom: CGAffineTransform = .identity) -> CIImage? {
        guard let buffer, let window else { return nil }
        let image = sourceImage(buffer, window: window)
        let extent = image.extent
        let sourceRaster = CGAffineTransform(a: 1, b: 0, c: 0, d: -1, tx: 0, ty: extent.height)
        let targetRaster = CGAffineTransform(a: 1, b: 0, c: 0, d: -1, tx: 0, ty: renderSize.height)
        let pivot = window.pivot ?? CGPoint(x: renderSize.width / 2, y: renderSize.height / 2)
        var placed = image.transformed(by: sourceRaster
            .concatenating(window.transform)
            .concatenating(zoom)
            .concatenating(window.motion?.transform(around: pivot) ?? .identity)
            .concatenating(targetRaster))
        if let area = window.area {
            let shown = CGRect(x: area.minX, y: renderSize.height - area.maxY, width: area.width, height: area.height)
            placed = window.card ? card(placed, in: shown, size: renderSize) : placed.cropped(to: shown)
        }
        guard window.opacity < 1 else { return placed }
        return placed.applyingFilter("CIColorMatrix", parameters: ["inputAVector": CIVector(x: 0, y: 0, z: 0, w: window.opacity)])
    }

    private func card(_ picture: CIImage, in rect: CGRect, size: CGSize) -> CIImage {
        let unit = size.height / tallBase.height
        let radius = tallCardRadius * unit, border = tallCardBorder * unit
        let clear = CIImage(color: .clear).cropped(to: rect)
        let rounded = picture.applyingFilter("CIBlendWithAlphaMask", parameters: [
            kCIInputBackgroundImageKey: clear, kCIInputMaskImageKey: roundedBox(rect, radius: radius, color: .white, opacity: 1)])
        let ring = roundedBox(rect, radius: radius, color: .white, opacity: Double(tallCardBorderOpacity))
            .applyingFilter("CISourceOutCompositing", parameters: [
                kCIInputBackgroundImageKey: roundedBox(rect.insetBy(dx: border, dy: border), radius: radius - border, color: .white, opacity: 1)])
        return ring.composited(over: rounded).cropped(to: rect)
    }

    private func inset(_ source: CIImage, crop: InsetCrop, cardRect: CGRect,
                       output: CIImage) -> CIImage {
        let extent = source.extent
        guard extent.width > 0, extent.height > 0 else { return output }
        let cropRect = CGRect(x: extent.minX + crop.x * extent.width,
                              y: extent.minY + (1 - crop.y - crop.height) * extent.height,
                              width: crop.width * extent.width,
                              height: crop.height * extent.height)
        let clipped = source.cropped(to: cropRect)
        let scale = CGAffineTransform(scaleX: cardRect.width / cropRect.width,
                                      y: cardRect.height / cropRect.height)
        let placed = clipped
            .transformed(by: CGAffineTransform(translationX: -cropRect.minX, y: -cropRect.minY))
            .transformed(by: scale)
            .transformed(by: CGAffineTransform(translationX: cardRect.minX, y: cardRect.minY))
        return placed.cropped(to: cardRect).composited(over: output)
    }

    private func highlights(_ plan: EffectPlan, at seconds: Double, renderSize size: CGSize,
                            over output: CIImage) -> CIImage {
        let range = CMTimeRange(start: .zero, duration: CMTime(seconds: plan.highlights.map(\.endS).max() ?? 0, preferredTimescale: 600))
        let window = InsetRenderWindow(range: range, transform: .identity, crop: nil, effects: plan)
        let passes = focusPasses([(output, window)], at: seconds, size: size)
        return passes.1.composited(over: passes.0.applyingFilter("CIMultiplyBlendMode", parameters: [kCIInputBackgroundImageKey: output]))
    }

    private func roundedBox(_ rect: CGRect, radius: CGFloat, color: CIColor, opacity: Double) -> CIImage {
        let filter = CIFilter.roundedRectangleGenerator()
        filter.extent = rect
        filter.radius = Float(radius)
        filter.color = CIColor(red: color.red, green: color.green, blue: color.blue, alpha: opacity, colorSpace: sRGB)!
        return filter.outputImage ?? CIImage.empty()
    }
}

final class HDRInsetVideoCompositor: InsetVideoCompositor {
    var supportsHDRSourceFrames: Bool { true }

    override var sourcePixelFormats: [OSType] { super.sourcePixelFormats + [kCVPixelFormatType_420YpCbCr10BiPlanarVideoRange] }
}

func hasHDR(_ asset: AVAsset) -> Bool {
    !(asset as SyncTrackAccess).tracks(withMediaCharacteristic: .containsHDRVideo).isEmpty
}

private func standardRange(_ buffer: CVPixelBuffer) -> CIImage {
    let curve = CVBufferCopyAttachment(buffer, kCVImageBufferTransferFunctionKey, nil) as? String
    let isPQ = curve == kCVImageBufferTransferFunction_SMPTE_ST_2084_PQ as String
    guard isPQ || curve == kCVImageBufferTransferFunction_ITU_R_2100_HLG as String else { return CIImage(cvPixelBuffer: buffer) }
    let codes = CIImage(cvPixelBuffer: buffer, options: [.colorSpace: NSNull()])
    return hdrKernel.apply(extent: codes.extent, arguments: [codes, isPQ ? 1 : 0])!
}

// Core Image's own HDR brightness changes with the build SDK.
// Scales by the brightest channel, because a per-channel roll-off shifts hues.
private let hdrKernel = CIColorKernel(source: """
kernel vec4 hdrToStandard(__sample pixel, float isPQ) {
    vec3 e = clamp(pixel.rgb, 0.0, 1.0);
    vec3 scene = mix(e * e / 3.0, (exp((e - 0.55991073) / 0.17883277) + 0.28466892) / 12.0, step(vec3(0.5), e));
    vec3 hlg = 1000.0 * pow(dot(scene, vec3(0.2627, 0.6780, 0.0593)), 0.2) * scene;
    vec3 p = pow(e, vec3(1.0 / 78.84375));
    vec3 pq = 10000.0 * pow(max(p - 0.8359375, 0.0) / (18.8515625 - 18.6875 * p), vec3(1.0 / 0.1593017578125));
    vec3 light = mix(hlg, pq, isPQ) / 203.0;
    vec3 rgb = max(vec3(dot(light, vec3(1.6605, -0.5876, -0.0728)),
                        dot(light, vec3(-0.1246, 1.1329, -0.0083)),
                        dot(light, vec3(-0.0182, -0.1006, 1.1187))), 0.0);
    float knee = 0.6;
    float top = max(max(rgb.r, rgb.g), rgb.b);
    float peak = (1000.0 / 203.0 - knee) / (1.0 - knee);
    float over = clamp((top - knee) / (1.0 - knee), 0.0, peak);
    float soft = knee + (1.0 - knee) * over * (1.0 + over / (peak * peak)) / (1.0 + over);
    return vec4(top > knee ? rgb * soft / top : rgb, pixel.a);
}
""")!

private let highlightBeamKernel = CIColorKernel(source: """
kernel vec4 highlightBeam(vec4 box, float radius, float width, float phase, float opacity, __color gold, __color strong) {
    vec2 p = destCoord() - box.xy - box.zw * 0.5;
    vec2 q = abs(p) - box.zw * 0.5 + radius;
    float edge = length(max(q, 0.0)) + min(max(q.x, q.y), 0.0) - radius;
    float alpha = clamp(width * 0.5 + 0.5 - abs(edge), 0.0, 1.0) * opacity;
    float angle = mod(atan(p.x, p.y) / 6.28318530718 - phase + 2.0, 1.0) * 360.0;
    float beam = smoothstep(200.0, 258.0, angle) * (1.0 - smoothstep(284.0, 320.0, angle));
    float tip = smoothstep(258.0, 268.0, angle) * (1.0 - smoothstep(268.0, 284.0, angle));
    vec3 color = mix(mix(gold.rgb, strong.rgb, beam), vec3(1.0), tip);
    return vec4(color * alpha, alpha);
}
""")!

private let sRGB = CGColorSpace(name: CGColorSpace.sRGB)!
private let highlightGlow = CIColor(red: 234.0 / 255, green: 175.0 / 255, blue: 72.0 / 255, colorSpace: sRGB)!
private let highlightStrong = CIColor(red: 245.0 / 255, green: 201.0 / 255, blue: 112.0 / 255, colorSpace: sRGB)!
private let highlightPad = [40.0, 20.0]

func effectZoom(_ plan: EffectPlan, at seconds: Double) -> CGAffineTransform {
    guard let zoom = plan.zooms.first(where: { $0.status == "applied" && $0.startS <= seconds && seconds < $0.endS }) else {
        return .identity
    }
    let share = seconds < zoom.inEndS ? (seconds - zoom.startS) / (zoom.inEndS - zoom.startS)
        : seconds < zoom.outStartS ? 1 : (zoom.endS - seconds) / (zoom.endS - zoom.outStartS)
    let progress = share < 0.5 ? 4 * share * share * share : 1 - pow(2 - 2 * share, 3) / 2
    let from = plan.conform, to = zoom.hold
    return retarget(from, to: EffectTransform(scale: from.scale + (to.scale - from.scale) * progress,
                                              centerX: from.centerX + (to.centerX - from.centerX) * progress,
                                              centerY: from.centerY + (to.centerY - from.centerY) * progress))
}

private func retarget(_ from: EffectTransform, to: EffectTransform) -> CGAffineTransform {
    CGAffineTransform(translationX: -from.centerX, y: -from.centerY)
        .concatenating(CGAffineTransform(scaleX: to.scale / from.scale, y: to.scale / from.scale))
        .concatenating(CGAffineTransform(translationX: to.centerX, y: to.centerY))
}

func glowOpacity(_ highlight: HighlightPlan, at seconds: Double) -> Double {
    guard highlight.status == "shown", let next = highlight.glow.firstIndex(where: { $0[0] > seconds }), next > 0 else { return 0 }
    let from = highlight.glow[next - 1], to = highlight.glow[next]
    return from[1] + (to[1] - from[1]) * (seconds - from[0]) / (to[0] - from[0])
}

func highlightOpacity(_ highlight: HighlightPlan, at seconds: Double) -> Double {
    guard highlight.status == "shown", highlight.startS <= seconds, seconds < highlight.endS else { return 0 }
    return min(1, highlight.fadeInS > 0 ? (seconds - highlight.startS) / highlight.fadeInS : 1,
               highlight.fadeOutS > 0 ? (highlight.endS - seconds) / highlight.fadeOutS : 1)
}
