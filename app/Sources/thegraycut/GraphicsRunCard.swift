import AppKit
import SwiftUI

enum GraphicsPrimary { case generate, renderAll }

struct GraphicsCardModel: Equatable {
    var title: String?
    var subtitle: String?
    let primary: GraphicsPrimary
    let blocker: String?
    let caption: String
    var progress: Double?
}

func graphicsCardModel(rows: [GraphicsListRow], generateBlocker: String?, renderBlocker: String?, awaitsCut: Bool, oldFlow: Bool) -> GraphicsCardModel {
    if oldFlow {
        return GraphicsCardModel(primary: .renderAll, blocker: renderBlocker,
                                 caption: "This video uses visual-plan.md. Render All times, renders and places its scenes.")
    }
    if awaitsCut {
        return GraphicsCardModel(primary: .generate, blocker: generateBlocker ?? "Build the cut first.",
                                 caption: "Build the cut first. Generate times the scenes to the real voice.")
    }
    guard !rows.isEmpty else {
        return GraphicsCardModel(primary: .generate, blocker: generateBlocker,
                                 caption: "Writes the brief, builds every scene and puts drafts on the timeline. About an hour.")
    }
    let total = rows.count
    func count(_ label: String) -> Int { rows.filter { $0.label == label }.count }
    let built = rows.filter { !graphicsUnbuiltLabels.contains($0.label) }.count
    if built < total {
        return GraphicsCardModel(title: "\(built) of \(total) built", primary: .generate, blocker: generateBlocker,
                                 caption: "Generate builds the rest and puts drafts on the timeline.", progress: Double(built) / Double(total))
    }
    if count("Missing") == total {
        return GraphicsCardModel(title: "\(total) scenes built", primary: .generate, blocker: generateBlocker,
                                 caption: "Generate puts drafts on the timeline.")
    }
    if count("Draft") == total {
        return GraphicsCardModel(title: "\(total) drafts ready", subtitle: "Quarter-size drafts on the Graphics track", primary: .renderAll,
                                 blocker: renderBlocker, caption: "\(total) to render")
    }
    let rendered = count("Rendered")
    let counts = [("Changed", "changed"), ("Draft", "drafts"), ("Missing", "missing")].compactMap { label, word in
        count(label) > 0 ? "\(count(label)) \(word)" : nil
    }
    return GraphicsCardModel(title: "\(rendered) of \(total) rendered", subtitle: counts.isEmpty ? nil : counts.joined(separator: " · "),
                             primary: .renderAll, blocker: renderBlocker,
                             caption: rendered == total ? "Every scene is rendered" : "\(total - rendered) to render",
                             progress: Double(rendered) / Double(total))
}

struct GraphicsMenuItem {
    let title: String
    let blocker: String?
    let run: () -> Void
}

extension AppModel {
    var graphicsMenuItems: [[GraphicsMenuItem]] {
        [[GraphicsMenuItem(title: "Generate Motion Graphics", blocker: generateBlocker) { self.startGenerate() },
          GraphicsMenuItem(title: "Write brief only", blocker: briefBlocker) { self.writeMotionGraphicsBrief() },
          GraphicsMenuItem(title: "Import motion graphics…",
                           blocker: importMotionGraphicsBlocker ?? (canEditTimeline ? nil : "Wait for the current task to finish.")) {
              self.chooseMotionGraphics()
          }],
         [GraphicsMenuItem(title: "Open brief in Finder", blocker: briefInfo == nil ? "No brief yet." : nil) {
             if let url = self.briefInfo?.url { NSWorkspace.shared.activateFileViewerSelecting([url]) }
         }]]
    }

    func graphicsButtons(_ run: GraphicsRun) -> [(String, () -> Void)] {
        let drop: () -> Void = { self.cancelGraphicsRun() }
        let place: () -> Void = { Task { await self.placeGraphics(byHand: true) } }
        switch run.state {
        case .preparing, .rendering, .waiting: return [("Cancel", drop)]
        case .ready: return [("Discard", drop), ("Place on Timeline", place)]
        case .couldNotPlace: return [("Discard", drop), ("Try Again", place)]
        case .failed(_, _, let showLog): return (showLog ? [("Show Log", { NSWorkspace.shared.open(run.log) })] : []) + [("Dismiss", drop)]
        case .placing: return []
        }
    }
}

func graphicsBuildRows(_ rows: [GraphicsListRow], run: GraphicsRun?) -> [GraphicsListRow] {
    guard let run, run.building, let generate = run.generate else { return rows }
    return rows.map { row in
        guard graphicsUnbuiltLabels.contains(row.label) else { return row }
        var row = row
        row.label = generate.built.contains(row.id) ? "Built" : "Waiting"
        return row
    }
}

extension GraphicsRun {
    var isWorking: Bool {
        switch state {
        case .preparing, .rendering, .waiting, .placing: return true
        case .ready, .couldNotPlace, .failed: return false
        }
    }

    var fraction: Double? {
        if generate != nil { return generateFraction }
        guard case .rendering(let finished, let toRender, _, _, _) = state else { return nil }
        return Double(finished) / Double(max(toRender, 1))
    }

    var generateFraction: Double {
        guard let generate else { return 0 }
        let inner = switch (generate.stage, state) {
        case (.building, _) where generate.total > 0: Double(generate.built.count) / Double(generate.total)
        case (.previews, .rendering(let finished, let toRender, _, _, _)) where toRender > 0: Double(finished) / Double(toRender)
        default: 0.0
        }
        return (Double(generate.stage.rawValue) + inner) / Double(GenerateProgress.Stage.allCases.count)
    }
}

extension View {
    func graphicsCardStyle() -> some View {
        frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 6).padding(.vertical, 7)
            .background(RoundedRectangle(cornerRadius: 7).fill(GC.graphics.opacity(0.11)))
            .overlay(RoundedRectangle(cornerRadius: 7).strokeBorder(GC.graphics.opacity(0.3), lineWidth: 0.5))
            .padding(.top, 2).padding(.bottom, 4)
    }
}

struct GraphicsBar: View {
    let fraction: Double

    var body: some View {
        GeometryReader { geo in
            ZStack(alignment: .leading) {
                Capsule().fill(GC.track)
                Capsule().fill(GC.accent).frame(width: geo.size.width * min(max(fraction, 0), 1))
            }
        }
        .frame(height: 3)
    }
}

let graphicsLookNote = "Finished graphics keep their look until you render them again."

struct GraphicsIdleCard: View {
    @EnvironmentObject var model: AppModel
    let rows: [GraphicsListRow]
    let state: GraphicsState?

    var body: some View {
        let card = graphicsCardModel(rows: rows, generateBlocker: model.generateBlocker,
                                     renderBlocker: model.graphicsRenderBlocker(only: nil), awaitsCut: model.awaitsCut,
                                     oldFlow: model.videoFolderOnOldFlow)
        let generate = card.primary == .generate
        VStack(alignment: .leading, spacing: 6) {
            if card.title != nil || card.subtitle != nil {
                VStack(alignment: .leading, spacing: 1) {
                    if let title = card.title { Text(title).font(.system(size: 12.5, weight: .semibold)).foregroundColor(GC.text) }
                    if let subtitle = card.subtitle { Text(subtitle).font(.system(size: 11)).foregroundColor(GC.muted).lineLimit(2) }
                }
            }
            if let progress = card.progress { GraphicsBar(fraction: progress) }
            Button {
                if generate { model.startGenerate() } else { model.startGraphicsRun() }
            } label: {
                Text(generate ? "Generate Motion Graphics" : "Render All").lineLimit(1).frame(maxWidth: .infinity)
            }
            .buttonStyle(GCButtonStyle(variant: .primary))
            .disabled(card.blocker != nil)
            .help(card.blocker ?? (generate ? "Write the brief, build the missing scenes and place drafts on the timeline"
                                            : "Render every changed or missing scene and place the graphics"))
            Text(card.caption).font(.system(size: 11)).foregroundColor(GC.muted).fixedSize(horizontal: false, vertical: true)
            if let looks = state?.looks, let look = state?.look {
                Picker("Look", selection: Binding(get: { look }, set: { model.pickGraphicsLook($0) })) {
                    ForEach(looks, id: \.self) { Text($0.replacingOccurrences(of: "-", with: " ").capitalized).tag($0) }
                }
                .font(.system(size: 11.5, weight: .medium)).controlSize(.small).padding(.top, 2)
                .disabled(model.graphicsSetupBlocker != nil).help(model.graphicsSetupBlocker ?? "The colors, fonts, background and motion of this video's graphics")
                Text(graphicsLookNote)
                    .font(.system(size: 11)).foregroundColor(GC.muted).fixedSize(horizontal: false, vertical: true)
            }
        }
        .graphicsCardStyle()
    }
}

struct GraphicsSetupCard: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("No Remotion project yet").font(.system(size: 12.5, weight: .semibold)).foregroundColor(GC.text)
            note("Motion graphics are made in a Remotion project. This creates one next to your project. It takes a few minutes and about 800 MB.")
            Button { model.startGraphicsSetup() } label: {
                Text("Set Up Motion Graphics").lineLimit(1).frame(maxWidth: .infinity)
            }
            .buttonStyle(GCButtonStyle(variant: .primary))
            .disabled(model.graphicsSetupBlocker != nil)
            .help(model.graphicsSetupBlocker ?? "Copy the starter, install its packages and link it to this project")
            if let operation = model.graphicsOperation {
                HStack(alignment: .top, spacing: 6) {
                    ProgressView().controlSize(.mini)
                    note(operation.line ?? "Starting…")
                }
            }
            if let error = model.graphicsSetupError { note(error, GC.warn).textSelection(.enabled) }
            note("Remotion is free for individuals, non-profits and companies of up to three people. Bigger companies need a paid license.")
            Link("Remotion license", destination: URL(string: "https://www.remotion.dev/docs/license")!)
                .font(.system(size: 11.5, weight: .medium)).foregroundColor(GC.accentText)
            note("Already have one? Choose its video folder above.")
        }
        .graphicsCardStyle()
    }

    private func note(_ text: String, _ color: Color = GC.muted) -> some View {
        Text(text).font(.system(size: 11)).foregroundColor(color).fixedSize(horizontal: false, vertical: true)
    }
}

struct GenerateRunCard: View {
    @EnvironmentObject var model: AppModel
    let run: GraphicsRun

    var body: some View {
        let current = run.generate?.stage ?? .brief
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .firstTextBaseline) {
                VStack(alignment: .leading, spacing: 1) {
                    Text("Generating motion graphics").font(.system(size: 12.5, weight: .semibold)).foregroundColor(GC.text)
                    TimelineView(.periodic(from: .now, by: 1)) { context in
                        Text("\(AppModel.clock(max(0, context.date.timeIntervalSince(run.startedAt)))) elapsed")
                            .font(.system(size: 11).monospacedDigit()).foregroundColor(GC.muted)
                    }
                }
                Spacer(minLength: 0)
                if run.state != .placing {
                    Button("Stop") { model.cancelGraphicsRun() }
                        .buttonStyle(.plain).font(.system(size: 11.5, weight: .medium)).foregroundColor(GC.accentText)
                        .padding(.horizontal, 4).padding(.vertical, 2)
                        .accessibilityLabel("Stop Generate")
                }
            }
            VStack(alignment: .leading, spacing: 5) {
                ForEach(GenerateProgress.Stage.allCases, id: \.self) { stage in
                    stageRow(stage, current: current)
                }
            }
            GraphicsBar(fraction: run.generateFraction).padding(.top, 2)
        }
        .graphicsCardStyle()
    }

    private func stageRow(_ stage: GenerateProgress.Stage, current: GenerateProgress.Stage) -> some View {
        HStack(spacing: 7) {
            Group {
                if stage.rawValue < current.rawValue {
                    Image(systemName: "checkmark.circle.fill").foregroundColor(GC.coverage)
                } else if stage == current {
                    ProgressView().controlSize(.mini)
                } else {
                    Image(systemName: "circle").foregroundColor(GC.dim)
                }
            }
            .font(.system(size: 10)).frame(width: 12, height: 12)
            if stage == current {
                Text(run.stageLine ?? stage.title).font(.system(size: 11.5, weight: .semibold)).foregroundColor(GC.text)
                    .lineLimit(1).help(run.generate?.line ?? "")
            } else {
                Text(stage.title).font(.system(size: 11.5)).foregroundColor(stage.rawValue < current.rawValue ? GC.text2 : GC.muted)
                    .lineLimit(1)
            }
        }
    }
}
