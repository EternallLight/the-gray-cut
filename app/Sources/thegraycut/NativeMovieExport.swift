import AVFoundation
import Darwin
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

func writeNativeMovie(_ timeline: Timeline, to destination: URL, progress: @escaping @Sendable (Double) -> Void = { _ in }) async throws {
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
    guard let session = AVAssetExportSession(asset: built.comp, presetName: AVAssetExportPresetHighestQuality),
          session.supportedFileTypes.contains(.mp4) else { throw AppError("Cannot create MP4 export") }
    try files.createDirectory(at: target.deletingLastPathComponent(), withIntermediateDirectories: true)
    let temporary = target.deletingLastPathComponent().appendingPathComponent(".graycut-\(UUID().uuidString).mp4")
    defer { try? files.removeItem(at: temporary) }
    session.outputURL = temporary
    session.outputFileType = .mp4
    session.videoComposition = built.video
    session.audioMix = built.audio
    session.audioTimePitchAlgorithm = .spectral
    session.shouldOptimizeForNetworkUse = true
    let reporting = Task {
        while !Task.isCancelled {
            progress(Double(session.progress))
            try await Task.sleep(nanoseconds: 100_000_000)
        }
    }
    defer { reporting.cancel() }
    try await withTaskCancellationHandler {
        try Task.checkCancellation()
        await withCheckedContinuation { continuation in
            session.exportAsynchronously { continuation.resume() }
        }
        try Task.checkCancellation()
        guard session.status == .completed else { throw session.error ?? AppError("MP4 export did not finish") }
    } onCancel: {
        session.cancelExport()
    }
    try Task.checkCancellation()
    guard rename(temporary.path, target.path) == 0 else { throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO) }
    progress(1)
}

extension AppModel {
    func exportRefusal(_ kind: ExportKind) -> String? {
        if !has("talking_head"), timeline?.trackLayout?.clips.isEmpty == true { return "Add a clip first" }
        if let timeline, let lost = timeline.lostFiles, kind.isXML || kind == .otio
            || kind == .mp4 && timeline.movieAssetIDs.contains(where: { timeline.assets[$0]?.problem != nil }) { return lost }
        if kind == .mp4, let timeline {
            let names = unplayableAssetIDs.intersection(timeline.movieAssetIDs).compactMap { timeline.assets[$0]?.filename }.sorted()
            return names.isEmpty ? nil : "Cannot export. The Mac cannot play these files: \(names.joined(separator: ", ")). Delete their clips."
        }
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
