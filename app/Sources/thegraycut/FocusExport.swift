import AVFoundation
import Foundation
import CryptoKit

struct FocusExportMedia: Codable {
    let startFrame: Int
    let endFrame: Int
    var multiply: String?
    var glow: String?
}

private struct FocusManifest: Codable {
    let media: FocusExportMedia
    let sizes: [String: Int]
}

private struct FocusJob {
    let start: Int
    let end: Int
    let timeline: Timeline
    let layout: TrackLayout
}

func writeFocusMedia(_ timeline: Timeline, folder: URL, progress: (String, Double) -> Void = { _, _ in }) throws -> [FocusExportMedia] {
    guard let layout = timeline.trackLayout else { return [] }
    let rate = timeline.timebase
    let visibleTracks = Set(layout.tracks.filter { $0.kind == "video" && $0.visible }.map(\.id))
    let highlights = layout.clips.filter { $0.kind == "video" && $0.visible && !$0.suppressed && visibleTracks.contains($0.trackId) }
        .flatMap { $0.effectPlan?.highlights.filter { $0.status == "shown" } ?? [] }
    let ranges = highlights.map { (Int(($0.startS*Double(rate)).rounded()), Int(($0.endS*Double(rate)).rounded())) }
    var jobs: [(start: Int, end: Int)] = []
    for range in ranges.sorted(by: { $0.0 < $1.0 }) where range.1 > range.0 {
        if let last = jobs.last, range.0 <= last.end { jobs[jobs.count-1].end = max(last.end, range.1) }
        else { jobs.append((range.0, range.1)) }
    }
    guard !jobs.isEmpty else { return [] }
    let scoped = jobs.map { focusJob(timeline, layout: layout, start: $0.start, end: $0.end) }
    let keys = try scoped.map(focusMediaKey)
    var media = zip(scoped, keys).map { savedFocusMedia($0, directory: folder.appendingPathComponent($1)) }
    let missing = media.indices.filter { media[$0] == nil }
    guard !missing.isEmpty else {
        try Task.checkCancellation()
        progress("Using saved highlights…", 1)
        return media.compactMap { $0 }
    }
    let identity = UUID().uuidString
    let staging = folder.appendingPathComponent(".render-"+identity)
    defer { try? FileManager.default.removeItem(at: staging) }
    let totalFrames = missing.reduce(0) { $0 + (scoped[$1].end-scoped[$1].start)*2 }
    var completedFrames = 0, lastPercent = -1
    func report(_ frames: Int) {
        let fraction = min(1, Double(frames)/Double(totalFrames))
        let percent = Int(fraction*100)
        guard percent != lastPercent else { return }
        lastPercent = percent
        progress("Preparing highlights… \(percent)%", fraction)
    }
    for index in missing {
        let job = scoped[index]
        let output = staging.appendingPathComponent(keys[index])
        try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
        let built = try buildTrackComposition(job.timeline, layout: job.layout)
        guard let instruction = built.video.instructions.first as? InsetVideoInstruction else { throw AppError("Effect renderer has no composition") }
        for kind in ["multiply", "glow"] {
            try Task.checkCancellation()
            report(completedFrames)
            var configuration = instruction.configuration
            configuration.effectPass = kind
            let video = built.video.mutableCopy() as! AVMutableVideoComposition
            video.instructions = [InsetVideoInstruction(configuration: configuration, range: instruction.timeRange)]
            try writeEffectMovie(composition: built.comp, video: video,
                range: CMTimeRange(start: CMTime(value: Int64(job.start), timescale: Int32(rate)),
                                   duration: CMTime(value: Int64(job.end-job.start), timescale: Int32(rate))),
                output: output.appendingPathComponent("\(kind)-\(job.start).mov")) {
                report(completedFrames+$0)
            }
            completedFrames += job.end-job.start
        }
    }
    try Task.checkCancellation()
    guard try scoped.map(focusMediaKey) == keys else { throw AppError("Source media changed during highlight export") }
    for index in missing {
        media[index] = try publishFocusMedia(scoped[index], from: staging.appendingPathComponent(keys[index]),
                                             directory: folder.appendingPathComponent(keys[index]), identity: identity)
    }
    return media.compactMap { $0 }
}

private func focusJob(_ timeline: Timeline, layout: TrackLayout, start: Int, end: Int) -> FocusJob {
    let clips = layout.clips.filter { $0.kind == "video" && $0.startFrame < end && $0.startFrame+$0.durationFrames > start }
    let trackIDs = Set(clips.map(\.trackId)), assetIDs = Set(clips.map(\.assetId))
    var scoped = timeline
    scoped.insets = timeline.insets.filter { $0.startFrame < end && $0.endFrame > start }
    scoped.insetCrops = timeline.insetCrops.filter { assetIDs.contains($0.key) }
    return FocusJob(start: start, end: end, timeline: scoped,
                    layout: TrackLayout(version: layout.version, tracks: layout.tracks.filter { $0.kind == "video" && trackIDs.contains($0.id) }, clips: clips))
}

private func savedFocusMedia(_ job: FocusJob, directory: URL) -> FocusExportMedia? {
    guard let data = try? Data(contentsOf: directory.appendingPathComponent("manifest.json")),
          let saved = try? JSONDecoder().decode(FocusManifest.self, from: data),
          saved.media.startFrame == job.start, saved.media.endFrame == job.end,
          validFocusMedia(saved.media, timeline: job.timeline, directory: directory, sizes: saved.sizes) else { return nil }
    return saved.media
}

private func publishFocusMedia(_ job: FocusJob, from staging: URL, directory: URL, identity: String) throws -> FocusExportMedia {
    let files = FileManager.default
    let published = directory.appendingPathComponent(identity)
    var completed = false
    defer { if !completed { try? files.removeItem(at: published) } }
    try files.createDirectory(at: directory, withIntermediateDirectories: true)
    try files.moveItem(at: staging, to: published)
    let multiply = published.appendingPathComponent("multiply-\(job.start).mov"), glow = published.appendingPathComponent("glow-\(job.start).mov")
    let item = FocusExportMedia(startFrame: job.start, endFrame: job.end, multiply: multiply.path, glow: glow.path)
    let sizes = try Dictionary(uniqueKeysWithValues: [multiply, glow].map {
        ($0.path, try $0.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? 0)
    })
    try JSONEncoder().encode(FocusManifest(media: item, sizes: sizes)).write(to: directory.appendingPathComponent("manifest.json"), options: .atomic)
    completed = true
    return item
}

private struct FocusSource: Encodable {
    let path: String
    let size: Int
    let modified: Double
}

private struct FocusMediaKey: Encodable {
    let version = 9
    let start: Int
    let end: Int
    let layout: TrackLayout
    let format: SequenceFormat
    let timebase: Int
    let insets: [InsetAppearance]
    let crops: [String: InsetCrop]
    let greenScreen: GreenScreenConfiguration?
    let tall: TallFacts?
    let sources: [String: FocusSource]
}

private func focusMediaKey(_ job: FocusJob) throws -> String {
    let timeline = job.timeline
    var sources: [String: FocusSource] = [:]
    for id in Set(job.layout.clips.map(\.assetId)) {
        guard let asset = timeline.assets[id] else { throw AppError("Clip source is missing") }
        let url = URL(fileURLWithPath: asset.path).resolvingSymlinksInPath()
        let values = try url.resourceValues(forKeys: [.fileSizeKey, .contentModificationDateKey])
        guard let size = values.fileSize, let modified = values.contentModificationDate else { throw AppError("Cannot check \(asset.filename)") }
        sources[id] = FocusSource(path: url.path, size: size, modified: modified.timeIntervalSince1970)
    }
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    let key = FocusMediaKey(start: job.start, end: job.end, layout: job.layout, format: timeline.sequenceFormat, timebase: timeline.timebase,
                           insets: timeline.insets, crops: timeline.insetCrops, greenScreen: timeline.greenScreen, tall: timeline.tall, sources: sources)
    return SHA256.hash(data: try encoder.encode(key)).map { String(format: "%02x", $0) }.joined()
}

private func validFocusMedia(_ item: FocusExportMedia, timeline: Timeline, directory: URL, sizes: [String: Int]) -> Bool {
    guard let multiply = item.multiply, let glow = item.glow else { return false }
    return [multiply, glow].allSatisfy { path in
        let url = URL(fileURLWithPath: path)
        guard url.deletingLastPathComponent().deletingLastPathComponent().standardizedFileURL == directory.standardizedFileURL,
              let size = try? url.resourceValues(forKeys: [.fileSizeKey]).fileSize,
              size > 0, sizes[path] == size else { return false }
        let asset = AVURLAsset(url: url)
        guard asset.isReadable, let track = (asset as SyncTrackAccess).tracks(withMediaType: .video).first else { return false }
        return Int(track.naturalSize.width) == timeline.sequenceFormat.width
            && Int(track.naturalSize.height) == timeline.sequenceFormat.height
            && CMTimeConvertScale(track.timeRange.duration, timescale: Int32(timeline.timebase), method: .roundHalfAwayFromZero).value == item.endFrame-item.startFrame
    }
}

final class MovieReader {
    private let reader: AVAssetReader
    private let output: AVAssetReaderOutput
    private var abandoned = false

    init(_ asset: AVAsset, _ output: AVAssetReaderOutput, range: CMTimeRange? = nil) throws {
        reader = try AVAssetReader(asset: asset)
        self.output = output
        output.alwaysCopiesSampleData = false
        guard reader.canAdd(output) else { throw AppError("Cannot read the timeline") }
        reader.add(output)
        if let range { reader.timeRange = range }
        guard reader.startReading() else { throw reader.error ?? AppError("Cannot read the timeline") }
    }

    deinit { if !abandoned { reader.cancelReading() } }

    func next() throws -> CMSampleBuffer? {
        nonisolated(unsafe) var sample: CMSampleBuffer?
        nonisolated(unsafe) let output = output
        let read = DispatchSemaphore(value: 0)
        DispatchQueue.global(qos: .userInitiated).async { [reader] in
            withExtendedLifetime(reader) { sample = output.copyNextSampleBuffer() }
            read.signal()
        }
        // AVAssetReader forbids cancelReading during copyNextSampleBuffer, so a stuck read is left behind.
        while read.wait(timeout: .now()+0.1) == .timedOut {
            if Task.isCancelled {
                abandoned = true
                throw CancellationError()
            }
        }
        try Task.checkCancellation()
        guard sample != nil || reader.status == .completed else { throw reader.error ?? AppError("Cannot read the timeline") }
        return sample
    }
}

private func writeEffectMovie(composition: AVComposition, video: AVVideoComposition, range: CMTimeRange, output: URL, progress: (Int) -> Void) throws {
    let frames = AVAssetReaderVideoCompositionOutput(videoTracks: composition.tracks(withMediaType: .video),
        videoSettings: [kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA])
    frames.videoComposition = video
    // Readers starting between nanoseconds inside retimed clips can stall forever.
    var start = range.start
    while start.value*1_000_000_000 % Int64(start.timescale) != 0 { start.value -= 1 }
    let reader = try MovieReader(composition, frames, range: CMTimeRange(start: start, end: range.end))
    let writer = try AVAssetWriter(outputURL: output, fileType: .mov)
    let input = AVAssetWriterInput(mediaType: .video, outputSettings: [AVVideoCodecKey: AVVideoCodecType.proRes4444,
        AVVideoWidthKey: Int(video.renderSize.width), AVVideoHeightKey: Int(video.renderSize.height)])
    input.expectsMediaDataInRealTime = false
    let adaptor = AVAssetWriterInputPixelBufferAdaptor(assetWriterInput: input, sourcePixelBufferAttributes: [
        kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA,
        kCVPixelBufferWidthKey as String: Int(video.renderSize.width),
        kCVPixelBufferHeightKey as String: Int(video.renderSize.height)])
    guard writer.canAdd(input) else { throw AppError("Cannot write effect media") }
    writer.add(input)
    guard writer.startWriting() else { throw writer.error ?? AppError("Cannot start effect export") }
    writer.startSession(atSourceTime: .zero)
    var completed = false
    defer {
        if !completed {
            writer.cancelWriting()
            try? FileManager.default.removeItem(at: output)
        }
    }
    var writtenFrames = 0
    while let sample = try reader.next() {
        if CMSampleBufferGetPresentationTimeStamp(sample) < range.start { continue }
        while !input.isReadyForMoreMediaData {
            try Task.checkCancellation()
            if writer.status == .failed { throw writer.error ?? AppError("Effect encoder failed") }
            Thread.sleep(forTimeInterval: 0.002)
        }
        guard let buffer = CMSampleBufferGetImageBuffer(sample),
              adaptor.append(buffer, withPresentationTime: CMSampleBufferGetPresentationTimeStamp(sample)-range.start) else {
            throw writer.error ?? AppError("Cannot write an effect frame")
        }
        writtenFrames += 1
        progress(writtenFrames)
    }
    guard writtenFrames == CMTimeConvertScale(range.duration, timescale: video.frameDuration.timescale, method: .roundHalfAwayFromZero).value else {
        throw AppError("Effect export did not render every frame")
    }
    writer.endSession(atSourceTime: range.duration)
    input.markAsFinished()
    let finished = DispatchSemaphore(value: 0)
    writer.finishWriting { finished.signal() }
    guard finished.wait(timeout: .now()+30) == .success else { throw AppError("Effect encoder did not finish") }
    guard writer.status == .completed else { throw writer.error ?? AppError("Effect media export failed") }
    completed = true
}

extension AppModel {
    func finishingParams(_ jobs: [(ExportKind, URL)]) -> [String: Any] {
        var params: [String: Any] = [:]
        if let look = currentGreenScreen {
            var fields: [String: Any] = ["intensity": look.settings.intensity, "key": look.settings.key, "left": look.settings.left,
                                         "right": look.settings.right, "blur": look.settings.blur, "background": look.background]
            if let lut = look.settings.lut { fields["lut"] = lut }
            params["look"] = fields
        }
        let kit = AppSettings.shared.finishingKit.trimmingCharacters(in: .whitespacesAndNewlines)
        if !kit.isEmpty { params["finishing_kit"] = kit }
        if let srt = jobs.first(where: { $0.0 == .srt || $0.0 == .transcriptSrt }) { params["caption_srt"] = srt.1.path }
        return params
    }

    func exportTrackXML(using engine: EngineClient, to url: URL, finishing: [String: Any]) async throws -> Data {
        guard let timeline, timeline.trackLayout != nil else {
            return try await engine.call("export", finishing.merging(["out_xml": url.path]) { _, path in path })
        }
        guard let folder = highlightAssetsDir else { throw AppError("Open a project before exporting XML") }
        exportPhaseText = "Checking highlights…"
        defer { if self.engine === engine { focusExportTask = nil } }
        focusExportTask = Task.detached(priority: .userInitiated) {
            try writeFocusMedia(timeline, folder: folder) { phase, fraction in
                DispatchQueue.main.async { [weak self] in
                    guard let self, self.engine === engine, self.focusExportTask != nil,
                          self.isExporting, !self.exportCancelRequested else { return }
                    self.exportPhaseText = phase
                    self.exportProgress = fraction
                }
            }
        }
        let media = try await focusExportTask!.value
        guard !exportCancelRequested, self.engine === engine else { throw CancellationError() }
        focusExportTask = nil
        defer { if self.engine === engine { captionExportTask = nil } }
        captionExportTask = Task.detached(priority: .userInitiated) {
            try writeCaptionClip(timeline, xml: url) { fraction in
                DispatchQueue.main.async { [weak self] in
                    guard let self, self.engine === engine, self.captionExportTask != nil,
                          self.isExporting, !self.exportCancelRequested else { return }
                    self.exportPhaseText = "Drawing captions… \(Int(fraction * 100))%"
                    self.exportProgress = fraction
                }
            }
        }
        let captions = try await captionExportTask!.value
        guard !exportCancelRequested, self.engine === engine else { throw CancellationError() }
        captionExportTask = nil
        exportPhaseText = "Writing timeline…"
        exportProgress = -1
        let encoder = JSONEncoder()
        encoder.keyEncodingStrategy = .convertToSnakeCase
        let objects = try JSONSerialization.jsonObject(with: encoder.encode(media))
        var params = finishing.merging(["out_xml": url.path, "track_export": true, "effect_media": objects]) { _, own in own }
        if let captions { params["captions_clip"] = captions.url.path }
        return try await engine.call("export", params)
    }
}
