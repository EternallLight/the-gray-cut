import SwiftUI

struct ShortFill: Decodable, Equatable {
    let status: String
    let clips: Int
    let cost: ShortsCost
    let error: String?
}

struct ShortBuilt: Decodable, Equatable {
    let sequence: String
    let fill: ShortFill?
    var camera: ShortCamera? = nil

    var totalCost: ShortsCost? {
        guard let fill = fill?.cost else { return nil }
        guard let camera = camera?.cost else { return fill }
        if let a = fill.usd, let b = camera.usd { return ShortsCost(usd: a + b) }
        if let a = fill.inputTokens, let b = camera.inputTokens {
            return ShortsCost(inputTokens: a + b, outputTokens: fill.outputTokens.flatMap { x in camera.outputTokens.map { x + $0 } })
        }
        return fill
    }
}

enum ShortBuildRow: Equatable {
    case waiting, making, filling, framing, built(String), faceOnly(String), notBuilt(String)

    var stepsDone: Int {
        switch self {
        case .waiting, .making: return 0
        case .filling: return 1
        case .framing: return 2
        case .built, .faceOnly, .notBuilt: return ShortsBuilder.stepsPerShort
        }
    }
}

struct ShortFillReply: Decodable {
    let sequence: String
    let built: ShortBuilt
}

struct ShortFillStep: Decodable {
    let sequence: String
    let step: String
}

@MainActor
protocol ShortsBuildSteps: AnyObject {
    func shortsBlocker() async -> String?
    func createShort(_ ideaID: String, layout: ShortsLayout) async throws -> String
    func fillShort(_ sequenceID: String) async -> ChatJobOutcome
    func stopShortFills() async
}

@MainActor
final class ShortsBuilder: ObservableObject {
    @Published private(set) var running = false
    @Published private(set) var rows: [String: ShortBuildRow] = [:]
    @Published private(set) var order: [String] = []
    @Published private(set) var stopRequested = false
    @Published private(set) var building: Set<String> = []
    private(set) var shorts: [String: String] = [:]
    private var queue: ArraySlice<String> = []
    private weak var steps: ShortsBuildSteps?
    private var stopTask: Task<Void, Never>?
    nonisolated static let stepsPerShort = 3
    nonisolated static let parallel = 3

    var progress: Double {
        guard !order.isEmpty else { return 0 }
        return Double(order.reduce(0) { $0 + (rows[$1]?.stepsDone ?? 0) }) / Double(order.count * Self.stepsPerShort)
    }

    func stop() {
        guard running, !stopRequested else { return }
        stopRequested = true
        skip(order.filter { rows[$0] == .waiting }, "Stopped before this short.")
        let steps = self.steps
        stopTask = Task {
            guard !Task.isCancelled else { return }
            await steps?.stopShortFills()
        }
    }

    func cancelStopRequest() { stopTask?.cancel() }

    func clearResults() {
        guard !running else { return }
        order = []
        rows = [:]
        shorts = [:]
    }

    func run(_ ideaIDs: [String], layout: ShortsLayout = .faceCard, steps: ShortsBuildSteps) async {
        guard !running, !ideaIDs.isEmpty else { return }
        running = true
        order = ideaIDs
        rows = Dictionary(uniqueKeysWithValues: ideaIDs.map { ($0, .waiting) })
        shorts = [:]
        building = []
        stopRequested = false
        self.steps = steps
        if let reason = await steps.shortsBlocker() {
            skip(ideaIDs, reason)
        } else if !Task.isCancelled {
            queue = ideaIDs[...]
            await withTaskGroup(of: Void.self) { group in
                for _ in 0..<min(Self.parallel, ideaIDs.count) {
                    group.addTask { @MainActor in
                        while !Task.isCancelled, !self.stopRequested, let id = self.queue.popFirst() {
                            await self.buildOne(id, layout: layout, steps: steps)
                        }
                    }
                }
            }
        }
        await stopTask?.value
        stopTask = nil
        queue = []
        self.steps = nil
        running = false
    }

    private func buildOne(_ id: String, layout: ShortsLayout, steps: ShortsBuildSteps) async {
        guard !Task.isCancelled, !stopRequested else { return }
        rows[id] = .making
        let short: String
        do { short = try await steps.createShort(id, layout: layout) } catch {
            rows[id] = .notBuilt(String(describing: error))
            return
        }
        shorts[id] = short
        if stopRequested || Task.isCancelled {
            rows[id] = .faceOnly("Stopped before its Fill.")
            return
        }
        rows[id] = .filling
        building.insert(short)
        let outcome = await steps.fillShort(short)
        building.remove(short)
        rows[id] = outcome.ok ? .built(outcome.text) : .faceOnly(outcome.text)
    }

    func framing(sequence: String) {
        guard let id = ideaID(for: sequence), rows[id] == .filling else { return }
        rows[id] = .framing
    }

    func ideaID(for sequence: String) -> String? { shorts.first(where: { $0.value == sequence })?.key }

    static func faceOnlyText(_ fill: ShortFill?) -> String {
        switch fill?.status {
        case nil: return "Face only: the Fill run did not finish."
        case "nothing": return "Face only: the AI placed no screencast."
        case "cancelled": return "Face only: the Fill run was cancelled."
        default: return "Face only: \(fill?.error ?? "the Fill run failed.")"
        }
    }

    static func outcome(_ built: ShortBuilt) -> ChatJobOutcome {
        built.fill?.status == "placed" ? ChatJobOutcome(ok: true, text: "Done") : ChatJobOutcome(ok: false, text: faceOnlyText(built.fill))
    }

    static func buildLine(provider: String) -> String {
        "Build creates tall sequences for new ideas, then runs Fill and frames screencasts for up to three shorts at a time. Fill and camera are paid runs with \(provider). The cost shows on each row."
    }

    static func buildingLine(order: [String], rows: [String: ShortBuildRow]) -> String {
        let states = order.compactMap { rows[$0] }
        let done = states.filter { $0.stepsDone == stepsPerShort }.count
        let active = states.filter { [.making, .filling, .framing].contains($0) }.count
        return "Building \(order.count) \(order.count == 1 ? "short" : "shorts"): \(done) done, \(active) running…"
    }

    private func skip(_ ids: [String], _ reason: String) {
        for id in ids { rows[id] = .notBuilt(reason) }
    }

    static func rowText(_ idea: ShortIdea, row: ShortBuildRow?) -> (title: String, detail: String?) {
        switch row {
        case .waiting: return ("Waiting", nil)
        case .making: return ("Making…", nil)
        case .filling: return ("Filling…", nil)
        case .framing: return ("Framing…", nil)
        case .faceOnly(let reason): return ("Face only", reason)
        case .notBuilt(let reason): return ("Not built", reason)
        case .built, nil: break
        }
        guard let built = idea.built else { return (row == nil ? "" : "Built", nil) }
        guard idea.finished, let fill = built.fill else { return ("Face only", faceOnlyText(built.fill)) }
        let count = "\(fill.clips) \(fill.clips == 1 ? "screencast" : "screencasts")"
        return ("Built", [count, amount(fill.cost), built.camera.map(cameraPart)].compactMap { $0 }.joined(separator: " · "))
    }

    static func dollars(_ usd: Double) -> String { usd < 0.001 ? "under $0.001" : String(format: "$%.3f", usd) }

    static func tokens(_ cost: ShortsCost) -> String? {
        cost.inputTokens.map { "\(($0 + (cost.outputTokens ?? 0)).formatted(.number.locale(Locale(identifier: "en_US")))) tokens" }
    }

    private static func amount(_ cost: ShortsCost) -> String? { cost.usd.map(dollars) ?? tokens(cost) }

    private static func cameraPart(_ camera: ShortCamera) -> String {
        guard camera.status == "framed" else { return ShortCamera.text(camera) }
        return [ShortCamera.text(camera), amount(camera.cost)].compactMap { $0 }.joined(separator: " ")
    }

    static func buildCostLine(_ costs: [ShortsCost], model: String) -> String? {
        guard !costs.isEmpty else { return nil }
        let count = "\(costs.count) \(costs.count == 1 ? "short" : "shorts") · \(model)"
        let usd = costs.compactMap(\.usd)
        if usd.count == costs.count { return "This build: \(dollars(usd.reduce(0, +))) · \(count)" }
        if costs.allSatisfy({ $0.inputTokens != nil }),
           let total = tokens(ShortsCost(inputTokens: costs.compactMap(\.inputTokens).reduce(0, +),
                                         outputTokens: costs.compactMap(\.outputTokens).reduce(0, +))) {
            return "This build: \(total) · cost unavailable · \(count)"
        }
        return "This build: cost unavailable · \(count)"
    }
}

extension AppModel: ShortsBuildSteps {
    func shortsBlocker() async -> String? {
        let deadline = Date().addingTimeInterval(120)
        while !Task.isCancelled, !shortsBuilder.stopRequested, shortsStartBlocker != nil, Date() < deadline {
            try? await Task.sleep(nanoseconds: 200_000_000)
        }
        if Task.isCancelled || shortsBuilder.stopRequested { return "Stopped before this short." }
        if let blocker = shortsStartBlocker { return blocker }
        if AppSettings.shared.aiModel.isEmpty { return "Choose an AI model in Settings first." }
        guard let engine else { return nil }
        do { try await copyAIContext(using: engine) } catch { return "Could not add the AI context files: \(error)" }
        return nil
    }

    func createShort(_ ideaID: String, layout: ShortsLayout) async throws -> String {
        if let sequence = shortsFinder.ideas.first(where: { $0.id == ideaID })?.built?.sequence { return sequence }
        guard let engine else { throw AppError("The project is not open.") }
        let created = try await engine.call("shorts.create", ["idea_id": ideaID, "layout": layout.rawValue], as: SequenceCreated.self)
        guard self.engine === engine, !Task.isCancelled else { throw CancellationError() }
        if !sequences.contains(where: { $0.id == created.sequence.id }) { sequences.append(created.sequence) }
        shortsFinder.updateBuilt(ShortBuilt(sequence: created.sequence.id, fill: nil), ideaID: ideaID)
        return created.sequence.id
    }

    func fillShort(_ id: String) async -> ChatJobOutcome {
        guard let engine else { return ChatJobOutcome(ok: false, text: "The project is not open.") }
        defer { if self.engine === engine { sequenceSnapshots[id] = nil } }
        guard readyScreencastCount > 0 else {
            return ChatJobOutcome(ok: false, text: noReadyScreencastText)
        }
        guard !AppSettings.shared.aiModel.isEmpty else { return ChatJobOutcome(ok: false, text: "Choose an AI model in Settings first.") }
        var params = aiProviderParams()
        params["sequence"] = id
        params["timeout"] = AppSettings.shared.aiMinutes * 60
        let started = Date()
        do {
            let reply = try await engine.fillShort(params)
            guard self.engine === engine, !Task.isCancelled else { throw CancellationError() }
            if let ideaID = shortsBuilder.ideaID(for: id) { shortsFinder.updateBuilt(reply.built, ideaID: ideaID) }
            NSLog("short build %@ %.1f s", id, Date().timeIntervalSince(started))
            return ShortsBuilder.outcome(reply.built)
        } catch {
            return ChatJobOutcome(ok: false, text: "\(error)")
        }
    }

    func stopShortFills() async { _ = try? await engine?.call("shorts.fill.cancel", [:]) }

    func buildTickedShorts(layout: ShortsLayout = .faceCard, steps: ShortsBuildSteps? = nil) {
        let ids = shortsFinder.selectedForBuild(excluding: activeSequenceID).map(\.id)
        guard !ids.isEmpty, shortsBuildTask == nil, !shortsBuilder.running, !shortsFinder.running else { return }
        errorMessage = nil
        let engine = self.engine
        shortsFinder.invalidateLoads()
        shortsBuildTask = Task {
            defer {
                if Task.isCancelled { shortsBuilder.clearResults() }
                shortsBuildTask = nil
            }
            guard !Task.isCancelled else { return }
            let started = Date()
            await shortsBuilder.run(ids, layout: layout, steps: steps ?? self)
            guard self.engine === engine, !Task.isCancelled else { return }
            NSLog("build of %d shorts %.1f s", ids.count, Date().timeIntervalSince(started))
            finishShortsBuild()
        }
    }

    private func finishShortsBuild() {
        let builder = shortsBuilder
        shortsFinder.ticked.subtract(shortsFinder.ideas.filter(\.finished).map(\.id))
        let titles = shortsFinder.ideas.filter { builder.order.contains($0.id) }
            .map { ShortsBuilder.rowText($0, row: builder.rows[$0.id]).title }
        if !builder.shorts.isEmpty, titles.count == builder.order.count, titles.allSatisfy({ $0 == "Built" }) {
            let count = builder.shorts.count
            toast = Toast(kind: .success, title: "Built \(count) \(count == 1 ? "short" : "shorts").")
        } else {
            showShortsSheet = true
        }
    }
}
