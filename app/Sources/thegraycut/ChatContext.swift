import SwiftUI

struct ChatContext: Equatable {
    let tokens: Int
    let window: Int?
    let provider: String?
    let model: String?

    init(tokens: Int, window: Int?, provider: String?, model: String?) {
        self.tokens = tokens
        self.window = window
        self.provider = provider
        self.model = model
    }

    init?(_ json: Any?) {
        guard let value = json as? [String: Any], let tokens = value["tokens"] as? Int, tokens >= 0 else { return nil }
        self.init(tokens: tokens, window: value["window"] as? Int,
                  provider: value["provider"] as? String, model: value["model"] as? String)
    }
}

extension AppModel {
    var chatChoice: (provider: String, model: String) {
        let settings = AppSettings.shared
        return settings.chatModel.isEmpty ? (settings.aiProvider, settings.aiModel) : (settings.chatProvider, settings.chatModel)
    }

    var chosenChatModel: AIModel? {
        let choice = chatChoice
        return chat.models[choice.provider]?.first { $0.id == choice.model }
    }

    func chatProviderParams() -> [String: Any] {
        let settings = AppSettings.shared
        let choice = chatChoice
        var params: [String: Any] = ["provider": choice.provider, "model": choice.model]
        if let effort = settings.aiEfforts["\(choice.provider):\(choice.model)"], !effort.isEmpty {
            params["effort"] = effort
        }
        if choice.provider == settings.aiProvider, !settings.aiExecutable.isEmpty {
            params["executable"] = settings.aiExecutable
        }
        return params
    }

    func chooseChatModel(provider: String, model: String) {
        AppSettings.shared.chatProvider = provider
        AppSettings.shared.chatModel = model
    }

    func chooseChatEffort(_ effort: String) {
        let choice = chatChoice
        AppSettings.shared.aiEfforts["\(choice.provider):\(choice.model)"] = effort.isEmpty ? nil : effort
    }

    func loadChatModels() async {
        let missing = ["claude", "codex"].filter { chat.models[$0]?.isEmpty != false }
        guard !missing.isEmpty, !chat.loadingModels else { return }
        chat.loadingModels = true
        chat.modelNotes = [:]
        let client = EngineClient()
        defer { client.terminate(); chat.loadingModels = false }
        do {
            try client.start()
            let settings = AppSettings.shared
            for provider in missing {
                var params: [String: Any] = ["provider": provider]
                if provider == settings.aiProvider, !settings.aiExecutable.isEmpty {
                    params["executable"] = settings.aiExecutable
                }
                do {
                    chat.models[provider] = try await client.call("ai.models", params, as: AIModels.self).models
                } catch {
                    chat.modelNotes[provider] = "\(error)"
                }
            }
        } catch {
            for provider in missing { chat.modelNotes[provider] = "\(error)" }
        }
    }

    nonisolated static func chatMeter(_ context: ChatContext?, live: Bool, provider: String, model: String)
        -> (fraction: Double?, text: String, level: Int, soon: Bool)? {
        guard let context else { return nil }
        if !live, context.tokens == 0 { return (0, "", 0, false) }
        let mark = live ? "" : "~"
        let tokens = mark + chatTokenCount(context.tokens)
        guard let window = context.window, window > 0,
              live || (context.provider == provider && context.model == model) else {
            return (nil, "\(tokens) tokens", 0, false)
        }
        let percent = 100 * Double(context.tokens) / Double(window)
        let caption = String(format: "%.0f", percent.rounded(.down))
        let level = percent >= 85 ? 2 : percent >= 70 ? 1 : 0
        return (percent / 100, "\(mark)\(caption)% · \(tokens) of \(chatTokenCount(window))", level, !live && level > 0)
    }

    private nonisolated static func chatTokenCount(_ tokens: Int) -> String {
        if tokens < 1_000 { return String(tokens) }
        if tokens < 1_000_000 { return "\(Int((Double(tokens) / 1_000).rounded()))K" }
        let millions = (Double(tokens) / 100_000).rounded() / 10
        return String(format: millions.rounded() == millions ? "%.0fM" : "%.1fM", millions)
    }
}

struct ChatModelPicker: View {
    @EnvironmentObject private var model: AppModel
    @ObservedObject var chat: ChatState
    @ObservedObject private var settings = AppSettings.shared

    var body: some View {
        let choice = model.chatChoice
        let chosen = model.chosenChatModel
        let name = chosen?.name ?? (choice.model.isEmpty ? "Choose model" : choice.model)
        Menu {
            Section("Claude") { providerModels("claude") }
            Divider()
            Section("Codex") { providerModels("codex") }
            if let chosen, !chosen.efforts.isEmpty {
                Divider()
                Menu("Effort") {
                    let effort = settings.aiEfforts["\(choice.provider):\(choice.model)"] ?? ""
                    Button { model.chooseChatEffort("") } label: {
                        option("Default", selected: effort.isEmpty)
                    }
                    ForEach(chosen.efforts, id: \.self) { level in
                        Button { model.chooseChatEffort(level) } label: {
                            option(level, selected: effort == level)
                        }
                    }
                }
            }
        } label: {
            Text(name)
                .font(.system(size: 12)).lineLimit(1).truncationMode(.tail)
                .foregroundColor(GC.muted)
                .frame(maxWidth: 180, alignment: .leading)
                .frame(height: 22)
                .padding(.horizontal, 7)
        }
        .menuStyle(.borderlessButton)
        .menuIndicator(.visible)
        .fixedSize()
        .disabled(chat.visibleTurn != nil)
        .help("Model for this chat. It does not change Settings.")
        .accessibilityLabel("Chat model: \(name)")
        .task { await model.loadChatModels() }
    }

    @ViewBuilder private func providerModels(_ provider: String) -> some View {
        if let models = chat.models[provider], !models.isEmpty {
            let selected = model.chatChoice
            ForEach(models) { choice in
                Button { model.chooseChatModel(provider: provider, model: choice.id) } label: {
                    option(choice.name, selected: selected.provider == provider && selected.model == choice.id)
                }
            }
        } else if let note = chat.modelNotes[provider] {
            Text(note)
        } else if chat.models[provider] == nil {
            Text("Loading models…")
        } else {
            Text("No models available.")
        }
    }

    @ViewBuilder private func option(_ title: String, selected: Bool) -> some View {
        if selected { Label(title, systemImage: "checkmark") } else { Text(title) }
    }
}

struct ChatContextBar: View {
    @ObservedObject var chat: ChatState
    let choice: (provider: String, model: String)

    var body: some View {
        let usage = chat.visibleTurn?.usage
        let live = usage != nil
        if let meter = AppModel.chatMeter(usage ?? chat.context, live: live, provider: choice.provider, model: choice.model) {
            let color = meter.level == 2 ? GC.danger : meter.level == 1 ? GC.warn : GC.muted
            let soon = meter.soon && chat.visibleTurn == nil
            VStack(spacing: 3) {
                HStack {
                    Text(meter.text).foregroundColor(GC.muted).monospacedDigit()
                    Spacer(minLength: 4)
                    if soon { Text("Start a new chat soon").fontWeight(.medium).foregroundColor(color) }
                }
                .font(.system(size: 11))
                .frame(height: 14)
                GeometryReader { space in
                    let width = space.size.width * min(1, max(0, meter.fraction ?? 0))
                    RoundedRectangle(cornerRadius: 2).fill(GC.muted.opacity(0.25))
                        .overlay(alignment: .leading) {
                            RoundedRectangle(cornerRadius: 2).fill(color.opacity(live ? 1 : 0.6)).frame(width: width)
                        }
                }
                .frame(height: 4)
            }
            .accessibilityElement(children: .ignore)
            .accessibilityLabel(soon ? "\(meter.text). Start a new chat soon" : meter.text)
        }
    }
}
