import SwiftUI
import AppKit
import UniformTypeIdentifiers

struct BinItem: Identifiable {
    let id: String
    let type: ClipType?
    var number: String?
    let name: String
    let subtitle: String?
    let duration: Double?
    var selected = false
    var entry: MediaEntry?
    var subtitleTruncation: Text.TruncationMode = .tail

    var thumbnailPath: String? {
        guard let type, type != .audio else { return nil }
        return entry?.asset.path ?? id
    }
}

private struct BinGroup {
    let key: String
    let title: String
    let swatch: Color
    let count: Int?
    let items: [BinItem]
    var graphics: GraphicsState? = nil
    var rows: [GraphicsListRow] = []
}

struct MediaBinView: View {
    @EnvironmentObject var model: AppModel
    @State private var targeted = false
    @State private var query = ""
    @State private var closed: Set<String> = ["talking_head"]
    @State private var picked: String?
    @State private var mapEntry: MediaEntry?
    @State private var graphicsState: GraphicsState?

    @MainActor
    static func coverageCardTitle(_ model: AppModel) -> String? {
        guard model.brollBusy || model.coveragePlanning else { return nil }
        if model.cameraRunning { return "AI camera is framing the short…" }
        return model.brollBusy && model.brollRunRedo ? "Redo section" : (model.coverageRunChoice ?? .startOver).runTitle
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 8) {
                Text("Media").font(.system(size: 13, weight: .semibold))
                Text("\(model.inputURLs.count + model.mediaEntries.count + (scriptName == nil ? 0 : 1)) files")
                    .font(.system(size: 12).monospacedDigit()).foregroundColor(GC.muted)
                Spacer(minLength: 0)
                addMenu
            }.padding(.leading, 14).padding(.trailing, 8).frame(height: 44)
            HStack(spacing: 6) {
                Image(systemName: "magnifyingglass").font(.system(size: 11)).foregroundColor(GC.dim)
                TextField("Filter media", text: $query).textFieldStyle(.plain).font(.system(size: 12.5))
            }.padding(.horizontal, 8).frame(height: 26).gcInset(radius: 6)
                .padding(.horizontal, 10).padding(.bottom, 6)
            ScrollView {
                LazyVStack(spacing: 0, pinnedViews: .sectionHeaders) {
                    ForEach(groups, id: \.key) { group in section(group) }
                }.padding(.horizontal, 6).padding(.top, 2).padding(.bottom, 6)
            }
            HStack(spacing: 6) {
                Image(systemName: "plus").font(.system(size: 10))
                Text("Drop video or audio files")
            }.font(.system(size: 11.5)).foregroundColor(GC.muted)
                .frame(maxWidth: .infinity).frame(height: 38)
                .overlay(RoundedRectangle(cornerRadius: 8).strokeBorder(targeted ? GC.accent : GC.border, style: StrokeStyle(lineWidth: 1.5, dash: [4, 3])))
                .padding(.horizontal, 10).padding(.top, 6).padding(.bottom, 10)
        }
        .foregroundColor(GC.text)
        .frame(width: 268).background(GC.sideBg)
        .overlay(alignment: .trailing) { Rectangle().fill(GC.border).frame(width: 0.5) }
        .onChange(of: model.selectedTrackClipID) { if $0 != nil { picked = nil } }
        .onReceive(model.liveGraphics.$state) { graphicsState = $0 }
        .sheet(item: $mapEntry) { FootageMapSheet(entry: $0).environmentObject(model) }
        .confirmationDialog(model.footageQuestion.map(FootageText.question) ?? "",
                            isPresented: Binding(get: { model.footageQuestion != nil }, set: { if !$0 { model.footageQuestion = nil } }),
                            presenting: model.footageQuestion) { estimate in
            Button("Map Footage") { model.startFootageMap(estimate) }
        } message: { estimate in
            Text(FootageText.detail(estimate))
        }
        .onDrop(of: [.fileURL], isTargeted: $targeted) { providers in
            guard model.canEditTimeline else { return false }
            Task { await model.inspectProjectMediaDrop(providers) }
            return true
        }
    }

    private var scriptName: String? { model.sectionScriptName ?? model.scriptURL?.lastPathComponent }

    private var groups: [BinGroup] {
        let selected = model.selectedTrackClip?.assetId
        let selectedPath = selected.flatMap { model.timeline?.assets[$0]?.path }
        let takes = model.inputURLs.enumerated().map { index, url in
            BinItem(id: url.path, type: .talkingHead, name: url.lastPathComponent, subtitle: "Take \(index + 1)",
                    duration: model.newProjectInfo[url]?.duration, selected: picked.map { $0 == url.path } ?? (url.path == selectedPath))
        }
        func media(_ role: String, _ entries: [MediaEntry]? = nil) -> [BinItem] {
            (entries ?? model.mediaEntries).filter { $0.role == role }.map { entry in
                let scene = role == "motion_graphics" ? Self.scene(entry.asset.filename) : nil
                return BinItem(id: entry.id, type: ClipType(mediaRole: role), number: scene?.number,
                               name: scene?.title ?? entry.asset.filename, subtitle: subtitle(entry, section: scene?.section),
                               duration: entry.asset.durationS, selected: picked.map { $0 == entry.id } ?? (entry.asset.id == selected), entry: entry)
            }
        }
        let folder = model.videoFolder.map { VideoFolder(url: $0) }
        var groups = [BinGroup(key: "sequences", title: "Sequences", swatch: GC.accent, count: model.sequences.count, items: []),
                      BinGroup(key: "video_folder", title: "Video folder", swatch: GC.muted, count: nil, items: folder.map { [
            BinItem(id: "video_folder", type: nil, name: $0.slug,
                    subtitle: $0.exists ? ($0.url.deletingLastPathComponent().path as NSString).abbreviatingWithTildeInPath : "Folder not found",
                    duration: nil, selected: picked == "video_folder", subtitleTruncation: .head)] } ?? [])]
        groups.append(BinGroup(key: "script", title: "Script", swatch: GC.muted, count: nil, items: scriptName.map { [
            BinItem(id: "script", type: nil, name: $0, subtitle: "\(model.brollSections.count) sections", duration: nil, selected: picked == "script")] } ?? []))
        groups.append(BinGroup(key: "talking_head", title: "Talking head", swatch: GC.talkingHead, count: takes.count, items: takes))
        for (role, title) in [("video", "Videos"), ("screencast", "Screencasts"), ("motion_graphics", "Motion graphics"), ("intro", "Intro"), ("audio", "Audio")] {
            if role == "motion_graphics", let state = graphicsState, !state.scenes.isEmpty || !state.problems.isEmpty {
                let (rows, loose) = graphicsListRows(state, entries: model.mediaEntries, timeline: model.timeline)
                let items = media(role, loose)
                groups.append(BinGroup(key: role, title: title, swatch: ClipType(mediaRole: role).color, count: rows.count + items.count,
                                       items: items, graphics: state, rows: rows))
                continue
            }
            let items = media(role)
            groups.append(BinGroup(key: role, title: title, swatch: ClipType(mediaRole: role).color, count: items.count, items: items))
        }
        return groups.filter { $0.key == "sequences" || model.has($0.key == "video_folder" ? "script" : $0.key) || !$0.items.isEmpty }
    }

    @ViewBuilder private func section(_ group: BinGroup) -> some View {
        let shown = group.items.filter { AppModel.matchesFind($0.entry?.asset.filename ?? $0.name, query) }
        let shownRows = group.rows.filter { AppModel.matchesFind($0.title, query) || AppModel.matchesFind($0.file ?? "", query) }
        let shownSequences = group.key == "sequences" ? model.sequences.filter { AppModel.matchesFind($0.name, query) } : []
        let open = query.isEmpty ? !closed.contains(group.key) : true
        let coverageTitle = group.key == "screencast" ? Self.coverageCardTitle(model) : nil
        if query.isEmpty || !shown.isEmpty || !shownRows.isEmpty || !shownSequences.isEmpty || group.key == "motion_graphics" && (model.graphicsRun != nil || model.timeline?.graphicsBehind == true) || coverageTitle != nil || group.key == "screencast" && model.footageRun != nil {
            Section {
                if group.key == "motion_graphics" {
                    if model.timeline?.graphicsBehind == true {
                        Text("Graphics on disk are newer than this timeline.")
                            .font(.system(size: 11)).foregroundColor(GC.muted)
                            .padding(.leading, 6).padding(.vertical, 3)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .help("Redo, make an edit, or align the graphics again to catch up.")
                    }
                    if let run = model.graphicsRun {
                        if run.generate != nil, run.isWorking { GenerateRunCard(run: run) } else { graphicsCard(run) }
                    } else if query.isEmpty {
                        if model.graphicsNeedsSetup(graphicsState) { GraphicsSetupCard() } else { GraphicsIdleCard(rows: group.rows, state: graphicsState) }
                    }
                }
                if let coverageTitle { coverageCard(coverageTitle) }
                if group.key == "screencast", let run = model.footageRun { footageCard(run) }
                if open {
                    if group.key == "motion_graphics", query.isEmpty, let info = model.briefInfo { briefCard(info) }
                    if group.key == "screencast", query.isEmpty, let info = model.recordInfo { recordCard(info) }
                    ForEach(shownSequences) { SequenceRow(info: $0) }
                    if let state = group.graphics {
                        GraphicsListView(rows: shownRows, problems: state.problems, published: state.published, showsTop: query.isEmpty, picked: $picked)
                    }
                    ForEach(shown) { item in
                        let row = BinRow(item: item, readMap: { mapEntry = item.entry }).onTapGesture { picked = item.id }
                        if let entry = item.entry {
                            row.onDrag {
                                guard model.canEditTimeline, entry.available else { return NSItemProvider() }
                                model.brollDragMediaID = entry.id
                                return NSItemProvider(object: entry.id as NSString)
                            }
                        } else {
                            row
                        }
                    }
                    if group.key == "script", query.isEmpty { RetellToggle().padding(.horizontal, 6).padding(.vertical, 4) }
                }
                Color.clear.frame(height: 6)
            } header: { header(group, open: open) }
        }
    }

    private func header(_ group: BinGroup, open: Bool) -> some View {
        HStack(spacing: 6) {
            Button {
                if closed.contains(group.key) {
                    closed.remove(group.key)
                    if group.key == "motion_graphics" { model.refreshGraphicsState() }
                } else {
                    closed.insert(group.key)
                }
            } label: {
                HStack(spacing: 6) {
                    Image(systemName: "chevron.down").font(.system(size: 8, weight: .semibold)).foregroundColor(GC.muted)
                        .rotationEffect(.degrees(open ? 0 : -90))
                    RoundedRectangle(cornerRadius: 2).fill(group.swatch).frame(width: 8, height: 8)
                    Text(group.title).font(.system(size: 11.5, weight: .semibold)).foregroundColor(GC.text2).lineLimit(1)
                    if let count = group.count { Text("\(count)").font(.system(size: 11.5).monospacedDigit()).foregroundColor(GC.muted) }
                    Spacer(minLength: 0)
                }.contentShape(Rectangle())
            }
            .buttonStyle(.plain).disabled(!query.isEmpty)
            .accessibilityLabel(group.title).accessibilityValue(open ? "Expanded" : "Collapsed")
            HStack(spacing: 1) { actions(group.key) }
        }
        .padding(.leading, 6).padding(.trailing, 4).frame(height: 28)
        .background(GC.sideBg)
    }

    @ViewBuilder private func actions(_ key: String) -> some View {
        switch key {
        case "sequences":
            Menu {
                Button("New Wide Sequence") { Task { await model.createSequence(tall: false) } }
                Button("New Tall Sequence") { Task { await model.createSequence(tall: true) } }
            } label: {
                Image(systemName: "plus").font(.system(size: 11)).frame(width: 22, height: 22).contentShape(Rectangle())
            }
            .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize().foregroundColor(GC.muted)
            .disabled(model.sequenceBlocker != nil)
            .help(model.sequenceBlocker ?? "New sequence")
        case "video_folder":
            if let url = model.videoFolder {
                action("arrow.clockwise", "Refresh from video folder",
                       help: "Read script.md and transcription-dictionary.txt again. Asks before anything changes.",
                       disabled: !model.canEditTimeline || !VideoFolder(url: url).exists) { model.refreshFromVideoFolder() }
            }
            action("folder", model.videoFolder == nil ? "Choose video folder…" : "Change video folder…",
                   disabled: !model.canEditTimeline) { model.chooseVideoFolder() }
        case "script":
            action(scriptName == nil ? "plus" : "arrow.triangle.2.circlepath", model.scriptActionTitle,
                   disabled: !model.canEditTimeline) { model.chooseReplacementScript() }
        case "talking_head":
            if model.awaitsCut {
                action("plus", "Add takes", help: "Add talking-head takes. They are saved once Build cut aligns them.",
                       disabled: !model.canEditTimeline) { closed.remove(key); model.chooseTakes() }
            } else {
                Image(systemName: "lock").font(.system(size: 10)).foregroundColor(GC.dim).frame(width: 22, height: 22)
                    .help("Locked: part of the project setup")
            }
        case "motion_graphics":
            Menu {
                ForEach(Array(model.graphicsMenuItems.enumerated()), id: \.offset) { index, items in
                    if index > 0 { Divider() }
                    ForEach(items, id: \.title) { item in
                        Button(item.title, action: item.run).disabled(item.blocker != nil)
                    }
                }
            } label: {
                Image(systemName: "ellipsis").font(.system(size: 11)).frame(width: 22, height: 22).contentShape(Rectangle())
            }
            .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize().foregroundColor(GC.muted)
            .help("More").accessibilityLabel("Motion graphics actions")
        case "screencast":
            action("text.viewfinder", "Map footage",
                   help: model.footageMapBlocker ?? "Let the AI watch every switched-on screencast once and save a map of what is on screen. Asks before it starts.",
                   disabled: model.footageMapBlocker != nil) { model.askMapFootage() }
            action("plus", "Add screencasts", disabled: !model.canEditTimeline) { model.chooseProjectMedia(role: key) }
        default:
            action("plus", "Add \(key)", disabled: !model.canEditTimeline) { model.chooseProjectMedia(role: key) }
        }
    }

    private func action(_ symbol: String, _ label: String, help: String? = nil, disabled: Bool, _ run: @escaping () -> Void) -> some View {
        Button(action: run) {
            Image(systemName: symbol).font(.system(size: 11)).frame(width: 22, height: 22).contentShape(Rectangle())
        }
        .buttonStyle(.plain).foregroundColor(GC.muted).disabled(disabled)
        .help(help ?? label).accessibilityLabel(label)
    }

    private var addMenu: some View {
        Menu {
            Button { model.chooseProjectMedia() } label: { Label("Add media…", systemImage: "film") }
                .keyboardShortcut("i").disabled(!model.canEditTimeline)
            if model.has("motion_graphics") {
                Button { model.chooseMotionGraphics() } label: { Label("Import motion graphics…", systemImage: "square.and.arrow.down") }
                    .keyboardShortcut("i", modifiers: [.command, .shift])
                    .disabled(!model.canEditTimeline || model.importMotionGraphicsBlocker != nil)
                Divider()
                Button { model.writeMotionGraphicsBrief() } label: { Label("Write motion-graphics brief…", systemImage: "square.and.pencil") }
                    .disabled(model.briefBlocker != nil)
            }
        } label: { Image(systemName: "plus") }
            .menuStyle(.borderlessButton).menuIndicator(.visible).fixedSize()
            .help("Add media").accessibilityLabel("Add")
    }

    private func briefCard(_ info: BriefInfo) -> some View {
        fileCard("square.and.pencil", GC.graphics, title: "Motion-graphics brief", line: info.line, detail: info.detail,
                 url: info.url, open: "Open motion-graphics brief")
    }

    private func recordCard(_ info: RecordListInfo) -> some View {
        fileCard("checklist", GC.screencast, title: "Record list", line: info.line, detail: info.detail, url: info.url,
                 open: "Open record list")
    }

    private func fileCard(_ symbol: String, _ tint: Color, title: String, line: String, detail: String, url: URL,
                          open: String) -> some View {
        HStack(spacing: 9) {
            Image(systemName: symbol).font(.system(size: 14)).foregroundColor(tint).frame(width: 38, height: 26)
            VStack(alignment: .leading, spacing: 1) {
                Text(title).font(.system(size: 12.5, weight: .semibold)).lineLimit(1)
                Text(line).font(.system(size: 11)).foregroundColor(GC.muted).lineLimit(1)
                    .help(detail)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            Button("Open") { NSWorkspace.shared.open(url) }
                .buttonStyle(.plain).font(.system(size: 11.5, weight: .medium)).foregroundColor(GC.accentText)
                .padding(.horizontal, 4).padding(.vertical, 2)
                .help(url.path).accessibilityLabel(open)
        }
        .padding(.horizontal, 6).padding(.vertical, 7)
        .background(RoundedRectangle(cornerRadius: 7).fill(tint.opacity(0.11)))
        .overlay(RoundedRectangle(cornerRadius: 7).strokeBorder(tint.opacity(0.3), lineWidth: 0.5))
        .padding(.top, 2).padding(.bottom, 4)
    }

    private func coverageCard(_ title: String) -> some View {
        TimelineView(.periodic(from: .now, by: 1)) { context in
            HStack(alignment: .top, spacing: 7) {
                Image(systemName: "rectangle.stack").font(.system(size: 13)).foregroundColor(GC.screencast)
                    .frame(width: 28, height: 28).background(RoundedRectangle(cornerRadius: 6).fill(GC.screencast.opacity(0.2)))
                VStack(alignment: .leading, spacing: 5) {
                    HStack(alignment: .top, spacing: 4) {
                        Text(title)
                            .font(.system(size: 12.5, weight: .semibold)).lineLimit(2)
                        Spacer(minLength: 0)
                        Button("Cancel") {
                            if model.coveragePlanning { model.cancelCoveragePlan() } else { model.cancelBroll() }
                        }.buttonStyle(.plain).font(.system(size: 11.5, weight: .medium)).foregroundColor(GC.accentText)
                    }
                    if model.cameraRunning {
                        ProgressView().controlSize(.small)
                    } else {
                        let done = model.brollProgress.values.filter { ["validated", "failed"].contains($0.phase ?? "") }.count
                        let clips = model.brollProgress.values.compactMap(\.clipCount).reduce(0, +)
                        let total = model.brollProgress.values.compactMap(\.totalSections).max() ?? model.brollRunningSectionIDs.count
                        Text("\(done) of \(total) sections done · \(clips) clips ready · \(AppModel.clock(max(0, context.date.timeIntervalSince(model.brollStartedAt ?? context.date)))) elapsed")
                            .font(.system(size: 11)).foregroundColor(GC.muted).fixedSize(horizontal: false, vertical: true)
                        ProgressView(value: Double(done), total: Double(max(1, total))).tint(GC.accent)
                    }
                }
            }.padding(.horizontal, 6).padding(.vertical, 7)
                .background(RoundedRectangle(cornerRadius: 7).fill(GC.screencast.opacity(0.11)))
                .overlay(RoundedRectangle(cornerRadius: 7).strokeBorder(GC.screencast.opacity(0.3), lineWidth: 0.5))
                .padding(.top, 2).padding(.bottom, 4)
        }
    }

    private func footageCard(_ run: FootageRun) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(run.title).font(.system(size: 12.5, weight: .semibold)).lineLimit(2)
            if let startedAt = run.startedAt {
                TimelineView(.periodic(from: .now, by: 1)) { context in
                    Text((run.costUsd.map { "\(FootageText.cost($0)) · " } ?? "") + "\(AppModel.clock(context.date.timeIntervalSince(startedAt))) elapsed")
                        .font(.system(size: 11)).foregroundColor(GC.muted).lineLimit(1)
                }
                ProgressView(value: Double(min(run.done, run.total)), total: Double(max(1, run.total))).tint(GC.accent)
            }
            HStack {
                Spacer(minLength: 0)
                Button("Cancel") { model.cancelFootageMap() }
                    .buttonStyle(.plain).font(.system(size: 11.5, weight: .medium)).foregroundColor(GC.accentText)
                    .padding(.horizontal, 4).padding(.vertical, 2)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 6).padding(.vertical, 7)
        .background(RoundedRectangle(cornerRadius: 7).fill(GC.screencast.opacity(0.11)))
        .overlay(RoundedRectangle(cornerRadius: 7).strokeBorder(GC.screencast.opacity(0.3), lineWidth: 0.5))
        .padding(.top, 2).padding(.bottom, 4)
    }

    private func graphicsCard(_ run: GraphicsRun) -> some View {
        let short = switch run.state { case .preparing, .waiting: true; default: false }
        let buttons = ForEach(model.graphicsButtons(run), id: \.0) { title, press in
            Button(title, action: press)
                .buttonStyle(.plain).font(.system(size: 11.5, weight: .medium)).foregroundColor(GC.accentText)
                .padding(.horizontal, 4).padding(.vertical, 2)
                .accessibilityLabel(title)
        }
        return HStack(alignment: .firstTextBaseline, spacing: 6) {
            switch run.state {
            case .preparing, .placing: ProgressView().controlSize(.small)
            case .couldNotPlace, .failed: Image(systemName: "exclamationmark.triangle").foregroundColor(GC.warn)
            default: EmptyView()
            }
            VStack(alignment: .leading, spacing: 4) {
                Text(run.title).font(.system(size: 12.5, weight: .semibold)).lineLimit(6).help(run.title)
                if case .rendering(let finished, let toRender, _, _, _) = run.state {
                    TimelineView(.periodic(from: .now, by: 1)) { context in
                        Text(([run.subtitle].compactMap { $0 } + ["\(AppModel.clock(context.date.timeIntervalSince(run.startedAt))) elapsed"])
                            .joined(separator: " · "))
                            .font(.system(size: 11)).foregroundColor(GC.muted).lineLimit(2)
                    }
                    ProgressView(value: Double(finished), total: Double(max(1, toRender))).tint(GC.accent)
                } else if let subtitle = run.subtitle {
                    Text(subtitle).font(.system(size: 11)).foregroundColor(GC.muted).lineLimit(6).help(subtitle)
                }
                if !short { HStack(spacing: 10) { Spacer(minLength: 0); buttons } }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            if short { buttons }
        }
        .graphicsCardStyle()
    }

    private func subtitle(_ entry: MediaEntry, section: String?) -> String {
        var parts = section.map { [$0] } ?? []
        let off = model.isScreencastOff(entry)
        if off { parts.append("Off") }
        if !entry.available || entry.role == "screencast" && entry.readiness != "ready" && !off && !model.transcriptionFailed(entry) {
            let queued = entry.available && entry.asset.hasAudio && ["pending", "failed", "error"].contains(entry.readiness)
            parts.append(!queued ? entry.statusLabel : model.preparingBrollMediaID == entry.id ? "Transcribing…" : "Waiting to transcribe")
        }
        if !off, let map = entry.footageMap { parts.append(map.label) }
        parts.append(entry.usageCount > 0 ? "Used \(entry.usageCount)×" : "Not used")
        return parts.joined(separator: " · ")
    }

    static func scene(_ filename: String) -> (number: String, section: String, title: String)? {
        let parts = (filename as NSString).deletingPathExtension.components(separatedBy: "__")
        guard parts.count >= 3 else { return nil }
        let title = parts[2...].joined(separator: "__")
        return (parts[0], parts[1], title.count > 5 && title.hasPrefix("Scene") ? String(title.dropFirst(5)) : title)
    }
}

private struct BinRow: View {
    @EnvironmentObject var model: AppModel
    let item: BinItem
    let readMap: () -> Void
    @State private var hover = false

    var body: some View {
        VStack(spacing: 2) {
            HStack(spacing: 9) {
                BinTile(type: item.type, path: item.thumbnailPath).opacity(off ? 0.45 : 1).grayscale(off ? 1 : 0).help(rowHelp)
                VStack(alignment: .leading, spacing: 1) {
                    HStack(spacing: 8) {
                        HStack(alignment: .firstTextBaseline, spacing: 6) {
                            if let number = item.number {
                                Text(number).font(.system(size: 10.5, weight: .medium, design: .monospaced)).foregroundColor(GC.dim)
                            }
                            Text(item.name).font(.system(size: 12.5)).lineLimit(1).truncationMode(screencast == nil ? .tail : .middle).foregroundColor(off ? GC.muted : GC.text)
                        }.help(rowHelp)
                        if let entry = screencast {
                            Spacer(minLength: 0)
                            if let map = entry.footageMap, ["mapped", "partial"].contains(map.state) {
                                Button(action: readMap) {
                                    Image(systemName: "text.magnifyingglass").font(.system(size: 11)).foregroundColor(GC.muted)
                                }.buttonStyle(.plain).help("Read the footage map").accessibilityLabel("Read the footage map")
                            }
                            trailing
                            GCSwitch(isOn: Binding(get: { !off }, set: { model.setScreencastEnabled(entry.id, $0) }),
                                     label: "AI uses \(entry.asset.filename)", size: .mini)
                                .disabled(!model.canEditTimeline || model.mediaSwitchPending[entry.id] != nil)
                                .help(off ? "Off: the AI does not get this screencast. Its clips on the timeline stay. Switch it on to use it again."
                                          : "On. Switch off to keep this screencast from the AI: it is then not mapped, not offered to Plan Coverage, not transcribed and left out of the transcript export. Its clips on the timeline stay.")
                        }
                    }
                    if let subtitle = item.subtitle { Text(subtitle).font(.system(size: 11)).foregroundColor(GC.muted).lineLimit(1).truncationMode(item.subtitleTruncation).help(rowHelp) }
                }
                if screencast == nil {
                    Spacer(minLength: 0)
                    trailing
                }
            }.padding(.horizontal, 6).frame(height: 36)
            if let entry = item.entry { status(entry) }
        }
        .background(RoundedRectangle(cornerRadius: 6).fill(fill))
        .contentShape(Rectangle())
        .onHover { hover = $0 }
        .contextMenu {
            if let entry = screencast {
                Button(off ? "Switch on" : "Switch off") { model.setScreencastEnabled(entry.id, off) }
                    .disabled(!model.canEditTimeline || model.mediaSwitchPending[entry.id] != nil)
                if model.transcriptionFailed(entry) {
                    Button("Retry transcription") { model.retryProjectMedia(entry.id) }.disabled(!model.canRetryProjectMedia(entry.id))
                }
            }
            if let entry = item.entry {
                Button("Hide") { model.hideProjectMedia(entry.id) }.disabled(!model.canEditTimeline)
            }
        }
    }

    private var rowHelp: String {
        item.entry.map { "\($0.asset.path) · \($0.asset.width)×\($0.asset.height) · \(off ? "Off: the AI does not get this file" : [$0.statusLabel, $0.footageMap?.label].compactMap { $0 }.joined(separator: " · "))" } ?? item.name
    }

    private var trailing: some View {
        ZStack(alignment: .trailing) {
            if let duration = item.duration {
                Text(item.type == .graphics ? mmss(duration) : AppModel.clock(duration)).font(.system(size: 11, design: .monospaced)).foregroundColor(GC.muted)
                    .opacity(item.entry != nil && hover ? 0 : 1)
            }
            if let entry = item.entry {
                Button { model.hideProjectMedia(entry.id) } label: {
                    Image(systemName: "eye.slash.circle.fill").font(.system(size: 12)).foregroundColor(hover ? GC.dim : .clear)
                }
                .buttonStyle(.plain).disabled(!model.canEditTimeline)
                .help(hideHelp(entry)).accessibilityLabel(hideHelp(entry))
            }
        }
    }

    private func hideHelp(_ entry: MediaEntry) -> String {
        "Hide \(entry.asset.filename). Placed clips keep playing; add the file again to bring it back."
    }

    private var screencast: MediaEntry? { item.entry.flatMap { $0.role == "screencast" ? $0 : nil } }
    private var off: Bool { item.entry.map(model.isScreencastOff) ?? false }

    private var fill: Color {
        if let entry = item.entry, model.brollDragMediaID == entry.id { return GC.accent.opacity(0.15) }
        return item.selected ? GC.selRow : hover ? GC.hoverRow : .clear
    }

    @ViewBuilder private func status(_ entry: MediaEntry) -> some View {
        if let note = entry.clicksNote {
            Text(note).font(.system(size: 11)).foregroundColor(GC.muted)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.leading, 53).padding(.trailing, 6).padding(.bottom, 4)
        }
        if model.transcriptionFailed(entry) {
            let key = ["missing_key": (help: "ElevenLabs needs an API key.", fix: "Add API key"),
                       "auth_rejected": (help: "ElevenLabs rejected the API key.", fix: "Replace API key")][entry.errorKind ?? ""]
            GCNotice("Not transcribed: \(key?.help ?? entry.error ?? "")", tone: entry.errorKind == "missing_key" ? .attention : .problem, compact: true) {
                Group {
                    if let key {
                        Button(key.fix) { model.openSettings(.apiKey) }
                    } else {
                        Button("Retry") { model.retryProjectMedia(entry.id) }
                            .disabled(!model.canRetryProjectMedia(entry.id))
                            .accessibilityLabel("Retry \(entry.asset.filename)")
                            .help("Retry source transcription. Hosted transcription may cost money; filling runs separately.")
                    }
                }
                .buttonStyle(.plain).foregroundColor(GC.accentText)
            }
            .padding(.horizontal, 6).padding(.bottom, 6)
        }
        if let run = model.footageRun, run.startedAt != nil, run.mediaIDs.contains(entry.id),
           let map = entry.footageMap, map.state != "mapped" {
            ProgressView(value: min(map.doneS, entry.asset.durationS), total: max(entry.asset.durationS, 0.001))
                .progressViewStyle(.linear).tint(GC.accent)
                .padding(.leading, 53).padding(.trailing, 6).padding(.bottom, 4)
        }
        if ["pending", "preparing", "transcribing"].contains(entry.readiness), entry.progress > 0 {
            ProgressView(value: entry.progress).progressViewStyle(.linear).tint(GC.accent)
                .padding(.leading, 53).padding(.trailing, 6).padding(.bottom, 4)
        }
    }
}

struct BinTile: View {
    let type: ClipType?
    let path: String?
    var draft = false
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        ZStack(alignment: .topLeading) {
            art
            if let path { SegThumb(path: path, width: 38, height: 22) }
        }
            .frame(width: 38, height: 22, alignment: .topLeading)
            .clipShape(RoundedRectangle(cornerRadius: 3))
            .overlay {
                if draft {
                    RoundedRectangle(cornerRadius: 3).strokeBorder(GC.text2, style: StrokeStyle(lineWidth: 1, dash: [3, 2]))
                } else {
                    RoundedRectangle(cornerRadius: 3).strokeBorder(Color.black.opacity(0.25), lineWidth: 0.5)
                }
            }
    }

    @ViewBuilder private var art: some View {
        switch type {
        case .talkingHead:
            LinearGradient(colors: [Color(white: 0.3), Color(white: 0.17)], startPoint: .topLeading, endPoint: .bottomTrailing)
            Circle().fill(.white.opacity(0.1)).frame(width: 17, height: 17).offset(x: 10, y: 9)
            Circle().fill(.white.opacity(0.16)).frame(width: 9, height: 9).offset(x: 14, y: 4)
        case .screencast:
            VStack(spacing: 0) {
                Rectangle().fill(Color(white: scheme == .dark ? 0.36 : 0.43)).frame(height: 5)
                Rectangle().fill(Color(white: scheme == .dark ? 0.19 : 0.9))
            }
            RoundedRectangle(cornerRadius: 2).fill(GC.screencast.opacity(0.6)).frame(width: 11, height: 10).offset(x: 4, y: 8)
        case .graphics:
            GC.graphicsTile
            RoundedRectangle(cornerRadius: 1.5).fill(.white.opacity(0.28)).frame(width: 13, height: 2).offset(x: 7, y: 11)
            RoundedRectangle(cornerRadius: 1.5).fill(.white.opacity(0.55)).frame(width: 14, height: 3).offset(x: 7, y: 6)
        case .intro, .video:
            type?.color.opacity(0.75)
            Image(systemName: "play.fill").font(.system(size: 8)).foregroundColor(.white.opacity(0.7)).frame(width: 38, height: 22)
        case .audio:
            GC.audioTile
            Image(systemName: "waveform").font(.system(size: 11)).foregroundColor(GC.audio).frame(width: 38, height: 22)
        case nil:
            GC.track
            Image(systemName: "doc.text").font(.system(size: 11)).foregroundColor(GC.muted).frame(width: 38, height: 22)
        }
    }
}
