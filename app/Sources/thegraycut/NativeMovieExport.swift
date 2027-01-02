import AVFoundation
import Foundation

extension Timeline {
    var usesNativeMP4: Bool { greenScreen != nil || exportRefusals["mp4"] != nil || !overlays.isEmpty || !insets.isEmpty || hasHDRTake }

    private var hasHDRTake: Bool {
        Set(segments.compactMap { assets[$0.assetId]?.path }).contains {
            hasHDR(PreviewAssetCache.shared.asset($0))
        }
    }

    var movieAssetIDs: Set<String> {
        guard let layout = trackLayout else { return Set(segments.map(\.assetId) + overlays.filter(\.visible).map(\.assetId)) }
        let trackIDs = Set(layout.tracks.filter { $0.kind == "audio" || $0.visible }.map(\.id))
        return Set(layout.clips.filter { trackIDs.contains($0.trackId) && $0.visible && !$0.suppressed }.map(\.assetId))
    }
}

struct MP4Settings {
    let width: Int
    let height: Int
    let format: AVVideoCodecType
    let videoRate: Int
    let soundRate: Int

    static func youTube(_ sequence: SequenceFormat) -> MP4Settings {
        let pixels = Double(sequence.width*sequence.height)/Double(1920*1080)
        return MP4Settings(width: sequence.width, height: sequence.height, format: .h264,
                           videoRate: Int(10_000_000*pixels*(sequence.fps > 30 ? 1.5 : 1)), soundRate: 320_000)
    }
}

func writeNativeMovie(_ timeline: Timeline, to destination: URL, settings: MP4Settings? = nil,
                      progress: @escaping @Sendable (Double) -> Void = { _ in }) async throws {
    let files = FileManager.default
    let target = destination.resolvingSymlinksInPath()
    let targetID = try? target.resourceValues(forKeys: [.fileResourceIdentifierKey]).fileResourceIdentifier as? NSObject
    let sources = timeline.assets.values.map(\.path) + (timeline.audioPaths ?? [:]).values.flatMap { $0.values }
    for path in sources {
        let source = URL(fileURLWithPath: path).resolvingSymlinksInPath()
        let sourceID = try? source.resourceValues(forKeys: [.fileResourceIdentifierKey]).fileResourceIdentifier as? NSObject
        guard source != target && !(targetID != nil && targetID == sourceID) else {
            throw AppError("Export path must differ from every source file")
        }
    }
    try Task.checkCancellation()
    let built = try buildComposition(timeline)
    let staging = target.deletingLastPathComponent().appendingPathComponent(".graycut-\(UUID().uuidString)")
    defer { try? files.removeItem(at: staging) }
    do {
        try files.createDirectory(at: staging, withIntermediateDirectories: true)
        let movie = staging.appendingPathComponent(target.lastPathComponent)
        try writeMP4(built, settings: settings ?? .youTube(timeline.sequenceFormat), to: movie, progress: progress)
        try Task.checkCancellation()
        try files.moveItem(at: movie, to: target)
    } catch let error where !(error is AppError || error is CancellationError) {
        throw AppError((error as? AVError)?.code == .diskFull ? "The disk is full. Free some space, then export again." : error.localizedDescription)
    }
    progress(1)
}

private func writeMP4(_ built: (comp: AVMutableComposition, video: AVMutableVideoComposition, audio: AVMutableAudioMix),
                      settings: MP4Settings, to url: URL, progress: (Double) -> Void) throws {
    let writer = try AVAssetWriter(outputURL: url, fileType: .mp4)
    writer.shouldOptimizeForNetworkUse = true
    var streams: [(input: AVAssetWriterInput, reader: MovieReader)] = []
    let pictures = (built.comp as SyncTrackAccess).tracks(withMediaType: .video)
    if !pictures.isEmpty {
        let frames = AVAssetReaderVideoCompositionOutput(videoTracks: pictures, videoSettings: [
            kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA])
        frames.videoComposition = built.video
        let input = AVAssetWriterInput(mediaType: .video, outputSettings: [
            AVVideoCodecKey: settings.format, AVVideoWidthKey: settings.width, AVVideoHeightKey: settings.height,
            AVVideoCompressionPropertiesKey: [AVVideoAverageBitRateKey: settings.videoRate, AVVideoMaxKeyFrameIntervalDurationKey: 2,
                                              AVVideoExpectedSourceFrameRateKey: built.video.frameDuration.timescale],
            AVVideoColorPropertiesKey: [AVVideoColorPrimariesKey: AVVideoColorPrimaries_ITU_R_709_2,
                                        AVVideoTransferFunctionKey: AVVideoTransferFunction_ITU_R_709_2,
                                        AVVideoYCbCrMatrixKey: AVVideoYCbCrMatrix_ITU_R_709_2]])
        streams.append((input, try MovieReader(built.comp, frames)))
    }
    let sounds = (built.comp as SyncTrackAccess).tracks(withMediaType: .audio).filter { !$0.shownRanges.isEmpty }
    if !sounds.isEmpty {
        let mixed = AVAssetReaderAudioMixOutput(audioTracks: sounds, audioSettings: [
            AVFormatIDKey: kAudioFormatLinearPCM, AVSampleRateKey: 48_000, AVNumberOfChannelsKey: 2,
            AVLinearPCMBitDepthKey: 32, AVLinearPCMIsFloatKey: true, AVLinearPCMIsNonInterleaved: false])
        mixed.audioMix = built.audio
        mixed.audioTimePitchAlgorithm = .spectral
        let input = AVAssetWriterInput(mediaType: .audio, outputSettings: [
            AVFormatIDKey: kAudioFormatMPEG4AAC, AVSampleRateKey: 48_000, AVNumberOfChannelsKey: 2, AVEncoderBitRateKey: settings.soundRate])
        // Apple's time stretch lags 80 ms without a second of lead-in.
        let leadIn = CMTime(value: -49_152, timescale: 48_000)
        streams.append((input, try MovieReader(built.comp, mixed, range: CMTimeRange(start: leadIn, end: built.comp.duration))))
    }
    guard !streams.isEmpty, built.comp.duration > .zero else { throw AppError("Every clip is hidden, so there is nothing to export") }
    for stream in streams {
        stream.input.expectsMediaDataInRealTime = false
        guard writer.canAdd(stream.input) else { throw AppError("Cannot create MP4 export") }
        writer.add(stream.input)
    }
    guard writer.startWriting() else { throw writer.error ?? AppError("Cannot create MP4 export") }
    defer { writer.cancelWriting() }
    writer.startSession(atSourceTime: .zero)
    var percent = -1
    while !streams.isEmpty {
        try Task.checkCancellation()
        guard writer.status == .writing else { throw writer.error ?? AppError("MP4 export did not finish") }
        let ready = streams.indices.filter { streams[$0].input.isReadyForMoreMediaData }
        if ready.isEmpty { Thread.sleep(forTimeInterval: 0.002) }
        for index in ready.reversed() {
            let (input, reader) = streams[index]
            guard let sample = try reader.next() else {
                input.markAsFinished()
                streams.remove(at: index)
                continue
            }
            let start = CMSampleBufferGetPresentationTimeStamp(sample)
            if start + CMSampleBufferGetDuration(sample) <= .zero { continue }
            guard input.append(sample) else { throw writer.error ?? AppError("MP4 export did not finish") }
            let done = start.seconds/built.comp.duration.seconds
            if Int(done*100) > percent {
                percent = Int(done*100)
                progress(done)
            }
        }
    }
    writer.endSession(atSourceTime: built.comp.duration)
    let finished = DispatchSemaphore(value: 0)
    writer.finishWriting { finished.signal() }
    while finished.wait(timeout: .now()+0.1) == .timedOut { try Task.checkCancellation() }
    guard writer.status == .completed else { throw writer.error ?? AppError("MP4 export did not finish") }
}

extension AppModel {
    func exportRefusal(_ kind: ExportKind) -> String? {
        if !has("talking_head"), timeline?.trackLayout?.clips.isEmpty == true { return "Add a clip first" }
        if let timeline, let lost = timeline.lostFiles, kind.isXML || kind == .otio
            || kind == .mp4 && timeline.movieAssetIDs.contains(where: { timeline.assets[$0]?.problem != nil }) { return lost }
        if kind == .mp4, timeline != nil { return nil }
        if kind == .footageMap, !hasMappedFootage { return "Map footage first." }
        return timeline?.exportRefusals[kind.rawValue]
    }

    func exportRefusal(_ kinds: [ExportKind]) -> String? {
        let refusals = kinds.map(exportRefusal)
        return refusals.contains(nil) ? nil : refusals.first ?? "Pick a format first."
    }

    func exportNativeMP4(using engine: EngineClient, to url: URL) async throws -> Data {
        guard let current = timeline else { throw AppError("Open a timeline before exporting MP4") }
        let timeline = configureGreenScreen(current)
        if !timeline.usesNativeMP4 {
            return try await engine.call("render", ["out": url.path])
        }
        _ = try await engine.call("render.preflight", ["out": url.path, "asset_ids": timeline.movieAssetIDs.sorted()])
        guard !exportCancelRequested, self.engine === engine else { throw CancellationError() }
        let prepared = try await engine.prepareAudio(timeline)
        guard !exportCancelRequested, self.engine === engine else { throw CancellationError() }
        defer { if self.engine === engine { movieExportTask = nil } }
        movieExportTask = Task.detached(priority: .userInitiated) {
            try await writeNativeMovie(prepared, to: url) { fraction in
                DispatchQueue.main.async { [weak self] in
                    guard let self, self.engine === engine, self.isExporting, !self.exportCancelRequested else { return }
                    self.exportPhaseText = "Rendering MP4…"
                    self.exportProgress = fraction
                }
            }
        }
        try await movieExportTask!.value
        return try JSONSerialization.data(withJSONObject: ["out": url.path, "warnings": has("talking_head") ? ["Output QA does not yet support MP4 exports made from the preview timeline."] : []])
    }
}
