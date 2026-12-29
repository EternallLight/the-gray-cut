import SwiftUI

struct ShortsCost: Decodable, Equatable {
    var usd: Double?
    var inputTokens: Int?
    var outputTokens: Int?
}

struct ShortsRun: Decodable {
    let provider: String
    let model: String
    let at: String
    let cost: ShortsCost
}

struct ShortIdea: Decodable, Identifiable {
    struct Piece: Decodable { let text: String }
    let id: String
    let title: String
    let hook: String
    let seconds: Double
    let pieces: [Piece]
    let older: Bool
    var built: ShortBuilt?

    var finished: Bool { built?.fill?.status == "placed" }
}

struct ShortsReply: Decodable {
    let ideas: [ShortIdea]
    var lastRun: ShortsRun?
}

@MainActor
final class ShortsFinder: ObservableObject {
    @Published var ideas: [ShortIdea] = []
    @Published var lastRun: ShortsRun?
    @Published var running = false
    @Published var startedAt: Date?
    @Published var error: String?
    @Published var notes = ""
    @Published var ticked: Set<String> = []
    private var loadGeneration = 0

    func invalidateLoads() { loadGeneration += 1 }

    func reset() {
        invalidateLoads()
        ideas = []
        lastRun = nil
        running = false
        startedAt = nil
        error = nil
        ticked = []
    }

    func updateBuilt(_ built: ShortBuilt, ideaID: String) {
        if let index = ideas.firstIndex(where: { $0.id == ideaID }) { ideas[index].built = built }
    }

    func load(engine: EngineClient?) async {
        guard let engine else { return }
        invalidateLoads()
        let generation = loadGeneration
        do {
            let reply = try await engine.call("shorts.ideas", as: ShortsReply.self)
            guard generation == loadGeneration, !Task.isCancelled else { return }
            adopt(reply)
            error = nil
        } catch {
            guard generation == loadGeneration, !Task.isCancelled else { return }
            ideas = []; lastRun = nil; ticked = []; self.error = String(describing: error)
        }
    }

    func find(engine: EngineClient?, params: [String: Any]) async {
        guard let engine, !running else { return }
        invalidateLoads()
        let generation = loadGeneration
        running = true
        startedAt = Date()
        error = nil
        defer { if generation == loadGeneration { running = false; startedAt = nil } }
        do {
            let reply = try await engine.call("shorts.find", params.merging(["notes": notes]) { $1 }, as: ShortsReply.self)
            if generation == loadGeneration, !Task.isCancelled { adopt(reply) }
        } catch let failure as RpcError where failure.code == -32004 {
        } catch {
            if generation == loadGeneration, !Task.isCancelled { self.error = String(describing: error) }
        }
    }

    func cancel(engine: EngineClient?) { engine?.cancel() }

    func selectedForBuild(excluding sequence: String) -> [ShortIdea] {
        ideas.filter { ticked.contains($0.id) && !$0.finished && $0.built?.sequence != sequence }
    }

    private func adopt(_ reply: ShortsReply) {
        ideas = reply.ideas
        lastRun = reply.lastRun
        ticked.formIntersection(reply.ideas.map(\.id))
    }

    static func blocker(width: Int, height: Int, hasTakes: Bool) -> String? {
        if width <= height { return "Open a wide sequence to find new ideas." }
        return hasTakes ? nil : "Find shorts needs a wide sequence with talking-head takes."
    }

    static func costLine(_ run: ShortsRun) -> String {
        if let usd = run.cost.usd {
            return "Last run: \(ShortsBuilder.dollars(usd)) · \(run.model)"
        }
        if let tokens = ShortsBuilder.tokens(run.cost) { return "Last run: \(tokens) · cost unavailable · \(run.model)" }
        return "Last run: cost unavailable · \(run.model)"
    }
}

struct ShortsToolbarButton: View {
    @EnvironmentObject private var model: AppModel
    @ObservedObject var finder: ShortsFinder
    @ObservedObject var builder: ShortsBuilder

    private var allowed: Bool { model.cutBuilt && model.timeline != nil }

    var body: some View {
        ToolbarButton(symbol: "rectangle.portrait.on.rectangle.portrait", title: "Find shorts", busy: finder.running || builder.running) {
            model.showShortsSheet = true
        }
        .disabled(!allowed && !finder.running && !builder.running)
        .help(allowed || finder.running || builder.running ? "Find ideas for vertical shorts and follow their Build"
              : "Open a project with a cut to find shorts")
        .layoutPriority(-1)
    }
}

struct ShortsSheet: View {
    @EnvironmentObject private var model: AppModel
    @ObservedObject var finder: ShortsFinder
    @ObservedObject var builder: ShortsBuilder
    @Environment(\.dismiss) private var dismiss
    @State private var selectedLayout: ShortsLayout = .faceCard

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            header
            TextField("Direction for the AI, optional (for example: more about Codex, nothing about pricing)",
                      text: $finder.notes, axis: .vertical)
                .lineLimit(2...4).textFieldStyle(.plain).font(.system(size: 12.5))
                .padding(8).gcInset(radius: 6).disabled(finder.running || builder.running || findBlocker != nil)
            startRow
            if let error = finder.error { GCNotice(error) }
            list
            layoutPicker
            if buildable > 0 && idle {
                Text(buildLine).font(.system(size: 12)).foregroundColor(GC.muted).fixedSize(horizontal: false, vertical: true)
            }
            HStack {
                if let line = costLine {
                    Text(line).font(.system(size: 12)).foregroundColor(GC.muted).lineLimit(1)
                }
                Spacer()
                Button(builder.running ? "Building…" : buildable == 1 ? "Build 1 short" : "Build \(buildable) shorts") {
                    model.buildTickedShorts(layout: selectedLayout)
                }
                .buttonStyle(GCButtonStyle(variant: .primary))
                .disabled(buildable == 0 || !idle || model.shortsStartBlocker != nil)
                .help(model.shortsStartBlocker ?? "")
                Button("Done") { dismiss() }.keyboardShortcut(.cancelAction).disabled(finder.running)
            }
        }
        .padding(24).frame(width: 720, height: 720).foregroundColor(GC.text).background(GC.surface)
        .buttonStyle(GCButtonStyle())
        .interactiveDismissDisabled(finder.running)
        .task { if !finder.running && !builder.running { await finder.load(engine: model.engine) } }
    }

    private var header: some View {
        HStack(alignment: .top) {
            VStack(alignment: .leading, spacing: 5) {
                Text("Find shorts").font(.system(size: 18, weight: .bold))
                Text(tall ? "Ideas for vertical shorts found in a wide sequence of this project"
                     : "Ideas for vertical shorts from this sequence's narration").font(.system(size: 13)).foregroundColor(GC.muted)
            }
            Spacer()
            if !finder.running {
                Button { dismiss() } label: {
                    Image(systemName: "xmark").font(.system(size: 12)).foregroundColor(GC.text2)
                        .frame(width: 26, height: 26).contentShape(Rectangle())
                }.buttonStyle(.plain).help("Close Find shorts").accessibilityLabel("Close Find shorts")
            }
        }
    }

    private var providerLine: String {
        let settings = AppSettings.shared
        return "\(settings.aiProvider == "codex" ? "Codex" : "Claude Code") · \(settings.aiModel)"
    }

    private var paidLine: String { "This is a paid run with \(providerLine). The cost shows after it finishes." }

    private var buildLine: String { ShortsBuilder.buildLine(provider: providerLine) }

    private var idle: Bool { !finder.running && !builder.running }

    private var tall: Bool { model.timeline.map { $0.sequenceFormat.width <= $0.sequenceFormat.height } ?? false }

    private var findBlocker: String? {
        model.timeline.map {
            ShortsFinder.blocker(width: $0.sequenceFormat.width, height: $0.sequenceFormat.height,
                                 hasTakes: $0.segments.contains { $0.kind != "external" })
        } ?? "Wait for the project to open."
    }

    private var buildable: Int { finder.selectedForBuild(excluding: model.activeSequenceID).count }

    private var layoutPicker: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(alignment: .firstTextBaseline, spacing: 10) {
                Text("Layout").font(.system(size: 13, weight: .semibold))
                Text("New shorts use this layout. Existing shorts keep theirs.")
                    .font(.system(size: 12)).foregroundColor(GC.muted)
            }
            HStack(spacing: 8) {
                ForEach([ShortsLayout.talkingHeadBelow, .faceCard, .wideSlice, .headless], id: \.self) { layout in
                    layoutTile(layout)
                }
            }
        }
        .disabled(!idle)
    }

    private func layoutTile(_ layout: ShortsLayout) -> some View {
        let selected = layout == selectedLayout
        let shape = RoundedRectangle(cornerRadius: 8)
        return Button { selectedLayout = layout } label: {
            HStack(spacing: 10) {
                ShortsLayoutThumbnail(layout: layout)
                VStack(alignment: .leading, spacing: 2) {
                    Text(layout.displayName).font(.system(size: 12.5, weight: .semibold))
                    Text(layout.pickerHint).font(.system(size: 11)).foregroundColor(GC.muted)
                }
                .fixedSize(horizontal: false, vertical: true)
            }
            .padding(8)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(selected ? GC.accent.opacity(0.12) : GC.fieldInset, in: shape)
            .overlay(shape.strokeBorder(selected ? GC.accent : GC.border, lineWidth: selected ? 1.5 : 1))
            .contentShape(shape)
        }
        .buttonStyle(.plain)
        .accessibilityLabel(layout.displayName)
        .accessibilityHint(layout.pickerHint)
        .accessibilityAddTraits(selected ? .isSelected : [])
    }

    private var costLine: String? {
        if idle, !builder.order.isEmpty {
            let costs = finder.ideas.filter { builder.order.contains($0.id) }.compactMap { $0.built?.totalCost }
            if let line = ShortsBuilder.buildCostLine(costs, model: AppSettings.shared.aiModel) { return line }
        }
        return finder.lastRun.map(ShortsFinder.costLine)
    }

    @ViewBuilder private var startRow: some View {
        if builder.running {
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 12) {
                    ProgressView().controlSize(.small)
                    Text(buildingLine).font(.system(size: 12.5)).lineLimit(1).truncationMode(.middle)
                    Spacer()
                    Button(builder.stopRequested ? "Stopping…" : "Stop") { builder.stop() }
                        .buttonStyle(GCButtonStyle(variant: .sm)).disabled(builder.stopRequested)
                        .help("Stops every short still building. Shorts already built stay built.")
                }
                ProgressView(value: builder.progress).progressViewStyle(.linear).tint(GC.accent)
                    .accessibilityLabel("Build progress")
            }
        } else {
            HStack(spacing: 12) {
                if finder.running {
                    ProgressView().controlSize(.small)
                    TimelineView(.periodic(from: .now, by: 1)) { context in
                        Text("Reading the narration and choosing ideas… \(AppModel.clock(context.date.timeIntervalSince(finder.startedAt ?? context.date)))")
                            .font(.system(size: 12.5).monospacedDigit())
                    }
                    Spacer()
                    Button("Cancel") { finder.cancel(engine: model.engine) }.buttonStyle(GCButtonStyle(variant: .sm))
                } else {
                    Button(finder.ideas.isEmpty ? "Find shorts" : "Find again") {
                        model.errorMessage = nil
                        Task { await finder.find(engine: model.engine, params: model.aiProviderParams()) }
                    }
                    .buttonStyle(GCButtonStyle(variant: buildable > 0 ? .regular : .primary))
                    .disabled(findBlocker != nil)
                    Text(findBlocker ?? paidLine).font(.system(size: 12)).foregroundColor(GC.muted).lineLimit(1).truncationMode(.middle)
                }
            }
        }
    }

    private var buildingLine: String { ShortsBuilder.buildingLine(order: builder.order, rows: builder.rows) }

    private var list: some View {
        ScrollView {
            if finder.ideas.isEmpty {
                Text("No ideas yet. Find shorts reads the narration of this sequence and suggests up to eight shorts.")
                    .font(.system(size: 13)).foregroundColor(GC.muted).multilineTextAlignment(.center)
                    .frame(maxWidth: 380).frame(maxWidth: .infinity).padding(.top, 160)
            } else {
                VStack(spacing: 0) {
                    ForEach(finder.ideas) { idea in
                        row(idea)
                        if idea.id != finder.ideas.last?.id { Rectangle().fill(GC.border).frame(height: 0.5) }
                    }
                }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity).gcInset(radius: 6)
    }

    private func row(_ idea: ShortIdea) -> some View {
        let state = ShortsBuilder.rowText(idea, row: builder.rows[idea.id])
        let isOpen = idea.built?.sequence == model.activeSequenceID
        return HStack(alignment: .top, spacing: 10) {
            Toggle("", isOn: Binding(get: { finder.ticked.contains(idea.id) },
                                     set: { if $0 { finder.ticked.insert(idea.id) } else { finder.ticked.remove(idea.id) } }))
                .toggleStyle(.checkbox).labelsHidden().disabled(finder.running || builder.running || idea.finished || isOpen)
                .help(isOpen && !idea.finished ? "Switch sequences to rebuild this short." : "")
            VStack(alignment: .leading, spacing: 4) {
                HStack(spacing: 6) {
                    Text(idea.title).font(.system(size: 14, weight: .semibold)).lineLimit(1)
                    if idea.older {
                        Text("From an older cut").font(.system(size: 11, weight: .medium)).foregroundColor(GC.accent)
                            .padding(.horizontal, 6).padding(.vertical, 2)
                            .background(Capsule().fill(GC.accent.opacity(0.15)))
                    }
                }
                Text(idea.hook).font(.system(size: 13)).foregroundColor(GC.muted).lineLimit(2)
                ForEach(Array(idea.pieces.enumerated()), id: \.offset) { index, piece in
                    if index > 0 { Text("…").font(.system(size: 12.5)).foregroundColor(GC.dim) }
                    Text(piece.text).font(.system(size: 12.5)).lineLimit(4)
                }
                if let detail = state.detail {
                    Text(detail).font(.system(size: 12)).textSelection(.enabled)
                        .foregroundColor(state.title == "Built" ? GC.muted : GC.danger)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            VStack(alignment: .trailing, spacing: 4) {
                Text(AppModel.clock(idea.seconds)).font(.system(size: 12.5).monospacedDigit()).foregroundColor(GC.muted)
                if let sequence = idea.built?.sequence {
                    let layout = model.sequences.first { $0.id == sequence }?.shortsLayout ?? .faceCard
                    Text(layout.displayName).font(.system(size: 12)).foregroundColor(GC.muted)
                }
                status(idea, state.title)
            }
            .frame(width: 120, alignment: .topTrailing)
        }
        .padding(12)
    }

    @ViewBuilder private func status(_ idea: ShortIdea, _ title: String) -> some View {
        HStack(spacing: 6) {
            if title == "Making…" || title == "Filling…" || title == "Framing…" { ProgressView().controlSize(.mini) }
            if !title.isEmpty {
                Text(title).font(.system(size: 12, weight: title == "Built" ? .medium : .regular))
                    .foregroundColor(title == "Built" ? GC.text : title == "Face only" ? GC.accent : title == "Waiting" ? GC.dim : GC.muted)
            }
            if let sequence = idea.built?.sequence, title == "Built" || title == "Face only" {
                Button("Open") {
                    model.showShortsSheet = false
                    Task { await model.openSequenceTab(sequence) }
                }
                .buttonStyle(.link).font(.system(size: 12)).disabled(finder.running)
            }
        }
    }
}

private extension ShortsLayout {
    var displayName: String {
        switch self {
        case .talkingHeadBelow: "Talking Head Below"
        case .faceCard: "Face Card"
        case .wideSlice: "Wide Slice"
        case .headless: "Headless"
        }
    }

    var pickerHint: String {
        switch self {
        case .talkingHeadBelow: "Screen on top, you below"
        case .faceCard: "Full screen, card top right"
        case .wideSlice: "Square screen crop, card top right"
        case .headless: "Voice and captions, no face"
        }
    }
}

private struct ShortsLayoutThumbnail: View {
    let layout: ShortsLayout

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: 4)
        Canvas { context, size in
            let screen = tallRect(layout.screencastArea, size)
            context.fill(Path(screen), with: .linearGradient(Gradient(colors: [GC.screencast, Color(red: 0.12, green: 0.44, blue: 0.48)]),
                                                           startPoint: screen.origin, endPoint: CGPoint(x: screen.maxX, y: screen.maxY)))
            if let head = layout.stackedHeadArea {
                let area = tallRect(head, size)
                let card = layout != .talkingHeadBelow
                let frame = Path(roundedRect: area, cornerRadius: card ? 2 : 0)
                context.fill(frame, with: .color(Color(red: 0.18, green: 0.29, blue: 0.17)))
                if card { context.stroke(frame, with: .color(.white.opacity(0.55)), lineWidth: 0.7) }
                let faceSize = area.height * 0.28
                let face = CGRect(x: area.midX - faceSize / 2, y: area.minY + area.height * 0.25, width: faceSize, height: faceSize)
                let shoulders = CGRect(x: area.midX - faceSize, y: area.minY + area.height * 0.61, width: faceSize * 2, height: faceSize)
                context.fill(Path(ellipseIn: face), with: .color(GC.talkingHead))
                context.fill(Path(roundedRect: shoulders, cornerRadius: faceSize / 2), with: .color(GC.talkingHead))
            }
            let centre = tallPoint(CGPoint(x: tallCaptionCentre.x, y: layout.captionSeamY ?? tallCaptionCentre.y), size)
            let caption = CGRect(x: centre.x - 11, y: centre.y - 1.5, width: 22, height: 3)
            let bar = Path(roundedRect: caption, cornerRadius: 1)
            context.fill(bar, with: .color(.white))
            context.clip(to: bar)
            context.fill(Path(CGRect(origin: caption.origin, size: CGSize(width: 8, height: caption.height))),
                         with: .color(GC.accent))
        }
        .frame(width: 36, height: 64)
        .background(LinearGradient(colors: [Color(red: 0.40, green: 0.24, blue: 0.58), .black, Color(red: 0.58, green: 0.29, blue: 0.12)],
                                   startPoint: .topTrailing, endPoint: .bottomLeading))
        .clipShape(shape)
        .overlay(shape.strokeBorder(GC.border, lineWidth: 1))
        .accessibilityHidden(true)
    }
}
