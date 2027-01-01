import AppKit
import SwiftUI

struct SetupItem: Identifiable {
    enum State { case ready, missing, automatic }
    struct Step {
        let text: String
        var command: String?
    }

    let title: String
    let need: String
    let state: State
    let steps: [Step]
    var id: String { title }
}

struct SetupReport {
    let info: InitInfo
    let providers: [AIProvider]

    private var usable: [AIProvider] { providers.filter { $0.installed && $0.error == nil && $0.signedIn != false } }

    var complete: Bool { info.tools.missing.isEmpty && !info.engine.needsModelDownload && !usable.isEmpty }

    func items(_ settings: AppSettings) -> [SetupItem] { [videoTools, aiTool(settings), speechModel] }

    private var videoTools: SetupItem {
        let missing = info.tools.missing
        let title = "ffmpeg and ffprobe", need = "Needed"
        guard !missing.isEmpty else {
            return SetupItem(title: title, need: need, state: .ready, steps: [.init(text: "Found. They read and write your video files.")])
        }
        let download = "t=$(mktemp -d) && curl -fsSL https://micro.mamba.pm/api/micromamba/osx-arm64/latest | tar -xj -C $t bin/micromamba"
            + " && $t/bin/micromamba create -y -r $t -p ~/.local/share/ffmpeg -c conda-forge ffmpeg && mkdir -p ~/.local/bin"
            + " && ln -sf ~/.local/share/ffmpeg/bin/ffmpeg ~/.local/share/ffmpeg/bin/ffprobe ~/.local/bin/"
        let install: [SetupItem.Step] = info.tools.brew.map {
            [.init(text: "This command gets both with Homebrew, which is already on this Mac:",
                   command: "HOMEBREW_NO_ASK=1 \(shellPath($0)) install ffmpeg"),
             .init(text: "If that does not work, this one gets both without Homebrew:", command: download)]
        } ?? [.init(text: "This command gets both from conda-forge, a public collection of free tools. "
                        + "It asks for no password and puts them in your home folder. They take about 420 MB:", command: download)]
        return SetupItem(title: title, need: need, state: .missing, steps: [
            .init(text: "\(missing.joined(separator: " and ")) \(missing.count == 1 ? "is" : "are") missing. "
                + "These tools read and write video. The app cannot make a cut without them."),
        ] + install)
    }

    private func aiTool(_ settings: AppSettings) -> SetupItem {
        let title = "Claude Code or Codex", need = "Only for AI features"
        if !usable.isEmpty {
            var steps = usable.map {
                SetupItem.Step(text: $0.signedIn == true ? "\($0.name) is installed and says you are signed in."
                    : "\($0.name) is installed. The app cannot tell if you are signed in.")
            }
            if settings.aiModel.isEmpty || !usable.contains(where: { $0.provider == settings.aiProvider }) {
                steps.append(.init(text: "Before your first AI edit, choose \(usable.map(\.name).joined(separator: " or ")) and a model in Settings, under AI editing."))
            }
            return SetupItem(title: title, need: need, state: .ready, steps: steps)
        }
        let installed = providers.filter(\.installed)
        let fixes = (installed.isEmpty ? providers : installed).map { tool -> SetupItem.Step in
            let claude = tool.provider == "claude"
            let install = claude ? "curl -fsSL https://claude.ai/install.sh | bash" : "curl -fsSL https://chatgpt.com/codex/install.sh | sh"
            if settings.aiExecutables[tool.provider] != nil, tool.path == nil || tool.error != nil {
                return .init(text: "Settings names a file for \(tool.name) that does not work. Clear Executable path in Settings, under AI editing. Then press Check again.")
            }
            guard let path = tool.path else {
                return .init(text: "If you have a \(claude ? "Claude" : "ChatGPT") plan, get \(tool.name):", command: install)
            }
            if tool.error != nil { return .init(text: "\(tool.name) is on this Mac but does not start. Install it again:", command: install) }
            return .init(text: "\(tool.name) is installed but not signed in. This command opens your browser to sign in:",
                         command: "\(shellPath(path)) \(claude ? "auth login" : "login")")
        }
        return SetupItem(title: title, need: need, state: .missing, steps: [
            .init(text: "One of these two does the AI work, such as chat and AI edits. It uses your own plan. Cutting from a script works without it."),
        ] + fixes)
    }

    private var speechModel: SetupItem {
        let title = "Speech model", need = "Comes by itself"
        if !info.engine.requiresModel {
            return SetupItem(title: title, need: need, state: .ready,
                             steps: [.init(text: "Not needed. You chose ElevenLabs to turn your speech into text.")])
        }
        if !info.engine.needsModelDownload {
            return SetupItem(title: title, need: need, state: .ready,
                             steps: [.init(text: "Downloaded. It turns your speech into text on this Mac.")])
        }
        return SetupItem(title: title, need: need, state: .automatic, steps: [
            .init(text: "It turns your speech into text on this Mac. You do not need to do anything. "
                + "The app downloads it when you make your first cut. It is about 1.6 GB, so stay online for that."),
        ])
    }

    private func shellPath(_ path: String) -> String {
        path.range(of: #"[^\w/.-]"#, options: .regularExpression) == nil ? (path as NSString).abbreviatingWithTildeInPath
            : "'\(path.replacingOccurrences(of: "'", with: #"'\''"#))'"
    }
}

@MainActor
final class SetupChecklist: ObservableObject {
    @Published private(set) var report: SetupReport?
    @Published private(set) var failure: String?
    @Published private(set) var checking = false
    let settings: AppSettings
    private let defaults: UserDefaults
    private let start: (EngineClient) throws -> Void

    init(settings: AppSettings = .shared, defaults: UserDefaults = .standard,
         start: @escaping (EngineClient) throws -> Void = { try $0.start() }) {
        self.settings = settings
        self.defaults = defaults
        self.start = start
    }

    func check() async {
        guard !checking else { return }
        checking = true
        let engine = EngineClient()
        defer { engine.terminate(); checking = false }
        do {
            try start(engine)
            // The editor asks in this order, so both find the same tools.
            let info = try await engine.call("initialize", initializeParams(engine: settings.transcriptionEngine, apiKey: nil), as: InitInfo.self)
            let providers = try await engine.call("ai.providers", ["executables": settings.aiExecutables], as: AIProviders.self).providers
            (report, failure) = (SetupReport(info: info, providers: providers), nil)
            if info.tools.missing.isEmpty { defaults.set(true, forKey: "setupDone") }
        } catch { (report, failure) = (nil, "The check did not finish. \(error)") }
    }

    func needsAttentionOnStart() async -> Bool {
        guard !defaults.bool(forKey: "setupDone") else { return false }
        await check()
        return report?.complete != true
    }
}

struct SetupChecklistView: View {
    @ObservedObject var checklist: SetupChecklist
    let done: () -> Void
    @State private var copied: String?

    private var items: [SetupItem] { checklist.report?.items(checklist.settings) ?? [] }

    private var headline: (title: String, lede: String) {
        guard let report = checklist.report else { return ("Setup", "The app looks for the tools it needs on this Mac.") }
        if report.complete { return ("Everything is here", "You can make your first cut.") }
        if report.info.tools.missing.isEmpty { return ("You can make your first cut", "The rest of this list can wait.") }
        return ("Your Mac needs a few tools", "The app works with tools that are not part of it. This list shows what is missing and how to get it.")
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            SettingsHeader(title: headline.title, lede: headline.lede)
            if let failure = checklist.failure { GCNotice(failure) }
            if items.isEmpty, checklist.checking {
                ProgressView("Checking your Mac…").controlSize(.small).frame(maxWidth: .infinity, minHeight: 300)
            }
            if !items.isEmpty {
                VStack(spacing: 0) {
                    ForEach(items) { row($0).gcRowDivider($0.id != items.first?.id) }
                }
                .gcGroup()
            }
            if items.contains(where: { $0.steps.contains { $0.command != nil } }) {
                HStack(spacing: 12) {
                    Text("How to use a command: press Copy, then Open Terminal. Paste it there with ⌘V and press Return. When it is finished, press Check again here.")
                        .font(.system(size: 12)).foregroundColor(GC.text2).fixedSize(horizontal: false, vertical: true)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    Button("Open Terminal") { NSWorkspace.shared.open(URL(fileURLWithPath: "/System/Applications/Utilities/Terminal.app")) }
                        .buttonStyle(GCButtonStyle(variant: .sm))
                }
            }
            HStack(spacing: 10) {
                Button("Check again") { Task { await checklist.check() } }
                    .buttonStyle(GCButtonStyle(variant: .sm)).disabled(checklist.checking)
                if checklist.checking, !items.isEmpty { ProgressView().controlSize(.small).accessibilityLabel("Checking") }
                Spacer()
                Text("Find this list again in the Help menu.").font(.system(size: 12)).foregroundColor(GC.muted)
                Button("Done", action: done).buttonStyle(GCButtonStyle(variant: .sm)).keyboardShortcut(.defaultAction)
            }
        }
        .padding(20)
        .frame(width: 620)
        .fixedSize(horizontal: false, vertical: true)
        .background(GC.winBg)
    }

    private func row(_ item: SetupItem) -> some View {
        let (symbol, tint, label) = switch item.state {
        case .ready: ("checkmark.circle.fill", GC.coverage, "Ready")
        case .missing: ("exclamationmark.triangle.fill", GC.warn, "Missing")
        case .automatic: ("arrow.down.circle.fill", GC.muted, "Downloads by itself")
        }
        return HStack(alignment: .top, spacing: 10) {
            Image(systemName: symbol).font(.system(size: 15)).foregroundColor(tint).frame(width: 20).accessibilityLabel(label)
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Text(item.title).font(.system(size: 13.5, weight: .semibold)).foregroundColor(GC.text)
                    Spacer()
                    Text(item.need).font(.system(size: 12)).foregroundColor(GC.muted)
                }
                ForEach(Array(item.steps.enumerated()), id: \.offset) { _, step in
                    Text(step.text).font(.system(size: 12.5)).foregroundColor(GC.text2).fixedSize(horizontal: false, vertical: true)
                    if let command = step.command { commandBox(command) }
                }
            }
        }
        .padding(12)
    }

    private func commandBox(_ command: String) -> some View {
        HStack(spacing: 10) {
            Text(command).font(.system(size: 11.5, design: .monospaced)).foregroundColor(GC.text)
                .textSelection(.enabled).fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
            Button(copied == command ? "Copied" : "Copy") {
                NSPasteboard.general.clearContents()
                NSPasteboard.general.setString(command, forType: .string)
                copied = command
            }
            .buttonStyle(GCButtonStyle(variant: .sm))
        }
        .padding(8)
        .gcInset()
    }
}
