import AVFoundation
import SwiftUI
import Vision

struct InsetSourceInfo: Decodable, Identifiable, Equatable {
    let assetId: String
    let filename: String
    let path: String
    let sha256: String
    let durationS: Double
    let displayWidth: Int
    let displayHeight: Int
    let sampleTimes: [Double]
    let status: String
    let error: String?
    var id: String { assetId }
}

struct InsetSourcesResult: Decodable {
    let sources: [InsetSourceInfo]
    let warnings: [String]
}

struct InsetAnalyzeResult: Decodable {
    let source: InsetSourceInfo
    let warnings: [String]
}

struct InsetFace: Encodable {
    let x: Double
    let y: Double
    let width: Double
    let height: Double
    let confidence: Double
}

struct InsetSample: Encodable {
    let time: Double
    let faces: [InsetFace]
}

enum InsetSampler {
    static func samples(path: String, times: [Double]) async throws -> [InsetSample] {
        try await Task.detached(priority: .userInitiated) {
            let asset = AVURLAsset(url: URL(fileURLWithPath: path))
            let generator = AVAssetImageGenerator(asset: asset)
            generator.appliesPreferredTrackTransform = true
            generator.maximumSize = CGSize(width: 1280, height: 1280)
            generator.requestedTimeToleranceBefore = .zero
            generator.requestedTimeToleranceAfter = .zero
            let origin = sourceTime(.zero, in: asset)
            var output: [InsetSample] = []
            for seconds in times {
                let requested = origin + pictureTime(seconds)
                var actual = CMTime.zero
                guard let image = try? generator.copyCGImage(at: requested, actualTime: &actual) else {
                    continue
                }
                let request = VNDetectFaceRectanglesRequest()
                let handler = VNImageRequestHandler(cgImage: image, options: [:])
                try handler.perform([request])
                let faces = (request.results ?? []).map { observation -> InsetFace in
                    let box = observation.boundingBox
                    return InsetFace(x: box.minX, y: 1 - box.maxY, width: box.width,
                                     height: box.height, confidence: Double(observation.confidence))
                }
                output.append(InsetSample(time: seconds, faces: faces))
            }
            guard output.count >= min(2, times.count) else {
                throw AppError("Could not read enough talking-head frames. Try preparing again.")
            }
            return output
        }.value
    }
}

@MainActor
extension AppModel {
    func refreshInsetSources() async {
        guard let engine, phase == .review else { return }
        do {
            let result = try await engine.call("inset.sources", as: InsetSourcesResult.self)
            guard self.engine === engine else { return }
            insetSources = result.sources
        } catch {
            if self.engine === engine, !(error is CancellationError) { errorMessage = "Could not read inset framing: \(error)" }
        }
    }

    func prepareUnpreparedInsets(duringExport: Bool = false) async {
        guard let engine, phase == .review, includeTalkingHead || timeline?.tall != nil, !fillOrMapBusy, !aiBusy,
              (!isExporting || duringExport), !insetPreparing,
              duringExport || timeline?.tall != nil || !(timeline?.overlays.isEmpty ?? true) else { return }
        let token = beginInsetPreparation()
        defer { endInsetPreparation(token) }
        if duringExport { insetAutoAttempted.removeAll() }
        do {
            while self.engine === engine, token == insetPreparationToken, includeTalkingHead || timeline?.tall != nil, !Task.isCancelled {
                guard await waitForBrollPreparation(engine, includingMutations: true),
                      self.engine === engine, token == insetPreparationToken, includeTalkingHead || timeline?.tall != nil,
                      !fillOrMapBusy, !aiBusy, (!isExporting || duringExport),
                      !(duringExport && exportCancelRequested) else { return }
                let result = try await engine.call("inset.sources", as: InsetSourcesResult.self)
                guard self.engine === engine, token == insetPreparationToken else { return }
                insetSources = result.sources
                guard let source = result.sources.first(where: {
                    let key = "\($0.assetId):\($0.sha256)"
                    return $0.status == "unprepared" && $0.error == nil
                        && !insetAnalyzing.contains($0.assetId) && !insetAutoAttempted.contains(key)
                }) else { return }
                insetAutoAttempted.insert("\(source.assetId):\(source.sha256)")
                await analyzeInset(source, token: token)
            }
        } catch {
            if !(error is CancellationError), token == insetPreparationToken {
                errorMessage = "Could not prepare inset framing: \(error)"
            }
        }
    }

    func retryInset(_ source: InsetSourceInfo) async {
        guard includeTalkingHead, canEditTimeline, !insetPreparing else { return }
        let token = beginInsetPreparation()
        defer { endInsetPreparation(token) }
        insetAutoAttempted.remove("\(source.assetId):\(source.sha256)")
        await analyzeInset(source, token: token)
    }

    func reloadInsetTimeline(using engine: EngineClient) async {
        let revision = editRevision
        do {
            let tl = try await engine.call("timeline.get", as: Timeline.self)
            guard self.engine === engine, revision == editRevision, !Task.isCancelled,
                  (tl.sequence ?? MainSequence.id) == activeSequenceID else { return }
            await applyInsetTimeline(tl)
            await fetchReview()
        } catch {
            if self.engine === engine { errorMessage = "Could not refresh the inset preview: \(error)" }
        }
    }

    func cancelInsetPreparation() {
        insetPreparationToken += 1
        insetPreparing = false
        insetAnalyzing.removeAll()
    }

    private func beginInsetPreparation() -> Int {
        insetPreparationToken += 1
        insetPreparing = true
        return insetPreparationToken
    }

    private func endInsetPreparation(_ token: Int) {
        if token == insetPreparationToken { insetPreparing = false }
    }

    private func analyzeInset(_ source: InsetSourceInfo, token: Int) async {
        guard token == insetPreparationToken, let engine,
              !insetAnalyzing.contains(source.assetId) else { return }
        guard !source.sampleTimes.isEmpty else {
            errorMessage = "No talking-head frames overlap \(source.filename)."
            return
        }
        insetAnalyzing.insert(source.assetId)
        defer {
            if token == insetPreparationToken { insetAnalyzing.remove(source.assetId) }
        }
        do {
            let samples = try await InsetSampler.samples(path: source.path, times: source.sampleTimes)
            guard self.engine === engine, token == insetPreparationToken else { return }
            guard !samples.isEmpty else {
                errorMessage = "Could not read frames from \(source.filename)."
                return
            }
            guard await waitForBrollPreparation(engine, includingMutations: true),
                  self.engine === engine, token == insetPreparationToken else { return }
            let encoded = try JSONEncoder().encode(samples)
            let sampleObjects = try JSONSerialization.jsonObject(with: encoded) as? [[String: Any]] ?? []
            _ = try await engine.call("inset.analyze", [
                "asset_id": source.assetId,
                "source_sha256": source.sha256,
                "display_width": source.displayWidth,
                "display_height": source.displayHeight,
                "samples": sampleObjects,
            ], as: InsetAnalyzeResult.self)
            guard self.engine === engine, token == insetPreparationToken else { return }
            await refreshInsetSources()
            guard token == insetPreparationToken else { return }
            await reloadInsetTimeline(using: engine)
        } catch {
            if !(error is CancellationError), token == insetPreparationToken {
                errorMessage = "Could not prepare \(source.filename): \(error)"
            }
        }
        if token == insetPreparationToken {
            await refreshInsetSources()
        }
    }
}

extension AppModel {
    var playerWarnings: [String] {
        let placed = timeline?.assets ?? [:]
        let lost = placed.values.filter { $0.problem != nil }.map { "\($0.filename) \($0.problem == "missing" ? "is missing" : "has changed")" }
            + mediaEntries.filter { !$0.available && placed[$0.asset.id] == nil }.map { "\($0.asset.filename) is missing" }
            + unplayableAssetIDs.compactMap { placed[$0] }.map { "The Mac cannot play \($0.filename)" }
        return openWarnings.filter { !$0.hasPrefix("Media source is missing: ") } + lost.sorted() + (timeline?.insetWarnings ?? [])
    }
}

struct InsetPreviewStatus: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        let warnings = model.playerWarnings
        HStack(spacing: 8) {
            if model.insetPreparing {
                ProgressView().controlSize(.mini)
                Text("Preparing inset framing…").foregroundColor(GC.muted)
                Button("Cancel") { model.cancelInsetPreparation() }
                    .buttonStyle(.plain).foregroundColor(GC.accentText)
            }
            if !warnings.isEmpty {
                Menu {
                    ForEach(warnings, id: \.self) { Text($0) }
                } label: {
                    Label("\(warnings.count) warning\(warnings.count == 1 ? "" : "s")", systemImage: "exclamationmark.triangle.fill")
                        .foregroundColor(GC.warn)
                }
                .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize()
            }
        }
        .font(.system(size: 11.5)).lineLimit(1)
    }
}

struct InsetFramingPanel: View {
    @EnvironmentObject var model: AppModel

    static func problems(_ model: AppModel) -> [InsetSourceInfo] {
        model.insetSources.filter {
            $0.error != nil || $0.status == "no_inset" || ($0.status == "unprepared" && !model.insetPreparing)
        }
    }

    var body: some View {
        let problems = Self.problems(model)
        VStack(spacing: 0) {
            ForEach(problems) { source in
                row(source).gcRowDivider(source.id != problems.first?.id)
            }
        }.gcGroup()
    }

    private func row(_ source: InsetSourceInfo) -> some View {
        let noFace = source.error == nil && source.status == "no_inset"
        return HStack(spacing: 8) {
            Image(systemName: noFace ? "person.crop.rectangle" : "exclamationmark.circle")
                .foregroundColor(noFace ? GC.muted : GC.warn)
            VStack(alignment: .leading, spacing: 2) {
                Text(source.filename).font(.system(size: 11.5)).lineLimit(1)
                Text(source.error ?? (noFace ? "No face found" : "Not prepared"))
                    .font(.system(size: 10.5)).foregroundColor(GC.muted).lineLimit(2)
            }
            Spacer(minLength: 0)
            if model.insetAnalyzing.contains(source.assetId) {
                ProgressView().controlSize(.mini)
            } else {
                Button(source.status == "unprepared" ? "Prepare" : "Retry") {
                    Task { await model.retryInset(source) }
                }.buttonStyle(.plain).foregroundColor(GC.accent).font(.system(size: 11.5))
                    .disabled(model.insetPreparing || !model.canEditTimeline)
            }
        }.padding(.horizontal, 10).padding(.vertical, 6)
    }
}
