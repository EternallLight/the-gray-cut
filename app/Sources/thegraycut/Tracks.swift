import AVFoundation
import Foundation

struct TimelineTrack: Codable, Identifiable, Equatable {
    let id: String
    let kind: String
    let name: String
    let muted: Bool
    let gainDb: Double
    var visible = true
    var locked = false
    var required = false
}

let louderCopyGainDb = 12.0

struct TrackClip: Codable, Identifiable, Equatable {
    var id: String
    var originId: String
    var originKind: String
    var kind: String
    var trackId: String
    var assetId: String
    var startFrame: Int
    var durationFrames: Int
    var sourceIn: Rational
    var sourceOut: Rational
    var speed: Double
    var visible: Bool
    var opacity: Double
    var policy: String
    var talkingHead: Bool
    var linkId: String?
    var suppressed: Bool
    var audioFadeInFrames: Int?
    var audioFadeOutFrames: Int?
    var gainDb: Double?
    var soundFadeInFrames: Int?
    var soundFadeOutFrames: Int?
    var videoFadeInFrames: Int?
    var videoFadeOutFrames: Int?
    var effectPlan: EffectPlan?
    var motion: ClipMotion?
    var keyframePlan: KeyframePlan?
    var keyframes: KeyframePlan?
    var provenance: ClipProvenance?
    var effects: [OverlayEffect]?
    var audioPolicy: String { ["speech", "external"].contains(policy) ? policy : "source" }

    var soundFades: (fadeIn: Int, fadeOut: Int) {
        let first = soundFadeInFrames ?? 0, last = soundFadeOutFrames ?? 0
        return (first > 0 ? first : min(durationFrames/2, audioFadeInFrames ?? 0, durationFrames-last),
                last > 0 ? last : min(durationFrames/2, audioFadeOutFrames ?? 0, durationFrames-first))
    }

    func audioKey(louder: Bool) -> String { louder ? audioPolicy+String(format: "@%.6f", louderCopyGainDb) : audioPolicy }

    func sameExceptSound(_ other: TrackClip) -> Bool {
        var matching = self
        matching.gainDb = other.gainDb
        matching.soundFadeInFrames = other.soundFadeInFrames
        matching.soundFadeOutFrames = other.soundFadeOutFrames
        return matching == other
    }
}

struct KeyframePlan: Codable, Equatable {
    var scale: [[Double]]?
    var position: [[Double]]?
    var opacity: [[Double]]?
}

func keyed(_ points: [[Double]], at seconds: Double) -> [Double] {
    if seconds <= points[0][0] { return Array(points[0].dropFirst()) }
    for (first, last) in zip(points, points.dropFirst()) where seconds <= last[0] {
        let share = (seconds-first[0])/(last[0]-first[0])
        return zip(first.dropFirst(), last.dropFirst()).map { $0+($1-$0)*share }
    }
    return Array(points[points.count-1].dropFirst())
}

struct ClipMotion: Codable, Equatable {
    var offsetX: Double = 0
    var offsetY: Double = 0
    var scale: Double = 1

    func transform(in size: CGSize) -> CGAffineTransform { transform(around: CGPoint(x: size.width / 2, y: size.height / 2)) }

    func transform(around pivot: CGPoint) -> CGAffineTransform {
        CGAffineTransform(a: scale, b: 0, c: 0, d: scale,
                          tx: pivot.x*(1-scale)+offsetX, ty: pivot.y*(1-scale)+offsetY)
    }
}

struct TrackLayout: Codable, Equatable {
    var version: Int
    var tracks: [TimelineTrack]
    var clips: [TrackClip]

    var enabledAudioClips: [TrackClip] { clips.filter { $0.kind == "audio" && !$0.suppressed } }

    var louderTracks: Set<String> {
        let gains = Dictionary(uniqueKeysWithValues: tracks.map { ($0.id, $0.gainDb) })
        return Set(enabledAudioClips.filter { (gains[$0.trackId] ?? 0)+($0.gainDb ?? 0) > 0 }.map(\.trackId))
    }
}

struct TrackRenderLayer {
    let trackID: CMPersistentTrackID
    let windows: [InsetRenderWindow]
}

final class PreviewAssetCache: @unchecked Sendable {
    static let shared = PreviewAssetCache()
    private let lock = NSLock()
    private let assets = NSMapTable<NSString, AVURLAsset>.strongToWeakObjects()

    func asset(_ path: String) -> AVURLAsset {
        let url = URL(fileURLWithPath: path)
        let values = try? url.resourceValues(forKeys: [.contentModificationDateKey, .fileSizeKey])
        let key = "\(values?.contentModificationDate?.timeIntervalSinceReferenceDate ?? 0) \(values?.fileSize ?? -1) \(path)" as NSString
        lock.lock()
        defer { lock.unlock() }
        if let cached = assets.object(forKey: key) { return cached }
        let asset = AVURLAsset(url: url)
        assets.setObject(asset, forKey: key)
        return asset
    }
}

func buildTrackAudioMix(_ layout: TrackLayout, timebase: Int, trackIDs: [String: CMPersistentTrackID], louder: Set<String>, soloed: Set<String> = []) -> AVMutableAudioMix {
    let audioTracks = layout.tracks.filter { $0.kind == "audio" }
    let soloAudio = soloed.intersection(audioTracks.map(\.id))
    let audio = AVMutableAudioMix()
    audio.inputParameters = audioTracks.compactMap { track in
        guard let id = trackIDs[track.id] else { return nil }
        let mix = AVMutableAudioMixInputParameters()
        mix.trackID = id
        let silenced = track.muted || !soloAudio.isEmpty && !soloAudio.contains(track.id)
        func level(_ clipGainDb: Double) -> Float {
            silenced ? 0 : Float(pow(10, (min(louderCopyGainDb, track.gainDb+clipGainDb)-(louder.contains(track.id) ? louderCopyGainDb : 0))/20))
        }
        mix.setVolume(level(0), at: .zero)
        let clips = layout.clips.filter { $0.trackId == track.id && $0.visible && !$0.suppressed }.sorted { $0.startFrame < $1.startFrame }
        for (index, clip) in clips.enumerated() {
            let gain = level(clip.gainDb ?? 0), fades = clip.soundFades
            let start = CMTime(value: Int64(clip.startFrame), timescale: Int32(timebase))
            let end = CMTime(value: Int64(clip.startFrame+clip.durationFrames), timescale: Int32(timebase))
            let fadeIn = CMTime(value: Int64(fades.fadeIn), timescale: Int32(timebase)), fadeOut = CMTime(value: Int64(fades.fadeOut), timescale: Int32(timebase))
            mix.setVolume(gain, at: start)
            if fadeIn > .zero { mix.setVolumeRamp(fromStartVolume: 0, toEndVolume: gain, timeRange: CMTimeRange(start: start, duration: fadeIn)) }
            if fadeOut > .zero {
                mix.setVolumeRamp(fromStartVolume: gain, toEndVolume: 0, timeRange: CMTimeRange(start: end-fadeOut, duration: fadeOut))
            } else if index+1 < clips.count, level(clips[index+1].gainDb ?? 0) != gain {
                // Volume slides between points, so hold it until the cut.
                mix.setVolume(gain, at: end-CMTime(value: 1, timescale: 48000))
            }
        }
        return mix
    }
    return audio
}

func isTalkingHead(_ clip: TrackClip) -> Bool { clip.originKind == "segment" || clip.provenance?.kind == "segment" }

func isTake(_ clip: TrackClip) -> Bool { isTalkingHead(clip) && clip.policy != "external" }

func tallWindows(_ clip: TrackClip, tall: TallFacts, input: AVAssetTrack, placed: CMTimeRange, size: CGSize, rate: Int32, greenScreen: GreenScreenLook? = nil) -> [InsetRenderWindow] {
    let whole = CGRect(origin: .zero, size: size)
    let layout = tall.shortsLayout
    let display = tallDisplaySize(input)
    func window(_ range: CMTimeRange, _ placement: (scale: CGFloat, center: CGPoint), _ area: CGRect, pivot: CGPoint, inCard: Bool = false) -> InsetRenderWindow {
        var window = InsetRenderWindow(range: range, transform: tallTransform(input, scale: placement.scale, center: placement.center), crop: nil,
                                       opacity: CGFloat(clip.opacity), fadeRange: placed, fadeInS: Double(clip.videoFadeInFrames ?? 0)/Double(rate),
                                       fadeOutS: Double(clip.videoFadeOutFrames ?? 0)/Double(rate), motion: clip.motion, keyframes: clip.keyframePlan,
                                       clipId: clip.id)
        window.area = area
        window.pivot = pivot
        window.card = inCard
        window.greenScreen = greenScreen
        return window
    }
    if tall.panelClips.contains(clip.id) {
        return [window(placed, tallScreencastPlacement(display: display, size: size, layout: layout),
                       tallRect(layout.screencastArea, size), pivot: tallPoint(layout.screencastPivot, size))]
    }
    guard isTalkingHead(clip), let headArea = layout.stackedHeadArea else { return [] }
    let area = tallRect(headArea, size)
    let face = tall.faces[clip.assetId].map { CGPoint(x: $0.x, y: $0.y) } ?? CGPoint(x: 0.5, y: 0.5)
    let start = clip.startFrame, end = clip.startFrame + clip.durationFrames
    let edges = [start] + Set(tall.stacked.flatMap { $0 }.filter { $0 > start && $0 < end }).sorted() + [end]
    return zip(edges, edges.dropFirst()).map { lo, hi in
        let range = CMTimeRange(start: CMTime(value: Int64(lo), timescale: rate), duration: CMTime(value: Int64(hi - lo), timescale: rate))
        if tall.isStacked(at: lo) {
            let inCard = headArea == tallCard
            let placement = inCard ? tallCardPlacement(display: display, face: face, area: area)
                : tallTalkingHeadPlacement(display: display, faceX: face.x, area: area)
            return window(range, placement, area, pivot: CGPoint(x: area.midX, y: area.midY), inCard: inCard)
        }
        return window(range, tallFacePlacement(display: display, face: face, size: size), whole, pivot: tallPoint(tallFaceRest, size))
    }
}

func buildTrackComposition(_ timeline: Timeline, layout: TrackLayout, soloed: Set<String> = [], cache: PreviewAssetCache = .shared, live: LivePictureGate? = nil, allowMissingAudio: Bool = false, skipLostFiles: Bool = false) throws -> BuiltPreview {
    var greenScreen = GreenScreenPreparation(timeline.greenScreen)
    let louder = timeline.louder ?? layout.louderTracks
    let composition = AVMutableComposition()
    let rate = Int32(timeline.timebase)
    let size = CGSize(width: timeline.sequenceFormat.width, height: timeline.sequenceFormat.height)
    let end = CMTime(value: Int64((timeline.totalSeconds * Double(rate)).rounded()), timescale: rate)
    var layers: [TrackRenderLayer] = []
    var insetLayers: [TrackRenderLayer] = []
    var cardLayers: [TrackRenderLayer] = []
    var audioTrackIDs: [String: CMPersistentTrackID] = [:]
    var sources: [ObjectIdentifier: AVURLAsset] = [:]
    for track in layout.tracks where track.kind == "audio" || track.visible {
        let clips = layout.clips.filter { $0.trackId == track.id }.sorted { $0.startFrame < $1.startFrame }
        guard !clips.isEmpty else { continue }
        let mediaType: AVMediaType = track.kind == "video" ? .video : .audio
        guard let destination = composition.addMutableTrack(withMediaType: mediaType, preferredTrackID: kCMPersistentTrackID_Invalid) else {
            throw AppError("Could not create \(track.name)")
        }
        var windows: [InsetRenderWindow] = []
        var insetWindows: [InsetRenderWindow] = []
        var cardWindows: [InsetRenderWindow] = []
        for clip in clips {
            guard let info = timeline.assets[clip.assetId] else { throw AppError("Clip source is missing") }
            guard clip.visible && !clip.suppressed, !skipLostFiles || info.problem == nil else { continue }
            let start = CMTime(value: Int64(clip.startFrame), timescale: rate)
            let duration = CMTime(value: Int64(clip.durationFrames), timescale: rate)
            let placed = CMTimeRange(start: start, duration: duration)
            let path: String
            if track.kind == "audio" {
                let origin = cache.asset(info.path)
                sources[ObjectIdentifier(origin)] = origin
                guard let prepared = timeline.audioPaths?[clip.assetId]?[clip.audioKey(louder: louder.contains(track.id))] else {
                    if allowMissingAudio { continue }
                    throw AppError("Audio is not prepared for \(info.filename)")
                }
                path = prepared
            } else { path = info.path }
            let asset = cache.asset(path)
            sources[ObjectIdentifier(asset)] = asset
            guard let input = (asset as SyncTrackAccess).tracks(withMediaType: mediaType).first else {
                throw AppError("\(info.filename) has no readable \(track.kind) stream")
            }
            let sourceStart = track.kind == "video" ? sourceTime(clip.sourceIn.cm, in: asset) : clip.sourceIn.cm
            let range = CMTimeRange(start: sourceStart, duration: clip.sourceOut.cm - clip.sourceIn.cm)
            try destination.insertTimeRange(range, of: input, at: start)
            destination.scaleTimeRange(CMTimeRange(start: start, duration: range.duration), toDuration: duration)
            let look = track.kind == "video" && isTake(clip) && timeline.greenScreen != nil
                ? greenScreen.look(for: input.naturalSize) : nil
            if track.kind == "video", let tall = timeline.tall {
                let parts = tallWindows(clip, tall: tall, input: input, placed: placed, size: size, rate: rate, greenScreen: look)
                windows += parts.filter { !$0.card }
                cardWindows += parts.filter(\.card)
            } else if track.kind == "video" {
                windows.append(InsetRenderWindow(range: placed, transform: conformTransform(input, into: size), crop: nil,
                                                 opacity: CGFloat(clip.opacity), effects: clip.effectPlan,
                                                 fadeRange: placed, fadeInS: Double(clip.videoFadeInFrames ?? 0)/Double(rate),
                                                 fadeOutS: Double(clip.videoFadeOutFrames ?? 0)/Double(rate), motion: clip.motion, keyframes: clip.keyframePlan,
                                                 clipId: clip.id, greenScreen: look))
                if isTalkingHead(clip), let crop = timeline.insetCrops[clip.assetId] {
                    let visibleTracks = Set(layout.tracks.filter { $0.kind == "video" && $0.visible }.map(\.id))
                    let graphics = layout.clips.filter { $0.kind == "video" && $0.policy == "motion_graphics" && $0.visible && visibleTracks.contains($0.trackId) }
                    let boundaries = Set(([clip.startFrame, clip.startFrame+clip.durationFrames]
                        + timeline.insets.flatMap { [$0.startFrame, $0.endFrame] }
                        + graphics.flatMap { [$0.startFrame, $0.startFrame+$0.durationFrames] }).filter { $0 >= clip.startFrame && $0 <= clip.startFrame+clip.durationFrames }).sorted()
                    for (lo, hi) in zip(boundaries, boundaries.dropFirst()) {
                        if timeline.insets.contains(where: { $0.startFrame <= lo && lo < $0.endFrame }) && !graphics.contains(where: { $0.startFrame <= lo && lo < $0.startFrame+$0.durationFrames }) {
                            insetWindows.append(InsetRenderWindow(range: CMTimeRange(start: CMTime(value: Int64(lo), timescale: rate), duration: CMTime(value: Int64(hi-lo), timescale: rate)),
                                transform: input.preferredTransform, crop: crop, opacity: CGFloat(clip.opacity),
                                fadeRange: placed, fadeInS: Double(clip.videoFadeInFrames ?? 0)/Double(rate),
                                fadeOutS: Double(clip.videoFadeOutFrames ?? 0)/Double(rate),
                                keyframes: KeyframePlan(opacity: clip.keyframePlan?.opacity), greenScreen: look))
                        }
                    }
                }
            }
        }
        if track.kind == "video" { layers.append(TrackRenderLayer(trackID: destination.trackID, windows: windows)) }
        else { audioTrackIDs[track.id] = destination.trackID }
        if !insetWindows.isEmpty { insetLayers.append(TrackRenderLayer(trackID: destination.trackID, windows: insetWindows)) }
        if !cardWindows.isEmpty { cardLayers.append(TrackRenderLayer(trackID: destination.trackID, windows: cardWindows)) }
    }
    if composition.duration < end { composition.insertEmptyTimeRange(CMTimeRange(start: composition.duration, duration: end - composition.duration)) }
    let video = AVMutableVideoComposition()
    video.colorPrimaries = AVVideoColorPrimaries_ITU_R_709_2
    video.colorTransferFunction = kCVImageBufferTransferFunction_sRGB as String
    video.colorYCbCrMatrix = AVVideoYCbCrMatrix_ITU_R_709_2
    video.renderSize = size
    video.frameDuration = CMTime(value: 1, timescale: rate)
    video.customVideoCompositorClass = hasHDR(composition) ? HDRInsetVideoCompositor.self : InsetVideoCompositor.self
    let cardWidth = max(2, (size.width*260/1920).rounded())
    var configuration = InsetVideoConfiguration(v1TrackID: layers.first?.trackID ?? kCMPersistentTrackID_Invalid,
        overlayTrackID: nil, v1Windows: [], overlayWindows: [], insetWindows: [], renderSize: size,
        cardSize: CGSize(width: cardWidth, height: (cardWidth*4/3).rounded(.down)), layers: layers+cardLayers+insetLayers)
    configuration.live = live
    configuration.backdrop = timeline.tall.flatMap { tallBackdrop($0.backdrop, size: size) }
    let captionStyle = AppSettings.shortsCaptionStyle()
    configuration.captions = captionTrack(timeline, style: captionStyle)
    video.instructions = [InsetVideoInstruction(configuration: configuration, range: CMTimeRange(start: .zero, duration: end))]
    return BuiltPreview(comp: composition, video: video,
                        audio: buildTrackAudioMix(layout, timebase: timeline.timebase, trackIDs: audioTrackIDs, louder: louder, soloed: soloed),
                        sources: Array(sources.values), captionStyle: captionStyle, greenScreen: timeline.greenScreen)
}
