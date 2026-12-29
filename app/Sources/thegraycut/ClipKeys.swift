import Foundation

func keyFrame(_ clip: TrackClip, playheadS: Double, rate: Double) -> Int? {
    let frame = Int((playheadS*rate).rounded())
    return clip.startFrame <= frame && frame < clip.startFrame+clip.durationFrames ? frame : nil
}

func keySource(_ clip: TrackClip, frame: Int, rate: Double) -> Double {
    if frame == clip.startFrame { return clip.sourceIn.seconds }
    if frame == clip.startFrame+clip.durationFrames { return clip.sourceOut.seconds }
    return clip.sourceIn.seconds+Double(frame-clip.startFrame)*clip.speed/rate
}

func keySits(_ point: [Double], clip: TrackClip, frame: Int, rate: Double) -> Bool {
    Int((Double(clip.startFrame)+(point[0]-clip.sourceIn.seconds)*rate/clip.speed).rounded()) == frame
}

func keyPoints(_ clip: TrackClip, _ setting: String) -> [[Double]]? {
    switch setting {
    case "scale": return clip.keyframes?.scale
    case "position": return clip.keyframes?.position
    default: return clip.keyframes?.opacity
    }
}

func settingValues(_ clip: TrackClip, _ setting: String, frame: Int, rate: Double) -> [Double] {
    if let points = keyPoints(clip, setting) { return keyed(points, at: keySource(clip, frame: frame, rate: rate)) }
    switch setting {
    case "scale": return [(clip.motion?.scale ?? 1)*100]
    case "position": return [clip.motion?.offsetX ?? 0, clip.motion?.offsetY ?? 0]
    default: return [clip.opacity]
    }
}

func placingKey(_ points: [[Double]]?, clip: TrackClip, frame: Int, rate: Double, values: [Double]) -> [[Double]] {
    ((points ?? []).filter { !keySits($0, clip: clip, frame: frame, rate: rate) }
        + [[keySource(clip, frame: frame, rate: rate)]+values]).sorted { $0[0] < $1[0] }
}

func removingKey(_ points: [[Double]], clip: TrackClip, frame: Int, rate: Double) -> [[Double]] {
    points.filter { !keySits($0, clip: clip, frame: frame, rate: rate) }
}

func keyPlan(_ raw: KeyframePlan, clip: TrackClip, rate: Double) -> KeyframePlan {
    func convert(_ points: [[Double]]?, divisor: Double = 1) -> [[Double]]? {
        points?.map { [Double(clip.startFrame)/rate+($0[0]-clip.sourceIn.seconds)/clip.speed]+$0.dropFirst().map { $0/divisor } }
    }
    return KeyframePlan(scale: convert(raw.scale, divisor: 100), position: convert(raw.position), opacity: convert(raw.opacity))
}

func keyEdit(_ clip: TrackClip, _ setting: String, _ keys: [[Double]]) -> [String: Any] {
    ["action": "clip_keyframes", "clip_id": clip.id, "setting": setting, "keys": keys]
}

extension AppModel {
    func toggleKey(_ clip: TrackClip, _ setting: String) {
        let rate = Double(max(timeline?.timebase ?? 30, 1))
        guard let frame = keyFrame(clip, playheadS: playheadS, rate: rate) else { return }
        let points = keyPoints(clip, setting)
        let keys: [[Double]]
        if let points, points.contains(where: { keySits($0, clip: clip, frame: frame, rate: rate) }) {
            keys = removingKey(points, clip: clip, frame: frame, rate: rate)
        } else {
            keys = placingKey(points, clip: clip, frame: frame, rate: rate,
                              values: settingValues(clip, setting, frame: frame, rate: rate))
        }
        editTracks(keyEdit(clip, setting, keys))
    }
}
