import CoreGraphics
import Foundation
import ImageIO

let tallBase = CGSize(width: 1080, height: 1920)
private let tallFrame = CGRect(origin: .zero, size: tallBase)
let tallAttention = CGPoint(x: 485, y: 1010)
let tallFaceRest = CGPoint(x: 485, y: 960)
let tallCard = CGRect(x: 680, y: 370, width: 360, height: 450)
let tallCardRadius: CGFloat = 32
let tallCardBorder: CGFloat = 6
let tallCardBorderOpacity: CGFloat = 0.45
let tallCaptionCentre = CGPoint(x: tallBase.width / 2, y: 1300)
let tallCaptionWidth: CGFloat = 800

enum ShortsLayout: String, Codable, CaseIterable {
    case faceCard = "face_card"
    case talkingHeadBelow = "talking_head_below"
    case wideSlice = "wide_slice"
    case headless

    var screencastArea: CGRect {
        switch self {
        case .talkingHeadBelow: CGRect(x: 0, y: 0, width: 1080, height: 1280)
        case .wideSlice: CGRect(x: 0, y: 350, width: 1080, height: 1080)
        case .faceCard, .headless: tallFrame
        }
    }

    var screencastPivot: CGPoint {
        let area = screencastArea
        return area == tallFrame ? tallAttention : CGPoint(x: area.midX, y: area.midY)
    }

    var stackedHeadArea: CGRect? {
        switch self {
        case .talkingHeadBelow: CGRect(x: 0, y: screencastArea.maxY, width: 1080, height: 640)
        case .faceCard, .wideSlice: tallCard
        case .headless: nil
        }
    }

    var captionSeamY: CGFloat? { self == .talkingHeadBelow ? screencastArea.maxY : nil }
}

func tallPoint(_ point: CGPoint, _ size: CGSize) -> CGPoint {
    CGPoint(x: point.x * size.width / tallBase.width, y: point.y * size.height / tallBase.height)
}

func tallRect(_ rect: CGRect, _ size: CGSize) -> CGRect {
    let origin = tallPoint(rect.origin, size), corner = tallPoint(CGPoint(x: rect.maxX, y: rect.maxY), size)
    return CGRect(x: origin.x, y: origin.y, width: corner.x - origin.x, height: corner.y - origin.y)
}

func tallSlideToCover(_ aim: CGFloat, low: CGFloat, length: CGFloat, shown: CGFloat) -> CGFloat {
    shown > length - 1e-6 ? min(max(aim, low + length - shown / 2), low + shown / 2) : aim
}

func tallCoverPlacement(display: CGSize, area: CGRect, focus: CGPoint, target: CGPoint) -> (scale: CGFloat, center: CGPoint) {
    let scale = max(area.width / display.width, area.height / display.height)
    func centre(_ low: CGFloat, _ length: CGFloat, _ shown: CGFloat, _ share: CGFloat, _ aim: CGFloat) -> CGFloat {
        tallSlideToCover(aim + (0.5 - share) * shown, low: low, length: length, shown: shown)
    }
    return (scale, CGPoint(x: centre(area.minX, area.width, display.width * scale, focus.x, target.x),
                           y: centre(area.minY, area.height, display.height * scale, focus.y, target.y)))
}

func tallFacePlacement(display: CGSize, face: CGPoint, size: CGSize) -> (scale: CGFloat, center: CGPoint) {
    tallCoverPlacement(display: display, area: CGRect(origin: .zero, size: size), focus: face, target: tallPoint(tallFaceRest, size))
}

func tallCardPlacement(display: CGSize, face: CGPoint, area: CGRect) -> (scale: CGFloat, center: CGPoint) {
    tallCoverPlacement(display: display, area: area, focus: face, target: CGPoint(x: area.midX, y: area.midY))
}

func tallTalkingHeadPlacement(display: CGSize, faceX: CGFloat, area: CGRect) -> (scale: CGFloat, center: CGPoint) {
    let scale = area.height / display.height
    let shown = display.width * scale
    let centerX = tallSlideToCover(area.midX + (0.5 - faceX) * shown, low: area.minX, length: area.width, shown: shown)
    return (scale, CGPoint(x: shown >= area.width ? centerX : area.midX, y: area.midY))
}

func tallScreencastPlacement(display: CGSize, size: CGSize, layout: ShortsLayout = .faceCard) -> (scale: CGFloat, center: CGPoint) {
    let area = layout.screencastArea
    var aim = layout.screencastPivot
    if layout == .wideSlice { aim.x = tallAttention.x }
    aim = tallPoint(aim, size)
    if area != tallFrame {
        return tallCoverPlacement(display: display, area: tallRect(area, size), focus: CGPoint(x: 0.5, y: 0.5), target: aim)
    }
    let scale = size.height / display.height
    return (scale, CGPoint(x: tallSlideToCover(aim.x, low: 0, length: size.width, shown: display.width * scale),
                           y: tallSlideToCover(aim.y, low: 0, length: size.height, shown: display.height * scale)))
}

private let backdropLock = NSLock()
private var backdrops: [String: CGImage] = [:]

func tallBackdrop(_ path: String?, size: CGSize) -> CGImage? {
    guard let path, size.width >= 1, size.height >= 1 else { return nil }
    let key = "\(Int(size.width))x\(Int(size.height)) \(path)"
    backdropLock.lock()
    defer { backdropLock.unlock() }
    if let cached = backdrops[key] { return cached }
    guard let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil),
          let picture = CGImageSourceCreateImageAtIndex(source, 0, nil),
          let context = CGContext(data: nil, width: Int(size.width), height: Int(size.height), bitsPerComponent: 8, bytesPerRow: 0,
                                  space: CGColorSpace(name: CGColorSpace.sRGB)!, bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)
    else { return nil }
    let scale = max(size.width / CGFloat(picture.width), size.height / CGFloat(picture.height))
    let shown = CGSize(width: CGFloat(picture.width) * scale, height: CGFloat(picture.height) * scale)
    context.interpolationQuality = .high
    context.draw(picture, in: CGRect(x: (size.width - shown.width) / 2, y: (size.height - shown.height) / 2,
                                     width: shown.width, height: shown.height))
    guard let drawn = context.makeImage() else { return nil }
    backdrops[key] = drawn
    return drawn
}

func restingCentre(_ clip: TrackClip, tall: TallFacts?, size: CGSize, frame: Int? = nil) -> CGPoint {
    let middle = CGPoint(x: size.width / 2, y: size.height / 2)
    guard let tall else { return middle }
    if tall.panelClips.contains(clip.id) { return tallPoint(tall.shortsLayout.screencastPivot, size) }
    guard isTalkingHead(clip) else { return middle }
    let at = min(max(frame ?? clip.startFrame, clip.startFrame), clip.startFrame + clip.durationFrames - 1)
    if let area = tall.shortsLayout.stackedHeadArea, tall.isStacked(at: at) {
        let placed = tallRect(area, size)
        return CGPoint(x: placed.midX, y: placed.midY)
    }
    return tallPoint(tallFaceRest, size)
}
