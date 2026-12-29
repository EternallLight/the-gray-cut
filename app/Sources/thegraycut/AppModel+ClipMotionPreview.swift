import AVFoundation
import Foundation

func validClipMotion(_ motion: ClipMotion, clip: TrackClip, timeline: Timeline) -> Bool {
    guard motion.offsetX.isFinite, motion.offsetY.isFinite, abs(motion.offsetX) <= 1_000_000, abs(motion.offsetY) <= 1_000_000,
          motion.scale.isFinite, motion.scale > 0, let asset = timeline.assets[clip.assetId], asset.width > 0, asset.height > 0 else { return false }
    let fit = min(Double(timeline.sequenceFormat.width)/Double(asset.width), Double(timeline.sequenceFormat.height)/Double(asset.height))
    let scales = clip.effectPlan.map { [$0.conform.scale]+$0.zooms.filter { $0.status == "applied" }.map { $0.hold.scale } } ?? [fit]
    return scales.allSatisfy { let scaled = $0*motion.scale; return scaled.isFinite && scaled > 0 && scaled <= 10 }
}

func replacingClipMotion(in video: AVVideoComposition, clip: TrackClip, layout: TrackLayout,
                         timebase: Int, motion: ClipMotion?, keyframes: KeyframePlan? = nil) -> AVVideoComposition? {
    let tracks = layout.tracks.filter { track in
        track.kind == "video" && track.visible && layout.clips.contains { $0.trackId == track.id }
    }
    guard timebase > 0, clip.kind == "video", clip.visible, !clip.suppressed,
          let index = tracks.firstIndex(where: { $0.id == clip.trackId }),
          video.instructions.count == 1, let instruction = video.instructions.first as? InsetVideoInstruction,
          var layers = instruction.configuration.layers, layers.indices.contains(index),
          let result = video.mutableCopy() as? AVMutableVideoComposition else { return nil }
    let range = CMTimeRange(start: CMTime(value: Int64(clip.startFrame), timescale: Int32(timebase)),
                            duration: CMTime(value: Int64(clip.durationFrames), timescale: Int32(timebase)))
    let matches = layers[index].windows.indices.filter { layers[index].windows[$0].crop == nil && layers[index].windows[$0].range == range }
    guard matches.count == 1, let window = matches.first else { return nil }
    var windows = layers[index].windows
    windows[window].motion = motion
    if let keyframes { windows[window].keyframes = keyframes }
    layers[index] = TrackRenderLayer(trackID: layers[index].trackID, windows: windows)
    var configuration = instruction.configuration
    configuration.layers = layers
    result.instructions = [InsetVideoInstruction(configuration: configuration, range: instruction.timeRange)]
    return result
}

@MainActor
final class ClipMotionPreview {
    private weak var model: AppModel?
    private let owner: EngineClient
    private let revision: Int
    private let generation: Int
    private let clip: TrackClip
    private let layout: TrackLayout
    private let timebase: Int
    private weak var item: AVPlayerItem?
    private var original: AVVideoComposition?
    private var applied: AVVideoComposition?

    init?(model: AppModel, clip: TrackClip) {
        guard let owner = model.engine, let timeline = model.timeline, let layout = timeline.trackLayout else { return nil }
        self.model = model
        self.owner = owner
        revision = model.editRevision
        generation = model.timelineGestureGeneration
        self.clip = clip
        self.layout = layout
        timebase = timeline.timebase
        item = model.player?.currentItem
        original = item?.videoComposition
        model.clipMotionPreview = self
    }

    func repainted(_ old: AVVideoComposition, as new: AVVideoComposition?) {
        if applied === old { applied = new }
        if original === old { original = new }
    }

    var isCurrent: Bool {
        guard let model, let item, let original else { return false }
        return model.engine === owner && model.editRevision == revision && model.timelineGestureGeneration == generation
            && model.inspectedTrackClip?.id == clip.id && model.canEditTimeline
            && model.timeline?.trackLayout?.tracks.first(where: { $0.id == clip.trackId })?.locked == false
            && model.player?.currentItem === item && item.videoComposition === (applied ?? original)
    }

    func drafts(_ clipID: String) -> Bool { applied != nil && clip.id == clipID && isCurrent }

    func update(_ motion: ClipMotion?, keyframes: KeyframePlan? = nil) {
        guard isCurrent, let model, let timeline = model.timeline, motion.map({ validClipMotion($0, clip: clip, timeline: timeline) }) ?? true,
              let item, let original,
              let video = replacingClipMotion(in: original, clip: clip, layout: layout, timebase: timebase, motion: motion, keyframes: keyframes) else { return }
        item.videoComposition = video
        applied = item.videoComposition
        model.player?.seek(to: CMTime(seconds: model.playheadS, preferredTimescale: 600), toleranceBefore: .zero, toleranceAfter: .zero)
        model.liveGraphics.tick(playheadS: model.playheadS)
    }

    func cancel() {
        guard let model, let item, model.player?.currentItem === item,
              let applied, item.videoComposition === applied else { return }
        item.videoComposition = original
        self.applied = nil
        model.player?.seek(to: CMTime(seconds: model.playheadS, preferredTimescale: 600), toleranceBefore: .zero, toleranceAfter: .zero)
        model.liveGraphics.tick(playheadS: model.playheadS)
    }
}
