import CoreGraphics
import CoreText
import Foundation

struct CaptionWord: Codable, Hashable {
    let text: String
    let startMs: Int
    let endMs: Int
    let line: Int
}

struct CaptionCue: Codable, Hashable {
    let startMs: Int
    let endMs: Int
    let words: [CaptionWord]
}

struct CaptionStroke: Codable, Hashable {
    var color: String
    var width: Double
}

struct CaptionShadow: Codable, Hashable {
    var color: String
    var blur: Double
    var y: Double
}

struct CaptionBox: Codable, Hashable {
    var color: String
    var padding: Double
    var radius: Double
}

struct CaptionLook: Codable, Hashable {
    var id: String
    var name: String
    var font: String
    var weight: Int
    var size: Double
    var fill: String
    var outline: CaptionStroke?
    var shadow: CaptionShadow?
    var box: CaptionBox?
    var spokenColor: String
    var spokenScale: Double
    var capitals: Bool
    var lineLength: Int
    var lineCount: Int
    var lowerY: Double
}

struct ShortsCaptionStyle: Equatable {
    var font: String
    var spokenColor: String

    static let standard = ShortsCaptionStyle(font: "DM Sans", spokenColor: "#FFBE4B")
}

struct CaptionsWire: Decodable, Equatable {
    let style: String
    let look: CaptionLook
    let cues: [CaptionCue]
}

struct CaptionTrack: Equatable {
    let cues: [CaptionCue]
    let look: CaptionLook
    let tall: Bool
    var seam: CaptionSeam? = nil
}

struct CaptionSeam: Encodable, Equatable {
    let y: CGFloat
    let ranges: [Range<Double>]
}

struct CaptionPicture {
    let image: CGImage
    let origin: CGPoint
}

struct CaptionLayout {
    let font: CTFont
    let fontSize: CGFloat
    let size: CGSize
    let texts: [String]
    let rects: [CGRect]
    let baselines: [CGFloat]
}

func captionColor(_ hex: String) -> CGColor {
    let digits = hex.dropFirst()
    guard hex.first == "#", digits.count == 6 || digits.count == 8, digits.allSatisfy(\.isHexDigit),
          let value = UInt32(digits, radix: 16) else { return CGColor(srgbRed: 1, green: 1, blue: 1, alpha: 1) }
    let rgba = digits.count == 6 ? value << 8 | 0xFF : value
    let channel = { (shift: UInt32) in CGFloat((rgba >> shift) & 0xFF) / 255 }
    return CGColor(srgbRed: channel(24), green: channel(16), blue: channel(8), alpha: channel(0))
}

func captionHex(_ color: CGColor) -> String? {
    guard let components = color.converted(to: CGColorSpace(name: CGColorSpace.sRGB)!, intent: .defaultIntent, options: nil)?.components,
          components.count >= 3 else { return nil }
    return "#" + components.prefix(3).map { String(format: "%02X", Int((min(max($0, 0), 1) * 255).rounded())) }.joined()
}

func captionFont(_ look: CaptionLook, size: CGFloat) -> CTFont {
    let weights: [(Int, CGFloat)] = [(400, 0), (500, 0.23), (600, 0.3), (700, 0.4), (800, 0.56), (900, 0.62)]
    let trait = weights.min { abs($0.0 - look.weight) < abs($1.0 - look.weight) }!.1
    let descriptor = CTFontDescriptorCreateWithAttributes([kCTFontFamilyNameAttribute: look.font,
                                                           kCTFontTraitsAttribute: [kCTFontWeightTrait: trait]] as CFDictionary)
    let font = CTFontCreateWithFontDescriptor(descriptor, size, nil)
    return CTFontCopyFamilyName(font) as String == look.font ? font : CTFontCreateWithName("HelveticaNeue-Bold" as CFString, size, nil)
}

func captionFontFamilies() -> [String] {
    (CTFontManagerCopyAvailableFontFamilyNames() as? [String] ?? []).filter { !$0.hasPrefix(".") }
        .sorted { $0.localizedStandardCompare($1) == .orderedAscending }
}

func captionFontInstalled(_ family: String) -> Bool { captionFontFamilies().contains(family) }

private func captionLine(_ text: String, _ font: CTFont) -> CTLine {
    CTLineCreateWithAttributedString(NSAttributedString(string: text, attributes: [
        NSAttributedString.Key(kCTFontAttributeName as String): font,
        NSAttributedString.Key(kCTForegroundColorFromContextAttributeName as String): true]))
}

func captionWidth(_ text: String, _ font: CTFont) -> CGFloat {
    CGFloat(CTLineGetTypographicBounds(captionLine(text, font), nil, nil, nil))
}

func captionLayout(_ cue: CaptionCue, look: CaptionLook, size: CGSize, tall: Bool = false) -> CaptionLayout {
    let texts = cue.words.map { look.capitals ? $0.text.uppercased(with: Locale(identifier: "en_US_POSIX")) : $0.text }
    let lines = Array(Set(cue.words.map(\.line))).sorted()
    func layout(_ fontSize: CGFloat) -> (CaptionLayout, CGFloat) {
        let font = captionFont(look, size: fontSize)
        let outline = CGFloat(look.outline?.width ?? 0) * fontSize, scale = max(CGFloat(look.spokenScale), 1)
        let space = captionWidth(" ", font) + outline, clearance = 0.04 * fontSize
        let widths = texts.map { captionWidth($0, font) }
        let reach = texts.indices.map { index in
            let ink = CTLineGetBoundsWithOptions(captionLine(texts[index], font), .useGlyphPathBounds)
            return (left: outline - ink.minX, right: ink.maxX + outline - widths[index])
        }
        func grown(_ index: Int, _ side: CGFloat) -> CGFloat { scale * (widths[index] / 2 + side) - widths[index] / 2 }
        func gap(_ a: Int, _ b: Int) -> CGFloat {
            max(space, grown(a, reach[a].right) + reach[b].left + clearance, reach[a].right + grown(b, reach[b].left) + clearance)
        }
        let rows = lines.map { line in cue.words.indices.filter { cue.words[$0].line == line } }
        let contents = rows.map { row in zip(row, row.dropFirst()).map(gap).reduce(row.map { widths[$0] }.reduce(0, +), +) }
        let pads = rows.map { row in
            max(0.5 * fontSize, grown(row.first!, reach[row.first!].left) + clearance, grown(row.last!, reach[row.last!].right) + clearance)
        }
        let span = zip(contents, pads).map { $0 + 2 * $1 }.max() ?? 0
        let margin = 0.5 * fontSize, lineHeight = 1.2 * fontSize
        let ascent = CTFontGetAscent(font), descent = CTFontGetDescent(font)
        var rects = [CGRect](repeating: .zero, count: texts.count), baselines = [CGFloat](repeating: 0, count: texts.count)
        for (number, row) in rows.enumerated() {
            var x = (span - contents[number]) / 2
            let y = margin + CGFloat(number) * lineHeight
            for (position, index) in row.enumerated() {
                rects[index] = CGRect(x: x, y: y, width: widths[index], height: lineHeight)
                baselines[index] = y + (lineHeight - ascent - descent) / 2 + ascent
                if position + 1 < row.count { x += widths[index] + gap(index, row[position + 1]) }
            }
        }
        let block = CGSize(width: span.rounded(.up), height: (CGFloat(lines.count) * lineHeight + 2 * margin).rounded(.up))
        return (CaptionLayout(font: font, fontSize: fontSize, size: block, texts: texts, rects: rects, baselines: baselines), span - fontSize)
    }
    let fontSize = CGFloat(look.size) * min(size.width, size.height)
    let (first, widest) = layout(fontSize)
    let limit = tall ? tallCaptionWidth * size.width / tallBase.width : 0.9 * size.width
    return widest > limit ? layout(fontSize * limit / widest).0 : first
}

func drawCaption(_ cue: CaptionCue, spoken: Int, look: CaptionLook, size: CGSize, tall: Bool = false) -> CGImage {
    let layout = captionLayout(cue, look: look, size: size, tall: tall)
    let width = Int(layout.size.width), height = Int(layout.size.height), fontSize = layout.fontSize
    let context = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: 0,
                            space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    func flipped(_ rect: CGRect) -> CGRect { CGRect(x: rect.minX, y: CGFloat(height) - rect.maxY, width: rect.width, height: rect.height) }
    if let box = look.box {
        for line in Set(cue.words.map(\.line)) {
            let rects = cue.words.indices.filter { cue.words[$0].line == line }.map { layout.rects[$0] }
            let around = flipped(rects.dropFirst().reduce(rects[0]) { $0.union($1) }).insetBy(dx: -box.padding * fontSize, dy: -box.padding * fontSize)
            context.addPath(CGPath(roundedRect: around, cornerWidth: box.radius * fontSize, cornerHeight: box.radius * fontSize, transform: nil))
        }
        context.setFillColor(captionColor(box.color))
        context.fillPath()
    }
    func words(_ draw: (Int) -> Void) {
        for index in layout.texts.indices {
            let rect = flipped(layout.rects[index])
            context.saveGState()
            if index == spoken {
                context.translateBy(x: rect.midX, y: rect.midY)
                context.scaleBy(x: look.spokenScale, y: look.spokenScale)
                context.translateBy(x: -rect.midX, y: -rect.midY)
            }
            let line = captionLine(layout.texts[index], layout.font)
            context.textMatrix = .identity
            context.textPosition = CGPoint(x: rect.midX - CGFloat(CTLineGetTypographicBounds(line, nil, nil, nil)) / 2,
                                           y: CGFloat(height) - layout.baselines[index])
            draw(index)
            CTLineDraw(line, context)
            context.restoreGState()
        }
    }
    if let outline = look.outline {
        words { _ in
            context.setTextDrawingMode(.stroke)
            context.setLineWidth(2 * outline.width * fontSize)
            context.setLineJoin(.round)
            context.setStrokeColor(captionColor(outline.color))
        }
    }
    words { index in
        context.setTextDrawingMode(.fill)
        if let shadow = look.shadow {
            context.setShadow(offset: CGSize(width: 0, height: -shadow.y * fontSize), blur: shadow.blur * fontSize, color: captionColor(shadow.color))
        }
        context.setFillColor(captionColor(index == spoken ? look.spokenColor : look.fill))
    }
    return context.makeImage()!
}

struct CaptionImageKey: Hashable {
    let look: CaptionLook
    let width: Int
    let height: Int
    let cue: CaptionCue
    let spoken: Int
    var tall = false
}

final class CaptionImageCache {
    static let shared = CaptionImageCache()
    private let lock = NSLock()
    private var images: [CaptionImageKey: CGImage] = [:]
    private var order: [CaptionImageKey] = []
    private var bytes = 0
    private(set) var draws = 0

    var count: Int {
        lock.lock(); defer { lock.unlock() }
        return images.count
    }

    func image(_ key: CaptionImageKey) -> CGImage {
        lock.lock()
        let hit = images[key]
        lock.unlock()
        if let hit { return hit }
        let image = drawCaption(key.cue, spoken: key.spoken, look: key.look, size: CGSize(width: key.width, height: key.height), tall: key.tall)
        lock.lock(); defer { lock.unlock() }
        draws += 1
        if let drawn = images[key] { return drawn }
        images[key] = image
        order.append(key)
        bytes += image.bytesPerRow * image.height
        while bytes > 64 << 20 && order.count > 1 || order.count > 512, let old = images.removeValue(forKey: order.removeFirst()) {
            bytes -= old.bytesPerRow * old.height
        }
        return image
    }
}

func captionFrame(_ track: CaptionTrack, time: Double, size: CGSize) -> CaptionPicture? {
    let ms = Int((time * 1000 + 0.001).rounded(.down))
    guard let cue = track.cues.first(where: { $0.startMs <= ms && ms < $0.endMs }), !cue.words.isEmpty else { return nil }
    let spoken = cue.words.lastIndex { $0.startMs <= ms } ?? 0
    let image = CaptionImageCache.shared.image(CaptionImageKey(look: track.look, width: Int(size.width), height: Int(size.height), cue: cue,
                                                               spoken: spoken, tall: track.tall))
    var tallCentre = tallCaptionCentre
    if let seam = track.seam, seam.ranges.contains(where: { $0.contains(time) }) { tallCentre.y = seam.y }
    let centre = track.tall ? tallPoint(tallCentre, size) : CGPoint(x: size.width / 2, y: CGFloat(track.look.lowerY) * size.height)
    let height = CGFloat(image.height)
    let top = min(max(centre.y - height / 2, 0), size.height - height)
    return CaptionPicture(image: image, origin: CGPoint(x: (centre.x - CGFloat(image.width) / 2).rounded(), y: top.rounded()))
}

func shortsLook(_ look: CaptionLook, style: ShortsCaptionStyle) -> CaptionLook {
    var shorts = look
    shorts.spokenColor = style.spokenColor
    if captionFontInstalled(style.font) { shorts.font = style.font }
    return shorts
}

func captionTrack(_ timeline: Timeline, style: ShortsCaptionStyle = AppSettings.shortsCaptionStyle()) -> CaptionTrack? {
    guard let captions = timeline.captions, !captions.cues.isEmpty else { return nil }
    var seam: CaptionSeam?
    if let tall = timeline.tall, let y = tall.shortsLayout.captionSeamY {
        let rate = Double(max(timeline.timebase, 1))
        let ranges = tall.stacked.map { Double($0[0]) / rate..<Double($0[1]) / rate }.filter { range in
            captions.cues.contains { cue in
                !cue.words.isEmpty && Double(cue.startMs) / 1000 < range.upperBound && range.lowerBound < Double(cue.endMs) / 1000
            }
        }
        if !ranges.isEmpty { seam = CaptionSeam(y: y, ranges: ranges) }
    }
    return CaptionTrack(cues: captions.cues, look: timeline.tall == nil ? captions.look : shortsLook(captions.look, style: style),
                        tall: timeline.tall != nil, seam: seam)
}
