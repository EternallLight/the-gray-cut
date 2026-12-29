import AppKit
import SwiftUI

struct SettingsSheet: View {
    @EnvironmentObject var model: AppModel
    @Environment(\.dismiss) private var dismiss
    @State private var pane: SettingsPane = .aiEditing

    var body: some View {
        HStack(spacing: 0) {
            nav
            VStack(spacing: 0) {
                content.frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                if pane.savesAutomatically { footer }
            }
            .background(GC.surface)
        }
        .frame(width: 780, height: 600)
        .buttonStyle(GCButtonStyle(variant: .sm))
        .task {
            pane = model.requestedSettingsPane ?? SettingsPane.initial(hasProject: model.hasProject)
            model.requestedSettingsPane = nil
        }
        .onReceive(AppSettings.shared.$aiModel) { if !$0.isEmpty { model.settingFixed(.aiEditing) } }
    }

    private var nav: some View {
        VStack(alignment: .leading, spacing: 2) {
            Text("Settings").font(.system(size: 15, weight: .semibold)).foregroundColor(GC.text)
                .padding(.horizontal, 8).padding(.bottom, 12)
            ForEach(SettingsPane.Group.allCases, id: \.self) { group in
                Text(group.title).font(.system(size: 11, weight: .semibold)).foregroundColor(GC.muted)
                    .padding(.horizontal, 8).padding(.top, group == .application ? 0 : 14).padding(.bottom, 5)
                ForEach(group.panes) { navRow($0) }
            }
            Spacer()
        }
        .padding(.vertical, 18).padding(.horizontal, 10)
        .frame(width: 200)
        .frame(maxHeight: .infinity)
        .background(GC.sideBg)
        .overlay(alignment: .trailing) { Rectangle().fill(GC.border2).frame(width: 0.5) }
    }

    private func navRow(_ p: SettingsPane) -> some View {
        let available = p.isAvailable(hasProject: model.hasProject)
        let title = p == .project ? (model.hasProject ? model.projectName : "No project open") : p.title
        return Button { pane = p } label: {
            HStack(spacing: 9) {
                Image(systemName: p.symbol).font(.system(size: 11, weight: .semibold)).foregroundColor(.white)
                    .frame(width: 20, height: 20)
                    .background(RoundedRectangle(cornerRadius: 5).fill(p.tint))
                Text(title).font(.system(size: 13)).foregroundColor(GC.text).lineLimit(1)
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 8).frame(height: 30)
            .background(RoundedRectangle(cornerRadius: 6).fill(pane == p ? GC.track : Color.clear))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(!available)
        .opacity(available ? 1 : 0.45)
        .accessibilityLabel(title)
        .accessibilityAddTraits(pane == p ? .isSelected : [])
    }

    @ViewBuilder private var content: some View {
        switch pane {
        case .project:
            ProjectTuningPane(dismiss: { dismiss() })
        default:
            ScrollView {
                VStack(alignment: .leading, spacing: 18) {
                    switch pane {
                    case .aiEditing: AISettingsSection()
                    case .apiKey: APIKeyPane()
                    case .transcription: TranscriptionPane { pane = .apiKey }
                    case .shorts: ShortsPane()
                    case .greenScreen: GreenScreenPane()
                    default: NewProjectsPane()
                    }
                }
                .padding(.horizontal, 24).padding(.top, 22).padding(.bottom, 10)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
        }
    }

    private var footer: some View {
        HStack(spacing: 8) {
            Image(systemName: "checkmark.circle.fill").font(.system(size: 13)).foregroundColor(GC.coverage)
            Text("Changes save automatically").font(.system(size: 12)).foregroundColor(GC.muted)
            Spacer()
            Button("Done") { dismiss() }
                .buttonStyle(GCButtonStyle(variant: .primary))
                .keyboardShortcut(pane == .apiKey ? nil : .defaultAction)
        }
        .padding(.horizontal, 18).padding(.vertical, 12)
        .gcRowDivider()
    }
}

private extension SettingsPane {
    var symbol: String {
        switch self {
        case .aiEditing: return "sparkles"
        case .apiKey: return "key.fill"
        case .transcription: return "mic.fill"
        case .shorts: return "rectangle.portrait.fill"
        case .greenScreen: return "person.crop.rectangle"
        case .newProjects: return "doc.fill"
        case .project: return "film"
        }
    }

    var tint: Color {
        switch self {
        case .aiEditing: return GC.accent
        case .apiKey: return Color(white: 0.56)
        case .transcription: return Color(red: 0x30 / 255, green: 0xb0 / 255, blue: 0xc7 / 255)
        case .shorts: return Color(red: 0xff / 255, green: 0xbe / 255, blue: 0x4b / 255)
        case .greenScreen: return GC.coverage
        case .newProjects: return GC.protect
        case .project: return GC.coverage
        }
    }
}

struct SettingsHeader: View {
    let title: String
    let lede: String
    var body: some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(title).font(.system(size: 18, weight: .semibold)).foregroundColor(GC.text)
            Text(lede).font(.system(size: 12.5)).foregroundColor(GC.muted)
                .fixedSize(horizontal: false, vertical: true)
        }
    }
}

struct GCFormRow<Trailing: View>: View {
    let label: String
    var detail: String? = nil
    var divider = true
    @ViewBuilder let trailing: Trailing

    var body: some View {
        HStack(spacing: 16) {
            VStack(alignment: .leading, spacing: 2) {
                Text(label).font(.system(size: 13.5)).foregroundColor(GC.text)
                if let detail {
                    Text(detail).font(.system(size: 11.5)).foregroundColor(GC.muted)
                }
            }
            Spacer(minLength: 8)
            trailing
        }
        .padding(.horizontal, 12).frame(minHeight: 44)
        .gcRowDivider(divider)
    }
}

struct GCHint: View {
    let text: String
    var body: some View {
        Text(text).font(.system(size: 11.5)).foregroundColor(GC.muted).lineSpacing(2)
            .fixedSize(horizontal: false, vertical: true)
            .padding(.horizontal, 4).padding(.top, 7)
    }
}

struct NewProjectsPane: View {
    @ObservedObject private var settings = AppSettings.shared
    @State private var failure: String?

    var body: some View {
        SettingsHeader(title: "New projects",
                       lede: "Where “Save & Run” offers to put a new project bundle.")
        VStack(spacing: 0) {
            GCFormRow(label: "Folder",
                      detail: settings.newProjectDirectory.map { ($0.path as NSString).abbreviatingWithTildeInPath }
                          ?? "Next to the script", divider: false) {
                Button("Choose…") { chooseFolder() }
                Button("Use script folder") { commit(nil) }
                    .disabled(settings.newProjectDirectory == nil)
            }
        }
        .gcGroup()
        if let failure { GCNotice(failure) }
    }

    private func chooseFolder() {
        let p = NSOpenPanel()
        p.canChooseDirectories = true
        p.canChooseFiles = false
        p.prompt = "Choose"
        p.directoryURL = settings.newProjectDirectory
        if p.runModal() == .OK, let u = p.url { commit(u) }
    }

    private func commit(_ url: URL?) {
        if case .failed(let why) = settings.commit(newProjectDirectory: url) {
            failure = "Couldn't save: \(why)"
        } else {
            failure = nil
        }
    }
}

struct TranscriptionPane: View {
    var store = APIKeyStore.elevenLabs
    let addKey: () -> Void
    @EnvironmentObject private var model: AppModel
    @ObservedObject private var settings = AppSettings.shared
    @State private var keyState: StoredKeyState?
    @State private var failure: String?

    private var status: TranscriptionStatus {
        TranscriptionStatus(engine: settings.transcriptionEngine, keyState: keyState ?? .absent)
    }

    var body: some View {
        Group { sections }.task { keyState = StoredKeyState.probe(store) }
    }

    @ViewBuilder private var sections: some View {
        SettingsHeader(title: "Transcription",
                       lede: "Which engine turns your takes into words. Shared by every project.")
        VStack(alignment: .leading, spacing: 10) {
            GCSegmented(options: TranscriptionEngine.allCases.map { ($0, $0.displayName) },
                        selection: Binding(get: { settings.transcriptionEngine }, set: commit))
            Text(status.activeSummary)
                .font(.system(size: 12.5)).foregroundColor(GC.muted).lineSpacing(2)
                .fixedSize(horizontal: false, vertical: true)
        }
        GCHint(text: "This choice controls transcription audio. AI editing and Plan Coverage use the separate AI provider and may send transcript text, selected references, and inspected images.")
        if keyState != nil, let banner = status.notReadyBanner {
            GCNotice("\(banner.headline). \(banner.detail)", tone: banner.tone) {
                if keyState == .absent { Button("Add API key", action: addKey) }
            }
        }
        if let failure { GCNotice(failure) }
    }

    private func commit(_ engine: TranscriptionEngine) {
        if case .failed(let why) = settings.commit(transcriptionEngine: engine) {
            failure = "Couldn't save: \(why)"
        } else {
            failure = nil
            if engine == .local { model.settingFixed(.apiKey) }
        }
        keyState = StoredKeyState.probe(store)
    }
}

struct ShortsPane: View {
    @ObservedObject private var settings = AppSettings.shared
    @EnvironmentObject private var model: AppModel
    @State private var families = captionFontFamilies()

    private var installed: Bool { families.contains(settings.shortsCaptionFont) }

    var body: some View {
        SettingsHeader(title: "Shorts", lede: "Caption style for tall sequences. Wide videos keep each look’s own style.")
        VStack(spacing: 0) {
            GCFormRow(label: "Caption font", detail: installed ? nil : "Captions use each look’s own font") {
                Picker("Caption font", selection: Binding(get: { settings.shortsCaptionFont }, set: { settings.shortsCaptionFont = $0; refresh() })) {
                    if !installed { Text("\(settings.shortsCaptionFont) (not installed)").tag(settings.shortsCaptionFont) }
                    ForEach(families, id: \.self) { Text($0).tag($0) }
                }
                .labelsHidden().frame(width: 210)
            }
            GCFormRow(label: "Spoken word colour", detail: settings.shortsSpokenColor, divider: false) {
                ColorPicker("Spoken word colour", selection: Binding(get: { Color(cgColor: captionColor(settings.shortsSpokenColor)) }, set: { colour in
                    guard let hex = captionHex(colour.cgColor ?? NSColor(colour).cgColor) else { return }
                    settings.shortsSpokenColor = hex
                    refresh()
                }), supportsOpacity: false)
                .labelsHidden()
            }
        }
        .gcGroup()
        GCHint(text: "The player updates as you change these.")
    }

    private func refresh() { Task { await model.refreshShortsCaptions() } }
}

// Write-only: no Reveal, no masked echo, no Test. Every string comes from
// TranscriptionStatus, which cannot reach the stored key.
struct APIKeyPane: View {
    var store = APIKeyStore.elevenLabs
    @StateObject var entry = APIKeyEntry()
    @EnvironmentObject private var model: AppModel
    @ObservedObject private var settings = AppSettings.shared
    @State private var keyState: StoredKeyState?
    @State private var notice: String?
    @State private var noticeTone: KeyStatusTone = .ok

    private var status: TranscriptionStatus? {
        keyState.map { TranscriptionStatus(engine: settings.transcriptionEngine, keyState: $0) }
    }

    var body: some View {
        SettingsHeader(title: "API key", lede: "Used by API-based providers. Shared by every project.")
        VStack(alignment: .leading, spacing: 0) {
            VStack(spacing: 0) {
                HStack(spacing: 16) {
                    statusLine
                    Spacer(minLength: 8)
                    Button("Remove key") { removeKey() }
                        .foregroundColor(GC.danger)
                        .disabled(status?.keyState == .absent)
                }
                .padding(.horizontal, 12).frame(minHeight: 44)
                HStack(spacing: 10) {
                    SecureField(status?.keyState == .stored ? "Paste a new key to replace it"
                                                            : "Paste your ElevenLabs API key",
                                text: $entry.draft)
                        .textFieldStyle(.roundedBorder)
                    Button("Save key") { saveKey() }.disabled(!entry.hasDraft)
                }
                .padding(12)
                .gcRowDivider()
            }
            .gcGroup()
            HStack(alignment: .top, spacing: 6) {
                Image(systemName: "lock").font(.system(size: 11))
                Text("The key goes straight into your macOS Keychain. It is never written to a project, "
                     + "a preference file or a log, and the app can’t show it again.")
                    .fixedSize(horizontal: false, vertical: true)
            }
            .font(.system(size: 11.5)).foregroundColor(GC.muted)
            .padding(.horizontal, 4).padding(.top, 7)
            if let notice, noticeTone == .ok {
                Text(notice).font(.system(size: 12)).foregroundColor(GC.text2)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.top, 8)
            } else if let notice {
                GCNotice(notice, tone: noticeTone).padding(.top, 10)
            }
        }
        .task { refresh() }
        .onDisappear { entry.discard() }
    }

    @ViewBuilder private var statusLine: some View {
        if let status {
            HStack(alignment: .top, spacing: 8) {
                Circle().fill(color(status.keyTone)).frame(width: 7, height: 7).padding(.top, 5)
                VStack(alignment: .leading, spacing: 2) {
                    Text(status.keyHeadline).font(.system(size: 12.5)).foregroundColor(GC.text2)
                    if status.keyState != .stored {
                        Text(status.keyDetail).font(.system(size: 11.5)).foregroundColor(GC.muted)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
            .padding(.vertical, 8)
        } else {
            Text("Checking your Keychain…").font(.system(size: 12.5)).foregroundColor(GC.muted)
        }
    }

    private func color(_ tone: KeyStatusTone) -> Color {
        switch tone {
        case .ok: return status?.keyState == .stored ? GC.coverage : GC.dim
        case .attention: return GC.warn
        case .problem: return GC.playhead
        }
    }

    private func refresh() { keyState = StoredKeyState.probe(store) }

    private func saveKey() {
        let outcome = entry.commit(to: store)
        if outcome == .saved {
            model.transcriptionKeyChanged(saved: true)
            model.settingFixed(.apiKey)
        }
        notice = outcome.message
        noticeTone = outcome == .saved ? .ok : .problem
        refresh()
    }

    private func removeKey() {
        let outcome = removeStoredKey(from: store)
        if outcome == .removed { model.transcriptionKeyChanged(saved: false) }
        entry.discard()
        notice = outcome.message
        noticeTone = { if case .failed = outcome { return .problem } else { return .ok } }()
        refresh()
    }
}

// MARK: project scope — a form over EngineTuning.knobs (Settings.swift). Values
// persist as per-project settings.json; the engine re-reads it on every align, so
// Save & Reprocess applies them on the warm ASR cache in ~seconds. With no
// project open there is no store, so no form is drawn.

struct ProjectTuningPane: View {
    @EnvironmentObject var model: AppModel
    @State private var values: [String: Double] = [:]        // key -> current (defaults filled at load)
    @State private var loaded = false
    @State private var failure: String?
    let dismiss: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            SettingsHeader(title: model.hasProject ? model.projectName : "Project",
                           lede: "Saved inside the project bundle, alongside its takes and edits.")
            if let reason = SettingsPane.project.unavailableReason(hasProject: model.hasProject) {
                unavailable(reason)
            } else {
                ProjectGreenScreenPicker()
                form
            }
        }
        .padding(.horizontal, 24).padding(.top, 22).padding(.bottom, 16)
        .buttonStyle(GCButtonStyle())
    }

    private func unavailable(_ reason: String) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 8) {
                    Image(systemName: "folder.badge.questionmark")
                        .font(.system(size: 15)).foregroundColor(GC.muted)
                    Text("No project open")
                        .font(.system(size: 15, weight: .medium)).foregroundColor(GC.text)
                }
                Text(reason)
                    .font(.system(size: 13.5)).foregroundColor(GC.muted).lineSpacing(3)
                    .fixedSize(horizontal: false, vertical: true)
            }
            .padding(16)
            .frame(maxWidth: .infinity, alignment: .leading)
            .gcInset()

            Spacer(minLength: 18)
            HStack(spacing: 12) {
                Button("Cancel") { dismiss() }
                Spacer()
            }
        }
    }

    private var form: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text("How tight the automatic edit cuts. Out-of-range values are clamped. "
                 + "Save & Reprocess re-runs alignment — it reuses the ASR cache, so only "
                 + "selection and trimming recompute.")
                .font(.system(size: 13.5)).foregroundColor(GC.muted).lineSpacing(4)
                .fixedSize(horizontal: false, vertical: true)
                .padding(.bottom, 12)

            List {
                Section(header: header("Pauses & timing")) {
                    ForEach(EngineTuning.knobs.filter { !$0.advanced }) { row($0) }
                }
                Section {
                    DisclosureGroup {
                        ForEach(EngineTuning.knobs.filter { $0.advanced }) { row($0) }
                    } label: {
                        header("Advanced — changes what gets cut or flagged")
                    }
                }
            }
            .listStyle(.plain).scrollContentBackground(.hidden)

            if let failure { GCNotice(failure).padding(.top, 8) }

            HStack(spacing: 12) {
                Button("Cancel") { dismiss() }
                // Resets EngineTuning.knobs only — it cannot reach the
                // app-scoped engine choice or the Keychain.
                Button("Reset to Defaults") {
                    for k in EngineTuning.knobs { values[k.key] = k.def }
                }
                Spacer()
                Button("Save") { save(reprocess: false) }
                Button("Save & Reprocess") { save(reprocess: true) }
                    .buttonStyle(GCButtonStyle(variant: .primary))
                    .disabled(model.coveragePlanning)
            }
            .padding(.top, 18)
        }
        .task {
            guard !loaded else { return }               // don't clobber edits on a scope flip
            let overrides = model.loadTuning()
            for k in EngineTuning.knobs { values[k.key] = overrides[k.key] ?? k.def }
            loaded = true
        }
    }

    private func header(_ t: String) -> some View {
        Text(t).font(.system(size: 13, weight: .medium)).foregroundColor(GC.text2)
    }

    @ViewBuilder private func row(_ k: Knob) -> some View {
        let changed = (values[k.key] ?? k.def) != k.def
        HStack(spacing: 12) {
            Circle().fill(changed ? GC.accent : Color.clear).frame(width: 6, height: 6)
            VStack(alignment: .leading, spacing: 2) {
                Text(k.label).font(.system(size: 15)).foregroundColor(GC.text)
                Text(k.help).font(.system(size: 12)).foregroundColor(GC.muted)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer()
            TextField("", value: binding(k), format: .number)
                .textFieldStyle(GCFieldStyle())
                .multilineTextAlignment(.trailing)
                .frame(width: 76)
            Text(k.unit.isEmpty ? "0–1" : k.unit)
                .font(.system(size: 12)).foregroundColor(GC.muted)
                .frame(width: 42, alignment: .leading)
            Text("default \(fmt(k.def))")
                .font(.system(size: 12)).foregroundColor(GC.muted)
                .frame(width: 92, alignment: .trailing)
        }
        .listRowSeparator(.hidden)
        .padding(.vertical, 2)
    }

    // clamp on commit; a kept pause can never exceed the compression threshold
    private func binding(_ k: Knob) -> Binding<Double> {
        Binding(
            get: { values[k.key] ?? k.def },
            set: { v in
                var c = min(max(v, k.min), k.max)
                let maxPause = values["max_pause_ms"] ?? 800
                if k.key == "kept_pause_ms" || k.key == "kept_pause_paragraph_ms" {
                    c = min(c, maxPause)
                }
                values[k.key] = c
                if k.key == "max_pause_ms" {
                    for kept in ["kept_pause_ms", "kept_pause_paragraph_ms"] {
                        if let cur = values[kept], cur > c { values[kept] = c }
                    }
                }
            })
    }

    private func fmt(_ v: Double) -> String {
        v == v.rounded() ? String(Int(v)) : String(v)
    }

    private func save(reprocess: Bool) {
        // persist only the diff from defaults; empty diff deletes settings.json
        var overrides: [String: Double] = [:]
        for k in EngineTuning.knobs where (values[k.key] ?? k.def) != k.def {
            overrides[k.key] = values[k.key]
        }
        switch model.saveTuning(overrides, reprocess: reprocess) {
        case .saved, .savedAndReprocessing:
            dismiss()
        case .refusedNoProject:
            failure = "No project is open, so there is nowhere to save engine tuning."
        case .failed(let why):
            failure = "Couldn't save: \(why)"
        }
    }
}

struct ErrorNotice: View {
    var inSheet = false
    @EnvironmentObject var model: AppModel

    var body: some View {
        if let message = model.errorMessage {
            GCNotice(message, tone: model.errorStep?.tone ?? .problem, dismiss: { model.errorMessage = nil }) {
                if case .copyDetails(let details)? = model.errorStep {
                    Button("Copy details") {
                        NSPasteboard.general.clearContents()
                        NSPasteboard.general.setString(details, forType: .string)
                    }
                } else if let pane = model.errorStep?.pane, !inSheet {
                    Button("Open Settings") { model.openSettings(pane) }
                }
            }
        }
    }
}

// MARK: the gear — one control, rendered on every screen (SettingsEntryPoint).

struct SettingsButton: View {
    @EnvironmentObject var model: AppModel
    var body: some View {
        GCIconButton(symbol: "gearshape", help: "Settings — application preferences and engine tuning (⌘,)",
                     active: model.showTuning) { model.openSettings() }
    }
}
