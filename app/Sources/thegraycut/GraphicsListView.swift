import SwiftUI

struct GraphicsListView: View {
    @EnvironmentObject var model: AppModel
    let rows: [GraphicsListRow]
    let problems: [GraphicsProblem]
    let published: String?
    let showsTop: Bool
    @Binding var picked: String?
    @State private var discardChange: String?

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if showsTop {
                notes
                ForEach(Array(problems.enumerated()), id: \.offset) { problem($0.element) }
            }
            ForEach(graphicsBuildRows(rows, run: model.graphicsRun)) { row in sceneRow(row) }
        }
        .onAppear { model.refreshGraphicsState() }
        .confirmationDialog("Discard the unfinished graphics change?",
                            isPresented: Binding(get: { discardChange != nil }, set: { if !$0 { discardChange = nil } }),
                            presenting: discardChange) { id in
            Button("Discard", role: .destructive) { Task { await model.discardUnfinishedGraphics(id: id) } }
        } message: { _ in
            Text("The files in the YouTube repo stay as they are now. The change's records stay in its job folder.")
        }
    }

    private var renderAllBlocker: String? { model.graphicsRenderBlocker(only: nil) }

    private var unbuiltBlocker: String {
        graphicsUnbuiltBlocker(rows.filter { graphicsUnbuiltLabels.contains($0.label) }.count, of: rows.count)
    }

    @ViewBuilder private var notes: some View {
        let lines: [(String, Bool)] = [
            model.graphicsNotPlaced.map { ("Graphics published but not placed: \($0). Render All places them.", false) },
            model.graphicsOperationNote.map { ($0.text, $0.ok) },
            renderAllBlocker.flatMap { blocker in
                model.graphicsRun?.isActive == true || model.graphicsRun?.generate != nil || model.graphicsOperation != nil
                    || blocker == unbuiltBlocker || problems.contains(where: \.blocking) ? nil : (blocker, false)
            },
        ].compactMap { $0 }
        if !lines.isEmpty {
            VStack(alignment: .leading, spacing: 4) {
                ForEach(lines, id: \.0) { text, ok in
                    Text(text).foregroundColor(ok ? GC.muted : GC.warn).fixedSize(horizontal: false, vertical: true)
                }
            }
            .font(.system(size: 11)).lineSpacing(4)
            .padding(.horizontal, 6).padding(.top, 2).padding(.bottom, 6)
        }
    }

    private func problem(_ problem: GraphicsProblem) -> some View {
        HStack(alignment: .top, spacing: 7) {
            Image(systemName: "exclamationmark.triangle").font(.system(size: 11)).foregroundColor(GC.warn).padding(.top, 1)
            VStack(alignment: .leading, spacing: 4) {
                Text(problem.message).font(.system(size: 11)).foregroundColor(GC.text2).fixedSize(horizontal: false, vertical: true)
                if problem.kind == "old-manifest" {
                    textButton("Update Graphics Records",
                               help: "Records what each published scene loads, by rendering each one once at one-tenth size. The published movies are not changed.") {
                        model.startGraphicsMigration()
                    }
                    .disabled(model.graphicsOperation != nil || model.graphicsRun?.isActive == true)
                    if let operation = model.graphicsOperation {
                        HStack(alignment: .top, spacing: 6) {
                            ProgressView().controlSize(.mini)
                            if let line = operation.line {
                                Text(line).font(.system(size: 11)).foregroundColor(GC.muted).lineLimit(2)
                            }
                        }
                    }
                }
                if problem.kind == "unfinished", let id = problem.id {
                    textButton("Discard Unfinished Change…", help: "Set the unfinished change aside so graphics can render again") { discardChange = id }
                }
            }
            Spacer(minLength: 0)
        }
        .padding(.horizontal, 6).padding(.top, 6).padding(.bottom, 8)
    }

    @ViewBuilder private func sceneRow(_ row: GraphicsListRow) -> some View {
        let entry = row.mediaID.flatMap { id in model.mediaEntries.first { $0.id == id } }
        let selectedPath = model.selectedTrackClip.flatMap { model.timeline?.assets[$0.assetId]?.path }
        let selected = picked.map { $0 == row.id } ?? (row.file != nil && selectedPath.map { ($0 as NSString).lastPathComponent } == row.file)
        let view = GraphicsSceneRow(row: row, published: published, selected: selected, blocker: model.graphicsRenderBlocker(only: row.id))
            .onTapGesture {
                picked = row.id
                model.seek(toSeconds: row.seekS, reveal: true)
            }
        if let entry {
            view.onDrag {
                guard model.canEditTimeline, entry.available else { return NSItemProvider() }
                model.brollDragMediaID = entry.id
                return NSItemProvider(object: entry.id as NSString)
            }
            .contextMenu {
                Button("Hide") { model.hideProjectMedia(entry.id) }.disabled(!model.canEditTimeline)
            }
        } else {
            view
        }
    }
}

private func textButton(_ title: String, help: String, _ press: @escaping () -> Void) -> some View {
    Button(title, action: press)
        .buttonStyle(.plain).font(.system(size: 11.5, weight: .medium)).foregroundColor(GC.accentText)
        .help(help).accessibilityLabel(title)
}

private struct GraphicsSceneRow: View {
    @EnvironmentObject var model: AppModel
    let row: GraphicsListRow
    let published: String?
    let selected: Bool
    let blocker: String?
    @State private var hover = false

    var body: some View {
        HStack(spacing: 9) {
            BinTile(type: .graphics, path: row.file.flatMap { file in published.map { "\($0)/\(file)" } }, draft: row.label == "Draft")
            VStack(alignment: .leading, spacing: 1) {
                HStack(alignment: .firstTextBaseline, spacing: 6) {
                    if let number = row.number {
                        Text(number).font(.system(size: 10.5, weight: .medium, design: .monospaced)).foregroundColor(GC.dim)
                    }
                    Text(row.title).font(.system(size: 12.5)).lineLimit(1).truncationMode(.tail).foregroundColor(GC.text)
                }
                HStack(spacing: 4) {
                    Text(row.label == "Blocked" ? [row.label, row.blocked].compactMap { $0 }.joined(separator: " · ") : row.label)
                        .foregroundColor(labelColor).lineLimit(1).truncationMode(.tail)
                    if row.jobID != nil {
                        Image(systemName: "bubble.left").font(.system(size: 10)).foregroundColor(GC.muted)
                            .help("Changed by a chat fix. Undo it from the chat.")
                    }
                }
                .font(.system(size: 11))
            }
            .help(row.blocked.map { "\(row.title): \($0)" } ?? row.file ?? row.title)
            Spacer(minLength: 0)
            trailing
        }
        .padding(.horizontal, 6).frame(height: 36)
        .background(RoundedRectangle(cornerRadius: 6).fill(selected ? GC.selRow : hover ? GC.hoverRow : .clear))
        .contentShape(Rectangle())
        .onHover { hover = $0 }
    }

    private var labelColor: Color {
        switch row.label {
        case "Changed", "Missing", "Source missing": return GC.warn
        case "Blocked": return GC.danger
        default: return GC.muted
        }
    }

    @ViewBuilder private var trailing: some View {
        let showRender = hover || selected
        ZStack(alignment: .trailing) {
            if model.graphicsRun?.isActive == true, model.graphicsRun?.only == row.id {
                ProgressView().controlSize(.mini)
            } else {
                Text(mmss(row.durationS)).font(.system(size: 11, design: .monospaced)).foregroundColor(GC.muted)
                    .opacity(showRender ? 0 : 1)
                Button("Render") { model.startGraphicsRun(only: row.id) }
                    .buttonStyle(.plain).font(.system(size: 11.5, weight: .medium)).foregroundColor(GC.accentText)
                    .padding(.horizontal, 2)
                    .disabled(blocker != nil)
                    .opacity(showRender ? 1 : 0).allowsHitTesting(showRender)
                    .accessibilityLabel("Render \(row.title)")
            }
        }
        .frame(width: 44, alignment: .trailing)
        .help(blocker ?? "Render this scene again and place it")
    }
}
