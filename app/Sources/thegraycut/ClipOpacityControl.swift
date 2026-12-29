import SwiftUI

struct ClipOpacityEnvelope {
    let clip: TrackClip
    let width: Double
    let height: Double
    let rate: Double
    var top: Double { min(20, height/2) }
    var bottom: Double { max(top+1, height-6) }
    var level: Double { bottom-clip.opacity*(bottom-top) }
    var edges: (Double, Double) {
        let length = Double(max(1, clip.durationFrames))
        return (Double(clip.videoFadeInFrames ?? 0)/length*width,
                width-Double(clip.videoFadeOutFrames ?? 0)/length*width)
    }
    func level(atX x: Double) -> Double {
        guard let points = clip.keyframePlan?.opacity else { return level }
        let frame = min(1, max(0, x/max(1, width)))*Double(clip.durationFrames)
        let first = Double(clip.videoFadeInFrames ?? 0), last = Double(clip.videoFadeOutFrames ?? 0)
        let fade = min(1, first > 0 ? frame/first : 1, last > 0 ? (Double(clip.durationFrames)-frame)/last : 1)
        let opacity = keyed(points, at: (Double(clip.startFrame)+frame)/rate)[0]*fade
        return bottom-opacity*(bottom-top)
    }

    var handles: [CGPoint] {
        let (first, last) = edges
        let close = last-first < 12
        if clip.keyframePlan?.opacity != nil {
            return zip([first, last], [-4.0, 4]).map { x, nudge in
                let x = min(width-8, max(8, x))
                return CGPoint(x: x, y: level(atX: x)+(close ? nudge : 0))
            }
        }
        return [CGPoint(x: min(width-8, max(8, first)), y: level-(close ? 4 : 0)),
                CGPoint(x: min(width-8, max(8, last)), y: level+(close ? 4 : 0))]
    }

    func part(at point: CGPoint) -> String? {
        guard width >= 24 else { return nil }
        let a = hypot(point.x-handles[0].x, point.y-handles[0].y)
        let b = hypot(point.x-handles[1].x, point.y-handles[1].y)
        if min(a, b) <= 7 { return a <= b ? "opacity-in" : "opacity-out" }
        guard clip.keyframePlan?.opacity == nil else { return nil }
        return abs(point.y-level) <= 5 && handles[0].x < point.x && point.x < handles[1].x ? "opacity-level" : nil
    }

    func dragged(_ part: String, dx: Double, dy: Double) -> TrackClip {
        var value = clip
        let delta = Int((dx/max(1, width)*Double(value.durationFrames)).rounded())
        switch part {
        case "opacity-in":
            value.videoFadeInFrames = min(value.durationFrames-(value.videoFadeOutFrames ?? 0), max(0, (value.videoFadeInFrames ?? 0)+delta))
        case "opacity-out":
            value.videoFadeOutFrames = min(value.durationFrames-(value.videoFadeInFrames ?? 0), max(0, (value.videoFadeOutFrames ?? 0)-delta))
        default:
            value.opacity = min(1, max(0, clip.opacity-dy/(bottom-top)))
        }
        return value
    }
}

struct ClipOpacityControl: View {
    let envelope: ClipOpacityEnvelope
    let selected: Bool

    var body: some View {
        Canvas { context, _ in
            guard envelope.width >= 24 else { return }
            let margin = selected ? 6.0 : 0
            context.clip(to: Path(CGRect(x: margin, y: 0, width: envelope.width-2*margin, height: envelope.height)))
            let (first, last) = envelope.edges
            let y = envelope.level
            var path = Path()
            if let keys = envelope.clip.keyframePlan?.opacity {
                let positions = Set(stride(from: 0.0, to: envelope.width, by: 4))
                    .union([0, envelope.width, first, last])
                    .union(keys.map { ($0[0]*envelope.rate-Double(envelope.clip.startFrame))/Double(envelope.clip.durationFrames)*envelope.width })
                    .filter { 0 <= $0 && $0 <= envelope.width }.sorted()
                for (index, x) in positions.enumerated() {
                    let point = CGPoint(x: x, y: envelope.level(atX: x))
                    if index == 0 { path.move(to: point) }
                    else { path.addLine(to: point) }
                }
            } else {
                path.move(to: CGPoint(x: 0, y: (envelope.clip.videoFadeInFrames ?? 0) > 0 ? envelope.bottom : y))
                path.addLine(to: CGPoint(x: first, y: y))
                path.addLine(to: CGPoint(x: last, y: y))
                path.addLine(to: CGPoint(x: envelope.width, y: (envelope.clip.videoFadeOutFrames ?? 0) > 0 ? envelope.bottom : y))
            }
            context.stroke(path, with: .color(.black.opacity(0.5)), lineWidth: 3)
            context.stroke(path, with: .color(.white.opacity(0.9)), lineWidth: 1)
            if selected {
                for point in envelope.handles {
                    context.fill(Path(ellipseIn: CGRect(x: point.x-3, y: point.y-3, width: 6, height: 6)), with: .color(.white))
                }
            }
        }.allowsHitTesting(false)
    }
}
