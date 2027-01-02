// The engine's JSON-RPC wire model (matches server.serialize_timeline /
// script.get) plus the AVFoundation no-render preview built from it. Rational
// {num,den} cut times map to CMTime with zero error (D12) — proven in the 4a
// spike; this is the production reuse of that path.

import AVFoundation
import CoreGraphics

struct Rational: Codable, Equatable {
    let num: Int
    let den: Int
    var cm: CMTime { den == 0 ? .zero : CMTime(value: Int64(num), timescale: Int32(den)) }
    var seconds: Double { den == 0 ? 0 : Double(num) / Double(den) }
}

struct Alternate: Decodable, Equatable {
    let assetId: String
    let spokenLo: Int
    let spokenHi: Int
    let score: Double
}

// waveform.get: a take's audio envelope for the timeline lane — `rate` peaks/sec
// (20), each 0..1 normalized to the file's global peak, plus VAD speech regions
// [[start_s, end_s], …] for the "voice here" tint.
struct Waveform: Decodable {
    let rate: Int
    let peaks: [Double]
    let regions: [[Double]]
}

struct Segment: Decodable, Identifiable, Equatable {
    let segId: String
    let spanId: Int?                // nil for External Clips — identity is segId
    let kind: String                // "speech" | "external"
    let assetId: String
    let sourceIn: Rational
    let sourceOut: Rational
    let timelineStart: Rational
    let duration: Rational
    let confidence: Double
    let markers: [String]
    let reasons: [String]
    let boundarySource: String
    var audioFadeInFrames: Int? = nil
    var audioFadeOutFrames: Int? = nil
    let alternates: [Alternate]
    var id: String { segId }        // stable per-clip id (survives split/merge, D10)
    var isExternal: Bool { kind == "external" }
}

struct OpFill: Decodable {
    var sectionIds: [String]? = nil
    var results: [BrollSectionResult]? = nil
    var failed: [BrollSectionFailure]? = nil
}

struct OpRecord: Decodable, Identifiable {
    let id: Int
    let kind: String
    let status: String
    let note: String
    var runId: String? = nil
    var sectionIds: [String]? = nil
    var results: [BrollSectionResult]? = nil
    var failed: [BrollSectionFailure]? = nil
    var elapsedS: Double? = nil
    var fill: OpFill? = nil
    var keepRunId: String? = nil
    var report: MoveReport? = nil
}

struct EditResult: Decodable {
    let revision: Int
    let canUndo: Bool
    let canRedo: Bool
    let timeline: Timeline
    let ai: AIResult?
    let cues: [TranscriptCue]?
    let words: [OutputWord]?
    let log: [OpRecord]
    var media: [MediaEntry] = []
    var mediaOrder: Int? = nil
    var sections: [ScriptSection] = []
    var broll: CoverageReply? = nil
    var estimatedRanges: [String: [SpokenRange]] = [:]
    var planFiles: BriefReply? = nil
    var planFilesWarning: String? = nil
    var sectionScriptName: String? = nil
    var capabilities: [String: String] = [:]
    let segId: String?              // insert only: the minted External Clip seg_id
    var createdClipIds: [String] = []
    var sequence: String? = nil
    var camera: CameraReply? = nil

    enum CodingKeys: String, CodingKey {
        case revision, canUndo, canRedo, timeline, ai, cues, words, log, segId, media, mediaOrder, sections, broll, sectionScriptName,
             capabilities, createdClipIds, estimatedRanges, planFiles, planFilesWarning, sequence, camera
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        revision = try c.decode(Int.self, forKey: .revision)
        canUndo = try c.decode(Bool.self, forKey: .canUndo)
        canRedo = try c.decode(Bool.self, forKey: .canRedo)
        timeline = try c.decode(Timeline.self, forKey: .timeline)
        ai = try c.decodeIfPresent(AIResult.self, forKey: .ai)
        cues = try c.decodeIfPresent([TranscriptCue].self, forKey: .cues)
        words = try c.decodeIfPresent([OutputWord].self, forKey: .words)
        log = try c.decode([OpRecord].self, forKey: .log)
        segId = try c.decodeIfPresent(String.self, forKey: .segId)
        createdClipIds = try c.decodeIfPresent([String].self, forKey: .createdClipIds) ?? []
        media = try c.decodeIfPresent([MediaEntry].self, forKey: .media) ?? []
        mediaOrder = try c.decodeIfPresent(Int.self, forKey: .mediaOrder)
        sections = try c.decodeIfPresent([ScriptSection].self, forKey: .sections) ?? []
        broll = try c.decodeIfPresent(CoverageReply.self, forKey: .broll)
        estimatedRanges = try c.decodeIfPresent([String: [SpokenRange]].self, forKey: .estimatedRanges) ?? [:]
        planFiles = try c.decodeIfPresent(BriefReply.self, forKey: .planFiles)
        planFilesWarning = try c.decodeIfPresent(String.self, forKey: .planFilesWarning)
        sectionScriptName = try c.decodeIfPresent(String.self, forKey: .sectionScriptName)
        capabilities = try c.decodeIfPresent([String: String?].self, forKey: .capabilities)?.compactMapValues { $0 } ?? [:]
        sequence = try c.decodeIfPresent(String.self, forKey: .sequence)
        camera = try c.decodeIfPresent(CameraReply.self, forKey: .camera)
    }
}

struct EditLog: Decodable {
    let log: [OpRecord]
    let revision: Int
    let canUndo: Bool
    let canRedo: Bool
}

struct AssetInfo: Decodable, Equatable {
    let id: String
    let path: String
    let filename: String
    let width: Int
    let height: Int
    let fps: Rational
    let isVfr: Bool
    let hasAudio: Bool
    var durationS: Double?
    var rotation: Int?
    var problem: String?
}

// Canonical render/preview geometry — the app never infers it from whichever
// assets are in use (an External-Clip-only timeline still previews right).
struct SequenceFormat: Codable, Equatable {
    let width: Int
    let height: Int
    let fps: Int
}

struct InsetCrop: Codable, Equatable {
    let x: Double
    let y: Double
    let width: Double
    let height: Double
}

struct InsetAppearance: Codable, Identifiable, Equatable {
    let id: String
    let startFrame: Int
    let endFrame: Int
}

struct Timeline: Decodable, Equatable {
    let timebase: Int
    let segments: [Segment]
    let assets: [String: AssetInfo]
    let sequenceFormat: SequenceFormat
    var audioPaths: [String: [String: String]]? = nil
    // sentences read inside another clip's window (drag-absorbed): span_id -> seg_id
    var absorbedSpans: [String: String]? = nil

    var trackLayout: TrackLayout? = nil
    var overlays: [OverlayClip] = []
    var insets: [InsetAppearance] = []
    var insetCrops: [String: InsetCrop] = [:]
    var insetWarnings: [String] = []
    var includeTalkingHead = true
    var sequence: String? = nil
    var exportRefusals: [String: String] = [:]
    var lostFiles: String? = nil
    var graphicsBehind = false
    var tall: TallFacts? = nil
    var captions: CaptionsWire? = nil
    var greenScreen: GreenScreenConfiguration? = nil

    var totalSeconds: Double {
        max(Double(trackLayout?.clips.map { $0.startFrame + $0.durationFrames }.max() ?? 0) / Double(max(timebase, 1)), segments.map { $0.timelineStart.seconds + $0.duration.seconds }.max() ?? 0,
            overlays.map { $0.endSeconds }.max() ?? 0,
            insets.map { Double($0.endFrame) / Double(max(timebase, 1)) }.max() ?? 0)
    }

    enum CodingKeys: String, CodingKey {
        case timebase, segments, assets, sequenceFormat, audioPaths, absorbedSpans, overlays,
             insets, insetCrops, insetWarnings, includeTalkingHead, trackLayout, exportRefusals, lostFiles, graphicsBehind, sequence, tall, captions
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        timebase = try c.decode(Int.self, forKey: .timebase)
        segments = try c.decode([Segment].self, forKey: .segments)
        assets = try c.decode([String: AssetInfo].self, forKey: .assets)
        sequenceFormat = try c.decode(SequenceFormat.self, forKey: .sequenceFormat)
        audioPaths = try c.decodeIfPresent([String: [String: String]].self, forKey: .audioPaths)
        absorbedSpans = try c.decodeIfPresent([String: String].self, forKey: .absorbedSpans)
        trackLayout = try c.decodeIfPresent(TrackLayout.self, forKey: .trackLayout)
        overlays = try c.decodeIfPresent([OverlayClip].self, forKey: .overlays) ?? []
        insets = try c.decodeIfPresent([InsetAppearance].self, forKey: .insets) ?? []
        insetCrops = try c.decodeIfPresent([String: InsetCrop].self, forKey: .insetCrops) ?? [:]
        insetWarnings = try c.decodeIfPresent([String].self, forKey: .insetWarnings) ?? []
        includeTalkingHead = try c.decodeIfPresent(Bool.self, forKey: .includeTalkingHead) ?? true
        exportRefusals = try c.decodeIfPresent([String: String].self, forKey: .exportRefusals) ?? [:]
        lostFiles = try c.decodeIfPresent(String.self, forKey: .lostFiles)
        graphicsBehind = try c.decodeIfPresent(Bool.self, forKey: .graphicsBehind) ?? false
        sequence = try c.decodeIfPresent(String.self, forKey: .sequence)
        tall = try c.decodeIfPresent(TallFacts.self, forKey: .tall)
        captions = try c.decodeIfPresent(CaptionsWire.self, forKey: .captions)
    }

    init(timebase: Int, segments: [Segment], assets: [String: AssetInfo], sequenceFormat: SequenceFormat,
         audioPaths: [String: [String: String]]? = nil, absorbedSpans: [String: String]? = nil,
         overlays: [OverlayClip] = [], insets: [InsetAppearance] = [],
         insetCrops: [String: InsetCrop] = [:], insetWarnings: [String] = []) {
        self.timebase = timebase; self.segments = segments; self.assets = assets
        self.sequenceFormat = sequenceFormat; self.audioPaths = audioPaths
        self.absorbedSpans = absorbedSpans; self.overlays = overlays
        self.insets = insets; self.insetCrops = insetCrops; self.insetWarnings = insetWarnings
    }
}

struct TallFace: Codable, Equatable {
    var x: Double
    var y: Double
    var found: Bool
}

struct TallFacts: Codable, Equatable {
    var stacked: [[Int]]
    var panelClips: [String]
    var faces: [String: TallFace]
    var headTrack: String
    var backdrop: String? = nil
    var layout: ShortsLayout? = nil

    var shortsLayout: ShortsLayout { layout ?? .faceCard }

    func isStacked(at frame: Int) -> Bool {
        stacked.contains { $0[0] <= frame && frame < $0[1] }
    }
}

struct PreviewAudio: Decodable { let paths: [String: [String: String]] }

extension EngineClient {
    func prepareAudio(_ timeline: Timeline) async throws -> Timeline {
        let requests: [[String: Any]]
        if let layout = timeline.trackLayout {
            let tracks = Dictionary(uniqueKeysWithValues: layout.tracks.map { ($0.id, $0) })
            requests = layout.enabledAudioClips.map {
                ["id": $0.assetId, "kind": $0.audioPolicy, "gain_db": tracks[$0.trackId]?.preparedGainDb ?? 0]
            }
        } else {
            requests = Set(timeline.segments.map { [$0.assetId, $0.kind] }).map { ["id": $0[0], "kind": $0[1]] }
        }
        let result = try await call("audio.prepare", ["assets": requests], as: PreviewAudio.self)
        var prepared = timeline
        prepared.audioPaths = result.paths
        return prepared
    }
}

struct OutputWord: Decodable, Equatable {
    let startMs: Int
    let endMs: Int
    let text: String
    let spanId: Int?
    let scriptIdx: Int
    let charLo: Int
    let charHi: Int
    let segId: String
    var precise: Bool? = nil
}

struct WordsResult: Decodable { let words: [OutputWord] }

struct ScriptSpan: Decodable, Identifiable {
    let spanId: Int
    let sectionIdx: Int
    let text: String
    let endPunct: String
    let paraEnd: Bool
    let isNumeral: Bool
    var id: Int { spanId }
}

struct AlignSummary: Decodable {
    let takes: Int
    let sentences: Int
    let segments: Int
    let spansCovered: Int
    let spansUncovered: Int
    let flaggedSegments: Int
    let seconds: Double
    var warnings: [String]? = nil
}

// project.open result — carries any corrupt-file quarantine warnings (Phase 7, D10).
struct OpenResult: Decodable { let warnings: [String]; let vocabulary: Int?; let sourceGeneration: String? }

// initialize result — the engine reports readiness for the SELECTED transcription
// engine, whether the Whisper model is cached and whether ffmpeg/ffprobe resolve
// on PATH, so the app can preflight before align.
// Named InitInfo to avoid colliding with Drive.swift's private InitResult.
//
// `model` is null when the selected engine needs no Whisper model.
struct InitInfo: Decodable {
    struct ModelStatus: Decodable {
        let repo: String
        let present: Bool
        let path: String?
        let sizeBytes: Int
        let error: String?
    }

    /// Readiness of the engine the client selected. `missing` is a stable enum
    /// ([] / ["model"] / ["apiKey"]) and is the ONLY thing to branch on — never
    /// parse `message`, which is prose.
    struct EngineStatus: Decodable {
        let selected: String
        let available: [String]
        let ready: Bool
        let missing: [String]
        let message: String
        let requiresModel: Bool
        let requiresApiKey: Bool
        let model: ModelStatus?

        var needsModelDownload: Bool { missing.contains("model") }
        var needsApiKey: Bool { missing.contains("apiKey") }
    }

    struct Tools: Decodable {
        let ffmpeg: String?
        let ffprobe: String?
        let brew: String?
        var missing: [String] { [ffmpeg == nil ? "ffmpeg" : nil, ffprobe == nil ? "ffprobe" : nil].compactMap { $0 } }
    }

    let engine: EngineStatus
    let model: ModelStatus?
    /// Presence booleans only, never the value.
    let apiKeys: [String: Bool]?
    let tools: Tools
}

/// The key travels here only — never argv, the child environment, a log or a
/// file. Omitted in the first handshake; an empty string clears an earlier one.
func initializeParams(engine: TranscriptionEngine, apiKey: String?) -> [String: Any] {
    var params: [String: Any] = ["engine": engine.identifier, "features": ["graphics_jobs", "render_graphics", "generate_graphics"]]
    if let apiKey { params["apiKeys"] = ["elevenlabs": apiKey] }
    return params
}

// Review queue (Phase 7): one keyed, seekable item per thing that wants human
// eyes. `atS` is a timeline seek time (nil = can't seek, e.g. an uncovered span).
struct ReviewItem: Decodable, Identifiable {
    let key: String
    let kind: String
    let spanId: Int?
    let atS: Double?
    let text: String
    let detail: String
    let reviewed: Bool
    var assetId: String? = nil
    var sourceS: Double? = nil
    var canPutBack: Bool? = nil
    var id: String { key }
}

struct ReviewData: Decodable {
    let items: [ReviewItem]
    let counts: [String: Int]           // per-kind unreviewed + "total"
    var cutNumbers: String?
}

// Lexicon editor (Phase 7): term -> spoken variants.
struct LexiconResult: Decodable {
    let hash: String?
    let lexicon: [String: [String]]
    let vocabulary: [String]
    let transcription: LexiconTranscription?
    let transcriptionError: String?
}
struct LexiconSaveResult: Decodable { let terms: Int; let reprocessRequired: Bool }

// The synchronous track accessors are deliberate: the 4a spike proved they work
// over this exact HEVC footage — headless AND windowed, from a bundle-less
// executable — while async loadTracks(_:) needs a live run loop and throws
// -12780 in the headless --drive harness. Calling them through these protocol
// witnesses keeps the identical runtime path but avoids the deprecation
// warnings, since the protocol requirements themselves aren't deprecated.
protocol SyncTrackAccess {
    func tracks(withMediaType mediaType: AVMediaType) -> [AVAssetTrack]
    func tracks(withMediaCharacteristic mediaCharacteristic: AVMediaCharacteristic) -> [AVAssetTrack]
    var duration: CMTime { get }
}
extension AVAsset: SyncTrackAccess {}

private protocol SyncSegmentAccess {
    var segments: [AVAssetTrackSegment] { get }
    var isDecodable: Bool { get }
    var formatDescriptions: [Any] { get }
}
extension AVAssetTrack: SyncSegmentAccess {}
extension AVAssetTrack {
    var shownRanges: [CMTimeRange] { (self as SyncSegmentAccess).segments.filter { !$0.isEmpty }.map(\.timeMapping.target) }
}

func hasPicture(_ asset: AVAsset) -> Bool {
    guard let track = (asset as SyncTrackAccess).tracks(withMediaType: .video).first,
          (track as SyncSegmentAccess).isDecodable else { return false }
    let formats = (track as SyncSegmentAccess).formatDescriptions as! [CMFormatDescription]
    guard formats.contains(where: { $0.mediaSubType.rawValue == kCMVideoCodecType_AV1 }) else { return true }
    // macOS calls every AV1 file decodable, then fails on most of them.
    let pictures = AVAssetImageGenerator(asset: asset)
    pictures.requestedTimeToleranceBefore = .zero
    pictures.requestedTimeToleranceAfter = .zero
    return (try? pictures.copyCGImage(at: CMTimeMultiplyByRatio((asset as SyncTrackAccess).duration, multiplier: 1, divisor: 2), actualTime: nil)) != nil
}

func pictureTime(_ seconds: Double) -> CMTime {
    // 120000 holds every frame start from 23.976 to 60 fps exactly.
    CMTime(seconds: seconds, preferredTimescale: 1_000_000_000).convertScale(120_000, method: .roundHalfAwayFromZero)
}

func sourceTime(_ time: CMTime, in asset: AVAsset) -> CMTime {
    let starts = [AVMediaType.video, .audio]
        .flatMap { (asset as SyncTrackAccess).tracks(withMediaType: $0) }
        .flatMap { ($0 as SyncSegmentAccess).segments }
        .filter { !$0.isEmpty && $0.timeMapping.target.start.isNumeric }
        .map { $0.timeMapping.target.start }
    return time + (starts.min() ?? .zero)
}

func tallDisplaySize(_ track: AVAssetTrack) -> CGSize {
    let bounds = CGRect(origin: .zero, size: (track as SyncTransformAccess).naturalSize)
        .applying((track as SyncTransformAccess).preferredTransform)
    return bounds.size
}

func tallTransform(_ track: AVAssetTrack, scale: CGFloat, center: CGPoint) -> CGAffineTransform {
    let t = (track as SyncTransformAccess).preferredTransform
    let bounds = CGRect(origin: .zero, size: (track as SyncTransformAccess).naturalSize).applying(t)
    return t
        .concatenating(CGAffineTransform(translationX: -bounds.minX, y: -bounds.minY))
        .concatenating(CGAffineTransform(scaleX: scale, y: scale))
        .concatenating(CGAffineTransform(translationX: center.x - bounds.width * scale / 2,
                                         y: center.y - bounds.height * scale / 2))
}

private protocol SyncTransformAccess {
    var preferredTransform: CGAffineTransform { get }
    var naturalSize: CGSize { get }
}
extension AVAssetTrack: SyncTransformAccess {}

// Rotate (preferred transform), scale to fit, and center a source track inside
// the canonical sequence frame — letterbox/pillarbox, never crop or stretch.
func conformTransform(_ track: AVAssetTrack, into size: CGSize) -> CGAffineTransform {
    let t = (track as SyncTransformAccess).preferredTransform
    let natural = (track as SyncTransformAccess).naturalSize
    // a rotation can land the transformed frame at negative coords; re-origin first
    let bounds = CGRect(origin: .zero, size: natural).applying(t)
    guard bounds.width > 0, bounds.height > 0 else { return t }
    let scale = min(size.width / bounds.width, size.height / bounds.height)
    return t
        .concatenating(CGAffineTransform(translationX: -bounds.minX, y: -bounds.minY))
        .concatenating(CGAffineTransform(scaleX: scale, y: scale))
        .concatenating(CGAffineTransform(translationX: (size.width - bounds.width * scale) / 2,
                                         y: (size.height - bounds.height * scale) / 2))
}

struct VideoPiece {
    let range: CMTimeRange
    let track: AVMutableCompositionTrack
    let transform: CGAffineTransform
    let overlay: Bool
    var opacity: Float = 1
    var effects: EffectPlan? = nil
    var graphics = false
    var greenScreen: GreenScreenLook? = nil
    var translucent: Bool { opacity < 1 || graphics }
}

func videoInstructions(_ pieces: [VideoPiece], end: CMTime) -> [AVMutableVideoCompositionInstruction] {
    let boundaries = ([CMTime.zero, end] + pieces.flatMap { [$0.range.start, $0.range.end] })
        .sorted { $0 < $1 }.reduce(into: [CMTime]()) { result, time in
            if result.last != time { result.append(time) }
        }
    let byStart = pieces.indices.sorted { pieces[$0].range.start < pieces[$1].range.start }
    var next = 0
    var live: [Int] = []
    var instructions: [AVMutableVideoCompositionInstruction] = []
    for (start, finish) in zip(boundaries, boundaries.dropFirst()) where finish > start {
        let instruction = AVMutableVideoCompositionInstruction()
        instruction.timeRange = CMTimeRange(start: start, duration: finish - start)
        instruction.backgroundColor = CGColor(gray: 0, alpha: 1)
        while next < byStart.count, pieces[byStart[next]].range.start <= start {
            live.append(byStart[next])
            next += 1
        }
        live.removeAll { pieces[$0].range.end <= start }
        let active = live.sorted().map { pieces[$0] }.sorted { $0.overlay && !$1.overlay }
        instruction.layerInstructions = active.prefix(active.first?.translucent == true ? 2 : 1).map { piece in
            let layer = AVMutableVideoCompositionLayerInstruction(assetTrack: piece.track)
            layer.setTransform(piece.transform, at: start)
            layer.setOpacity(piece.opacity, at: start)
            return layer
        }
        instructions.append(instruction)
    }
    return instructions
}

struct BuiltPreview: @unchecked Sendable {
    let comp: AVMutableComposition
    let video: AVMutableVideoComposition
    let audio: AVMutableAudioMix
    let sources: [AVURLAsset]
    var captionStyle: ShortsCaptionStyle?
    var greenScreen: GreenScreenConfiguration?
    var unplayable: Set<String> = []
}

func buildPreviewOffMain(_ tl: Timeline, soloed: Set<String> = [], live: LivePictureGate? = nil, allowMissingAudio: Bool = false) async throws -> BuiltPreview {
    try await Task.detached(priority: .userInitiated) {
        if let layout = tl.trackLayout { return try buildTrackComposition(tl, layout: layout, soloed: soloed, live: live, allowMissingAudio: allowMissingAudio, skipLostFiles: true) }
        let (comp, video, audio) = try buildComposition(tl, soloed: soloed, allowMissingAudio: allowMissingAudio)
        return BuiltPreview(comp: comp, video: video, audio: audio, sources: [], greenScreen: tl.greenScreen)
    }.value
}

// Build the no-render preview: one AVMutableComposition over the segment list,
// each source range placed head-to-tail, plus the video composition that
// conforms every segment into the canonical sequence frame. Callers MUST assign
// the video composition to the player item or the instructions are discarded.
// ponytail: reuse the proven sync path, not the theoretically-nicer async one.
func buildComposition(_ tl: Timeline, soloed: Set<String> = [], allowMissingAudio: Bool = false) throws -> (comp: AVMutableComposition,
                                                 video: AVMutableVideoComposition, audio: AVMutableAudioMix) {
    if let layout = tl.trackLayout {
        let built = try buildTrackComposition(tl, layout: layout, soloed: soloed, allowMissingAudio: allowMissingAudio)
        return (built.comp, built.video, built.audio)
    }
    var greenScreen = GreenScreenPreparation(tl.greenScreen)
    let comp = AVMutableComposition()
    guard let vTrack = comp.addMutableTrack(withMediaType: .video, preferredTrackID: kCMPersistentTrackID_Invalid),
          let aTrack = comp.addMutableTrack(withMediaType: .audio, preferredTrackID: kCMPersistentTrackID_Invalid)
    else { throw AppError("could not add composition tracks") }

    func asset(_ id: String) throws -> AVURLAsset {
        guard let info = tl.assets[id] else { throw AppError("timeline references unknown asset \(id)") }
        return PreviewAssetCache.shared.asset(info.path)
    }

    let renderSize = CGSize(width: tl.sequenceFormat.width, height: tl.sequenceFormat.height)
    var pieces: [VideoPiece] = []
    var insetWindows: [InsetRenderWindow] = []
    var cursor = CMTime.zero
    let audioParameters = AVMutableAudioMixInputParameters(track: aTrack)
    for seg in tl.segments {
        let src = try asset(seg.assetId)
        let range = CMTimeRange(start: seg.sourceIn.cm, duration: seg.duration.cm)
        guard let sv = (src as SyncTrackAccess).tracks(withMediaType: .video).first else {
            throw AppError("asset \(seg.assetId): no video track")
        }
        let videoRange = CMTimeRange(start: sourceTime(range.start, in: src), duration: range.duration)
        try vTrack.insertTimeRange(videoRange, of: sv, at: cursor)
        let placed = CMTimeRange(start: cursor, duration: seg.duration.cm)
        let path = tl.audioPaths?[seg.assetId]?[seg.kind]
        if tl.assets[seg.assetId]?.hasAudio != false, path == nil, !allowMissingAudio {
            throw AppError("Preview audio is not prepared for \(seg.assetId)")
        }
        if tl.assets[seg.assetId]?.hasAudio != false, let path {
            let audioSource = PreviewAssetCache.shared.asset(path)
            guard let sa = (audioSource as SyncTrackAccess).tracks(withMediaType: .audio).first else {
                throw AppError("Preview audio is unreadable for \(seg.assetId)")
            }
            try aTrack.insertTimeRange(range, of: sa, at: cursor)
        } else {
            // silent external: an explicit empty range keeps downstream audio aligned
            aTrack.insertEmptyTimeRange(placed)
        }
        let fadeIn = CMTime(value: Int64(seg.audioFadeInFrames ?? 0), timescale: Int32(tl.timebase))
        let fadeOut = CMTime(value: Int64(seg.audioFadeOutFrames ?? 0), timescale: Int32(tl.timebase))
        audioParameters.setVolume(1, at: cursor)
        if fadeIn > .zero {
            audioParameters.setVolumeRamp(fromStartVolume: 0, toEndVolume: 1,
                                          timeRange: CMTimeRange(start: cursor, duration: fadeIn))
        }
        if fadeOut > .zero {
            audioParameters.setVolumeRamp(fromStartVolume: 1, toEndVolume: 0,
                                          timeRange: CMTimeRange(start: placed.end - fadeOut, duration: fadeOut))
        }
        let look = seg.kind != "external" && tl.greenScreen != nil ? greenScreen.look(for: sv.naturalSize) : nil
        pieces.append(VideoPiece(range: placed, track: vTrack,
                                 transform: conformTransform(sv, into: renderSize), overlay: false, greenScreen: look))
        if seg.kind != "external", let crop = tl.insetCrops[seg.assetId] {
            let transform = (sv as SyncTransformAccess).preferredTransform
            for appearance in tl.insets {
                let lo = max(placed.start, CMTime(value: Int64(appearance.startFrame), timescale: Int32(tl.timebase)))
                let hi = min(placed.end, CMTime(value: Int64(appearance.endFrame), timescale: Int32(tl.timebase)))
                if hi > lo {
                    insetWindows.append(InsetRenderWindow(range: CMTimeRange(start: lo, duration: hi - lo),
                                                          transform: transform, crop: crop, greenScreen: look))
                }
            }
        }
        cursor = cursor + seg.duration.cm
    }

    let shownOverlays = tl.overlays.filter { $0.visible }
    for kind in ["screencast", "motion_graphics"] where shownOverlays.contains(where: { $0.kind == kind }) {
        guard let overlayTrack = comp.addMutableTrack(withMediaType: .video,
                                                       preferredTrackID: kCMPersistentTrackID_Invalid),
              let graphicsAudio = comp.addMutableTrack(withMediaType: .audio,
                                                       preferredTrackID: kCMPersistentTrackID_Invalid)
        else { throw AppError("could not add overlay tracks") }
        for clip in shownOverlays.filter({ $0.kind == kind }).sorted(by: { $0.timelineStart.seconds < $1.timelineStart.seconds }) {
            let source = try asset(clip.assetId)
            guard let sourceTrack = (source as SyncTrackAccess).tracks(withMediaType: .video).first else {
                throw AppError("asset \(clip.assetId): no video track")
            }
            let sourceRange = CMTimeRange(start: sourceTime(clip.sourceIn.cm, in: source),
                                          duration: clip.sourceOut.cm - clip.sourceIn.cm)
            guard sourceRange.duration > .zero, clip.duration.cm > .zero,
                  clip.speed.isFinite, clip.speed > 0 else { throw AppError("invalid overlay range") }
            try overlayTrack.insertTimeRange(sourceRange, of: sourceTrack, at: clip.timelineStart.cm)
            overlayTrack.scaleTimeRange(CMTimeRange(start: clip.timelineStart.cm, duration: sourceRange.duration),
                                        toDuration: clip.duration.cm)
            pieces.append(VideoPiece(range: CMTimeRange(start: clip.timelineStart.cm, duration: clip.duration.cm),
                                     track: overlayTrack, transform: conformTransform(sourceTrack, into: renderSize),
                                     overlay: true, opacity: Float(clip.opacity), effects: clip.effectPlan,
                                     graphics: clip.isGraphics))
            let sourceFrames = (clip.sourceOut.seconds - clip.sourceIn.seconds) * Double(tl.timebase)
            let outputFrames = (clip.duration.seconds * Double(tl.timebase)).rounded(.toNearestOrEven)
            let stretch = outputFrames - sourceFrames
            let keepSound = (stretch <= 0 && abs(outputFrames - sourceFrames.rounded(.toNearestOrEven)) <= 1)
                || (stretch > 0 && stretch < sourceFrames * 0.05 - 1e-9)
            if clip.isGraphics, tl.assets[clip.assetId]?.hasAudio == true, keepSound,
               let sourceAudio = (source as SyncTrackAccess).tracks(withMediaType: .audio).first {
                try graphicsAudio.insertTimeRange(sourceRange, of: sourceAudio, at: clip.timelineStart.cm)
                graphicsAudio.scaleTimeRange(CMTimeRange(start: clip.timelineStart.cm, duration: sourceRange.duration),
                                             toDuration: clip.duration.cm)
            }
        }
        if graphicsAudio.segments.isEmpty { comp.removeTrack(graphicsAudio) }
    }
    let end = CMTime(seconds: tl.totalSeconds, preferredTimescale: Int32(max(tl.timebase, 1)))
    if end > cursor {
        let tail = CMTimeRange(start: cursor, duration: end - cursor)
        vTrack.insertEmptyTimeRange(tail)
        aTrack.insertEmptyTimeRange(tail)
    }
    let video = AVMutableVideoComposition()
    video.renderSize = renderSize
    video.frameDuration = CMTime(value: 1, timescale: Int32(max(tl.sequenceFormat.fps, 1)))
    if tl.greenScreen == nil && tl.insets.isEmpty && !hasHDR(comp) && !shownOverlays.contains(where: { $0.isGraphics || $0.effects.contains(where: \.enabled) }) {
        video.instructions = videoInstructions(pieces, end: end)
    } else {
        video.colorPrimaries = AVVideoColorPrimaries_ITU_R_709_2
        video.colorTransferFunction = kCVImageBufferTransferFunction_sRGB as String
        video.colorYCbCrMatrix = AVVideoYCbCrMatrix_ITU_R_709_2
        let cardWidth = max(2, CGFloat(Int((renderSize.width * 260 / 1920).rounded())))
        let configuration = InsetVideoConfiguration(
            v1TrackID: vTrack.trackID,
            overlayTrackID: pieces.first(where: { $0.overlay && !$0.graphics })?.track.trackID,
            v1Windows: pieces.filter { !$0.overlay }.map {
                InsetRenderWindow(range: $0.range, transform: $0.transform, crop: nil, greenScreen: $0.greenScreen)
            },
            overlayWindows: pieces.filter { $0.overlay && !$0.graphics }.map {
                InsetRenderWindow(range: $0.range, transform: $0.transform, crop: nil, opacity: CGFloat($0.opacity),
                                  effects: $0.effects)
            },
            insetWindows: insetWindows, renderSize: renderSize,
            cardSize: CGSize(width: cardWidth, height: max(2, (cardWidth * 4 / 3).rounded(.down))),
            graphicsTrackID: pieces.first(where: { $0.graphics })?.track.trackID,
            graphicsWindows: pieces.filter { $0.graphics }.map {
                InsetRenderWindow(range: $0.range, transform: $0.transform, crop: nil, opacity: CGFloat($0.opacity))
            })
        video.customVideoCompositorClass = hasHDR(comp) ? HDRInsetVideoCompositor.self : InsetVideoCompositor.self
        video.instructions = [InsetVideoInstruction(configuration: configuration,
                                                     range: CMTimeRange(start: .zero, duration: end))]
    }
    let audio = AVMutableAudioMix()
    audio.inputParameters = [audioParameters]
    return (comp, video, audio)
}
