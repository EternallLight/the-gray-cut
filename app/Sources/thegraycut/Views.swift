// All SwiftUI views (read-only — no editing gestures; those are Phase 5).
// Setup → Run → Review. In Review the three panes (player, timeline strip,
// script panel) share model.activeSpanId, so a click anywhere seeks the one
// player and the highlight follows the playhead everywhere.

import AVFoundation
import AppKit
import SwiftUI
import UniformTypeIdentifiers

struct RootView: View {
    @EnvironmentObject var model: AppModel
    var body: some View {
        Group {
            if model.phase == .review || model.showBuildCutProgress {
                ReviewView()
            } else {
                switch model.phase {
                case .setup:
                    if model.hasProject, !model.has("talking_head") { FailedToOpenView() }
                    else if model.scriptFreeSetup || model.hasProject { SetupView() }
                    else { NewProjectView() }
                case .running: RunView()
                case .review: EmptyView()
                }
            }
        }
        .frame(minWidth: 900, minHeight: 600)
        .background(GC.winBg)
        .sheet(isPresented: $model.showBuildCutProgress) {
            RunView().environmentObject(model)
                .frame(width: 680, height: 520).background(GC.mainBg)
                .interactiveDismissDisabled()
        }
        .sheet(isPresented: $model.showTuning) { SettingsSheet().environmentObject(model) }
        .sheet(isPresented: $model.showRecovery) { RecoverySheet().environmentObject(model) }
        .sheet(isPresented: $model.showCoverageSheet) { CoverageSheet().environmentObject(model) }
        .sheet(isPresented: $model.showShortsSheet) { ShortsSheet(finder: model.shortsFinder, builder: model.shortsBuilder).environmentObject(model) }
        .sheet(isPresented: $model.showNewSequence) { NewSequenceSheet(name: model.newSequenceName).environmentObject(model) }
        .sheet(item: $model.feedbackDraft) { FeedbackSheet(draft: $0).environmentObject(model) }
        .sheet(item: $model.runReview) { AIRunReviewSheet(details: $0).environmentObject(model) }
        .sheet(item: $model.sourcePreview) { SourcePreviewSheet(preview: $0) }
        .sheet(isPresented: Binding(get: { model.showHelp && !model.showCoverageSheet }, set: { model.showHelp = $0 })) { HelpView(topic: model.helpTopic) }
    }
}

struct FailedToOpenView: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        VStack(spacing: 0) {
            GCToolbar(title: "The Gray Cut", subtitle: model.projectName) { SettingsButton() }
            VStack(spacing: 16) {
                Text("This project is not open").font(.system(size: 18, weight: .semibold)).foregroundColor(GC.text)
                ErrorNotice()
                Button("Retry") { model.run() }
                    .buttonStyle(GCButtonStyle(variant: .primary)).keyboardShortcut(.defaultAction)
                RecoverHistoryButton()
            }
            .padding(24).frame(maxWidth: 560).frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .background(GC.mainBg)
    }
}

struct RecoverHistoryButton: View {
    @EnvironmentObject var model: AppModel

    var body: some View {
        Button { model.inspectRecovery() } label: {
            Label("Recover saved edit history…", systemImage: "clock.arrow.circlepath")
                .font(.system(size: 12.5)).foregroundColor(GC.muted)
        }
        .buttonStyle(.plain)
    }
}

struct WelcomeView: View {
    let newProject: () -> Void
    let open: () -> Void
    let openRecent: (String) -> Void

    var body: some View {
        let recents = AppModel.recentProjects
        HStack(spacing: 0) {
            VStack(spacing: 0) {
                AppIcon().frame(width: 128, height: 128)
                Text("The Gray Cut").font(.system(size: 24, weight: .semibold)).foregroundColor(GC.text)
                    .padding(.top, 12)
                VStack(spacing: 8) {
                    Button(action: newProject) { Text("New Project").frame(maxWidth: .infinity) }
                        .buttonStyle(GCButtonStyle(variant: .primary))
                    Button(action: open) { Text("Open…").frame(maxWidth: .infinity) }
                        .buttonStyle(GCButtonStyle())
                }
                .frame(width: 180).padding(.top, 28)
            }
            .frame(width: 290).frame(maxHeight: .infinity)
            .background(GC.mainBg)
            Rectangle().fill(GC.border).frame(width: 1)
            VStack(alignment: .leading, spacing: 8) {
                Text("Recent projects").font(.system(size: 13, weight: .semibold)).foregroundColor(GC.text)
                    .padding(.horizontal, 2)
                if recents.isEmpty {
                    Text("No recent projects").font(.system(size: 13)).foregroundColor(GC.muted)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                } else {
                    ScrollView {
                        VStack(spacing: 0) {
                            ForEach(Array(recents.enumerated()), id: \.element) { i, path in
                                Button { openRecent(path) } label: { RecentProjectRow(path: path) }
                                    .buttonStyle(.plain)
                                    .gcRowDivider(i > 0)
                            }
                        }
                        .gcGroup()
                    }
                }
            }
            .padding(20)
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
            .background(GC.sideBg)
        }
        .frame(width: 700, height: 440)
        .background(GC.winBg)
    }
}

struct RecentProjectRow: View {
    let path: String
    var body: some View {
        HStack(spacing: 10) {
            Image(systemName: "doc.text").font(.system(size: 16)).foregroundColor(GC.accent)
                .frame(width: 18)
            VStack(alignment: .leading, spacing: 2) {
                Text((path as NSString).lastPathComponent)
                    .font(.system(size: 13.5, weight: .medium)).foregroundColor(GC.text)
                Text(((path as NSString).deletingLastPathComponent as NSString).abbreviatingWithTildeInPath)
                    .font(.system(size: 11, design: .monospaced)).foregroundColor(GC.muted)
                    .lineLimit(1).truncationMode(.middle)
            }
            Spacer(minLength: 8)
            if let opened = AppModel.recentOpenDate(path) {
                Text(AppModel.recentLabel(opened, now: Date()))
                    .font(.system(size: 12)).foregroundColor(GC.muted).fixedSize()
            }
        }
        .padding(.horizontal, 12).frame(minHeight: 50)
        .contentShape(Rectangle())
    }
}

// MARK: setup

struct TakeInfo: Equatable {
    let duration: Double
    let width: Int
    let height: Int
    let fps: Double
    let channels: Int

    static func load(_ url: URL) async -> TakeInfo? {
        let asset = AVURLAsset(url: url)
        guard let duration = try? await asset.load(.duration), duration.isNumeric else { return nil }
        var width = 0, height = 0, fps = 0.0, channels = 0
        if let video = try? await asset.loadTracks(withMediaType: .video).first,
           let (size, rate, transform) = try? await video.load(.naturalSize, .nominalFrameRate, .preferredTransform) {
            let r = CGRect(origin: .zero, size: size).applying(transform)
            width = Int(abs(r.width).rounded()); height = Int(abs(r.height).rounded()); fps = Double(rate)
        }
        for track in (try? await asset.loadTracks(withMediaType: .audio)) ?? [] {
            for format in (try? await track.load(.formatDescriptions)) ?? [] {
                if let basic = CMAudioFormatDescriptionGetStreamBasicDescription(format) {
                    channels = max(channels, Int(basic.pointee.mChannelsPerFrame))
                }
            }
        }
        return TakeInfo(duration: duration.seconds, width: width, height: height, fps: fps, channels: channels)
    }
}

struct SetupView: View {
    @EnvironmentObject var model: AppModel
    @ObservedObject private var settings = AppSettings.shared
    @State private var dropTargeted = false
    @State private var takeInfo: [URL: TakeInfo] = [:]
    @State private var hovered: URL?

    private var empty: Bool { model.inputURLs.isEmpty && model.scriptURL == nil }
    private var totalSeconds: Double? {
        let known = model.inputURLs.compactMap { takeInfo[$0]?.duration }
        return known.count == model.inputURLs.count && !known.isEmpty ? known.reduce(0, +) : nil
    }
    private var takesLabel: String {
        "\(model.inputURLs.count) take\(model.inputURLs.count == 1 ? "" : "s")"
    }

    var body: some View {
        VStack(spacing: 0) {
            toolbar
            HStack(spacing: 0) {
                main.frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
                sidebar
                    .frame(width: 384)
                    .frame(maxHeight: .infinity, alignment: .top)
                    .background(GC.sideBg)
                    .overlay(alignment: .leading) { Rectangle().fill(GC.border).frame(width: 0.5) }
            }
            .background(GC.mainBg)
        }
        .buttonStyle(GCButtonStyle(variant: .sm))
        .onDrop(of: [.fileURL], isTargeted: $dropTargeted) { providers in
            handleDrop(providers); return true
        }
        .task(id: model.inputURLs) {
            for url in model.inputURLs where takeInfo[url] == nil {
                if let info = await TakeInfo.load(url) { takeInfo[url] = info }
            }
        }
    }

    private var toolbar: some View {
        GCToolbar(title: "The Gray Cut", subtitle: model.projectName.isEmpty ? "New project" : model.projectName) {
            switch model.runGate {
            case .ready where model.errorMessage != nil, .noTakes:
                EmptyView()
            case .ready:
                status(GC.coverage, "Ready · \(takesLabel)\(totalSeconds.map { ", \(AppModel.clock($0))" } ?? "")",
                       GC.muted)
            case .needsModel:
                status(GC.warn, "Choose an AI model to run", GC.warn)
            case .planOnly:
                status(GC.muted, "No takes yet · plan and brief only", GC.muted)
            }
            SettingsButton()
            GCIconButton(symbol: "questionmark.circle", help: "Setup help: dictionary, references, and transcription") { model.openHelp(.setup) }
            Rectangle().fill(GC.border).frame(width: 0.5, height: 22)
            Button { runTapped() } label: {
                HStack(spacing: 7) {
                    Image(systemName: "play.fill").font(.system(size: 10))
                    Text("Run").font(.system(size: 14, weight: .semibold))
                    Text("⌘R").font(.system(size: 11.5, weight: .medium)).opacity(0.8)
                }
            }
            .buttonStyle(GCButtonStyle(variant: .primary))
            .keyboardShortcut("r", modifiers: .command)
            .disabled(!model.runGate.runs || model.importingDictionary || model.aiContextImporting)
        }
    }

    private func status(_ dot: Color, _ text: String, _ color: Color) -> some View {
        HStack(spacing: 7) {
            Circle().fill(dot).frame(width: 7, height: 7)
            Text(text).font(.system(size: 12.5).monospacedDigit()).foregroundColor(color)
        }
        .padding(.trailing, 6)
    }

    @ViewBuilder private var main: some View {
        VStack(alignment: .leading, spacing: 22) {
            if empty {
                dropZone
                recent
            } else {
                ScrollView {
                    VStack(alignment: .leading, spacing: 22) {
                        takes
                        script
                        strip
                    }
                }
            }
            ErrorNotice()
            if model.hasProject { RecoverHistoryButton() }
        }
        .padding(.horizontal, 24).padding(.top, 22).padding(.bottom, 20)
    }

    private var dropZone: some View {
        VStack(spacing: 6) {
            Image(systemName: "film").font(.system(size: 28)).foregroundColor(GC.accent)
                .frame(width: 60, height: 60)
                .background(RoundedRectangle(cornerRadius: 16).fill(GC.accent.opacity(0.18)))
                .padding(.bottom, 10)
            Text("Drop your takes here").font(.system(size: 18, weight: .semibold)).foregroundColor(GC.text)
            Text("Teleprompter takes (.mp4, .mov) and your script (.md), if you have one.")
                .font(.system(size: 13)).foregroundColor(GC.muted).multilineTextAlignment(.center)
            HStack(spacing: 8) {
                Button("Choose takes…") { pickTakes() }
                Button("Choose script…") { pickScript() }
            }
            .buttonStyle(GCButtonStyle())
            .padding(.top, 14)
        }
        .padding(24)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .overlay(RoundedRectangle(cornerRadius: 14)
            .strokeBorder(dropTargeted ? GC.accent : GC.borderStrong, style: StrokeStyle(lineWidth: 1.5, dash: [6])))
    }

    private var recent: some View {
        VStack(alignment: .leading, spacing: 0) {
            sectionHeader("Recent projects") { Button("Open…") { openProject() } }
            VStack(spacing: 0) {
                let recentProjects = AppModel.recentProjects
                if recentProjects.isEmpty {
                    Text("Projects you open or create show up here.")
                        .font(.system(size: 13)).foregroundColor(GC.muted)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, 12).frame(minHeight: 50)
                }
                ForEach(Array(recentProjects.prefix(6).enumerated()), id: \.element) { i, path in
                    Button { model.openProject(at: URL(fileURLWithPath: path)) } label: { RecentProjectRow(path: path) }
                    .buttonStyle(.plain)
                    .gcRowDivider(i > 0)
                }
            }
            .gcGroup()
        }
    }

    private var takes: some View {
        VStack(alignment: .leading, spacing: 0) {
            sectionHeader("Takes", detail: "\(model.inputURLs.count)\(totalSeconds.map { " · \(AppModel.clock($0))" } ?? "")") {
                Button("Add takes…") { pickTakes() }
            }
            if !model.inputURLs.isEmpty {
                VStack(spacing: 0) {
                    ForEach(Array(model.inputURLs.enumerated()), id: \.element) { i, url in
                        takeRow(i, url)
                            .gcRowDivider(i > 0)
                    }
                }
                .gcGroup()
            }
        }
    }

    private func takeRow(_ i: Int, _ url: URL) -> some View {
        let info = takeInfo[url]
        return HStack(spacing: 14) {
            Text("\(i + 1)").font(.system(size: 12).monospacedDigit()).foregroundColor(GC.dim)
                .frame(width: 18, alignment: .trailing)
            ZStack(alignment: .bottomTrailing) {
                RoundedRectangle(cornerRadius: 6).fill(GC.track)
                if let info {
                    SegThumb(path: url.path, midS: info.duration / 2, width: 96, height: 54)
                        .clipShape(RoundedRectangle(cornerRadius: 6))
                    Text(AppModel.clock(info.duration))
                        .font(.system(size: 10.5, weight: .medium).monospacedDigit()).foregroundColor(.white)
                        .padding(.horizontal, 4).padding(.vertical, 1)
                        .background(RoundedRectangle(cornerRadius: 3).fill(Color.black.opacity(0.55)))
                        .padding(4)
                }
            }
            .frame(width: 96, height: 54)
            .overlay(RoundedRectangle(cornerRadius: 6).strokeBorder(GC.border, lineWidth: 0.5))
            VStack(alignment: .leading, spacing: 3) {
                Text(url.lastPathComponent).font(.system(size: 14, weight: .medium)).foregroundColor(GC.text)
                    .lineLimit(1).truncationMode(.middle)
                if let info {
                    Text(AppModel.takeMetadata(width: info.width, height: info.height, fps: info.fps,
                                               channels: info.channels))
                        .font(.system(size: 12).monospacedDigit()).foregroundColor(GC.muted)
                }
            }
            Spacer(minLength: 8)
            removeButton(url)
        }
        .padding(.horizontal, 12).padding(.vertical, 10)
        .background(hovered == url ? GC.hoverRow : Color.clear)
        .contentShape(Rectangle())
        .onHover { hovered = $0 ? url : (hovered == url ? nil : hovered) }
    }

    private func removeButton(_ url: URL) -> some View {
        Button { model.removeFiles([url]) } label: {
            Image(systemName: "xmark.circle.fill").font(.system(size: 14)).foregroundColor(GC.dim)
        }
        .buttonStyle(.plain)
        .opacity(hovered == url ? 1 : 0)
        .help("Remove \(url.lastPathComponent)")
        .accessibilityLabel("Remove \(url.lastPathComponent)")
    }

    private var script: some View {
        VStack(alignment: .leading, spacing: 0) {
            sectionHeader("Script") { EmptyView() }
            HStack(spacing: 10) {
                Image(systemName: "doc.text").font(.system(size: 16)).foregroundColor(GC.muted)
                    .frame(width: 32, height: 32)
                    .background(RoundedRectangle(cornerRadius: 8).fill(GC.track))
                VStack(alignment: .leading, spacing: 2) {
                    Text(model.scriptURL?.lastPathComponent ?? "No script")
                        .font(.system(size: 13.5, weight: .medium)).foregroundColor(GC.text)
                    Text(model.scriptURL == nil
                         ? "One will be derived from the takes. Add one for more accurate matching."
                         : "The takes are matched against this script.")
                        .font(.system(size: 12)).foregroundColor(GC.muted)
                }
                Spacer(minLength: 8)
                if let url = model.scriptURL { removeButton(url) }
                Button(model.scriptURL == nil ? "Add script…" : "Replace script…") { pickScript() }
            }
            .padding(.horizontal, 12).frame(minHeight: 56)
            .contentShape(Rectangle())
            .onHover { inside in
                guard let url = model.scriptURL else { return }
                hovered = inside ? url : (hovered == url ? nil : hovered)
            }
            .gcGroup()
            RetellToggle().padding(.horizontal, 2).padding(.top, 8)
        }
    }

    private var strip: some View {
        HStack(spacing: 8) {
            Image(systemName: "plus").font(.system(size: 13))
            Text("Drop more takes or a script anywhere in this window")
        }
        .font(.system(size: 12.5)).foregroundColor(dropTargeted ? GC.accent : GC.muted)
        .frame(maxWidth: .infinity).frame(height: 62)
        .overlay(RoundedRectangle(cornerRadius: 10)
            .strokeBorder(dropTargeted ? GC.accent : GC.border, style: StrokeStyle(lineWidth: 1.5, dash: [6])))
    }

    private func sectionHeader<Trailing: View>(_ title: String, detail: String? = nil,
                                               @ViewBuilder trailing: () -> Trailing) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Text(title).font(.system(size: 13, weight: .semibold)).foregroundColor(GC.text)
            if let detail {
                Text(detail).font(.system(size: 13).monospacedDigit()).foregroundColor(GC.muted)
            }
            Spacer()
            trailing()
        }
        .padding(.horizontal, 2).padding(.bottom, 8)
    }

    private var sidebar: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 20) {
                if model.scriptURL == nil {
                    aiCard
                }
                DictionaryCard(compact: true)
                AIContextView().padding(12).gcGroup()
            }
            .padding(.horizontal, 18).padding(.vertical, 20)
        }
    }

    private var aiCard: some View {
        VStack(alignment: .leading, spacing: 0) {
            VStack(spacing: 0) {
                HStack(spacing: 10) {
                    Image(systemName: "sparkles").font(.system(size: 14)).foregroundColor(GC.accent)
                        .frame(width: 26, height: 26)
                        .background(RoundedRectangle(cornerRadius: 7).fill(GC.accent.opacity(0.18)))
                    VStack(alignment: .leading, spacing: 2) {
                        Text("Edit with AI").font(.system(size: 13.5, weight: .medium)).foregroundColor(GC.text)
                        Text(model.aiEditMode ? "An LLM reads the transcript and proposes a tighter cut."
                                              : "Let an LLM propose cuts from the transcript.")
                            .font(.system(size: 12)).foregroundColor(GC.muted)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    Spacer(minLength: 8)
                    GCSwitch(isOn: $model.aiEditMode, label: "Edit with AI")
                }
                .padding(.horizontal, 12).frame(minHeight: 58)
                if model.aiEditMode {
                    VStack(alignment: .leading, spacing: 6) {
                        Text("Instructions").font(.system(size: 12, weight: .semibold)).foregroundColor(GC.text2)
                        TextEditor(text: $model.aiPrompt)
                            .font(.system(size: 13)).foregroundColor(GC.text)
                            .scrollContentBackground(.hidden)
                            .padding(6)
                            .frame(minHeight: 96)
                            .gcInset(radius: 7)
                    }
                    .padding(.horizontal, 12).padding(.top, 10).padding(.bottom, 12)
                    .gcRowDivider()
                    modelRow.gcRowDivider()
                }
            }
            .gcGroup()
        }
    }

    @ViewBuilder private var modelRow: some View {
        if settings.aiModel.isEmpty {
            HStack(spacing: 9) {
                Image(systemName: "exclamationmark.triangle.fill").font(.system(size: 13)).foregroundColor(GC.warn)
                Text("No AI model selected").font(.system(size: 12.5)).foregroundColor(GC.text)
                Spacer()
                Button("Settings…") { model.openSettings(.aiEditing) }
                    .buttonStyle(.plain).font(.system(size: 12.5, weight: .medium)).foregroundColor(GC.accent)
            }
            .padding(.horizontal, 12).padding(.vertical, 9)
            .background(GC.warn.opacity(0.1))
        } else {
            HStack(spacing: 8) {
                Text("Model").foregroundColor(GC.muted)
                Spacer()
                Text("\(settings.aiProvider == "claude" ? "Claude Code" : "Codex") · \(settings.aiModel)")
                    .foregroundColor(GC.text2).lineLimit(1)
                Button("Change") { model.openSettings(.aiEditing) }
                    .buttonStyle(.plain).font(.system(size: 12.5, weight: .medium)).foregroundColor(GC.accent)
            }
            .font(.system(size: 12.5))
            .padding(.horizontal, 12).frame(minHeight: 40)
        }
    }

    private func pickTakes() {
        let p = NSOpenPanel()
        p.allowsMultipleSelection = true
        p.canChooseDirectories = false
        p.allowedContentTypes = [.movie]
        if p.runModal() == .OK { model.addFiles(p.urls) }
    }
    private func pickScript() {
        let p = NSOpenPanel()
        p.allowsMultipleSelection = false
        if p.runModal() == .OK, let u = p.url { model.addFiles([u]) }
    }
    private func openProject() {
        let p = NSOpenPanel()
        p.canChooseDirectories = true
        p.canChooseFiles = false
        p.prompt = "Open"
        if p.runModal() == .OK, let u = p.url { model.openProject(at: u) }
    }

    private func runTapped() {
        guard model.runGate.runs, !model.importingDictionary, !model.aiContextImporting else { return }
        model.commitVocabularyDraft()
        if model.hasProject { model.run(aiEdit: model.runsAIEdit); return }
        let p = NSSavePanel()
        p.allowedContentTypes = [UTType(filenameExtension: ProjectBundle.ext)!]
        p.allowsOtherFileTypes = false
        let base = (model.scriptURL ?? model.inputURLs.first)?
            .deletingPathExtension().lastPathComponent ?? "project"
        p.nameFieldStringValue = "\(base).\(ProjectBundle.ext)"
        p.prompt = "Save & Run"
        // default next to the script (not the footage dir the picker last visited);
        // remember the user's actual choice for next time
        p.directoryURL = AppSettings.shared.newProjectDirectory
            ?? (model.scriptURL ?? model.inputURLs.first)?.deletingLastPathComponent()
        guard p.runModal() == .OK, let url = p.url else { return }
        AppSettings.shared.newProjectDirectory = url.deletingLastPathComponent()
        model.newProject(at: url)
        if model.hasProject { model.run(aiEdit: model.runsAIEdit) }   // creation failure surfaces via errorMessage
    }
    private func handleDrop(_ providers: [NSItemProvider]) {
        for provider in providers {
            provider.loadDataRepresentation(forTypeIdentifier: UTType.fileURL.identifier) { data, _ in
                guard let data, let url = URL(dataRepresentation: data, relativeTo: nil) else { return }
                DispatchQueue.main.async { model.addFiles([url]) }
            }
        }
    }
}

struct FlowLayout: Layout {
    var spacing: Double = 6

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let rows = arrange(proposal.width ?? .infinity, subviews)
        return CGSize(width: proposal.width ?? rows.map(\.width).max() ?? 0,
                      height: rows.last.map { $0.y + $0.height } ?? 0)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        for row in arrange(bounds.width, subviews) {
            for (index, x) in row.items {
                let size = subviews[index].sizeThatFits(.unspecified)
                subviews[index].place(at: CGPoint(x: bounds.minX + x,
                                                  y: bounds.minY + row.y + (row.height - size.height) / 2),
                                      proposal: ProposedViewSize(width: min(size.width, bounds.width), height: size.height))
            }
        }
    }

    private func arrange(_ width: Double, _ subviews: Subviews) -> [(items: [(Int, Double)], y: Double, width: Double, height: Double)] {
        var rows: [(items: [(Int, Double)], y: Double, width: Double, height: Double)] = []
        var items: [(Int, Double)] = [], x = 0.0, y = 0.0, height = 0.0
        for (i, view) in subviews.enumerated() {
            let size = view.sizeThatFits(.unspecified)
            if x > 0 && x + size.width > width {
                rows.append((items, y, x - spacing, height))
                y += height + spacing; items = []; x = 0; height = 0
            }
            items.append((i, x)); x += size.width + spacing; height = max(height, size.height)
        }
        if !items.isEmpty { rows.append((items, y, x - spacing, height)) }
        return rows
    }
}

// MARK: run progress

struct RunView: View {
    @EnvironmentObject var model: AppModel
    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text(model.projectName.isEmpty ? "Running…" : "Running — \(model.projectName)")
                    .font(.system(size: 26, weight: .bold)).tracking(-0.5)
                    .foregroundColor(GC.text)
                Spacer()
                SettingsButton()
            }
            .padding(.bottom, 20)

            progressBar
                .frame(height: 10)
                .padding(.bottom, 24)

            Text(model.stage).font(.system(size: 16)).foregroundColor(GC.muted)
                .padding(.bottom, 26)

            ScrollViewReader { proxy in
                ScrollView {
                    VStack(alignment: .leading, spacing: 3) {
                        ForEach(Array(model.progressLog.enumerated()), id: \.offset) { i, line in
                            Text(line)
                                .font(.system(size: 14, design: .monospaced))
                                .foregroundColor(GC.text2).lineSpacing(5)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .id(i)
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading)
                }
                .onChange(of: model.progressTimes.last) { _ in
                    proxy.scrollTo(model.progressLog.count - 1)
                }
            }
            .frame(maxHeight: .infinity)

            ErrorNotice().padding(.top, 14)
            if model.phase == .running {
                Button("Cancel") { model.cancel() }.padding(.top, 14)
            } else {
                Button("Back to project setup") { model.dismissBuildCutProgress() }.padding(.top, 14)
            }
        }
        .padding(24)
        .padding(.top, 28)
        .buttonStyle(GCButtonStyle())
    }

    // 10pt accent bar on the track when a fraction is known; an indeterminate
    // linear bar (same binding as before) while progress is still -1.
    @ViewBuilder private var progressBar: some View {
        if model.progress >= 0 {
            GeometryReader { geo in
                ZStack(alignment: .leading) {
                    RoundedRectangle(cornerRadius: 5).fill(GC.track)
                    RoundedRectangle(cornerRadius: 5).fill(GC.accent)
                        .frame(width: max(0, min(1, model.progress)) * geo.size.width)
                }
            }
        } else {
            ProgressView().progressViewStyle(.linear).tint(GC.accent)
        }
    }
}

// MARK: review workspace

struct ReviewView: View {
    @EnvironmentObject var model: AppModel
    @State private var tab = 0
    @State private var query = ""
    @State private var showLexicon = false

    var body: some View {
        VStack(spacing: 0) {
            toolbar
            HStack(spacing: 0) {
                MediaBinView()
                VSplitView {
                    Group {
                        if let player = model.player {
                            PlayerSurface(player: player)
                        } else {
                            Color.black
                        }
                    }
                    .overlay { LiveGraphicsLayer(live: model.liveGraphics) }
                    .overlay(alignment: .bottomTrailing) { LivePreviewBadge(live: model.liveGraphics).padding(8) }
                    .overlay(alignment: .bottomLeading) {
                        BrollPlayerSource(transport: model.transport).padding(8)
                    }
                    .aspectRatio(frameAspect, contentMode: .fit)
                    .clipShape(RoundedRectangle(cornerRadius: 6))
                    .overlay(RoundedRectangle(cornerRadius: 6).strokeBorder(GC.border, lineWidth: 0.5))
                    .shadow(color: .black.opacity(0.35), radius: 6, y: 2)
                    .padding(16)
                    .frame(maxWidth: .infinity, minHeight: 140, maxHeight: .infinity)
                    .background(GC.playerBg)
                    .overlay(alignment: .bottom) { Rectangle().fill(GC.border2).frame(height: 0.5) }
                    VSplitView {
                        VStack(spacing: 0) {
                            TransportBar()
                                .contextMenu {
                                    if model.aiEditMode {
                                        Button("Feedback at playhead…") { model.beginFeedback("point") }
                                        Button("Feedback on selected clips…") { model.beginFeedback("range") }
                                    }
                                }
                            if model.sequences.count > 1 || model.sequenceTabs.count > 1 { SequenceTabStrip() }
                            if !model.sequenceWarnings.isEmpty { SequenceWarningsBar() }
                            if model.timeline?.trackLayout != nil {
                                TimelineToolbox()
                                FlexibleTimelineView()
                            } else { TimelineStrip() }
                            EditBar().disabled(!model.canEditTimeline)
                        }
                        .frame(minHeight: 250, maxHeight: model.has("talking_head") ? nil : .infinity, alignment: .top)
                        if model.has("talking_head") || !model.reviewItems.isEmpty {
                            VStack(spacing: 0) {
                                tabs
                                switch shownTab {
                                case 0: TranscriptPanel(original: false, query: query)
                                case 1: ReviewPanel(query: query)
                                case 2: TranscriptPanel(original: true, query: query)
                                default: ScriptPanel(query: query)
                                }
                            }
                            .frame(minHeight: 120)
                        }
                    }
                }
                .overlay(alignment: .bottom) { ToastHost() }
                SlidingSidePanel()
            }
            .background(GC.mainBg)
        }
        .background(ShortcutKeys())          // J/K/L, arrows, ⌘E — invisible, always-live
        // one dedicated export surface; the player keeps playing behind the sheet
        .sheet(isPresented: $model.showExportModal) { ExportModal().environmentObject(model) }
        .sheet(isPresented: $showLexicon) { LexiconEditor().environmentObject(model) }
    }

    private var frameAspect: Double {
        guard let format = model.timeline?.sequenceFormat, format.width > 0, format.height > 0 else { return 16 / 9 }
        return Double(format.width) / Double(format.height)
    }

    private var shownTab: Int { model.has("talking_head") ? tab : 1 }

    private var toolbar: some View {
        let head = model.has("talking_head")
        let count = head ? model.inputURLs.count : model.mediaEntries.count
        let screencasts = head ? " · \(model.mediaEntries.filter { $0.role == "screencast" }.count) screencasts" : ""
        return GCToolbar(title: model.projectName.isEmpty ? "The Gray Cut" : model.projectName,
                         subtitle: "\(mmss(model.timeline?.totalSeconds ?? 0)) · \(count) \(head ? "take" : "file")\(count == 1 ? "" : "s")\(screencasts)") {
            HStack(spacing: 2) {
                GCIconButton(symbol: "arrow.uturn.backward", help: "Undo (⌘Z)") { model.undo() }
                    .disabled(!model.canUndo || !model.canEditTimeline)
                GCIconButton(symbol: "arrow.uturn.forward", help: "Redo (⇧⌘Z)") { model.redo() }
                    .disabled(!model.canRedo || !model.canEditTimeline)
            }
            separator
            if head {
                HStack(spacing: 2) {
                    ToolbarButton(symbol: "checkmark.shield", title: "Output QA") { model.runOutputQA() }
                        .disabled(!model.hasRenderedMP4 || model.isExporting || model.fillOrMapBusy)
                        .help("Transcribe the rendered MP4 and flag missing sentences, repeats "
                              + "and long silences in the Review tab. Render an MP4 first.")
                    ToolbarButton(symbol: "book", title: "Lexicon") { showLexicon = true }
                        .help("Edit dictionary words and their spoken forms")
                    if model.aiEditMode {
                        ToolbarButton(symbol: "sparkles", title: "AI edit", active: model.sidePanel == .ai, busy: model.aiBusy) {
                            model.toggleSidePanel(.ai)
                        }
                        .help(model.sidePanel == .ai ? "Hide the AI edit inspector" : "Show the AI edit inspector")
                    }
                }
                separator
            }
            HStack(spacing: 2) {
                if head { planCoverage }
                ToolbarButton(symbol: "slider.horizontal.3", title: "Clip", active: model.sidePanel == .clip) {
                    model.toggleSidePanel(.clip)
                }.help(model.sidePanel == .clip ? "Hide clip properties" : "Show properties of the selected clip")
                ToolbarButton(symbol: "text.bubble", title: "Chat", active: model.sidePanel == .chat) {
                    if model.sidePanel == .chat { model.sidePanel = nil } else { model.openChat() }
                }
                .help(model.sidePanel == .chat ? "Hide the chat" : "Ask about this project (⌘J)")
                .layoutPriority(-1)
            }
            separator
            SettingsButton()
            Button("Export…") { model.showExportOptions() }
                .buttonStyle(ToolbarPrimaryStyle())
                .accessibilityLabel("Export")
                .disabled(model.isExporting || model.aiBusy || model.fillOrMapBusy || model.coveragePlanning)
        }
    }

    private var separator: some View {
        Rectangle().fill(GC.border).frame(width: 0.5, height: 20)
    }

    @ViewBuilder private var planCoverage: some View {
        if let status = (model.coveragePlanning ? nil : model.screencastWaitStatus) ?? model.coverageStatus {
            let shorter = status == model.coverageStatus ? model.coverageStatusShorter : []
            ViewThatFits(in: .horizontal) {
                ForEach([status] + shorter.dropLast(), id: \.self) { Text($0).fixedSize() }
                Text(shorter.last ?? status).lineLimit(1)
            }
            .font(.system(size: 12.5).monospacedDigit()).foregroundColor(GC.muted)
            .help(status)
        }
        if model.awaitsCut && !model.inputURLs.isEmpty {
            ToolbarButton(symbol: "scissors", title: "Build cut") { model.run() }
                .disabled(!model.canEditTimeline || !model.mediaSwitchPending.isEmpty || model.firstSequenceBlocker != nil)
                .help(model.firstSequenceBlocker ?? "Transcribe the takes, align them to the script, and build the talking-head cut")
        }
        ToolbarButton(symbol: "list.bullet.rectangle", title: "Plan Coverage", busy: model.brollBusy || model.coveragePlanning) {
            model.openCoverageSheet()
        }
        .disabled(model.phase != .review || !model.mediaEntries.contains { $0.role == "screencast" }
                  || model.scriptURL == nil && !model.cutBuilt)
        .help(!model.mediaEntries.contains { $0.role == "screencast" } ? "Add a screencast first"
              : model.scriptURL == nil && !model.cutBuilt ? "Add a script first" : "Plan, keep and add, or add zooms and highlights")
        ShortsToolbarButton(finder: model.shortsFinder, builder: model.shortsBuilder)
    }

    private var tabs: some View {
        let head = model.has("talking_head")
        return HStack(spacing: 10) {
            HStack(spacing: 2) {
                if head { tabButton(0, "Edited") }
                tabButton(1, "Review", badge: model.reviewOutstanding)
                if head {
                    tabButton(2, "Original")
                    tabButton(3, "Script target")
                }
            }
            .padding(2)
            .background(RoundedRectangle(cornerRadius: 7).fill(GC.segTrack))
            Spacer(minLength: 8)
            if head {
                HStack(spacing: 6) {
                    Image(systemName: "magnifyingglass").font(.system(size: 11)).foregroundColor(GC.dim)
                    TextField("Find in transcript", text: $query).textFieldStyle(.plain).font(.system(size: 12))
                    if !query.isEmpty {
                        Button { query = "" } label: {
                            Image(systemName: "xmark.circle.fill").foregroundColor(GC.dim)
                        }
                        .buttonStyle(.plain).accessibilityLabel("Clear search")
                    }
                }
                .padding(.horizontal, 8).frame(width: 190, height: 25)
                .gcInset(radius: 6)
            }
        }
        .padding(.horizontal, 16).padding(.top, 8).padding(.bottom, 8)
        .overlay(alignment: .bottom) { Rectangle().fill(GC.border2).frame(height: 0.5) }
    }

    private func tabButton(_ value: Int, _ label: String, badge: Int = 0) -> some View {
        let on = shownTab == value
        return Button { tab = value } label: {
            HStack(spacing: 5) {
                Text(label).font(.system(size: 12, weight: on ? .medium : .regular)).foregroundColor(GC.text)
                if badge > 0 {
                    Text("\(badge)").font(.system(size: 10, weight: .bold)).foregroundColor(GC.onWarn)
                        .padding(.horizontal, 4).frame(minWidth: 16, minHeight: 14)
                        .background(Capsule().fill(GC.warn))
                }
            }
            .padding(.vertical, 3).padding(.horizontal, 11)
            .background(RoundedRectangle(cornerRadius: 5).fill(on ? GC.segActive : Color.clear)
                .shadow(color: GC.btnShadow.opacity(on ? 1 : 0), radius: 0.75, y: 0.5))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(badge > 0 ? "\(label), \(badge)" : label)
        .accessibilityAddTraits(on ? .isSelected : [])
    }
}

struct ToolbarButton: View {
    let symbol: String
    let title: String
    var active = false
    var busy = false
    let action: () -> Void
    @Environment(\.isEnabled) private var isEnabled

    var body: some View {
        Button(action: action) {
            ViewThatFits(in: .horizontal) {
                HStack(spacing: 6) {
                    icon
                    Text(title).font(.system(size: 13, weight: active ? .semibold : .regular)).fixedSize()
                }
                icon
            }
            .foregroundColor(active ? GC.accentText : (isEnabled ? GC.text2 : GC.dim))
            .padding(.horizontal, 9).frame(height: 28)
            .background(RoundedRectangle(cornerRadius: 7).fill(active ? GC.accent.opacity(0.18) : Color.clear))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel(title)
    }

    @ViewBuilder private var icon: some View {
        if busy { ProgressView().controlSize(.mini) } else { Image(systemName: symbol).font(.system(size: 14)) }
    }
}

struct ToolbarPrimaryStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View { Label(configuration: configuration) }

    private struct Label: View {
        let configuration: Configuration
        @Environment(\.isEnabled) private var isEnabled

        var body: some View {
            configuration.label
                .font(.system(size: 13, weight: .semibold)).foregroundColor(GC.onAccent)
                .padding(.horizontal, 13).frame(height: 28)
                .background(RoundedRectangle(cornerRadius: 7).fill(GC.accent))
                .shadow(color: .black.opacity(0.25), radius: 1, y: 1)
                .opacity(isEnabled ? (configuration.isPressed ? 0.7 : 1) : 0.45)
                .contentShape(Rectangle())
        }
    }
}

// MARK: export modal (UI task 6) — progress / success / failure / cancel in one
// surface, in the app's own design system. Honest progress: a determinate accent
// bar when the engine reports "[k/N]" step logs (render clip-cutting), indeterminate
// otherwise. Cancel aborts the engine cleanly and leaves no partial output.

struct ExportModal: View {
    @EnvironmentObject var model: AppModel
    @ObservedObject private var settings = AppSettings.shared
    @State private var selected: Set<ExportKind> = [.xml]

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            switch model.exportResult {
            case .selection:         selection
            case nil:                 running
            case .finished(let files, let missing):
                outcome(missing.isEmpty ? "Export complete" : files.isEmpty ? "Export failed" : "Export partly complete",
                        files: files, missing: missing)
            case .failed(let msg):    failure(msg)
            case .canceled(let files) where files.isEmpty: canceled
            case .canceled(let files):
                outcome("Export canceled after saving \(files.count) file\(files.count == 1 ? "" : "s")", files: files, missing: [:])
            case .graphicsCheck:      graphicsCheck
            case .graphicsWarning(let check, _, let fromChat): graphicsWarning(check, fromChat: fromChat)
            }
        }
        .padding(28)
        .frame(width: 460)
        .background(GC.surface)
        .buttonStyle(GCButtonStyle())
        // while running, Cancel is the only way out — an Escape/swipe dismiss would
        // hide the modal but leave the engine working and the isExporting gate stuck.
        .interactiveDismissDisabled(model.isExporting)
    }

    private var selection: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text("Export")
                .font(.system(size: 18, weight: .bold)).foregroundColor(GC.text)
            ForEach(ExportKind.allCases.filter { model.has("talking_head") ? $0 != .footageMap || model.hasMappedFootage : $0.isXML || $0 == .mp4 }, id: \.self) { kind in
                let refusal = model.exportRefusal(kind)
                Toggle(kind.label, isOn: Binding(
                    get: { selected.contains(kind) },
                    set: { if $0 { selected.insert(kind) } else { selected.remove(kind) } }
                ))
                .toggleStyle(.checkbox)
                .accessibilityLabel(kind.label)
                .foregroundColor(GC.text)
                .disabled(refusal != nil)
                if let refusal {
                    Text(refusal).font(.caption).foregroundColor(GC.muted)
                        .fixedSize(horizontal: false, vertical: true).padding(.leading, 20)
                }
            }
            if selected.contains(.transcriptSrt) || selected.contains(.transcriptTxt) {
                subtitlePieces
            }
            Text("Files are saved in the project’s exports folder. Existing files are kept; new copies get (1), (2), and so on.")
                .font(.system(size: 13)).foregroundColor(GC.muted)
                .fixedSize(horizontal: false, vertical: true)
            if selected.contains(.chapters) {
                Text(model.chaptersFolderNote)
                    .font(.caption).foregroundColor(GC.muted)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if selected.contains(.screencasts) {
                Text(model.screencastsFolderNote)
                    .font(.caption).foregroundColor(GC.muted)
                    .fixedSize(horizontal: false, vertical: true)
            }
            let shown = model.timeline?.tall != nil ? "screencasts and the talking head" : "screencasts, highlights and the small talking head"
            Text("Premiere and Resolve XML preserve the full track arrangement. MP4 renders the preview picture and audio mix"
                 + (model.has("talking_head") ? ", including \(shown). Output QA is not available for MP4 exports made from the preview timeline." : "."))
                .font(.caption).foregroundColor(GC.muted).fixedSize(horizontal: false, vertical: true)
            if selected.contains(where: \.isXML) || selected.contains(.otio) {
                Text("XML preserves separate audio tracks, channel content, fades and the selected mix."
                     + (model.has("talking_head") ? " OTIO is video-only and rejects unsupported flexible arrangements." : ""))
                    .font(.caption).foregroundColor(GC.muted)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if selected.contains(where: \.isXML) {
                Text("Original videos stay linked to their current locations. Keep the supporting media folder with the XML. Highlight and dimming layers are baked from this arrangement, including the clips that cover them. Moving, trimming or restacking pictures in your editor can leave them out of date, so export again after such changes.")
                    .font(.caption).foregroundColor(GC.warn)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if selected.contains(.resolve) {
                Text("In DaVinci Resolve, open the file with File > Import > Timeline…. Import each file into a new Resolve project, because an import can change the size of the timelines already in the project. Clips arrive flat instead of nested, and Resolve does not keep track names.")
                    .font(.caption).foregroundColor(GC.muted)
                    .fixedSize(horizontal: false, vertical: true)
            }
            HStack {
                Button("Cancel") { model.dismissExportModal() }
                    .accessibilityLabel("Cancel")
                    .keyboardShortcut(.cancelAction)
                Spacer()
                Button("Export") { model.exportSelected(selected) }
                    .buttonStyle(GCButtonStyle(variant: .primary))
                    .accessibilityLabel("Export selected formats")
                    .keyboardShortcut(.defaultAction)
                    .disabled(model.exportRefusal(Array(selected)) != nil)
            }
        }
    }

    private var maxChars: Binding<Int> {
        Binding(get: { settings.subtitleMaxChars },
                set: { settings.subtitleMaxChars = min(max($0, 10), 200) })
    }

    private var subtitlePieces: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Subtitle pieces").font(.system(size: 13, weight: .semibold)).foregroundColor(GC.text)
            HStack(spacing: 6) {
                Text("Max characters per line")
                TextField("Max characters per line", value: maxChars, format: .number)
                    .textFieldStyle(.roundedBorder).frame(width: 56)
                Stepper("Max characters per line", value: maxChars, in: 10...200).labelsHidden()
            }
            Picker("Lines", selection: $settings.subtitleLines) {
                Text("1").tag(1)
                Text("2").tag(2)
            }
            .pickerStyle(.segmented).frame(width: 160)
            Stepper("Minimum duration: \(settings.subtitleMinSeconds.formatted(.number.precision(.fractionLength(1)))) s",
                    value: $settings.subtitleMinSeconds, in: 0...10, step: 0.1)
            Stepper("Gap between pieces: \(settings.subtitleGapFrames) frames",
                    value: $settings.subtitleGapFrames, in: 0...30)
        }
        .font(.system(size: 13).monospacedDigit())
        .foregroundColor(GC.text)
        .padding(.leading, 20)
    }

    private var running: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text(model.exportTitle)
                .font(.system(size: 18, weight: .bold)).tracking(-0.3).foregroundColor(GC.text)
                .padding(.bottom, 16)
            progressBar.frame(height: 8).padding(.bottom, 14)
            Text(model.exportPhaseText)
                .font(.system(size: 14)).foregroundColor(GC.muted).lineLimit(1)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.bottom, 22)
            HStack {
                Spacer()
                Button("Cancel") { model.cancelExport() }.disabled(!model.isExporting)
            }
        }
    }

    private var graphicsCheck: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text("Checking the graphics…")
                .font(.system(size: 18, weight: .bold)).tracking(-0.3).foregroundColor(GC.text)
                .padding(.bottom, 16)
            progressBar.frame(height: 8).padding(.bottom, 22)
            HStack {
                Spacer()
                Button("Cancel") { model.backFromGraphicsWarning() }.keyboardShortcut(.cancelAction)
            }
        }
    }

    private func graphicsWarning(_ check: GraphicsExportCheck, fromChat: Bool) -> some View {
        let (rows, fresh) = if case .warn(let rows, let fresh) = check { (rows, fresh) } else { ([GraphicsListRow](), true) }
        let text = graphicsWarningText(rows)
        return VStack(alignment: .leading, spacing: 0) {
            Text(text.title)
                .font(.system(size: 18, weight: .bold)).tracking(-0.3).foregroundColor(GC.text)
                .padding(.bottom, 10)
            Text(text.lead)
                .font(.system(size: 14)).foregroundColor(GC.text2)
                .fixedSize(horizontal: false, vertical: true).padding(.bottom, 12)
            VStack(alignment: .leading, spacing: 4) {
                ForEach(rows.prefix(8)) { row in
                    (Text(row.number.map { "\($0) " } ?? "").font(.system(size: 14, design: .monospaced)).foregroundColor(GC.dim)
                        + Text("\(row.title) · \(row.label)"))
                }
                if rows.count > 8 { Text("and \(rows.count - 8) more") }
            }
            .font(.system(size: 14)).foregroundColor(GC.text2)
            if !fresh {
                Text("The graphics list could not be refreshed in \(Int(model.graphicsStateTimeout)) s, so it may be out of date.")
                    .font(.caption).foregroundColor(GC.warn)
                    .fixedSize(horizontal: false, vertical: true).padding(.top, 12)
            }
            HStack {
                Button(fromChat ? "Cancel" : "Back") { model.backFromGraphicsWarning() }.keyboardShortcut(.cancelAction)
                Spacer()
                Button("Export Anyway") { model.confirmGraphicsExport() }
                    .buttonStyle(GCButtonStyle(variant: .primary))
                    .keyboardShortcut(.defaultAction)
            }
            .padding(.top, 24)
        }
    }

    // determinate accent fill when a [k/N] fraction is known; indeterminate otherwise.
    @ViewBuilder private var progressBar: some View {
        if model.exportProgress >= 0 {
            GeometryReader { geo in
                ZStack(alignment: .leading) {
                    RoundedRectangle(cornerRadius: 4).fill(GC.track)
                    RoundedRectangle(cornerRadius: 4).fill(GC.accent)
                        .frame(width: max(0, min(1, model.exportProgress)) * geo.size.width)
                }
            }
        } else {
            ProgressView().progressViewStyle(.linear).tint(GC.accent)
        }
    }

    private func outcome(_ title: String, files: [URL], missing: [ExportKind: String]) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Text(title)
                .font(.system(size: 18, weight: .bold)).tracking(-0.3).foregroundColor(GC.text)
                .padding(.bottom, 10)
            if !files.isEmpty {
                Text(files.map(model.exportDisplayName).joined(separator: "\n"))
                    .font(.system(size: 14)).foregroundColor(GC.text2)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: .infinity, alignment: .leading).padding(.bottom, 12)
            }
            if !model.exportWarnings.isEmpty {
                VStack(alignment: .leading, spacing: 5) {
                    ForEach(model.exportWarnings, id: \.self) { warning in
                        Text(warning).font(.caption).foregroundColor(GC.warn)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }.padding(.bottom, 18)
            }
            if let note = model.exportNote {
                Text(note).font(.caption).foregroundColor(GC.muted)
                    .fixedSize(horizontal: false, vertical: true).padding(.bottom, 18)
            }
            ForEach(ExportKind.allCases.filter { missing[$0] != nil }, id: \.self) { kind in
                GCNotice("\(kind.label) was not exported: \(missing[kind] ?? "")").padding(.bottom, 12)
            }
            if model.exportWarnings.isEmpty {
                Spacer().frame(height: 10)
            }
            HStack(spacing: 10) {
                if !files.isEmpty {
                    Button("Reveal in Finder") {
                        NSWorkspace.shared.activateFileViewerSelecting(files)
                    }
                }
                Spacer()
                Button("Done") { model.dismissExportModal() }
                    .buttonStyle(GCButtonStyle(variant: .primary))
                    .keyboardShortcut(.return)
            }
        }
    }

    private func failure(_ msg: String) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Text("Export failed")
                .font(.system(size: 18, weight: .bold)).tracking(-0.3).foregroundColor(GC.text)
                .padding(.bottom, 10)
            GCNotice(msg).padding(.bottom, 22)
            HStack {
                Spacer()
                Button("Close") { model.dismissExportModal() }
                    .buttonStyle(GCButtonStyle(variant: .primary))
                    .keyboardShortcut(.return)
            }
        }
    }

    private var canceled: some View {
        Text("Export canceled")
            .font(.system(size: 16, weight: .medium)).foregroundColor(GC.muted)
            .frame(maxWidth: .infinity, alignment: .center).padding(.vertical, 8)
    }
}

struct TransportBar: View {
    @EnvironmentObject var model: AppModel
    var body: some View {
        HStack(spacing: 12) {
            Button(action: { model.togglePlay() }) {
                Image(systemName: model.isPlaying ? "pause.fill" : "play.fill")
                    .font(.system(size: 11)).foregroundColor(GC.text)
                    .offset(x: model.isPlaying ? 0 : 1)
                    .frame(width: 30, height: 30)
                    .background(Circle().fill(GC.btnBg))
                    .overlay(Circle().strokeBorder(GC.btnBorder, lineWidth: 0.5))
                    .shadow(color: GC.btnShadow, radius: 0.75, y: 0.5)
            }
            .buttonStyle(.plain)
            .accessibilityLabel(model.isPlaying ? "Pause" : "Play")

            TimeReadout(transport: model.transport, totalS: model.timeline?.totalSeconds ?? 0)
            if model.has("talking_head") {
                ViewThatFits(in: .horizontal) {
                    HStack(spacing: 5) {
                        pill("\(max(0, (model.timeline?.segments.count ?? 0) - 1)) cuts", dot: nil)
                        let screencasts = model.timeline?.overlays.filter { !$0.isGraphics }.count ?? 0
                        let graphics = model.timeline?.overlays.filter { $0.isGraphics }.count ?? 0
                        if screencasts > 0 { pill("\(screencasts) screencast clip\(screencasts == 1 ? "" : "s")", dot: GC.screencast) }
                        if graphics > 0 { pill("\(graphics) graphics clip\(graphics == 1 ? "" : "s")", dot: GC.graphics) }
                        if let s = model.summary { pill("\(s.flaggedSegments) flagged", dot: GC.warn, round: true) }
                    }
                    Color.clear.frame(width: 0, height: 0)
                }
            }
            Spacer(minLength: 8)
            CaptionsControl()
            InsetPreviewStatus()
            ZoomSlider(zoom: model.timelineZoom, transport: model.transport)
        }
        .padding(.horizontal, 16).frame(height: 42)
    }

    private func pill(_ text: String, dot: Color?, round: Bool = false) -> some View {
        HStack(spacing: 5) {
            if let dot { RoundedRectangle(cornerRadius: round ? 3 : 2).fill(dot).frame(width: 6, height: 6) }
            Text(text).font(.system(size: 11.5).monospacedDigit()).foregroundColor(GC.text2)
        }
        .padding(.horizontal, 8).padding(.vertical, 2)
        .background(RoundedRectangle(cornerRadius: 5).fill(GC.track))
        .fixedSize()
    }
}

private struct ZoomSlider: View {
    @ObservedObject var zoom: TimelineZoom
    let transport: Transport
    var body: some View {
        HStack(spacing: 7) {
            Image(systemName: "minus.magnifyingglass")
            Slider(value: zoom.sliderBinding(transport), in: zoom.sliderRange)
                .controlSize(.mini).tint(GC.muted).frame(width: 96)
                .accessibilityLabel("Zoom")
            Image(systemName: "plus.magnifyingglass")
        }
        .font(.system(size: 12)).foregroundColor(GC.muted)
    }
}

// Observes the transport directly so the 10Hz playhead tick redraws one Text,
// not the whole bar (and nothing above it).
private struct TimeReadout: View {
    @ObservedObject var transport: Transport
    let totalS: Double
    var body: some View {
        (Text(mmss(transport.playheadS)).foregroundColor(GC.text)
         + Text(" / \(mmss(totalS))").foregroundColor(GC.muted))
            .font(.system(size: 14, weight: .medium, design: .monospaced)).monospacedDigit()
    }
}

/// 247.1s → "4:07.1" — hours appear only when a cut actually runs that long.
/// Split AFTER rounding to tenths so 59.97 shows as 1:00.0, never 0:60.0.
func mmss(_ s: Double) -> String {
    let tenths = Int((max(0, s) * 10).rounded())
    let h = tenths / 36000, m = (tenths % 36000) / 600
    let sec = Double(tenths % 600) / 10
    return h > 0 ? String(format: "%d:%02d:%04.1f", h, m, sec)
                 : String(format: "%d:%04.1f", m, sec)
}

// Reference type on purpose: geometry writes go through it during layout without
// touching SwiftUI's invalidation, so scrolling never re-renders the strip.
private final class ViewportBox {
    var contentMinX = 0.0        // padded content's minX in the viewport space (≈ -scroll offset)
    var width = 0.0              // visible strip width
}

struct TimelineStrip: View {
    @EnvironmentObject var model: AppModel
    @State private var scale: Double = 6            // points per second of source (zoomable)
    private let minScale: Double = 0.1, maxScale: Double = 240
    private let gap: Double = 2
    private let blockH: Double = 52
    private let waveH: Double = 34
    private let laneGap: Double = 4
    private let edgeZone: Double = 6                 // hover hot-zone that shows the trim cursor
    private let handleW: Double = 11                  // Premiere-style playhead grab handle
    private let handleH: Double = 16
    @State private var isScrubbing = false
    @State private var hoveredSegId: String?
    @State private var trimPreview: (segId: String, edge: String, dx: Double)?   // live ripple trim
    @State private var dropCaretX: Double?           // insertion caret while dragging files over the strip
    // Scroll viewport in content coordinates, written during layout. A plain class
    // inside @State keeps a stable instance whose mutations never invalidate the
    // view — so tracking the scroll position costs no re-renders; only the
    // follow-the-playhead decision below reads it.
    @State private var viewport = ViewportBox()

    private var segs: [Segment] { model.timeline?.segments ?? [] }

    var body: some View {
        HStack(alignment: .top, spacing: 8) {
            VStack(alignment: .leading, spacing: 0) {
                Color.clear.frame(height: 37)
                laneTitle("V3", "Graphics").frame(height: 44)
                laneTitle("V2", "Screencasts").frame(height: 44)
                laneTitle("V1", "Talking head").frame(height: 56)
                laneTitle("A1", "Audio").frame(height: 34)
            }.frame(width: 86)
        ScrollViewReader { proxy in
            VStack(spacing: 0) {
                ScrollView(.horizontal, showsIndicators: false) {
                    VStack(alignment: .leading, spacing: laneGap) {
                        sectionRuler
                        BrollTimelineView(width: timelineWidth, xForTime: { x(forTime: $0) }, timeAtX: { time(atX: $0) }, kind: "motion_graphics")
                        BrollTimelineView(width: timelineWidth, xForTime: { x(forTime: $0) }, timeAtX: { time(atX: $0) })
                        HStack(spacing: gap) {
                            ForEach(segs) { seg in segView(seg).id(seg.segId) }
                        }
                        waveformLane.padding(.top, 4)
                    }
                    .overlay(alignment: .topLeading) {
                        ZStack(alignment: .topLeading) {
                            ForEach(model.brollSections) { section in
                                if let range = section.spokenRanges.first {
                                    Path { path in
                                        path.move(to: .zero)
                                        path.addLine(to: CGPoint(x: 0, y: 196))
                                    }.stroke(GC.borderStrong, style: StrokeStyle(lineWidth: 1, dash: [3, 3]))
                                        .frame(width: 1, height: 196)
                                        .offset(x: x(forTime: Double(range.startFrame) / Double(max(model.timeline?.timebase ?? 30, 1))))
                                        .allowsHitTesting(false)
                                }
                            }
                            if let p = trimPreview { trimGhost(p).offset(y: 114) }
                            if let cx = dropCaretX { dropCaret(cx).offset(y: 114) }
                            ForEach(protectedRanges) { range in
                                RoundedRectangle(cornerRadius: 2.5).fill(GC.protect)
                                    .frame(width: max(2, x(forTime: range.end) - x(forTime: range.start)), height: 5)
                                    .offset(x: x(forTime: range.start), y: -13)
                                    .allowsHitTesting(false)
                            }
                            if !segs.isEmpty { playhead }
                            ForEach(feedbackPins) { note in
                                if let at = note.timelineStart {
                                    Button { model.seek(toSeconds: at) } label: {
                                        Image(systemName: "drop.fill").rotationEffect(.degrees(180))
                                            .font(.system(size: 14))
                                            .foregroundColor(note.outcome == nil ? GC.warn : GC.warn.opacity(0.5))
                                            .shadow(color: .black.opacity(0.4), radius: 1.5, y: 1)
                                    }
                                    .buttonStyle(.plain).help(note.text).accessibilityLabel("Feedback: \(note.text)")
                                    .offset(x: x(forTime: at) - 7, y: 22)
                                }
                            }
                        }
                    }
                    // drop external media between clips. Attached to the unpadded
                    // strip content (the view the caret overlay draws on), so the
                    // reported point is already strip-space x — DropInfo.location's
                    // space inside a ScrollView is undocumented and misplaced the
                    // caret under two different conversions.
                    .background(ExternalDropTarget(
                        updated: { dropCaretX = nearestBoundary(atX: $0.x).x },
                        exited: { dropCaretX = nil },
                        dropped: { urls, p in
                            handleExternalDrop(urls, anchor: nearestBoundary(atX: p.x).anchor)
                        }))   // Bool result: whether the drop actually inserted anything
                    // named space so the handle's drag reports content-space x for
                    // time(atX:); must sit BEFORE the horizontal padding (origin = content-left)
                    .coordinateSpace(name: "strip")
                    .padding(.top, 11).padding(.bottom, 6)
                    .background(GeometryReader { g -> Color in
                        viewport.contentMinX = g.frame(in: .named("timelineViewport")).minX
                        return Color.clear
                    })
                    // seek lane sits on the PADDED view: its y=0 is the empty 18pt band
                    // above the clips, so no offset is needed and the hit area can never
                    // shadow the clip row (an offset overlay stole trim drags before)
                    .overlay(alignment: .topLeading) { if !segs.isEmpty { seekLane } }
                }
                .frame(height: 214)
                .coordinateSpace(name: "timelineViewport")
                .background(GeometryReader { g -> Color in
                    viewport.width = g.size.width
                    return Color.clear
                })
                .overlay(ScrollZoomCatcher { scale = clampScale(scale * $0) })    // pinch or option + scroll wheel → zoom
                // follow the playhead only while playing, and only when it actually
                // runs past the visible strip — then page: bring the new clip to the
                // left edge. Mid-screen clip transitions must not shift the scroll
                // (re-centering on every cut felt like constant jumping). A manual
                // click/seek never scrolls either.
                .onAppear {
                    DispatchQueue.main.async {
                        let duration = model.timeline?.totalSeconds ?? 0
                        if duration > 0 { scale = clampScale((viewport.width - 16 - Double(max(0, segs.count - 1)) * gap) / duration) }
                    }
                }
                .onChange(of: model.activeSegId) { id in
                    guard let id, !isScrubbing, model.isPlaying else { return }
                    let vx = segX(id) + 8 + viewport.contentMinX    // clip start in viewport space (8 = strip padding)
                    if vx < 0 || vx > viewport.width - 60 {         // 60pt: about to run off the right edge
                        proxy.scrollTo(id, anchor: .leading)
                    }
                }
                // script/review navigation explicitly asks to reveal the target clip
                .onChange(of: model.revealGen) { _ in
                    if let id = model.activeSegId { proxy.scrollTo(id, anchor: .center) }
                }
                // anchor every zoom step on the playhead's clip so the timeline doesn't teleport
                .onChange(of: scale) { _ in
                    if let id = model.activeSegId { proxy.scrollTo(id, anchor: .center) }
                }
                scrubBar
                laneLegend
                if !protectedRanges.isEmpty || !feedbackPins.isEmpty { legend }
            }
        }
        }.padding(.horizontal, 20)
    }

    private func laneTitle(_ lane: String, _ title: String) -> some View {
        HStack(spacing: 6) {
            Text(lane).font(.system(size: 10.5, weight: .semibold, design: .monospaced)).foregroundColor(GC.muted)
            Text(title).font(.system(size: 11)).foregroundColor(GC.text2)
        }
    }

    private var laneLegend: some View {
        HStack(spacing: 14) {
            ForEach(["Talking head", "Intro", "Screencast"], id: \.self) { title in
                HStack(spacing: 5) {
                    RoundedRectangle(cornerRadius: 2).fill(title == "Talking head" ? GC.talkingHead : (title == "Intro" ? GC.intro : GC.screencast)).frame(width: 10, height: 6)
                    Text(title)
                }
            }
            Spacer()
        }.font(.system(size: 11.5)).foregroundColor(GC.muted).padding(.horizontal, 8).padding(.vertical, 4)
    }

    private var timelineWidth: Double { max(1, x(forTime: model.timeline?.totalSeconds ?? 0)) }

    private var sectionRuler: some View {
        ZStack(alignment: .leading) {
            Color.clear
            ForEach(model.brollSections) { section in
                if let range = section.spokenRanges.first {
                    let rate = Double(max(model.timeline?.timebase ?? 30, 1))
                    Text("\(model.brollSectionNumber(section)) \(section.title)").font(.system(size: 10.5, weight: .medium)).foregroundColor(GC.text2)
                        .lineLimit(1).frame(width: max(10, x(forTime: Double(section.spokenRanges.map { $0.endFrame }.max() ?? range.endFrame) / rate) - x(forTime: Double(range.startFrame) / rate)), alignment: .leading)
                        .offset(x: x(forTime: Double(range.startFrame) / rate))
                }
            }
        }.frame(width: timelineWidth, height: 22)
    }

    private var protectedRanges: [ProtectedRange] { AppModel.protectedRanges(model.keepConstraints, segs) }
    private var feedbackPins: [FeedbackNote] {
        model.feedbackNotes.filter { $0.unresolved == nil && $0.timelineStart != nil }
    }

    private var legend: some View {
        HStack(spacing: 14) {
            HStack(spacing: 5) {
                RoundedRectangle(cornerRadius: 2).fill(GC.protect).frame(width: 10, height: 4)
                Text("Protected by AI")
            }
            HStack(spacing: 5) {
                Circle().fill(GC.warn).frame(width: 8, height: 8)
                Text("Your feedback")
            }
            Spacer()
        }
        .font(.system(size: 11.5)).foregroundColor(GC.muted)
        .padding(.horizontal, 24).padding(.bottom, 4)
    }

    private func clampScale(_ s: Double) -> Double { min(maxScale, max(minScale, s)) }

    // strip-space x of a clip's leading edge (pre-drag widths — used only during playback)
    private func segX(_ id: String) -> Double {
        var acc = 0.0
        for seg in segs {
            if seg.segId == id { return acc }
            acc += segWidth(seg) + gap
        }
        return acc
    }

    // x ↔ time must walk the real block widths: blocks clamp to 3pt minimum and
    // sit 1pt apart, so plain time*scale drifts across a long timeline. This is
    // the pre-drag width — x(forTime:)/time(atX:) stay on it during a trim so the
    // playhead (absolute time) holds its screen position while clips ripple.
    private func segWidth(_ seg: Segment) -> Double { max(3, seg.duration.seconds * scale) }

    // Live width while a trim drag is in flight: the dragged clip grows/shrinks in
    // place and the HStack ripples downstream clips with it, exactly matching the
    // post-release layout — so releasing never jumps. Extension is unbounded here;
    // the engine clamps to available media on release (D12) and the strip snaps.
    private func trimDelta(_ seg: Segment) -> Double {
        guard let p = trimPreview, p.segId == seg.segId else { return 0 }
        let d = p.edge == "out" ? p.dx : -p.dx
        return max(3 - segWidth(seg), d)          // keep at least 3pt of clip
    }

    private func layoutWidth(_ seg: Segment) -> Double { segWidth(seg) + trimDelta(seg) }

    private func x(forTime t: Double) -> Double {
        var acc = 0.0
        for seg in segs {
            let start = seg.timelineStart.seconds
            let d = seg.duration.seconds
            let w = segWidth(seg)
            if t < start + d { return acc + w * (d > 0 ? max(0, (t - start) / d) : 0) }
            acc += w + gap
        }
        let end = segs.last.map { $0.timelineStart.seconds + $0.duration.seconds } ?? 0
        return max(0, acc - gap) + max(0, t - end) * scale
    }

    // inverse of x(forTime:) — same per-segment width walk
    private func time(atX px: Double) -> Double {
        var acc = 0.0
        for seg in segs {
            let w = segWidth(seg)
            if px < acc + w + gap {
                let frac = max(0, min(1, (px - acc) / max(1, w)))
                return seg.timelineStart.seconds + frac * seg.duration.seconds
            }
            acc += w + gap
        }
        let end = segs.last.map { $0.timelineStart.seconds + $0.duration.seconds } ?? 0
        return end + max(0, px - max(0, acc - gap)) / scale
    }

    // Nearest segment boundary to a strip-space x (same width walk as x↔time):
    // the caret position plus the insert anchor ("start" or the preceding seg_id).
    private func nearestBoundary(atX x: Double) -> (x: Double, anchor: String) {
        var best = (x: 0.0, anchor: "start")
        var bestD = abs(x)
        var acc = 0.0
        for (i, seg) in segs.enumerated() {
            acc += segWidth(seg)
            // gap center between clips; the last clip has no trailing gap
            let bx = i == segs.count - 1 ? acc : acc + gap / 2
            if abs(x - bx) < bestD { bestD = abs(x - bx); best = (bx, seg.segId) }
            acc += gap
        }
        return best
    }

    private func dropCaret(_ x: Double) -> some View {
        RoundedRectangle(cornerRadius: 1.5)
            .fill(GC.intro)
            .frame(width: 3, height: blockH)
            .offset(x: x - 1.5)
            .allowsHitTesting(false)
    }

    // UX-level extension filter (the engine re-validates at its trust boundary).
    // No mkv: ffprobe reads Matroska but AVFoundation can't build a preview
    // composition from it — accepting one wedges every rebuild until undo.
    // Returns whether anything was accepted (drives performDragOperation's answer).
    private func handleExternalDrop(_ urls: [URL], anchor: String) -> Bool {
        guard model.canEditTimeline else { return false }
        let vids = urls.filter { ["mp4", "mov", "m4v"].contains($0.pathExtension.lowercased()) }
        let skipped = urls.count - vids.count
        if skipped > 0 {
            model.errorMessage = "\(skipped) of \(urls.count) dropped file(s) skipped — "
                + "only .mp4/.mov/.m4v clips can be inserted"
        }
        if !vids.isEmpty { model.insertExternalClips(vids, after: anchor) }
        return !vids.isEmpty
    }

    // Scrub bar below the strip (replaces the old top ruler): a fixed-width,
    // time-linear track in `track` with a `scroll` progress fill. Drag anywhere to
    // seek — fraction of the bar maps to fraction of the timeline's total seconds.
    private var trackH: Double { 114 + blockH + laneGap + waveH }

    private var scrubBar: some View {
        ScrubBar(transport: model.transport, totalS: model.timeline?.totalSeconds ?? 0,
                 isScrubbing: $isScrubbing) { model.seek(toSeconds: $0, scrubbing: true) }
    }

    // the empty lane above the clips where the handle travels — clicking (or
    // dragging) anywhere on it jumps the playhead to that spot; it shadows the
    // handle's own drag but performs the identical seek, so nothing is lost
    private var seekLane: some View {
        Color.clear
            .frame(maxWidth: .infinity)
            .frame(height: 18)
            .contentShape(Rectangle())
            .gesture(DragGesture(minimumDistance: 0, coordinateSpace: .named("strip"))
                .onChanged { v in
                    isScrubbing = true
                    model.seek(toSeconds: time(atX: v.location.x), scrubbing: true)
                }
                .onEnded { _ in isScrubbing = false })
            .overlay {
                if model.aiEditMode {
                    FeedbackMenuTarget(clipOptions: false) { _, position in
                        model.beginFeedback("point", at: time(atX: position))
                    }
                }
            }
    }

    private var playhead: some View {
        PlayheadOverlay(transport: model.line, xFor: { x(forTime: $0) },
                        trackH: trackH, handleW: handleW, handleH: handleH,
                        isScrubbing: $isScrubbing) { model.seek(toSeconds: time(atX: $0), scrubbing: true) }
    }

    // Live trim feedback above the rippling strip: the to-be-removed slice stays
    // visible as a translucent block riding OVER the neighbors that slid in (it
    // evaporates on release — the layout is already final, so nothing jumps), a
    // crisp red line marks the cut, and a ±seconds badge says which edge is moving
    // and by how much — the boundary handles of adjacent clips sit 2pt apart, so
    // without the badge it's easy to trim the wrong clip.
    @ViewBuilder private func trimGhost(_ p: (segId: String, edge: String, dx: Double)) -> some View {
        if let seg = segs.first(where: { $0.segId == p.segId }) {
            let delta = trimDelta(seg)                    // >0 extend, <0 shrink
            let x0 = liveEdgeX(seg.segId)
            let cutX = p.edge == "in" ? x0 : x0 + layoutWidth(seg)
            ZStack(alignment: .topLeading) {
                if delta < 0 {
                    RoundedRectangle(cornerRadius: 3)
                        .fill(segFill(seg).opacity(0.3))
                        .frame(width: -delta, height: blockH)
                        .offset(x: p.edge == "in" ? x0 + delta : cutX)
                }
                Rectangle().fill(GC.playhead)
                    .frame(width: 2, height: trackH)
                    .offset(x: cutX - 1)
                Text(String(format: "%+.2fs", delta / scale))
                    .font(.system(size: 10, weight: .semibold).monospacedDigit())
                    .foregroundColor(.white)
                    .padding(.horizontal, 5).padding(.vertical, 2)
                    .background(Capsule().fill(GC.playhead))
                    .offset(x: cutX + 5, y: 3)
            }
            .allowsHitTesting(false)
        }
    }

    // live x of a clip's left edge — walks layoutWidth so it tracks the ripple
    private func liveEdgeX(_ segId: String) -> Double {
        var acc = 0.0
        for seg in segs {
            if seg.segId == segId { return acc }
            acc += layoutWidth(seg) + gap
        }
        return acc
    }

    // Thin constructor: all display-relevant state flows in as VALUES so the
    // equatable ClipView can skip unchanged clips (see ClipView's doc comment).
    @ViewBuilder private func segView(_ seg: Segment) -> some View {
        ClipView(
            seg: seg,
            w: layoutWidth(seg),
            delta: trimDelta(seg),
            trimEdge: trimPreview?.segId == seg.segId ? trimPreview?.edge : nil,
            active: seg.segId == model.activeSegId,
            selected: model.selection.contains(seg.segId),
            hovered: hoveredSegId == seg.segId,
            thumbPath: model.timeline?.assets[seg.assetId]?.path,
            takeName: takeName(seg),
            scale: scale,
            edgeZone: edgeZone,
            blockH: blockH,
            model: model,
            hoveredSegId: $hoveredSegId,
            trimPreview: $trimPreview)
            .equatable()
    }

    // The waveform lane: one canvas per clip, same width walk + gaps as the blocks
    // above, so it stays x-aligned. Each slices its take's envelope over the clip's
    // [source_in, source_out] and draws centered bars; the active clip is brighter.
    // The waveform lane doubles as a scrub surface (Premiere habit: drag under the
    // clips to move the playhead). Clip gestures live on the block row above, so
    // nothing competes with this drag.
    private var waveformLane: some View {
        HStack(spacing: gap) { ForEach(segs) { seg in segWaveform(seg) } }
            .contentShape(Rectangle())
            .gesture(DragGesture(minimumDistance: 0)
                .onChanged { v in
                    isScrubbing = true
                    model.seek(toSeconds: time(atX: v.location.x), scrubbing: true)
                }
                .onEnded { v in
                    model.seek(toSeconds: time(atX: v.location.x), scrubbing: true)
                    isScrubbing = false
                })
    }

    private func segWaveform(_ seg: Segment) -> some View {
        // during this clip's trim, slide the source window with the drag: the bars
        // stay x-aligned with the resizing block, and because the envelope covers
        // the whole take, an extension previews the REAL audio of the footage
        // being added (running past the media just shows silence — honest)
        var inS = seg.sourceIn.seconds, outS = seg.sourceOut.seconds
        if let p = trimPreview, p.segId == seg.segId {
            let dS = trimDelta(seg) / scale
            if p.edge == "in" { inS -= dS } else { outS += dS }
        }
        return SegWaveform(wf: model.waveforms[seg.assetId],
                           inS: max(0, inS), outS: outS,
                           w: layoutWidth(seg), h: waveH)
            .equatable()
    }

    private func takeName(_ seg: Segment) -> String {
        ((model.timeline?.assets[seg.assetId]?.filename ?? seg.assetId) as NSString)
            .deletingPathExtension
    }
}

// One clip block of the strip. The clip row's HStack is NOT lazy (the playhead/
// x↔time walks need every block's real width), so every AppModel publish
// re-evaluates the whole row — with ~180 clips × ~20 modifiers each, that made a
// plain click-to-select take visibly long. Equatable pruning fixes it: only the
// clips whose VALUE inputs changed (the newly selected + deselected one, the
// hovered one, the clip being trimmed) re-run their bodies. `model` and the two
// bindings are deliberately excluded from == — the model reference is stable and
// bindings are behavior, not appearance.
private struct ClipView: View, Equatable {
    let seg: Segment
    let w: Double                  // layout width (includes this clip's live trim delta)
    let delta: Double              // live trim delta for THIS clip (0 when not trimming)
    let trimEdge: String?          // edge being trimmed on THIS clip, nil otherwise
    let active: Bool
    let selected: Bool
    let hovered: Bool
    let thumbPath: String?
    let takeName: String
    let scale: Double
    let edgeZone: Double
    let blockH: Double
    let model: AppModel
    @Binding var hoveredSegId: String?
    @Binding var trimPreview: (segId: String, edge: String, dx: Double)?

    static func == (a: ClipView, b: ClipView) -> Bool {
        a.seg == b.seg && a.w == b.w && a.delta == b.delta && a.trimEdge == b.trimEdge
            && a.active == b.active && a.selected == b.selected && a.hovered == b.hovered
            && a.thumbPath == b.thumbPath && a.takeName == b.takeName && a.scale == b.scale
    }

    private var showHandles: Bool { active || selected || hovered || trimEdge != nil }

    var body: some View {
        RoundedRectangle(cornerRadius: 3)
            .fill(segFill(seg))
            .frame(width: w, height: blockH)
            .overlay(alignment: .topLeading) {
                let ink = seg.isExternal ? Color.white : Color(red: 28/255, green: 58/255, blue: 16/255)
                HStack(spacing: 3) {
                    if !seg.markers.isEmpty {
                        Image(systemName: "arrowtriangle.right.fill")
                            .font(.system(size: 8)).foregroundColor(ink)
                    }
                    // Premiere-style take label: which FILE this clip comes from
                    // (clip green already encodes confidence, so the shade can't
                    // double as a file cue); hidden on slivers where it can't fit
                    if w >= 36 {
                        Text(takeName)
                            .font(.system(size: 8, weight: .medium))
                            .foregroundColor(ink.opacity(0.85))
                            .lineLimit(1).truncationMode(.middle)
                    }
                }
                .padding(.top, 3).padding(.horizontal, 4)
                .frame(maxWidth: w, alignment: .leading)
                .allowsHitTesting(false)
            }
            // source-frame thumbnail at the bottom-left; the take label above never
            // overlaps it (label hugs the top, thumb the bottom, 60pt block)
            .overlay(alignment: .bottomLeading) {
                if w >= 44, let thumbPath {
                    SegThumb(path: thumbPath,
                             midS: (seg.sourceIn.seconds + seg.sourceOut.seconds) / 2)
                        .padding(4)
                        .allowsHitTesting(false)
                }
            }
            // while extending, knock the would-be-added region back to ~30% (theme bg
            // at 0.7 over the clip color) so the preview reads as not-yet-committed;
            // "in" adds footage at the head, "out" at the tail
            .overlay(alignment: trimEdge == "in" ? .leading : .trailing) {
                if trimEdge != nil, delta > 0 {
                    Rectangle().fill(GC.winBg.opacity(0.7))
                        .frame(width: delta, height: blockH)
                        .allowsHitTesting(false)
                }
            }
            .overlay(alignment: .leading) { if showHandles { dragHandle(edge: "in") } }
            .overlay(alignment: .trailing) { if showHandles { dragHandle(edge: "out") } }
            // selection owns the full-strength accent; the clip under the playhead
            // gets a fainter ring so the two states can't read as a multi-select
            .overlay(RoundedRectangle(cornerRadius: 4)
                .strokeBorder(selected ? GC.accent : (active ? GC.accent.opacity(0.4) : Color.clear),
                              lineWidth: selected ? 2.5 : 1.5))
            .overlay {
                if model.aiEditMode {
                    FeedbackMenuTarget { kind, x in
                        model.beginFeedback(kind, segment: seg, fraction: x / max(1, w))
                    }
                }
            }
            .contentShape(Rectangle())
            .onHover { inside in
                hoveredSegId = inside ? seg.segId : (hoveredSegId == seg.segId ? nil : hoveredSegId)
            }
            // Premiere trim cursor: resize arrows within ~6pt of either edge, else default arrow.
            .onContinuousHover { phase in
                guard trimPreview == nil else { return }        // don't fight an active trim drag
                switch phase {
                case .active(let p): (p.x <= edgeZone || p.x >= w - edgeZone
                                      ? NSCursor.resizeLeftRight : NSCursor.arrow).set()
                case .ended: NSCursor.arrow.set()
                }
            }
            // simultaneous so the single click fires without waiting out the double-click interval
            .simultaneousGesture(SpatialTapGesture().onEnded { _ in handleClick() })
            .highPriorityGesture(TapGesture(count: 2).onEnded { model.openClipPanel(seg) })
            // body-drag: a drag born in the edge hot-zone trims (live ripple preview,
            // works on any clip, selected or not — honoring the resize cursor shown
            // there); anywhere else it slips the source window. The edge decision is
            // latched into trimPreview on the first tick: the block resizes live, so
            // re-testing the zone against the moving width would flip trim → slip.
            .gesture(DragGesture(minimumDistance: 6)
                .onChanged { v in
                    guard model.canEditTimeline else { return }
                    let edge = trimPreview?.segId == seg.segId
                        ? trimPreview?.edge
                        : bodyTrimEdge(atX: v.startLocation.x, width: w)
                    if let edge {
                        NSCursor.resizeLeftRight.set()
                        trimPreview = (seg.segId, edge, Double(v.translation.width))
                    } else {
                        NSCursor.closedHand.set()
                    }
                }
                .onEnded { v in
                    NSCursor.arrow.set()
                    guard model.canEditTimeline else { trimPreview = nil; return }
                    if let p = trimPreview, p.segId == seg.segId {
                        trimPreview = nil
                        let ms = trimCommitMs(edge: p.edge, dx: Double(v.translation.width))
                        if ms != 0 { model.adjust(seg.segId, edge: p.edge, deltaMs: ms) }
                    } else {
                        let ms = Int((v.translation.width / scale) * 1000)
                        if ms != 0 { model.slip(seg.segId, deltaMs: ms) }
                    }
                })
            .contextMenu { Button("Properties") { model.openClipPanel(seg) } }
            .help(tooltip)
    }

    // pre-drag width: same 3pt floor as the strip's segWidth walk
    private var baseWidth: Double { max(3, seg.duration.seconds * scale) }

    // Committed trim delta in ms, clamped by the same 3pt shrink floor as the
    // live preview — so a release never commits more shrink than was shown.
    private func trimCommitMs(edge: String, dx: Double) -> Int {
        let d = max(3 - baseWidth, edge == "out" ? dx : -dx)
        let tx = edge == "out" ? d : -d
        return Int((tx / scale) * 1000)
    }

    // which edge a body-drag born at local x should trim, if any — mirrors the
    // hot-zone that flips the cursor to resize arrows in onContinuousHover
    private func bodyTrimEdge(atX x: Double, width w: Double) -> String? {
        if x <= edgeZone { return "in" }
        if x >= w - edgeZone { return "out" }
        return nil
    }

    private func handleClick() {
        let mods = NSEvent.modifierFlags
        if mods.contains(.command) { model.toggleSelect(seg) }
        else if mods.contains(.shift) { model.toggleSelect(seg) }
        else {                              // plain click: select the clip, no scroll
            model.selectOnly(seg)
            // park mid-clip only when coming from elsewhere — if the playhead is
            // already inside this clip (e.g. paused mid-playback), selecting it
            // must not move the playhead
            let t0 = seg.timelineStart.seconds
            let t = model.playheadS
            if t < t0 || t >= t0 + seg.duration.seconds {
                model.seek(toSeconds: t0 + seg.duration.seconds / 2)
            }
        }
    }

    // Drag a cut handle: trimPreview drives the live ripple (the dragged clip
    // resizes in place, downstream clips slide); on release, horizontal travel →
    // ms via the strip scale → a single adjust op. The engine clamps to available
    // media (D12), so the one recompute settles to engine truth — a small snap on
    // clamp is honest. Strip-space drag: the handle rides the moving edge, so a
    // local-space translation would feed back on itself.
    private func dragHandle(edge: String) -> some View {
        RoundedRectangle(cornerRadius: 1)
            .fill(Color.primary.opacity(0.85))
            .frame(width: 5, height: blockH)
            .overlay {
                if model.aiEditMode {
                    FeedbackMenuTarget { kind, _ in
                        model.beginFeedback(kind, segment: seg, fraction: edge == "in" ? 0 : 1)
                    }
                }
            }
            .contentShape(Rectangle())
            .onHover { inside in (inside ? NSCursor.resizeLeftRight : NSCursor.arrow).set() }
            .gesture(DragGesture(minimumDistance: 3, coordinateSpace: .named("strip"))
                .onChanged { v in
                    guard model.canEditTimeline else { return }
                    NSCursor.resizeLeftRight.set()
                    trimPreview = (seg.segId, edge, Double(v.translation.width))
                }
                .onEnded { v in
                    trimPreview = nil
                    NSCursor.arrow.set()
                    guard model.canEditTimeline else { return }
                    let ms = trimCommitMs(edge: edge, dx: Double(v.translation.width))
                    if ms != 0 { model.adjust(seg.segId, edge: edge, deltaMs: ms) }
                })
            .help(edge == "in" ? "Drag to trim the clip start" : "Drag to trim the clip end")
    }

    private var tooltip: String {
        var parts = [seg.spanId.map {
            "span \($0) · take \(seg.assetId) · conf \(String(format: "%.2f", seg.confidence))"
        } ?? "external · \(takeName)"]
        if !seg.markers.isEmpty { parts.append("markers: " + seg.markers.joined(separator: ", ")) }
        return parts.joined(separator: "\n")
    }
}

@MainActor
enum SourceThumbnails {
    private static var clips: [String: Task<NSImage?, Never>] = [:]
    private static var files: [String: Task<NSImage?, Never>] = [:]

    static func image(path: String, midS: Double? = nil) async -> NSImage? {
        let key = "\(path)@\(midS.map { String(Int($0 * 1000)) } ?? "file")"
        if let hit = midS == nil ? files[path] : clips[key] { return await hit.value }
        let decode = Task.detached(priority: .utility) { () -> NSImage? in
            assert(!Thread.isMainThread)
            let asset = AVURLAsset(url: URL(fileURLWithPath: path))
            let seconds: Double
            if let midS { seconds = midS }
            else {
                guard let duration = try? await asset.load(.duration), duration.seconds.isFinite, duration.seconds > 0 else { return nil }
                seconds = min(1, duration.seconds / 2)
            }
            let gen = AVAssetImageGenerator(asset: asset)
            gen.appliesPreferredTrackTransform = true
            gen.maximumSize = CGSize(width: 0, height: 120)
            gen.requestedTimeToleranceBefore = .zero
            gen.requestedTimeToleranceAfter = .zero
            guard let cg = try? await gen.image(
                at: sourceTime(pictureTime(seconds), in: asset)).image else { return nil }
            return NSImage(cgImage: cg, size: .zero)
        }
        if midS == nil {
            if files.count >= 600 { files.removeAll() }
            files[path] = decode
        } else {
            if clips.count >= 600 { clips.removeAll() }
            clips[key] = decode
        }
        return await decode.value
    }
}

struct SegThumb: View {
    let path: String
    var midS: Double? = nil
    var width: Double = 26
    var height: Double = 26
    @State private var image: NSImage?

    var body: some View {
        Color.clear
            .frame(width: width, height: height)
            .overlay {
                if let image {
                    Image(nsImage: image)
                        .resizable().aspectRatio(contentMode: .fill)
                        .frame(width: width, height: height)
                        .clipShape(RoundedRectangle(cornerRadius: 2))
                        .accessibilityLabel("Video preview: \((path as NSString).lastPathComponent)")
                }
            }
            .task(id: "\(path)@\(midS.map(String.init(describing:)) ?? "file")") {
                if midS == nil { image = nil }
                let decoded = await SourceThumbnails.image(path: path, midS: midS)
                if !Task.isCancelled, let decoded { image = decoded }
            }
    }
}

// Equatable so hover/selection churn in the strip (which re-diffs the ForEach)
// doesn't re-run ~180 canvas draw closures — a canvas redraws only when its
// slice, width, or envelope actually changed.
private struct SegWaveform: View, Equatable {
    let wf: Waveform?
    let inS: Double, outS: Double
    let w: Double, h: Double

    static func == (a: SegWaveform, b: SegWaveform) -> Bool {
        a.inS == b.inS && a.outS == b.outS && a.w == b.w && a.h == b.h &&
        a.wf?.rate == b.wf?.rate && a.wf?.peaks.count == b.wf?.peaks.count
    }

    var body: some View {
        Canvas { ctx, size in
            guard let wf, !wf.peaks.isEmpty else { return }
            let rate = Double(wf.rate)
            let lo = max(0, Int((inS * rate).rounded(.down)))
            let hi = min(wf.peaks.count, Int((outS * rate).rounded(.up)))
            guard hi > lo else { return }
            let n = hi - lo
            // resample to ~one bar per 2pt: bounds the rect count and stops thin
            // sub-pixel bars aliasing into mush when the clip is narrow (low zoom).
            let cols = max(1, min(n, Int(size.width / 2)))
            let bw = size.width / Double(cols)
            let mid = size.height / 2
            for c in 0..<cols {
                let a = lo + c * n / cols
                let b = max(a + 1, min(hi, lo + (c + 1) * n / cols))
                var peak = 0.0
                for i in a..<b { peak = max(peak, wf.peaks[i]) }
                let h = max(1.0, peak * (size.height - 2))
                ctx.fill(Path(CGRect(x: Double(c) * bw, y: mid - h / 2,
                                     width: max(0.5, bw - 0.5), height: h)),
                         with: .color(GC.wave))
            }
        }
        .frame(width: w, height: h)
    }
}

struct PlayheadOverlay: View {
    @ObservedObject var transport: Transport
    let xFor: (Double) -> Double        // strip walk lives with the strip; freshly captured on layout changes
    let trackH: Double
    let handleW: Double
    let handleH: Double
    @Binding var isScrubbing: Bool
    let seekAtX: (Double) -> Void       // strip-space x → seek

    var body: some View {
        let px = xFor(transport.playheadS)
        ZStack(alignment: .topLeading) {
            // the line stays non-hit-testable so clip gestures below are unaffected
            Rectangle().fill(GC.playhead)
                .frame(width: 2, height: trackH)
                .offset(x: px - 1)
                .allowsHitTesting(false)
            // Premiere-style solid grab handle capping the line: hit-testable + draggable
            PlayheadHandle().fill(GC.playhead)
                .frame(width: handleW, height: handleH)
                .shadow(color: .black.opacity(0.35), radius: 1.5, y: 1)
                .contentShape(Rectangle())
                .offset(x: px - handleW / 2, y: -handleH + 2)     // sit above the clip row, point on the line
                .gesture(DragGesture(minimumDistance: 0, coordinateSpace: .named("strip"))
                    .onChanged { v in
                        isScrubbing = true                        // pause auto-centering, like other scrub surfaces
                        seekAtX(v.location.x)
                    }
                    .onEnded { _ in isScrubbing = false })
        }
    }
}

struct ScrubBar: View {
    @ObservedObject var transport: Transport
    let totalS: Double
    @Binding var isScrubbing: Bool
    let seek: (Double) -> Void

    var body: some View {
        GeometryReader { geo in
            let frac = totalS > 0 ? max(0, min(1, transport.playheadS / totalS)) : 0
            ZStack(alignment: .leading) {
                RoundedRectangle(cornerRadius: 4).fill(GC.track)
                    .overlay(RoundedRectangle(cornerRadius: 4).strokeBorder(GC.border, lineWidth: 0.5))
                    .frame(height: 7)
                // no min-width sliver at t=0 — a 7pt floor reads as "already started"
                RoundedRectangle(cornerRadius: 4).fill(GC.scroll)
                    .frame(width: geo.size.width * frac < 1 ? 0 : max(7, geo.size.width * frac), height: 7)
            }
            .frame(maxHeight: .infinity)
            .contentShape(Rectangle())          // full 18pt-tall hit area, 7pt visual
            .gesture(DragGesture(minimumDistance: 0)
                .onChanged { v in
                    isScrubbing = true
                    seek(max(0, min(1, v.location.x / max(1, geo.size.width))) * totalS)
                }
                .onEnded { v in
                    seek(max(0, min(1, v.location.x / max(1, geo.size.width))) * totalS)
                    isScrubbing = false
                })
        }
        .frame(height: 18)
        .padding(.horizontal, 24).padding(.top, 4).padding(.bottom, 2)
    }
}

// File drag over the timeline strip. AppKit-backed so the drag location is
// trustworthy: the view scrolls with the strip content and converts window
// coordinates into its own (strip) space itself. hitTest(nil) keeps clip
// gestures working — AppKit routes drags by registered type, not hitTest.
private struct ExternalDropTarget: NSViewRepresentable {
    let updated: (CGPoint) -> Void
    let exited: () -> Void
    let dropped: ([URL], CGPoint) -> Bool

    func makeNSView(context: Context) -> DropView {
        let v = DropView()
        v.registerForDraggedTypes([.fileURL])
        updateNSView(v, context: context)
        return v
    }
    func updateNSView(_ v: DropView, context: Context) {
        v.updated = updated; v.exited = exited; v.dropped = dropped
    }

    final class DropView: NSView {
        var updated: ((CGPoint) -> Void)?
        var exited: (() -> Void)?
        var dropped: (([URL], CGPoint) -> Bool)?

        override var isFlipped: Bool { true }        // top-left origin, like SwiftUI
        override func hitTest(_ point: NSPoint) -> NSView? { nil }

        override func draggingEntered(_ sender: NSDraggingInfo) -> NSDragOperation {
            draggingUpdated(sender)
        }
        override func draggingUpdated(_ sender: NSDraggingInfo) -> NSDragOperation {
            updated?(convert(sender.draggingLocation, from: nil))
            return .copy
        }
        override func draggingExited(_ sender: NSDraggingInfo?) { exited?() }
        // covers drop, cancel (esc), and drag-out — the caret must never linger
        override func draggingEnded(_ sender: NSDraggingInfo) { exited?() }
        override func performDragOperation(_ sender: NSDraggingInfo) -> Bool {
            let urls = sender.draggingPasteboard.readObjects(
                forClasses: [NSURL.self], options: [.urlReadingFileURLsOnly: true]) as? [URL] ?? []
            // honest answer: true only when something was actually accepted, so
            // an all-rejected drop animates back to Finder instead of vanishing
            return dropped?(urls, convert(sender.draggingLocation, from: nil)) ?? false
        }
    }
}

// Premiere-style playhead marker: rounded top shoulders tapering to a centered
// point at the bottom, which caps the playhead line where it meets the clip row.
struct PlayheadHandle: Shape {
    func path(in r: CGRect) -> Path {
        let radius = min(3, r.width / 2)
        let shoulderY = r.maxY - r.width * 0.55        // where the sides angle in to the point
        var p = Path()
        p.move(to: CGPoint(x: r.minX, y: r.minY + radius))
        p.addQuadCurve(to: CGPoint(x: r.minX + radius, y: r.minY), control: CGPoint(x: r.minX, y: r.minY))
        p.addLine(to: CGPoint(x: r.maxX - radius, y: r.minY))
        p.addQuadCurve(to: CGPoint(x: r.maxX, y: r.minY + radius), control: CGPoint(x: r.maxX, y: r.minY))
        p.addLine(to: CGPoint(x: r.maxX, y: shoulderY))
        p.addLine(to: CGPoint(x: r.midX, y: r.maxY))
        p.addLine(to: CGPoint(x: r.minX, y: shoulderY))
        p.closeSubpath()
        return p
    }
}

struct ScriptPanel: View {
    @EnvironmentObject var model: AppModel
    var query = ""
    @State private var confirmDiscardEdit = false
    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if let auto = model.autoScript { autoBar(auto) }
            ScrollViewReader { proxy in
                List(model.spans.filter { AppModel.matchesFind($0.text, query) }) { span in
                    row(span)
                        .id(span.spanId)
                        .listRowInsets(EdgeInsets(top: 13, leading: 26, bottom: 13, trailing: 26))
                        .listRowBackground(span.spanId == model.activeSpanId ? GC.selRow : Color.clear)
                        .contentShape(Rectangle())
                        .onTapGesture { model.seek(toSpanId: span.spanId) }
                }
                .listStyle(.plain)
                .scrollContentBackground(.hidden)
                .onChange(of: model.activeSpanId) { id in if let id { proxy.scrollTo(id, anchor: .center) } }
            }
        }
    }

    @ViewBuilder private func autoBar(_ auto: AutoScript) -> some View {
        HStack(spacing: 9) {
            chip("auto", GC.chipPurple, 0.14)
            Text(auto.edited ? "derived, then edited by you — used as written"
                             : "derived from the takes by \(auto.engine ?? "?")\(auto.model.map { " · \($0)" } ?? "")")
                .font(.system(size: 12.5)).foregroundColor(GC.muted)
                .lineLimit(1).truncationMode(.middle)
            if auto.edited { chip("edited", GC.chipOrange, 0.15) }
            Spacer()
            Button("Regenerate") {
                if auto.edited { confirmDiscardEdit = true } else { model.regenerateScript() }
            }
            .buttonStyle(GCButtonStyle())
            .help("Rebuild the script from the takes, then re-align")
            .confirmationDialog("Discard your edits to the derived script?",
                                isPresented: $confirmDiscardEdit) {
                Button("Discard and regenerate", role: .destructive) { model.regenerateScript() }
                Button("Cancel", role: .cancel) {}
            } message: {
                Text("\(auto.path ?? "script.auto.md") was edited by hand and is being used as written. "
                     + "Regenerating replaces it with a script rebuilt from the takes.")
            }
        }
        .padding(.horizontal, 26).padding(.bottom, 10)
    }

    @ViewBuilder private func row(_ span: ScriptSpan) -> some View {
        let seg = model.segmentBySpan[span.spanId]
        VStack(alignment: .leading, spacing: 6) {
            HStack(alignment: .top, spacing: 12) {
                Text(seg.map { mmss($0.timelineStart.seconds) } ?? "")
                    .font(.system(size: 11.5, weight: .medium, design: .monospaced))
                    .foregroundColor(span.spanId == model.activeSpanId ? GC.playhead : GC.muted)
                    .frame(width: 52, alignment: .leading).padding(.top, 4)
                Circle().fill(seg != nil ? GC.coverage : GC.dim)
                    .frame(width: 11, height: 11).padding(.top, 6)
                ScriptSentence(span: span, words: model.words, highlight: model.highlight)
            }
            HStack(spacing: 9) {
                if let seg {
                    Text("take \(seg.assetId)").font(.system(size: 13)).foregroundColor(GC.muted)
                    if !seg.alternates.isEmpty { chip("+\(seg.alternates.count) alt", GC.accent, 0.13) }
                    ForEach(seg.markers, id: \.self) { markerChip($0) }
                } else {
                    chip("uncovered", .red, 0.15)
                }
                if span.isNumeral { chip("#", GC.chipPurple, 0.14) }
            }
            .padding(.leading, 89)
        }
    }

    // Two mockup chip families share one base (12.5pt medium, 4×8, radius 6):
    // a tinted pill (fill = fg at `tint` opacity), or plain colored text when tint == 0.
    private func chip(_ s: String, _ fg: Color, _ tint: Double) -> some View {
        Text(s).font(.system(size: 12.5, weight: .medium)).foregroundColor(fg)
            .padding(.horizontal, 8).padding(.vertical, 4)
            .background(RoundedRectangle(cornerRadius: 6).fill(fg.opacity(tint)))
    }

    // trimmed-restart / pause-tightened get an orange tint; other markers
    // (ad-lib, alternates, …) are plain orange text — per the spec.
    private func markerChip(_ m: String) -> some View {
        chip(m, GC.chipOrange, (m == "trimmed-restart" || m == "pause-tightened") ? 0.15 : 0)
    }
}

struct ScriptSentence: View {
    let span: ScriptSpan
    let words: [OutputWord]
    @ObservedObject var highlight: WordHighlight

    var body: some View {
        Text(sentence).font(.system(size: 16)).foregroundColor(GC.text).lineSpacing(3)
    }

    private var sentence: AttributedString {
        let scalars = span.text.unicodeScalars
        guard let i = highlight.wordIdx, i < words.count else {
            return AttributedString(span.text)
        }
        let w = words[i]
        guard w.precise != false, w.spanId == span.spanId, w.charLo >= 0, w.charLo < w.charHi,
              w.charHi <= scalars.count else { return AttributedString(span.text) }
        let lo = scalars.index(scalars.startIndex, offsetBy: w.charLo)
        let hi = scalars.index(scalars.startIndex, offsetBy: w.charHi)
        var word = AttributedString(String(String.UnicodeScalarView(scalars[lo..<hi])))
        word.backgroundColor = GC.accent.opacity(0.28)
        return AttributedString(String(String.UnicodeScalarView(scalars[..<lo]))) + word
            + AttributedString(String(String.UnicodeScalarView(scalars[hi...])))
    }
}

struct EditBar: View {
    @EnvironmentObject var model: AppModel
    private let step = 100          // ms per trim nudge

    var body: some View {
        ViewThatFits(in: .horizontal) {
            row
            ScrollView(.horizontal, showsIndicators: false) { row }
        }
        .padding(.horizontal, 16).frame(height: 42)
    }

    private var row: some View {
        HStack(spacing: 8) {
            if let gap = model.selectedTrackGap {
                let seconds = Double(gap.endFrame-gap.startFrame)/Double(max(model.timeline?.timebase ?? 30, 1))
                caption("Gap", "\(model.trackCode(gap.trackId)) · \(String(format: "%.3f", seconds)) s")
                ToolGroup { toolButton("Delete") { model.deleteSelected() } }
            } else if let clip = model.selectedTrackClip, clip.kind == "audio" || clip.originKind == "placed" {
                caption(model.timeline?.assets[clip.assetId]?.filename ?? clip.assetId, "\(model.trackCode(clip.trackId)) · \(clip.kind)")
                ToolGroup { edgeButton("In", "in"); edgeButton("Out", "out") }
                ToolGroup {
                    toolButton("In −") { model.trimTrackClip(clip, edge: "in", deltaSeconds: -0.1) }
                    toolButton("In +") { model.trimTrackClip(clip, edge: "in", deltaSeconds: 0.1) }
                    toolButton("Out −") { model.trimTrackClip(clip, edge: "out", deltaSeconds: -0.1) }
                    toolButton("Out +") { model.trimTrackClip(clip, edge: "out", deltaSeconds: 0.1) }
                }
                ToolGroup {
                    toolButton("Split") { model.splitAtPlayhead() }
                    toolButton("Delete") { model.deleteSelected() }
                    toolButton("Unlink") { model.editTracks(["action": "unlink", "clip_id": clip.id]) }.disabled(clip.linkId == nil)
                }
            } else if let clip = model.selectedOverlay {
                caption(model.overlayName(clip), "\(model.trackCode(for: clip)) · "
                        + (clip.ownerSectionId == nil ? "manual · kept by fills" : "generated · section redo replaces it"))
                    .help("Trimming or moving a generated clip keeps its section ownership. Redo replaces its fragments. Undo restores the previous result.")
                ToolGroup { edgeButton("In", "in"); edgeButton("Out", "out") }
                ToolGroup {
                    toolButton("In −") { model.trimOverlay(clip, edge: "in", deltaSeconds: -0.1) }
                    toolButton("In +") { model.trimOverlay(clip, edge: "in", deltaSeconds: 0.1) }
                    toolButton("Out −") { model.trimOverlay(clip, edge: "out", deltaSeconds: -0.1) }
                    toolButton("Out +") { model.trimOverlay(clip, edge: "out", deltaSeconds: 0.1) }
                }
                ToolGroup {
                    toolButton("Split") { model.splitAtPlayhead() }
                    toolButton("Merge →") { model.mergeActiveWithNext() }.disabled(!model.canMergeOverlay(clip))
                    toolButton("Delete") { model.deleteSelected() }
                }
                ToolGroup {
                    ForEach([1.0, 1.25, 1.5, 2.0], id: \.self) { speed in
                        toolButton(String(format: "%g×", speed), on: abs(clip.speed - speed) < 0.001) { model.setOverlaySpeed(clip, speed: speed) }
                    }
                }
            } else if let seg = model.selectedSegment ?? model.activeSegment {
                caption(((model.timeline?.assets[seg.assetId]?.filename ?? seg.assetId) as NSString).deletingPathExtension,
                        "V1 · clip \(seg.segId)")
                    .help("clip \(seg.segId)")
                ToolGroup {
                    edgeButton("In", "in"); edgeButton("Out", "out")
                }
                .help("Which boundary ← / → nudge one frame")
                ToolGroup {
                    nudge("In −", seg.segId, "in", -step); nudge("In +", seg.segId, "in", step)
                    nudge("Out −", seg.segId, "out", -step); nudge("Out +", seg.segId, "out", step)
                }
                ToolGroup {
                    toolButton("Split", symbol: "arrow.left.and.right") { model.splitAtPlayhead() }
                        .help("Split at the playhead")
                    toolButton("Merge →") { model.mergeActiveWithNext() }
                        .help("Merge into the next clip (same take)")
                    toolButton("Pause") { model.restorePause(seg.segId, edge: "out") }
                        .help("Restore the trimmed pause after this clip")
                }
                ToolGroup {
                    Menu {
                        Button("Keep exactly") { model.setMark(seg, "keep-exactly") }
                        Button("Needs review") { model.setMark(seg, "needs-review") }
                        Button("Clear") { model.setMark(seg, "") }
                    } label: {
                        HStack(spacing: 4) {
                            Image(systemName: "flag").font(.system(size: 10))
                            Text("Mark")
                            Image(systemName: "chevron.down").font(.system(size: 7, weight: .bold))
                        }
                        .menuLabel()
                    }
                    .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize()
                }
                if let sid = seg.spanId, let spanSeg = model.segmentBySpan[sid], !spanSeg.alternates.isEmpty {
                    ToolGroup {
                        Menu {
                            ForEach(Array(spanSeg.alternates.enumerated()), id: \.offset) { _, alt in
                                Button("take \(alt.assetId) · \(String(format: "%.2f", alt.score))") {
                                    model.chooseAlternate(spanId: sid, alt)
                                }
                            }
                        } label: {
                            Text("Alt (\(spanSeg.alternates.count))").menuLabel()
                        }
                        .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize()
                    }
                }
            }
            if model.selection.count >= 2 {
                Text("\(model.selection.count) sel").font(.system(size: 11)).foregroundColor(GC.muted)
                ToolGroup {
                    Menu {
                        Button("Keep exactly") { model.markAllSelected("keep-exactly") }
                        Button("Needs review") { model.markAllSelected("needs-review") }
                        Button("Clear") { model.markAllSelected("") }
                    } label: {
                        Text("Mark all").menuLabel()
                    }
                    .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize()
                    toolButton("Merge run") { model.mergeSelectedRun() }
                        .help("Fold adjacent same-take selected clips into one")
                }
            }
            Spacer(minLength: 0)
            let orphans = model.editLog.filter { $0.status == "orphaned" }.count
            if orphans > 0 {
                Text("\(orphans) orphaned").font(.system(size: 11)).foregroundColor(GC.chipOrange)
                    .help("An edit's target no longer exists after reprocessing — review it")
            }
            if let ms = model.lastRebuildMs {
                Text(String(format: "rebuilt in %.0f ms", ms))
                    .font(.system(size: 11).monospacedDigit()).foregroundColor(GC.muted)
            }
        }
        .lineLimit(1)
    }

    private func caption(_ name: String, _ detail: String) -> some View {
        VStack(alignment: .leading, spacing: 1) {
            Text(name).font(.system(size: 12, weight: .semibold))
            Text(detail).font(.system(size: 11)).foregroundColor(GC.muted)
        }
        .frame(maxWidth: 170, alignment: .leading).padding(.trailing, 4)
    }

    private func nudge(_ label: String, _ segId: String, _ edge: String, _ ms: Int) -> some View {
        toolButton(label) { model.adjust(segId, edge: edge, deltaMs: ms) }
    }

    private func edgeButton(_ label: String, _ edge: String) -> some View {
        let on = model.selectedEdge == edge
        return Button(label) { model.selectedEdge = edge }
            .buttonStyle(ToolButtonStyle(on: on))
            .accessibilityAddTraits(on ? .isSelected : [])
    }

    private func toolButton(_ label: String, symbol: String? = nil, on: Bool = false, _ action: @escaping () -> Void) -> some View {
        Button(action: action) {
            HStack(spacing: 4) {
                if let symbol { Image(systemName: symbol).font(.system(size: 10)) }
                Text(label)
            }
        }
        .buttonStyle(ToolButtonStyle(on: on))
    }
}

private struct ToolButtonStyle: ButtonStyle {
    var on = false
    func makeBody(configuration: Configuration) -> some View { Label(configuration: configuration, on: on) }

    private struct Label: View {
        let configuration: Configuration
        let on: Bool
        @Environment(\.isEnabled) private var isEnabled

        var body: some View {
            configuration.label
                .font(.system(size: 12, weight: on ? .semibold : .regular))
                .foregroundColor(on ? GC.onAccent : isEnabled ? GC.text : GC.dim)
                .padding(.horizontal, 9).frame(height: 23)
                .background(on ? GC.accent : configuration.isPressed ? GC.hoverRow : Color.clear)
                .contentShape(Rectangle())
        }
    }
}

private extension View {
    func menuLabel() -> some View {
        font(.system(size: 12)).foregroundColor(GC.text).padding(.horizontal, 9).frame(height: 23)
    }
}

struct ToolGroup<Content: View>: View {
    @ViewBuilder let content: Content

    var body: some View {
        HStack(spacing: 0) {
            _VariadicView.Tree(DividedLayout()) { content }
        }
        .fixedSize()
        .background(GC.btnBg)
        .clipShape(RoundedRectangle(cornerRadius: 6))
        .overlay(RoundedRectangle(cornerRadius: 6).strokeBorder(GC.btnBorder, lineWidth: 0.5))
        .shadow(color: GC.btnShadow, radius: 0.75, y: 0.5)
    }
}

private struct DividedLayout: _VariadicView_MultiViewRoot {
    func body(children: _VariadicView.Children) -> some View {
        ForEach(children) { child in
            if child.id != children.first?.id {
                Rectangle().fill(GC.border).frame(width: 0.5)
            }
            child
        }
    }
}

// MARK: review queue (Phase 7) — everything that wants human eyes, grouped and
// seekable. Click a row to seek; check it off when reviewed (persists in the bundle).

// every kind review.assemble emits, decisions first, confirm-the-trim kinds after —
// a kind missing here would be counted in the badge but invisible in the panel
let reviewKindOrder = ["private-text", "low-confidence", "uncovered", "extra-line", "pacing-suggestion",
                       "bridged-gap", "possible-repeat", "possible-retake",
                       "qa-missing", "qa-repeat", "qa-silence", "qa-stale",
                       "rescued-paraphrase", "ad-lib", "trimmed-restart", "retake-trimmed",
                       "ambiguous-repeat", "abandoned-take",
                       "left-out",
                       "pause-tightened", "orphaned-op", "cut-report"]

func reviewKindLabel(_ k: String) -> String {
    switch k {
    case "private-text": return "Private text on screen (check before you publish)"
    case "low-confidence": return "Low confidence"
    case "ad-lib": return "Ad-libs (kept & marked)"
    case "uncovered": return "Uncovered sentences"
    case "extra-line": return "Left out: not in the script"
    case "pacing-suggestion": return "Pacing suggestions (optional drops)"
    case "bridged-gap": return "Bridged sentences (verify by ear)"
    case "possible-repeat": return "Possible repeats (verify)"
    case "possible-retake": return "Possible retakes (inspect)"
    case "qa-missing": return "QA: not heard in the render"
    case "qa-repeat": return "QA: repeated in the render"
    case "qa-silence": return "QA: long silences in the render"
    case "qa-stale": return "QA: outdated (re-run Output QA)"
    case "rescued-paraphrase": return "Rescued paraphrases (confirm wording)"
    case "trimmed-restart": return "Trimmed restarts (confirm)"
    case "retake-trimmed": return "Collapsed retakes (confirm)"
    case "ambiguous-repeat": return "Ambiguous repeats (both reads kept)"
    case "abandoned-take": return "Abandoned takes (dropped wholesale)"
    case "left-out": return "Left out of the retold script (check)"
    case "pause-tightened": return "Tightened pauses (confirm)"
    case "orphaned-op": return "Orphaned edits"
    case "cut-report": return "Cut report (worth a look)"
    default: return k
    }
}

struct ReviewPanel: View {
    @EnvironmentObject var model: AppModel
    var query = ""
    var body: some View {
        VStack(spacing: 0) {
            if !model.cutNumbers.isEmpty, model.has("talking_head") {
                Text(model.cutNumbers)
                    .font(.system(size: 12)).foregroundColor(GC.muted)
                    .lineLimit(1).minimumScaleFactor(0.8)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 14).padding(.vertical, 6)
                    .help("Zoomed and Small head are shares of the screencast time. Full face is the share of the video with the talking head full screen. Longest hold is the longest time with no cut, zoom, highlight or graphic.")
            }
            queue
        }
    }

    @ViewBuilder private var queue: some View {
        if model.reviewItems.isEmpty {
            VStack { Spacer(); Text("Nothing flagged for review 🎉")
                .foregroundColor(GC.muted); Spacer() }
                .frame(maxWidth: .infinity)
        } else {
            List {
                ForEach(reviewKindOrder, id: \.self) { kind in
                    let items = model.reviewItems.filter {
                        $0.kind == kind && AppModel.matchesFind($0.text + "\n" + $0.detail, query)
                    }
                    if !items.isEmpty {
                        Section(header: Text(reviewKindLabel(kind))
                            .font(.system(size: 13, weight: .medium)).foregroundColor(GC.text2)) {
                            ForEach(items) { row($0) }
                        }
                    }
                }
            }
            .listStyle(.plain)
            .scrollContentBackground(.hidden)
        }
    }

    @ViewBuilder private func row(_ item: ReviewItem) -> some View {
        HStack(alignment: .top, spacing: 8) {
            Text(item.atS.map { mmss($0) } ?? "")
                .font(.system(size: 11.5, weight: .medium, design: .monospaced)).foregroundColor(GC.muted)
                .frame(width: 52, alignment: .leading).padding(.top, 2)
            Toggle("", isOn: Binding(get: { item.reviewed },
                                     set: { model.markReviewed(item, $0) }))
                .labelsHidden().toggleStyle(.checkbox)
            VStack(alignment: .leading, spacing: 2) {
                Text(item.text.isEmpty ? item.detail : item.text)
                    .font(.system(size: 15)).lineLimit(["left-out", "extra-line"].contains(item.kind) ? nil : 2)
                    .foregroundColor(item.reviewed ? GC.muted : GC.text)
                    .strikethrough(item.reviewed)
                Text(item.detail).font(.system(size: 12)).foregroundColor(GC.muted).lineLimit(2)
                if item.kind == "extra-line" {
                    HStack(spacing: 6) {
                        Button("Hear") { model.hear(item) }
                            .help("Play this line from the recording")
                        if item.canPutBack == true {
                            Button("Put back") { model.putBack(item) }
                                .help("Add this line to the cut, next to the closest clip from the same take (⌘Z undoes)")
                        }
                    }
                    .buttonStyle(.bordered).controlSize(.small).padding(.top, 2)
                }
            }
            if item.kind == "pacing-suggestion", let sid = item.spanId, !item.reviewed {
                Button("Drop") { model.dropSpan(sid) }
                    .buttonStyle(.bordered).controlSize(.small)
                    .help("Remove this sentence from the cut (⌘Z undoes; the checkbox dismisses instead)")
            }
            Spacer()
            if item.atS != nil || item.spanId != nil {
                Image(systemName: "arrow.right.circle").foregroundColor(GC.accent)
            }
        }
        .contentShape(Rectangle())
        .onTapGesture { model.seek(to: item) }
        .padding(.vertical, 1)
    }
}

struct ShortcutKeys: NSViewRepresentable {
    @EnvironmentObject var model: AppModel

    func makeCoordinator() -> Coordinator { Coordinator(model: model) }

    func makeNSView(context: Context) -> NSView {
        let view = NSView()
        context.coordinator.monitor = NSEvent.addLocalMonitorForEvents(matching: [.keyDown, .leftMouseDown, .rightMouseDown]) { [weak view, weak coordinator = context.coordinator] event in
            guard let view, let coordinator else { return event }
            return coordinator.handle(event, in: view.window)
        }
        return view
    }

    func updateNSView(_ view: NSView, context: Context) {}

    static func dismantleNSView(_ view: NSView, coordinator: Coordinator) {
        if let monitor = coordinator.monitor { NSEvent.removeMonitor(monitor) }
        coordinator.monitor = nil
    }

    class Coordinator {
        let model: AppModel
        var monitor: Any?

        init(model: AppModel) { self.model = model }

        @MainActor
        func handle(_ event: NSEvent, in window: NSWindow?, pasteboard: NSPasteboard = .general) -> NSEvent? {
            guard let window, event.window === window, window.isKeyWindow,
                  window.attachedSheet == nil else { return event }
            if event.type == .leftMouseDown || event.type == .rightMouseDown {
                if let box = window.firstResponder as? ChatTextView, let input = box.enclosingScrollView,
                   !input.bounds.contains(input.convert(event.locationInWindow, from: nil)) {
                    window.makeFirstResponder(window)
                }
                return event
            }
            let modifiers = event.modifierFlags.intersection([.command, .control, .option, .shift])
            if modifiers == .command, event.keyCode == 36 {
                if window.firstResponder is ChatTextView { model.sendChatDraft() }
                else if model.phase == .review { model.openCoverageSheet() }
                return nil
            }
            let copyingTime = modifiers == [.command, .shift] && (event.charactersIgnoringModifiers?.lowercased() == "c" || event.keyCode == 8)
            guard !(window.firstResponder is NSTextView) || window.firstResponder is ChatTextView && copyingTime else { return event }
            if let command = ClipClipboardCommand(event), model.performClipboard(command, in: window) { return nil }
            if model.timeline?.trackLayout != nil {
                let key = event.charactersIgnoringModifiers?.lowercased()
                if modifiers == .command, key == "k" { model.splitAtPlayhead(); return nil }
                var toolKey = key
                if let key, key.unicodeScalars.contains(where: { !$0.isASCII && CharacterSet.letters.contains($0) }) {
                    switch event.keyCode {
                    case 9: toolKey = "v"
                    case 0: toolKey = "a"
                    case 15: toolKey = "r"
                    case 8: toolKey = "c"
                    default: break
                    }
                }
                if modifiers.isEmpty || modifiers == .shift && toolKey == "a" {
                    let tool: TimelineTool?
                    switch toolKey {
                    case "v": tool = .selection
                    case "a": tool = .trackSelect(modifiers.contains(.shift) ? .backward : .forward)
                    case "r": tool = .rateStretch
                    case "c": tool = .razor
                    default: tool = nil
                    }
                    if let tool { model.chooseTimelineTool(tool); return nil }
                }
            }
            if model.timeline?.trackLayout != nil, modifiers == .command || modifiers == [.command, .shift] {
                switch event.charactersIgnoringModifiers {
                case "=", "+": model.timelineZoom.zoom(by: 1.25, playheadS: model.playheadS); return nil
                case "-" where modifiers == .command: model.timelineZoom.zoom(by: 0.8, playheadS: model.playheadS); return nil
                case "0" where modifiers == .command: model.timelineZoom.zoom(by: 0, playheadS: model.playheadS); return nil
                default: break
                }
            }
            if let command = TrackCommand(event, modifiers: modifiers), let track = model.selectedTrack {
                model.perform(command, on: track)
                return nil
            }
            if modifiers == .command, event.charactersIgnoringModifiers?.lowercased() == "d", model.timeline?.trackLayout != nil {
                model.addDefaultClipFades()
                return nil
            }
            if modifiers == .command, event.charactersIgnoringModifiers == "e" {
                model.showExportOptions()
                return nil
            }
            if modifiers == .command, event.charactersIgnoringModifiers == "l", let clip = model.selectedTrackClip {
                model.toggleTrackClipLink(clip)
                return nil
            }
            if model.sidePanel == .clip, modifiers == [.command, .shift], event.charactersIgnoringModifiers?.lowercased() == "r" {
                model.revealSelectedClip()
                return nil
            }
            if model.sidePanel == .clip, modifiers == .option, let key = event.charactersIgnoringModifiers, key == "\u{f700}" || key == "\u{f701}" {
                model.selectAdjacentClip(key == "\u{f700}" ? -1 : 1)
                return nil
            }
            if copyingTime {
                model.copyPlayheadTime(to: pasteboard)
                return nil
            }
            guard modifiers.isEmpty else { return event }
            switch event.charactersIgnoringModifiers {
            case "\u{f700}": model.jumpToCut(-1)
            case "\u{f701}": model.jumpToCut(1)
            case " ": model.togglePlay()
            case "j": model.playReverse()
            case "k": model.pausePlayback()
            case "l": model.playForward()
            case "d": model.selectClipAtPlayhead()
            case "\u{f702}": model.nudgeSelectedEdge(frames: -1)
            case "\u{f703}": model.nudgeSelectedEdge(frames: 1)
            case "\u{7f}", "\u{f728}": model.deleteSelected()
            case "\u{1b}":
                model.cancelTimelineGesture()
                if model.renamingTrackID != nil { model.renamingTrackID = nil }
                else if model.toast != nil { model.toast = nil }
                else { model.clearSelection() }
            case "t", "[", "]": if model.sidePanel != .clip || !model.editSelectedOverlay(key: event.charactersIgnoringModifiers ?? "") { return event }
            default: return event
            }
            return nil
        }
    }
}

// MARK: player surface — AVPlayerLayer (Core Animation), NOT AVKit VideoPlayer,
// which aborts at runtime from a bundle-less SwiftPM executable (4a verdict §3).

final class PlayerNSView: NSView {
    fileprivate let playerLayer = AVPlayerLayer()
    init(player: AVPlayer) {
        super.init(frame: .zero)
        wantsLayer = true
        playerLayer.player = player
        playerLayer.videoGravity = .resizeAspect
        layer = playerLayer
    }
    required init?(coder: NSCoder) { nil }
    override func layout() { super.layout(); playerLayer.frame = bounds }
}

struct PlayerSurface: NSViewRepresentable {
    let player: AVPlayer
    func makeNSView(context: Context) -> PlayerNSView { PlayerNSView(player: player) }
    func updateNSView(_ nsView: PlayerNSView, context: Context) { nsView.playerLayer.player = player }
}

// Pinch and option+scroll-to-zoom plumbing (same "invisible AppKit shim" idea as ShortcutKeys).
// A hit-test-transparent overlay + one local event monitor: a pinch or option-scroll over
// the strip is consumed and turned into a zoom factor; plain scroll passes through so
// the ScrollView pans untouched. scrollingDeltaY > 0 (scroll up) = zoom in.
struct ScrollZoomCatcher: NSViewRepresentable {
    var zoom: TimelineZoom?
    let onZoom: (Double) -> Void

    func makeCoordinator() -> Coordinator { Coordinator() }
    func makeNSView(context: Context) -> NSView {
        let v = PassthroughView()
        context.coordinator.view = v
        context.coordinator.onZoom = onZoom
        context.coordinator.zoom = zoom
        zoom?.anchor = context.coordinator
        context.coordinator.install()
        return v
    }
    func updateNSView(_ nsView: NSView, context: Context) {
        let coordinator = context.coordinator
        coordinator.onZoom = onZoom
        if coordinator.zoomWaiting { DispatchQueue.main.async { coordinator.applyWaiting() } }
    }
    static func dismantleNSView(_ nsView: NSView, coordinator: Coordinator) {
        if coordinator.zoom?.anchor === coordinator { coordinator.zoom?.anchor = nil }
        coordinator.remove()
    }

    final class PassthroughView: NSView {
        var pendingOrigin: NSPoint?
        override func hitTest(_ point: NSPoint) -> NSView? { nil }   // clicks fall through to SwiftUI
        override func layout() {
            super.layout()
            guard let origin = pendingOrigin, let scroll = enclosingScrollView else { return }
            pendingOrigin = nil
            scroll.contentView.scroll(to: scroll.contentView.constrainBoundsRect(NSRect(origin: origin, size: scroll.contentView.bounds.size)).origin)
            scroll.reflectScrolledClipView(scroll.contentView)
        }
    }

    @MainActor
    final class Coordinator {
        static let joinDelay = 0.004
        static let joinLimit = 16
        static var restDelay = 0.12
        weak var view: PassthroughView?
        weak var zoom: TimelineZoom?
        var onZoom: ((Double) -> Void)?
        private var monitor: Any?
        private var waiting: (level: Double, left: Double, events: Int)?
        private var timer: DispatchWorkItem?
        private var scroll: NSScrollView? { view?.enclosingScrollView }
        var zoomWaiting: Bool { waiting != nil }
        var shown: (level: Double, left: Double) {
            (waiting?.level ?? zoom?.pointsPerSecond ?? 1, waiting?.left ?? view?.pendingOrigin?.x ?? scroll?.contentView.bounds.minX ?? 0)
        }

        func scroll(toX x: Double) {
            guard let view else { return }
            view.pendingOrigin = NSPoint(x: x, y: scroll?.contentView.bounds.minY ?? 0)
            view.needsLayout = true
        }

        func zoom(by factor: Double, playheadX: Double) {
            guard let lane = scroll?.contentView.bounds.width else { return }
            let offset = playheadX-shown.left
            applyZoom(by: factor, at: (0...lane).contains(offset) ? offset : lane/2)
        }

        func applyZoom(by factor: Double, at offset: Double) {
            add(factor, at: offset)
            commit()
        }

        func queueZoom(by factor: Double, at offset: Double) {
            add(factor, at: offset)
            guard let waiting else { return }
            let drawn = stretch()
            timer?.cancel()
            // A count, not an age: a slow layout ages waiting events too.
            if !drawn, waiting.events >= Self.joinLimit { return applyWaiting() }
            let timer = DispatchWorkItem { [weak self] in self?.applyWaiting() }
            self.timer = timer
            DispatchQueue.main.asyncAfter(deadline: .now()+(drawn ? Self.restDelay : Self.joinDelay), execute: timer)
        }

        func applyWaiting() {
            guard zoomWaiting else { return }
            CATransaction.begin()
            CATransaction.setDisableActions(true)
            commit()
            view?.window?.contentView?.layoutSubtreeIfNeeded()
            CATransaction.commit()
        }

        private func add(_ factor: Double, at offset: Double) {
            let (level, left) = shown, next = zoom?.clamped(level*factor) ?? level*factor
            guard next != level else { return }
            let end = zoom.map { $0.stripWidth(totalSeconds: $0.totalSeconds, at: next)-$0.laneWidth } ?? .infinity
            waiting = (next, min(max((left+offset)*next/level-offset, 0), end), (waiting?.events ?? 0)+1)
        }

        private func stretch() -> Bool {
            guard let waiting, let zoom, let scroll, let document = scroll.documentView, let layer = document.layer,
                  view?.pendingOrigin == nil, NSEvent.pressedMouseButtons & 1 == 0 else { return false }
            let bounds = scroll.contentView.bounds, width = document.frame.width, factor = waiting.level/zoom.pointsPerSecond
            guard (0.67...1.5).contains(factor), abs(width-zoom.stripWidth(totalSeconds: zoom.totalSeconds, at: zoom.pointsPerSecond)) <= 1,
                  waiting.left/factor >= bounds.minX-bounds.width/2,
                  (waiting.left+bounds.width)/factor <= min(bounds.maxX+bounds.width/2, width) else { return false }
            CATransaction.begin()
            CATransaction.setDisableActions(true)
            layer.sublayerTransform = CATransform3DMakeAffineTransform(CGAffineTransform(a: factor, b: 0, c: 0, d: 1, tx: bounds.minX-waiting.left, ty: 0))
            CATransaction.commit()
            return true
        }

        private func commit() {
            guard let waiting else { return }
            self.waiting = nil
            timer?.cancel()
            onZoom?(waiting.level)
            scroll?.documentView?.layer?.sublayerTransform = CATransform3DIdentity
            scroll(toX: waiting.left)
        }

        func install() {
            monitor = NSEvent.addLocalMonitorForEvents(matching: [.scrollWheel, .magnify, .leftMouseDown, .rightMouseDown, .otherMouseDown]) { [weak self] event in
                guard let self else { return event }
                return self.handle(event)
            }
        }

        func handle(_ event: NSEvent) -> NSEvent? {
            let scrolling = event.type == .scrollWheel
            if event.type == .magnify || scrolling && event.modifierFlags.contains(.option), let view, let window = view.window, event.window == window {
                let p = view.convert(event.locationInWindow, from: nil)
                if view.bounds.contains(p) {
                    let factor = scrolling ? exp(Double(event.scrollingDeltaY) * 0.01) : 1 + Double(event.magnification)
                    if factor != 1 { queueZoom(by: factor, at: p.x-view.visibleRect.minX) }
                    if !scrolling, !event.phase.isDisjoint(with: [.ended, .cancelled]) { applyWaiting() }
                    return nil
                }
            }
            // Two resting fingers send plain scrolls that do not move.
            if event.type != .magnify, !scrolling || event.scrollingDeltaX != 0 || event.scrollingDeltaY != 0 { applyWaiting() }
            return event
        }

        func remove() {
            timer?.cancel()
            if let waiting, let zoom { DispatchQueue.main.async { zoom.pointsPerSecond = zoom.clamped(waiting.level) } }
            waiting = nil
            if let m = monitor { NSEvent.removeMonitor(m); monitor = nil }
        }
    }
}
