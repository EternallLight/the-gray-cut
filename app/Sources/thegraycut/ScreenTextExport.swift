import Foundation

struct ScreenTextSource: Decodable {
    let assetId: String
    let path: String
    let sha256: String
    let ranges: [[Double]]

    var seconds: Double { ranges.reduce(0) { $0 + $1[1] - $1[0] } }
}

struct ScreenTextState: Decodable {
    let sources: [ScreenTextSource]
    let warnings: [String]
    let note: String?
}

extension AppModel {
    func checkScreenText(using engine: EngineClient) async throws {
        let files = has("screencast") ? "screencasts" : "videos"
        do {
            exportPhaseText = "Checking \(files) for private text…"
            let sources = try await engine.call("screen_text.sources", as: ScreenTextState.self).sources
            let total = sources.reduce(0) { $0 + $1.seconds }
            var done = 0.0
            for source in sources {
                do {
                    try await scanScreenText(source, using: engine) { self.exportProgress = (done + $0) / total }
                } catch let error where !(error is CancellationError) {}
                done += source.seconds
            }
            if self.engine === engine { exportProgress = -1 }
            let state = try await engine.call("screen_text.sources", as: ScreenTextState.self)
            guard self.engine === engine else { throw CancellationError() }
            exportWarnings += state.warnings
            exportNote = state.note
            await fetchReview()
        } catch let error where self.engine === engine && !(error is CancellationError) {
            exportWarnings.append("The \(files) were not checked for private text.")
        }
        if exportCancelRequested { throw CancellationError() }
    }

    private func scanScreenText(_ source: ScreenTextSource, using engine: EngineClient,
                                progress: @escaping @MainActor (Double) -> Void) async throws {
        let scanner = try ScreenTextScanner(path: source.path)
        var done = 0.0
        defer { if self.engine === engine { screenTextTask = nil } }
        for range in source.ranges {
            for start in stride(from: range[0], to: range[1], by: 10) {
                if exportCancelRequested || self.engine !== engine { throw CancellationError() }
                let end = min(start + 10, range[1]), before = done
                defer { done += end - start }
                let task = Task.detached(priority: .userInitiated) {
                    try scanner.hits(from: start, to: end) { seconds in
                        DispatchQueue.main.async { [weak self] in
                            guard let self, self.engine === engine, self.screenTextTask != nil,
                                  self.isExporting, !self.exportCancelRequested else { return }
                            progress(before + seconds)
                        }
                    }
                }
                screenTextTask = task
                let hits: [ScreenTextHit]
                do { hits = try await task.value } catch let error where !(error is CancellationError) { continue }
                let encoder = JSONEncoder()
                encoder.keyEncodingStrategy = .convertToSnakeCase
                _ = try await engine.call("screen_text.save", [
                    "asset_id": source.assetId, "source_sha256": source.sha256, "start_s": start, "end_s": end,
                    "hits": JSONSerialization.jsonObject(with: encoder.encode(hits)),
                ])
            }
        }
    }
}
