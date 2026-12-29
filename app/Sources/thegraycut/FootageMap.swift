import Foundation

struct FootageMapState: Codable, Equatable {
    var state: String
    var doneS: Double

    var label: String { state == "mapped" ? "Mapped" : state == "partial" ? "Partly mapped" : "Not mapped" }
}

struct FootageEstimate: Decodable, Equatable {
    struct File: Decodable, Equatable {
        let mediaId: String
        let stretches: Int
    }
    let provider: String
    let screencasts: Int
    let seconds: Double
    let stretches: Int
    let costUsd: Double?
    let timeS: Double?
    let files: [File]

    func narrowed(to mediaIDs: [String]) -> FootageEstimate {
        let ids = Set(mediaIDs)
        let selected = files.filter { ids.contains($0.mediaId) }
        let count = selected.reduce(0) { $0 + $1.stretches }
        let share = stretches > 0 ? Double(count) / Double(stretches) : 0
        return FootageEstimate(provider: provider, screencasts: selected.count, seconds: seconds * share, stretches: count,
                               costUsd: costUsd.map { $0 * share }, timeS: timeS.map { $0 * share }, files: selected)
    }
}

struct FootageProgress: Decodable {
    let mediaId: String
    let doneS: Double
    let durationS: Double
    let stretchesDone: Int
    let stretchesTotal: Int
    let costUsd: Double?
}

struct FootageMapResult: Decodable {
    struct File: Decodable {
        let mediaId: String
        let state: String
    }
    let files: [File]
    let error: String?
    let costUsd: Double?
    let elapsedS: Double
}

struct FootageRun: Equatable {
    let mediaIDs: Set<String>
    var total: Int
    var done = 0
    var costUsd: Double?
    var startedAt: Date?

    var title: String {
        startedAt == nil ? "Waiting for the editor to be free…" : "Mapping footage: \(done) of \(total) parts"
    }
    var saved: String { "\(done) of \(total) parts are saved" + (costUsd.map { " (\(FootageText.cost($0)))" } ?? "") }
}

enum FootageText {
    static let nothingToMap = "Nothing to map: every switched-on screencast is mapped, missing or changed on disk."

    static func cost(_ usd: Double) -> String { String(format: "$%.2f", usd) }

    static func minutes(_ seconds: Double) -> String {
        let count = max(1, Int((seconds / 60).rounded()))
        return "\(count) minute\(count == 1 ? "" : "s")"
    }

    static func took(_ seconds: Double) -> String {
        let total = Int(seconds.rounded())
        return total < 60 ? "\(total) s" : "\(total / 60) min \(total % 60) s"
    }

    static func screencasts(_ count: Int) -> String { "\(count) screencast\(count == 1 ? "" : "s")" }

    static func question(_ estimate: FootageEstimate) -> String {
        "Map \(screencasts(estimate.screencasts)) with \(estimate.provider == "codex" ? "GPT-6.1 Terra" : "Claude Haiku 5.5")?"
    }

    static func detail(_ estimate: FootageEstimate) -> String {
        var price = ". It counts toward your Codex plan."
        if let usd = estimate.costUsd, let time = estimate.timeS { price = ": about \(cost(usd)) and \(minutes(time))." }
        return "The AI watches \(minutes(estimate.seconds)) of footage once\(price) "
            + "One frame every two seconds goes to \(estimate.provider == "codex" ? "OpenAI" : "Anthropic"). "
            + "Editing waits until it is done. You can cancel and continue later."
    }
}

extension AppModel {
    var footageMapping: Bool { footageRun != nil }
    var fillOrMapBusy: Bool { brollBusy || footageMapping }

    var hasMappedFootage: Bool {
        mediaEntries.contains {
            $0.role == "screencast" && $0.available && !isScreencastOff($0) && $0.footageMap?.state == "mapped"
        }
    }

    var footageMapBlocker: String? {
        if let blocker = shortsBuildBlocker { return blocker }
        if footageMapping { return "Footage is being mapped." }
        let left = mediaEntries.contains {
            $0.role == "screencast" && $0.available && !isScreencastOff($0) && $0.footageMap?.state != "mapped"
        }
        if !left { return "No switched-on screencast is left to map." }
        if engine == nil || !canEditTimeline || aiContextImporting || !mediaSwitchPending.isEmpty || brollMutationCount > 0 {
            return "Wait for the current task to finish."
        }
        return nil
    }

    nonisolated static func footageMapParams(provider: String, executable: String) -> [String: Any] {
        executable.isEmpty ? ["provider": provider] : ["provider": provider, "executable": executable]
    }

    func askMapFootage() {
        guard let engine, footageMapBlocker == nil, footageQuestion == nil else { return }
        Task {
            do {
                let estimate = try await engine.call("footage.estimate", ["provider": AppSettings.shared.aiProvider], as: FootageEstimate.self)
                guard self.engine === engine, footageMapBlocker == nil else { return }
                if estimate.screencasts == 0 {
                    errorMessage = FootageText.nothingToMap
                } else {
                    footageQuestion = estimate
                }
            } catch {
                if self.engine === engine { errorMessage = "Could not estimate the footage map: \(error)" }
            }
        }
    }

    @discardableResult
    func startFootageMap(_ estimate: FootageEstimate) -> String? {
        footageQuestion = nil
        if let blocker = footageMapBlocker { return blocker }
        guard let engine else { return "Wait for the current task to finish." }
        errorMessage = nil
        footageOutcome = nil
        footageRun = FootageRun(mediaIDs: Set(estimate.files.map(\.mediaId)), total: estimate.stretches,
                                costUsd: estimate.costUsd.map { _ in 0 })
        footageMapWait = Task {
            defer {
                if self.engine === engine {
                    footageRun = nil
                    footageMapWait = nil
                    scheduleBrollWork()
                }
            }
            guard await beginBrollMutation(engine) else { return }
            defer { endBrollMutation(engine) }
            footageMapWait = nil
            footageRun?.startedAt = Date()
            let settings = AppSettings.shared
            var params = Self.footageMapParams(provider: estimate.provider,
                                               executable: settings.aiProvider == estimate.provider ? settings.aiExecutable : "")
            params["media_ids"] = estimate.files.map(\.mediaId)
            params["stretches"] = estimate.stretches
            var result: FootageMapResult?
            var failure: Error?
            do {
                result = try await engine.call("footage.map", params, as: FootageMapResult.self)
            } catch { failure = error }
            guard self.engine === engine, let run = footageRun else { return }
            await refreshBroll()
            guard self.engine === engine else { return }
            if let result {
                if let error = result.error {
                    footageOutcome = ChatJobOutcome(ok: false, text: error)
                    toast = Toast(kind: .error, title: "Footage mapping stopped",
                                  detail: "\(error.hasSuffix(".") ? String(error.dropLast()) : error). \(run.saved); press Map footage to continue.",
                                  sticky: true)
                } else {
                    let mapped = result.files.filter { run.mediaIDs.contains($0.mediaId) && $0.state == "mapped" }.count
                    footageOutcome = ChatJobOutcome(ok: true, text: "Footage mapped")
                    toast = Toast(kind: .success, title: "Footage mapped",
                                  detail: ([FootageText.screencasts(mapped), FootageText.took(result.elapsedS)]
                                      + (result.costUsd.map { [FootageText.cost($0)] } ?? [])).joined(separator: ", "),
                                  sticky: true)
                }
            } else if (failure as? RpcError)?.code == -32004 {
                footageOutcome = ChatJobOutcome(ok: false, text: "Footage mapping cancelled")
                toast = Toast(kind: .success, title: "Footage mapping cancelled", detail: "\(run.saved). Press Map footage to continue.")
            } else if let failure {
                let text = "Could not map footage: \(failure)"
                footageOutcome = ChatJobOutcome(ok: false, text: text)
                reportJobFailure(text)
            }
        }
        return nil
    }

    func cancelFootageMap() {
        guard footageMapping else { return }
        if let footageMapWait { footageMapWait.cancel() } else { engine?.cancel() }
    }

    func receiveFootageProgress(_ event: FootageProgress) {
        guard footageRun != nil else { return }
        footageRun?.done = event.stretchesDone
        footageRun?.total = event.stretchesTotal
        footageRun?.costUsd = event.costUsd
        if let index = mediaEntries.firstIndex(where: { $0.id == event.mediaId }) {
            mediaEntries[index].footageMap = FootageMapState(state: event.doneS >= event.durationS - 0.01 ? "mapped" : "partial",
                                                             doneS: event.doneS)
        }
    }
}
