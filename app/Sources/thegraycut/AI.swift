import AppKit
import AVFoundation
import SwiftUI
import UniformTypeIdentifiers

struct AIResult: Decodable {
    let runId: String
    let summary: String
}

struct AIProvider: Decodable, Identifiable {
    let provider: String
    let installed: Bool
    let path: String?
    let version: String?
    let error: String?
    let signedIn: Bool?
    var id: String { provider }
    var name: String { provider == "claude" ? "Claude Code" : "Codex" }
}

struct AIProviders: Decodable { let providers: [AIProvider] }
struct AIModel: Decodable, Identifiable {
    let id: String
    let name: String
    let efforts: [String]
    let defaultEffort: String?
}
struct AIModels: Decodable { let models: [AIModel] }
struct AIModelCheck: Decodable { let model: String; let version: String }
struct ContextFile: Decodable, Identifiable { let id: String; let name: String; var size: Int? = nil }
struct ContextFiles: Decodable { let files: [ContextFile] }
struct KeepConstraint: Decodable, Identifiable {
    let id: String
    let assetId: String
    let start: Double
    let end: Double
    let reason: String
}
struct KeepConstraints: Decodable { let constraints: [KeepConstraint] }
struct ContextCandidate: Decodable, Identifiable {
    let path: String
    let name: String
    let supported: Bool
    let reason: String
    var size: Int? = nil
    var id: String { path }
}
struct ContextCandidates: Decodable { let files: [ContextCandidate] }

func savedChoiceLabel(_ saved: String, in offered: [String]?) -> String? {
    guard !saved.isEmpty, offered?.contains(saved) != true else { return nil }
    return offered == nil ? saved : "\(saved) (unavailable)"
}

func savedEffortLabel(_ effort: String, for model: String, in models: [AIModel]?) -> String? {
    savedChoiceLabel(effort.capitalized, in: models.map { list in
        list.first { $0.id == model }?.efforts.map(\.capitalized) ?? []
    })
}

struct AISettingsSection: View {
    @ObservedObject private var settings = AppSettings.shared
    @EnvironmentObject private var model: AppModel
    @State private var providers: [AIProvider] = []
    @State private var models: [AIModel]?
    @State private var busy = false
    @State private var failure: String?
    @State private var client: EngineClient?
    @State private var checked: String?
    @State private var testing = false

    private var selectedModel: AIModel? { models?.first { $0.id == settings.aiModel } }
    private var effortAvailable: Bool {
        settings.aiEffort.isEmpty || selectedModel?.efforts.contains(settings.aiEffort) == true
    }

    private var installation: AIProvider? { providers.first { $0.provider == settings.aiProvider } }

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            SettingsHeader(title: "AI editing",
                           lede: "Shared by every project. Uses the selected CLI’s existing login.")
            VStack(spacing: 0) {
                GCFormRow(label: "Provider", divider: false) {
                    Picker("Provider", selection: $settings.aiProvider) {
                        ForEach(providers.isEmpty ? [settings.aiProvider] : providers.map(\.provider), id: \.self) { id in
                            Text(id == "claude" ? "Claude Code" : "Codex").tag(id)
                                .disabled(providers.first { $0.provider == id }.map { !$0.installed || $0.error != nil } ?? false)
                        }
                    }
                    .labelsHidden().frame(width: 210).disabled(busy)
                }
                HStack(spacing: 16) {
                    HStack(spacing: 8) {
                        Circle().fill(installation.map { $0.installed && $0.error == nil ? GC.coverage : GC.warn } ?? GC.dim)
                            .frame(width: 7, height: 7)
                        installationText.font(.system(size: 12.5)).lineLimit(2).textSelection(.enabled)
                    }
                    Spacer(minLength: 8)
                    Button("Check again") { Task { await refresh() } }.disabled(busy)
                }
                .padding(.horizontal, 12).frame(minHeight: 44).gcRowDivider()
                GCFormRow(label: "Executable path", detail: "Leave empty to detect automatically") {
                    TextField("Automatic", text: $settings.aiExecutable)
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 12, design: .monospaced))
                        .frame(width: 230).disabled(busy)
                }
            }
            .gcGroup()
            VStack(alignment: .leading, spacing: 0) {
                VStack(spacing: 0) {
                    GCFormRow(label: "Model", divider: false) {
                        Picker("Model", selection: $settings.aiModel) {
                            Text("Choose a model…").tag("")
                            ForEach(models ?? []) { Text($0.name).tag($0.id) }
                            if let label = savedChoiceLabel(settings.aiModel, in: models?.map(\.id)) {
                                Text(label).tag(settings.aiModel).disabled(true)
                            }
                        }
                        .labelsHidden().frame(width: 210)
                        .overlay(RoundedRectangle(cornerRadius: 6)
                            .strokeBorder(settings.aiModel.isEmpty ? GC.warn : Color.clear, lineWidth: 1.5)
                            .padding(-2).allowsHitTesting(false))
                        .disabled(busy || models?.isEmpty != false)
                    }
                    GCFormRow(label: "Effort",
                              detail: settings.aiModel.isEmpty ? "Available once a model is chosen" : nil) {
                        Picker("Effort", selection: $settings.aiEffort) {
                            Text(selectedModel?.defaultEffort.map { "Provider default (\($0))" } ?? "Provider default").tag("")
                            ForEach(selectedModel?.efforts ?? [], id: \.self) { Text($0.capitalized).tag($0) }
                            if let label = savedEffortLabel(settings.aiEffort, for: settings.aiModel, in: models) {
                                Text(label).tag(settings.aiEffort).disabled(true)
                            }
                        }
                        .labelsHidden().frame(width: 210)
                        .disabled(busy || selectedModel == nil)
                    }
                }
                .gcGroup()
                GCHint(text: "Effort levels come from the selected model; their meaning differs between providers.")
            }
            VStack(spacing: 0) {
                GCFormRow(label: "Run limit", detail: "Stop an AI edit that runs longer than this", divider: false) {
                    Stepper("\(settings.aiMinutes) min", value: $settings.aiMinutes, in: 1...1440)
                        .font(.system(size: 13).monospacedDigit())
                }
                GCFormRow(label: "Test connection", detail: "Sends a tiny prompt to the selected model") {
                    if testing { ProgressView().controlSize(.small) }
                    Button("Test model") { Task { await checkModel() } }
                        .disabled(busy || selectedModel == nil || !effortAvailable)
                }
            }
            .gcGroup()
            VStack(alignment: .leading, spacing: 0) {
                GCFormRow(label: "FocuSee folder",
                          detail: settings.focuseeFolder.isEmpty ? "Only next to each screencast"
                              : (settings.focuseeFolder as NSString).abbreviatingWithTildeInPath, divider: false) {
                    Button("Choose…") { chooseFocuseeFolder() }
                    Button("Clear") { settings.focuseeFolder = "" }.disabled(settings.focuseeFolder.isEmpty)
                }
                .gcGroup()
                GCHint(text: "Clicks from a FocuSee project with the same name as a screencast help the AI choose where to zoom.")
            }
            if busy && !testing { ProgressView().controlSize(.small) }
            if let checked {
                Label(checked, systemImage: "checkmark.circle.fill")
                    .foregroundColor(GC.coverage).font(.system(size: 12.5)).textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let failure { GCNotice(failure) }
        }
        .onChange(of: settings.aiProvider) { _ in
            models = nil
            settings.aiExecutable = ""
            settings.aiModel = ""
            Task { await refresh() }
        }
        .onChange(of: settings.focuseeFolder) { _ in if model.phase == .review { Task { await model.refreshBroll() } } }
        .onChange(of: settings.aiModel) { _ in checked = nil; failure = nil }
        .onChange(of: settings.aiEffort) { _ in checked = nil; failure = nil }
        .onChange(of: settings.aiExecutable) { _ in checked = nil; failure = nil }
        .task { await refresh() }
        .onDisappear { client?.terminate() }
    }

    private func chooseFocuseeFolder() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.prompt = "Choose"
        if panel.runModal() == .OK, let url = panel.url { settings.focuseeFolder = url.path }
    }

    @ViewBuilder private var installationText: some View {
        if let installation {
            if let error = installation.error {
                Text(error).foregroundColor(GC.text2)
            } else if let path = installation.path {
                (Text("Found ") + Text(path).font(.system(size: 11.5, design: .monospaced)).foregroundColor(GC.muted)
                 + Text(" · \(installation.version ?? "unknown version")"))
                    .foregroundColor(GC.text2)
            } else {
                Text("Not installed. Install this provider or set its executable below.").foregroundColor(GC.text2)
            }
        } else {
            Text(busy ? "Looking for the provider…" : "Provider not checked yet").foregroundColor(GC.muted)
        }
    }

    private func refresh() async {
        guard !busy else { return }
        busy = true; failure = nil; checked = nil
        let engine = EngineClient()
        client = engine
        defer { engine.terminate(); client = nil; busy = false }
        do {
            try engine.start()
            providers = try await engine.call("ai.providers", ["executables": settings.aiExecutables], as: AIProviders.self).providers
            guard providers.contains(where: { $0.provider == settings.aiProvider && $0.installed && $0.error == nil }) else { models = nil; return }
            var params: [String: Any] = ["provider": settings.aiProvider]
            if !settings.aiExecutable.isEmpty { params["executable"] = settings.aiExecutable }
            models = try await engine.call("ai.models", params, as: AIModels.self).models
        } catch { models = nil; failure = "Could not load AI models: \(error)" }
    }

    private func checkModel() async {
        guard !busy else { return }
        busy = true; testing = true; failure = nil; checked = nil
        let engine = EngineClient()
        client = engine
        defer { engine.terminate(); client = nil; busy = false; testing = false }
        do {
            try engine.start()
            var params: [String: Any] = ["provider": settings.aiProvider, "model": settings.aiModel]
            if !settings.aiEffort.isEmpty { params["effort"] = settings.aiEffort }
            if !settings.aiExecutable.isEmpty { params["executable"] = settings.aiExecutable }
            let result = try await engine.call("ai.check", params, as: AIModelCheck.self)
            checked = "Test passed — \(result.model)\nText, images, and editing tools work. Requested effort: \(settings.aiEffort.isEmpty ? "provider default" : settings.aiEffort)."
        } catch { failure = "Model check failed: \(error)" }
    }
}

func fileSymbol(_ name: String) -> String {
    switch (name as NSString).pathExtension.lowercased() {
    case "png", "jpg", "jpeg": return "photo"
    case "json", "js", "mjs": return "chevron.left.forwardslash.chevron.right"
    case "srt": return "captions.bubble"
    default: return "doc.text"
    }
}

struct AIContextView: View {
    @EnvironmentObject var model: AppModel
    var inCard = false
    var compact = false
    @State private var candidates: [ContextCandidate] = []
    @State private var folderName = ""
    @State private var folderOwner: UUID?
    @State private var showFolder = false
    @State private var loading = false
    @State private var dropTargeted = false
    @State private var showAll = false

    private var files: [(id: String, name: String, size: Int?, pending: Bool, remove: () -> Void)] {
        model.aiAttachments.map { file in (file.id, file.name, file.size, false, { model.removeAIContext(file.id) }) }
        + model.aiContextURLs.map { url in
            (url.path, url.lastPathComponent,
             model.aiContextSizes[url], true,
             { model.removePendingAIContext(url) })
        }
    }

    var body: some View {
        let files = files
        let limit = compact ? 2 : 3
        let shown = showAll ? files : Array(files.prefix(limit))
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 6) {
                if inCard { Image(systemName: "paperclip").foregroundColor(GC.accent) }
                Text("Reference files").fontWeight(.semibold).foregroundColor(inCard ? GC.text2 : GC.muted)
                if !compact && !files.isEmpty {
                    Text("\(files.count) · \(AppModel.byteSize(files.compactMap(\.size).reduce(0, +)))")
                        .foregroundColor(GC.muted)
                }
                Spacer(minLength: 0)
                if inCard { actions }
            }
            .font(.system(size: inCard ? 12 : 11.5))
            .padding(.horizontal, inCard ? 0 : 2)
            if files.isEmpty {
                Text("Drop Markdown, text, SRT, JSON, PNG or JPEG files here")
                    .font(.system(size: 12)).foregroundColor(GC.muted)
                    .multilineTextAlignment(.center).padding(.horizontal, 12)
                    .frame(maxWidth: .infinity).frame(height: compact ? 60 : 84)
                    .background(dropTargeted ? GC.accent.opacity(0.12) : GC.fieldInset)
                    .cornerRadius(7)
                    .overlay(RoundedRectangle(cornerRadius: 7).strokeBorder(dropTargeted ? GC.accent : GC.border,
                                style: StrokeStyle(lineWidth: 1, dash: [4, 3])))
            } else {
                VStack(spacing: 0) {
                    ForEach(shown, id: \.id) { file in
                        ReferenceRow(name: file.name, size: file.size, pending: file.pending, remove: file.remove)
                            .gcRowDivider(file.id != shown.first?.id)
                    }
                    if files.count > limit {
                        Button(showAll ? "Show fewer" : "Show \(files.count - limit) more") { showAll.toggle() }
                            .buttonStyle(.plain).font(.system(size: 11.5)).foregroundColor(GC.accentText)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.leading, 33).padding(.top, 6).padding(.bottom, 7)
                            .gcRowDivider()
                    }
                }
                .gcGroup()
                .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(GC.accent, lineWidth: dropTargeted ? 1 : 0))
            }
            if !inCard { actions.padding(.top, 2) }
            Label("Selected content may be sent to your AI provider. Files are copied into the project.", systemImage: "lock.shield")
                .font(.system(size: 11)).foregroundColor(GC.muted)
                .fixedSize(horizontal: false, vertical: true)
                .padding(.horizontal, inCard ? 0 : 2).padding(.top, 2)
            if model.aiContextImporting {
                Label("Importing reference files…", systemImage: "arrow.down.doc").font(.caption).foregroundColor(GC.muted)
            }
            if model.aiBusy || model.brollBusy {
                Text("This run keeps its captured files. Add or remove files after it finishes.")
                    .font(.caption).foregroundColor(GC.muted)
            }
        }
        .padding(inCard ? 12 : 0)
        .background(inCard ? GC.groupBg : .clear).cornerRadius(10)
        .overlay(RoundedRectangle(cornerRadius: 10).strokeBorder(inCard ? GC.border2 : .clear, lineWidth: 0.5))
        .disabled(!model.canChangeAIContext)
        .onDrop(of: [.fileURL], isTargeted: $dropTargeted) { providers in
            model.dropAIContext(providers)
        }
        .sheet(isPresented: $showFolder) {
            ReferencePicker(folder: folderName, candidates: candidates) {
                if folderOwner == model.aiContextOwner { model.addAIContext($0) }
            }
        }
        .onChange(of: model.aiContextOwner) { _ in showFolder = false; loading = false; folderOwner = nil }
    }

    private var actions: some View {
        HStack(spacing: 5) {
            Button("Add files…") { pickFiles() }
            Button("Choose from folder…") { pickFolder() }
            if loading { ProgressView().controlSize(.mini) }
        }
        .buttonStyle(GCButtonStyle(variant: .sm))
        .disabled(loading)
    }

    private func pickFiles() {
        let owner = model.aiContextOwner
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = true
        panel.canChooseDirectories = false
        panel.allowedContentTypes = AppModel.referenceExtensions.compactMap { UTType(filenameExtension: $0) }
        if panel.runModal() == .OK, owner == model.aiContextOwner { model.addAIContext(panel.urls) }
    }

    private func pickFolder() {
        let owner = model.aiContextOwner
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true; panel.canChooseFiles = false
        guard panel.runModal() == .OK, owner == model.aiContextOwner, let url = panel.url else { return }
        loading = true
        Task {
            let engine = EngineClient()
            defer {
                engine.terminate()
                if model.aiContextOwner == owner { loading = false }
            }
            do {
                try engine.start()
                let files = try await engine.call("context.folder", ["path": url.path,
                    "selected_ids": model.aiAttachments.map(\.id)], as: ContextCandidates.self).files
                guard model.aiContextOwner == owner, model.canChangeAIContext else { return }
                let paths = Set(model.aiContextURLs.map { $0.standardizedFileURL.path })
                candidates = files.map { file in
                    var candidate = file
                    if paths.contains(URL(fileURLWithPath: file.path).standardizedFileURL.path) {
                        candidate = ContextCandidate(path: file.path, name: file.name, supported: false,
                                                     reason: "Already added", size: file.size)
                    }
                    return candidate
                }
                folderName = url.lastPathComponent
                folderOwner = owner
                showFolder = true
            } catch {
                if model.aiContextOwner == owner { model.errorMessage = "Could not read context folder: \(error)" }
            }
        }
    }
}

private struct ReferenceRow: View {
    let name: String
    let size: Int?
    let pending: Bool
    let remove: () -> Void
    @State private var hover = false

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: fileSymbol(name)).font(.system(size: 12)).foregroundColor(GC.muted).frame(width: 15)
            Text(name).foregroundColor(GC.text).lineLimit(1).truncationMode(.middle).help(name)
            Spacer(minLength: 4)
            if pending { Text("Pending copy").font(.system(size: 10.5)).foregroundColor(GC.warn) }
            if let size { Text(AppModel.byteSize(size)).font(.system(size: 11).monospacedDigit()).foregroundColor(GC.muted) }
            Button(action: remove) {
                Image(systemName: "xmark.circle.fill").foregroundColor(hover ? GC.dim : .clear)
            }
            .buttonStyle(.plain).accessibilityLabel("Remove \(name)")
        }
        .font(.system(size: 12.5)).padding(.horizontal, 10).frame(height: 28)
        .contentShape(Rectangle()).onHover { hover = $0 }
    }
}

struct ReferencePicker: View {
    let folder: String
    let candidates: [ContextCandidate]
    let attach: ([URL]) -> Void
    private let groups: [(dir: String, files: [ContextCandidate])]
    @Environment(\.dismiss) private var dismiss
    @State private var selected = Set<String>()
    @State private var filter = ""
    @State private var collapsed = Set<String>()
    @State private var cursor: String?
    @FocusState private var filterFocused: Bool

    private enum Mark { case on, off, mixed }

    init(folder: String, candidates: [ContextCandidate], attach: @escaping ([URL]) -> Void) {
        self.folder = folder
        self.candidates = candidates
        self.attach = attach
        let grouped = Dictionary(grouping: candidates) { ($0.name as NSString).deletingLastPathComponent }
        groups = grouped.sorted { ($0.key.isEmpty ? 1 : 0, $0.key) < ($1.key.isEmpty ? 1 : 0, $1.key) }
            .map { ($0.key, $0.value) }
    }

    private var supported: [ContextCandidate] { candidates.filter(\.supported) }
    private var visible: [ContextCandidate] { candidates.filter { AppModel.matchesFind($0.name, filter) } }
    private var directories: [(dir: String, files: [ContextCandidate])] {
        filter.isEmpty ? groups : groups.compactMap { group in
            let files = group.files.filter { AppModel.matchesFind($0.name, filter) }
            return files.isEmpty ? nil : (group.dir, files)
        }
    }
    private var selectedSize: Int {
        candidates.filter { selected.contains($0.path) }.compactMap(\.size).reduce(0, +)
    }
    private var rowIDs: [String] {
        directories.flatMap { group in
            (group.dir.isEmpty ? [] : ["folder:" + group.dir])
            + (filter.isEmpty && collapsed.contains(group.dir) ? [] : group.files.map(\.path))
        }
    }

    var body: some View {
        let directories = directories, all = mark(candidates)
        return VStack(alignment: .leading, spacing: 0) {
            VStack(alignment: .leading, spacing: 3) {
                Text("Choose reference files").font(.system(size: 15, weight: .semibold)).foregroundColor(GC.text)
                Text("\(folder) · \(candidates.count) files, \(supported.count) supported")
                    .font(.system(size: 12)).foregroundColor(GC.muted)
            }
            .padding(.horizontal, 20).padding(.top, 18).padding(.bottom, 14)
            HStack(spacing: 12) {
                HStack(spacing: 7) {
                    Image(systemName: "magnifyingglass").font(.system(size: 12)).foregroundColor(GC.dim)
                    TextField("Filter files", text: $filter).textFieldStyle(.plain).font(.system(size: 13))
                        .focused($filterFocused)
                }
                .padding(.horizontal, 9).frame(height: 28)
                .gcInset(radius: 7)
                Button { toggle(candidates) } label: {
                    HStack(spacing: 7) { box(all); Text("Select all supported") }
                        .font(.system(size: 12.5)).foregroundColor(GC.text2)
                }
                .buttonStyle(.plain).disabled(supported.isEmpty)
                .accessibilityValue(all == .on ? "All selected" : all == .mixed ? "Partly selected" : "None selected")
            }
            .padding(.horizontal, 20).padding(.bottom, 12)
            ScrollViewReader { proxy in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: 0) {
                        if directories.isEmpty {
                            Text("No files match this filter").font(.system(size: 12.5)).foregroundColor(GC.muted)
                                .frame(maxWidth: .infinity).padding(24)
                        }
                        ForEach(directories, id: \.dir) { group in
                            if !group.dir.isEmpty { directoryRow(group.dir, group.files) }
                            if group.dir.isEmpty || !filter.isEmpty || !collapsed.contains(group.dir) {
                                ForEach(group.files) { fileRow($0, nested: !group.dir.isEmpty) }
                            }
                        }
                    }
                    .padding(.vertical, 6)
                }
                .onChange(of: cursor) { id in if let id { proxy.scrollTo(id) } }
            }
            .frame(height: 372)
            .background(GC.mainBg)
            .overlay(alignment: .top) { Rectangle().fill(GC.border2).frame(height: 0.5) }
            .overlay(alignment: .bottom) { Rectangle().fill(GC.border2).frame(height: 0.5) }
            HStack(spacing: 8) {
                VStack(alignment: .leading, spacing: 3) {
                    (Text("\(selected.count) selected").foregroundColor(GC.text)
                     + Text(" · \(AppModel.byteSize(selectedSize))").foregroundColor(GC.muted))
                        .font(.system(size: 12.5).monospacedDigit())
                    Text("Copied into the project. The folder isn’t kept in sync.")
                        .font(.system(size: 11.5)).foregroundColor(GC.muted)
                }
                Spacer()
                Button("Cancel") { dismiss() }.keyboardShortcut(.cancelAction)
                Button("Attach \(selected.count) file\(selected.count == 1 ? "" : "s")", action: attachSelected)
                .buttonStyle(GCButtonStyle(variant: .primary))
                .keyboardShortcut(.defaultAction)
                .disabled(selected.isEmpty)
            }
            .padding(.horizontal, 20).padding(.vertical, 14)
        }
        .frame(width: 600)
        .background(GC.surface)
        .buttonStyle(GCButtonStyle())
        .background(ReferencePickerKeys(handle: handleKey))
        .onAppear { filterFocused = true }
        .onChange(of: filter) { _ in cursor = nil }
    }

    private func attachSelected() {
        guard !selected.isEmpty else { return }
        attach(candidates.filter { selected.contains($0.path) && $0.supported }.map { URL(fileURLWithPath: $0.path) })
        dismiss()
    }

    private func handleKey(_ event: NSEvent) -> Bool {
        let modifiers = event.modifierFlags.intersection([.command, .control, .option, .shift])
        if modifiers == .command, event.keyCode == 36 { attachSelected(); return true }
        if event.keyCode == 48 { cursor = nil; return false }
        guard modifiers.isEmpty else { return false }
        if event.keyCode == 53 { dismiss(); return true }
        if event.keyCode == 36 { attachSelected(); return true }
        if event.keyCode == 125 || event.keyCode == 126 {
            let ids = rowIDs
            guard !ids.isEmpty else { return true }
            let at = cursor.flatMap { ids.firstIndex(of: $0) } ?? -1
            if event.keyCode == 126 && at <= 0 { cursor = nil; filterFocused = true }
            else {
                filterFocused = false
                cursor = ids[min(ids.count - 1, max(0, at + (event.keyCode == 125 ? 1 : -1)))]
            }
            return true
        }
        guard !filterFocused, let cursor else { return false }
        if cursor.hasPrefix("folder:") {
            let dir = String(cursor.dropFirst(7))
            if event.keyCode == 123 { collapsed.insert(dir); return true }
            if event.keyCode == 124 { collapsed.remove(dir); return true }
            if event.keyCode == 49 { toggle(visible.filter { ($0.name as NSString).deletingLastPathComponent == dir }); return true }
        } else if event.keyCode == 49, let file = visible.first(where: { $0.path == cursor && $0.supported }) {
            toggle([file]); return true
        }
        return false
    }

    private func mark(_ files: [ContextCandidate]) -> Mark {
        let usable = files.filter(\.supported)
        let chosen = usable.filter { selected.contains($0.path) }.count
        return chosen == 0 ? .off : chosen == usable.count ? .on : .mixed
    }

    private func toggle(_ files: [ContextCandidate]) {
        let usable = files.filter(\.supported).map(\.path)
        if mark(files) == .on { selected.subtract(usable) } else { selected.formUnion(usable) }
    }

    private func box(_ mark: Mark) -> some View {
        RoundedRectangle(cornerRadius: 4)
            .fill(mark == .off ? GC.fieldInset : GC.accent)
            .overlay(RoundedRectangle(cornerRadius: 4).strokeBorder(mark == .off ? GC.borderStrong : .clear, lineWidth: 0.5))
            .overlay {
                switch mark {
                case .on: Image(systemName: "checkmark").font(.system(size: 9, weight: .bold)).foregroundColor(GC.onAccent)
                case .mixed: RoundedRectangle(cornerRadius: 1).fill(GC.onAccent).frame(width: 7, height: 1.6)
                case .off: EmptyView()
                }
            }
            .frame(width: 15, height: 15)
    }

    private func directoryRow(_ dir: String, _ files: [ContextCandidate]) -> some View {
        let closed = filter.isEmpty && collapsed.contains(dir), state = mark(files)
        return HStack(spacing: 9) {
            Button {
                cursor = "folder:" + dir
                filterFocused = false
                if collapsed.contains(dir) { collapsed.remove(dir) } else { collapsed.insert(dir) }
            } label: {
                Image(systemName: closed ? "chevron.right" : "chevron.down")
                    .font(.system(size: 9, weight: .bold)).foregroundColor(GC.muted).frame(width: 10)
            }
            .buttonStyle(.plain).accessibilityLabel(closed ? "Expand \(dir)" : "Collapse \(dir)")
            Button { cursor = "folder:" + dir; filterFocused = false; toggle(files) } label: { box(state) }
                .buttonStyle(.plain).disabled(!files.contains(where: \.supported))
                .accessibilityLabel("Select \(dir)")
                .accessibilityValue(state == .on ? "All selected" : state == .mixed ? "Partly selected" : "None selected")
            Image(systemName: "folder").font(.system(size: 13)).foregroundColor(GC.muted)
            Text(dir).font(.system(size: 12.5, weight: .semibold)).foregroundColor(GC.text2)
            Text("\(files.count)").font(.system(size: 12.5)).foregroundColor(GC.muted)
            Spacer()
        }
        .padding(.horizontal, 20).frame(height: 30)
        .overlay(Rectangle().strokeBorder(cursor == "folder:" + dir ? GC.accent : .clear, lineWidth: 1.5))
        .id("folder:" + dir)
    }

    private func fileRow(_ file: ContextCandidate, nested: Bool) -> some View {
        let on = selected.contains(file.path)
        let size = file.size ?? 0
        let row = HStack(spacing: 9) {
            box(on ? .on : .off).opacity(file.supported ? 1 : 0.4)
            Image(systemName: fileSymbol(file.name)).font(.system(size: 13)).foregroundColor(GC.muted)
                .frame(width: 15)
            Text((file.name as NSString).lastPathComponent).font(.system(size: 13))
                .foregroundColor(file.supported ? GC.text : GC.text2).lineLimit(1).truncationMode(.middle)
            if !file.supported {
                Text(file.reason).font(.system(size: 11)).foregroundColor(GC.text2)
                    .padding(.horizontal, 6).padding(.vertical, 1)
                    .background(RoundedRectangle(cornerRadius: 4).fill(GC.track))
                    .help(file.reason)
            }
            Spacer()
            if file.size != nil {
                Text(AppModel.byteSize(size)).font(.system(size: 12).monospacedDigit()).foregroundColor(GC.muted)
            }
        }
        .padding(.leading, nested ? 44 : 20).padding(.trailing, 20).frame(height: 30)
        .background(on ? GC.accent.opacity(0.1) : Color.clear)
        .contentShape(Rectangle())
        return Group {
            if file.supported {
                Button {
                    cursor = file.path
                    filterFocused = false
                    if on { selected.remove(file.path) } else { selected.insert(file.path) }
                } label: { row }
                .buttonStyle(.plain)
            } else { row.accessibilityElement(children: .combine) }
        }
        .accessibilityLabel(file.name)
        .accessibilityValue(file.supported ? (on ? "Selected" : "Not selected") : file.reason)
        .overlay(Rectangle().strokeBorder(cursor == file.path ? GC.accent : .clear, lineWidth: 1.5))
        .id(file.path)
    }
}

private struct ReferencePickerKeys: NSViewRepresentable {
    let handle: (NSEvent) -> Bool
    func makeCoordinator() -> Coordinator { Coordinator() }
    func makeNSView(context: Context) -> NSView {
        let view = NSView()
        context.coordinator.handle = handle
        context.coordinator.monitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak view, weak coordinator = context.coordinator] event in
            guard let window = view?.window, window.isKeyWindow, event.window === window,
                  coordinator?.handle?(event) == true else { return event }
            return nil
        }
        return view
    }
    func updateNSView(_ view: NSView, context: Context) { context.coordinator.handle = handle }
    static func dismantleNSView(_ view: NSView, coordinator: Coordinator) {
        if let monitor = coordinator.monitor { NSEvent.removeMonitor(monitor) }
    }
    final class Coordinator {
        var monitor: Any?
        var handle: ((NSEvent) -> Bool)?
    }
}

struct AIInspector: View {
    @EnvironmentObject var model: AppModel
    @ObservedObject private var settings = AppSettings.shared
    @State private var editingSetup = false
    @State private var activityOpen = true
    @State private var feedbackOpen = true
    @State private var protectedOpen = true
    @State private var showAllProtected = false
    @State private var durations: (before: Double, after: Double)?

    private var activeRun: AIRunInfo? { model.aiRuns.first { $0.active } }
    private var pendingCount: Int { model.pendingFeedbackCount }
    private var promptEmpty: Bool { model.aiPrompt.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }

    var body: some View {
        VStack(spacing: 0) {
            header
            ScrollView {
                VStack(alignment: .leading, spacing: 16) {
                    if model.aiBusy { running } else if activeRun != nil && !editingSetup { done } else { setup }
                }
                .padding(.horizontal, 16).padding(.vertical, 14)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            footer
        }
        .frame(width: 400)
        .frame(maxHeight: .infinity)
        .background(GC.sideBg)
        .overlay(alignment: .leading) { Rectangle().fill(GC.border).frame(width: 0.5) }
        .buttonStyle(GCButtonStyle(variant: .sm))
        .task(id: model.aiBusy ? nil : activeRun?.id) {
            durations = nil
            guard !model.aiBusy, let id = activeRun?.id, let details = await model.aiRunDetails(id) else { return }
            durations = (details.before.totalSeconds, details.after.totalSeconds)
        }
        .onChange(of: activeRun?.id) { _ in editingSetup = false }
    }

    private var header: some View {
        HStack(spacing: 10) {
            Image(systemName: "sparkles").font(.system(size: 14)).foregroundColor(GC.accent)
                .frame(width: 26, height: 26)
                .background(RoundedRectangle(cornerRadius: 7).fill(GC.accent.opacity(0.18)))
            Text("AI edit").font(.system(size: 14, weight: .semibold)).foregroundColor(GC.text)
            Spacer()
            Text("\(settings.aiProvider) · \(settings.aiModel.isEmpty ? "no model" : settings.aiModel) · \(settings.aiMinutes) min limit")
                .font(.system(size: 11.5)).foregroundColor(GC.muted).lineLimit(1)
            Button { model.sidePanel = nil } label: {
                Image(systemName: "xmark").font(.system(size: 10, weight: .bold)).foregroundColor(GC.dim)
            }
            .buttonStyle(.plain).help("Hide the AI edit inspector").accessibilityLabel("Hide AI edit")
        }
        .padding(.horizontal, 16).padding(.top, 14).padding(.bottom, 12)
        .overlay(alignment: .bottom) { Rectangle().fill(GC.border2).frame(height: 0.5) }
    }

    @ViewBuilder private var setup: some View {
        if activeRun != nil {
            Button("Back to applied edit") { editingSetup = false }
                .buttonStyle(.plain).font(.system(size: 12, weight: .medium)).foregroundColor(GC.accent)
        } else if !model.aiRuns.isEmpty {
            decisionsMenu
        }
        note("lock", "Transcripts, inspected frames and reference files go to your AI provider. Video processing stays on this Mac.")
        VStack(alignment: .leading, spacing: 6) {
            Text("Instructions").font(.system(size: 12, weight: .semibold)).foregroundColor(GC.text2)
            instructionsEditor
        }
        VStack(alignment: .leading, spacing: 0) {
            sectionHeader("Options")
            VStack(spacing: 0) {
                option("Allow reordering", "May move sections out of recorded order", $model.aiAllowReorder, divider: false)
                option("Allow repeated footage", "May use the same moment more than once", $model.aiAllowRepeat, divider: true)
            }
            .gcGroup()
        }
        VStack(alignment: .leading, spacing: 0) {
            AIContextView()
            GCHint(text: "Markdown, text, SRT, JSON up to 2 MB · PNG/JPEG up to 8 MB. Copied into the project.")
        }
        if !model.feedbackNotes.isEmpty { feedbackSection }
        protectedSection
        if !model.aiSummary.isEmpty {
            Text(model.aiSummary).font(.system(size: 12)).foregroundColor(GC.muted).textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    @ViewBuilder private var running: some View {
        let steps = AppModel.aiSteps(model.aiInspections)
        let current = steps.first { $0.state == .now }
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 10) {
                ProgressView().controlSize(.small)
                Text(current?.active ?? (model.stage.isEmpty ? "Starting" : model.stage))
                    .font(.system(size: 14, weight: .semibold)).foregroundColor(GC.text).lineLimit(1)
                Spacer()
                if let started = model.aiStartedAt {
                    TimelineView(.periodic(from: .now, by: 1)) { context in
                        Text("\(AppModel.clock(context.date.timeIntervalSince(started))) elapsed")
                            .font(.system(size: 12).monospacedDigit()).foregroundColor(GC.muted)
                    }
                }
            }
            GeometryReader { geo in
                ZStack(alignment: .leading) {
                    Capsule().fill(GC.track)
                    Capsule().fill(GC.accent)
                        .frame(width: geo.size.width * Double(steps.filter { $0.state == .done }.count) / Double(steps.count))
                }
            }
            .frame(height: 4).padding(.vertical, 12)
            VStack(alignment: .leading, spacing: 7) {
                ForEach(steps, id: \.title) { step in
                    HStack(spacing: 9) {
                        Group {
                            switch step.state {
                            case .done: Image(systemName: "checkmark.circle.fill").foregroundColor(GC.coverage)
                            case .now: ProgressView().controlSize(.mini)
                            case .todo: Circle().strokeBorder(GC.dim, lineWidth: 1.3).frame(width: 7, height: 7)
                            }
                        }
                        .frame(width: 14, height: 14)
                        Text(step.title)
                            .font(.system(size: 12.5, weight: step.state == .now ? .medium : .regular))
                            .foregroundColor(step.state == .todo ? GC.dim : step.state == .now ? GC.text : GC.text2)
                        Spacer()
                        if let count = step.count {
                            Text("\(count)").font(.system(size: 11.5).monospacedDigit()).foregroundColor(GC.muted)
                        }
                    }
                }
            }
        }
        .padding(14)
        .gcGroup()
        activity
        collapsedInstructions(editable: false)
    }

    private var activity: some View {
        let started = model.aiStartedAt ?? Date()
        let times = model.progressTimes
        let lines = model.progressLog.enumerated().map { i, line in
            (i < times.count ? AppModel.clock(times[i].timeIntervalSince(started)) : "--:--", line)
        }
        return VStack(alignment: .leading, spacing: 0) {
            disclosure("Activity", $activityOpen, count: "\(lines.count) steps") {
                Button("Copy") {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(lines.map { "\($0.0) \($0.1)" }.joined(separator: "\n"), forType: .string)
                }
                .buttonStyle(.plain).font(.system(size: 12, weight: .medium)).foregroundColor(GC.accent)
            }
            if activityOpen {
                ScrollViewReader { proxy in
                    ScrollView {
                        VStack(alignment: .leading, spacing: 2) {
                            ForEach(Array(lines.enumerated()), id: \.offset) { i, entry in
                                (Text(entry.0).foregroundColor(GC.muted) + Text(" \(entry.1)").foregroundColor(GC.text2))
                                    .font(.system(size: 11.5, design: .monospaced))
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                    .id(i)
                            }
                        }
                        .textSelection(.enabled)
                        .padding(.horizontal, 11).padding(.vertical, 9)
                    }
                    .frame(maxHeight: 240)
                    .onChange(of: times.last) { _ in proxy.scrollTo(lines.count - 1, anchor: .bottom) }
                }
                .gcInset()
            }
        }
    }

    @ViewBuilder private var done: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                Image(systemName: "checkmark.circle.fill").foregroundColor(GC.coverage)
                Text("Edit applied").font(.system(size: 13.5, weight: .semibold)).foregroundColor(GC.text)
                Spacer()
                if let durations {
                    Text("\(AppModel.clock(durations.before)) → \(AppModel.clock(durations.after))")
                        .font(.system(size: 12, design: .monospaced)).foregroundColor(GC.muted)
                }
            }
            let summary = activeRun?.summary ?? ""
            Text(summary.isEmpty ? model.aiSummary : summary)
                .font(.system(size: 12.5)).foregroundColor(GC.text).lineSpacing(2).textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
            if !model.aiSummary.isEmpty && !summary.isEmpty && model.aiSummary != summary {
                Text(model.aiSummary).font(.system(size: 11.5)).foregroundColor(GC.muted)
                    .fixedSize(horizontal: false, vertical: true)
            }
            decisionsMenu
        }
        .padding(.horizontal, 14).padding(.vertical, 12)
        .gcGroup()
        feedbackSection
        protectedSection
        collapsedInstructions(editable: true)
    }

    private var decisionsMenu: some View {
        Menu("AI decisions") {
            ForEach(model.aiRuns) { run in
                Button("\(String(run.id.prefix(8)))\(run.active ? "" : " (undone)")") { model.reviewAIRun(run.id) }
            }
        }
        .menuStyle(.borderlessButton).fixedSize()
        .font(.system(size: 12, weight: .medium)).foregroundColor(GC.accent)
    }

    private var feedbackSection: some View {
        VStack(alignment: .leading, spacing: 0) {
            disclosure("Feedback", $feedbackOpen, count: "\(pendingCount) pending")
            if feedbackOpen {
                VStack(spacing: 0) {
                    ForEach(Array(model.feedbackNotes.enumerated()), id: \.element.id) { i, note in
                        FeedbackRow(note: note).gcRowDivider(i > 0)
                    }
                    AddNoteRow(transport: model.transport)
                        .gcRowDivider(!model.feedbackNotes.isEmpty)
                }
                .gcGroup()
            }
        }
    }

    @ViewBuilder private var protectedSection: some View {
        let ranges = AppModel.protectedRanges(model.keepConstraints, model.timeline?.segments ?? [])
        if !ranges.isEmpty {
            VStack(alignment: .leading, spacing: 0) {
                disclosure("Protected footage", $protectedOpen, count: "\(ranges.count)")
                if protectedOpen {
                    VStack(spacing: 0) {
                        ForEach(Array((showAllProtected ? ranges : Array(ranges.prefix(4))).enumerated()),
                                id: \.element.id) { i, range in
                            ProtectedRow(range: range, divider: i > 0)
                        }
                        if ranges.count > 4 {
                            Button(showAllProtected ? "Show fewer" : "Show \(ranges.count - 4) more") {
                                showAllProtected.toggle()
                            }
                            .buttonStyle(.plain).font(.system(size: 12)).foregroundColor(GC.accent)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(.horizontal, 12).padding(.vertical, 8)
                            .gcRowDivider()
                        }
                    }
                    .gcGroup()
                }
            }
        }
    }

    @ViewBuilder private func collapsedInstructions(editable: Bool) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text("Instructions").font(.system(size: 12, weight: .semibold)).foregroundColor(GC.text2)
                Spacer()
                Button("Edit setup") { editingSetup = true }
                    .buttonStyle(.plain).font(.system(size: 12, weight: .medium)).foregroundColor(GC.accent)
                    .disabled(!editable).opacity(editable ? 1 : 0.5)
            }
            .padding(.horizontal, 2).padding(.bottom, 7)
            Text(model.aiPrompt).font(.system(size: 12.5)).foregroundColor(GC.text2)
                .lineLimit(1).truncationMode(.tail)
                .padding(.horizontal, 12).padding(.vertical, 9)
                .frame(maxWidth: .infinity, alignment: .leading)
                .gcGroup()
        }
    }

    private var instructionsEditor: some View {
        TextEditor(text: $model.aiPrompt)
            .font(.system(size: 13)).foregroundColor(GC.text)
            .scrollContentBackground(.hidden)
            .padding(.horizontal, 6).padding(.vertical, 6)
            .frame(minHeight: 118)
            .gcInset(radius: 7)
            .disabled(model.aiBusy)
    }

    @ViewBuilder private var footer: some View {
        HStack(spacing: 8) {
            if model.aiBusy {
                Spacer()
                Button("Cancel AI edit") { model.cancel() }
                    .buttonStyle(GCButtonStyle())
                    .foregroundColor(GC.danger)
            } else if activeRun != nil {
                Button("Run feedback (\(pendingCount))") { model.runFeedback() }
                    .buttonStyle(GCButtonStyle())
                    .disabled(pendingCount == 0)
                Spacer()
                Button("Re-run AI edit") { model.runAI() }
                    .buttonStyle(GCButtonStyle(variant: .primary))
                    .keyboardShortcut(.return, modifiers: .command)
                    .disabled(promptEmpty || model.firstSequenceBlocker != nil)
                    .help(model.firstSequenceBlocker ?? "")
            } else {
                Text("Replaces the current edit · Undo restores it")
                    .font(.system(size: 12)).foregroundColor(GC.muted).lineLimit(1)
                Spacer()
                Button { model.runAI() } label: {
                    HStack(spacing: 6) {
                        Text("Run AI edit")
                        Text("⌘↩").font(.system(size: 11, weight: .medium)).opacity(0.75)
                    }
                }
                .buttonStyle(GCButtonStyle(variant: .primary))
                .keyboardShortcut(.return, modifiers: .command)
                .disabled(promptEmpty || model.firstSequenceBlocker != nil)
                .help(model.firstSequenceBlocker ?? "")
            }
        }
        .padding(.horizontal, 16).padding(.vertical, 12)
        .overlay(alignment: .top) { Rectangle().fill(GC.border2).frame(height: 0.5) }
    }

    private func note(_ symbol: String, _ text: String) -> some View {
        HStack(alignment: .top, spacing: 7) {
            Image(systemName: symbol).font(.system(size: 11)).padding(.top, 1)
            Text(text).fixedSize(horizontal: false, vertical: true)
        }
        .font(.system(size: 11.5)).foregroundColor(GC.muted)
    }

    private func sectionHeader(_ title: String) -> some View {
        Text(title).font(.system(size: 12, weight: .semibold)).foregroundColor(GC.text2)
            .padding(.horizontal, 2).padding(.bottom, 7)
    }

    private func disclosure<Trailing: View>(_ title: String, _ open: Binding<Bool>, count: String,
                                            @ViewBuilder trailing: () -> Trailing = { EmptyView() }) -> some View {
        HStack(spacing: 6) {
            Button { open.wrappedValue.toggle() } label: {
                HStack(spacing: 6) {
                    Image(systemName: open.wrappedValue ? "chevron.down" : "chevron.right")
                        .font(.system(size: 9, weight: .bold)).foregroundColor(GC.muted).frame(width: 10)
                    Text(title).font(.system(size: 12, weight: .semibold)).foregroundColor(GC.text2)
                }
            }
            .buttonStyle(.plain)
            Text(count).font(.system(size: 12)).foregroundColor(GC.muted)
            Spacer()
            trailing()
        }
        .padding(.horizontal, 2).padding(.bottom, 7)
    }

    private func option(_ title: String, _ detail: String, _ isOn: Binding<Bool>, divider: Bool) -> some View {
        HStack(spacing: 10) {
            VStack(alignment: .leading, spacing: 2) {
                Text(title).font(.system(size: 13.5, weight: .medium)).foregroundColor(GC.text)
                Text(detail).font(.system(size: 12)).foregroundColor(GC.muted)
            }
            Spacer()
            GCSwitch(isOn: isOn, label: title).disabled(model.aiBusy)
        }
        .padding(.horizontal, 12).frame(minHeight: 48)
        .gcRowDivider(divider)
    }
}

private struct FeedbackRow: View {
    @EnvironmentObject var model: AppModel
    let note: FeedbackNote

    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Text(note.timelineStart.map { AppModel.clock($0) } ?? "—")
                .font(.system(size: 11, weight: .medium, design: .monospaced)).foregroundColor(GC.warn)
                .padding(.horizontal, 6).padding(.vertical, 2)
                .background(RoundedRectangle(cornerRadius: 4).fill(GC.warn.opacity(0.16)))
                .padding(.top, 1)
            VStack(alignment: .leading, spacing: 3) {
                Text(note.text).font(.system(size: 13, weight: .medium)).foregroundColor(GC.text)
                    .fixedSize(horizontal: false, vertical: true)
                if let outcome = note.outcome {
                    Text("\(outcome.status): \(outcome.reason)").font(.system(size: 11.5)).foregroundColor(GC.muted)
                        .fixedSize(horizontal: false, vertical: true)
                    HStack(spacing: 10) {
                        Button("View changes") { model.reviewAIRun(outcome.runId) }.disabled(model.aiBusy)
                        Button("Return to pending") { Task { _ = await model.saveFeedback(note.editDraft, text: note.text) } }
                    }
                    .buttonStyle(.plain).font(.system(size: 11.5, weight: .medium)).foregroundColor(GC.accent)
                    .fixedSize().frame(width: 0, alignment: .leading)
                } else if let unresolved = note.unresolved {
                    Text("Unresolved: \(unresolved)").font(.system(size: 11.5)).foregroundColor(GC.warn)
                } else {
                    Text(note.pendingLabel).font(.system(size: 11.5)).foregroundColor(GC.muted)
                }
            }
            Spacer(minLength: 4)
            HStack(spacing: 2) {
                if let at = note.timelineStart, note.unresolved == nil {
                    action("scope", "Go to") { model.seek(toSeconds: at) }
                }
                action("pencil", "Edit") { model.feedbackDraft = note.editDraft }
                action("arrow.up.to.line", "Move to playhead") { model.retargetFeedback(note) }
                action("xmark", "Dismiss") { model.dismissFeedback(note.id) }
            }
        }
        .padding(.horizontal, 12).padding(.vertical, 10)
    }

    private func action(_ symbol: String, _ help: String, _ run: @escaping () -> Void) -> some View {
        Button(action: run) {
            Image(systemName: symbol).font(.system(size: 11)).foregroundColor(GC.text2)
                .frame(width: 24, height: 22).contentShape(Rectangle())
        }
        .buttonStyle(.plain).help(help).accessibilityLabel(help)
    }
}

private struct AddNoteRow: View {
    @EnvironmentObject var model: AppModel
    @ObservedObject var transport: Transport
    @State private var text = ""
    @State private var saving = false

    var body: some View {
        HStack(spacing: 8) {
            TextField("Add a note at \(mmss(transport.playheadS))…", text: $text, onCommit: add)
                .textFieldStyle(.roundedBorder).font(.system(size: 13))
            Button("Add", action: add)
                .disabled(saving || text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
        }
        .padding(.horizontal, 12).padding(.vertical, 8)
    }

    private func add() {
        let body = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !saving, !body.isEmpty else { return }
        saving = true
        let draft = FeedbackDraft(noteId: nil, target: .point(at: transport.playheadS, clipId: nil),
                                  revision: model.editRevision, text: "")
        Task {
            if await model.saveFeedback(draft, text: body) { text = "" }
            saving = false
        }
    }
}

private struct ProtectedRow: View {
    @EnvironmentObject var model: AppModel
    let range: ProtectedRange
    let divider: Bool
    @State private var hovered = false

    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Text("\(AppModel.clock(range.start))–\(AppModel.clock(range.end))")
                .font(.system(size: 11, weight: .medium, design: .monospaced)).foregroundColor(GC.protect)
                .padding(.horizontal, 6).padding(.vertical, 2)
                .background(RoundedRectangle(cornerRadius: 4).fill(GC.protect.opacity(0.2)))
                .fixedSize()
            Text(range.reason).font(.system(size: 12.5)).foregroundColor(GC.text)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 4)
            Button { model.removeKeep(range.constraintId) } label: {
                Image(systemName: "xmark.circle.fill").foregroundColor(GC.dim)
            }
            .buttonStyle(.plain)
            .opacity(hovered ? 1 : 0)
            .disabled(model.aiBusy)
            .help("Remove protection").accessibilityLabel("Remove protection")
        }
        .padding(.horizontal, 12).padding(.vertical, 8)
        .background(hovered ? GC.hoverRow : Color.clear)
        .contentShape(Rectangle())
        .onHover { hovered = $0 }
        .onTapGesture { model.seek(toSeconds: range.start) }
        .gcRowDivider(divider)
    }
}

struct TranscriptCue: Decodable, Identifiable {
    let id: String
    let segId: String
    let assetId: String
    let startMs: Int
    let endMs: Int
    let sourceStart: Double
    let sourceEnd: Double
    let text: String
    var estimated: Bool? = nil

    var displayText: String { (estimated == true ? "≈ " : "") + text }
    var canEdit: Bool { estimated != true }
}
struct TranscriptCues: Decodable { let cues: [TranscriptCue] }

struct TranscriptPanel: View {
    @EnvironmentObject var model: AppModel
    let original: Bool
    var query = ""
    @State private var editing: TranscriptCue?
    @State private var text = ""
    @State private var saving = false
    @FocusState private var cueFocused: Bool

    private var activeCueId: String? {
        model.activeTranscriptCueId
    }

    private var cues: [TranscriptCue] {
        (original ? model.originalCues : model.transcriptCues).filter { AppModel.matchesFind($0.text, query) }
    }

    var body: some View {
        ScrollViewReader { proxy in
            List(cues) { cue in
                let current = !original && cue.id == activeCueId
                HStack(alignment: .top, spacing: 0) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(mmss(original ? cue.sourceStart : Double(cue.startMs) / 1000))
                            .font(.system(size: 11.5, weight: .medium, design: .monospaced))
                            .foregroundColor(current ? GC.accentText : GC.muted)
                        if original {
                            Text(cue.assetId).font(.system(size: 10.5)).foregroundColor(GC.dim).lineLimit(1)
                        }
                    }
                    .frame(width: 64, alignment: .leading)
                    .padding(.top, 2)
                    VStack(alignment: .leading, spacing: 5) {
                        if editing?.id == cue.id {
                            TextField("Cue text", text: $text, axis: .vertical)
                                .font(.system(size: 13.5)).lineLimit(1...8)
                                .focused($cueFocused)
                                .disabled(saving)
                                .onSubmit { save(cue) }
                                .onExitCommand { editing = nil }
                            HStack {
                                Text("Return saves · Escape cancels").font(.caption).foregroundColor(GC.muted)
                                Spacer()
                                Button("Cancel") { editing = nil }
                                Button("Save") { save(cue) }
                                    .disabled(saving || model.aiBusy || text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                            }
                        } else {
                            cueText(cue).font(.system(size: 13.5)).lineSpacing(2)
                        }
                        if !original && cue.canEdit {
                            ForEach(feedback(on: cue)) { note in
                                HStack(spacing: 5) {
                                    Circle().fill(GC.warn).frame(width: 6, height: 6)
                                    Text("Feedback · \(note.text)").lineLimit(1)
                                }
                                .font(.system(size: 11.5, weight: .medium)).foregroundColor(GC.warn)
                            }
                        }
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.vertical, 8)
                .listRowInsets(EdgeInsets(top: 0, leading: 16, bottom: 0, trailing: 16))
                .contentShape(Rectangle())
                .listRowBackground(current ? GC.selRow : Color.clear)
                .listRowSeparator(.visible)
                .listRowSeparatorTint(GC.border2)
                .onTapGesture(count: 2) {
                    guard !original, cue.canEdit, !model.aiBusy else { return }
                    edit(cue)
                }
                .onTapGesture {
                    if original { model.previewSource(cue) }
                    else {
                        model.seek(toSeconds: Double(cue.startMs) / 1000)
                        if cue.canEdit { model.selectTranscriptClip(cue.segId) }
                    }
                }
                .contextMenu {
                    Button("Play original") { model.previewSource(cue) }.disabled(!cue.canEdit)
                    if !original {
                        Button("Edit cue…") { edit(cue) }.disabled(model.aiBusy || !cue.canEdit)
                    }
                }
                .id(cue.id)
            }
            .listStyle(.plain)
            .scrollContentBackground(.hidden)
            .onChange(of: activeCueId) { id in
                if !original, model.isPlaying, editing == nil, let id {
                    proxy.scrollTo(id, anchor: .center)
                }
            }
        }
    }

    private func feedback(on cue: TranscriptCue) -> [FeedbackNote] {
        model.feedbackNotes.filter { note in
            guard note.outcome == nil, note.unresolved == nil, let at = note.timelineStart else { return false }
            let ms = Int((at * 1000).rounded(.down))
            return cue.startMs <= ms && ms < cue.endMs
        }
    }

    private func edit(_ cue: TranscriptCue) {
        guard cue.canEdit else { return }
        model.player?.pause()
        text = cue.text
        editing = cue
        cueFocused = true
    }

    @ViewBuilder private func cueText(_ cue: TranscriptCue) -> some View {
        if !original, cue.canEdit, cue.id == activeCueId {
            let words = model.words.enumerated().filter {
                $0.element.segId == cue.segId && $0.element.startMs >= cue.startMs && $0.element.endMs <= cue.endMs
            }
            if words.isEmpty { Text(cue.displayText).foregroundColor(GC.text) }
            else { ActiveCueText(words: words, highlight: model.highlight) }
        } else {
            Text(cue.displayText)
        }
    }

    private func save(_ cue: TranscriptCue) {
        guard cue.canEdit, !saving, !model.aiBusy, !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
        saving = true
        Task {
            if await model.correctCue(cue, text: text) { editing = nil }
            saving = false
        }
    }
}

struct ActiveCueText: View {
    let words: [(offset: Int, element: OutputWord)]
    @ObservedObject var highlight: WordHighlight

    var body: some View {
        words.enumerated().reduce(Text("")) { result, entry in
            let (position, word) = entry.element
            let highlighted = position == highlight.wordIdx && word.precise != false
            return result + Text((entry.offset == 0 ? "" : " ") + word.text)
                .foregroundColor(highlighted ? GC.accentText : GC.text)
                .fontWeight(highlighted ? .semibold : .regular)
        }
    }
}

struct SourcePreview: Identifiable {
    let id = UUID()
    let url: URL
    let at: Double
    let text: String
    var plays = false
}

struct SourcePreviewSheet: View {
    let preview: SourcePreview
    @Environment(\.dismiss) private var dismiss
    @State private var player: AVPlayer?
    @State private var cueTime = CMTime.zero
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Original · \(preview.url.lastPathComponent)").font(.headline)
            if let player { PlayerSurface(player: player).frame(height: 380) }
            Text(preview.text).lineLimit(4)
            HStack {
                Button("Play") { player?.play() }
                Button("Pause") { player?.pause() }
                Button("Replay from cue") {
                    player?.seek(to: cueTime, toleranceBefore: .zero, toleranceAfter: .zero)
                    player?.play()
                }
                Spacer()
                Button("Close") { dismiss() }
            }
        }.padding(20).frame(width: 740)
        .onAppear {
            let asset = AVURLAsset(url: preview.url)
            let p = AVPlayer(playerItem: AVPlayerItem(asset: asset))
            cueTime = sourceTime(pictureTime(preview.at), in: asset)
            p.seek(to: cueTime, toleranceBefore: .zero, toleranceAfter: .zero)
            if preview.plays { p.play() }
            player = p
        }
        .onDisappear { player?.pause() }
    }
}

struct FeedbackOutcome: Decodable { let status: String; let reason: String; let runId: String }
struct FeedbackNote: Decodable, Identifiable {
    let id: String
    let text: String
    let kind: String
    let timelineStart: Double?
    let timelineEnd: Double?
    let unresolved: String?
    let outcome: FeedbackOutcome?
    var aiEdit: Bool? = nil
    var takenByAIEdit: Bool { aiEdit ?? true }
    var pendingLabel: String { takenByAIEdit ? "Pending next batch" : "Not part of the AI edit" }
    var editDraft: FeedbackDraft {
        FeedbackDraft(noteId: id, target: nil, revision: 0, text: text)
    }
}
struct FeedbackNotes: Decodable { let notes: [FeedbackNote] }
enum ReferenceTarget: Equatable {
    case point(at: Double, clipId: String?)
    case clip(String)
    case cut(clipId: String, edge: String)
    case range([String])

    var kind: String {
        switch self {
        case .point: return "point"
        case .clip: return "clip"
        case .cut: return "cut"
        case .range: return "range"
        }
    }

    var wire: [String: Any] {
        switch self {
        case .point(let at, let clipId):
            return clipId.map { ["kind": kind, "at": at, "clip_id": $0] } ?? ["kind": kind, "at": at]
        case .clip(let clipId): return ["kind": kind, "clip_id": clipId]
        case .cut(let clipId, let edge): return ["kind": kind, "clip_id": clipId, "edge": edge]
        case .range(let clipIds): return ["kind": kind, "clip_ids": clipIds]
        }
    }
}
struct FeedbackDraft: Identifiable {
    let id = UUID()
    let noteId: String?
    let target: ReferenceTarget?
    let revision: Int
    let text: String
}
struct ClipFeedbackItem: Equatable, Identifiable {
    let title: String
    let kind: String
    let enabled: Bool
    var id: String { kind }
}

extension AppModel {
    func clipFeedbackItems(_ clip: TrackClip) -> [ClipFeedbackItem] {
        guard aiEditMode, let clips = timeline?.trackLayout?.clips else { return [] }
        let end = clip.startFrame+clip.durationFrames
        return [
            ClipFeedbackItem(title: "Feedback on this clip…", kind: "clip", enabled: true),
            ClipFeedbackItem(title: "Feedback at playhead on this clip…", kind: "playhead", enabled: true),
            ClipFeedbackItem(title: "Feedback on cut before…", kind: "before",
                             enabled: clips.contains { $0.trackId == clip.trackId && $0.startFrame+$0.durationFrames == clip.startFrame }),
            ClipFeedbackItem(title: "Feedback on cut after…", kind: "after",
                             enabled: clips.contains { $0.trackId == clip.trackId && $0.startFrame == end }),
        ]
    }

    private func feedbackClips(_ target: ReferenceTarget) -> [TrackClip] {
        guard let timeline, let clips = timeline.trackLayout?.clips else { return [] }
        func end(_ clip: TrackClip) -> Int { clip.startFrame+clip.durationFrames }
        switch target {
        case .point(let at, nil):
            let frame = at*Double(max(timeline.timebase, 1))
            return clips.filter { Double($0.startFrame) - 1e-6 <= frame && frame <= Double(end($0)) + 1e-6 }
        case .point(_, let id?), .clip(let id): return clips.filter { $0.id == id }
        case .cut(let id, let edge):
            guard let clip = clips.first(where: { $0.id == id }) else { return [] }
            return [clip]+clips.filter { $0.trackId == clip.trackId && (edge == "in" ? end($0) == clip.startFrame : $0.startFrame == end(clip)) }
        case .range(let ids): return clips.filter { ids.contains($0.id) }
        }
    }

    func feedbackTaken(_ draft: FeedbackDraft) -> Bool {
        guard let target = draft.target else { return feedbackNotes.first { $0.id == draft.noteId }?.takenByAIEdit ?? true }
        let clips = feedbackClips(target)
        return clips.isEmpty || clips.contains { $0.kind == "video" && $0.originKind == "segment" }
    }

    func feedbackTitle(_ draft: FeedbackDraft) -> String {
        guard let target = draft.target else {
            let at = feedbackNotes.first { $0.id == draft.noteId }?.timelineStart
            return at.map { "Feedback · \(Self.clock($0))" } ?? "Feedback"
        }
        let clips = feedbackClips(target), rate = Double(max(timeline?.timebase ?? 30, 1))
        func at(_ frame: Int) -> String { Self.clock(Double(frame)/rate) }
        func track(_ clip: TrackClip) -> String {
            "\(trackCode(clip.trackId)) \(timeline?.trackLayout?.tracks.first { $0.id == clip.trackId }?.name ?? "")"
        }
        switch target {
        case .point(let time, let id):
            guard id != nil, let clip = clips.first else { return "Feedback · \(Self.clock(time))" }
            return "Feedback · \(Self.clock(time)) on \(track(clip))"
        case .clip:
            guard let clip = clips.first else { return "Feedback · clip" }
            return "Feedback · clip on \(track(clip)) at \(at(clip.startFrame))"
        case .cut(_, let edge):
            guard let clip = clips.first else { return "Feedback · cut" }
            return "Feedback · cut on \(track(clip)) at \(at(edge == "in" ? clip.startFrame : clip.startFrame+clip.durationFrames))"
        case .range(let ids):
            guard let first = clips.map(\.startFrame).min(), let last = clips.map({ $0.startFrame+$0.durationFrames }).max() else {
                return "Feedback · \(ids.count) \(ids.count == 1 ? "clip" : "clips")"
            }
            return "Feedback · \(clips.count) \(clips.count == 1 ? "clip" : "clips") from \(at(first)) to \(at(last))"
        }
    }
}

struct FeedbackSheet: View {
    let draft: FeedbackDraft
    @EnvironmentObject var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @State private var text = ""
    @State private var saving = false
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text(model.feedbackTitle(draft)).font(.headline)
            TextEditor(text: $text).frame(height: 160)
            Text(model.feedbackTaken(draft)
                 ? "Saved for the next AI batch. The note stays attached to this source footage after ripple edits."
                 : "Kept with this footage. The AI edit only changes the talking head, so it will not act on this note.")
                .font(.caption).foregroundColor(GC.muted)
            ErrorNotice(inSheet: true)
            HStack {
                Button("Cancel") { dismiss() }
                Spacer()
                Button("Save note") {
                    saving = true
                    Task {
                        if await model.saveFeedback(draft, text: text) { dismiss() }
                        saving = false
                    }
                }.disabled(saving || text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
        }.padding(20).frame(width: 600)
        .onAppear { text = draft.text }
    }
}

struct FeedbackMenuTarget: NSViewRepresentable {
    var clipOptions = true
    let selected: (String, Double) -> Void
    func makeNSView(context: Context) -> MenuView { MenuView() }
    func updateNSView(_ view: MenuView, context: Context) {
        view.selected = selected
        view.clipOptions = clipOptions
    }

    final class MenuView: NSView {
        var selected: ((String, Double) -> Void)?
        var clipOptions = true
        private var clickedX: Double = 0
        override func hitTest(_ point: NSPoint) -> NSView? {
            guard NSApp.currentEvent?.type == .rightMouseDown,
                  bounds.contains(convert(point, from: superview)) else { return nil }
            return self
        }
        override func menu(for event: NSEvent) -> NSMenu? {
            clickedX = convert(event.locationInWindow, from: nil).x
            let menu = NSMenu()
            let options = clipOptions ? [("Feedback here…", "point"), ("Feedback on this clip…", "clip"),
                                  ("Feedback on cut before…", "before"), ("Feedback on cut after…", "after"),
                                  ("Feedback on selected clips…", "range")] : [("Feedback here…", "point")]
            for (label, kind) in options {
                let item = NSMenuItem(title: label, action: #selector(chosen(_:)), keyEquivalent: "")
                item.target = self; item.representedObject = kind
                menu.addItem(item)
            }
            return menu
        }
        @objc private func chosen(_ item: NSMenuItem) {
            if let kind = item.representedObject as? String { selected?(kind, clickedX) }
        }
    }
}

struct RecoveryOption: Decodable, Identifiable {
    let revision: Int
    let operations: Int
    var id: Int { revision }
}
struct RecoveryOptions: Decodable { let options: [RecoveryOption] }
struct RecoverySheet: View {
    @EnvironmentObject var model: AppModel
    @Environment(\.dismiss) private var dismiss
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Recover edit history").font(.headline)
            Text("Choose a verified saved revision. This replaces the active history; the damaged document is preserved in the project’s history folder.")
            if model.recoveryOptions.isEmpty {
                Text("No valid saved revision is available. Restore the project from a backup.").foregroundColor(.orange)
            }
            List(model.recoveryOptions) { option in
                HStack {
                    Text("Revision \(option.revision) · \(option.operations) applied operations")
                    Spacer()
                    Button("Restore this revision") { model.recoverRevision(option.revision) }
                }
            }.frame(height: 200)
            ErrorNotice(inSheet: true)
            Button("Cancel") { dismiss() }
        }.padding(20).frame(width: 660)
    }
}

struct AIRunInfo: Decodable, Identifiable { let id: String; let summary: String; let active: Bool }
struct AIRuns: Decodable { let runs: [AIRunInfo] }
struct AIRunDetails: Decodable, Identifiable {
    let before: Timeline
    let after: Timeline
    let summary: String
    let folder: String
    let warnings: [String]
    var id: String { folder }
}

struct AIRunReviewSheet: View {
    let details: AIRunDetails
    @EnvironmentObject private var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @State private var before = false
    @State private var player: AVPlayer?
    @State private var stopAt: Double?
    @State private var failure: String?
    var body: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Text("AI decisions").font(.title2)
                Spacer()
                Toggle("Before this pass", isOn: $before).toggleStyle(.switch)
            }
            if let player { PlayerSurface(player: player).id(before).frame(height: 320) }
            HStack {
                Button("Play") { stopAt = nil; player?.play() }
                Button("Pause") { player?.pause() }
                Button("Open logs and evidence") { NSWorkspace.shared.open(URL(fileURLWithPath: details.folder)) }
                Spacer()
                Button("Close") { dismiss() }
            }
            ScrollView {
                Text(details.summary).textSelection(.enabled)
                ForEach(details.warnings, id: \.self) { Text($0).foregroundColor(.orange).font(.caption) }
            }.frame(maxHeight: 100)
            List(Array(details.after.segments.enumerated()), id: \.element.segId) { index, segment in
                VStack(alignment: .leading, spacing: 5) {
                    Text("\(segment.assetId) · \(String(format: "%.2f–%.2f", segment.sourceIn.seconds, segment.sourceOut.seconds))s")
                        .font(.headline)
                    Text(segment.reasons.joined(separator: "\n")).font(.caption)
                    HStack {
                        Button("Play passage") { play(segment, join: false) }
                        if index > 0 && !before { Button("Play join") { play(segment, join: true) } }
                    }
                }.padding(.vertical, 6)
            }.frame(height: 210)
            if let failure { GCNotice(failure) }
        }.padding(20).frame(width: 800)
        .onAppear { build() }
        .onChange(of: before) { _ in build() }
        .onReceive(Timer.publish(every: 0.1, on: .main, in: .common).autoconnect()) { _ in
            if let stopAt, let player, player.currentTime().seconds >= stopAt { player.pause() }
        }
        .onDisappear { player?.pause() }
    }

    private func build() {
        do {
            player?.pause()
            let built = try buildComposition(model.configureGreenScreen(before ? details.before : details.after))
            let item = AVPlayerItem(asset: built.comp)
            item.videoComposition = built.video; item.audioMix = built.audio
            player = AVPlayer(playerItem: item)
            stopAt = nil
        } catch { failure = "Could not build preview: \(error)" }
    }

    private func play(_ segment: Segment, join: Bool) {
        var at = segment.timelineStart.seconds
        if before {
            guard let original = details.before.segments.first(where: {
                $0.assetId == segment.assetId && $0.sourceIn.seconds <= segment.sourceIn.seconds
                    && $0.sourceOut.seconds > segment.sourceIn.seconds
            }) else {
                failure = "This passage was absent before the pass. Switch to the edited version to play it."
                return
            }
            at = original.timelineStart.seconds + segment.sourceIn.seconds - original.sourceIn.seconds
        }
        failure = nil
        if join { stopAt = at + 2; at = max(0, at - 2) } else { stopAt = nil }
        player?.seek(to: pictureTime(at), toleranceBefore: .zero, toleranceAfter: .zero)
        player?.play()
    }
}
